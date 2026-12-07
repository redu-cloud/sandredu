"""A connection used a moment ago is taken without a ping on a warm create's two transactions (db/ping.py, 3 Dec 2026,
decision P40 (b)). Pinned:
- outside hot() every checkout pings, as oslo.db's pool_pre_ping does;
- inside hot() a connection skips its ping only when its last COMMIT or ROLLBACK succeeded less than RECENT_S ago with
  nothing sent since; a connection with a statement since, one quiet longer, and a new one (no mark) ping;
- only MySQL and MariaDB dialects get it, once;
- retry_unsent runs a transaction once more, outside hot() (so with the ping), only when a STATEMENT failed for a lost
  connection; a COMMIT that failed so (it may have been applied), any other error and a second failure are raised;
- the warm claim and the running write are the two that use it; the database API registers install on engine creation.
"""

import time

import pytest
from oslo_db import exception as db_exc
from sqlalchemy import exc as sa_exc

from sandredu.db import ping, rollbacks


class _Dialect:
    def __init__(self, name="mysql"):
        self.name = name
        self.pings = 0

    def do_ping(self, dbapi_connection):
        self.pings += 1
        return True


class _Engine:
    def __init__(self, name="mysql"):
        self.dialect = _Dialect(name)


class _Conn:
    """A DBAPI connection as rollbacks.py marks it."""

    def __init__(self, clean=None, at=None):
        if clean is not None:
            setattr(self, rollbacks._MARK, clean)
        if at is not None:
            setattr(self, rollbacks._AT, at)


def _installed(name="mysql"):
    e = _Engine(name)
    return e, ping.install(e)


def test_outside_hot_every_checkout_pings():
    e, ok = _installed()
    assert ok
    e.dialect.do_ping(_Conn(clean=True, at=time.monotonic()))
    assert e.dialect.pings == 1


def test_inside_hot_only_a_connection_clean_a_moment_ago_skips_its_ping():
    e, _ = _installed()
    now = time.monotonic()
    with ping.hot():
        assert e.dialect.do_ping(_Conn(clean=True, at=now - 1)) is True
        assert e.dialect.pings == 0                                        # skipped
        e.dialect.do_ping(_Conn(clean=False, at=now - 1))                  # a statement since: pinged
        e.dialect.do_ping(_Conn(clean=True, at=now - ping.RECENT_S - 1))   # quiet longer: pinged
        e.dialect.do_ping(_Conn())                                         # new: no mark, pinged
        e.dialect.do_ping(_Conn(clean=True))                               # clean but no time: pinged
    assert e.dialect.pings == 4
    e.dialect.do_ping(_Conn(clean=True, at=now))                           # hot() is over: pinged
    assert e.dialect.pings == 5


def test_only_mysql_and_mariadb_get_it_once():
    for name, want in (("mysql", True), ("mariadb", True), ("sqlite", False), ("postgresql", False)):
        e, ok = _installed(name)
        assert ok is want, name
    e, _ = _installed()
    assert ping.install(e) is False                                        # not wrapped twice
    with ping.hot():
        e.dialect.do_ping(_Conn(clean=True, at=time.monotonic() - ping.RECENT_S - 1))
    assert e.dialect.pings == 1


def _lost(statement):
    inner = sa_exc.OperationalError(statement, {}, Exception("(2013, 'Lost connection to MySQL server during query')"))
    return db_exc.DBConnectionError(inner)


def test_a_statement_that_found_its_connection_lost_runs_once_more_with_the_ping():
    calls = []

    @ping.retry_unsent
    def tx():
        calls.append(ping._HOT.get())
        if len(calls) == 1:
            raise _lost("UPDATE sandboxes SET status=%s WHERE sandboxes.id = %s")
        return "done"

    assert tx() == "done"
    assert calls == [True, False]           # the second run outside hot(): its checkout pings


def test_a_lost_commit_any_other_error_and_a_second_failure_are_raised():
    for first in (_lost(None), db_exc.DBDeadlock(), ValueError("x")):
        calls = []

        @ping.retry_unsent
        def tx(first=first):
            calls.append(1)
            raise first

        with pytest.raises(type(first)):
            tx()
        assert calls == [1], first
    calls = []

    @ping.retry_unsent
    def twice():
        calls.append(1)
        raise _lost("SELECT 1")

    with pytest.raises(db_exc.DBConnectionError):
        twice()
    assert calls == [1, 1]


def test_rollbacks_records_when_a_connection_became_clean():
    c = _Conn()
    assert rollbacks.clean_at(c) is None
    setattr(c, rollbacks._MARK, True)
    setattr(c, rollbacks._AT, 12.5)
    assert rollbacks.clean_at(c) == 12.5
    setattr(c, rollbacks._MARK, False)       # a statement since
    assert rollbacks.clean_at(c) is None


def test_the_claim_and_the_running_write_are_hot_and_install_is_registered():
    from sandredu.db import api as db

    assert db._claim_warm_once.__wrapped__.__name__ == "_claim_warm_once"
    for fn in (db._claim_warm_once, db.sandbox_set_running):
        assert fn.__code__ is ping.retry_unsent(lambda: None).__code__, fn
    # registered on the module's own transaction context at import (tests/conftest.py gives each test a fresh one, so
    # it is looked at in a new interpreter)
    import pathlib
    import subprocess
    import sys
    root = pathlib.Path(__file__).resolve().parents[2]
    out = subprocess.run([sys.executable, "-W", "ignore", "-c",
                          "from sandredu.db import api as db, ping; "
                          "print(ping.install in db._main._factory._facade_cfg['on_engine_create'])"],
                         cwd=root, env={"PYTHONPATH": str(root), "PATH": "/usr/bin:/bin"}, capture_output=True,
                         text=True, timeout=120)
    assert out.stdout.strip().splitlines()[-1:] == ["True"], (out.stdout, out.stderr[-2000:])
    import inspect

    from sandredu.api import app
    src = inspect.getsource(app)
    assert "db.sandbox_set_running(ctx, sb[\"id\"], values)" in src
    assert "expected_status=[\"claiming\"], return_row=False)" not in src


def test_each_ping_sent_is_timed_and_counted_for_the_request_and_one_skipped_counted():
    """redu's speed plan of 4 Dec 2026, its timers: a ping is not a cursor statement, so the request's db phase never
    had it (common/reqtimer.py)."""
    from sandredu.common import reqtimer

    e, _ = _installed()
    now = time.monotonic()
    reqtimer.begin()
    try:
        e.dialect.do_ping(_Conn())                                         # sent
        with ping.hot():
            e.dialect.do_ping(_Conn(clean=True, at=now - 1))               # skipped
            e.dialect.do_ping(_Conn(clean=False, at=now - 1))              # sent
        n, ms = reqtimer.db_counts(), reqtimer.parts()
    finally:
        reqtimer.end()
    assert (n["ping"], n["ping_skipped"], e.dialect.pings) == (2, 1, 2) and ms["ping"] >= 0
    e.dialect.do_ping(_Conn())                                             # outside a request: nothing counted
    assert reqtimer.db_counts() == {} and e.dialect.pings == 3

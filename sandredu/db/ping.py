"""A pooled connection used a moment ago is taken without a ping on a warm create's path (3 Dec 2026, decision P40 (b)).

oslo.db's engine pings every connection it takes from its pool (pool_pre_ping, set by oslo.db 18.1.1:
oslo_db/sqlalchemy/engines.py:161): a COM_PING round trip through ProxySQL, with its TLS and PyMySQL work, before
every transaction. A warm create runs two transactions (its claim and its running write), so two pings; `SELECT 1` on
an open connection took 0.36 ms p50 in production's API container (RUNLOG 2026-12-02 11:28).

Inside `hot()` (the warm claim and the running write only, through `retry_unsent`), a connection whose last COMMIT or
ROLLBACK succeeded less than RECENT_S ago, with nothing sent on it since (rollbacks.py's clean mark), is taken without
the ping. What that gives up: a connection the server side ended in those seconds (a ProxySQL or Galera restart) is
found dead by the transaction's first statement instead of by the ping. `retry_unsent` then runs the transaction once
more, outside `hot()` (so with the ping), but only when a statement failed for the lost connection, never the COMMIT:
the server ends an open transaction whose connection is gone, so nothing of the failed run is kept; a COMMIT that
failed so may have been applied, and is raised as before. SQLAlchemy wraps a failed statement with its SQL text and a
failed COMMIT with none (sqlalchemy 2.0: Connection._commit_impl passes no statement), which is how the two are told
apart.

RECENT_S is 30 s: production keeps a pool connection 600 s ([database] connection_recycle_time) and a process there
sees a create every few seconds (six API processes behind HAProxy), so a window of a second or two would ping almost
every claim. Other dialects (SQLite in the tests) keep the ping on every checkout.

Each ping sent is timed and counted for the API request whose thread sends it, and each one skipped is counted
(common/reqtimer.py: `ping`, `ping_skipped`; redu's speed plan of 4 Dec 2026): a ping is not a cursor statement, so
the request's `db` phase never had it.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import time
from typing import Any, Callable, Iterator, Optional

from oslo_db import exception as db_exc

from sandredu.common import reqtimer
from sandredu.db import rollbacks

LOG = logging.getLogger(__name__)

RECENT_S = 30.0
_HOT: contextvars.ContextVar[bool] = contextvars.ContextVar("sandredu_db_hot", default=False)
_MARK = "_sandredu_recent_ping"


@contextlib.contextmanager
def hot() -> Iterator[None]:
    """Connections this thread takes from the pool meanwhile skip the ping when recently_ok()."""
    token = _HOT.set(True)
    try:
        yield
    finally:
        _HOT.reset(token)


def recently_ok(dbapi_connection: Any, now: Optional[float] = None) -> bool:
    """Its last COMMIT or ROLLBACK succeeded less than RECENT_S ago and nothing was sent on it since."""
    at = rollbacks.clean_at(dbapi_connection)
    return at is not None and (time.monotonic() if now is None else now) - at < RECENT_S


def install(engine: Any) -> bool:
    """On oslo.db's engine creation (enginefacade's on_engine_create): the dialect's ping, which the pool's pre-ping
    calls (sqlalchemy 2.0: DefaultDialect._do_ping_w_event), skipped inside hot() for a connection recently_ok(). MySQL
    and MariaDB only; once per dialect."""
    dialect = engine.dialect
    if dialect.name not in ("mysql", "mariadb") or getattr(dialect, _MARK, False):
        return False
    ping = dialect.do_ping

    def do_ping(dbapi_connection):
        if _HOT.get() and recently_ok(dbapi_connection):
            reqtimer.count("ping_skipped")
            return True
        t0 = time.perf_counter()
        try:
            return ping(dbapi_connection)
        finally:
            reqtimer.add("ping", time.perf_counter() - t0, count=1)

    dialect.do_ping = do_ping
    setattr(dialect, _MARK, True)
    return True


def lost_before_commit(exc: BaseException) -> bool:
    """A statement (not the COMMIT) failed because the connection was lost."""
    if not isinstance(exc, db_exc.DBConnectionError):
        return False
    return bool(getattr(getattr(exc, "inner_exception", None), "statement", None))


def retry_unsent(fn: Callable[..., Any]) -> Callable[..., Any]:
    """fn (one transaction) run inside hot(); once more outside it, with the ping, when one of its statements failed
    for a lost connection (see the module's text)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            with hot():
                return fn(*args, **kwargs)
        except db_exc.DBConnectionError as e:
            if not lost_before_commit(e):
                raise
            LOG.info("%s: a statement found its connection lost (%s); running it once more on a pinged connection",
                     getattr(fn, "__name__", "a transaction"), e)
        return fn(*args, **kwargs)

    return wrapper

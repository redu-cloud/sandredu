"""Shared fixtures: a fresh database and default config for every test."""

from __future__ import annotations

import os
import uuid

import pytest

from sandredu.conf import CONF


@pytest.fixture
def _database(tmp_path):
    """The test's own database: an SQLite file, or, with SANDREDU_TEST_DB=mysql+pymysql://root:<password>@<address>:<port>,
    one on that server, as the service has it: locks and index hints are written for MariaDB only."""
    server = os.environ.get("SANDREDU_TEST_DB")
    if not server:
        yield f"sqlite:///{tmp_path}/sandredu.db"
        return
    import sqlalchemy
    name = f"t_{uuid.uuid4().hex}"
    with sqlalchemy.create_engine(server, isolation_level="AUTOCOMMIT").connect() as c:
        c.exec_driver_sql(f"CREATE DATABASE {name}")
        yield f"{server}/{name}"
        c.exec_driver_sql("SET lock_wait_timeout = 10")
        c.exec_driver_sql(f"DROP DATABASE {name}")


@pytest.fixture(autouse=True)
def _conf_and_db(tmp_path, monkeypatch, _database):
    import shutil
    import tempfile

    # Unix socket paths must stay under 108 bytes; pytest's tmp_path is too deep for <state>/sandboxes/<uuid>/v.sock
    short = tempfile.mkdtemp(prefix="sr-")
    from sandredu.db import api as db
    from sandredu.common import hoststate, policy
    from sandredu import seam

    CONF([], project="sandredu", default_config_files=[])
    CONF.set_override("auth_strategy", "noauth", group="api")
    CONF.set_override("state_path", short)
    CONF.set_override("connection", _database, group="database")
    # fresh enginefacade per test
    from oslo_db.sqlalchemy import enginefacade
    monkeypatch.setattr(db, "_main", enginefacade.transaction_context())
    monkeypatch.setattr(db, "_configured", False)
    db.configure()
    db.create_schema()
    monkeypatch.setattr(hoststate, "_ROWS", {})        # host rows cached by an earlier test's database
    monkeypatch.setattr(hoststate, "_UP", [0.0, None])  # likewise the hosts that counted as up
    monkeypatch.setattr(hoststate, "_ATTACH", [0.0, None])   # and those of them that report network_attach
    monkeypatch.setattr(hoststate, "_PREPLUG", [0.0, None])  # and those of them that report warm_on_networks
    # no background reads of the hosts into the next test's lists (tests/unit/test_hoststate_fresh.py turns it on)
    monkeypatch.setattr(hoststate, "KEEP_FRESH_S", 0)
    monkeypatch.setattr(hoststate, "_FRESH", {"used": 0.0, "thread": None, "every_s": 2.5})
    from sandredu.api import app as api_app
    monkeypatch.setattr(api_app, "_CALLER_CHECKS", {})       # Neutron's answers kept by [api] caller_check_cache_s
    monkeypatch.setattr(api_app, "_CALLER_REFRESHING", set())  # and their background refreshes
    monkeypatch.setattr(api_app, "_CALLER_ASKED", {})           # and the questions a create asked early
    monkeypatch.setattr(api_app, "_CALLER_AHEAD", {})           # and when each project's were last asked again
    monkeypatch.setattr(api_app, "_CALLER_NEUTRON", None)       # the caller checks' kept adapter
    monkeypatch.setattr(api_app, "_CALLER_NEUTRON_URL", None)   # and Neutron's endpoint
    monkeypatch.setattr(api_app, "_CALLER_CINDER", None)        # the caller's volume reads' kept adapter
    monkeypatch.setattr(api_app, "_CALLER_CINDER_ROOT", None)   # and Cinder's /v3 root
    from sandredu.agent import rpcapi
    monkeypatch.setattr(rpcapi, "_probes", {}, raising=False)   # agent liveness answers cached by an earlier test
    policy.reset()
    seam.reset()
    yield
    shutil.rmtree(short, ignore_errors=True)
    CONF.reset()
    CONF.clear_override("connection", group="database")


@pytest.fixture
def short_tmp():
    """Short temporary directories (Unix socket paths must stay under 108 bytes), removed after the test.

    Tests that used tempfile.mkdtemp directly left VM memory files and disks in /tmp: 303 directories, 26 GiB
    after a day of runs (measured 2026-11-07), which took the host under its disk floor."""
    import pathlib
    import shutil
    import tempfile

    made = []

    def make(prefix: str = "sr-") -> pathlib.Path:
        d = pathlib.Path(tempfile.mkdtemp(prefix=prefix))
        made.append(d)
        return d

    yield make
    for d in made:
        shutil.rmtree(d, ignore_errors=True)


FAILURE_LOG = ".cache/test-failures.log"


def pytest_runtest_logreport(report):
    """Every failure's name, appended to <repository>/.cache/test-failures.log (git-ignored) with the time, so that a
    run whose output was cut still names what failed: on 2026-11-18 a full unit run piped into `tail -1` said only
    "1 failed, 766 passed", and the failure never came back in the runs after (RUNLOG). Never fails a test itself."""
    if not report.failed:
        return
    import datetime
    import pathlib

    log = pathlib.Path(__file__).resolve().parent.parent / FAILURE_LOG
    last = str(report.longrepr).strip().splitlines()[-1][:300] if report.longrepr else ""
    try:
        log.parent.mkdir(exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')} {report.when} "
                    f"{report.nodeid}: {last}\n")
    except OSError:
        pass

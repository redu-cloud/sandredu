"""No ROLLBACK sent for a transaction that already ended (sandredu/db/rollbacks.py, 2 Dec 2026): what PyMySQL sends,
with the server replaced by a recorder."""

import types

import pymysql
import pymysql.connections
import pytest

from sandredu.db import api as db  # noqa: F401  (installs the change, as every process does)
from sandredu.db import rollbacks


class Recorder:
    """A PyMySQL connection that never connects: every command it would send is recorded instead."""

    def __init__(self, monkeypatch, fail=None):
        self.sent = []
        self.fail = fail or set()
        self.conn = pymysql.connections.Connection(defer_connect=True)
        monkeypatch.setattr(self.conn, "_execute_command", self._send, raising=False)
        monkeypatch.setattr(self.conn, "_read_ok_packet", lambda: None, raising=False)
        monkeypatch.setattr(self.conn, "_read_query_result", self._result, raising=False)

    def _result(self, unbuffered=False):
        self.conn._result = types.SimpleNamespace(affected_rows=0, insert_id=0, description=None, rows=(),
                                                  warning_count=0, has_next=False, message=None)
        return 0

    def _send(self, command, sql):
        text = bytes(sql).decode() if isinstance(sql, (bytes, bytearray)) else sql
        self.sent.append(text)
        if text in self.fail:
            raise pymysql.err.OperationalError(2013, "Lost connection to server during query")


def test_installed_once_and_marked():
    assert rollbacks.skip_needless() is True                 # db.api installed it; a second call changes nothing
    assert getattr(pymysql.connections.Connection.rollback, "_sandredu_skip", False)
    assert pymysql.connections.Connection.rollback.__name__ == "rollback"


def test_a_rollback_after_a_commit_or_a_rollback_is_not_sent(monkeypatch):
    r = Recorder(monkeypatch)
    c = r.conn
    c.rollback()                                    # a new connection: sent (nothing says it is clean)
    c.rollback()                                    # nothing since: not sent
    c.query("SELECT 1")
    c.commit()
    c.rollback()                                    # the pool's reset after oslo.db's commit: not sent
    c.query("SELECT 2")
    c.rollback()                                    # a reader's own rollback: sent
    c.rollback()                                    # the pool's reset after it: not sent
    assert r.sent == ["ROLLBACK", "SELECT 1", "COMMIT", "SELECT 2", "ROLLBACK"]


def test_any_statement_or_begin_makes_the_next_rollback_go(monkeypatch):
    r = Recorder(monkeypatch)
    c = r.conn
    c.commit()
    c.begin()
    c.rollback()
    c.commit()
    cur = c.cursor()
    cur.execute("UPDATE t SET a = 1")               # through the cursor, as SQLAlchemy sends statements
    c.rollback()
    c.commit()
    cur.executemany("INSERT INTO t VALUES (%s)", [(1,), (2,)])
    c.rollback()
    assert r.sent == ["COMMIT", "BEGIN", "ROLLBACK", "COMMIT", "UPDATE t SET a = 1", "ROLLBACK", "COMMIT",
                      "INSERT INTO t VALUES (1),(2)", "ROLLBACK"]


@pytest.mark.parametrize("failing", ["COMMIT", "ROLLBACK"])
def test_a_commit_or_rollback_that_failed_leaves_the_next_rollback_to_be_sent(monkeypatch, failing):
    # the server may still hold the transaction: the pool's rollback on return must go out
    r = Recorder(monkeypatch, fail={failing})
    c = r.conn
    c.query("UPDATE t SET a = 1")
    with pytest.raises(pymysql.err.OperationalError):
        (c.commit if failing == "COMMIT" else c.rollback)()
    assert not rollbacks.is_clean(c)
    r.fail.clear()
    c.rollback()
    assert r.sent[-1] == "ROLLBACK" and r.sent.count("ROLLBACK") == (2 if failing == "ROLLBACK" else 1)
    assert rollbacks.is_clean(c)


def test_when_it_became_clean_is_kept_for_the_recent_ping(monkeypatch):
    # db/ping.py (3 Dec 2026) takes a connection clean a moment ago without its ping: the time comes from here
    import time

    r = Recorder(monkeypatch)
    c = r.conn
    assert rollbacks.clean_at(c) is None                      # new: no mark
    before = time.monotonic()
    c.commit()
    at = rollbacks.clean_at(c)
    assert at is not None and before <= at <= time.monotonic()
    c.query("SELECT 1")
    assert rollbacks.clean_at(c) is None                      # a statement since
    c.rollback()                                              # sent: clean again, later
    assert rollbacks.clean_at(c) >= at
    later = rollbacks.clean_at(c)
    c.rollback()                                              # not sent: the time stays the last real end's
    assert rollbacks.clean_at(c) == later
    r.fail.add("COMMIT")
    c.query("UPDATE t SET a = 1")
    with pytest.raises(pymysql.err.OperationalError):
        c.commit()
    assert rollbacks.clean_at(c) is None                      # a failed COMMIT: not clean


def test_a_commit_is_always_sent(monkeypatch):
    r = Recorder(monkeypatch)
    c = r.conn
    c.commit()
    c.commit()
    assert r.sent == ["COMMIT", "COMMIT"]


def test_each_commit_and_rollback_sent_is_timed_and_counted_for_the_request_and_one_not_sent_counted(monkeypatch):
    """redu's speed plan of 4 Dec 2026, its timers: COMMIT and ROLLBACK are not cursor statements, so the request's db
    phase never had them (common/reqtimer.py)."""
    from sandredu.common import reqtimer

    r = Recorder(monkeypatch, fail={"COMMIT"})
    c = r.conn
    reqtimer.begin()
    try:
        c.rollback()                                    # a new connection: sent
        c.rollback()                                    # nothing since: not sent
        c.query("SELECT 1")
        with pytest.raises(pymysql.err.OperationalError):
            c.commit()                                  # a COMMIT that failed is timed and counted too
        r.fail.clear()
        c.query("SELECT 2")
        c.commit()
        c.rollback()                                    # the pool's reset after it: not sent
        n, ms = reqtimer.db_counts(), reqtimer.parts()
    finally:
        reqtimer.end()
    assert (n["commit"], n["rollback"], n["rollback_unsent"]) == (2, 1, 2), n
    assert ms["commit"] >= 0 and ms["rollback"] >= 0
    assert r.sent == ["ROLLBACK", "SELECT 1", "COMMIT", "SELECT 2", "COMMIT"]
    # outside a request nothing is counted, and what is sent is the same
    c.query("SELECT 3")
    c.commit()
    assert reqtimer.db_counts() == {} and r.sent[-2:] == ["SELECT 3", "COMMIT"]

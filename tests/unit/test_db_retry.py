"""Database writes survive deadlocks, and a warm claim that found every warm VM locked tries again.

The deadlock was measured on MariaDB 10.11 (the 2025.1 test cloud, 2026-11-07): in a 10-wide burst one create
answered 500 with "Deadlock found when trying to get lock". The claim retry is defensive."""

from oslo_db import exception as db_exc
from sqlalchemy import sql
from sqlalchemy.engine import Connection

from sandredu.common import context
from sandredu.db import api as db


def _warm(n=1):
    ctx = context.get_admin_context()
    for _ in range(n):
        db.sandbox_create(ctx, {"template_id": "t1", "engine": "fake", "host": "node1", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 4, "status": "warm"})
    return ctx


def _deadlock_once(monkeypatch, table="sandboxes"):
    """The first UPDATE of `table` raises DBDeadlock, as oslo.db reports MySQL error 1213. Injected where every
    statement passes (Connection.execute), ORM sessions and the statements built once on Core connections alike."""
    real = Connection.execute
    seen = {"updates": 0}

    def execute(self, statement, *a, **kw):
        if isinstance(statement, sql.Update) and statement.table.name == table:
            seen["updates"] += 1
            if seen["updates"] == 1:
                raise db_exc.DBDeadlock("(1213, 'Deadlock found when trying to get lock; try restarting transaction')")
        return real(self, statement, *a, **kw)

    monkeypatch.setattr(Connection, "execute", execute)
    return seen


def test_a_deadlocked_claim_is_run_again(monkeypatch):
    ctx = _warm()
    seen = _deadlock_once(monkeypatch)
    row = db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1", "user_id": "u1"})
    assert row is not None and row["status"] == "claiming" and row["project_id"] == "p1"
    assert seen["updates"] == 2                     # the first transaction was rolled back and run again


def test_a_deadlocked_update_is_run_again(monkeypatch):
    ctx = _warm()
    sid = db.sandbox_list(ctx, include_warm=True)[0]["id"]
    seen = _deadlock_once(monkeypatch)
    row = db.sandbox_update(ctx, sid, {"status": "deleting"}, expected_status=["warm"])
    assert row["status"] == "deleting" and seen["updates"] == 2


def test_a_claim_that_found_the_warm_vms_locked_tries_again(monkeypatch):
    ctx = _warm()
    real = db._claim_warm_once
    calls = []

    def once(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            return None, True                       # every warm VM was locked by claims still in flight
        return real(*a, **kw)

    monkeypatch.setattr(db, "_claim_warm_once", once)
    row = db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1"})
    assert row is not None and len(calls) == 2


def test_a_claim_gives_up_when_the_warm_vms_stay_locked(monkeypatch):
    ctx = _warm()
    calls = []

    def once(*a, **kw):
        calls.append(1)
        return None, True

    monkeypatch.setattr(db, "_claim_warm_once", once)
    assert db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1"}) is None
    assert len(calls) == db.CLAIM_ATTEMPTS          # bounded: then the create takes the cold path


def test_no_warm_vm_means_no_retry(monkeypatch):
    ctx = context.get_admin_context()
    real = db._claim_warm_once
    calls = []

    def once(*a, **kw):
        calls.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(db, "_claim_warm_once", once)
    assert db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1"}) is None
    assert len(calls) == 1


def test_a_lock_wait_timeout_is_not_retried(monkeypatch):
    # oslo.db reports MySQL error 1205 as DBDeadlock as well; it has already waited innodb_lock_wait_timeout
    import pytest
    ctx = _warm()
    sid = db.sandbox_list(ctx, include_warm=True)[0]["id"]
    real = Connection.execute
    seen = {"updates": 0}

    def execute(self, statement, *a, **kw):
        if isinstance(statement, sql.Update) and statement.table.name == "sandboxes":
            seen["updates"] += 1
            raise db_exc.DBDeadlock("(pymysql.err.OperationalError) (1205, 'Lock wait timeout exceeded; "
                                    "try restarting transaction')")
        return real(self, statement, *a, **kw)

    monkeypatch.setattr(Connection, "execute", execute)
    with pytest.raises(db_exc.DBDeadlock):
        db.sandbox_update(ctx, sid, {"status": "deleting"}, expected_status=["warm"])
    assert seen["updates"] == 1

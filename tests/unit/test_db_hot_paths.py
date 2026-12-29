"""The create and command paths' statements, built once and run on Core connections (2 Dec 2026): the same SQL as
the ORM forms they replace, and rows with the keys and values to_dict() gives for the ORM object."""

import contextlib
import datetime
import re
import types

import pytest
from sqlalchemy import false, select
from sqlalchemy.dialects import mysql

from sandredu.common import context, exception
from sandredu.db import api as db, models


def _warm(ctx, **kw):
    values = {"template_id": "t1", "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 512, "disk_gb": 4,
              "status": "warm", "decision": {"warm": True, "elastic": {"max_vcpus": 2}, "image_generation": 3}}
    values.update(kw)
    return db.sandbox_create(ctx, values)


def _sql(stmt) -> str:
    """The statement as MariaDB gets it, with its bind names left out (they differ between the two forms)."""
    s = str(stmt.compile(dialect=mysql.dialect()))
    return re.sub(r"__\[POSTCOMPILE_\w+\]", "?", re.sub(r"%\(\w+\)s", "?", s))


def test_the_claim_select_is_the_one_the_orm_built():
    # since 2 Dec 2026 (second change that day) the locking SELECT reads the whole row, through the warm claim's index
    # named on MySQL and MariaDB; the plain read of a claim that took none reads the id only
    S = models.Sandbox
    hint = "FORCE INDEX (sandboxes_warm_net_idx)"
    for hosts in (None, ["node1", "node2"]):
        for preplugged in (False, True):
            for cols in (S, S.id):
                q = select(cols).with_hint(S.__table__, hint, "mysql").where(
                    S.status == "warm", S.template_id == "t1", S.vcpus == 1, S.memory_mb == 512).limit(1)
                # a warm VM already on a project's network ([seam] warm_on_networks): its project, network and
                # groups; every other claim: only one built for no project
                q = q.where(S.warm_project_id == "p1", S.network_id == "n1", S.warm_groups == "g") if preplugged \
                    else q.where(S.warm_project_id.is_(None))
                if hosts:
                    q = q.where(S.host.in_(hosts))
                if cols is S:
                    assert _sql(q.with_for_update(skip_locked=True)) == \
                        _sql(db._sb_pick_stmt(True, bool(hosts), preplugged=preplugged))
                else:
                    assert _sql(q) == _sql(db._sb_pick_stmt(True, bool(hosts), seen=True, preplugged=preplugged))
    sql = _sql(db._sb_pick_stmt(True, True))
    assert "FOR UPDATE SKIP LOCKED" in sql and f"FROM sandboxes {hint}" in sql
    # the dialect named mariadb (a mariadb:// URL) gets it too; SQLite none
    md = mysql.dialect()
    md.name = "mariadb"
    assert hint in str(db._sb_pick_stmt(True, False).compile(dialect=md))
    from sqlalchemy.dialects import sqlite
    assert "INDEX" not in str(db._sb_pick_stmt(False, True).compile(dialect=sqlite.dialect()))


def test_the_pick_with_the_count_is_the_pick_and_the_usage_select():
    # decision P40 (a), 3 Dec 2026: the same pick (its index named, its lock, its limit) with _USAGE's four values in
    # ONE scalar subquery of an alias (one read of the project's rows), counting exactly the rows _USAGE counts
    for hosts in (False, True):
        for preplugged in (False, True):
            plain = " ".join(_sql(db._sb_pick_stmt(True, hosts, preplugged=preplugged)).split())
            sql = " ".join(_sql(db._sb_pick_stmt(True, hosts, preplugged=preplugged, usage=True)).split())
            head, sep, tail = sql.partition(" FROM sandboxes FORCE INDEX")
            assert sep and plain.partition(" FROM sandboxes FORCE INDEX")[2] == tail
            assert tail.endswith("FOR UPDATE SKIP LOCKED")
            assert head.count("(SELECT ") == 1 and head.count("FROM sandboxes AS usage_sb WHERE") == 1
            assert "FORCE INDEX" not in head and f") AS {db.USAGE_LABEL}" in head
            for value in ("count(*)", "sum(usage_sb.vcpus)", "sum(usage_sb.memory_mb)", "sum(usage_sb.disk_gb)"):
                assert head.count(value) == 1, value
            where = " ".join(_sql(db._USAGE).split()).split(" WHERE ", 1)[1].replace("sandboxes.", "usage_sb.")
            assert head.count(where) == 1, (head, where)


def test_the_packed_usage_reads_back_as_project_usage_counts_it():
    class Row:
        usage_packed = "5,10,5120,15"
    assert db._usage_of(Row()) == {"sandboxes": 5, "sandbox_vcpus": 10, "sandbox_memory_mb": 5120,
                                   "sandbox_disk_gb": 15}
    Row.usage_packed = "0,0,0,0"
    assert db._usage_of(Row()) == {"sandboxes": 0, "sandbox_vcpus": 0, "sandbox_memory_mb": 0, "sandbox_disk_gb": 0}


def test_the_index_the_claim_names_is_the_models_and_the_migrations():
    # FORCE INDEX names an index MariaDB must have: an unknown one fails every claim (error 1176)
    import pathlib

    idx = {i.name: [c.name for c in i.columns] for i in models.Sandbox.__table__.indexes}
    versions = pathlib.Path(db.__file__).parent / "migration" / "versions"
    for name, made_by in ((db.WARM_INDEX, "0017_sandbox_warm_networks.py"), (db.WARM_HOST_INDEX, "0018_snapshot_copies.py")):
        assert name in idx and idx[name][:5] == ["status", "template_id", "vcpus", "memory_mb", "warm_project_id"]
        assert f'"{name}"' in (versions / made_by).read_text()
    assert idx[db.WARM_HOST_INDEX][5:] == ["host"]               # a pick on one host is one range of it: one row locked


def test_a_claim_is_one_select_and_one_update(monkeypatch):
    # the row comes with the pick: no read by primary key after it (one round trip less, 2 Dec 2026); with a usage
    # check, its count comes with the pick too (decision P40 (a), 3 Dec 2026: before, a SELECT of its own first)
    from sqlalchemy import event

    ctx = context.get_admin_context()
    _warm(ctx)
    seen = []
    engine = db.get_engine()

    def log(conn, cursor, statement, *a):
        if statement.split()[0].upper() != "BEGIN":         # oslo.db's own BEGIN on SQLite only
            seen.append(statement.split()[0].upper())

    event.listen(engine, "before_cursor_execute", log)
    try:
        assert db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1", "decision": {}}) is not None
        assert seen == ["SELECT", "UPDATE"], seen
        _warm(ctx)
        seen.clear()
        counted = []
        claimed = db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1", "decision": {}},
                                        usage_check=counted.append)
        assert claimed is not None
        assert seen == ["SELECT", "UPDATE"], seen
    finally:
        event.remove(engine, "before_cursor_execute", log)
    # the usage as project_usage counts it, before the claim: p1 held the first claim's VM
    assert counted == [{"sandboxes": 1, "sandbox_vcpus": 1, "sandbox_memory_mb": 512, "sandbox_disk_gb": 4}]
    assert counted[0] != db.project_usage(ctx, "p1")          # now two
    # the count's columns are not in the claimed row
    assert not set(db.USAGE_LABELS) & set(claimed)
    assert claimed == {**db.sandbox_get(ctx, claimed["id"]), **{k: claimed[k] for k in ("claimed_at",)}}


def _statements(run):
    from sqlalchemy import event
    seen, engine = [], db.get_engine()

    def log(conn, cursor, statement, *a):
        if statement.split()[0].upper() != "BEGIN":         # oslo.db's own BEGIN on SQLite only
            seen.append(statement.split()[0].upper())
    event.listen(engine, "before_cursor_execute", log)
    try:
        return run(), seen
    finally:
        event.remove(engine, "before_cursor_execute", log)


def test_a_claim_that_chooses_its_host_makes_one_read_more():
    # [seam] place_by_cpu: what runs on each host and where the warm VMs are, then the pick on one host and the write
    ctx, now = context.get_admin_context(), db._now()
    for host in ("node1", "node2", "node3", "node4"):
        db.host_upsert(ctx, host, {})
        _warm(ctx, host=host, **({"template_id": "t2"} if host == "node4" else {}))
    for i, (host, vcpus, ago) in enumerate((("node1", 2, 600), ("node1", 1, 1), ("node4", 8, 1))):
        db.sandbox_create(ctx, {"id": f"r{i}", "template_id": "t9", "engine": "fake", "host": host, "vcpus": vcpus,
                                "memory_mb": 1, "disk_gb": 1, "status": "running", "project_id": "p2",
                                "claimed_at": now - datetime.timedelta(seconds=ago)})
    loads, counted = [], []

    def order(load, have, any_that_does=False):
        any_that_does or loads.append((load, have))
        return [h for h in ("node4", "node3", "node2", "node1") if h in have]

    def claim(template="t1"):
        return db.sandbox_claim_warm(ctx, template, 1, 512, {"project_id": "p1", "decision": {}}, hosts=["node1", "node2", "node4"],
                                     usage_check=counted.append, order=order)
    row, seen = _statements(claim)
    assert row["host"] == "node2" and seen == ["SELECT", "SELECT", "UPDATE"], seen
    # node4 has no warm VM of this shape, node3 is not up
    assert loads == [({"node1": (3, 1), "node2": (0, 0), "node3": (0, 0), "node4": (8, 8)}, {"node1", "node2"})] and len(counted) == 1
    row, seen = _statements(claim)
    assert row["host"] == "node1" and loads[1][0]["node2"] == (1, 1) and len(counted) == 2      # sees the one before it
    # none left there: known from the count, no pick, no check
    row, seen = _statements(claim)
    assert row is None and seen == ["SELECT"] and len(counted) == 2


def test_the_quota_is_asked_on_whichever_host_has_the_vm(monkeypatch):
    # another claim holds the first host's warm VM: the next host's is not given without a check
    ctx, asked, picks, real = context.get_admin_context(), [], [], db._sb_pick_stmt
    for host in ("node1", "node2"):
        db.host_upsert(ctx, host, {})
        second = _warm(ctx, host=host)["id"]

    def pick(*a, **kw):
        picks.append(1)
        return real(*a, **kw).where(false()) if len(picks) == 1 else real(*a, **kw)

    def over(usage):
        asked.append(usage)
        raise exception.QuotaExceeded(reason="the test says so")
    monkeypatch.setattr(db, "_sb_pick_stmt", pick)
    with pytest.raises(exception.QuotaExceeded):
        db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1"}, usage_check=over, order=lambda *a: ["node1", "node2"])
    assert len(picks) == 2 and len(asked) == 1 and db.sandbox_get(ctx, second)["status"] == "warm"


def test_a_claim_on_a_projects_network_chooses_its_host_among_its_own():
    ctx = context.get_admin_context()
    own = {"warm_project_id": "p1", "network_id": "n1", "warm_groups": db.groups_key(None)}
    _warm(ctx, host="node1")
    _warm(ctx, host="node1", **{**own, "warm_project_id": "p2"})
    _warm(ctx, host="node2", **own)

    def claim():
        return db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1"}, preplugged={"network_id": "n1", "groups": None},
                                     order=lambda load, have, *a: sorted(have))
    assert claim()["host"] == "node2" and claim() is None
    # nor does a claim on the sandbox network see those
    row = db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p2"}, order=lambda load, have, *a: sorted(have))
    assert row["host"] == "node1" and row["warm_project_id"] is None


def test_the_pick_on_one_host_reads_its_own_index_and_locks_that_host():
    def sql(**kw):
        return " ".join(_sql(db._sb_pick_stmt(True, True, one=True, **kw)).split())
    plain, alone = sql(), sql(alone=True)
    assert f"FROM sandboxes FORCE INDEX ({db.WARM_HOST_INDEX}) WHERE" in plain and "sandboxes.host = %s" in plain
    assert " IN " not in plain and plain.endswith("LIMIT %s FOR UPDATE SKIP LOCKED")
    assert f"FROM hosts INNER JOIN sandboxes FORCE INDEX ({db.WARM_HOST_INDEX}) ON hosts.name = sandboxes.host WHERE" in alone
    assert alone.partition(" WHERE ")[2] == plain.partition(" WHERE ")[2] and "hosts." not in alone.partition(" FROM ")[0]
    # a project's own set too: read through the index without a host, one claim locked every host's of that project
    assert f"FORCE INDEX ({db.WARM_HOST_INDEX})" in sql(preplugged=True) and f") AS {db.USAGE_LABEL}" in sql(usage=True, alone=True)


def test_a_claim_tries_the_best_hosts_for_itself_and_then_shares_any_that_has_the_cpu(monkeypatch):
    # as on MariaDB: the count sees the warm VMs, the locking pick passes over those that other claims hold
    names, shared, tried = [f"n{i}" for i in range(6)], db._sb_pick_stmt(True, False, one=True), []

    def order(load, have, any_that_does=False):
        return [n for n in (names[::-1] if any_that_does else names) if n in have]

    def one(rows, order=order):
        class Conn:
            dialect = mysql.dialect()

            def execute(self, stmt, params=None):
                if stmt is not db._claim_hosts_stmt(False):
                    tried.append((params["host"], stmt is not shared))
                return types.SimpleNamespace(all=lambda: rows if stmt is db._claim_hosts_stmt(False) else [])
        writer = types.SimpleNamespace(connection=types.SimpleNamespace(using=lambda ctx: contextlib.nullcontext(Conn())))
        monkeypatch.setattr(db, "_main", types.SimpleNamespace(writer=writer))
        tried.clear()
        return db._claim_warm_once(None, "t1", 1, 512, {"project_id": "p1"}, None, order=order)
    # none on n1: a host without a warm VM is not asked
    assert one([(n, 2, 0, n != "n1") for n in names]) == (None, True)
    assert db.CLAIM_ALONE == 4 and tried == [(n, True) for n in ("n0", "n2", "n3", "n4")] + [
        (n, False) for n in ("n5", "n4", "n3", "n2", "n0")]
    # it tries again only while a warm VM it counted is held, and not for one the order leaves where it is
    assert one([("n0", 2, 0, 0)]) == (None, False) and tried == []
    assert one([("n0", 2, 0, 1)], lambda *a: []) == (None, False) and tried == []


def test_how_long_a_claim_waits_before_it_tries_again(monkeypatch):
    waits = []
    monkeypatch.setattr(db, "_claim_warm_once", lambda *a, **kw: (None, True))
    monkeypatch.setattr(db.time, "sleep", waits.append)
    monkeypatch.setattr(db.random, "uniform", lambda a, b: b)
    for order in (None, lambda load: []):
        assert db.sandbox_claim_warm(context.get_admin_context(), "t1", 1, 512, {"project_id": "p1"}, order=order) is None
    assert [round(w * 1000, 1) for w in waits] == [10, 20, 30, 40, 3, 6, 9, 12]


def test_the_folded_count_is_the_one_project_usage_makes():
    # every status the count holds and none it does not, other projects' rows apart, on the same project's pick
    ctx = context.get_admin_context()
    _warm(ctx)
    from sandredu.db import models
    from sandredu.db.api import _main
    with _main.writer.using(ctx) as session:
        for i, status in enumerate(("claiming", "building", "running", "paused", "suspended", "deleted", "error",
                                    "warm")):
            session.add(models.Sandbox(id=f"u{i}", template_id="t9", engine="fake", vcpus=2, memory_mb=1024,
                                       disk_gb=3, status=status, project_id="p7", created_at=db._now()))
        session.add(models.Sandbox(id="other", template_id="t9", engine="fake", vcpus=4, memory_mb=4096, disk_gb=9,
                                   status="running", project_id="p8", created_at=db._now()))
    counted = []
    assert db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p7", "decision": {}},
                                 usage_check=counted.append) is not None
    assert counted == [{"sandboxes": 5, "sandbox_vcpus": 10, "sandbox_memory_mb": 5120, "sandbox_disk_gb": 15}]
    assert counted[0]["sandboxes"] + 1 == db.project_usage(ctx, "p7")["sandboxes"]


def test_a_claim_that_finds_no_warm_vm_checks_nothing():
    # none of the shape: the check does not run here, the caller counts apart (quota.ClaimCheck.ran false)
    counted = []
    assert db.sandbox_claim_warm(context.get_admin_context(), "t-none", 1, 512, {"project_id": "p1"},
                                 usage_check=counted.append) is None
    assert counted == []


def test_the_check_goes_to_the_attempt_that_finds_a_warm_vm(monkeypatch):
    # every warm VM held by claims in flight: the first attempt checked nothing, so the next one carries the check
    calls = []

    def attempts(ctx, template_id, vcpus, memory_mb, values, hosts, net=None, usage_check=None, order=None):
        calls.append(usage_check)
        if len(calls) < 3:
            return None, True                    # all held: nothing taken, nothing checked
        usage_check({"sandboxes": 0})
        return {"id": "s1"}, False

    monkeypatch.setattr(db, "_claim_warm_once", attempts)
    monkeypatch.setattr(db.time, "sleep", lambda s: None)
    counted = []
    assert db.sandbox_claim_warm(context.get_admin_context(), "t1", 1, 512, {"project_id": "p1"},
                                 usage_check=counted.append) == {"id": "s1"}
    assert len(calls) == 3 and all(c is not None for c in calls)
    assert counted == [{"sandboxes": 0}]


def test_a_usage_check_that_refuses_claims_nothing():
    import pytest

    from sandredu.common import exception
    ctx = context.get_admin_context()
    sid = _warm(ctx)["id"]

    def over(usage):
        raise exception.QuotaExceeded(reason="over")

    with pytest.raises(exception.QuotaExceeded):
        db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1", "decision": {}}, usage_check=over)
    row = db.sandbox_get(ctx, sid)
    assert row["status"] == "warm" and row["project_id"] is None and row["claimed_at"] is None


def test_a_usage_check_runs_once_when_the_claim_tries_again(monkeypatch):
    # a claim that found every warm VM held by claims in flight tries again; the quota was counted by the first try
    calls = []

    def once(ctx, template_id, vcpus, memory_mb, values, hosts, net=None, usage_check=None, order=None):
        calls.append(usage_check)
        if usage_check is not None:
            usage_check({"sandboxes": 0})
        return None, True

    monkeypatch.setattr(db, "_claim_warm_once", once)
    monkeypatch.setattr(db.time, "sleep", lambda s: None)
    counted = []
    assert db.sandbox_claim_warm(context.get_admin_context(), "t1", 1, 512, {"project_id": "p1"},
                                 usage_check=counted.append) is None
    assert len(calls) == db.CLAIM_ATTEMPTS and calls[0] is not None and calls[1:] == [None] * (len(calls) - 1)
    assert counted == [{"sandboxes": 0}]


def test_the_usage_select_is_the_one_the_orm_built():
    from sqlalchemy import func
    S = models.Sandbox
    q = (select(func.count(), func.coalesce(func.sum(S.vcpus), 0), func.coalesce(func.sum(S.memory_mb), 0),
                func.coalesce(func.sum(S.disk_gb), 0))
         .where(S.project_id == "p1", S.status.in_(["claiming", "building", "running", "paused", "suspended"])))
    assert _sql(q) == _sql(db._USAGE)


def test_a_claimed_row_is_the_row_as_read_back():
    ctx = context.get_admin_context()
    _warm(ctx)
    ends = datetime.datetime(2026, 12, 2, 12, 0, 0, 123456)
    row = db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1", "user_id": "u1", "name": "n",
                                                    "timeout_s": 900, "expires_at": ends,
                                                    "metadata": {"k": "v"},
                                                    "decision": {"size": {"vcpus": 1}, "path": ("warm",)}})
    assert row is not None
    fresh = db.sandbox_get(ctx, row["id"])
    assert row == fresh
    assert set(row) == set(fresh) and "metadata" in row and "metadata_" not in row
    assert row["status"] == "claiming" and row["metadata"] == {"k": "v"}
    # the warm VM's own record kept under "built", and JSON as a read gives it (a tuple comes back a list)
    assert row["decision"]["built"] == {"elastic": {"max_vcpus": 2}, "image_generation": 3}
    assert row["decision"]["path"] == ["warm"]


def test_an_update_answers_the_row_as_read_back_and_checks_the_status():
    import pytest

    from sandredu.common import exception
    ctx = context.get_admin_context()
    sid = _warm(ctx)["id"]
    row = db.sandbox_update(ctx, sid, {"status": "deleting", "metadata": {"a": 1}}, expected_status=["warm"])
    assert row == db.sandbox_get(ctx, sid, include_deleted=True) and row["metadata"] == {"a": 1}
    assert db.sandbox_update(ctx, sid, {"timings": {"x": 1}}, return_row=False) is None
    assert db.sandbox_get(ctx, sid)["timings"] == {"x": 1}
    with pytest.raises(exception.Conflict):
        db.sandbox_update(ctx, sid, {"status": "running"}, expected_status=["warm"])
    with pytest.raises(exception.SandboxNotFound):
        db.sandbox_update(ctx, "no-such-sandbox", {"status": "running"}, expected_status=["warm"])


def test_statements_are_built_once():
    ctx = context.get_admin_context()
    _warm(ctx)
    _warm(ctx)
    db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1", "decision": {"path": "warm"}}, hosts=["node1"])
    picks, updates = len(db._SB_PICKS), len(db._SB_UPDATES)
    db.sandbox_claim_warm(ctx, "t1", 1, 512, {"project_id": "p1", "decision": {"path": "warm"}}, hosts=["node1"])
    assert (len(db._SB_PICKS), len(db._SB_UPDATES)) == (picks, updates)


def test_a_datetime_is_written_as_the_whole_second_mariadb_keeps():
    class Conn:
        class dialect:
            name = "mariadb"

    t = datetime.datetime(2026, 12, 2, 11, 0, 0, 900000)
    out = db._as_written(Conn, {"claimed_at": t, "name": "x", "decision": {"t": "keep"}})
    assert out == {"claimed_at": datetime.datetime(2026, 12, 2, 11, 0, 0), "name": "x", "decision": {"t": "keep"}}
    Conn.dialect.name = "sqlite"
    assert db._as_written(Conn, {"claimed_at": t})["claimed_at"] == t


def test_hosts_read_as_before():
    import pytest

    from sandredu.common import exception
    ctx = context.get_admin_context()
    db.host_upsert(ctx, "node2", {"capacity": {"network_attach": True}})
    db.host_upsert(ctx, "node1", {"capacity": {"volume_slots": {"fake": 2}}})
    rows = db.host_list(ctx)
    assert [h["name"] for h in rows] == ["node1", "node2"]
    assert rows[0]["capacity"] == {"volume_slots": {"fake": 2}}
    for h in rows:
        assert h == db.host_get(ctx, h["name"])
    with pytest.raises(exception.NotFound):
        db.host_get(ctx, "no-such-host")

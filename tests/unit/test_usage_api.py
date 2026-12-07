"""Usage kept in the database and read over the API (decision D14, item 3; migration 0014).

Each usage tick of the agent sends its sandboxes' totals to the conductor (a cast signed like its reports), and its
destroy sends the owner process's last reading (final): the conductor writes them to sandbox_usage, where
GET /v1/sandboxes/{id}/usage and GET /v1/usage?since= read them. Totals are cumulative since the claim and only ever
grow, so they stay right across an agent restart, readings that arrive late or twice, two agents at once, a suspend and
wake, and the sandbox's delete and its row's purge. The sandbox.usage notifications stay as they were."""

import datetime
import itertools
import time

import pytest
from oslo_db import exception as db_exc

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)
from tests.unit.test_usage import _sandbox, _shim, _template, cpu, sent  # noqa: F401  (cpu, sent are fixtures)

FIELDS = {"sandbox_id", "project_id", "user_id", "since", "at", "final", "vcpus", "memory_mb", "cpu_seconds",
          "paused_seconds", "suspended_seconds", "wall_seconds"}


def _get(stack, sid, project="p1", roles="member,reader"):
    return call(stack["app"], "GET", f"/v1/sandboxes/{sid}/usage", project=project, roles=roles)


def _list(stack, query="", project="p1", roles="member,reader"):
    return call(stack["app"], "GET", "/v1/usage" + query, project=project, roles=roles)


def _usage(stack, sid):
    st, body = _get(stack, sid)
    assert st == 200, body
    return body["usage"]


def _row(sid):
    return db.usage_get(context.get_admin_context(), sid)


def _iso(t: datetime.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _reading(sid, at, cpu_s, wall_s, project="p1", final=False, paused=0.0, suspended=0.0,
             since="2026-11-19T00:00:00.000Z"):
    return {"sandbox_id": sid, "project_id": project, "user_id": "alice", "since": since,
            "at": at, "final": final, "cpu_seconds": cpu_s, "paused_seconds": paused, "suspended_seconds": suspended,
            "wall_seconds": wall_s}


def _record(stack, readings, host="node1"):
    return stack["conductor"].record_usage(context.get_admin_context(), {"name": host, "usage": readings})


# -- what the routes answer ----------------------------------------------------------------------------------------
def test_a_new_sandbox_has_zeros_read_at_its_claim_then_each_tick_s_totals(stack, cpu):
    _template(stack)
    sid = _sandbox(stack)
    u = _usage(stack, sid)
    assert set(u) == FIELDS
    assert (u["sandbox_id"], u["project_id"], u["user_id"], u["final"]) == (sid, "p1", "alice", False)
    assert (u["vcpus"], u["memory_mb"], u["cpu_seconds"], u["wall_seconds"]) == (1, 512, 0.0, 0.0)
    assert u["since"] == u["at"] and u["since"].endswith("Z")         # nothing read since the claim yet
    cpu["s"] = 112.5                                                  # claimed at 100
    assert stack["agent"].emit_usage() == 1
    u = _usage(stack, sid)
    shim = _shim(stack, sid).usage()
    assert u["cpu_seconds"] == 12.5 and u["final"] is False and u["since"] == shim["since"]
    assert u["at"] >= u["since"] and u["wall_seconds"] > 0
    assert _row(sid)["host"] == "node1"
    st, body = _get(stack, sid, roles="reader")                       # a reader of the project may read it
    assert st == 200, body


def test_another_project_s_sandbox_and_an_unknown_one_are_not_found(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _get(stack, sid, project="p2")[0] == 404
    assert _get(stack, "00000000-0000-0000-0000-000000000000")[0] == 404
    warm = [r["id"] for r in db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)]
    assert warm and _get(stack, warm[0], roles="admin,member,reader")[0] == 404   # a warm VM belongs to nobody
    st, body = _get(stack, sid, project="p2", roles="admin,member,reader")         # an admin reads any project's
    assert st == 200 and body["usage"]["project_id"] == "p1"


def test_the_sandbox_usage_notifications_stay_as_they_were(stack, cpu, sent):
    _template(stack)
    _sandbox(stack)
    cpu["s"] = 101.0
    stack["agent"].emit_usage()
    payload = [p for k, p in sent if k == "usage"][-1]
    assert set(payload) == {"sandbox_id", "final", "project_id", "user_id", "since", "at", "state", "cpu_seconds",
                            "paused_seconds", "suspended_seconds", "wall_seconds", "period"}
    assert set(payload["period"]) == {"start", "end", "cpu_seconds", "paused_seconds", "suspended_seconds",
                                      "wall_seconds"}


# -- totals that stay right ----------------------------------------------------------------------------------------
def test_totals_stay_right_across_an_agent_restart_and_readings_that_come_late_or_twice(stack, cpu):
    _template(stack)
    sid = _sandbox(stack)
    agent = stack["agent"]
    cpu["s"] = 110.0
    agent.emit_usage()
    early = _shim(stack, sid).usage()                 # a reading whose cast the broker holds across the restart
    # what an agent restart loses: its memory of the last readings and of the finals sent. The owner processes outlive
    # it (docs/decisions.md P9) and keep the totals since the claim
    agent._usage_last.clear()
    agent._usage_finals.clear()
    time.sleep(0.01)                                  # a later millisecond for its `at`
    cpu["s"] = 115.0
    agent.emit_usage()
    assert _usage(stack, sid)["cpu_seconds"] == 15.0
    assert _record(stack, [{**early, "sandbox_id": sid}]) == {"updated": 1}    # late: changes nothing
    assert _record(stack, [{**early, "sandbox_id": sid}]) == {"updated": 1}    # and again
    u = _usage(stack, sid)
    assert u["cpu_seconds"] == 15.0 and u["at"] > early["at"]


def test_two_agents_readings_in_any_order_end_at_the_largest_totals(stack):
    """Two agents racing (an old and a new one around a restart, or two conductors taking two casts): whatever order
    the readings reach the database in, each total ends at its largest and `at` at the latest."""
    _template(stack)
    sid = _sandbox(stack)
    readings = [_reading(sid, "2026-11-19T10:00:10.000Z", 5.0, 10.0),
                _reading(sid, "2026-11-19T10:00:12.000Z", 7.0, 12.0, paused=1.0),
                _reading(sid, "2026-11-19T10:00:11.000Z", 6.0, 11.0),
                _reading(sid, "2026-11-19T10:00:12.000Z", 7.0, 12.0, paused=1.0)]
    ctx = context.get_admin_context()
    for order in itertools.permutations(readings):
        with db._main.writer.using(ctx) as session:
            session.query(db.models.SandboxUsage).delete()
        for r in order:
            assert _record(stack, [r]) in ({"inserted": 1}, {"updated": 1})
        row = _row(sid)
        assert (row["cpu_seconds"], row["wall_seconds"], row["paused_seconds"]) == (7.0, 12.0, 1.0), order
        assert _iso(row["at"]) == "2026-11-19T10:00:12.000Z"
    # a reading without the CPU time (no VMM process to read) keeps the stored one
    assert _record(stack, [_reading(sid, "2026-11-19T10:00:13.000Z", None, 13.0)]) == {"updated": 1}
    assert _row(sid)["cpu_seconds"] == 7.0 and _row(sid)["wall_seconds"] == 13.0


def test_two_first_readings_at_once_insert_one_row(stack, monkeypatch):
    # the second insert of a first reading (another conductor inserted it at the same moment) runs again as an update
    _template(stack)
    sid = _sandbox(stack)
    real = db._usage_record_once
    calls = []

    def racing(ctx, host, entry, final):
        calls.append(1)
        if len(calls) == 1:
            real(ctx, host, {**entry, "cpu_seconds": 1.0}, final)          # the other conductor's insert
            raise db_exc.DBDuplicateEntry(columns=["sandbox_id"])
        return real(ctx, host, entry, final)

    monkeypatch.setattr(db, "_usage_record_once", racing)
    assert db.usage_record(context.get_admin_context(), "node1",
                           _reading(sid, "2026-11-19T10:00:00.000Z", 3.0, 4.0)) == "updated"
    assert _row(sid)["cpu_seconds"] == 3.0


def test_totals_stay_right_across_a_suspend_and_its_wake(stack, cpu):
    from tests.unit.test_suspend import _action

    _template(stack)
    sid = _sandbox(stack)
    cpu["s"] = 110.0                                  # 10 s of CPU, then the suspend ends that VM
    assert _action(stack, sid, "suspend")[0] == 200
    time.sleep(0.2)
    stack["agent"].emit_usage()
    u = _usage(stack, sid)
    assert u["cpu_seconds"] == 10.0 and u["suspended_seconds"] >= 0.2 and u["paused_seconds"] >= 0.2
    cpu["s"] = 0.0                                    # the new VM's process counts from its own start
    assert _action(stack, sid, "resume")[0] == 200
    cpu["s"] = 2.5
    stack["agent"].emit_usage()
    after = _usage(stack, sid)
    assert after["cpu_seconds"] == 12.5 and after["suspended_seconds"] >= u["suspended_seconds"]
    assert after["wall_seconds"] > u["wall_seconds"] and after["at"] > u["at"]


def test_a_deleted_sandbox_keeps_its_final_totals_after_its_row_is_purged(stack, cpu):
    _template(stack)
    sid = _sandbox(stack)
    cpu["s"] = 105.0
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    # written by the conductor from the agent's destroy answer, before it recorded the delete
    row = _row(sid)
    assert row["final"] and row["final_by"] == "agent" and row["cpu_seconds"] == 5.0
    u = _usage(stack, sid)
    assert u["final"] is True and u["cpu_seconds"] == 5.0 and u["vcpus"] == 1
    # the agent's own cast of the same reading, held by the broker until now, changes nothing
    assert stack["agent"].flush_notifications()
    assert stack["agent"].conductor.deliver() == 1
    assert _usage(stack, sid) == u
    # a periodic reading taken before the destroy and delivered after it is not taken
    assert _record(stack, [_reading(sid, _iso(db._now()), 9.0, 9.0)]) == {"ignored: final": 1}
    ctx = context.get_admin_context()
    db.purge(ctx, before=db._now() + datetime.timedelta(days=1))      # the sandbox's row goes
    with pytest.raises(Exception):
        db.sandbox_get(ctx, sid, include_deleted=True)
    assert _usage(stack, sid) == u
    assert _get(stack, sid, project="p2")[0] == 404
    st, body = _list(stack, "?since=" + _iso(db._now() - datetime.timedelta(minutes=5)))
    assert st == 200 and [x["sandbox_id"] for x in body["usage"]] == [sid] and body["usage"][0] == u


def _deleted_hours_ago(stack, hours, status="deleted"):
    """A sandbox with a reading ten minutes before its delete, deleted `hours` ago: (id, its claim, its delete, the
    edge no reading counts past: the delete plus 2 x [data_path] max_skew_s)."""
    _template(stack)
    sid = _sandbox(stack)
    deleted = db._now().replace(microsecond=0) - datetime.timedelta(hours=hours)
    claim = deleted - datetime.timedelta(hours=1)
    before = deleted - datetime.timedelta(minutes=10)
    assert _record(stack, [_reading(sid, _iso(before), 100.0, 3000.0, since=_iso(claim))]) == {"inserted": 1}
    db.sandbox_update(context.get_admin_context(), sid, {"status": status, "deleted_at": deleted})
    return sid, claim, deleted, deleted + datetime.timedelta(seconds=2 * CONF.data_path.max_skew_s)


def test_a_final_reading_after_the_conductor_froze_the_row_is_still_taken(stack):
    sid, claim, deleted, edge = _deleted_hours_ago(stack, 6)
    assert stack["conductor"].reconcile()["usage_frozen"] == 1          # its host was down at the delete
    row = _row(sid)
    assert row["final"] and row["final_by"] == "conductor" and row["cpu_seconds"] == 100.0
    assert stack["conductor"].reconcile()["usage_frozen"] == 0
    # the host came back and its agent's final reading, taken at the destroy, reached the conductor at last: it can
    # only raise the totals
    at = deleted + datetime.timedelta(seconds=30)
    assert _record(stack, [_reading(sid, _iso(at), 104.0, 3630.0, final=True, since=_iso(claim))]) == {"updated": 1}
    row = _row(sid)
    assert row["final"] and row["final_by"] == "agent" and (row["cpu_seconds"], row["wall_seconds"]) == (104.0, 3630.0)
    assert row["at"] == at


def test_readings_taken_after_the_delete_count_only_up_to_it(stack):
    """Its host was cut off at the delete and its VM ran on; 5 h later the host is back, sends a periodic reading, and
    its report has the orphan destroyed, which sends a final one (review of 971255b: both were taken whole and redu
    billed the 5 h). Each is cut back to the edge, and the CPU time the last reading had not seen yet is kept."""
    sid, claim, deleted, edge = _deleted_hours_ago(stack, 6)
    cap = (edge - claim).total_seconds()                                  # wall from the claim to the edge
    later = deleted + datetime.timedelta(hours=5)
    assert _record(stack, [_reading(sid, _iso(later), 400.0, 3600.0 + 5 * 3600, since=_iso(claim),
                                    paused=5 * 3600.0, suspended=5 * 3600.0)]) == {"updated": 1}
    row = _row(sid)
    assert row["wall_seconds"] == cap and row["paused_seconds"] == cap and row["suspended_seconds"] == cap
    assert row["cpu_seconds"] == 400.0                     # at most 100 + 1 vCPU x (edge - the last reading): taken
    assert row["at"] == edge and not row["final"]
    # the destroy's final reading, CPU-busy all the 5 h: nothing past the edge counts
    assert _record(stack, [_reading(sid, _iso(later + datetime.timedelta(minutes=1)), 100.0 + 5 * 3600,
                                    3660.0 + 5 * 3600, final=True, since=_iso(claim))]) == {"updated": 1}
    row = _row(sid)
    assert row["final"] and row["final_by"] == "agent"
    assert (row["wall_seconds"], row["cpu_seconds"], row["at"]) == (cap, 400.0, edge)
    assert _usage(stack, sid)["at"] == _iso(edge)


def test_a_busy_reading_after_the_delete_keeps_cpu_only_up_to_every_vcpu_busy_until_the_edge(stack):
    sid, claim, deleted, edge = _deleted_hours_ago(stack, 6)
    later = deleted + datetime.timedelta(hours=5)
    assert _record(stack, [_reading(sid, _iso(later), 100.0 + 5 * 3600, 3600.0 + 5 * 3600,
                                    since=_iso(claim))]) == {"updated": 1}
    # the last reading was 10 min before the delete: 600 s plus the edge's 2 x max_skew_s of 1 vCPU at most
    assert _row(sid)["cpu_seconds"] == 100.0 + 600 + 2 * CONF.data_path.max_skew_s


def test_a_delete_still_going_counts_from_its_start(stack):
    # while the row is deleting, deleted_at is when the delete began (a conductor that stopped in the middle of it)
    sid, claim, deleted, edge = _deleted_hours_ago(stack, 6, status="deleting")
    assert _record(stack, [_reading(sid, _iso(deleted + datetime.timedelta(hours=5)), 400.0, 3600.0 + 5 * 3600,
                                    since=_iso(claim))]) == {"updated": 1}
    row = _row(sid)
    assert (row["wall_seconds"], row["at"]) == ((edge - claim).total_seconds(), edge)


def test_without_a_known_claim_the_wall_loses_the_time_read_after_the_edge(stack):
    _template(stack)
    sid = _sandbox(stack)
    deleted = db._now().replace(microsecond=0) - datetime.timedelta(hours=6)
    edge = deleted + datetime.timedelta(seconds=2 * CONF.data_path.max_skew_s)
    db.sandbox_update(context.get_admin_context(), sid, {"status": "deleted", "deleted_at": deleted,
                                                         "claimed_at": None})
    later = edge + datetime.timedelta(hours=5)
    assert _record(stack, [_reading(sid, _iso(later), 9000.0, 4000.0 + 5 * 3600, since=None)]) == {"inserted": 1}
    row = _row(sid)
    assert (row["wall_seconds"], row["cpu_seconds"], row["at"]) == (4000.0, 4000.0, edge)


def test_a_frozen_row_after_the_delete_cannot_pass_the_edge_either(stack):
    sid, claim, deleted, edge = _deleted_hours_ago(stack, 6)
    assert stack["conductor"].reconcile()["usage_frozen"] == 1
    later = deleted + datetime.timedelta(hours=5)
    assert _record(stack, [_reading(sid, _iso(later), 100.0 + 5 * 3600, 3600.0 + 5 * 3600, final=True,
                                    since=_iso(claim))]) == {"updated": 1}
    row = _row(sid)
    assert row["final_by"] == "agent" and row["wall_seconds"] == (edge - claim).total_seconds()
    assert row["cpu_seconds"] <= 100.0 + 600 + 2 * CONF.data_path.max_skew_s and row["at"] == edge


def test_a_freeze_keeps_at_and_a_reader_since_its_last_at_or_later_sees_the_final_flag(stack):
    """`at` is when the totals were read, so the conductor's freeze leaves it and writes recorded_at: a reader whose
    `since` is the `at` it already holds, or a time after it but before the freeze, gets the row again, now final
    (redu takes a final flag at an equal `at`)."""
    sid, claim, deleted, edge = _deleted_hours_ago(stack, 2)
    before = _row(sid)["at"]
    with db._main.writer.using(context.get_admin_context()) as session:     # written when it was read, as live
        session.query(db.models.SandboxUsage).filter_by(sandbox_id=sid).update({"recorded_at": before})
    st, body = _list(stack, "?since=" + _iso(before))
    assert [(u["sandbox_id"], u["final"]) for u in body["usage"]] == [(sid, False)]
    assert stack["conductor"].reconcile()["usage_frozen"] == 1
    row = _row(sid)
    assert row["final"] and row["final_by"] == "conductor" and row["at"] == before
    for since in (before, before + datetime.timedelta(minutes=30)):
        st, body = _list(stack, "?since=" + _iso(since))
        assert st == 200 and [(u["sandbox_id"], u["final"], u["at"]) for u in body["usage"]] == [
            (sid, True, _iso(before))], since
    st, body = _list(stack, "?since=" + _iso(db._now() + datetime.timedelta(minutes=1)))
    assert body["usage"] == []


def test_a_deleted_sandbox_is_frozen_only_after_the_grace(stack):
    _template(stack)
    sid = _sandbox(stack)
    ctx = context.get_admin_context()
    _record(stack, [_reading(sid, "2026-11-19T10:00:00.000Z", 3.0, 60.0)])
    db.sandbox_update(ctx, sid, {"status": "deleted", "deleted_at": db._now() - datetime.timedelta(minutes=5)})
    assert db.usage_freeze(ctx, db._now() - datetime.timedelta(seconds=stack["conductor"].USAGE_FINAL_GRACE_S)) == 0
    assert not _row(sid)["final"]


# -- who may write ---------------------------------------------------------------------------------------------------
def test_a_host_writes_only_the_sandboxes_the_database_places_on_it_for_their_owner(stack):
    _template(stack)
    sid = _sandbox(stack)
    at = "2026-11-19T10:00:00.000Z"
    assert _record(stack, [_reading(sid, at, 50.0, 50.0)], host="node2") == {"ignored: not on that host": 1}
    assert _record(stack, [_reading(sid, at, 50.0, 50.0, project="p2")]) == {"ignored: not that owner": 1}
    assert _record(stack, [_reading("nope", at, 50.0, 50.0)]) == {"ignored: no such sandbox": 1}
    assert _record(stack, [_reading(sid, at, -1.0, 50.0)]) == {"ignored: cpu_seconds is not a number of seconds": 1}
    assert _record(stack, [_reading(sid, "yesterday", 1.0, 50.0)]) == {"ignored: malformed": 1}
    assert _row(sid) is None


def test_with_a_secret_only_readings_signed_by_their_host_are_taken(stack, cpu):
    from sandredu.common.datapath import derive_host_key, report_signature

    _template(stack)
    sid = _sandbox(stack)
    CONF.set_override("secret", "usage-secret", group="data_path")
    try:
        reading = _reading(sid, _iso(db._now()), 1.0, 2.0)
        assert _record(stack, [reading]) == {}                           # unsigned: dropped
        forged = {"name": "node1", "usage": [reading], "signed_at": time.time()}
        forged["sig"] = report_signature(derive_host_key("usage-secret", "node2"), forged)   # node2's key
        assert stack["conductor"].record_usage(context.get_admin_context(), forged) == {}
        cpu["s"] = 104.0
        stack["agent"].emit_usage()                                      # the agent signs with its own key
        assert _usage(stack, sid)["cpu_seconds"] == 4.0
    finally:
        CONF.clear_override("secret", group="data_path")


# -- the list --------------------------------------------------------------------------------------------------------
def test_the_list_holds_the_project_s_sandboxes_sorted_by_id_and_since_adds_recent_final_ones(stack):
    _template(stack)
    a, b = _sandbox(stack), _sandbox(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"}, project="p2")
    assert st == 201, body
    other = body["sandbox"]["id"]
    ctx = context.get_admin_context()
    st, body = _list(stack)
    assert st == 200 and [u["sandbox_id"] for u in body["usage"]] == sorted([a, b])     # zeros before any tick
    assert all(set(u) == FIELDS and u["final"] is False for u in body["usage"])
    # b is deleted; its final reading was taken ten minutes ago and reached the database just now
    _record(stack, [_reading(a, _iso(db._now()), 1.0, 1.0)])
    db.sandbox_update(ctx, b, {"status": "deleted", "deleted_at": db._now()})
    taken = db._now() - datetime.timedelta(minutes=10)
    _record(stack, [_reading(b, _iso(taken), 2.0, 2.0, final=True)])
    st, body = _list(stack)                                              # no since: those not final
    assert [u["sandbox_id"] for u in body["usage"]] == [a]
    st, body = _list(stack, "?since=" + _iso(db._now() - datetime.timedelta(minutes=5)))
    assert [u["sandbox_id"] for u in body["usage"]] == sorted([a, b])    # b by its write, though read before since
    by_id = {u["sandbox_id"]: u for u in body["usage"]}
    assert by_id[b]["final"] is True and by_id[b]["at"] == _iso(taken) and by_id[b]["cpu_seconds"] == 2.0
    st, body = _list(stack, "?since=" + _iso(db._now() + datetime.timedelta(minutes=5)))
    assert [u["sandbox_id"] for u in body["usage"]] == [a]               # not final: always there
    st, body = _list(stack, "?since=2026-11-19T10:00:00%2B01:00")          # an offset is read as such
    assert st == 200
    assert _list(stack, "?since=soon")[0] == 400
    assert _list(stack, "?project_id=p2")[0] == 403                      # another project: admins only
    st, body = _list(stack, "?project_id=p2", roles="admin,member,reader")
    assert st == 200 and [u["sandbox_id"] for u in body["usage"]] == [other]
    st, body = _list(stack, project="p2")
    assert [u["sandbox_id"] for u in body["usage"]] == [other]


def test_a_live_sandbox_whose_totals_are_final_is_listed_with_them_not_zeros(stack):
    # its owner process ended (a rule's kill) and its final reading came; its row is not deleted yet
    _template(stack)
    sid = _sandbox(stack)
    _record(stack, [_reading(sid, "2026-11-19T10:00:00.000Z", 8.0, 9.0, final=True)])
    st, body = _list(stack)
    assert [u["sandbox_id"] for u in body["usage"]] == []
    st, body = _list(stack, "?since=2026-11-19T09:00:00Z")
    assert [(u["sandbox_id"], u["cpu_seconds"], u["final"]) for u in body["usage"]] == [(sid, 8.0, True)]


def test_the_list_reads_each_part_through_its_own_index_range():
    """GET /v1/usage once a minute must not read the project's 90 days of final rows (review of 971255b): three parts
    with no OR, each a range of one index. SQLite's plan shows it here; the MariaDB plan is in the operator guide."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import mysql

    since = datetime.datetime(2026, 11, 19, 10)
    q = db.usage_list_query("p1", since)
    sql = str(q.compile(dialect=mysql.dialect()))
    assert sql.count(" UNION SELECT") == 2 and " OR " not in sql and sql.rstrip().endswith("ORDER BY sandbox_id")
    engine = sa.create_engine("sqlite://")                    # the schema as the models make it, no rows: no stats
    db.models.Base.metadata.create_all(engine)
    with engine.connect() as c:
        def plan(stmt):
            text = str(stmt.compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True}))
            return [r[3] for r in c.exec_driver_sql("EXPLAIN QUERY PLAN " + text)]
        lines = [x for x in plan(q) if "sandbox_usage" in x]
        assert len(lines) == 3 and not [x for x in lines if not x.startswith("SEARCH")], lines
        assert any("sandbox_usage_project_at_idx (project_id=? AND final=? AND at>?)" in x for x in lines), lines
        assert any("sandbox_usage_project_recorded_idx (project_id=? AND final=? AND recorded_at>?)" in x
                   for x in lines), lines
        assert all("(project_id=? AND final=?" in x for x in lines), lines
        assert [x for x in plan(db.usage_list_query("p1")) if "sandbox_usage" in x][0].endswith(
            "(project_id=? AND final=?)")


# -- retention -------------------------------------------------------------------------------------------------------
def test_final_rows_are_purged_after_purge_usage_after_days_and_open_ones_never(stack):
    _template(stack)
    a, b = _sandbox(stack), _sandbox(stack)
    ctx = context.get_admin_context()
    _record(stack, [_reading(a, "2026-11-19T10:00:00.000Z", 1.0, 1.0, final=True),
                    _reading(b, "2026-11-19T10:00:00.000Z", 1.0, 1.0)])
    old = db._now() - datetime.timedelta(days=100)
    with db._main.writer.using(ctx) as session:
        session.query(db.models.SandboxUsage).update({"recorded_at": old})
    CONF.set_override("purge_usage_after_days", 0, group="conductor")
    assert stack["conductor"].purge_usage(ctx) == 0                      # 0: never
    CONF.set_override("purge_usage_after_days", 90, group="conductor")
    try:
        assert stack["conductor"].purge_usage(ctx) == 1
        assert _row(a) is None and _row(b) is not None
    finally:
        CONF.clear_override("purge_usage_after_days", group="conductor")


def test_the_report_loop_s_usage_run_sends_the_totals_to_the_conductor(stack, cpu):
    _template(stack)
    sid = _sandbox(stack)
    agent = stack["agent"]
    CONF.set_override("usage_interval_s", 60, group="agent")
    try:
        cpu["s"] = 107.0
        agent._usage_at = time.monotonic() - 61
        agent.report()
        agent._usage_thread.join(5)
        assert agent.conductor.deliver() == 1                          # one cast for the host's sandboxes
        assert _usage(stack, sid)["cpu_seconds"] == 7.0
    finally:
        CONF.clear_override("usage_interval_s", group="agent")

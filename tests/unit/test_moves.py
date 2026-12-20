"""Moving a sandbox to another host (decision D26, docs/host-moves.md), over TLS only (decision D28): two agents in the
unit stack, node1 and node2, each with its own state directory, node1's data path served for real with TLS. The fake
engine carries the guest's files through a save, as a real one carries its memory and disks; the live check with
Firecracker is tools/check_move.py."""
import datetime
import json

import pytest

from sandredu.agent import moves
from sandredu.agent.datapath import DataPathServer
from sandredu.agent.manager import AgentManager
from sandredu.common import context
from sandredu.common.datapath import derive_host_key
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.shim import eventlog
from tests.unit.fakes import FakeEngine
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)
from tests.unit.test_moves_transfer import _ca_and_cert

ADMIN = "admin,member,reader"


@pytest.fixture
def two(stack, tmp_path, short_tmp):
    """node1 (the stack's agent) and node2, both sending and taking moves; node1's data path on TLS for real."""
    tls = tmp_path / "tls"
    tls.mkdir()
    ca, cert, key = _ca_and_cert(tls)
    for opt, value in (("cert_file", cert), ("key_file", key), ("ca_file", ca), ("secret", "s" * 32)):
        CONF.set_override(opt, value, group="data_path")
    node1 = stack["agent"]
    srv = DataPathServer(node1, "127.0.0.1", 0, derive_host_key("s" * 32, "node1"), 60, cert_file=cert,
                         key_file=key, accepted=[])
    srv.start()
    node1.data_url = lambda: f"https://localhost:{srv.server_address[1]}"
    stack["fp"].add_root("node2", "root-2", {"VCPU": 8, "MEMORY_MB": 8192, "DISK_GB": 100})
    old_state = CONF.state_path
    # short: its guests' sockets live under it (AF_UNIX paths stay under 108 bytes)
    CONF.set_override("state_path", str(short_tmp("n2-")))
    try:
        node2 = AgentManager(host="node2", placement=node1.placement, conductor=node1.conductor,
                             engines={"fake": FakeEngine()})
    finally:
        CONF.set_override("state_path", old_state)
    stack["conductor"].agent.agents["node2"] = node2
    node1.report()
    node2.report()
    yield {**stack, "node1": node1, "node2": node2, "ca": ca}
    node2.drain()
    srv.shutdown()
    srv.server_close()
    for opt in ("cert_file", "key_file", "ca_file", "secret"):
        CONF.clear_override(opt, group="data_path")


def _sandbox(s, **body):
    """A running sandbox on node1: node2 is disabled while it is made, and enabled again after."""
    st, r = call(s["app"], "PATCH", "/v1/hosts/node2", {"disabled": True}, roles=ADMIN)
    assert st == 200, r
    st, r = call(s["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(s["tdir"]),
                                                     "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                 roles=ADMIN)
    assert st in (201, 409), r
    s["conductor"].plan_warm()
    wait_warm(2)
    st, r = call(s["app"], "POST", "/v1/sandboxes", {"template": "node", **body})
    assert st == 201, r
    s["app"].drain()
    assert r["sandbox"]["status"] == "running" and _row(r["sandbox"]["id"])["host"] == "node1"
    st, r2 = call(s["app"], "PATCH", "/v1/hosts/node2", {"disabled": False}, roles=ADMIN)
    assert st == 200, r2
    return r["sandbox"]["id"]


def _row(sid):
    return db.sandbox_get(context.get_admin_context(), sid, include_deleted=True)


def _move(s, sid, roles=ADMIN, **body):
    return call(s["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "move", **body}, roles=roles)


def _rp(s, host):
    return {h["name"]: h for h in db.host_list(context.get_admin_context())}[host]


def _left_on(agent, sid):
    """What an agent still has of a sandbox: its directory, configuration, markers and owner process. A host it moved
    away from keeps only its `.moved-out` record (an hour: its port is the new host's), which _gone_from allows."""
    d = agent.shims.dir
    return sorted(p.name for p in d.iterdir() if p.name.startswith(sid) or p.name.startswith(".move")) + \
        (["client"] if sid in agent.shims.clients else [])


def test_a_running_sandbox_moves_with_its_files_log_and_booking(two):
    s = two
    sid = _sandbox(s)
    s["node1"].engines["fake"].guests[sid].files["/root/state"] = b"count=41"
    st, r = _move(s, sid)
    assert st == 200, r
    res = r["result"]
    assert (res["from"], res["to"], res["state"]) == ("node1", "node2", "running") and res["bytes"] > 0, res
    row = _row(sid)
    assert (row["host"], row["status"]) == ("node2", "running") and "move" not in (row.get("decision") or {}), row
    # booked on node2 only, the VM's vCPUs and memory included
    n2 = _rp(s, "node2")
    allocs = s["fp"].allocs[sid]["allocations"]
    assert set(allocs) <= {n2["compute_rp_uuid"], n2["sandredu_rp_uuid"]}, allocs
    assert any("MEMORY_MB" in a for a in allocs.values()), allocs
    # node1 holds nothing of it but its moved-out record; node2 runs it, its guest's file there, and its log one chain
    assert _left_on(s["node1"], sid) == [f"{sid}.moved-out"]
    assert s["node2"].engines["fake"].guests[sid].files["/root/state"] == b"count=41"
    st, body = call(s["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/root/state")
    assert st == 200 and body == b"count=41", (st, body)
    log = s["node2"].shims.workdir(sid) / "events.jsonl"
    ok, bad, _n = eventlog.verify(str(log))
    assert ok and bad is None
    saved = [rec for rec in eventlog.iter_records(str(log)) if rec["kind"] == "vm.saved"]
    assert saved and saved[-1]["data"]["reason"] == "move", saved
    assert not any(p.name.endswith((".move-in", ".moved-in", ".move-out")) for p in s["node2"].shims.dir.iterdir())


@pytest.mark.parametrize("action,state,vm_booked", [("pause", "paused", True), ("suspend", "suspended", False)])
def test_a_paused_or_suspended_sandbox_arrives_as_it_was(two, action, state, vm_booked):
    s = two
    sid = _sandbox(s)
    st, r = call(s["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": action})
    assert st == 200, r
    st, r = _move(s, sid)
    assert st == 200 and r["result"]["state"] == state, r
    assert _row(sid)["status"] == state
    resources = set()
    for a in s["fp"].allocs[sid]["allocations"].values():
        resources |= set(a)
    assert ("MEMORY_MB" in resources) == vm_booked, resources


def test_only_admins_move(two):
    s = two
    sid = _sandbox(s)
    st, r = _move(s, sid, roles="member,reader")
    assert st == 403, r
    st, r = _move(s, sid, extra=1)
    assert st == 400, r
    assert _row(sid)["host"] == "node1"


def test_no_move_without_tls_on_the_old_host_or_a_ca_on_the_new(two):
    s = two
    sid = _sandbox(s)
    CONF.set_override("ca_file", "", group="data_path")
    s["node2"].report()                                   # node2 takes no move now: no CA to check node1 with
    st, r = _move(s, sid)
    assert st == 503 and "CA" in r["errors"][0]["detail"], r
    CONF.set_override("ca_file", s["ca"], group="data_path")
    s["node2"].report()
    CONF.set_override("cert_file", "", group="data_path")
    s["node1"].report()                                   # node1 sends none now: no TLS listener
    st, r = _move(s, sid)
    assert st == 409 and "TLS" in r["errors"][0]["detail"], r
    row = _row(sid)
    assert (row["host"], row["status"]) == ("node1", "running") and row.get("resizing_at") is None


def test_a_failed_pull_rolls_back_and_the_sandbox_runs_on_its_host(two, monkeypatch):
    s = two
    sid = _sandbox(s)
    s["node1"].engines["fake"].guests[sid].files["/root/state"] = b"kept"

    def broken(*a, **kw):
        raise moves.MoveFailed("the wire broke")

    monkeypatch.setattr(moves, "pull", broken)
    st, r = _move(s, sid)
    assert st == 409 and "rolled back" in r["errors"][0]["detail"], r
    row = _row(sid)
    assert (row["host"], row["status"]) == ("node1", "running") and "move" not in (row.get("decision") or {})
    assert row.get("resizing_at") is None
    n1 = _rp(s, "node1")
    assert set(s["fp"].allocs[sid]["allocations"]) <= {n1["compute_rp_uuid"], n1["sandredu_rp_uuid"]}
    assert _left_on(s["node2"], sid) == [f"{sid}.moved-out"]
    assert _left_on(s["node1"], sid) == [f"{sid}", f"{sid}.shim.json", "client"]
    st, body = call(s["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/root/state")
    assert st == 200 and body == b"kept", (st, body)


def test_a_take_whose_answer_was_lost_is_discarded_there_and_restored_here(two, monkeypatch):
    s = two
    sid = _sandbox(s)
    s["node1"].engines["fake"].guests[sid].files["/root/state"] = b"one copy"
    real = s["node2"].move_take

    def lost(*a, **kw):
        real(*a, **kw)                                    # it ran there...
        raise TimeoutError("its answer never came")       # ...and the conductor did not hear so

    monkeypatch.setattr(s["node2"], "move_take", lost)
    st, r = _move(s, sid)
    assert st == 409 and "rolled back" in r["errors"][0]["detail"], r
    assert _row(sid)["host"] == "node1"
    assert sid not in s["node2"].engines["fake"].guests and _left_on(s["node2"], sid) == [f"{sid}.moved-out"]    # no second copy
    assert s["node1"].engines["fake"].guests[sid].files["/root/state"] == b"one copy"


def _age_move(sid, seconds=7200):
    ctx = context.get_admin_context()
    row = db.sandbox_get(ctx, sid)
    d = dict(row["decision"])
    d["move"] = {**d["move"], "started_at": (datetime.datetime.fromisoformat(d["move"]["started_at"])
                                             - datetime.timedelta(seconds=seconds)).isoformat()}
    with db._main.writer.using(ctx) as session:
        from sqlalchemy import update

        from sandredu.db import models
        session.execute(update(models.Sandbox).where(models.Sandbox.id == sid).values(decision=d))


def test_a_move_left_half_way_after_the_take_is_finished_by_the_reconcile(two, monkeypatch):
    s = two
    sid = _sandbox(s)
    real_take = s["node2"].move_take

    def lost(*a, **kw):
        real_take(*a, **kw)
        raise TimeoutError("its answer never came")

    def down(*a, **kw):
        raise TimeoutError("node2 does not answer")

    monkeypatch.setattr(s["node2"], "move_take", lost)
    monkeypatch.setattr(s["node2"], "move_discard", down)
    st, r = _move(s, sid)
    assert st == 409 and "reconcile" in r["errors"][0]["detail"], r
    assert _row(sid)["status"] == "moving"
    # the hosts' reports meanwhile: neither is told to destroy it, neither marks it gone
    s["node1"].report()
    s["node2"].report()
    assert sid in s["node2"].shims.clients and _row(sid)["status"] == "moving"
    assert s["conductor"]._resolve_moves(context.get_admin_context()) == 0          # not stale yet
    _age_move(sid)
    assert s["conductor"]._resolve_moves(context.get_admin_context()) == 1
    row = _row(sid)
    assert (row["host"], row["status"]) == ("node2", "running") and row.get("resizing_at") is None
    assert _left_on(s["node1"], sid) == [f"{sid}.moved-out"]


def test_a_move_left_half_way_before_the_take_is_rolled_back_by_the_reconcile(two, monkeypatch):
    s = two
    sid = _sandbox(s)
    def broken(*a, **kw):
        raise moves.MoveFailed("the wire broke")

    def down(*a, **kw):
        raise TimeoutError("node1 does not answer")

    # only these two patches are undone after (monkeypatch.undo() would undo the database fixture's too)
    with monkeypatch.context() as m:
        m.setattr(moves, "pull", broken)
        m.setattr(s["node1"], "move_abort", down)
        st, r = _move(s, sid)
    assert st == 409 and "reconcile" in r["errors"][0]["detail"], r
    assert _row(sid)["status"] == "moving"
    _age_move(sid)
    assert s["conductor"]._resolve_moves(context.get_admin_context()) == 1
    row = _row(sid)
    assert (row["host"], row["status"]) == ("node1", "running") and row.get("resizing_at") is None
    assert _left_on(s["node2"], sid) == [f"{sid}.moved-out"]


def test_a_moving_sandbox_answers_503_moving_and_is_not_deleted(two):
    s = two
    sid = _sandbox(s)
    ctx = context.get_admin_context()
    taken = db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime(2000, 1, 1), statuses=db.LIVE_STATUSES)
    assert db.sandbox_move_begin(ctx, sid, taken, {"move": {"id": "m", "from": "node1", "to": "node2",
                                                            "started_at": "2026-12-19T00:00:00"}})
    s["app"]._where.pop(sid, None)
    st, r = call(s["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert st == 503 and r["errors"][0]["code"] == "moving", r
    st, r = call(s["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st == 409, r
    assert _row(sid)["status"] == "moving"
    assert db.sandbox_move_end(ctx, sid, taken, {"status": "running", "decision": {}})


def test_an_api_process_that_kept_the_old_host_finds_the_new_one(two):
    s = two
    sid = _sandbox(s)
    s["node1"].engines["fake"].guests[sid].files["/root/a"] = b"here"
    st, _ = call(s["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/root/a")       # this process keeps node1
    assert st == 200 and s["app"]._where.get(sid)[0] == "node1"
    r = s["conductor"].move_sandbox(context.get_admin_context(), sid)                # moved by another process
    assert r["to"] == "node2" and s["app"]._where.get(sid)[0] == "node1"
    st, body = call(s["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/root/a")
    assert st == 200 and body == b"here", (st, body)
    assert s["app"]._where.get(sid)[0] == "node2"


def test_a_sandbox_in_a_move_is_never_restored_by_the_report_loop_and_its_port_never_touched(two):
    s = two
    node1 = s["node1"]
    sid = _sandbox(s)
    marker = node1.shims.dir / f"{sid}{node1.MOVE_OUT}"
    marker.write_text(json.dumps({"move_id": "m"}))
    assert node1._restore_one(sid, {"other": "vmm"}, "other-boot", force=False) == ("moving", None)
    assert node1._restore_one(sid, {"other": "vmm"}, "other-boot", force=True) == ("moving", None)    # finding 8

    class Net:
        def __init__(self):
            self.calls = []

        def unplug_local(self, sandbox_id, ovs_port=None):
            self.calls.append(("unplug_local", sandbox_id))

        def cleanup(self, *a, **kw):
            self.calls.append(("cleanup", a[0]))

    net = Net()
    node1.network = net
    try:
        node1.destroy(context.get_admin_context(), sid, reason="test")
    finally:
        node1.network = None
    assert net.calls == [("unplug_local", sid)]                                    # never the port's cleanup


# -- the review of the moves (19 Dec 2026): a test for each finding ------------------------------------------------


def test_a_pause_through_a_kept_host_as_a_move_begins_never_overwrites_moving(two):
    # finding 1: the pause's status write went over `moving`, the move's end then matched no row, and the sandbox was
    # lost while the move answered 200
    s = two
    sid = _sandbox(s)
    call(s["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/root/x")                 # this process keeps node1
    ctx = context.get_admin_context()
    taken = db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime(2000, 1, 1), statuses=db.LIVE_STATUSES)
    assert db.sandbox_move_begin(ctx, sid, taken, {"move": {"id": "m", "from": "node1", "to": "node2",
                                                            "started_at": "2026-12-19T00:00:00"}})
    st, r = call(s["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})
    assert st == 503 and r["errors"][0]["code"] == "moving", r
    assert _row(sid)["status"] == "moving"
    assert db.sandbox_move_end(ctx, sid, taken, {"status": "paused", "decision": {}})   # the move writes its state
    assert _row(sid)["status"] == "paused" and _row(sid).get("resizing_at") is None


class _Net:
    """A network that records what is asked of it (no Neutron)."""

    def __init__(self, host):
        self.host, self.calls = host, []

    def names(self, sandbox_id):
        return f"sbx-{sandbox_id[:8]}", f"sb{sandbox_id[:8]}"

    def unplug_local(self, sandbox_id, ovs_port=None):
        self.calls.append(("unplug_local", sandbox_id))

    def cleanup(self, sandbox_id, *a, **kw):
        self.calls.append(("cleanup", sandbox_id))

    def unbind_if_here(self, port_id):
        self.calls.append(("unbind_if_here", port_id))


def test_after_a_rollback_the_new_host_never_cleans_the_port_up_again(two, monkeypatch):
    # finding 2: the new host's later cleanup (its owner process's exit, an orphan report) ran in full and deleted the
    # port the old host had just bound back
    s = two
    sid = _sandbox(s)
    real = s["node2"].move_take

    def lost(*a, **kw):
        real(*a, **kw)
        raise TimeoutError("its answer never came")

    monkeypatch.setattr(s["node2"], "move_take", lost)
    st, r = _move(s, sid)
    assert st == 409 and "rolled back" in r["errors"][0]["detail"], r
    net = _Net("node2")
    s["node2"].network = net
    try:
        s["node2"].destroy(context.get_admin_context(), sid, reason="orphan: not live in the database")
    finally:
        s["node2"].network = None
    assert net.calls == [], net.calls                       # nothing of it left there: no cleanup at all


def test_unbind_if_here_leaves_a_binding_the_old_host_made_since():
    from sandredu.agent.network import NetworkManager

    class Neutron:
        def __init__(self, host):
            self.port, self.updates = {"id": "p1", "binding:host_id": host}, []

        def get_port(self, port_id):
            return dict(self.port)

        def update_port(self, port_id, values):
            self.updates.append(values)
            self.port.update(values)
            return dict(self.port)

    nm = NetworkManager.__new__(NetworkManager)
    nm.host = "node2"
    nm.neutron = Neutron("node2")
    nm.unbind_if_here("p1")
    assert nm.neutron.updates == [{"binding:host_id": ""}]
    nm.neutron = Neutron("node1")
    nm.unbind_if_here("p1")
    assert nm.neutron.updates == []


def test_a_booking_a_move_left_on_the_old_host_is_healed(two):
    # finding 3: a failed booking write left the sandbox booked on both hosts, and the heal skipped it for good
    s = two
    sid = _sandbox(s)
    st, r = _move(s, sid)
    assert st == 200, r
    n1, n2 = _rp(s, "node1"), _rp(s, "node2")
    allocs = s["fp"].allocs[sid]["allocations"]
    allocs[n1["sandredu_rp_uuid"]] = dict(allocs[n2["sandredu_rp_uuid"]])     # the old host's booking left behind
    out = s["conductor"]._heal_allocations(context.get_admin_context())
    assert out["allocations_reshaped"] >= 1, out
    assert set(s["fp"].allocs[sid]["allocations"]) <= {n2["compute_rp_uuid"], n2["sandredu_rp_uuid"]}


def test_the_reconcile_rolls_back_a_move_whose_new_host_holds_only_a_saved_copy(two, monkeypatch):
    # finding 4: `saved` from the new host was taken for "does not answer", and the move stayed moving for good. The
    # copy saved there is the move's own: a take cut short after its files were in place (its agent stopped)
    from sandredu.shim.client import ShimError

    s = two
    sid = _sandbox(s)

    def restore_failed(*a, **kw):
        raise moves.MoveFailed("its agent stopped")

    def down(*a, **kw):
        raise TimeoutError("does not answer")

    with monkeypatch.context() as m:
        m.setattr(s["node2"], "_restore_one", restore_failed)
        m.setattr(s["node2"], "_move_discard_locked", lambda *a, **kw: None)   # the stopped agent cleans nothing up
        m.setattr(s["node2"], "move_discard", down)
        m.setattr(s["node1"], "move_abort", down)
        st, r = _move(s, sid)
    assert st == 409 and _row(sid)["status"] == "moving", r
    assert s["node2"].shims.is_saved(sid) and s["node2"]._move_marker(sid, s["node2"].MOVE_IN).exists()
    _age_move(sid, seconds=3 * 3600)
    real_action = s["conductor"].agent.action

    def action(ctx, host, sandbox_id, what, *a, **kw):
        if host == "node2" and what == "status":
            raise ShimError("saved", "the sandbox is saved for its host's maintenance")
        return real_action(ctx, host, sandbox_id, what, *a, **kw)

    monkeypatch.setattr(s["conductor"].agent, "action", action)
    assert s["conductor"]._resolve_moves(context.get_admin_context()) == 1
    row = _row(sid)
    assert (row["host"], row["status"]) == ("node1", "running")


def test_a_sandbox_saved_for_a_move_is_no_maintenance_and_no_forced_restore_touches_it(two):
    # finding 4 (the host refused new sandboxes while a move's copy waited) and finding 8 (a forced host restore made
    # a second copy)
    s = two
    node1 = s["node1"]
    sid = _sandbox(s)
    token = moves.move_token("k", "m-1", sid)
    node1.move_offer(context.get_admin_context(), sid, "m-1", moves.token_hash(token))
    assert node1.shims.is_saved(sid) and node1._saved_for_maintenance() == []
    r = node1.restore_sandboxes(context.get_admin_context(), force=True)
    assert r.get("moving") == [sid] and not r["restored"], r
    assert node1._maintenance is False
    node1.move_abort(context.get_admin_context(), sid, "m-1")
    assert node1.shims.client(sid).call("status")["state"] == "running"


def test_a_full_cleanup_takes_a_moves_markers_with_it_and_a_take_drops_a_stale_one(two):
    # finding 5: a marker left after a failed release kept the sandbox "in a move" on that host for good
    s = two
    node1 = s["node1"]
    sid = _sandbox(s)
    for kind in (node1.MOVE_OUT, node1.MOVED_IN):
        node1._move_marker(sid, kind).write_text("{}")
    node1.destroy(context.get_admin_context(), sid, reason="test")
    assert not any(node1._move_marker(sid, k).exists() for k in (node1.MOVE_OUT, node1.MOVE_IN, node1.MOVED_IN))
    sid2 = _sandbox(s)
    s["node2"]._move_marker(sid2, s["node2"].MOVE_OUT).write_text("{}")   # stale, on the host it moves to
    st, r = _move(s, sid2)
    assert st == 200, r
    assert not s["node2"]._in_move(sid2)


def test_the_new_host_takes_only_known_keys_of_the_copied_configuration_and_follows_no_planted_link(two, tmp_path):
    # finding 6 (second half)
    s = two
    sid = _sandbox(s)
    cfg_path = s["node1"].shims.dir / f"{sid}.shim.json"
    cfg = json.loads(cfg_path.read_text())
    cfg.update({"evil": 1, "prefault_argv": ["/bin/sh", "-c", "touch /tmp/pwned"], "control_socket": "/tmp/elsewhere"})
    cfg_path.write_text(json.dumps(cfg))
    outside = tmp_path / "outside.json"
    planted = s["node2"].shims.dir / f"{sid}.shim.json"
    planted.symlink_to(outside)                              # a link with no target yet: exists() says no
    st, r = _move(s, sid)
    assert st == 200, r
    new_cfg = json.loads(planted.read_text())
    assert not planted.is_symlink() and not outside.exists()
    assert "evil" not in new_cfg and new_cfg["control_socket"] == str(s["node2"].shims.workdir(sid) / "shim.sock")
    assert new_cfg.get("prefault_argv") is None


def test_old_moved_in_records_are_settled_by_any_report(two):
    # finding 9: they were settled only while the host was in maintenance
    s = two
    node2 = s["node2"]
    rec = node2._move_marker("0000-old", node2.MOVED_IN)
    rec.write_text(json.dumps({"move_id": "m", "at": 0}))
    assert node2._maintenance is False
    node2.report()
    assert not rec.exists()


# -- the second review (19 Dec 2026, of bb0a236) -------------------------------------------------------------------


def _lost_take(s, monkeypatch, discard_down=False, handle=None):
    """node2's take runs and its answer is lost (and, with discard_down, node2 answers no discard either)."""
    real = s["node2"].move_take

    def lost(*a, **kw):
        real(*a, **kw)
        if handle is not None:
            s["node2"].netinfo[a[1]] = handle
        raise TimeoutError("its answer never came")

    def down(*a, **kw):
        raise TimeoutError("node2 does not answer")

    monkeypatch.setattr(s["node2"], "move_take", lost)
    if discard_down:
        monkeypatch.setattr(s["node2"], "move_discard", down)


def test_a_finished_take_saved_later_for_maintenance_is_never_rolled_back(two, monkeypatch):
    # second review, A: `saved` from the new host rolled the move back even when the copy there was a finished take
    # saved for that host's maintenance: the old copy came back hours behind, and the port went with the orphan
    from sandredu.shim.client import ShimError

    s = two
    sid = _sandbox(s)
    with monkeypatch.context() as m:
        _lost_take(s, m, discard_down=True)
        st, r = _move(s, sid)
    assert st == 409 and _row(sid)["status"] == "moving", r
    s["node2"]._move_marker(sid, s["node2"].MOVED_IN).unlink()          # an hour on: the record is settled
    _age_move(sid, seconds=3 * 3600)
    real_action = s["conductor"].agent.action

    def action(ctx, host, sandbox_id, what, *a, **kw):
        if host == "node2" and what == "status":
            raise ShimError("saved", "the sandbox is saved for its host's maintenance")
        return real_action(ctx, host, sandbox_id, what, *a, **kw)

    monkeypatch.setattr(s["conductor"].agent, "action", action)
    assert s["conductor"]._resolve_moves(context.get_admin_context()) == 0
    assert _row(sid)["status"] == "moving"                               # waits for node2's restore
    assert s["node1"].shims.is_saved(sid)                                # the old copy was not brought back
    assert sid in s["node2"].shims.clients                               # node2's copy was not discarded


def test_a_move_back_to_a_host_that_rolled_one_back_leaves_no_cleanup_record_there(two, monkeypatch):
    # second review, B: the discard's record refused the sandbox's resizes and volume changes there for an hour
    s = two
    sid = _sandbox(s)
    with monkeypatch.context() as m:
        _lost_take(s, m)
        st, r = _move(s, sid)
    assert st == 409 and sid in s["node2"]._cleanups, r
    st, r = _move(s, sid)
    assert st == 200 and r["result"]["to"] == "node2", r
    assert sid not in s["node2"]._cleanups


def test_a_take_during_a_key_rotation_tries_the_keys_it_holds(two, monkeypatch):
    # second review, C: agents on the new secret's keys before the conductor has it: every move was refused
    from sandredu.agent import datapath
    from sandredu.common.datapath import derive_host_key

    s = two
    sid = _sandbox(s)
    real = datapath.agent_keys
    old_key = derive_host_key("s" * 32, "node2")

    def rotated(host):
        if host == "node2":
            return "a-new-key", ["a-new-key", old_key]                 # the conductor still derives the old one
        return real(host)

    monkeypatch.setattr(datapath, "agent_keys", rotated)
    st, r = _move(s, sid)
    assert st == 200 and r["result"]["to"] == "node2", r


def test_the_heal_leaves_a_booking_alone_while_a_change_holds_the_row(two):
    # second review, D: the heal read the row once and could undo a booking a move or a wake had just written
    s = two
    sid = _sandbox(s)
    st, r = _move(s, sid)
    assert st == 200, r
    n1, n2 = _rp(s, "node1"), _rp(s, "node2")
    allocs = s["fp"].allocs[sid]["allocations"]
    allocs[n1["sandredu_rp_uuid"]] = dict(allocs[n2["sandredu_rp_uuid"]])
    ctx = context.get_admin_context()
    taken = db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime(2000, 1, 1), statuses=db.LIVE_STATUSES)
    s["conductor"]._heal_allocations(ctx)
    assert n1["sandredu_rp_uuid"] in s["fp"].allocs[sid]["allocations"]           # the change's to settle
    db.sandbox_finish_transition(ctx, sid, taken, None, ())
    s["conductor"]._heal_allocations(ctx)
    assert set(s["fp"].allocs[sid]["allocations"]) <= {n2["compute_rp_uuid"], n2["sandredu_rp_uuid"]}


def test_a_settle_removes_the_in_marker_a_stopped_take_left(two):
    # second review, E: a take whose agent stopped after its restore left the in-marker for good
    s = two
    node2 = s["node2"]
    marker = node2._move_marker("sb-x", node2.MOVE_IN)
    marker.write_text(json.dumps({"move_id": "m-7", "at": 0}))
    assert node2.move_settle(context.get_admin_context(), "sb-x", "m-7") == {"settled": True}
    assert not marker.exists()


def test_a_cleanup_on_the_old_host_that_raced_the_release_leaves_the_port_alone(two):
    # second review, seen outside its commit: a cleanup that began before the release, and reached its move check
    # after the release removed the out-marker, ran in full and deleted the port the new host uses
    import threading

    s = two
    node1 = s["node1"]
    sid = _sandbox(s)
    st, r = _move(s, sid)
    assert st == 200, r
    assert node1._move_marker(sid, node1.MOVED_OUT).exists()
    net = _Net("node1")
    node1.network = net
    try:
        node1._run_cleanup(sid, "orphan: a report built before the release", threading.Event())
    finally:
        node1.network = None
    assert ("cleanup", sid) not in net.calls and ("unplug_local", sid) in net.calls, net.calls


def test_a_discard_after_a_finished_take_unbinds_the_port_by_its_handle(two, monkeypatch):
    # second review, finding 2 partly closed: the restore removes the copied record, so the port id is the handle's
    import types

    s = two
    sid = _sandbox(s)
    net = _Net("node2")
    s["node2"].network = net
    try:
        with monkeypatch.context() as m:
            _lost_take(s, m, handle=types.SimpleNamespace(port_id="port-9", ovs_port=None))
            st, r = _move(s, sid)
    finally:
        s["node2"].network = None
    assert st == 409 and "rolled back" in r["errors"][0]["detail"], r
    assert ("unbind_if_here", "port-9") in net.calls, net.calls



# -- the third review (20 Dec 2026, of 549b13d) --------------------------------------------------------------------


def _without_host(monkeypatch, name):
    """The hosts' list without one host (its row deleted), for the conductor's reads."""
    real = db.host_list
    monkeypatch.setattr(db, "host_list", lambda ctx, *a, **kw: [h for h in real(ctx, *a, **kw) if h["name"] != name])


def _stuck_saved_on_node2(s, monkeypatch):
    """A move whose take was cut short on node2 after its files were in place (saved there, in-marker kept), and whose
    rollback could not run: the row stays moving, two hours old."""
    def restore_failed(*a, **kw):
        raise moves.MoveFailed("its agent stopped")

    def down(*a, **kw):
        raise TimeoutError("does not answer")

    sid = _sandbox(s)
    with monkeypatch.context() as m:
        m.setattr(s["node2"], "_restore_one", restore_failed)
        m.setattr(s["node2"], "_move_discard_locked", lambda *a, **kw: None)
        m.setattr(s["node2"], "move_discard", down)
        m.setattr(s["node1"], "move_abort", down)
        st, r = _move(s, sid)
    assert st == 409 and _row(sid)["status"] == "moving", r
    _age_move(sid, seconds=3 * 3600)
    return sid


def _node2_answers_saved(s, monkeypatch):
    from sandredu.shim.client import ShimError

    real_action = s["conductor"].agent.action

    def action(ctx, host, sandbox_id, what, *a, **kw):
        if host == "node2" and what == "status":
            raise ShimError("saved", "the sandbox is saved for its host's maintenance")
        return real_action(ctx, host, sandbox_id, what, *a, **kw)

    monkeypatch.setattr(s["conductor"].agent, "action", action)


def test_the_reconcile_never_discards_the_only_copy_when_the_old_host_is_gone(two, monkeypatch):
    # third review, 1: the discard ran before the check of the old host, removing the only copy left
    s = two
    sid = _stuck_saved_on_node2(s, monkeypatch)
    _node2_answers_saved(s, monkeypatch)
    _without_host(monkeypatch, "node1")
    assert s["conductor"]._resolve_moves(context.get_admin_context()) == 0
    assert s["node2"].shims.is_saved(sid) and _row(sid)["status"] == "moving"


def test_the_reconcile_never_rolls_back_a_move_whose_new_host_row_is_gone_and_host_delete_refuses_it(two, monkeypatch):
    # third review, 3: with the new host's row gone, the old host restored a sandbox the new host may still run
    from sandredu.cmd import manage

    s = two
    sid = _stuck_saved_on_node2(s, monkeypatch)
    for name in ("node1", "node2"):
        with pytest.raises(Exception, match="sandboxes still on"):
            manage.host_delete(context.get_admin_context(), name, placement=object())
    _without_host(monkeypatch, "node2")
    assert s["conductor"]._resolve_moves(context.get_admin_context()) == 0
    assert _row(sid)["status"] == "moving" and s["node1"].shims.is_saved(sid)        # not restored on a guess


def test_after_a_discard_a_cleanup_that_claimed_earlier_leaves_the_port_alone(two, monkeypatch):
    # third review, 2: the discard's race, as the release's: its in-marker gone, a cleanup ran in full
    import threading

    s = two
    sid = _sandbox(s)
    with monkeypatch.context() as m:
        _lost_take(s, m)
        st, r = _move(s, sid)
    assert st == 409 and s["node2"]._move_marker(sid, s["node2"].MOVED_OUT).exists(), r
    net = _Net("node2")
    s["node2"].network = net
    try:
        s["node2"]._run_cleanup(sid, "the owner process's exit, reported late", threading.Event())
    finally:
        s["node2"].network = None
    assert ("cleanup", sid) not in net.calls, net.calls


def test_the_heal_takes_an_abandoned_take_for_free(two):
    # third review, 5: a take its worker left behind kept the heal away for good
    s = two
    sid = _sandbox(s)
    st, r = _move(s, sid)
    assert st == 200, r
    n1, n2 = _rp(s, "node1"), _rp(s, "node2")
    allocs = s["fp"].allocs[sid]["allocations"]
    allocs[n1["sandredu_rp_uuid"]] = dict(allocs[n2["sandredu_rp_uuid"]])
    ctx = context.get_admin_context()
    old = datetime.datetime(2000, 1, 1)
    assert db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime(2000, 1, 2), statuses=db.LIVE_STATUSES)
    with db._main.writer.using(ctx) as session:
        from sqlalchemy import update

        from sandredu.db import models
        session.execute(update(models.Sandbox).where(models.Sandbox.id == sid).values(resizing_at=old))
    s["conductor"]._heal_allocations(ctx)
    assert set(s["fp"].allocs[sid]["allocations"]) <= {n2["compute_rp_uuid"], n2["sandredu_rp_uuid"]}


def test_a_discard_never_removes_a_copy_the_host_saved_itself(two, monkeypatch):
    # third review, A's leftovers: a finished take saved for that host's maintenance, its moved-in record not yet gone
    s = two
    sid = _sandbox(s)
    st, r = _move(s, sid)
    assert st == 200, r
    node2 = s["node2"]
    node2._move_marker(sid, node2.MOVED_IN).write_text(json.dumps({"move_id": "m-late", "at": 0}))
    status, _sid, _r = node2._save_one(sid, 5.0, node2._vmm_identity(), node2._boot_id())
    assert status == "saved" and node2.shims.is_saved(sid)
    assert node2.move_discard(context.get_admin_context(), sid, "m-late") == {"discarded": False}
    assert node2.shims.is_saved(sid) and node2.shims.workdir(sid).exists()


def test_the_report_loop_settles_a_stale_in_marker_and_finishes_a_discard_cut_short(two):
    # third review, E: an in-marker of a take that finished, its settle never come; a discard its agent's stop cut
    s = two
    sid = _sandbox(s)
    st, r = _move(s, sid)
    assert st == 200, r
    node2 = s["node2"]
    marker = node2._move_marker(sid, node2.MOVE_IN)
    marker.write_text(json.dumps({"move_id": "m-old", "at": 0}))
    node2._settle_old_moves()
    assert not marker.exists() and sid in node2.shims.clients                      # it runs there: only the marker
    other = "0000-cut-short"
    (node2.shims.dir / ".move-m9").mkdir()
    node2._move_marker(other, node2.MOVE_IN).write_text(json.dumps({"discard": True, "at": 0,
                                                                   "staging": str(node2.shims.dir / ".move-m9")}))
    node2._settle_old_moves()
    assert not node2._move_marker(other, node2.MOVE_IN).exists() and not (node2.shims.dir / ".move-m9").exists()


def test_the_reconcile_settles_the_new_host_before_its_booking_write(two, monkeypatch):
    # third review, E: a failed booking write ended the pass before the settle, which nothing called again
    s = two
    sid = _sandbox(s)
    real_take = s["node2"].move_take

    def lost(*a, **kw):
        real_take(*a, **kw)
        s["node2"]._move_marker(a[1], s["node2"].MOVE_IN).write_text(json.dumps({"move_id": kw.get("move_id") or a[2],
                                                                                 "at": 0}))
        raise TimeoutError("its answer never came")

    def down(*a, **kw):
        raise TimeoutError("node2 does not answer")

    with monkeypatch.context() as m:
        m.setattr(s["node2"], "move_take", lost)
        m.setattr(s["node2"], "move_discard", down)
        st, r = _move(s, sid)
    assert st == 409 and _row(sid)["status"] == "moving", r
    _age_move(sid, seconds=3 * 3600)
    from sandredu.placement import client as pclient

    def no_placement(*a, **kw):
        raise pclient.PlacementError("Placement answered 500")

    monkeypatch.setattr(s["conductor"].placement, "put_allocations", no_placement)
    s["conductor"]._resolve_moves(context.get_admin_context())
    assert _row(sid)["host"] == "node2"
    assert not s["node2"]._move_marker(sid, s["node2"].MOVE_IN).exists()

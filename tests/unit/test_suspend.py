"""Suspend to disk (decision D14, item 4).

POST /v1/sandboxes/{id}/action {"action": "suspend"} writes a running or paused sandbox's memory and disks to its
host's disk and ends its VM: suspended, it holds no memory, and its vCPUs and memory are no longer booked in Placement
(it keeps its disk and its slot). It keeps its id, network, files, rules, event log and lifetime, and wakes on a resume
or on its next command (an exec, a file), on the same host, once its vCPUs and memory are booked there again: a host
with no room answers 409 and it stays suspended. The fake engine carries the guest's files in its snapshots, as a real
one carries its disks and memory."""

import datetime
import pathlib
import threading

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.engines import base
from sandredu.placement import client as pclient
from sandredu.shim import core
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

ACTION = "/v1/sandboxes/{}/action"


def _template(stack):
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "vcpus": 1,
                                                            "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)


def _sandbox(stack):
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    stack["app"].drain()                        # the claim's post_claim (it moves the allocation to the owner)
    return body["sandbox"]["id"]


def _action(stack, sid, action):
    return call(stack["app"], "POST", ACTION.format(sid), {"action": action})


def _status(sid):
    return db.sandbox_get(context.get_admin_context(), sid, include_deleted=True)["status"]


def _shim(stack, sid):
    return stack["agent"].shims.clients[sid].shim


def _guests(stack):
    return stack["agent"].engines["fake"].guests


def _suspend_dir(sid):
    return pathlib.Path(CONF.state_path) / "sandboxes" / sid / core.Shim.SUSPEND_DIR


def _booked(stack, sid):
    """The resource classes the sandbox holds in Placement, over all its providers."""
    out = {}
    for res in (stack["fp"].allocs.get(sid) or {}).get("allocations", {}).values():
        out.update(res)
    return out


def _detail(r):
    """The API's refusal text (its errors list, OpenStack's style)."""
    return r["errors"][0]["detail"]


def _events(stack, sid):
    st, r = call(stack["app"], "GET", f"/v1/sandboxes/{sid}/events")
    assert st == 200, r
    return r["events"]


def test_a_suspended_sandbox_holds_no_vm_and_wakes_on_resume_with_its_files(stack):
    _template(stack)
    sid = _sandbox(stack)
    st, r = call(stack["app"], "PUT", f"/v1/sandboxes/{sid}/files?path=/root/notes.txt", raw=b"kept on disk")
    assert st == 200, r
    st, r = _action(stack, sid, "suspend")
    assert st == 200, r
    assert r["action"] == "suspend" and r["result"]["state"] == "suspended" and r["result"]["memory_mb"] == 512
    # the VM is gone; its memory and disks are on the host's disk, in the sandbox's directory
    assert sid not in _guests(stack)
    assert (_suspend_dir(sid) / "snapshot.json").exists()
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "suspended"
    st, shown = call(stack["app"], "GET", f"/v1/sandboxes/{sid}")
    assert st == 200 and shown["sandbox"]["status"] == "suspended"
    st, listed = call(stack["app"], "GET", "/v1/sandboxes?status=suspended")
    assert st == 200 and [s["id"] for s in listed["sandboxes"]] == [sid]

    st, r = _action(stack, sid, "resume")
    assert st == 200, r
    assert r["result"]["state"] == "running" and r["result"]["from"] == "disk"
    assert _status(sid) == "running" and sid in _guests(stack)
    assert not _suspend_dir(sid).exists()            # used up: the VM runs on its disk now
    st, data = call(stack["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/root/notes.txt")
    assert st == 200 and data == b"kept on disk"
    kinds = [e["kind"] for e in _events(stack, sid)]
    assert "vm.suspended" in kinds and kinds.index("vm.suspended") < len(kinds) - 1
    woke = [e for e in _events(stack, sid) if e["kind"] == "vm.resumed" and (e.get("data") or {}).get("from")]
    assert woke and woke[-1]["data"]["from"] == "disk" and woke[-1]["data"]["reason"] == "api"


def test_its_next_command_wakes_it(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "awake"]})
    assert st == 200 and r["stdout"] == "awake\n", r
    assert _status(sid) == "running" and sid in _guests(stack)
    reasons = [(e.get("data") or {}).get("reason") for e in _events(stack, sid) if e["kind"] == "vm.resumed"]
    assert "exec" in reasons
    # a background command wakes it too
    assert _action(stack, sid, "suspend")[0] == 200
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "bg"], "wait": False})
    assert st == 202, r
    assert _status(sid) == "running"


def test_a_file_read_or_write_wakes_it(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    st, r = call(stack["app"], "PUT", f"/v1/sandboxes/{sid}/files?path=/tmp/a", raw=b"one")
    assert st == 200, r
    assert _status(sid) == "running"
    assert _action(stack, sid, "suspend")[0] == 200
    st, data = call(stack["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/tmp/a")
    assert st == 200 and data == b"one"
    assert _status(sid) == "running"


def test_its_vcpus_and_memory_are_unbooked_while_suspended_and_booked_again_for_the_wake(stack):
    _template(stack)
    sid = _sandbox(stack)
    before = _booked(stack, sid)
    assert before["VCPU"] == 1 and before["MEMORY_MB"] == 512 and before[pclient.RC_SLOT] == 1
    assert _action(stack, sid, "suspend")[0] == 200
    held = _booked(stack, sid)
    assert "VCPU" not in held and "MEMORY_MB" not in held          # the host may give them to another sandbox
    assert held[pclient.RC_DISK] == before[pclient.RC_DISK] and held[pclient.RC_SLOT] == 1   # its files stay
    assert stack["fp"].allocs[sid]["project"] == "p1"             # still the owner's
    assert _action(stack, sid, "resume")[0] == 200
    assert _booked(stack, sid) == before


def test_a_wake_on_a_full_host_is_refused_and_it_stays_suspended(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    fp = stack["fp"]
    # another consumer takes all the memory left on the host's compute node meanwhile
    free = 8192 - fp.used("root-1", "MEMORY_MB")
    fp.allocs["someone-else"] = {"allocations": {"root-1": {"MEMORY_MB": free}}, "project": "p9", "user": "u9",
                                 "gen": 1, "type": "INSTANCE"}
    st, r = _action(stack, sid, "resume")
    assert st == 409 and "no room" in _detail(r) and "root-1" not in _detail(r), r
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "suspended"
    assert "MEMORY_MB" not in _booked(stack, sid)
    assert (_suspend_dir(sid) / "snapshot.json").exists()
    # a command is refused the same way, and runs once the host has room
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "x"]})
    assert st == 409, r
    del fp.allocs["someone-else"]
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "x"]})
    assert st == 200 and r["stdout"] == "x\n", r
    assert _status(sid) == "running" and _booked(stack, sid)["MEMORY_MB"] == 512


def test_suspend_is_refused_while_a_background_command_runs_and_nothing_changes(stack):
    _template(stack)
    sid = _sandbox(stack)
    st, x = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "30"], "wait": False})
    assert st == 202, x
    st, r = _action(stack, sid, "suspend")
    assert st == 409 and "background command" in _detail(r), r
    assert _status(sid) == "running" and sid in _guests(stack) and _booked(stack, sid)["MEMORY_MB"] == 512
    assert db.sandbox_get(context.get_admin_context(), sid)["resizing_at"] is None     # the take was given back
    st, _ = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}/execs/{x['exec']['id']}")
    assert st == 202
    for _ in range(200):
        if not _shim(stack, sid)._bg_running():
            break
        threading.Event().wait(0.01)
    assert _action(stack, sid, "suspend")[0] == 200


def test_suspend_twice_answers_it_as_it_is(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    st, r = _action(stack, sid, "suspend")
    assert st == 200 and r["result"] == {"state": "suspended", "already": True}, r


def test_a_paused_sandbox_can_be_suspended_and_wakes_running(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "pause")[0] == 200
    st, r = _action(stack, sid, "suspend")
    assert st == 200, r
    assert _status(sid) == "suspended"
    assert _action(stack, sid, "resume")[0] == 200
    assert _status(sid) == "running" and _shim(stack, sid).state == "running"


def test_what_a_suspended_sandbox_refuses(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    st, r = _action(stack, sid, "pause")
    assert st == 409 and r["errors"][0]["code"] == "suspended" and "memory is on disk" in _detail(r), r
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/snapshots", {"name": "x"})
    assert st == 409 and "suspended" in _detail(r), r
    st, r = call(stack["app"], "POST", ACTION.format(sid), {"action": "fork"})
    assert st == 409 and "suspended" in _detail(r), r
    st, r = call(stack["app"], "POST", ACTION.format(sid), {"action": "resize", "vcpus": 2})
    assert st == 409 and "suspended" in _detail(r), r
    # none of them woke it
    assert _status(sid) == "suspended" and sid not in _guests(stack)


def test_a_suspended_sandbox_can_be_extended_and_deleted(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    st, r = call(stack["app"], "POST", ACTION.format(sid), {"action": "extend", "timeout_s": 7200})
    assert st == 200, r
    assert _status(sid) == "suspended"
    sdir = pathlib.Path(CONF.state_path) / "sandboxes" / sid
    assert sdir.exists()
    st, _ = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st == 204
    assert _status(sid) == "deleted"
    assert not sdir.exists() and sid not in stack["fp"].allocs


def test_a_suspended_sandbox_ends_at_its_expires_at(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"expires_at": datetime.datetime.utcnow() - datetime.timedelta(minutes=1)})
    stack["conductor"].reconcile(ctx)
    assert _status(sid) == "deleted" and sid not in stack["fp"].allocs


def _aged(sid, minutes=60):
    """Made and claimed a while ago: past the report's guards for sandboxes made just before it was built."""
    then = datetime.datetime.utcnow() - datetime.timedelta(minutes=minutes)
    db.sandbox_update(context.get_admin_context(), sid, {"created_at": then, "claimed_at": then})


def test_a_suspended_sandbox_is_no_orphan_of_its_host(stack):
    """Its owner process stays (with no VM), so the host lists it as live: the conductor must not take it for a VM the
    database no longer has, and destroy it."""
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    _aged(sid)
    ctx = context.get_admin_context()
    for _ in range(2):
        stack["conductor"].report_host(ctx, {"name": "node1", "live": [sid]})
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "suspended"
    assert (_suspend_dir(sid) / "snapshot.json").exists()
    assert _action(stack, sid, "resume")[0] == 200


def test_a_suspended_sandbox_whose_owner_process_is_gone_is_gone(stack):
    """A vmm restart ends every owner process on the host, a suspended sandbox's too, and its files go with its
    directory: missing from two reports in a row, it is in error and its booking is removed, as a running one's."""
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    _aged(sid)
    ctx = context.get_admin_context()
    for _ in range(2):
        stack["conductor"].report_host(ctx, {"name": "node1", "live": []})
    assert _status(sid) == "error" and sid not in stack["fp"].allocs


def test_the_heal_gives_a_suspended_sandbox_its_disk_and_slot_back_never_vcpus_or_memory(stack):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    held = _booked(stack, sid)
    del stack["fp"].allocs[sid]                     # an audit removed it
    out = stack["conductor"]._heal_allocations(context.get_admin_context())
    assert out["allocations_restored"] == 1
    assert _booked(stack, sid) == held and "MEMORY_MB" not in _booked(stack, sid)


def test_a_suspend_whose_snapshot_fails_leaves_it_running(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    eng = stack["agent"].engines["fake"]

    def fails_paused(h, directory, snapshot_id=None, base_snapshot=None, resume=True):
        eng.pause(h)                                 # as a real engine: the VM paused, then the write failed
        raise base.EngineError("disk full")

    real = eng.snapshot
    monkeypatch.setattr(eng, "snapshot", fails_paused)
    st, r = _action(stack, sid, "suspend")
    assert st == 500, r
    monkeypatch.setattr(eng, "snapshot", real)         # never monkeypatch.undo(): it undoes the conftest's too
    assert _status(sid) == "running" and _shim(stack, sid).state == "running"
    assert sid in _guests(stack) and not _guests(stack)[sid].paused       # resumed as it was
    assert not _suspend_dir(sid).exists() and _booked(stack, sid)["MEMORY_MB"] == 512
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "on"]})
    assert st == 200 and r["stdout"] == "on\n"


def test_a_wake_that_fails_keeps_it_suspended_with_its_files_and_unbooked(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    call(stack["app"], "PUT", f"/v1/sandboxes/{sid}/files?path=/root/x", raw=b"x")
    assert _action(stack, sid, "suspend")[0] == 200
    eng = stack["agent"].engines["fake"]
    real = eng.restore

    def failing(snapshot, spec, resume=True):
        raise base.EngineError("the VMM did not start")

    monkeypatch.setattr(eng, "restore", failing)
    st, r = _action(stack, sid, "resume")
    assert st == 500, r
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "suspended"
    assert "MEMORY_MB" not in _booked(stack, sid)                  # booked for the wake, given back
    assert (_suspend_dir(sid) / "snapshot.json").exists()
    monkeypatch.setattr(eng, "restore", real)
    assert _action(stack, sid, "resume")[0] == 200
    st, data = call(stack["app"], "GET", f"/v1/sandboxes/{sid}/files?path=/root/x")
    assert st == 200 and data == b"x"


def test_a_suspend_whose_answer_was_lost_is_settled_by_asking_the_owner_process(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    agent = stack["agent"]
    real = agent.action

    def lost(ctx, sandbox_id, action, **kw):
        r = real(ctx, sandbox_id, action, **kw)
        if action == "suspend":
            raise TimeoutError("no answer")       # it was done; its answer never came
        return r

    monkeypatch.setattr(agent, "action", lost)
    st, r = _action(stack, sid, "suspend")
    assert st == 200 and r["result"]["settled"] is True, r
    assert _status(sid) == "suspended" and "MEMORY_MB" not in _booked(stack, sid)


def test_a_row_that_lags_behind_its_owner_process_still_wakes_booked(stack):
    """A suspend whose API worker stopped after the owner process suspended and before it wrote the row: the row says
    running, its booking was given back. A command, or a plain resume, wakes it through the booked wake all the same,
    and the row says running again."""
    _template(stack)
    sid = _sandbox(stack)
    ctx = context.get_admin_context()
    _shim(stack, sid).suspend()                     # the owner process, as the agent's call left it
    stack["conductor"].suspend_allocation(ctx, sid)
    assert _status(sid) == "running" and "MEMORY_MB" not in _booked(stack, sid)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "x"]})
    assert st == 200 and r["stdout"] == "x\n", r
    assert _status(sid) == "running" and _booked(stack, sid)["MEMORY_MB"] == 512
    # the same through a plain resume
    _shim(stack, sid).suspend()
    stack["conductor"].suspend_allocation(ctx, sid)
    st, r = _action(stack, sid, "resume")
    assert st == 200 and r["result"]["from"] == "disk", r
    assert _shim(stack, sid).state == "running" and _booked(stack, sid)["MEMORY_MB"] == 512


def test_the_owner_process_never_wakes_from_disk_on_a_bare_resume(stack):
    """Only the API's booked wake gives a reason; a resume without one finds it suspended, so nothing wakes a
    suspended sandbox unbooked."""
    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    shim.suspend()
    with pytest.raises(core.Suspended, match="books its vCPUs and memory first"):
        shim.resume()
    assert shim.state == "suspended"
    assert shim.resume(reason="api")["from"] == "disk"


def test_one_change_of_size_or_memory_at_a_time(stack):
    """A suspend or a wake takes the row as a resize does: another one meanwhile is refused (a suspend) or waits (a
    wake), so two never write the sandbox's booking at once."""
    _template(stack)
    sid = _sandbox(stack)
    ctx = context.get_admin_context()
    taken = db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime.utcnow() - datetime.timedelta(hours=1))
    assert taken is not None
    st, r = _action(stack, sid, "suspend")
    assert st == 409 and "being resized, suspended or resumed" in _detail(r), r
    db.sandbox_finish_resize(ctx, sid, taken)
    assert _action(stack, sid, "suspend")[0] == 200
    # a wake waits for a take under way and gives up after WAKE_WAIT_S
    taken = db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime.utcnow() - datetime.timedelta(hours=1),
                                   statuses=("suspended",))
    stack["app"].WAKE_WAIT_S = 0.3
    st, r = _action(stack, sid, "resume")
    assert st == 409 and "being suspended or resumed" in _detail(r), r
    db.sandbox_finish_transition(ctx, sid, taken, None, ())
    assert _action(stack, sid, "resume")[0] == 200


def test_finishing_never_writes_over_a_delete_that_began_meanwhile():
    ctx = context.get_admin_context()
    db.sandbox_create(ctx, {"id": "s1", "status": "running", "project_id": "p1", "host": "h", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 1, "engine": "fake", "template_id": "t1"})
    taken = db.sandbox_take_resize(ctx, "s1", stale_before=datetime.datetime.utcnow() - datetime.timedelta(hours=1),
                                   statuses=("running", "paused"))
    db.sandbox_update(ctx, "s1", {"status": "deleting"})
    assert db.sandbox_finish_transition(ctx, "s1", taken, "suspended", ("running", "paused")) is False
    row = db.sandbox_get(ctx, "s1")
    assert row["status"] == "deleting" and row["resizing_at"] is None


# -- the owner process ---------------------------------------------------------------------------------------------
@pytest.fixture
def cpu(monkeypatch):
    """The VM's CPU time as the owner process reads it, set by the test (the fake engine has no VMM process)."""
    clock = {"s": 100.0}
    monkeypatch.setattr(core.Shim, "_vm_cpu_seconds", lambda self: clock["s"])
    return clock


def test_usage_counts_suspended_seconds_as_paused_and_cpu_across_the_new_vm(stack, cpu, monkeypatch):
    _template(stack)
    cpu["s"] = 100.0
    sid = _sandbox(stack)                            # claimed at 100 CPU seconds
    shim = _shim(stack, sid)
    clock = {"t": 1000.0}
    monkeypatch.setattr(core.time, "monotonic", lambda: clock["t"])
    shim._usage_t0 = 1000.0
    cpu["s"] = 110.0                                 # 10 s of CPU, then the suspend ends that VM
    assert _action(stack, sid, "suspend")[0] == 200
    clock["t"] = 1060.0
    u = shim.usage()
    assert u["state"] == "suspended" and u["cpu_seconds"] == 10.0
    assert u["suspended_seconds"] == 60.0 and u["paused_seconds"] == 60.0     # a suspended VM's vCPUs do not run
    cpu["s"] = 0.0                                   # the new VM's process counts from its own start
    assert _action(stack, sid, "resume")[0] == 200
    cpu["s"] = 2.5
    clock["t"] = 1100.0
    u = shim.usage()
    assert u["state"] == "running" and u["cpu_seconds"] == 12.5
    assert u["suspended_seconds"] == 60.0 and u["paused_seconds"] == 60.0 and u["wall_seconds"] == 100.0


def test_usage_notifications_carry_the_suspended_seconds(stack, cpu, monkeypatch):
    from sandredu.common import rpc

    sent = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, kind, payload: sent.append((kind, payload)))
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    stack["agent"].emit_usage(context.get_admin_context())
    p = [x for k, x in sent if k == "usage" and x["sandbox_id"] == sid][-1]
    assert p["state"] == "suspended" and "suspended_seconds" in p and "suspended_seconds" in p["period"]


def test_a_command_during_a_suspend_is_told_suspended_never_run_in_a_half_suspended_vm(stack):
    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    with shim._calls_lock:
        shim._suspending = True
    try:
        with pytest.raises(core.Suspended):
            shim.exec(["echo", "x"])
        with pytest.raises(core.Suspended):
            shim.write_file("/tmp/x", b"x")
    finally:
        with shim._calls_lock:
            shim._suspending = False


def test_the_owner_process_refuses_a_pause_or_a_snapshot_of_a_suspended_sandbox(stack, tmp_path):
    """Behind the API's own check (a row that says running while the owner process is suspended): code suspended."""
    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    shim.suspend()
    with pytest.raises(core.Suspended, match="memory is on disk"):
        shim.pause()
    with pytest.raises(core.Suspended, match="resume it to take a snapshot"):
        shim.take_snapshot(str(tmp_path / "snap"))
    assert shim.state == "suspended" and not (tmp_path / "snap").exists()


def test_a_suspend_is_refused_while_a_command_uses_the_vm(stack):
    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    with shim._vm_call("exec"):                     # a command under way
        with pytest.raises(core.InvalidState, match="command or a file transfer"):
            shim.suspend()
    assert shim.state == "running"


def test_the_control_socket_answers_code_suspended(tmp_path):
    """Over the owner process's socket the code is `suspended` (not invalid_state), which the API wakes on."""
    from sandredu.shim import server

    class Stub:
        def exec(self, *a, **k):
            raise core.Suspended("exec: the sandbox is suspended")

        def suspend(self, reason="api"):
            return {"state": "suspended", "reason": reason}

    srv = server.ShimServer(str(tmp_path / "s.sock"), Stub())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        from sandredu.shim.client import ShimClient, ShimError

        c = ShimClient(str(tmp_path / "s.sock"), timeout=5)
        assert c.call("suspend") == {"state": "suspended", "reason": "api"}
        with pytest.raises(ShimError) as e:
            c.call("exec", argv=["true"])
        assert e.value.code == "suspended"
        c.close()
    finally:
        srv.shutdown()
        srv.server_close()


# -- the engine ----------------------------------------------------------------------------------------------------
def _fc(tmp_path):
    from sandredu.engines.firecracker import FirecrackerEngine

    return FirecrackerEngine(firecracker_bin="/bin/true", use_jailer=False, chroot_base=str(tmp_path / "jail"))


def test_firecracker_moves_the_scratch_disk_back_after_a_failed_suspend(tmp_path):
    from sandredu.engines import firecracker as fc

    eng = _fc(tmp_path)
    wd, out = tmp_path / "vm", tmp_path / "suspended"
    wd.mkdir()
    out.mkdir()
    (out / fc.SCRATCH_NAME).write_bytes(b"the guest's disk")        # moved out, then the suspend failed
    h = base.VMHandle(engine="firecracker", sandbox_id="s1", workdir=wd)
    eng._scratch_back(h, out)
    assert (wd / fc.SCRATCH_NAME).read_bytes() == b"the guest's disk" and not (out / fc.SCRATCH_NAME).exists()
    # a half move (a copy whose source stayed): the VM's own file stays and the copy goes
    (out / fc.SCRATCH_NAME).write_bytes(b"copy")
    eng._scratch_back(h, out)
    assert (wd / fc.SCRATCH_NAME).read_bytes() == b"the guest's disk" and not (out / fc.SCRATCH_NAME).exists()


def test_firecracker_stop_without_the_jailer_keeps_the_owner_process_files(tmp_path):
    from sandredu.engines import firecracker as fc

    eng = _fc(tmp_path)
    wd = tmp_path / "sb"
    (wd / core.Shim.SUSPEND_DIR).mkdir(parents=True)
    for name in (fc.ROOTFS_NAME, fc.API_NAME, fc.VSOCK_NAME, "events.jsonl", "shim.sock"):
        (wd / name).write_text("x")
    (wd / core.Shim.SUSPEND_DIR / "mem").write_text("m")
    h = base.VMHandle(engine="firecracker", sandbox_id="s1", workdir=wd, meta={"jailed": False})
    eng.stop(h)
    left = sorted(p.name for p in wd.iterdir())
    assert left == sorted(["events.jsonl", "shim.sock", core.Shim.SUSPEND_DIR])
    assert (wd / core.Shim.SUSPEND_DIR / "mem").read_text() == "m"


def test_firecracker_wakes_on_a_link_to_the_scratch_disk_never_a_copy(tmp_path):
    from sandredu.engines import firecracker as fc

    eng = _fc(tmp_path)
    snapdir = tmp_path / "suspended"
    snapdir.mkdir()
    for name in ("vmstate", "mem", fc.ROOTFS_NAME, fc.SCRATCH_NAME):
        (snapdir / name).write_text(name)
    snap = base.Snapshot(id="suspend-s1", engine="firecracker", directory=snapdir,
                         files={"vmstate": "vmstate", "memory": "mem", "rootfs": fc.ROOTFS_NAME,
                                "scratch": fc.SCRATCH_NAME},
                         host_fingerprint="x", vcpus=1, memory_mb=512, network=False, meta={})
    spec = base.VMSpec(sandbox_id="s1", workdir=tmp_path / "wd")
    eng.prepare_workdir(snap, spec, link_scratch=True)
    assert (tmp_path / "wd" / fc.SCRATCH_NAME).stat().st_ino == (snapdir / fc.SCRATCH_NAME).stat().st_ino
    spec2 = base.VMSpec(sandbox_id="s2", workdir=tmp_path / "wd2")
    eng.prepare_workdir(snap, spec2)                # a clone's is a copy, as before
    assert (tmp_path / "wd2" / fc.SCRATCH_NAME).stat().st_ino != (snapdir / fc.SCRATCH_NAME).stat().st_ino


def test_firecracker_wakes_over_what_a_failed_wake_left(tmp_path, monkeypatch):
    """A wake that failed after it linked the VM's files (a load that failed) left them in the VM's directory: the next
    wake clears them first, so its links do not meet files of the same names (and the rootfs copy fallback refuse)."""
    from sandredu.engines import firecracker as fc

    eng = _fc(tmp_path)
    snapdir = tmp_path / "sb" / core.Shim.SUSPEND_DIR
    snapdir.mkdir(parents=True)
    for name in ("vmstate", "mem", fc.ROOTFS_NAME, fc.SCRATCH_NAME):
        (snapdir / name).write_text(name)
    snap = base.Snapshot(id="suspend-s1", engine="firecracker", directory=snapdir,
                         files={"vmstate": "vmstate", "memory": "mem", "rootfs": fc.ROOTFS_NAME,
                                "scratch": fc.SCRATCH_NAME},
                         host_fingerprint="x", vcpus=1, memory_mb=512, network=False, meta={})
    spec = base.VMSpec(sandbox_id="s1", workdir=tmp_path / "sb")
    eng.prepare_workdir(snap, spec, link_scratch=True)          # the first wake's links, then its load failed
    (tmp_path / "sb" / "shim.sock").write_text("the owner process's")
    seen = {}

    def restore(snapshot, spec_, resume=True, link_scratch=False):
        eng.prepare_workdir(snapshot, spec_, link_scratch=link_scratch)   # raises if the old links were still there
        seen["scratch_ino"] = (spec_.workdir / fc.SCRATCH_NAME).stat().st_ino
        return base.VMHandle(engine="firecracker", sandbox_id=spec_.sandbox_id, workdir=spec_.workdir)

    monkeypatch.setattr(eng, "restore", restore)
    monkeypatch.setattr(eng, "resume", lambda h: None)
    eng.restore_suspended(snap, spec)
    assert seen["scratch_ino"] == (snapdir / fc.SCRATCH_NAME).stat().st_ino
    assert (tmp_path / "sb" / "shim.sock").read_text() == "the owner process's"


# -- the review of 8b02acf (findings F1 to F9) ---------------------------------------------------------------------
def test_f1_a_wake_whose_answer_never_came_keeps_the_booking(stack, monkeypatch):
    """No answer means the wake may still run, or still wait at the agent: its booking stays (more booked, never less),
    even when the owner process says suspended for now."""
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    agent = stack["agent"]
    real = agent.action

    def no_answer(ctx, sandbox_id, action, **kw):
        if action == "resume" and kw.get("reason"):
            raise TimeoutError("the agent did not answer")      # the wake never reached the owner process
        return real(ctx, sandbox_id, action, **kw)

    monkeypatch.setattr(agent, "action", no_answer)
    st, r = _action(stack, sid, "resume")
    assert st >= 500, r
    assert _shim(stack, sid).state == "suspended" and _booked(stack, sid)["MEMORY_MB"] == 512
    monkeypatch.setattr(agent, "action", real)
    assert _action(stack, sid, "resume")[0] == 200


def test_r1_a_bare_resume_whose_answer_never_came_books_and_wakes_nothing(stack, monkeypatch):
    """A resume asks the owner process first, with no read of the row before it (redu's speed plan of 4 Dec 2026, R1).
    A bare resume never wakes a suspended VM (only the booked wake gives a reason), so one whose answer never came
    leaves it suspended and unbooked."""
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    agent = stack["agent"]
    real = agent.action

    def no_answer(ctx, sandbox_id, action, **kw):
        if action == "resume" and not kw.get("reason"):
            raise TimeoutError("the agent did not answer")
        return real(ctx, sandbox_id, action, **kw)

    monkeypatch.setattr(agent, "action", no_answer)
    st, r = _action(stack, sid, "resume")
    assert st >= 500, r
    assert _shim(stack, sid).state == "suspended" and _status(sid) == "suspended"
    assert "MEMORY_MB" not in _booked(stack, sid)


def test_f2_an_unbook_from_a_take_that_is_no_longer_the_rows_writes_nothing(stack):
    _template(stack)
    sid = _sandbox(stack)
    ctx = context.get_admin_context()
    from sandredu.common import exception as exc
    with pytest.raises(exc.Conflict):                         # no take at all
        stack["conductor"].suspend_allocation(ctx, sid, taken_at=datetime.datetime.utcnow().isoformat())
    taken = db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime.utcnow() - datetime.timedelta(hours=1),
                                   statuses=db.LIVE_STATUSES)
    with pytest.raises(exc.Conflict):                         # an older take's late unbook
        stack["conductor"].suspend_allocation(ctx, sid,
                                              taken_at=(taken - datetime.timedelta(seconds=30)).isoformat())
    assert _booked(stack, sid)["MEMORY_MB"] == 512
    stack["conductor"].suspend_allocation(ctx, sid, taken_at=taken.isoformat())
    assert "MEMORY_MB" not in _booked(stack, sid)
    db.sandbox_finish_transition(ctx, sid, taken, None, ())


def test_f2_the_take_outlives_a_suspends_longest_call():
    from sandredu.agent.rpcapi import AgentAPI
    from sandredu.api.app import API
    assert API.RESIZE_STALE_S > AgentAPI.SNAPSHOT_RPC_S


def _proc():
    class P:
        pid = 4242

        def poll(self):
            return None
    return P()


def test_f3_firecracker_ends_a_vmm_whose_snapshot_load_got_no_answer(tmp_path, monkeypatch):
    eng = _fc(tmp_path)
    killed = []

    class Api:
        def put(self, path, body):
            raise TimeoutError("timed out")

    monkeypatch.setattr(eng, "_spawn", lambda *a, **k: (_proc(), tmp_path / "fc.sock"))
    monkeypatch.setattr(eng, "_wait_api", lambda proc, api: Api())
    monkeypatch.setattr(eng, "_kill", lambda proc: killed.append(proc))
    snapdir = tmp_path / "snap"
    snapdir.mkdir()
    snap = base.Snapshot(id="s", engine="firecracker", directory=snapdir, files={"vmstate": "vmstate", "memory": "mem"},
                         host_fingerprint="x", vcpus=1, memory_mb=512, network=False, meta={})
    with pytest.raises(TimeoutError):
        eng.restore(snap, base.VMSpec(sandbox_id="s1", workdir=tmp_path / "wd"), resume=True, prepared=True)
    assert len(killed) == 1


def test_f3_firecracker_ends_a_leftover_vmm_of_the_sandbox_before_a_wake(tmp_path, monkeypatch):
    from sandredu.vmm import server as vmm_server

    eng = _fc(tmp_path)
    calls = []
    h = base.VMHandle(engine="firecracker", sandbox_id="sandbox-0001", workdir=tmp_path / "sb")
    monkeypatch.setattr(vmm_server, "kill_leftovers", lambda sid, *a, **k: calls.append(("kill", sid)) or [])
    monkeypatch.setattr(eng, "restore", lambda *a, **k: calls.append(("restore", k.get("resume"))) or h)
    monkeypatch.setattr(eng, "resume", lambda handle: calls.append(("resume",)))
    snapdir = tmp_path / "sb" / core.Shim.SUSPEND_DIR
    snapdir.mkdir(parents=True)
    snap = base.Snapshot(id="s", engine="firecracker", directory=snapdir, files={}, host_fingerprint="x", vcpus=1,
                         memory_mb=512, network=False, meta={})
    assert eng.restore_suspended(snap, base.VMSpec(sandbox_id="sandbox-0001", workdir=tmp_path / "sb")) is h
    # a stray VMM ended first; the VM loaded paused, and resumed only once its load answered
    assert calls == [("kill", "sandbox-0001"), ("restore", False), ("resume",)]


def test_f3_a_wake_whose_resume_fails_ends_its_vmm(tmp_path, monkeypatch):
    from sandredu.vmm import server as vmm_server

    eng = _fc(tmp_path)
    killed = []
    proc = _proc()
    h = base.VMHandle(engine="firecracker", sandbox_id="s2", workdir=tmp_path / "sb", meta={"_proc": proc})
    monkeypatch.setattr(vmm_server, "kill_leftovers", lambda sid, *a, **k: [])
    monkeypatch.setattr(eng, "restore", lambda *a, **k: h)
    monkeypatch.setattr(eng, "resume", lambda handle: (_ for _ in ()).throw(TimeoutError("no answer")))
    monkeypatch.setattr(eng, "_kill", lambda p: killed.append(p))
    snapdir = tmp_path / "sb" / core.Shim.SUSPEND_DIR
    snapdir.mkdir(parents=True)
    snap = base.Snapshot(id="s", engine="firecracker", directory=snapdir, files={}, host_fingerprint="x", vcpus=1,
                         memory_mb=512, network=False, meta={})
    with pytest.raises(TimeoutError):
        eng.restore_suspended(snap, base.VMSpec(sandbox_id="s2", workdir=tmp_path / "sb"))
    assert killed == [proc]


def test_f3_deleting_a_suspended_sandbox_ends_a_stray_vmm_of_it(stack, monkeypatch):
    from sandredu.vmm import server as vmm_server

    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    asked = []
    monkeypatch.setattr(vmm_server, "kill_leftovers", lambda s, *a, **k: asked.append(s) or [])
    st, _ = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st == 204 and asked == [sid]


def _fc_vm(tmp_path):
    """A Firecracker engine and a paused VM without the jailer, its API faked: the snapshot writes what it is told."""
    from sandredu.engines import firecracker as fc

    eng = _fc(tmp_path)
    wd = tmp_path / "vm"
    wd.mkdir()
    (wd / fc.ROOTFS_NAME).write_bytes(b"rootfs")
    (wd / fc.SCRATCH_NAME).write_bytes(b"the guest's disk")

    class Api:
        def put(self, path, body):
            if path == "/snapshot/create":
                pathlib.Path(body["snapshot_path"]).write_bytes(b"state")
                pathlib.Path(body["mem_file_path"]).write_bytes(b"mem")

        def patch(self, path, body):
            pass

    eng._api = lambda handle, timeout=None: Api()
    eng.host_fingerprint = lambda: "fp"
    eng.version = lambda: "1.17.0"
    h = base.VMHandle(engine="firecracker", sandbox_id="s1", workdir=wd, state="paused",
                      meta={"jailed": False, "size": {"vcpus": 1, "memory_mb": 512}})
    return eng, h, wd


def test_f4_a_suspend_that_fails_after_the_disk_moved_puts_it_back_and_removes_what_it_wrote(tmp_path, monkeypatch):
    from sandredu.engines import firecracker as fc

    eng, h, wd = _fc_vm(tmp_path)
    out = tmp_path / "suspended"
    monkeypatch.setattr(fc.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left")))
    with pytest.raises(OSError) as e:
        eng.suspend_snapshot(h, out)
    assert not isinstance(e.value, base.DiskStranded)
    assert (wd / fc.SCRATCH_NAME).read_bytes() == b"the guest's disk"
    assert sorted(p.name for p in out.iterdir()) == []


def test_f4_a_disk_that_cannot_go_back_is_said_stranded_and_never_removed(tmp_path, monkeypatch):
    from sandredu.engines import firecracker as fc

    eng, h, wd = _fc_vm(tmp_path)
    out = tmp_path / "suspended"
    monkeypatch.setattr(fc.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left")))
    real_move = fc._move

    def move(src, dst):
        if src.parent == out:
            raise OSError("cannot move it back")
        return real_move(src, dst)

    monkeypatch.setattr(fc, "_move", move)
    with pytest.raises(base.DiskStranded):
        eng.suspend_snapshot(h, out)
    assert (out / fc.SCRATCH_NAME).read_bytes() == b"the guest's disk"


def test_f4_the_owner_process_keeps_a_stranded_disk_and_refuses_another_suspend(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    eng = stack["agent"].engines["fake"]

    def stranded(h, directory, base_snapshot=None):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "scratch.ext4").write_bytes(b"the only copy")
        raise base.DiskStranded("it stays there")

    real = eng.suspend_snapshot
    monkeypatch.setattr(eng, "suspend_snapshot", stranded)
    st, r = _action(stack, sid, "suspend")
    assert st == 500, r
    assert (_suspend_dir(sid) / "scratch.ext4").read_bytes() == b"the only copy"
    assert _shim(stack, sid).state == "running" and not _guests(stack)[sid].paused
    monkeypatch.setattr(eng, "suspend_snapshot", real)
    st, r = _action(stack, sid, "suspend")
    assert st == 409 and "an earlier suspend left files" in _detail(r), r
    assert (_suspend_dir(sid) / "scratch.ext4").read_bytes() == b"the only copy"


def test_f5_a_row_that_says_suspended_while_its_vm_runs_is_suspended_for_real(stack):
    """A wake whose answers were all lost woke the VM and left the row suspended: suspend asks the owner process, and
    suspends it, instead of answering 'already'."""
    _template(stack)
    sid = _sandbox(stack)
    ctx = context.get_admin_context()
    assert _action(stack, sid, "suspend")[0] == 200
    stack["conductor"].resume_allocation(ctx, sid)
    _shim(stack, sid).resume(reason="a wake whose answer was lost")
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "running"
    st, r = _action(stack, sid, "suspend")
    assert st == 200 and not r["result"].get("already"), r
    assert _shim(stack, sid).state == "suspended" and "MEMORY_MB" not in _booked(stack, sid)


def test_f6_the_background_check_is_made_under_the_calls_lock(stack, monkeypatch):
    """An exec_start holds its call count until its command is registered: checked under the same lock, the suspend
    either sees the count or the command."""
    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    held = []
    real = core.Shim._bg_running
    monkeypatch.setattr(core.Shim, "_bg_running", lambda self: held.append(self._calls_lock.locked()) or real(self))
    shim.suspend()
    assert held and all(held)


def test_f8_the_guest_clock_is_set_before_calls_pass_the_gate(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    shim.suspend()
    seen = []
    real = core.Shim._acquire
    monkeypatch.setattr(core.Shim, "_acquire", lambda self: seen.append(self.state) or real(self))
    shim.resume(reason="api")
    assert seen and seen[0] == "suspended"          # the set_time's connection, while calls still get Suspended


def test_f9_an_engine_that_cannot_stop_a_vm_and_keep_its_directory_never_suspends(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    from tests.unit.fakes import FakeEngine
    monkeypatch.setattr(FakeEngine, "suspends", False)
    st, r = _action(stack, sid, "suspend")
    assert st == 409 and "cannot suspend" in _detail(r), r
    assert _status(sid) == "running" and sid in _guests(stack) and _booked(stack, sid)["MEMORY_MB"] == 512
    with pytest.raises(base.Unsupported):
        base.Engine.stop(stack["agent"].engines["fake"], None)


def test_r1_an_operator_turns_suspend_off_with_its_own_rule(stack, tmp_path):
    """During an upgrade from before suspend, "sandredu:sandbox:suspend": "!" stops every suspend (a conductor from
    before it destroys a suspended sandbox as an orphan), while pause and resume go on."""
    from sandredu.common import policy

    _template(stack)
    sid = _sandbox(stack)
    rules = tmp_path / "policy.yaml"
    rules.write_text('"sandredu:sandbox:suspend": "!"\n')
    policy.get_enforcer()
    CONF.set_override("policy_file", str(rules), group="oslo_policy")
    policy.reset()
    try:
        st, r = _action(stack, sid, "suspend")
        assert st == 403, r
        assert _status(sid) == "running" and sid in _guests(stack)
        assert _action(stack, sid, "pause")[0] == 200 and _action(stack, sid, "resume")[0] == 200
    finally:
        CONF.clear_override("policy_file", group="oslo_policy")
        policy.reset()
    assert _action(stack, sid, "suspend")[0] == 200


def test_r3_a_sandbox_whose_owner_process_is_from_before_suspend_answers_409(stack, monkeypatch):
    from sandredu.shim import server as shim_server

    _template(stack)
    sid = _sandbox(stack)
    real = shim_server.dispatch

    def old_owner(shim, req, on_destroy):
        if req.get("op") == "suspend":
            raise ValueError(f"unknown op {req['op']!r}")       # what an owner process from before suspend answers
        return real(shim, req, on_destroy)

    monkeypatch.setattr(shim_server, "dispatch", old_owner)
    st, r = _action(stack, sid, "suspend")
    assert st == 409 and "started before its host could suspend" in _detail(r), r
    assert _status(sid) == "running" and _booked(stack, sid)["MEMORY_MB"] == 512
    assert db.sandbox_get(context.get_admin_context(), sid)["resizing_at"] is None


def test_f7_a_usage_read_across_a_suspend_never_counts_the_ended_vm_again(stack, monkeypatch):
    """A usage() that read the old VM's CPU time while a suspend banked it must not write that reading back after the
    bank: it would count the ended VM's time twice for the whole suspension (the skeptic's check of finding F7)."""
    _template(stack)
    clock = {"s": 100.0}
    release = threading.Event()

    def cpu_seconds(self):
        if threading.current_thread().name == "usage-reader":
            release.wait(5)                     # this read is held while the suspend runs
        return clock["s"]

    monkeypatch.setattr(core.Shim, "_vm_cpu_seconds", cpu_seconds)
    sid = _sandbox(stack)                       # claimed at 100 CPU seconds
    shim = _shim(stack, sid)
    clock["s"] = 110.0
    reader = threading.Thread(target=shim.usage, name="usage-reader")
    reader.start()
    threading.Timer(0.3, release.set).start()
    shim.suspend()                              # banks 10
    reader.join(5)
    assert shim.usage()["cpu_seconds"] == 10.0


# -- a pause's and a resume's database work (redu's speed plan of 4 Dec 2026, R1 to R3) --------------------------------

def _db_spy(monkeypatch):
    """Every read of a sandbox's row, and each status write with whether it read the row back and ran hot."""
    from sandredu.db import ping

    seen = {"reads": 0, "hot_reads": 0, "writes": []}
    real_get, real_update = db.sandbox_get, db.sandbox_update

    def get(*a, **kw):
        seen["reads"] += 1
        seen["hot_reads"] += bool(ping._HOT.get())
        return real_get(*a, **kw)

    def update(ctx, sandbox_id, values, *a, **kw):
        if set(values) == {"status"}:
            seen["writes"].append((values["status"], kw.get("return_row", True), bool(ping._HOT.get())))
        return real_update(ctx, sandbox_id, values, *a, **kw)

    monkeypatch.setattr(db, "sandbox_get", get)
    monkeypatch.setattr(db, "sandbox_update", update)
    return seen


def test_r1_to_r3_a_pause_and_a_resume_read_no_row_and_write_without_reading_back_on_a_kept_connection(stack,
                                                                                                         monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    seen = _db_spy(monkeypatch)
    assert _action(stack, sid, "pause")[0] == 200 and _action(stack, sid, "resume")[0] == 200
    assert seen["reads"] == 0                                        # the process knows where it is: no read at all
    assert seen["writes"] == [("paused", False, True), ("running", False, True)]
    assert _status(sid) == "running"
    # where it is not known yet: one read, made hot, and still none before the resume
    reads = seen["reads"]
    stack["app"]._where.pop(sid)
    assert _action(stack, sid, "pause")[0] == 200
    stack["app"]._where.pop(sid)
    assert _action(stack, sid, "resume")[0] == 200
    assert seen["reads"] - reads == 2 and seen["hot_reads"] == 2 and _status(sid) == "running"


def test_r1_a_row_left_suspended_while_its_vm_runs_is_settled_by_the_booked_wake_as_before(stack):
    """A wake whose answers were all lost woke the VM and left the row suspended (as in F5): the resume's refusal
    (invalid_state) is followed by a read of the row, and the booked wake settles it, as the read before every resume
    did; the row says running after."""
    _template(stack)
    sid = _sandbox(stack)
    ctx = context.get_admin_context()
    assert _action(stack, sid, "suspend")[0] == 200
    stack["conductor"].resume_allocation(ctx, sid)
    _shim(stack, sid).resume(reason="a wake whose answer was lost")
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "running"
    st, r = _action(stack, sid, "resume")
    assert st == 200, r
    assert _status(sid) == "running" and _shim(stack, sid).state == "running"
    # a running sandbox's row: the refusal stays a refusal
    st, r = _action(stack, sid, "resume")
    assert st == 409, r


def test_r1_a_suspended_row_read_on_a_miss_goes_to_the_booked_wake_without_asking_first(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "suspend")[0] == 200
    agent = stack["agent"]
    real, asked = agent.action, []
    monkeypatch.setattr(agent, "action", lambda ctx, s, action, **kw: asked.append((action, kw.get("reason"))) or
                        real(ctx, s, action, **kw))
    stack["app"]._where.pop(sid)
    st, r = _action(stack, sid, "resume")
    assert st == 200 and r["result"]["from"] == "disk", r
    assert asked == [("resume", "api")]                              # the wake's own call only

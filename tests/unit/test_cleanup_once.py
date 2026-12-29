"""A sandbox is cleaned up once on its host (measured in the 2025.1 soak, RUNLOG 2026-11-07 13:06: the vmm reports
every owner process once more after it exited, also the ones the agent destroyed for an API delete, and each such
report cost a second cleanup with a Neutron port lookup, OVS and netns commands: 1947 of them for 1951 sandboxes),
and a report built just before a delete finished does not call the sandbox an orphan (15 false warnings)."""

import datetime as dt

from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)


def _two_sandboxes(stack):  # noqa: F811
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)
    ids = []
    for _ in range(2):
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 201, body
        ids.append(body["sandbox"]["id"])
    return ids


def test_an_owner_process_the_agent_destroyed_is_not_cleaned_up_again(stack, monkeypatch):  # noqa: F811
    import sandredu.vmm.server as vmm_server

    agent = stack["agent"]
    deleted, crashed = _two_sandboxes(stack)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{deleted}")[0] == 204
    cleanups = []
    real = agent._cleanup
    monkeypatch.setattr(agent, "_cleanup", lambda sid, reason="cleanup", **kw: cleanups.append((sid, reason)) or real(
        sid, reason))

    class FakeVMM:
        def __init__(self, path):
            pass

        def call(self, op, **kw):          # both owner processes exited: one destroyed by the agent, one crashed
            return {"shims": [{"sandbox_id": deleted, "pid": 1, "alive": False, "returncode": 0},
                              {"sandbox_id": crashed, "pid": 2, "alive": False, "returncode": -9}]}

    monkeypatch.setattr(vmm_server, "VMMClient", FakeVMM)
    monkeypatch.setattr(agent, "conductor", None)          # only the agent's side of the report
    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    try:
        agent.report()
    finally:
        CONF.set_override("shim_mode", "inline", group="agent")
        CONF.clear_override("shim_launcher", group="agent")
    agent.drain()                                          # the report loop cleans up in the background
    assert cleanups == [(crashed, "owner process exited")]


def test_a_report_built_before_a_delete_finished_names_no_orphan(stack, caplog):  # noqa: F811
    agent, c = stack["agent"], stack["conductor"]
    sid, _ = _two_sandboxes(stack)
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"status": "deleted", "deleted_at": db._now()})   # deleted a moment ago
    shim = agent.shims.client(sid).shim
    c.report_host(ctx, {"name": "node1", "live": [sid]})                          # built before that delete
    assert shim.state == "running" and "deleted or unknown in the database" not in caplog.text
    old = db._now() - dt.timedelta(seconds=c.ORPHAN_GRACE_S + 1)
    db.sandbox_update(ctx, sid, {"deleted_at": old})
    c.report_host(ctx, {"name": "node1", "live": [sid]})                          # still running a minute later
    assert shim.state == "destroyed"


def test_a_second_destroy_of_a_destroyed_sandbox_does_nothing(stack, monkeypatch):  # noqa: F811
    # an orphan report racing the delete, or a reconcile of a delete in flight, destroyed again; with no port id
    # left the agent looked the port up by device_id, where it could find a port already back in the pool
    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    cleanups = []
    real = agent._cleanup
    monkeypatch.setattr(agent, "_cleanup",
                        lambda s, reason="cleanup", **kw: cleanups.append(s) or real(s, reason, **kw))
    assert agent.destroy(context.get_admin_context(), sid, reason="orphan: not live in the database") == \
        {"destroyed": sid}
    assert cleanups == []


def test_the_orphan_check_goes_by_when_the_report_was_built(stack):  # noqa: F811
    # signed reports carry when the agent built them: a report built before the delete names no orphan, one built
    # after it does at once (the one-minute grace counted from the conductor's clock held a missed delete's VM up to
    # a minute after its host was back; review of 2026-11-07)
    import time

    agent, c = stack["agent"], stack["conductor"]
    sid, _ = _two_sandboxes(stack)
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"status": "deleted", "deleted_at": db._now()})
    shim = agent.shims.client(sid).shim
    c.report_host(ctx, {"name": "node1", "live": [sid], "signed_at": time.time() - 10})   # built before
    assert shim.state == "running"
    c.report_host(ctx, {"name": "node1", "live": [sid], "signed_at": time.time() + 3})    # built after
    assert shim.state == "destroyed"


def test_the_cleanup_record_is_pruned_whatever_launches_owner_processes(stack, monkeypatch):  # noqa: F811
    # it was pruned only while handling the vmm's list, so with the inline or local launcher it grew forever
    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    assert agent._cleaned_already(sid)
    monkeypatch.setattr(agent, "conductor", None)
    monkeypatch.setattr(agent, "CLEANED_KEEP_S", -1.0)
    agent.report()
    assert sid not in agent._cleanups          # pruned by the report itself, not by a later lookup


def test_finished_warm_fills_are_not_kept(stack):  # noqa: F811
    # every fill's Thread stayed in the agent's set until shutdown (about 2.2 KB each; review of 2026-11-07)
    import time

    agent = stack["agent"]
    _two_sandboxes(stack)                    # 2 warm fills, then 2 claims
    deadline = time.monotonic() + 10
    while any(t.is_alive() for t in agent._fills) and time.monotonic() < deadline:
        time.sleep(0.01)
    finished = set(agent._fills)
    assert finished and not any(t.is_alive() for t in finished)
    stack["conductor"].plan_warm()           # 2 refills: each new fill drops the finished ones
    assert not finished & agent._fills
    wait_warm(2)


def test_a_destroy_during_a_slow_start_stops_the_vm_when_the_start_ends(stack, monkeypatch):  # noqa: F811
    # second review of 2026-11-07: the reconciler deleted a fill stuck in building; the agent recorded the destroy
    # though nothing ran yet, the fill then started the VM, and every later destroy returned early for an hour
    import threading
    import time

    agent, c = stack["agent"], stack["conductor"]
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    gate = threading.Event()
    real_snapshot = agent.templates.snapshot
    monkeypatch.setattr(agent.templates, "snapshot", lambda *a, **kw: gate.wait(10) and real_snapshot(*a, **kw))
    assert c.plan_warm()["created"] == 2
    ctx = context.get_admin_context()
    sid = db.sandbox_list(ctx, statuses=["building"], include_warm=True)[0]["id"]
    assert c.delete_sandbox(ctx, sid)["status"] == "deleted"          # the agent defers its destroy
    gate.set()                                                        # the start ends, then cleans up
    deadline = time.monotonic() + 10
    while sid in agent._starting or sid in agent._cleanup_running:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    agent.drain()
    assert sid not in agent.shims.clients and agent._cleaned_already(sid)
    assert sid not in agent._live_for_report()
    # a start for a sandbox destroyed here is refused
    try:
        agent._start(ctx, {"id": sid}, {}, warm=True)
        raise AssertionError("a destroyed sandbox started again")
    except exception.Conflict:
        pass


def test_two_destroys_at_once_clean_up_once(stack, monkeypatch):  # noqa: F811
    # both ran the cleanup, and the second looked the port up by device_id while the first returned it to the pool
    import threading
    import time

    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    work = []
    real = agent.shims.destroy

    def slow_destroy(s, reason="api"):
        work.append(s)
        time.sleep(0.2)
        return real(s, reason=reason)

    monkeypatch.setattr(agent.shims, "destroy", slow_destroy)
    go = threading.Barrier(2)

    def destroy():
        go.wait()
        agent.destroy(context.get_admin_context(), sid, reason="race")

    ts = [threading.Thread(target=destroy) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert work == [sid] and agent._nothing_left(sid)


def test_a_report_lists_sandboxes_being_started(stack, monkeypatch):  # noqa: F811
    # a report built while a cold create's VM was starting reached the conductor after the row went running; the
    # conductor then marked the sandbox gone from its host (error) and dropped its allocation
    agent = stack["agent"]
    with agent._cleanups_lock:
        agent._starting.add("being-started")
    try:
        assert "being-started" in agent._live_for_report()
    finally:
        with agent._cleanups_lock:
            agent._starting.discard("being-started")


def _template_g(stack, warm=None):  # noqa: F811
    body = {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]), "visibility": "public"}
    if warm is not None:
        body["extra"] = {"warm": warm}
    st, b = call(stack["app"], "POST", "/v1/templates", body, roles="admin,member,reader")
    assert st == 201, b
    return b["template"]


def test_a_delete_during_a_cold_build_leaves_the_row_deleted_and_sends_one_delete_end(stack, monkeypatch):  # noqa
    # third review of 2026-11-07: the build's error path set the deleted row to error, the reconciler deleted it
    # again at its expiry, and billing got two delete.end
    import threading
    import time

    from sandredu.common import rpc

    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    _template_g(stack, warm=0)
    notes = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, ev, payload: notes.append((ev, payload.get("sandbox_id"))))
    gate = threading.Event()
    real_snapshot = agent.templates.snapshot
    monkeypatch.setattr(agent.templates, "snapshot", lambda *a, **kw: gate.wait(10) and real_snapshot(*a, **kw))
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", call(app, "POST", "/v1/sandboxes", {"template": "g"})))
    t.start()
    ctx = context.get_admin_context()
    deadline = time.monotonic() + 5
    sid = None
    while sid is None or sid not in agent._starting:
        rows = db.sandbox_list(ctx, statuses=["building"])
        sid = rows[0]["id"] if rows else None
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert c.delete_sandbox(ctx, sid)["status"] == "deleted"   # the user deletes it while it is built
    gate.set()
    t.join(10)
    st, body = out["r"]
    assert st == 409 and body["errors"][0]["title"] == "SandboxDestroyed", (st, body)
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted"
    db.sandbox_update(ctx, sid, {"expires_at": db._now() - dt.timedelta(seconds=5)})
    c.reconcile()
    assert [n for n in notes if n == ("delete.end", sid)] == [("delete.end", sid)]
    agent.drain()
    assert sid not in agent.shims.clients


def test_sandbox_destroyed_crosses_two_rpc_hops_as_a_409():
    # it was defined in the agent's module, which oslo.messaging does not rebuild exceptions from: a 500 when deployed
    import sys

    from oslo_messaging._drivers import common as mcommon

    from sandredu.api.app import _remote_error
    from sandredu.common.rpc import ALLOWED_EXMODS

    def hop(exc):
        try:
            raise exc
        except Exception:  # noqa: BLE001
            return mcommon.deserialize_remote_exception(mcommon.serialize_remote_exception(sys.exc_info()),
                                                        ALLOWED_EXMODS)

    at_api = hop(hop(exception.SandboxDestroyed(id="sb-1", when="while")))   # agent -> conductor -> API
    resp = _remote_error(at_api)
    assert resp.status_int == 409 and resp.json["errors"][0]["title"] == "SandboxDestroyed"


def test_the_report_loop_does_not_wait_for_a_cleanup_another_thread_runs(stack):  # noqa: F811
    # a destroy whose cleanup waits on Neutron made the report thread wait with it, and the host look down
    import threading
    import time

    agent = stack["agent"]
    ev = threading.Event()
    with agent._cleanups_lock:
        agent._cleanup_running["sb-x"] = ev
    t0 = time.monotonic()
    agent._cleanup("sb-x", reason="owner process exited", wait=False)
    assert time.monotonic() - t0 < 0.1
    threading.Timer(0.2, ev.set).start()
    t0 = time.monotonic()
    agent._cleanup("sb-x", reason="api")                       # a destroy waits for the running one
    assert 0.15 <= time.monotonic() - t0 < 5
    with agent._cleanups_lock:
        agent._cleanup_running.pop("sb-x", None)


def test_a_start_that_ends_during_the_report_scan_is_still_listed(stack, monkeypatch):  # noqa: F811
    agent = stack["agent"]
    with agent._cleanups_lock:
        agent._starting.add("being-started")
    real_live = agent.shims.live

    def live(*a, **kw):
        found = real_live(*a, **kw)      # scanned before its owner process had a socket
        with agent._cleanups_lock:       # and the start ends during the scan
            agent._starting.discard("being-started")
        return found

    monkeypatch.setattr(agent.shims, "live", live)
    assert "being-started" in agent._live_for_report()


# -- sixth review of 2026-11-07 (7a232b5 alone) ------------------------------------------------------------------

def test_a_delete_as_a_cold_build_ends_leaves_the_row_deleted(stack, monkeypatch):  # noqa: F811
    # the delete came after the agent's build returned and before the conductor wrote "running": the deleted row
    # came back as running, the create answered 201 for a destroyed sandbox, and create.end came after delete.end
    from sandredu.common import rpc

    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    _template_g(stack, warm=0)
    notes = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, ev, payload: notes.append((ev, payload.get("sandbox_id"))))
    ctx = context.get_admin_context()
    real_build = agent.build_sandbox

    def build_then_delete(ctx_, sandbox, *a, **kw):
        r = real_build(ctx_, sandbox, *a, **kw)
        assert c.delete_sandbox(ctx, sandbox["id"])["status"] == "deleted"     # the user deletes it right then
        return r

    monkeypatch.setattr(agent, "build_sandbox", build_then_delete)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 409 and body["errors"][0]["title"] == "SandboxDestroyed", (st, body)
    sid = [n[1] for n in notes if n[0] == "delete.end"][0]
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted"
    assert ("create.end", sid) not in notes and notes.count(("delete.end", sid)) == 1, notes
    agent.drain()
    assert sid not in agent.shims.clients and sid not in stack["fp"].allocs


def test_a_destroy_during_a_cold_builds_claim_waits_for_the_claim_and_fails_the_build(stack, monkeypatch):  # noqa
    # the claim ran after the start window: the destroy went ahead beside it (it waited for the owner process's
    # lock), and the build answered as if nothing happened
    import threading

    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    _template_g(stack, warm=0)
    ctx = context.get_admin_context()
    seen = {}
    real_client = agent.shims.client

    def client(sid):
        inner = real_client(sid)

        class During:
            def __getattr__(self, name):
                return getattr(inner, name)

            def call(self, op, **kw):
                if op == "claim":
                    t = threading.Thread(target=lambda: seen.setdefault("delete", c.delete_sandbox(ctx, sid)))
                    t.start()
                    t.join(2)                                  # the delete does not wait for the claim
                    seen["delete_ended_during_claim"] = not t.is_alive()
                    seen["thread"] = t
                return inner.call(op, **kw)
        return During()

    monkeypatch.setattr(agent.shims, "client", client)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    seen["thread"].join(10)
    assert seen["delete_ended_during_claim"] and seen["delete"]["status"] == "deleted", seen
    assert st == 409 and body["errors"][0]["title"] == "SandboxDestroyed", (st, body)
    agent.drain()
    sid = seen["delete"]["id"]
    assert agent._nothing_left(sid) and sid not in agent.shims.clients


def test_a_destroy_deferred_during_a_start_that_fails_still_cleans_up(stack, monkeypatch):  # noqa: F811
    # the conductor stopped waiting for a slow cold build and asked for a destroy, which was deferred to the
    # start's end; the start then failed, the deferred destroy was dropped, and the VM stayed
    import threading

    agent = stack["agent"]
    tpl = _template_g(stack, warm=0)
    ctx = context.get_admin_context()
    row = db.sandbox_create(ctx, {"id": "sb-late", "template_id": tpl["id"], "engine": "fake", "host": "node1",
                                  "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "building",
                                  "project_id": "p1"})
    gate = threading.Event()
    real_start_vm = agent._start_vm

    def start_vm_then_fail(*a, **kw):
        gate.wait(10)
        real_start_vm(*a, **kw)                    # the VM runs
        raise RuntimeError("failed after the VM started")

    monkeypatch.setattr(agent, "_start_vm", start_vm_then_fail)
    out = {}

    def build():
        try:
            agent.build_sandbox(ctx, row, db.template_get(ctx, tpl["id"]), owner={"project_id": "p1",
                                                                                   "user_id": "alice"})
        except Exception as e:  # noqa: BLE001
            out["error"] = e

    t = threading.Thread(target=build)
    t.start()
    while "sb-late" not in agent._starting:
        assert t.is_alive()
    assert agent.destroy(ctx, "sb-late", reason="build failed or timed out")["deferred"]
    gate.set()
    t.join(10)
    assert isinstance(out.get("error"), exception.SandboxDestroyed), out
    assert "sb-late" not in agent.shims.clients and agent._nothing_left("sb-late")


def test_a_destroy_waits_for_a_running_cleanup_and_runs_it_again_when_it_failed(stack, monkeypatch):  # noqa: F811
    # destroy returned at once while another thread's cleanup ran; when that one failed, nothing was recorded and
    # nothing tried again, though the destroy had answered "destroyed"
    import threading
    import time

    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    gate = threading.Event()
    reasons = []
    real = agent.shims.destroy

    def destroy_fails_first(s, reason="api"):
        reasons.append(reason)
        if len(reasons) == 1:
            gate.wait(10)
            raise RuntimeError("the vmm went away")
        return real(s, reason=reason)

    monkeypatch.setattr(agent.shims, "destroy", destroy_fails_first)

    def first_cleanup():                                      # the report loop's, for an owner process gone
        try:
            agent._cleanup(sid, "owner process gone", wait=False)
        except RuntimeError:
            pass

    first = threading.Thread(target=first_cleanup)
    first.start()
    deadline = time.monotonic() + 5
    while sid not in agent._cleanup_running:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", agent.destroy(context.get_admin_context(), sid)))
    t.start()
    t.join(0.3)
    assert t.is_alive(), out                                  # it waits for the running cleanup
    gate.set()
    t.join(10)
    first.join(5)
    # the answer carries the final usage reading of the cleanup it ran itself (migration 0014)
    assert out["r"]["destroyed"] == sid and out["r"]["usage"]["final"] is True, out
    assert set(out["r"]) == {"destroyed", "usage"} and reasons == ["owner process gone", "api"], (out, reasons)
    agent.drain()
    assert agent._nothing_left(sid) and sid not in agent._cleanup_failed


def test_a_failed_cleanup_refuses_a_later_start_of_the_id(stack, monkeypatch):  # noqa: F811
    agent = stack["agent"]
    monkeypatch.setattr(agent.shims, "destroy", lambda s, reason="api": (_ for _ in ()).throw(RuntimeError("x")))
    try:
        agent.destroy(context.get_admin_context(), "sb-f", reason="api")
        raise AssertionError("the failed cleanup was not reported")
    except RuntimeError:
        pass
    try:
        agent._start(context.get_admin_context(), {"id": "sb-f"}, {}, warm=True)
        raise AssertionError("a sandbox whose cleanup failed started")
    except exception.SandboxDestroyed:
        pass


def test_the_report_does_not_wait_for_a_dead_owner_processes_cleanup(stack, monkeypatch):  # noqa: F811
    # the report loop ran the cleanup itself: for a port it did not know it called Neutron, and the report came
    # late (with `wait=False` it only skipped waiting for other threads' cleanups)
    import threading
    import time

    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    gate = threading.Event()
    real = agent.shims.destroy
    monkeypatch.setattr(agent.shims, "destroy", lambda s, reason="api": gate.wait(10) and real(s, reason=reason))
    monkeypatch.setattr(agent.shims, "dead", lambda: [sid])
    sent = []
    monkeypatch.setattr(agent.conductor, "report_host", lambda ctx, report: sent.append(report["name"]))
    t0 = time.monotonic()
    agent.report()
    assert time.monotonic() - t0 < 2 and sent == ["node1"], sent
    gate.set()
    agent.drain()
    assert agent._nothing_left(sid)


def test_an_error_while_checking_owner_processes_does_not_skip_the_report(stack, monkeypatch):  # noqa: F811
    agent = stack["agent"]
    monkeypatch.setattr(agent.shims, "dead", lambda: (_ for _ in ()).throw(RuntimeError("vmm socket gone")))
    sent = []
    monkeypatch.setattr(agent.conductor, "report_host", lambda ctx, report: sent.append(report["name"]))
    agent.report()
    assert sent == ["node1"]


def test_no_start_slips_in_while_destroy_decides(stack, monkeypatch):  # noqa: F811
    # destroy checks the starting set, whether anything is left, and claims the cleanup in one lock hold: in
    # separate holds a start that came between them was cleaned half way and then went on (third review)
    import threading

    agent = stack["agent"]
    ctx = context.get_admin_context()
    started, refused = [], []
    monkeypatch.setattr(agent, "_start_vm", lambda *a, **kw: started.append(1) or {})
    me = threading.current_thread()

    class HookLock:
        """The agent's lock; when the destroy releases it the first time, a start of the same id runs."""
        def __init__(self, inner):
            self.inner, self.armed = inner, True

        def __enter__(self):
            self.inner.acquire()
            return self

        def __exit__(self, *exc):
            self.inner.release()
            if self.armed and threading.current_thread() is me:
                self.armed = False
                try:
                    agent._start(ctx, {"id": "sb-race"}, {}, warm=True)
                except exception.SandboxDestroyed:
                    refused.append(1)
            return False

    monkeypatch.setattr(agent, "_cleanups_lock", HookLock(agent._cleanups_lock))
    agent.destroy(ctx, "sb-race", reason="api")
    assert refused == [1] and started == [], (refused, started)


# -- seventh review of 2026-11-07 (ddd45be and 640fcb5) ----------------------------------------------------------

def test_a_destroy_waits_less_than_its_caller(stack):  # noqa: F811
    # it waited up to 120 s for another thread's cleanup while the conductor's call gave up after 60 s
    agent = stack["agent"]
    for rpc_timeout, want in ((60, 50.0), (20, 10.0), (8, 5.0), (600, 120.0)):
        CONF.set_override("rpc_timeout", rpc_timeout, group="api")
        try:
            assert agent._destroy_wait_s() == want, rpc_timeout
        finally:
            CONF.clear_override("rpc_timeout", group="api")


def test_a_report_time_far_behind_does_not_keep_a_deleted_sandbox_running(stack):  # noqa: F811
    # the orphan check took the report's time as given: an agent clock an hour behind (unchecked without a secret)
    # made every delete of the last hour look newer than the report, and their VMs ran on
    import time

    agent, c = stack["agent"], stack["conductor"]
    sid, _ = _two_sandboxes(stack)
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"status": "deleted", "deleted_at": db._now() - dt.timedelta(minutes=5)})
    shim = agent.shims.client(sid).shim
    c.report_host(ctx, {"name": "node1", "live": [sid], "signed_at": time.time() - 3600})
    assert shim.state == "destroyed"


def test_the_report_loops_cleanups_run_four_at_a_time(stack, monkeypatch):  # noqa: F811
    # one thread each, with no limit: a vmm restart ends every owner process at once
    import threading
    import time

    agent = stack["agent"]
    gate = threading.Event()
    lock = threading.Lock()
    running, most, ran = [0], [0], []

    def slow_destroy(s, reason="api"):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        gate.wait(10)
        with lock:
            running[0] -= 1
            ran.append(s)

    monkeypatch.setattr(agent.shims, "destroy", slow_destroy)
    for i in range(10):
        agent._cleanup_in_background(f"gone-{i}", "owner process gone")
    deadline = time.monotonic() + 5
    while running[0] < 4:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    time.sleep(0.2)
    assert running[0] == 4
    gate.set()
    agent.drain()
    assert most[0] == 4 and sorted(ran) == sorted(f"gone-{i}" for i in range(10)), (most, ran)


def test_a_failed_cleanup_is_tried_again_by_the_report_loop_with_its_port(stack, monkeypatch):  # noqa: F811
    # a failed network cleanup was tried again only by a later destroy (the vmm reports an exit once), and the
    # port id was dropped before the network part, so a retry had to look the port up in Neutron
    import types

    agent = stack["agent"]
    calls = []

    class Net:
        pool = None

        def cleanup(self, sid, port_id, recycle_network=None, ovs_port=None, port=None):
            calls.append(port_id)
            if len(calls) == 1:
                raise RuntimeError("neutron did not answer")

    monkeypatch.setattr(agent, "network", Net())
    monkeypatch.setattr(agent, "conductor", None)
    monkeypatch.setattr(agent, "CLEANUP_RETRY_S", 0.0)
    agent.netinfo["sb-net"] = types.SimpleNamespace(port_id="port-1", network_id="net-1", recyclable=False,
                                                    ovs_port=None)
    agent._cleanup_in_background("sb-net", "owner process gone")
    agent.drain()
    assert "sb-net" in agent._cleanup_failed and calls == ["port-1"]
    agent.report()
    agent.drain()
    assert calls == ["port-1", "port-1"] and agent._nothing_left("sb-net") and "sb-net" not in agent._cleanup_failed


# -- eighth review of 2026-11-07 (452ded1) ---------------------------------------------------------------------

def test_a_cleanup_whose_vmm_did_not_answer_still_cleans_the_network_and_is_tried_again(stack, monkeypatch):  # noqa
    # the owner process was gone and the vmm did not answer when its VMMs were to be stopped: the failure was only
    # logged, the cleanup counted as done, and such a VMM ran on
    import types

    agent = stack["agent"]
    ports = []

    class Net:
        pool = None

        def cleanup(self, sid, port_id, recycle_network=None, ovs_port=None, port=None):
            ports.append(port_id)

        def retry_failed_deletes(self):
            return 0

        def moves_due(self):
            return []

    monkeypatch.setattr(agent, "network", Net())
    monkeypatch.setattr(agent, "conductor", None)
    monkeypatch.setattr(agent, "CLEANUP_RETRY_S", 0.0)
    answers = iter([False, True])                       # the vmm does not answer, then does
    monkeypatch.setattr(agent.shims, "_kill_leftover_vmms", lambda sid: next(answers))
    agent.netinfo["sb-gone"] = types.SimpleNamespace(port_id="port-9", network_id="n", recyclable=False,
                                                    ovs_port=None)
    agent._cleanup_in_background("sb-gone", "owner process gone")
    agent.drain()
    assert ports == ["port-9"] and "sb-gone" in agent._cleanup_failed and "sb-gone" not in agent.netinfo
    agent.report()
    agent.drain()
    assert agent._nothing_left("sb-gone") and ports == ["port-9", None]


def test_the_report_loops_cleanups_run_on_daemon_threads(stack, monkeypatch):  # noqa: F811
    # an executor's threads are joined when the process exits: a cleanup stuck in ovs-vsctl kept a stopping agent
    # alive past its drain
    import threading
    import time

    agent = stack["agent"]
    gate = threading.Event()
    monkeypatch.setattr(agent.shims, "destroy", lambda s, reason="api": gate.wait(5))
    agent._cleanup_in_background("sb-d", "owner process gone")
    deadline = time.monotonic() + 5
    while not [t for t in threading.enumerate() if t.name.startswith("cleanup")]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert all(t.daemon for t in threading.enumerate() if t.name.startswith("cleanup"))
    gate.set()
    agent.drain()


# -- ninth review of 2026-11-07 (c0429a1, b81f605) --------------------------------------------------------------

def test_a_failed_warm_fill_is_reported_also_when_its_cleanup_fails(stack, monkeypatch):  # noqa: F811
    # b81f605 let the cleanup raise (the vmm or Neutron did not answer), which skipped warm_failed: the rows stayed
    # building for build_timeout with their allocations, and the planner counted them
    agent, c = stack["agent"], stack["conductor"]
    _template_g(stack)
    failed = []
    monkeypatch.setattr(agent, "_start_vm", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("vmm restarting")))
    monkeypatch.setattr(agent, "_cleanup", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("vmm restarting")))
    monkeypatch.setattr(c, "warm_failed", lambda ctx, sid, error: failed.append(sid))
    assert c.plan_warm()["created"] == 2
    agent.drain()
    assert len(failed) == 2, failed


def test_a_cleanup_that_failed_at_agent_start_is_tried_again(stack, monkeypatch):  # noqa: F811
    # an owner process gone at agent start whose vmm did not answer: logged, and nothing tried it again
    from sandredu.shim.client import ShimError

    agent = stack["agent"]
    monkeypatch.setattr(agent.shims, "live", lambda *a, **kw: ["sb-old"])
    monkeypatch.setattr(agent.shims, "client", lambda sid: (_ for _ in ()).throw(ShimError("gone", "no socket")))
    monkeypatch.setattr(agent.shims, "destroy",
                        lambda sid, reason="api": (_ for _ in ()).throw(ShimError("vmm", "no answer")))
    agent.startup()
    assert "sb-old" in agent._cleanup_failed


def test_a_worker_that_cannot_start_does_not_hold_drain(stack, monkeypatch):  # noqa: F811
    # its work stayed counted, and every drain waited its whole timeout
    import threading
    import time

    from sandredu.agent.manager import _DaemonWorkers

    w = _DaemonWorkers(2, "t")
    real_start = threading.Thread.start
    ran = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no threads")))
    w.submit(lambda: ran.append(1))                   # no worker: it runs on the caller's thread
    monkeypatch.setattr(threading.Thread, "start", real_start)
    t0 = time.monotonic()
    assert ran == [1] and w.wait(2.0) and time.monotonic() - t0 < 0.5


def test_the_agent_tells_the_vmm_how_many_owner_processes_to_keep_in_standby(stack, monkeypatch):  # noqa: F811
    # on the vmm's command line, a change made Kolla restart the vmm, which ends every sandbox on the host
    import sandredu.vmm.server as vmm_server

    agent = stack["agent"]
    calls = []

    class FakeVMM:
        def __init__(self, path):
            pass

        def call(self, op, **kw):
            calls.append((op, kw))
            return {"shims": []} if op == "list" else {"standby": kw.get("size")}

    monkeypatch.setattr(vmm_server, "VMMClient", FakeVMM)
    monkeypatch.setattr(agent, "conductor", None)
    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    CONF.set_override("vmm_standby", 3, group="agent")
    try:
        agent.report()
    finally:
        CONF.set_override("shim_mode", "inline", group="agent")
        CONF.clear_override("shim_launcher", group="agent")
        CONF.clear_override("vmm_standby", group="agent")
    assert ("standby", {"size": 3}) in calls


# -- tenth review of 2026-11-07 (83f71b9) ----------------------------------------------------------------------

def test_a_vmm_that_does_not_answer_costs_the_report_one_call(stack, monkeypatch):  # noqa: F811
    # the standby call came first: a hung vmm cost two timeouts per report, and the host looked down between them
    import socket

    import sandredu.vmm.server as vmm_server

    agent = stack["agent"]
    calls = []

    class HungVMM:
        def __init__(self, path):
            pass

        def call(self, op, **kw):
            calls.append(op)
            raise socket.timeout("timed out")

    monkeypatch.setattr(vmm_server, "VMMClient", HungVMM)
    monkeypatch.setattr(agent, "conductor", None)
    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    try:
        agent.report()
    finally:
        CONF.set_override("shim_mode", "inline", group="agent")
        CONF.clear_override("shim_launcher", group="agent")
    assert calls == ["list"], calls


def test_a_warm_fill_that_failed_after_its_row_was_deleted_changes_nothing(stack):  # noqa: F811
    # the deleted row was set to error and deleted again (a new deleted_at) and counted as a failed build
    c = stack["conductor"]
    tpl = _template_g(stack, warm=0)
    ctx = context.get_admin_context()
    db.sandbox_create(ctx, {"id": "sb-fill", "template_id": tpl["id"], "engine": "fake", "host": "node1",
                            "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "deleted", "project_id": None})
    gone_at = db._now().replace(microsecond=0) - dt.timedelta(minutes=1)       # MariaDB keeps whole seconds
    db.sandbox_update(ctx, "sb-fill", {"deleted_at": gone_at})
    c.warm_failed(ctx, "sb-fill", "RuntimeError: the vmm did not answer")
    row = db.sandbox_get(ctx, "sb-fill", include_deleted=True)
    assert row["status"] == "deleted" and row["deleted_at"] == gone_at and not row.get("fault")
    assert not c._warm_backoff


def test_a_drain_waiting_on_dropped_work_is_woken(stack, monkeypatch):  # noqa: F811
    import threading
    import time

    from sandredu.agent.manager import _DaemonWorkers

    w = _DaemonWorkers(2, "t")
    go, took = threading.Event(), []

    def drain():
        go.wait(5)
        t0 = time.monotonic()
        w.wait(3.0)
        took.append(time.monotonic() - t0)

    waiter = threading.Thread(target=drain)
    waiter.start()

    def cannot_start(self):
        go.set()                    # the work is counted now: the drain starts waiting for it
        time.sleep(0.3)
        raise RuntimeError("no threads")

    monkeypatch.setattr(threading.Thread, "start", cannot_start)
    try:
        w.submit(lambda: None)
    except RuntimeError:
        pass
    monkeypatch.undo()
    waiter.join(5)
    assert took and took[0] < 1.0, took


# -- eleventh review of 2026-11-07 (a81afdd) -------------------------------------------------------------------

def test_a_warm_vm_whose_ready_cast_failed_is_removed_by_its_warm_failed(stack):  # noqa: F811
    # the conductor got warm_ready, but the agent's cast raised after it went out: the agent destroyed the VM and sent
    # warm_failed, which a81afdd ignored for a row in warm; the row kept its allocation with no VM behind it
    c, fp = stack["conductor"], stack["fp"]
    _template_g(stack)
    assert c.plan_warm()["created"] == 2
    rows = wait_warm(2)
    sid = rows[0]["id"]
    ctx = context.get_admin_context()
    assert sid in fp.allocs
    c.warm_failed(ctx, sid, "RuntimeError: the cast failed after it went out")
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted" and sid not in fp.allocs


def test_two_submits_whose_threads_cannot_start_both_run(stack, monkeypatch):  # noqa: F811
    # both were counted before either start failed: the first left its work queued for a worker that never came
    import threading
    import time

    from sandredu.agent.manager import _DaemonWorkers

    w = _DaemonWorkers(4, "t")
    ran = []
    both_in_start = threading.Barrier(2)
    real_start = threading.Thread.start

    def submitter(n):
        w.submit(lambda: ran.append(n))

    callers = [threading.Thread(target=submitter, args=(n,)) for n in (1, 2)]

    def cannot_start(self):
        if self.name.startswith("t-"):
            both_in_start.wait(5)
            raise RuntimeError("no threads")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", cannot_start)
    for t in callers:
        t.start()
    for t in callers:
        t.join(10)
    monkeypatch.undo()
    t0 = time.monotonic()
    assert sorted(ran) == [1, 2] and w.wait(2.0) and time.monotonic() - t0 < 0.5, ran


def test_a_destroyed_sandbox_leaves_no_working_directory_for_the_report_to_find(stack, caplog):  # noqa: F811
    # with the jailer the engine removes the jail, not the sandbox's directory, and the owner process leaves its
    # control socket there: a second cleanup removed it until eca403c made it one, and then each report warned
    # "does not answer" for every sandbox deleted in the last hour (VM, 2025.1: 554 directories 5 minutes into a soak,
    # RUNLOG 2026-11-07 20:51). The fake engine leaves the directory as the jailer does.
    import logging
    import socket

    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    wd = agent.shims.workdir(sid)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)      # the owner process's control socket, as it leaves it
    s.bind(str(wd / "shim.sock"))
    s.close()
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    assert not wd.exists()
    caplog.set_level(logging.WARNING)
    for _ in range(2):                                        # dead() names a socket nobody listens on at the second
        agent.report()
    agent.drain()
    assert "does not answer" not in caplog.text


def test_the_agent_keeps_the_event_log_when_the_owner_process_could_not(stack, monkeypatch):  # noqa: F811
    # the owner process archives its log and ignores a failure; the directory is then removed (038ba87), so the
    # agent archives what is left first (review of 038ba87)
    import os as real_os
    import types

    import sandredu.shim.core as core
    from sandredu.shim import eventlog

    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)

    def replace(*a, **kw):
        raise OSError("no room")

    monkeypatch.setattr(core, "os", types.SimpleNamespace(**{**vars(real_os), "replace": replace}))
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    p = eventlog.find_archive(agent.shims.dir, sid)
    assert p is not None and any(r["kind"] == "vm.destroyed" for r in eventlog.iter_records(str(p)))


def test_events_of_a_deleted_sandbox_come_from_the_archive_also_past_a_stale_socket(stack):  # noqa: F811
    # a socket nobody listens on (an owner process that died, or a directory left behind) made the read raise
    # ConnectionRefusedError, which is no ShimError, so it never reached the archive (review of 038ba87)
    import socket

    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    wd = agent.shims.workdir(sid)
    wd.mkdir()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(wd / "shim.sock"))
    s.close()
    events = agent.events(context.get_admin_context(), sid)
    assert events and events[-1]["kind"] == "vm.destroyed"


def test_a_sandbox_directory_made_again_after_its_cleanup_is_cleaned_up_again(stack):  # noqa: F811
    # issue #18: an owner process that started after the agent gave up waiting for it makes the directory again and
    # starts its VM; the agent had recorded the sandbox as cleaned up and skipped every destroy of it for an hour
    import socket

    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    assert agent._nothing_left(sid)
    wd = agent.shims.workdir(sid)
    wd.mkdir()                                                 # the late owner process's directory and socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(wd / "shim.sock"))
    s.close()                                                  # gone by the time of the destroy: a quick refusal
    assert not agent._nothing_left(sid)
    assert agent.destroy(context.get_admin_context(), sid, reason="orphan: not live in the database") == \
        {"destroyed": sid}
    assert not wd.exists() and agent._nothing_left(sid)


# -- review of the volume commits (69fe0eb..2269661), 2026-11-12 --------------------------------------------------

def test_a_cleanup_asked_for_during_a_warm_fill_runs_at_its_end_and_the_fill_is_reported(stack, monkeypatch):  # noqa: F811
    # the report loop's cleanup of an owner process gone during a start ran beside the start (with volumes, it let go
    # of what the start then attached more of). Deferred to the start's end, the start must still fail as itself: a
    # fill that ended as "destroyed" would not be reported, and its row stayed building (ninth review)
    agent, c = stack["agent"], stack["conductor"]
    _template_g(stack)
    real = agent._start_vm

    def start_vm(ctx, sandbox, template, warm):
        r = real(ctx, sandbox, template, warm)
        agent._cleanup(sandbox["id"], "owner process gone", wait=False)     # the report loop, during the start
        assert sandbox["id"] not in agent._cleanups                           # not run beside the start
        return r

    monkeypatch.setattr(agent, "_start_vm", start_vm)
    failed = []
    monkeypatch.setattr(c, "warm_failed", lambda ctx, sid, error: failed.append((sid, error)))
    assert c.plan_warm()["created"] == 2
    agent.drain()
    assert len(failed) == 2 and all("went while it started" in e for _, e in failed), failed
    assert all(sid in agent._cleanups for sid, _ in failed)                   # cleaned up at the start's end

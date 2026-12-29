"""The action idle_pause (asked by redu's lifecycle lane, 22 Nov 2026): a living sandbox's metadata.idle_pause_s
changed in its owner process and its row, 0 to 86400, 0 = never."""

import time

import pytest

from sandredu.common import context
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)


def _sandbox(stack, metadata=None):  # noqa: F811
    call(stack["app"], "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    body = {"template": "t", **({"metadata": metadata} if metadata else {})}
    st, r = call(stack["app"], "POST", "/v1/sandboxes", body)
    assert st == 201, r
    stack["app"].drain()
    return r["sandbox"]["id"]


def _act(stack, sid, value, **kw):  # noqa: F811
    return call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "idle_pause", "idle_pause_s": value},
                **kw)


def _shim(stack, sid):  # noqa: F811
    return stack["agent"].shims.clients[sid].shim


def _wait(pred, timeout=8.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_the_idle_pause_of_a_running_sandbox_changes_in_its_owner_process_and_its_row(stack):  # noqa: F811
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    assert shim.idle_pause_s == 0 and not getattr(shim, "_idle_thread", None)
    st, r = _act(stack, sid, 300)
    assert st == 200, r
    assert r["sandbox"]["metadata"]["idle_pause_s"] == 300 and r["result"] == {"idle_pause_s": 300, "previous": 0}
    assert shim.idle_pause_s == 300 and shim._idle_thread.is_alive()
    assert db.sandbox_get(context.get_admin_context(), sid)["metadata"]["idle_pause_s"] == 300
    ev = [e for e in shim.events() if e["kind"] == "idle_pause.set"]
    assert ev and ev[-1]["data"]["from"] == 0 and ev[-1]["data"]["to"] == 300
    # a fork takes the value its parent has now
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "fork"})
    assert st in (200, 201), r
    child = (r.get("sandbox") or r.get("fork") or {}).get("id") or r["sandbox"]["id"]
    assert db.sandbox_get(context.get_admin_context(), child)["metadata"]["idle_pause_s"] == 300


def test_an_idle_pause_turned_on_pauses_an_idle_sandbox_and_turned_off_wakes_it_and_never_pauses_it(stack):  # noqa: F811
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    assert _act(stack, sid, 1)[0] == 200
    assert _wait(lambda: shim.state == "paused" and shim._auto_paused), shim.state
    st, r = _act(stack, sid, 0)
    assert st == 200 and shim.state == "running" and not shim._auto_paused, r
    time.sleep(2.5)                                     # the idle loop still runs: 0 means never
    assert shim.state == "running"
    assert any(e["kind"] == "vm.resumed" and e["data"].get("reason") == "auto: idle pause turned off"
               for e in shim.events())


def test_a_paused_or_suspended_sandbox_keeps_its_state(stack):  # noqa: F811
    sid = _sandbox(stack)
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})[0] == 200
    assert _act(stack, sid, 0)[0] == 200 and _shim(stack, sid).state == "paused"      # its owner's pause stays
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})[0] == 200
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200
    st, r = _act(stack, sid, 600)
    assert st == 200 and _shim(stack, sid).state == "suspended" and r["sandbox"]["metadata"]["idle_pause_s"] == 600


def test_the_action_is_checked_and_scoped(stack, monkeypatch):  # noqa: F811
    sid = _sandbox(stack, metadata={"idle_pause_s": 60})
    for bad in (-1, 86401, "5", True, None, 1.5):
        st, r = _act(stack, sid, bad)
        assert st == 400, (bad, r)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "idle_pause"})
    assert st == 400 and "idle_pause_s" in r["errors"][0]["detail"]
    assert _act(stack, sid, 30, project="p2")[0] == 404
    assert _act(stack, sid, 30, roles="reader")[0] == 403
    assert _act(stack, "no-such-sandbox", 30)[0] == 404
    assert db.sandbox_get(context.get_admin_context(), sid)["metadata"]["idle_pause_s"] == 60   # nothing changed
    # an owner process (or agent) from before the action: 409 unsupported, the row as it was
    agent = stack["agent"]
    real = agent.action

    def old(ctx, sandbox_id, action, **kw):
        if action == "idle_pause":
            raise ValueError(action)
        return real(ctx, sandbox_id, action, **kw)

    monkeypatch.setattr(agent, "action", old)
    st, r = _act(stack, sid, 30)
    assert st == 409 and r["errors"][0].get("code") == "unsupported", r
    assert db.sandbox_get(context.get_admin_context(), sid)["metadata"]["idle_pause_s"] == 60
    monkeypatch.setattr(agent, "action", real)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] in (202, 204)
    assert _act(stack, sid, 30)[0] in (404, 409)


@pytest.mark.parametrize("value", [0, 86400])
def test_the_bounds_are_accepted(stack, value):  # noqa: F811
    sid = _sandbox(stack)
    st, r = _act(stack, sid, value)
    assert st == 200 and r["sandbox"]["metadata"]["idle_pause_s"] == value


def test_a_pause_asked_for_hardens_an_idle_pause_so_only_a_resume_undoes_it(stack):  # noqa: F811
    """redu's speed plan of 4 Dec 2026, R0. An idle-paused sandbox's row reads running, so redu's payment-suspension
    pause picks it; the owner process answered 409 "pause in state paused" and its next command, file call or inbound
    packet woke it again. Now the pause hardens it: paused as it was, no longer woken by a call, answered `already`."""
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    assert _act(stack, sid, 1)[0] == 200
    assert _wait(lambda: shim.state == "paused" and shim._auto_paused), shim.state
    assert db.sandbox_get(context.get_admin_context(), sid)["status"] == "running"     # the owner's own pause
    paused_before = shim.usage()["paused_seconds"]
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})
    assert st == 200 and r["result"] == {"state": "paused", "already": True}, (st, r)
    assert shim.state == "paused" and shim._auto_paused is False
    assert db.sandbox_get(context.get_admin_context(), sid)["status"] == "paused"
    assert shim.usage()["paused_seconds"] >= paused_before                    # one paused interval, still counting
    rec = [e for e in shim.events() if e["kind"] == "vm.paused"][-1]
    assert rec["data"] == {"reason": "api", "was": "idle"}, rec
    # nothing but a resume undoes it now: a command and a file call are refused, and it stays paused
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert st == 409, (st, r)
    st, r = call(stack["app"], "PUT", f"/v1/sandboxes/{sid}/files?path=/root/a.txt", raw=b"x")
    assert st == 409, (st, r)
    assert shim.state == "paused"
    assert not [e for e in shim.events() if e["kind"] == "vm.resumed" and e["seq"] > rec["seq"]]
    # a second pause is refused as for any hard pause (as before)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})
    assert st == 409, (st, r)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})
    assert st == 200 and r["result"]["state"] == "running" and "unpause_ms" in r["result"]["timings"], (st, r)
    assert db.sandbox_get(context.get_admin_context(), sid)["status"] == "running"
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "up"]})
    assert st == 200 and r["stdout"] == "up\n", (st, r)

"""Where a pause's and a resume's time goes on the host (redu's speed plan of 4 Dec 2026, its timers; analysis
C1: the host's 2.5 ms of a resume in run 26 was not split). Pinned:
- the owner process answers its own steps (lock, the engine's pause or resume, the state and its record, the guest
  clock), the agent its steps around the owner process's call;
- the API puts the owner's parts into its request timing (Server-Timing: owner, pause or unpause, clock, hostagent),
  and takes only numbers;
- no other action gets the agent's steps; the event log is as before."""

import webob

from sandredu.api import app as api_app
from sandredu.common import context, reqtimer
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)

AGENT = {"agent_before_owner_ms", "agent_owner_call_ms", "agent_after_owner_ms"}


def _sandbox(stack):  # noqa: F811
    call(stack["app"], "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "visibility": "public"}, roles="admin,member,reader")
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "t"})
    assert st == 201, r
    return r["sandbox"]["id"]


def _action(app, sid, action):
    req = webob.Request.blank(f"/v1/sandboxes/{sid}/action", method="POST")
    req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "member,reader"})
    req.body = ('{"action": "%s"}' % action).encode()
    req.content_type = "application/json"
    return req.get_response(reqtimer.middleware(app))


def test_a_pause_and_a_resume_answer_the_owners_and_the_agents_steps(stack):  # noqa: F811
    sid = _sandbox(stack)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})
    t = r["result"]["timings"]
    assert st == 200 and r["result"]["state"] == "paused" and set(t) == {"lock_ms", "pause_ms", "state_ms",
                                                                         "total_ms"} | AGENT, t
    assert all(v >= 0 for v in t.values()) and t["total_ms"] >= t["pause_ms"] + t["state_ms"] - 0.01
    assert t["agent_owner_call_ms"] + 0.01 >= t["total_ms"]
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})
    t = r["result"]["timings"]
    assert st == 200 and r["result"]["state"] == "running" and set(t) == {"lock_ms", "unpause_ms", "state_ms",
                                                                          "clock_ms", "total_ms"} | AGENT, t
    assert t["total_ms"] >= t["unpause_ms"] + t["state_ms"] + t["clock_ms"] - 0.01
    # the event log as before
    kinds = [e["kind"] for e in stack["agent"].shims.client(sid).shim.events()][-2:]
    assert kinds == ["vm.paused", "vm.resumed"]


def test_each_step_is_timed_on_its_own(stack, monkeypatch):  # noqa: F811
    """A slow guest clock set shows in clock_ms alone, a slow engine resume in unpause_ms alone."""
    import time

    from sandredu import guest_client

    sid = _sandbox(stack)
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})[0] == 200
    real = guest_client.GuestClient.request

    def slow_clock(self, op, *a, **kw):
        if op == "set_time":
            time.sleep(0.03)
        return real(self, op, *a, **kw)

    # a context of its own: undoing the whole monkeypatch would undo the per-test database too (tests/conftest.py)
    with monkeypatch.context() as m:
        m.setattr(guest_client.GuestClient, "request", slow_clock)
        t = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})[1]["result"]["timings"]
    assert t["clock_ms"] >= 25 and t["unpause_ms"] < 25 and t["total_ms"] >= t["clock_ms"], t
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})[0] == 200
    eng = stack["agent"].shims.client(sid).shim.engine
    real_resume = type(eng).resume
    with monkeypatch.context() as m:
        m.setattr(type(eng), "resume", lambda self, h: (time.sleep(0.03), real_resume(self, h))[1])
        t = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})[1]["result"]["timings"]
    assert t["unpause_ms"] >= 25 and t["clock_ms"] < 25 and t["state_ms"] < 25, t


def test_the_api_puts_the_owners_parts_into_its_request_timing(stack):  # noqa: F811
    sid = _sandbox(stack)
    resp = _action(stack["app"], sid, "pause")
    st = resp.headers["Server-Timing"]
    assert resp.status_int == 200 and "owner;dur=" in st and "pause;dur=" in st and "unpause;dur=" not in st, st
    resp = _action(stack["app"], sid, "resume")
    st = resp.headers["Server-Timing"]
    assert resp.status_int == 200 and all(f"{k};dur=" in st for k in ("owner", "unpause", "clock")), st


def test_only_numbers_are_taken_and_the_host_agents_request_time_too():
    reqtimer.begin()
    try:
        api_app._owner_parts({"timings": {"total_ms": True, "unpause_ms": -1, "clock_ms": "x", "pause_ms": None,
                                          "agent_request_ms": 0.5}})
        api_app._owner_parts({"state": "running"})
        api_app._owner_parts(None)
        assert reqtimer.parts() == {"hostagent": 0.5}
    finally:
        reqtimer.end()


def test_no_other_action_gets_the_agents_steps(stack, monkeypatch):  # noqa: F811
    sid = _sandbox(stack)
    agent = stack["agent"]
    client = agent.shims.client(sid)
    real = client.call
    monkeypatch.setattr(client, "call", lambda op, **kw: {"timings": {}} if op == "status" else real(op, **kw))
    monkeypatch.setattr(agent.shims, "client", lambda s: client)
    out = agent.action(context.get_admin_context(), sid, "status")
    assert out == {"timings": {}}
    assert set(agent.action(context.get_admin_context(), sid, "pause")["timings"]) >= AGENT

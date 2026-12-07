"""A create's first command (`"exec"`, common/firstexec.py) and a warm create's running write beside its answer (decision
P40 (c)); 3 Dec 2026. Pinned:
- a warm create runs its first command inside the claim (first_exec, to an agent that reports claim_exec), and its
  answer carries the result as POST /v1/sandboxes/{id}/exec gives it; the API's own exec is not called;
- the command is checked as the exec route checks one, before anything is claimed, and needs the exec rule;
- it runs apart, once, before the answer, when the claim cannot carry it: secrets (set after the claim), a quota
  recheck to follow, an agent without claim_exec, a cold create;
- a warm claim that carried it and failed never runs it again (OUTCOME_UNKNOWN);
- without secrets or a move, the running write and the post_claim run beside the answer: the answer says running
  while the row is still claiming; a call for the sandbox meanwhile waits for the write; with secrets or a move it
  comes before the answer as before;
- the conductor's reconcile marks a claim its owner process holds running when the write never landed, deletes one
  nobody holds, and asks again later when the agent cannot answer.
"""

import datetime as dt
import threading
import time

import pytest

from sandredu.common import context, exception, firstexec, quota
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)


def _template(stack, name="node", warm=True):  # noqa: F811
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": name, "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    if warm:
        assert stack["conductor"].plan_warm()["created"] == 2
        wait_warm(2)


def _spy(monkeypatch, obj, name):
    calls = []
    real = getattr(obj, name)

    def spy(*a, **kw):
        calls.append(kw)
        return real(*a, **kw)
    monkeypatch.setattr(obj, name, spy)
    return calls


def test_a_warm_create_runs_its_first_command_inside_the_claim(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app = stack["app"]
    claims, execs = _spy(monkeypatch, app.agent, "claim"), _spy(monkeypatch, app.agent, "exec")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["node", "-v"]}})
    assert st == 201, body
    assert body["sandbox"]["timings"]["path"] == "warm" and body["sandbox"]["status"] == "running"
    assert body["exec"] == {"exit_code": 0, "signal": None, "stdout": "v26.13.0\n", "stderr": "",
                            "stdout_truncated": False, "stderr_truncated": False,
                            "duration_ms": body["exec"]["duration_ms"]}
    assert claims[0]["first_exec"]["argv"] == ["node", "-v"] and execs == []
    assert "first_exec_ms" in body["sandbox"]["timings"]["shim"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"command": "exit 3"}})
    assert st == 201 and body["exec"]["exit_code"] == 3
    # without exec: no first command, no exec in the answer
    n = len(claims)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and "exec" not in body and all("first_exec" not in c for c in claims[n:])


@pytest.mark.parametrize("bad", ["x", {}, {"argv": []}, {"argv": "true"}, {"argv": ["true"], "wait": False},
                                 {"command": "true", "stdin": 3}, {"argv": ["true"], "env": {"A": 1}},
                                 {"argv": ["true"], "timeout_ms": 0}])
def test_a_bad_first_command_is_refused_before_anything_is_claimed(stack, monkeypatch, bad):  # noqa: F811
    _template(stack)
    claims = _spy(monkeypatch, stack["app"].agent, "claim")
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": bad})
    assert st == 400, body
    assert claims == [] and db.sandbox_list(context.get_admin_context(), project_id="p1") == []


def test_the_first_command_needs_the_exec_rule(stack, monkeypatch, tmp_path):  # noqa: F811
    from sandredu.common import policy
    from sandredu.conf import CONF
    _template(stack)
    claims = _spy(monkeypatch, stack["app"].agent, "claim")
    rules = tmp_path / "policy.yaml"
    rules.write_text('"sandredu:sandbox:exec": "!"\n')
    policy.get_enforcer()
    CONF.set_override("policy_file", str(rules), group="oslo_policy")
    policy.reset()
    try:
        st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["true"]}})
        assert st == 403, body
        assert claims == []
        st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 201, body                                  # a create without one still works
    finally:
        CONF.clear_override("policy_file", group="oslo_policy")
        policy.reset()


def _apart(stack, monkeypatch, **create):  # noqa: F811
    app = stack["app"]
    claims, execs = _spy(monkeypatch, app.agent, "claim"), _spy(monkeypatch, app.agent, "exec")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["node", "-v"]}, **create})
    assert st == 201, body
    assert all("first_exec" not in c for c in claims) and len(execs) == 1, (claims, execs)
    assert body["exec"]["stdout"] == "v26.13.0\n" and body["sandbox"]["timings"]["first_exec_ms"] >= 0
    return body


def test_an_agent_without_claim_exec_gets_it_apart(stack, monkeypatch):  # noqa: F811
    _template(stack)
    from sandredu.common import hoststate
    real = hoststate.get

    def old_agent(ctx, host, *a, **kw):
        h = real(ctx, host, *a, **kw)
        return {**h, "capacity": {k: v for k, v in (h.get("capacity") or {}).items() if k != "claim_exec"}}
    monkeypatch.setattr(hoststate, "get", old_agent)
    _apart(stack, monkeypatch)


def test_when_a_quota_recheck_follows_it_runs_apart_after_it(stack, monkeypatch):  # noqa: F811
    _template(stack)
    order = []
    monkeypatch.setattr(quota, "will_recheck", lambda headroom=None: True)
    real_recheck = quota.recheck
    monkeypatch.setattr(quota, "recheck", lambda *a, **kw: order.append("recheck") or real_recheck(*a, **kw))
    real_exec = stack["app"].agent.exec
    monkeypatch.setattr(stack["app"].agent, "exec", lambda *a, **kw: order.append("exec") or real_exec(*a, **kw))
    _apart(stack, monkeypatch)
    assert order == ["recheck", "exec"]


def test_with_secrets_it_runs_apart_after_them(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app, order = stack["app"], []
    monkeypatch.setattr(app.agent, "action", lambda ctx, host, sid, action, **kw: order.append(action) or
                        {"secrets": [{"name": "KEY", "hosts": ["api.example.com"]}]})
    real_exec = app.agent.exec
    monkeypatch.setattr(app.agent, "exec", lambda *a, **kw: order.append("exec") or real_exec(*a, **kw))
    body = _apart(stack, monkeypatch, secrets=[{"name": "KEY", "value": "v" * 20, "hosts": ["api.example.com"]}])
    assert order == ["secrets", "exec"]
    # and its running write came before the answer (the secrets add to the decision it writes)
    row = db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])
    assert row["status"] == "running" and row["decision"]["secrets"]


def test_a_cold_create_runs_it_once_after_the_build(stack, monkeypatch):  # noqa: F811
    _template(stack, warm=False)
    body = _apart(stack, monkeypatch)
    assert body["sandbox"]["timings"]["path"] == "cold"


def test_a_failed_warm_claim_that_carried_it_never_runs_it_again(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app, ran = stack["app"], []
    real_claim = app.agent.claim

    def claim_then_fail(*a, **kw):
        real_claim(*a, **kw)                      # the command ran in that VM
        ran.append(kw.get("first_exec"))
        raise exception.SandreduException("the claim's answer was lost")
    monkeypatch.setattr(app.agent, "claim", claim_then_fail)
    execs = _spy(monkeypatch, app.agent, "exec")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["node", "-v"]}})
    assert st == 201, body
    assert body["sandbox"]["timings"]["path"] == "cold" and ran and ran[0] is not None
    assert body["exec"] == firstexec.OUTCOME_UNKNOWN and execs == []


def test_a_failed_warm_claim_that_did_not_carry_it_runs_it_on_the_cold_path(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app = stack["app"]
    monkeypatch.setattr(quota, "will_recheck", lambda headroom=None: True)       # the claim does not carry it

    def fail(*a, **kw):
        raise exception.SandreduException("claim failed")
    monkeypatch.setattr(app.agent, "claim", fail)
    execs = _spy(monkeypatch, app.agent, "exec")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["node", "-v"]}})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    assert len(execs) == 1 and body["exec"]["stdout"] == "v26.13.0\n"


def test_a_command_that_cannot_run_is_the_answers_to_say(stack, monkeypatch):  # noqa: F811
    # the owner process runs it inside its claim (redu's speed plan of 4 Dec 2026, S3 M2): it fails there
    from sandredu.shim import core
    _template(stack)

    def busy(*a, **kw):
        raise core.InvalidState("sandbox is not running")
    monkeypatch.setattr(core.Shim, "exec", busy)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["true"]}})
    assert st == 201 and body["sandbox"]["status"] == "running", body
    assert body["exec"]["error"]["code"] == "sandbox_not_running"


@pytest.mark.parametrize("raised,code", [("denied", "denied_by_rule"), ("invalid_state", "sandbox_not_running"),
                                         ("saved", "sandbox_not_running"), ("gone", "sandbox_not_running"),
                                         ("busy", "busy"), ("guest", "guest_error"), ("odd", "internal")])
def test_the_error_codes(raised, code):
    from sandredu.shim.client import ShimError
    assert firstexec.error(ShimError(raised, "x"))["error"]["code"] == code
    assert firstexec.error(exception.TooManyRequests(reason="x"))["error"]["code"] == "busy"
    assert firstexec.error(ValueError("x"))["error"]["code"] == "internal"
    assert firstexec.is_error(firstexec.OUTCOME_UNKNOWN) and not firstexec.is_error({"exit_code": 0})


def test_the_claim_waits_for_the_command_as_long_as_its_timeout(monkeypatch):
    from sandredu.agent import rpcapi
    from sandredu.conf import CONF
    api = rpcapi.AgentAPI.__new__(rpcapi.AgentAPI)
    seen = []
    monkeypatch.setattr(api, "_call", lambda ctx, host, method, timeout=None, fallback_timeout=None, **kw:
                        seen.append((timeout, fallback_timeout, kw.get("first_exec"))) or {})
    api.claim(None, "h", "s", owner={})
    api.claim(None, "h", "s", owner={}, first_exec={"argv": ["true"], "timeout_ms": 20000})
    base = CONF.api.warm_claim_timeout_s
    assert seen[0] == (base, min(api.CLAIM_RPC_FALLBACK_S, base), None)
    # what an exec of the command waits, more (release review of 5 Dec 2026, M1: it was the timeout plus 5 s)
    assert seen[1][0] == base + rpcapi.AgentAPI.exec_wait_s(20000) == base + 50
    assert seen[1][2] == {"argv": ["true"], "timeout_ms": 20000}


def test_the_agent_reports_claim_exec(stack):  # noqa: F811
    stack["agent"].report()
    host = db.host_get(context.get_admin_context(), "node1")
    assert (host.get("capacity") or {}).get("claim_exec") is True


# -- the running write beside the answer (decision P40 (c)) -----------------------------------------------------------

def _deferred(stack):  # noqa: F811
    """After-answer work kept, not run: [(fn, args)]."""
    jobs = []
    stack["app"]._after_answer = lambda fn, *a, **kw: jobs.append((fn, a))
    return jobs


def test_the_running_write_is_beside_the_answer(stack):  # noqa: F811
    _template(stack)
    app, jobs = stack["app"], _deferred(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and body["sandbox"]["status"] == "running", body
    assert body["sandbox"]["timings"]["running_after_answer"] is True
    assert "db_running_ms" not in body["sandbox"]["timings"]
    sid, ctx = body["sandbox"]["id"], context.get_admin_context()
    assert db.sandbox_get(ctx, sid)["status"] == "claiming"
    assert [fn.__name__ for fn, _ in jobs] == ["_finish_warm_create"]
    fn, args = jobs[0]
    fn(*args)
    row = db.sandbox_get(ctx, sid)
    assert row["status"] == "running" and row["timings"]["path"] == "warm"
    # its post_claim queued after the write, on the shared after-answer pool: a cast that blocks never holds a
    # running-write thread (security review of 4 Dec 2026, D23-1)
    assert [fn.__name__ for fn, _ in jobs] == ["_finish_warm_create", "post_claim"]
    fn, args = jobs[1]
    fn(*args)
    assert stack["fp"].allocs[sid]["project"] == "p1"


def test_with_secrets_the_running_write_comes_before_the_answer(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app, jobs = stack["app"], _deferred(stack)
    monkeypatch.setattr(app.agent, "action", lambda *a, **kw: {"secrets": [{"name": "KEY",
                                                                             "hosts": ["api.example.com"]}]})
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "secrets": [
        {"name": "KEY", "value": "v" * 20, "hosts": ["api.example.com"]}]})
    assert st == 201, body
    assert db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])["status"] == "running"
    assert [fn.__name__ for fn, _ in jobs] == ["post_claim"]


def test_a_call_meanwhile_waits_for_the_running_write(stack):  # noqa: F811
    _template(stack)
    app, jobs = stack["app"], _deferred(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    sid = body["sandbox"]["id"]
    app._where.pop(sid, None)                     # another API process: it has not seen the sandbox
    timer = threading.Timer(0.1, lambda: jobs[0][0](*jobs[0][1]))
    timer.start()
    t0 = time.monotonic()
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["node", "-v"]})
    timer.join()
    assert st == 200 and r["stdout"] == "v26.13.0\n", r
    assert 0.09 <= time.monotonic() - t0 < 0.5


def test_a_stale_claiming_row_is_not_waited_for(stack):  # noqa: F811
    _template(stack)
    app, _ = stack["app"], _deferred(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    sid, ctx = body["sandbox"]["id"], context.get_admin_context()
    app._where.pop(sid, None)
    db.sandbox_update(ctx, sid, {"claimed_at": db._now() - dt.timedelta(seconds=app.CLAIMING_RECENT_S + 5)})
    t0 = time.monotonic()
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert st == 409 and time.monotonic() - t0 < app.CLAIMING_WAIT_S, r


def test_a_row_deleted_before_its_running_write_is_left_as_it_is(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app, jobs = stack["app"], _deferred(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    sid, ctx = body["sandbox"]["id"], context.get_admin_context()
    db.sandbox_update(ctx, sid, {"status": "deleting"})
    posted = []
    monkeypatch.setattr(app.conductor, "post_claim", lambda *a, **kw: posted.append(a))
    jobs[0][0](*jobs[0][1])
    assert db.sandbox_get(ctx, sid)["status"] == "deleting" and posted == []


def _left_claiming(stack, age_s):  # noqa: F811
    """A warm create whose running write never landed (its API process died beside the answer), claimed age_s ago."""
    _template(stack)
    app, _ = stack["app"], _deferred(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    sid, ctx = body["sandbox"]["id"], context.get_admin_context()
    db.sandbox_update(ctx, sid, {"claimed_at": db._now() - dt.timedelta(seconds=age_s)})
    return sid, ctx


def _past_limit():
    from sandredu.conf import CONF
    return CONF.api.create_timeout + CONF.api.rpc_timeout + 120 + 30


def test_the_reconcile_marks_a_claim_its_owner_holds_running(stack):  # noqa: F811
    sid, ctx = _left_claiming(stack, _past_limit())
    stack["conductor"].reconcile()
    assert db.sandbox_get(ctx, sid)["status"] == "running"
    stack["conductor"].reconcile()                                           # then its late post_claim
    assert stack["fp"].allocs[sid]["project"] == "p1"


def test_the_reconcile_leaves_a_recent_claim_alone(stack):  # noqa: F811
    sid, ctx = _left_claiming(stack, 30)
    stack["conductor"].reconcile()
    assert db.sandbox_get(ctx, sid)["status"] == "claiming"


def test_the_reconcile_deletes_a_claim_nobody_holds(stack, monkeypatch):  # noqa: F811
    from sandredu.shim.client import ShimError
    sid, ctx = _left_claiming(stack, _past_limit())

    def gone(*a, **kw):
        raise ShimError("gone", "no owner process")
    monkeypatch.setattr(stack["conductor"].agent, "action", gone)
    stack["conductor"].reconcile()
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] in ("deleting", "deleted")


def test_the_reconcile_asks_again_when_the_agent_cannot_answer(stack, monkeypatch):  # noqa: F811
    sid, ctx = _left_claiming(stack, _past_limit())

    def down(*a, **kw):
        raise exception.AgentUnavailable(host="node1")
    monkeypatch.setattr(stack["conductor"].agent, "action", down)
    stack["conductor"].reconcile()
    assert db.sandbox_get(ctx, sid)["status"] == "claiming"                  # asked again later
    db.sandbox_update(ctx, sid, {"claimed_at": db._now() - dt.timedelta(
        seconds=_past_limit() + stack["conductor"].CLAIM_ASK_S)})
    stack["conductor"].reconcile()
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] in ("deleting", "deleted")


def test_the_reconcile_never_marks_a_moved_vm(stack):  # noqa: F811
    sid, ctx = _left_claiming(stack, _past_limit())
    row = db.sandbox_get(ctx, sid)
    db.sandbox_update(ctx, sid, {"decision": {**(row["decision"] or {}), "network_attach": True}})
    stack["conductor"].reconcile()
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] in ("deleting", "deleted")


def test_will_recheck_follows_what_recheck_does(monkeypatch):
    from sandredu.conf import CONF
    CONF.set_override("driver", "unified_limits", group="quota")
    try:
        assert quota.will_recheck(None) is True and quota.will_recheck(0) is True
        assert quota.will_recheck(CONF.quota.recheck_headroom - 1) is True
        assert quota.will_recheck(CONF.quota.recheck_headroom) is False
        CONF.set_override("recheck", False, group="quota")
        assert quota.will_recheck(None) is False
    finally:
        CONF.clear_override("recheck", group="quota")
        CONF.clear_override("driver", group="quota")
    assert quota.will_recheck(None) is (CONF.quota.driver == "unified_limits")   # other drivers count nothing again


def test_after_a_network_move_the_running_write_comes_before_the_answer(stack, monkeypatch):  # noqa: F811
    # a moved VM's new port and address are in its running write: never left to after the answer (P40 (c))
    from sandredu.api import app as api_app
    from sandredu.common import hoststate
    from sandredu.conf import CONF
    _template(stack)
    app, jobs = stack["app"], _deferred(stack)
    monkeypatch.setattr(api_app, "_network_request", lambda ctx, body, nid: (nid, None))
    monkeypatch.setattr(api_app, "_check_network", lambda ctx, nid: None)
    monkeypatch.setattr(hoststate, "attach_hosts", lambda ctx, max_age_s=5.0: ["node1"])
    monkeypatch.setattr(app.agent, "attach_network", lambda ctx, host, sid, network: {
        "network_id": network["network_id"], "port_id": "port-9", "ip_address": "10.9.0.5", "cidr": "10.9.0.0/24"})
    real_claim = app.agent.claim
    monkeypatch.setattr(app.agent, "claim", lambda *a, **kw: real_claim(*a, **{k: v for k, v in kw.items()
                                                                                if k != "net"}))
    CONF.set_override("warm_network_attach", True, group="api")
    try:
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "network_id": "net-of-p1"})
    finally:
        CONF.clear_override("warm_network_attach", group="api")
    assert st == 201 and body["sandbox"]["timings"].get("network_attach_ms") is not None, body
    row = db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])
    assert row["status"] == "running" and row["port_id"] == "port-9" and row["ip_address"] == "10.9.0.5"
    assert [fn.__name__ for fn, _ in jobs] == ["post_claim"]


def test_a_fork_runs_no_first_command(stack, monkeypatch):  # noqa: F811
    # a fork's child body takes only the fields fork names: an "exec" in the fork action's body is not a command
    _template(stack)
    app = stack["app"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    claims, execs = _spy(monkeypatch, app.agent, "claim"), _spy(monkeypatch, app.agent, "exec")
    st, r = call(app, "POST", f"/v1/sandboxes/{body['sandbox']['id']}/action",
                 {"action": "fork", "exec": {"argv": ["touch", "/tmp/forked"]}})
    assert st == 201 and "exec" not in r, r
    assert all("first_exec" not in c for c in claims) and execs == []


def test_the_deferred_running_write_keeps_the_timings_of_its_moment(stack):  # noqa: F811
    # its own copy: the request goes on adding to its timings (api_total_ms, api_phases) while the write is made
    _template(stack)
    app, jobs = stack["app"], _deferred(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert "api_total_ms" in body["sandbox"]["timings"]
    jobs[0][0](*jobs[0][1])
    stored = db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])["timings"]
    assert stored["path"] == "warm" and "api_total_ms" not in stored and "running_after_answer" not in stored


def test_the_reconcile_deletes_a_claim_another_project_holds(stack, monkeypatch):  # noqa: F811
    sid, ctx = _left_claiming(stack, _past_limit())
    monkeypatch.setattr(stack["conductor"].agent, "action", lambda *a, **kw: {"owner": {"project_id": "p9"}})
    stack["conductor"].reconcile()
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] in ("deleting", "deleted")


# -- the project's exec slot for a first command inside the claim (security review of 4 Dec 2026, finding F1) -------

def test_a_first_command_inside_the_claim_holds_one_of_the_projects_exec_slots(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app = stack["app"]
    seen = []
    real = app.agent.claim

    def claim(*a, **kw):
        seen.append(("first_exec" in kw, app._execs.get("p1", 0)))
        return real(*a, **kw)
    monkeypatch.setattr(app.agent, "claim", claim)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["true"]}})
    assert st == 201 and body["exec"]["exit_code"] == 0, body
    assert seen == [(True, 1)]                          # held during the claim that ran the command
    assert app._execs.get("p1", 0) == 0                 # and given back after it
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and seen[1] == (False, 0)          # a create without a command takes none


def test_with_every_exec_slot_taken_the_first_command_is_not_run_in_the_claim_and_answers_busy(stack, monkeypatch):  # noqa: F811,E501
    from sandredu.conf import CONF
    _template(stack)
    app = stack["app"]
    CONF.set_override("max_execs_per_project", 1, group="api")
    CONF.set_override("exec_slot_wait_ms", 0, group="api")
    try:
        claims, execs = _spy(monkeypatch, app.agent, "claim"), _spy(monkeypatch, app.agent, "exec")
        app._execs["p1"] = 1                            # the project's one slot held by another command
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["true"]}})
        assert st == 201 and body["sandbox"]["status"] == "running", body      # the create is never refused for it
        assert "first_exec" not in claims[0]                                    # not run inside the claim
        assert body["exec"]["error"]["code"] == "busy" and execs == []         # nor apart: no slot, never run
        app._execs.pop("p1", None)                      # the slot free again: the command runs inside the claim
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["true"]}})
        assert st == 201 and body["exec"]["exit_code"] == 0 and "first_exec" in claims[1], body
    finally:
        app._execs.pop("p1", None)
        CONF.clear_override("max_execs_per_project", group="api")
        CONF.clear_override("exec_slot_wait_ms", group="api")


# -- the running write on threads of its own (security review of 4 Dec 2026, finding D23-1) ---------------------------

def test_the_running_write_is_never_queued_behind_the_after_answer_pool(stack, monkeypatch):  # noqa: F811
    import concurrent.futures

    from sandredu.api import app as api_app
    _template(stack)
    app = stack["app"]
    monkeypatch.setattr(app, "_after_answer", api_app.API._after_answer.__get__(app))   # the real background
    gate = threading.Event()
    blockers = [app._bg.submit(gate.wait, 30) for _ in range(2)]   # both after-answer threads held (a slow delete each)
    try:
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 201 and body["sandbox"]["timings"]["running_after_answer"] is True, body
        sid, ctx = body["sandbox"]["id"], context.get_admin_context()
        deadline = time.monotonic() + 5
        while db.sandbox_get(ctx, sid)["status"] != "running" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert db.sandbox_get(ctx, sid)["status"] == "running"     # written while that pool is still held
        assert not any(b.done() for b in blockers)
    finally:
        gate.set()
        concurrent.futures.wait(blockers, timeout=5)
        app.drain(5)

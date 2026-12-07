"""A create's first command runs inside the owner process's claim call (redu's speed plan of 4 Dec 2026, S3 M2): one call
of the agent's to it fewer. Pinned:
- the owner process is called once (claim), with the command, and the answer carries its result; the event log's
  order is the claim's records, then exec.request and exec.result, and the command runs once;
- the sandbox's exec count ([agent] max_execs_per_sandbox, the agent's part of decisions D22 and F1) is held around
  that call and given back after it, also when the claim is refused; with none free, the command runs after the claim
  as before and answers busy; the project's exec slot stays the API's (tests/unit/test_create_first_exec.py);
- an owner process from before (it ignores first_exec) gets the command after its claim from the agent, once;
- a command that fails inside the claim is answered as the agent's exec after the claim answered it."""

import pytest

from sandredu.agent.shims import InlineShimClient
from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.shim import core
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)
from tests.unit.test_create_first_exec import _template


def _owner_calls(stack, monkeypatch, drop_first_exec=False):  # noqa: F811
    """Every call of the agent to an owner process: (sandbox, op, the sandbox's exec count held then, first_exec).
    drop_first_exec: as an owner process from before this release, whose dispatch reads named keys only."""
    agent, seen = stack["agent"], []
    real = InlineShimClient.call

    def recording(self, op, **kw):
        sid = getattr(self.shim, "sandbox_id", None)
        seen.append((sid, op, agent._execs.get(sid, 0), kw.get("first_exec")))
        if drop_first_exec:
            kw.pop("first_exec", None)
        return real(self, op, **kw)

    monkeypatch.setattr(InlineShimClient, "call", recording)
    return seen


def _kinds(stack, sid):  # noqa: F811
    return [e["kind"] for e in stack["agent"].shims.client(sid).shim.events()]


def test_the_owner_process_runs_it_in_its_claim_call_once_in_the_log_order(stack, monkeypatch):  # noqa: F811
    _template(stack)
    seen = _owner_calls(stack, monkeypatch)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["node", "-v"]}})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    sid = body["sandbox"]["id"]
    assert body["exec"]["exit_code"] == 0 and body["exec"]["stdout"] == "v26.13.0\n", body
    mine = [(op, held, first) for s, op, held, first in seen if s == sid and op in ("claim", "exec")]
    assert [op for op, _, _ in mine] == ["claim"]                         # no exec call of its own
    assert mine[0][1] == 1 and mine[0][2]["argv"] == ["node", "-v"]       # its exec count held around the call
    assert sid not in stack["agent"]._execs                               # and given back
    kinds = _kinds(stack, sid)
    assert kinds.count("exec.request") == 1 and kinds.count("exec.result") == 1
    assert kinds.index("sandbox.claim") < kinds.index("exec.request") < kinds.index("exec.result")
    assert "first_exec_ms" in body["sandbox"]["timings"]["shim"]
    # the command's record carries the create's request id, as the claim's does
    ev = {e["kind"]: e["data"] for e in stack["agent"].shims.client(sid).shim.events()}
    assert ev["exec.request"]["request_id"] and ev["exec.request"]["request_id"] == ev["sandbox.claim"]["request_id"]


def test_with_no_exec_count_free_it_runs_after_the_claim_as_before_and_answers_busy(stack, monkeypatch):  # noqa: F811
    _template(stack)
    seen = _owner_calls(stack, monkeypatch)
    agent = stack["agent"]
    CONF.set_override("max_execs_per_sandbox", 1, group="agent")
    try:
        from sandredu.db import api as db
        for w in db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True):
            agent._execs[w["id"]] = 1                                     # every count of every warm VM held
        st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["true"]}})
    finally:
        CONF.clear_override("max_execs_per_sandbox", group="agent")
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    sid = body["sandbox"]["id"]
    assert body["exec"]["error"]["code"] == "busy", body
    assert [first for s, op, _, first in seen if s == sid and op == "claim"] == [None]
    assert agent._execs[sid] == 1 and "exec.request" not in _kinds(stack, sid)    # the held count only, never run


def test_an_owner_process_from_before_gets_it_after_its_claim_once(stack, monkeypatch):  # noqa: F811
    _template(stack)
    seen = _owner_calls(stack, monkeypatch, drop_first_exec=True)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["node", "-v"]}})
    assert st == 201 and body["exec"]["stdout"] == "v26.13.0\n", body
    sid = body["sandbox"]["id"]
    assert [op for s, op, _, _ in seen if s == sid and op in ("claim", "exec")] == ["claim", "exec"]
    assert _kinds(stack, sid).count("exec.request") == 1


def test_a_command_that_fails_in_the_claim_is_answered_as_the_agents_exec_answered_it(stack, monkeypatch):  # noqa: F811
    real = core.Shim.exec

    def exec_(self, argv, *a, **kw):
        if argv == ["fails"]:
            raise core.InvalidState("the guest is not there")
        return real(self, argv, *a, **kw)

    monkeypatch.setattr(core.Shim, "exec", exec_)
    _template(stack)
    st, inside = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["fails"]}})
    assert st == 201 and inside["sandbox"]["timings"]["path"] == "warm", inside
    _owner_calls(stack, monkeypatch, drop_first_exec=True)               # the agent's exec after the claim
    st, after = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "exec": {"argv": ["fails"]}})
    assert st == 201 and after["sandbox"]["timings"]["path"] == "warm", after
    assert inside["exec"] == after["exec"] == {"error": {"code": "sandbox_not_running",
                                                         "message": "ShimError: the guest is not there"}}


def test_a_claim_refused_gives_its_exec_count_back(stack, monkeypatch):  # noqa: F811
    _template(stack)
    agent = stack["agent"]
    from sandredu.db import api as db
    sid = db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)[0]["id"]
    agent._maintenance = True
    try:
        with pytest.raises(exception.SandreduException, match="maintenance"):
            agent.claim(context.get_admin_context(), sid, owner={"project_id": "p1", "user_id": "u"},
                        first_exec={"argv": ["true"]})
    finally:
        agent._maintenance = False
    assert sid not in agent._execs

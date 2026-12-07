"""A host whose agent stopped reporting ([conductor] host_down_after_s) and does not answer a status call is not
waited for: calls to its sandboxes answer 503 at once instead of a 504 after the RPC timeout, a create that claims
one of its warm VMs moves on at once, and a delete finishes without it (the host destroys the VM when it reports
again). Found 2026-11-07: such a create waited 60 s for the claim and up to 60 s more for the conductor's delete.

"Stopped reporting" only means no conductor accepted a report, so an agent that still answers keeps being called
(review of 2026-11-07: a conductor backlog or a report dropped for clock skew must not make a healthy host 503)."""

import datetime as dt
import logging
import socket
import time

import oslo_messaging as messaging

from sandredu.agent.rpcapi import AgentAPI
from sandredu.api import app as api_app
from sandredu.common import context, hoststate
from sandredu.conductor.manager import ConductorManager
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.db import models
from tests.unit.fakes import DirectConductorAPI
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)


class LocalRPC:
    """oslo.messaging client stand-in: calls the in-process agent and records what was called. With `dead` set,
    every call times out, as a call to a host whose agent is gone does."""

    def __init__(self, agent):
        self.agent = agent
        self.calls = []
        self.dead = False

    def call(self, ctx, method, **kw):
        self.calls.append(method)
        if self.dead:
            raise messaging.MessagingTimeout("no reply")
        return getattr(self.agent, method)(ctx, **kw)


def _silence(host="node1", data_url=None):
    """The host's agent last reported host_down_after_s + 30 s ago. A process's cached copy of the row can never be
    newer than the database's, so it goes too (the test moves last_seen back in time, which a real host cannot)."""
    old = db._now() - dt.timedelta(seconds=CONF.conductor.host_down_after_s + 30)
    with db._main.writer.using(context.get_admin_context()) as session:
        session.query(models.Host).filter_by(name=host).update({"last_seen": old, "data_url": data_url})
    hoststate._ROWS.pop(host, None)


def _report_accepted(host="node1"):
    """A report got through: last_seen moves (what report_host does first), without the live list an inline-mode
    agent cannot give."""
    db.host_upsert(context.get_admin_context(), host, {})
    hoststate._ROWS.pop(host, None)


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _rpc_app(stack, monkeypatch):  # noqa: F811
    rpc = LocalRPC(stack["agent"])
    agent_api = AgentAPI()
    monkeypatch.setattr(agent_api, "_c", lambda host, timeout=None, **kw: rpc)
    app = api_app.API(conductor=DirectConductorAPI(stack["conductor"]), agent=agent_api)
    app._after_answer = lambda fn, *args, **kw: fn(*args)
    return app, rpc


def _template_and_sandbox(stack):  # noqa: F811
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    return body["sandbox"]["id"]


def test_calls_to_a_gone_agent_answer_503_at_once(stack, monkeypatch):  # noqa: F811
    CONF.set_override("data_path", "rpc", group="api")
    try:
        sid = _template_and_sandbox(stack)
        app, rpc = _rpc_app(stack, monkeypatch)
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 200 and rpc.calls == ["exec"], body                 # host up: over RPC as before

        _silence()
        rpc.dead = True
        t0 = time.monotonic()
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 503 and body["errors"][0]["title"] == "AgentUnavailable", body
        assert "has not reported for" in body["errors"][0]["detail"]
        assert rpc.calls == ["exec", "status"] and time.monotonic() - t0 < 5    # one probe, the exec not sent
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 503 and rpc.calls == ["exec", "status"]              # the probe's answer is reused

        # a create claims one of the host's warm VMs: the claim fails at once, the VM is dropped, the cold path
        # finds no host that is up (the only one is silent) and says so
        warm = {s["id"] for s in db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)}
        assert warm
        t0 = time.monotonic()
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 503 and body["errors"][0]["title"] == "NoValidHost", body
        assert time.monotonic() - t0 < 5 and "claim" not in rpc.calls
        gone = [db.sandbox_get(context.get_admin_context(), w, include_deleted=True)["status"] for w in warm]
        assert "deleted" in gone

        rpc.dead = False
        _report_accepted()                                               # the agent is back
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 200 and rpc.calls[-1] == "exec", body
    finally:
        CONF.clear_override("data_path", group="api")


def test_an_agent_that_answers_is_called_while_its_reports_are_late(stack, monkeypatch, caplog):  # noqa: F811
    CONF.set_override("data_path", "rpc", group="api")
    try:
        sid = _template_and_sandbox(stack)
        app, rpc = _rpc_app(stack, monkeypatch)
        _silence()                                                       # reports not accepted, agent fine
        with caplog.at_level(logging.WARNING):
            st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
            assert st == 200, body
            st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
            assert st == 200, body
        assert rpc.calls == ["status", "exec", "exec"]                  # probed once, then trusted
        assert "its reports are not getting through" in caplog.text
    finally:
        CONF.clear_override("data_path", group="api")


def test_the_data_path_is_tried_before_a_silent_host_is_refused(stack, monkeypatch, caplog):  # noqa: F811
    # reports go over RabbitMQ and the data path does not: with RabbitMQ down every host looks silent while its agent
    # still answers directly, so the refusal comes only after the data path could not be reached
    from sandredu.agent import datapath_client as dpc

    CONF.set_override("data_path", "direct", group="api")
    CONF.set_override("secret", "s" * 32, group="data_path")
    try:
        sid = _template_and_sandbox(stack)
        app, rpc = _rpc_app(stack, monkeypatch)
        _silence(data_url=f"http://127.0.0.1:{_closed_port()}")
        rpc.dead = True
        sent = []
        real = dpc.DataPathClient.call

        def spy(self, url, method, *a, **kw):
            sent.append(method)
            return real(self, url, method, *a, **kw)

        monkeypatch.setattr(dpc.DataPathClient, "call", spy)
        with caplog.at_level(logging.WARNING):
            st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 503 and body["errors"][0]["title"] == "AgentUnavailable", body
        # said in the API's log, with the agent's address: the answer names neither (P30)
        assert "data path refused the connection" in caplog.text
        assert sent == ["exec"] and rpc.calls == ["status"]
    finally:
        CONF.clear_override("data_path", group="api")
        CONF.clear_override("secret", group="data_path")


def _conductor(stack, rpc):  # noqa: F811
    agent_api = AgentAPI()
    agent_api._c = lambda host, timeout=None, **kw: rpc
    return ConductorManager(host="ctl2", placement=stack["conductor"].placement, agent=agent_api,
                            service_project_id="svc", service_user_id="sandredu")


def test_a_delete_does_not_wait_for_a_gone_agent(stack):  # noqa: F811
    sid = _template_and_sandbox(stack)
    rpc = LocalRPC(stack["agent"])
    c = _conductor(stack, rpc)
    _silence()
    rpc.dead = True
    t0 = time.monotonic()
    row = c.delete_sandbox(context.get_admin_context(), sid)
    assert row["status"] == "deleted" and rpc.calls == ["status"] and time.monotonic() - t0 < 5
    assert sid not in stack["fp"].allocs                                 # Placement is freed at once
    shim = stack["agent"].shims.client(sid).shim
    assert shim.state == "running"                                       # the host could not be told
    # when the host reports again (a report built after the delete) it learns that the database deleted the
    # sandbox, and destroys it
    stack["conductor"].report_host(context.get_admin_context(), {"name": "node1", "live": [sid],
                                                                  "signed_at": time.time() + 5})
    assert shim.state == "destroyed"


def test_a_conductor_destroy_through_the_real_client_reaches_a_live_agent(stack):  # noqa: F811
    # the path the stack's DirectAgentAPI skips: AgentAPI.destroy checks the host first (review of 2026-11-07)
    sid = _template_and_sandbox(stack)
    rpc = LocalRPC(stack["agent"])
    c = _conductor(stack, rpc)
    _report_accepted()                                                   # reported a moment ago
    c.delete_sandbox(context.get_admin_context(), sid)
    assert rpc.calls == ["destroy"]                                      # no probe for a host that reports
    assert stack["agent"].shims.clients.get(sid) is None


def test_down_is_confirmed_with_a_fresh_read(stack):  # noqa: F811
    ctx = context.get_admin_context()
    _silence()
    assert hoststate.down_for(ctx, "node1") > CONF.conductor.host_down_after_s
    db.host_upsert(ctx, "node1", {})                                      # a report after the cached read
    assert hoststate.down_for(ctx, "node1") is None
    assert hoststate.down_for(ctx, "no-such-host") is None                # no row: nothing to go by
    _silence()
    CONF.set_override("host_down_after_s", 0, group="conductor")          # 0 turns the check off
    try:
        assert hoststate.down_for(ctx, "node1") is None
    finally:
        CONF.clear_override("host_down_after_s", group="conductor")


def test_a_failed_claims_cleanup_does_not_hold_up_the_create(stack, monkeypatch):  # noqa: F811
    # the API asked the conductor to delete the failed warm VM before it went cold; with the conductors slow or down
    # that call waited up to 120 s (review of 2026-11-07). Now it runs beside the cold path.
    CONF.set_override("data_path", "rpc", group="api")
    try:
        _template_and_sandbox(stack)
        rpc = LocalRPC(stack["agent"])
        agent_api = AgentAPI()
        monkeypatch.setattr(agent_api, "_c", lambda host, timeout=None, **kw: rpc)
        conductor = DirectConductorAPI(stack["conductor"])
        real_delete = stack["conductor"].delete_sandbox
        conductor.delete_sandbox = lambda ctx, sid: time.sleep(3) or real_delete(ctx, sid)   # a slow conductor
        app = api_app.API(conductor=conductor, agent=agent_api)            # after-answer work in the background
        _silence()
        rpc.dead = True
        t0 = time.monotonic()
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 503 and time.monotonic() - t0 < 2.5, (st, body, time.monotonic() - t0)
        app.drain(timeout=10)                                              # the delete still happens
        assert not db.sandbox_list(context.get_admin_context(), statuses=["error"], include_warm=True)
    finally:
        CONF.clear_override("data_path", group="api")


def test_one_probe_per_host_at_a_time_and_without_send_retries(stack, monkeypatch):  # noqa: F811
    # each concurrent call to a silent host sent its own probe and held a worker 5 s; and with the broker down the
    # probe's send retried until the broker was back (second review of 2026-11-07)
    import threading

    sid = _template_and_sandbox(stack)
    rpc = LocalRPC(stack["agent"])
    sent = []
    real_call = rpc.call

    def slow_dead_call(ctx, method, **kw):
        time.sleep(0.3)
        return real_call(ctx, method, **kw)

    rpc.call = slow_dead_call
    rpc.dead = True
    agent_api = AgentAPI()
    monkeypatch.setattr(agent_api, "_c", lambda host, timeout=None, **kw: sent.append(kw.get("retry")) or rpc)
    _silence()
    results = []

    def one():
        try:
            agent_api._check_up("node1")
            results.append("up")
        except Exception as e:  # noqa: BLE001
            results.append(type(e).__name__)

    ts = [threading.Thread(target=one) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert results == ["AgentUnavailable"] * 5 and rpc.calls == ["status"] and sent == [0], (results, rpc.calls)
    assert sid


def test_up_hosts_names_only_the_hosts_that_report(stack):  # noqa: F811
    ctx = context.get_admin_context()
    _report_accepted("node1")
    db.host_upsert(ctx, "node2", {})
    hoststate._UP[1] = None
    assert sorted(hoststate.up_hosts(ctx)) == ["node1", "node2"]
    _silence("node2")
    hoststate._UP[1] = None
    assert hoststate.up_hosts(ctx) == ["node1"]


def test_a_create_does_not_claim_a_warm_vm_on_a_silent_host_while_others_report(stack):  # noqa: F811
    # several machines: a host that stopped reporting kept its warm VMs claimable, and a claim there waited for its
    # data path and RPC before the create went cold (review for issue #14). The agent here still answers, so
    # before the fix the claim succeeded on the silent host.
    ctx = context.get_admin_context()
    _template_and_sandbox(stack)
    db.host_upsert(ctx, "node2", {})                                      # another host reports
    _silence("node1")
    hoststate._UP[1] = None
    warm = {s["id"] for s in db.sandbox_list(ctx, statuses=["warm"], include_warm=True)}
    assert warm
    call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    still = {s["id"] for s in db.sandbox_list(ctx, statuses=["warm"], include_warm=True)}
    assert warm <= still                                                  # none of node1's warm VMs was taken

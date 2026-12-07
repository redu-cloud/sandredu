"""A sandbox's live byte count (docs/net-rate.md, "A live byte count"): tap0's counters in its namespace, from the
guest's side, counted since its start (a warm VM: its claim), only ever growing, answered by GET /v1/sandboxes/{id}
as `traffic` and null wherever it is not read live or cannot be."""

import pytest

from sandredu.agent import manager as agent_manager
from sandredu.agent.rpcapi import AgentAPI
from sandredu.engines import base
from sandredu.shim import core, server
from tests.unit.fakes import FakeEngine
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

NET_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo:       0       0    0    0    0     0          0         0        0       0    0    0    0     0       0          0
sbx-port0: 99999      12    0    0    0     0          0         0    88888      11    0    0    0     0       0          0
  tap0: {rx}      40    0    0    0     0          0         0 {tx}      30    0    0    0     0       0          0
"""


def _snapshot(tmp_path):
    d = tmp_path / "tpl"
    d.mkdir(exist_ok=True)
    (d / "vmstate").write_text("x")
    return base.Snapshot(id="t@fake-1", engine="fake", directory=d, files={"vmstate": "vmstate"},
                         host_fingerprint="fake-1", vcpus=1, memory_mb=512, network=True, meta={})


def _shim(tmp_path, **kw):
    return core.Shim("sb-1", tmp_path / "sb", _snapshot(tmp_path), FakeEngine(), **kw)


def test_the_count_is_tap0s_from_the_vmms_namespace_and_the_guests_side(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "4242.net.dev").write_text(NET_DEV.format(rx=5000, tx=7000))
    monkeypatch.setattr(core.Shim, "PROC_NET_DEV", str(proc / "{pid}.net.dev"))
    s = _shim(tmp_path, tap="tap0")
    s.handle = base.VMHandle(engine="fake", sandbox_id="sb-1", workdir=tmp_path, pid=4242)
    assert s._tap_bytes() == (5000, 7000)                 # tap0's line, not the port's
    # the guest sent what tap0 received, and was given what tap0 transmitted
    assert s.net_bytes() == {"sent_bytes": 5000, "received_bytes": 7000}


def test_no_nic_is_zeros_and_an_unreadable_one_is_unknown(tmp_path, monkeypatch):
    s = _shim(tmp_path)
    assert s.net_bytes() == {"sent_bytes": 0, "received_bytes": 0}
    t = _shim(tmp_path, tap="tap0")
    monkeypatch.setattr(t, "_tap_bytes", lambda: None)
    assert t.net_bytes() is None


def test_the_count_only_grows_also_when_the_counters_start_again(tmp_path, monkeypatch):
    s = _shim(tmp_path, tap="tap0")
    readings = iter([(100, 200), (150, 260), (10, 5), (40, 25)])   # the third: a device made again
    monkeypatch.setattr(s, "_tap_bytes", lambda: next(readings))
    seen = [s.net_bytes() for _ in range(4)]
    assert [(x["sent_bytes"], x["received_bytes"]) for x in seen] == [(100, 200), (150, 260), (160, 265),
                                                                       (190, 285)]


def test_a_warm_vm_counts_from_its_claim_and_a_cold_one_from_its_start(tmp_path, monkeypatch):
    warm = _shim(tmp_path, tap="tap0")
    cold = core.Shim("sb-2", tmp_path / "sb2", _snapshot(tmp_path), FakeEngine(), tap="tap0")
    try:
        counters = {"sb-1": (300, 400), "sb-2": (300, 400)}
        for s in (warm, cold):
            monkeypatch.setattr(s, "_tap_bytes", lambda s=s: counters[s.sandbox_id])
        warm.start(warm=True)
        cold.start(warm=False)
        warm.claim({"project_id": "p1"})                      # 300 and 400 passed while it waited in the pool
        cold.claim({"project_id": "p1"})
        counters.update({"sb-1": (1300, 2400), "sb-2": (1300, 2400)})
        assert warm.net_bytes() == {"sent_bytes": 1000, "received_bytes": 2000}
        assert cold.net_bytes() == {"sent_bytes": 1300, "received_bytes": 2400}
    finally:
        warm.destroy()
        cold.destroy()


def test_the_count_goes_on_across_pause_and_suspend(tmp_path, monkeypatch):
    s = _shim(tmp_path, tap="tap0")
    try:
        counter = [(0, 0)]
        monkeypatch.setattr(s, "_tap_bytes", lambda: counter[0])
        s.start(warm=False)
        s.claim({"project_id": "p1"})
        counter[0] = (10, 20)
        s.pause()
        assert s.net_bytes() == {"sent_bytes": 10, "received_bytes": 20}
        s.resume()
        s.suspend()                                           # tap0 stays in the namespace while it is suspended
        assert s.net_bytes() == {"sent_bytes": 10, "received_bytes": 20}
        s.resume(reason="api")
        counter[0] = (15, 30)
        assert s.net_bytes() == {"sent_bytes": 15, "received_bytes": 30}
    finally:
        s.destroy()


def test_the_owner_process_answers_net_bytes_and_the_agent_passes_it_on(tmp_path, monkeypatch):
    s = _shim(tmp_path)
    try:
        s.start(warm=False)
        assert server.dispatch(s, {"op": "net_bytes"}, lambda: None) == {"traffic": {"sent_bytes": 0,
                                                                                    "received_bytes": 0}}
    finally:
        s.destroy()
    a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
    asked = []
    monkeypatch.setattr(a, "_shim", lambda sid: type("C", (), {"call": lambda self, op, **kw: asked.append(op) or
                                                               {"traffic": None}})(), raising=False)
    assert a.action(None, "sb-1", "net_bytes") == {"traffic": None} and asked == ["net_bytes"]


def test_a_read_waits_only_seconds_for_the_count(monkeypatch):
    api = AgentAPI()
    seen = {}
    monkeypatch.setattr(api, "_call", lambda ctx, host, method, timeout=None, fallback_timeout=None, **kw:
                        seen.update(method=method, timeout=timeout, fallback=fallback_timeout, **kw) or {})
    api.action(None, "node1", "sb-1", "net_bytes")
    assert seen == {"method": "action", "timeout": AgentAPI.NET_BYTES_RPC_S, "fallback": AgentAPI.NET_BYTES_RPC_S,
                    "sandbox_id": "sb-1", "action": "net_bytes"}
    api.action(None, "node1", "sb-1", "pause")
    assert seen["timeout"] is None and seen["fallback"] is None          # other actions as before


# -- the API ---------------------------------------------------------------------------------------------------------
def _sandbox(stack):
    from sandredu.conf import CONF

    CONF.set_override("keep_warm_running", "none", group="agent")
    st, body = call(stack["app"], "POST", "/v1/templates",
                    {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]), "vcpus": 1,
                     "memory_mb": 512, "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    return body["sandbox"]


def test_a_sandboxs_read_has_its_live_byte_count_and_other_answers_have_none(stack, monkeypatch):
    sb = _sandbox(stack)
    assert sb["traffic"] is None                              # the create's answer: not read live
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sb['id']}")
    assert st == 200 and got["sandbox"]["traffic"] == {"sent_bytes": 0, "received_bytes": 0}   # no NIC here
    shim = stack["agent"].shims.clients[sb["id"]].shim
    monkeypatch.setattr(shim, "net_bytes", lambda: {"sent_bytes": 123456, "received_bytes": 789})
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sb['id']}")
    assert got["sandbox"]["traffic"] == {"sent_bytes": 123456, "received_bytes": 789}
    st, listed = call(stack["app"], "GET", "/v1/sandboxes")
    assert st == 200 and all(x["traffic"] is None for x in listed["sandboxes"])


@pytest.mark.parametrize("answer", [ValueError("net_bytes"), {"traffic": None}, {"traffic": {"sent_bytes": -1,
                                                                                            "received_bytes": 0}},
                                    {"traffic": {"sent_bytes": True, "received_bytes": 0}}, {}])
def test_a_host_that_cannot_say_gives_null_never_a_failed_read(stack, monkeypatch, answer):
    sb = _sandbox(stack)
    agent = stack["agent"]
    real = agent.action

    def old_or_odd(ctx, sandbox_id, action, **kw):
        if action != "net_bytes":
            return real(ctx, sandbox_id, action, **kw)
        if isinstance(answer, Exception):
            raise answer                                      # an agent from before: an action it does not know
        return answer

    monkeypatch.setattr(agent, "action", old_or_odd)
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sb['id']}")
    assert st == 200 and got["sandbox"]["traffic"] is None


def test_only_a_live_sandbox_is_asked(stack, monkeypatch):
    sb = _sandbox(stack)
    asked = []
    agent = stack["agent"]
    real = agent.action
    monkeypatch.setattr(agent, "action", lambda ctx, sid, action, **kw: asked.append(action) or
                        real(ctx, sid, action, **kw))
    app = stack["app"]
    for status in ("building", "error", "deleting"):
        assert app._net_bytes(None, {**sb, "status": status, "host": "node1"}) is None
    assert app._net_bytes(None, {**sb, "host": None}) is None
    assert asked == []

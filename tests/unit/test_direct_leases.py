"""The lease channel, revocation and issuance of direct pause and resume (docs/direct-pause-resume.md, sections 6, 7
and 9) at the API and the host's agent: the owner process's side is tests/unit/test_direct_state.py.

What is checked: the lease route's policy (a role of its own, never admin) and its switch ([api] direct_state_ops);
the clock window and the shape at the API and at the agent; one call per host and one per owner process, at most 8
owners at once, an owner not answering in 1 s `unreachable`; `gone` and `unsupported` (an agent or an owner process
from before this release); the revoke route, served with the switch off, on old owner processes through their
direct_stop; the gap close; the events read with the counters and a kinds filter; the token's operations issued only
as asked, as the policy allows, as the agent reports and as the owner process confirms.
"""
import http.client
import json
import socket
import threading
import time
import types

import pytest

from sandredu.agent import manager as agent_manager
from sandredu.common import directlease
from sandredu.conf import CONF
from sandredu.shim import direct
from sandredu.shim.client import ShimClient, ShimError

EPOCH = 1764900000123


def _now_ms():
    return int(time.time() * 1000)


def _lease_item(sid, seq=1, **kw):
    return {"sandbox_id": sid, "seq": seq, "kind": "lease", "ops": ["pause", "resume"], "valid_ms": 6000,
            "calls_from_n": 0, "calls": 10, **kw}


# -- the agent's hop ------------------------------------------------------------------------------------------------
class _Owner:
    """An owner process's client as the agent holds it: answers direct_lease as Shim.direct_lease would."""

    def __init__(self, sid, log, behaviour=None, gate=None):
        self.sid, self.log, self.behaviour, self.gate = sid, log, behaviour, gate

    def call(self, op, bound_s=None, **kw):
        self.log.append((self.sid, op, kw, bound_s))
        if self.gate is not None:
            self.gate(self.sid)
        if self.behaviour is not None:
            return self.behaviour(op, kw)
        return {"items": [{"sandbox_id": it["sandbox_id"], "seq": it["seq"], "result": "applied", "epoch": kw["epoch"]}
                          for it in kw["items"]]}


def _agent(owners):
    a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)

    def shim(sid):
        o = owners.get(sid)
        if o is None:
            raise ShimError("gone", f"no owner process for sandbox {sid}")
        return o
    a._shim = shim
    return a


def test_the_agent_gives_each_owner_its_items_in_one_call_and_answers_in_the_order_sent():
    log = []
    a = _agent({"a": _Owner("a", log), "b": _Owner("b", log)})
    items = [_lease_item("a", 1), _lease_item("b", 7), _lease_item("a", 2)]
    out = a.direct_leases(None, epoch=EPOCH, sent_at_ms=_now_ms(), items=items)["items"]
    assert [(r["sandbox_id"], r["seq"], r["result"]) for r in out] == [("a", 1, "applied"), ("b", 7, "applied"),
                                                                       ("a", 2, "applied")]
    calls = sorted((sid, [it["seq"] for it in kw["items"]]) for sid, op, kw, _ in log)
    assert calls == [("a", [1, 2]), ("b", [7])]                       # one call per owner, its items in order
    assert {op for _, op, _, _ in log} == {"direct_lease"}
    assert {b for _, _, _, b in log} == {agent_manager.AgentManager.LEASE_OWNER_S} == {1.0}


@pytest.mark.parametrize("offset_ms,result", [(-3500, "stale"), (1500, "stale"), (-2900, "applied"), (900, "applied")])
def test_the_agents_clock_window(monkeypatch, offset_ms, result):
    log = []
    a = _agent({"a": _Owner("a", log)})
    monkeypatch.setattr(agent_manager, "_wall_ms", lambda: 1764900000000.0)
    out = a.direct_leases(None, epoch=EPOCH, sent_at_ms=1764900000000 + offset_ms, items=[_lease_item("a")])
    assert out["items"][0]["result"] == result
    assert bool(log) is (result == "applied")                         # a stale message is sent on to nobody


def test_gone_unsupported_invalid_and_unreachable_at_the_agent():
    log = []

    def old(op, kw):                                                  # what an owner process from before answers
        raise ShimError("internal", "ValueError: unknown op 'direct_lease'")

    def old_inline(op, kw):
        raise ValueError(f"unknown op {op!r}")

    def slow(op, kw):
        raise TimeoutError("timed out")

    def dead(op, kw):
        raise ConnectionRefusedError(111, "Connection refused")
    a = _agent({"old": _Owner("old", log, old), "inline": _Owner("inline", log, old_inline),
                "slow": _Owner("slow", log, slow), "dead": _Owner("dead", log, dead), "ok": _Owner("ok", log)})
    items = [_lease_item("nobody"), _lease_item("old"), _lease_item("inline"), _lease_item("slow"),
             _lease_item("dead"), {**_lease_item("ok"), "extra": 1}, _lease_item("ok", 2)]
    out = a.direct_leases(None, epoch=EPOCH, sent_at_ms=_now_ms(), items=items)["items"]
    assert [r["result"] for r in out] == ["gone", "unsupported", "unsupported", "unreachable", "gone", "invalid",
                                          "applied"]
    assert all(it.get("extra") is None for sid, op, kw, _ in log for it in kw["items"])    # never sent on


def test_a_malformed_message_is_answered_invalid_by_the_agent():
    a = _agent({"a": _Owner("a", [])})
    out = a.direct_leases(None, epoch="x", sent_at_ms=_now_ms(), items=[_lease_item("a")])["items"]
    assert [r["result"] for r in out] == ["invalid"]


def test_at_most_eight_owners_at_once():
    lock, now, peak = threading.Lock(), [0], [0]

    def gate(sid):
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        time.sleep(0.05)
        with lock:
            now[0] -= 1
    log = []
    owners = {f"s{i}": _Owner(f"s{i}", log, gate=gate) for i in range(20)}
    out = _agent(owners).direct_leases(None, epoch=EPOCH, sent_at_ms=_now_ms(),
                                       items=[_lease_item(f"s{i}") for i in range(20)])["items"]
    assert [r["result"] for r in out] == ["applied"] * 20
    assert 2 <= peak[0] <= agent_manager.AgentManager.LEASE_OWNERS_AT_ONCE == 8


def test_an_owner_that_does_not_answer_within_a_second_is_given_up_on(tmp_path):
    """The client's bound is real: an owner process that accepts and never answers is left after about 1 s."""
    path = str(tmp_path / "s.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(4)
    held = []
    threading.Thread(target=lambda: held.append(srv.accept()), daemon=True).start()
    c = ShimClient(path)
    t0 = time.monotonic()
    with pytest.raises((TimeoutError, socket.timeout)):
        c.call("direct_lease", bound_s=1.0, epoch=EPOCH, sent_at_ms=_now_ms(), items=[])
    assert 0.9 <= time.monotonic() - t0 < 3.0
    assert c._idle == []                                  # its connection is not kept for a later call
    srv.close()


# -- the agent's revoke, issuance and report ----------------------------------------------------------------------
def test_the_agents_revoke_uses_the_owners_flag_or_an_old_owners_direct_stop():
    log = []

    def new(op, kw):
        return {"revoked": True, "stopped": True} if op == "direct_revoke" else {}

    def old(op, kw):
        if op == "direct_revoke":
            raise ShimError("internal", "ValueError: unknown op 'direct_revoke'")
        return {"stopped": True}
    a = _agent({"new": _Owner("new", log, new), "old": _Owner("old", log, old)})
    assert a.action(None, "new", "direct_revoke", reason="key") == {"revoked": True, "stopped": True}
    assert [(op, kw) for sid, op, kw, _ in log if sid == "new"] == [("direct_revoke", {"reason": "key"})]
    assert a.action(None, "old", "direct_revoke", reason="key") == {"revoked": True, "stopped": True,
                                                                    "owner": "before"}
    assert [(op, kw) for sid, op, kw, _ in log if sid == "old"] == [("direct_revoke", {"reason": "key"}),
                                                                   ("direct_stop", {"reason": "revoked"})]
    assert a.action(None, "nobody", "direct_revoke", reason="key") == {"revoked": True, "stopped": False,
                                                                       "gone": True}


def test_the_agent_copies_only_known_operations_and_hands_on_only_those_the_owner_confirmed(monkeypatch):
    CONF.set_override("direct_port", 49983, group="agent")
    CONF.set_override("sandbox_network_id", "net-shared", group="neutron")
    try:
        a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
        a.netinfo = {"sb-1": types.SimpleNamespace(ip="10.1.1.23", network_id="net-own", direct_port=49983)}
        got = a._direct_for("sb-1", {"ops": ["pause", "resume", "exec", "stop"]})
        assert got["ops"] == ["pause", "resume"]
        assert "ops" not in a._direct_for("sb-1", {})                 # exec only: nothing else asked
        want = {**got, "ops": ["pause", "resume"]}
        both = a._direct_answer("sb-1", {"direct": {"port": 49983, "ops": ["exec", "pause", "resume"]}}, want)
        assert both["direct"]["ops"] == ["exec", "pause", "resume"]
        one = a._direct_answer("sb-1", {"direct": {"port": 49983, "ops": ["exec", "resume"]}}, want)
        assert one["direct"]["ops"] == ["exec", "resume"]
        old = a._direct_answer("sb-1", {"direct": {"port": 49983}}, want)   # an owner process from before ops
        assert old["direct"]["ops"] == ["exec"]
        unasked = a._direct_answer("sb-1", {"direct": {"port": 49983, "ops": ["exec", "pause", "resume"]}},
                                   {**got, "ops": []})
        assert unasked["direct"]["ops"] == ["exec"]
    finally:
        CONF.clear_override("direct_port", group="agent")
        CONF.clear_override("sandbox_network_id", group="neutron")


def test_the_agents_events_read_with_the_counters_and_a_kinds_filter():
    import pathlib

    from sandredu.shim import eventlog

    page = [{"seq": 1, "kind": "vm.restored"}, {"seq": 2, "kind": "direct.pause", "data": {"n": 1}},
            {"seq": 3, "kind": "exec.request"}]

    def new(op, kw):
        evs = [e for e in page if e["seq"] > kw["since_seq"]
               and (not kw.get("kinds") or eventlog.kind_matches(e["kind"], kw["kinds"]))]
        return {"events": evs, "direct": {"direct_n_taken": 1}, **({"scanned_to": 3} if kw.get("kinds") else {})}

    def old(op, kw):                     # an owner process from before kinds and counters: its page whole
        return {"events": [e for e in page if e["seq"] > kw["since_seq"]][: kw["limit"]]}
    log = []
    a = _agent({"new": _Owner("new", log, new), "old": _Owner("old", log, old)})
    assert a.events(None, "new", 0, 10) == page                                   # an API from before: the list
    assert a.events(None, "new", 0, 10, kinds=["direct.*"], with_direct=True) == {
        "events": [page[1]], "direct": {"direct_n_taken": 1}, "scanned_to": 3}
    assert a.events(None, "old", 0, 10, kinds=["direct.pause"], with_direct=True) == {
        "events": [page[1]], "direct": None, "scanned_to": 3}
    assert a.events(None, "old", 0, 10, with_direct=True) == {"events": page, "direct": None}
    path = eventlog.archive_path(pathlib.Path(CONF.state_path) / "sandboxes", "gone-1")
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    el = eventlog.EventLog(str(path), "gone-1")
    el.append("api", "direct.pause", {"n": 1})
    el.append("engine", "vm.destroyed", {"reason": "api", "direct_n_taken": 1})
    el.close()
    got = a.events(None, "gone-1", 0, 10, kinds=["vm.destroyed"], with_direct=True)   # deleted: its archive
    assert [e["kind"] for e in got["events"]] == ["vm.destroyed"] and got["direct"] is None and got["scanned_to"] == 2


# -- the API's routes, through the whole stack ----------------------------------------------------------------------
from tests.unit.test_api_flow import call, stack  # noqa: E402,F401  (fixture reused)
from tests.unit.test_network_integration import NET, neutron  # noqa: E402,F401  (fixture reused)
from tests.unit.test_warm_networks_claim import wstack  # noqa: E402,F401  (fixture reused)
from tests.unit.test_warm_networks_preplugged import _wait_preplugged, pstack  # noqa: E402,F401
from tests.unit.test_direct_endpoint import _quiet  # noqa: E402

SVC = {"project": "svc", "roles": "sandredu_direct"}


@pytest.fixture
def dstack(pstack, neutron, monkeypatch):  # noqa: F811
    """The whole stack with direct endpoints on (as tests/unit/test_direct_endpoint.py sets it up) and [api]
    direct_state_ops on; endpoints listen on 127.0.0.1."""
    from sandredu.common import hoststate

    agent = pstack["agent"]
    CONF.set_override("direct_port", 49983, group="agent")
    CONF.set_override("direct_state_ops", True, group="api")
    agent.report()
    hoststate._ROWS.clear()
    neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": False}
    for name in ("prepare", "attach"):
        made = getattr(agent.network, name)

        def marked(*a, _made=made, **kw):
            h = _made(*a, **kw)
            h.direct_port = CONF.agent.direct_port if h.network_id != "shared-net" else 0
            return h
        monkeypatch.setattr(agent.network, name, marked)
    bound = {}

    def listen_here(netns, port, host):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(16)
        bound["last"] = s.getsockname()
        return s
    monkeypatch.setattr(direct, "listen_in", listen_here)
    yield {**pstack, "bound": bound, "created": []}
    CONF.clear_override("direct_port", group="agent")
    CONF.clear_override("direct_state_ops", group="api")


def _create(dstack, **body):
    """A create with its direct endpoint: the first one moves a warm VM onto the network, every later one takes a
    warm VM already there (only warm claims get an endpoint), made for it first."""
    if dstack["created"]:
        assert dstack["conductor"].plan_warm() is not None
        _wait_preplugged(1)
    _quiet()
    st, r = call(dstack["app"], "POST", "/v1/sandboxes", {"template": "g", "network_id": NET,
                                                          "security_groups": ["web"], "direct": True, **body})
    assert st == 201, r
    assert "direct" in r["sandbox"], r["sandbox"].get("timings")
    dstack["created"].append(r["sandbox"]["id"])
    return r["sandbox"], dstack["bound"]["last"]


def _done(dstack, sb):
    """A sandbox checked: deleted, so that the fake host keeps room (the first stays: the warm VMs made on the network
    are for a project with a live sandbox there)."""
    if sb["id"] != dstack["created"][0]:
        assert call(dstack["app"], "DELETE", f"/v1/sandboxes/{sb['id']}")[0] in (200, 202, 204)


def _owner(dstack, sid):
    return dstack["agent"].shims.clients[sid].shim


def _leases(dstack, items, sent_at_ms=None, **who):
    return call(dstack["app"], "POST", "/v1/direct/leases",
                {"epoch": EPOCH, "sent_at_ms": sent_at_ms or _now_ms(), "items": items}, **(who or SVC))


def _post(addr, path, token):
    c = http.client.HTTPConnection(*addr, timeout=5)
    c.request("POST", path, body=b"", headers={"Authorization": f"Bearer {token}", "Content-Length": "0"})
    r = c.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def test_a_sandbox_paused_and_resumed_straight_at_its_endpoint_under_a_lease_sent_through_the_api(dstack):
    sb, addr = _create(dstack, direct_ops=["pause", "resume"])
    d = sb["direct"]
    assert d["ops"] == ["exec", "pause", "resume"] and len(d["token"]) >= 32
    assert _post(addr, "/pause", d["token"])[1]["error"]["code"] == "no_lease"       # none yet
    st, r = _leases(dstack, [_lease_item(sb["id"])])
    assert st == 200, r
    got = r["items"][0]
    assert got["result"] == "applied" and got["epoch"] == EPOCH and got["endpoint"] is True and got["revoked"] is False
    st, out = _post(addr, "/pause", d["token"])
    assert st == 200 and out["state"] == "paused" and out["direct_n"] == 1
    assert _owner(dstack, sb["id"])._paused_via() == "direct"
    st, out = _post(addr, "/resume", d["token"])
    assert st == 200 and out["state"] == "running" and out["direct_n"] == 2
    # the front service's reconcile: the records and the counters through the API's events read, without a lease
    st, ev = call(dstack["app"], "GET", f"/v1/sandboxes/{sb['id']}/events?kinds=direct.pause,direct.resume&limit=10",
                  project="p1", roles="admin")
    assert st == 200, ev
    assert [(e["kind"], e["data"]["n"]) for e in ev["events"]] == [("direct.pause", 1), ("direct.resume", 2)]
    assert ev["direct"]["direct_n_taken"] == 2 and ev["direct"]["direct_n_written"] == 2
    assert ev["scanned_to"] == ev["direct"]["direct_seq"]               # looked at to the log's end
    assert d["token"] not in json.dumps(ev)
    st, plain = call(dstack["app"], "GET", f"/v1/sandboxes/{sb['id']}/events?limit=3")
    assert st == 200 and "scanned_to" not in plain and len(plain["events"]) == 3 and "direct" in plain
    for bad in ("Direct.pause", "direct..pause", "direct.pa%20use", "*", ",".join(["a"] * 21)):
        st, _ = call(dstack["app"], "GET", f"/v1/sandboxes/{sb['id']}/events?kinds={bad}")
        assert st == 400, bad


@pytest.mark.parametrize("who", [{"project": "p1", "roles": "member,reader"}, {"project": "p1", "roles": "admin"},
                                 {"project": "svc", "roles": "admin,member,reader"}])
def test_the_lease_route_is_the_front_services_role_only(dstack, who):
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    st, r = _leases(dstack, [_lease_item(sb["id"])], **who)
    assert st == 403, r
    assert _owner(dstack, sb["id"])._lease is None


def test_the_switch_off_refuses_the_lease_route(dstack):
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    CONF.set_override("direct_state_ops", False, group="api")
    st, r = _leases(dstack, [_lease_item(sb["id"])])
    assert st == 403 and r["errors"][0]["code"] == "direct_state_off"
    assert _owner(dstack, sb["id"])._lease is None


@pytest.mark.parametrize("offset_ms,result", [(-3500, "stale"), (1500, "stale"), (-2000, "applied")])
def test_the_apis_clock_window(dstack, monkeypatch, offset_ms, result):
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    agent = dstack["app"].agent.agents["node1"]
    sent, real = [], agent.direct_leases
    monkeypatch.setattr(agent, "direct_leases", lambda ctx, *a: sent.append(a) or real(ctx, *a))
    st, r = _leases(dstack, [_lease_item(sb["id"])], sent_at_ms=_now_ms() + offset_ms)
    assert st == 200 and r["items"][0]["result"] == result
    assert r.get("stale", False) is (result == "stale") and bool(sent) is (result == "applied")   # the API's own
    assert (_owner(dstack, sb["id"])._lease is not None) is (result == "applied")


def test_the_apis_checks_of_the_message_and_its_items(dstack, monkeypatch):
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    app = dstack["app"]
    st, r = call(app, "POST", "/v1/direct/leases", {"epoch": EPOCH, "sent_at_ms": _now_ms(), "items": [], "x": 1},
                 **SVC)
    assert st == 400
    st, r = call(app, "POST", "/v1/direct/leases", {"epoch": EPOCH, "sent_at_ms": _now_ms(),
                                                    "items": [_lease_item("a")] * (directlease.MAX_ITEMS + 1)}, **SVC)
    assert st == 400
    st, r = call(app, "POST", "/v1/direct/leases", raw=b"{" + b" " * directlease.MAX_BYTES + b"}", **SVC)
    assert st == 413
    items = [{**_lease_item(sb["id"]), "valid": 1}, _lease_item("0b5b1c2e-0000-4000-8000-000000000000", 2),
             _lease_item(sb["id"], 3)]
    agent = dstack["app"].agent.agents["node1"]
    sent, real = [], agent.direct_leases
    monkeypatch.setattr(agent, "direct_leases", lambda ctx, e, t, its: sent.extend(its) or real(ctx, e, t, its))
    st, r = _leases(dstack, items)
    assert st == 200 and [x["result"] for x in r["items"]] == ["invalid", "gone", "applied"]
    assert [it["seq"] for it in sent] == [3]                          # the invalid and the gone never sent on


def test_the_api_calls_each_host_once_and_answers_unsupported_and_unreachable(dstack, monkeypatch):
    from sandredu.common import hoststate

    a, _ = _create(dstack, direct_ops=["pause", "resume"])
    b, _ = _create(dstack, direct_ops=["pause"])
    agent_api = dstack["app"].agent
    calls = []
    real = agent_api.agents["node1"].direct_leases

    def counted(ctx, epoch, sent_at_ms, items):
        calls.append([it["sandbox_id"] for it in items])
        return real(ctx, epoch, sent_at_ms, items)
    monkeypatch.setattr(agent_api.agents["node1"], "direct_leases", counted)
    st, r = _leases(dstack, [_lease_item(a["id"], 1), _lease_item(b["id"], 1), _lease_item(a["id"], 2)])
    assert st == 200 and [x["result"] for x in r["items"]] == ["applied", "applied", "applied"]
    assert calls == [[a["id"], b["id"], a["id"]]]

    def down(ctx, epoch, sent_at_ms, items):
        raise ConnectionRefusedError(111, "refused")
    monkeypatch.setattr(agent_api.agents["node1"], "direct_leases", down)
    st, r = _leases(dstack, [_lease_item(a["id"], 3)])
    assert st == 200 and r["items"][0]["result"] == "unreachable"
    row = hoststate.get(None, "node1")                    # an agent from before this release reports no direct_ops
    row["capacity"] = {k: v for k, v in row["capacity"].items() if k != "direct_ops"}
    monkeypatch.setattr(hoststate, "get", lambda ctx, host: row)
    st, r = _leases(dstack, [_lease_item(a["id"], 4)])
    assert st == 200 and r["items"][0]["result"] == "unsupported"


# -- revocation through the API (7.6) ----------------------------------------------------------------------------------
def _revoke(dstack, sid, **who):
    return call(dstack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "direct_revoke", "reason": "key"},
                **(who or SVC))


def test_the_revoke_route_works_with_the_switch_off_and_ends_every_operation(dstack):
    sb, addr = _create(dstack, direct_ops=["pause", "resume"])
    token = sb["direct"]["token"]
    CONF.set_override("direct_state_ops", False, group="api")
    for who in ({"project": "p1", "roles": "member,reader"}, {"project": "p1", "roles": "admin"}):
        assert _revoke(dstack, sb["id"], **who)[0] == 403
    st, r = _revoke(dstack, sb["id"])
    assert st == 200 and r["result"]["revoked"] is True, r
    owner = _owner(dstack, sb["id"])
    for _ in range(100):
        if owner.direct is None:
            break
        time.sleep(0.02)
    assert owner.direct is None and owner._direct_revoked
    with pytest.raises(OSError):
        _post(addr, "/exec", token)
    st, r = _revoke(dstack, sb["id"])                     # again: idempotent
    assert st == 200 and r["result"] == {"revoked": True, "stopped": False}
    assert _revoke(dstack, "0b5b1c2e-0000-4000-8000-000000000000")[0] == 404


def test_an_old_owner_process_is_revoked_through_its_direct_stop(dstack, monkeypatch):
    from sandredu.shim import server as shim_server

    sb, addr = _create(dstack, direct_ops=["pause", "resume"])
    real = shim_server.dispatch

    def before(shim, req, on_destroy):                    # an owner process from before this release
        if req.get("op") == "direct_revoke":
            raise ValueError(f"unknown op {req['op']!r}")
        return real(shim, req, on_destroy)
    monkeypatch.setattr(shim_server, "dispatch", before)
    st, r = _revoke(dstack, sb["id"])
    assert st == 200 and r["result"] == {"revoked": True, "stopped": True, "owner": "before"}, r
    assert _owner(dstack, sb["id"]).direct is None
    assert [e["data"] for e in _owner(dstack, sb["id"]).events() if e["kind"] == "direct.stopped"] == [
        {"reason": "revoked"}]


def test_a_deleted_sandbox_is_answered_gone_without_asking_its_host(dstack, monkeypatch):
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    st, _ = call(dstack["app"], "DELETE", f"/v1/sandboxes/{sb['id']}")
    assert st in (200, 202, 204)
    asked = []

    def host_down(ctx, *a, **kw):                         # its host does not answer: the row alone settles it
        asked.append(a)
        raise ConnectionRefusedError(111, "refused")
    monkeypatch.setattr(dstack["app"].agent.agents["node1"], "action", host_down)
    st, r = _revoke(dstack, sb["id"])
    assert st == 200 and r["result"].get("gone") is True and asked == [], r


def test_an_operators_gap_close_through_the_api(dstack):
    sb, addr = _create(dstack, direct_ops=["pause", "resume"])
    _leases(dstack, [_lease_item(sb["id"])])
    assert _post(addr, "/pause", sb["direct"]["token"])[0] == 200
    body = {"action": "direct_gap_close", "from_n": 1, "to_n": 1, "reason": "damaged log"}
    assert call(dstack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", body, project="p1",
                roles="admin")[0] == 403
    for bad in ({"from_n": 0}, {"to_n": "1"}, {"reason": ""}, {"from_n": 2, "to_n": 1}):
        assert call(dstack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", {**body, **bad}, **SVC)[0] == 400
    assert call(dstack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", {**body, "to_n": 5}, **SVC)[0] == 409
    st, r = call(dstack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", body, **SVC)
    assert st == 200, r
    rec = [e for e in _owner(dstack, sb["id"]).events() if e["kind"] == "direct.gap_closed"]
    assert rec[0]["data"] == {"from_n": 1, "to_n": 1, "reason": "damaged log", "by": "alice"}


# -- issuance (section 6) ----------------------------------------------------------------------------------------
def test_the_tokens_operations_are_only_those_asked_allowed_reported_and_confirmed(dstack, monkeypatch, tmp_path):
    from sandredu.common import hoststate, policy

    sb, _ = _create(dstack, direct_ops=["resume"])
    assert sb["direct"]["ops"] == ["exec", "resume"]
    _done(dstack, sb)
    sb, _ = _create(dstack)                                       # none asked
    assert sb["direct"]["ops"] == ["exec"]
    _done(dstack, sb)
    assert call(dstack["app"], "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "direct": True,
                                                         "direct_ops": ["stop"]})[0] == 400
    assert call(dstack["app"], "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "direct": True,
                                                         "direct_ops": "pause"})[0] == 400
    CONF.set_override("direct_state_ops", False, group="api")    # the switch off
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    assert sb["direct"]["ops"] == ["exec"]
    _done(dstack, sb)
    CONF.set_override("direct_state_ops", True, group="api")
    rules = tmp_path / "policy.yaml"                            # a caller that may not pause and resume
    rules.write_text('"sandredu:sandbox:action": "!"\n')
    policy.get_enforcer()
    CONF.set_override("policy_file", str(rules), group="oslo_policy")
    policy.reset()
    try:
        sb, _ = _create(dstack, direct_ops=["pause", "resume"])
        assert sb["direct"]["ops"] == ["exec"]
        _done(dstack, sb)
    finally:
        CONF.clear_override("policy_file", group="oslo_policy")
        policy.reset()
    row = hoststate.get(None, "node1")                          # an agent that does not report them
    real_get = hoststate.get
    monkeypatch.setattr(hoststate, "get", lambda ctx, host: {**row, "capacity": {
        k: v for k, v in row["capacity"].items() if k != "direct_ops"}})
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    assert sb["direct"]["ops"] == ["exec"]
    _done(dstack, sb)
    monkeypatch.setattr(hoststate, "get", real_get)
    from sandredu.shim import core

    real_start = core.Shim._direct_start

    def old_owner(self, d, **kw):                               # an owner process from before ops: confirms none
        r = real_start(self, {k: v for k, v in d.items() if k != "ops"}, **kw)
        return {"port": r["port"]} if r else r
    monkeypatch.setattr(core.Shim, "_direct_start", old_owner)
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    assert sb["direct"]["ops"] == ["exec"]
    _done(dstack, sb)
    monkeypatch.setattr(core.Shim, "_direct_start", real_start)
    agent_cls = type(dstack["agent"])
    real_answer = agent_cls._direct_answer

    def old_agent(self, sid, claimed, d):                       # an agent from before ops: hands on none
        out = real_answer(self, sid, claimed, d)
        out.get("direct", {}).pop("ops", None)
        return out
    monkeypatch.setattr(agent_cls, "_direct_answer", old_agent)
    sb, _ = _create(dstack, direct_ops=["pause", "resume"])
    assert sb["direct"]["ops"] == ["exec"]
    _done(dstack, sb)

    def loose_agent(self, sid, claimed, d):                     # an agent that hands on more than was asked
        out = real_answer(self, sid, claimed, d)
        out["direct"]["ops"] = ["exec", "pause", "resume"]
        return out
    monkeypatch.setattr(agent_cls, "_direct_answer", loose_agent)
    sb, _ = _create(dstack, direct_ops=["resume"])
    assert sb["direct"]["ops"] == ["exec", "resume"]
    _done(dstack, sb)

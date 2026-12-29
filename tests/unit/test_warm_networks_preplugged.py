"""Warm VMs already plugged into a project's own network ([seam] warm_on_networks, docs/warm-networks.md section 11):
the planner's targets and caps, the database's claims, demand and counts, the agent's hand-over check, the API's claim
(no move, no port), the release when the project's last sandbox there ends, the option off, the migration, and the
cache of the caller's network and group checks. The whole control plane runs in one process
(tests/unit/test_api_flow.py) with an agent whose network part is a fake."""

import datetime
import json
import subprocess
import sys

import pytest
import sqlalchemy as sa

from sandredu.agent.network import NetHandle
from sandredu.agent.rpcapi import AgentAPI
from sandredu.api import app as api_app
from sandredu.common import context, exception, hoststate
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.seam import base
from sandredu.seam.default import DefaultSeam
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_network_integration import NET, _by_name, neutron  # noqa: F401  (fixture reused)
from tests.unit.test_warm_networks_claim import FakeNet, wstack  # noqa: F401  (fixture reused)

ADMIN = context.get_admin_context()
NET2 = "66666666-7777-8888-9999-000000000000"


class PrepNet(FakeNet):
    """FakeNet whose handles on a network of the owner's say its project and the groups the create asked for, as
    NetworkManager._prepare's do; prepare's calls are recorded."""

    def __init__(self):
        super().__init__()
        self.prepared = []

    def prepare(self, sandbox_id, network_id, project_id, request=None):
        self.prepared.append((sandbox_id, network_id, project_id, request))
        h = super().prepare(sandbox_id, network_id, project_id, request)
        if network_id != "shared-net":
            groups = (request or {}).get("security_groups")
            h.project_id = project_id
            h.groups_asked = None if groups is None else tuple(sorted(groups))
            h.cidr = "203.0.113.0/24"
        return h


@pytest.fixture
def pstack(wstack):  # noqa: F811
    """wstack (an agent that moves warm VMs, [api] warm_network_attach on, two warm VMs on the sandbox network) with
    [seam] warm_on_networks on and an agent that reports it."""
    CONF.set_override("warm_on_networks", True, group="seam")
    CONF.set_override("warm_per_network", 2, group="seam")
    agent = wstack["agent"]
    net = PrepNet()
    agent.network = net
    agent.report()
    hoststate.forget_up()
    yield {**wstack, "net": net}
    CONF.clear_override("warm_on_networks", group="seam")
    CONF.clear_override("warm_per_network", group="seam")


def _preplugged(statuses=("warm",)):
    return [r for r in db.sandbox_list(ADMIN, statuses=list(statuses), include_warm=True)
            if r.get("warm_project_id") and r["project_id"] is None]


def _wait_preplugged(n, timeout=10):
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        rows = _preplugged()
        if len(rows) >= n:
            return rows
        time.sleep(0.01)
    raise AssertionError(f"{n} warm VMs on the network did not become ready: {_preplugged(('warm', 'building'))}")


def _first_on_network(app, groups=("web",)):
    """Sandbox A of p1 on NET (a warm VM moved there): the project's live sandbox the sets need."""
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": list(groups)})
    assert st == 201, body
    return body["sandbox"]


# -- the end-to-end path ------------------------------------------------------------------------------------------
def test_a_create_on_the_network_claims_a_vm_already_there_with_no_move(pstack):
    app, agent, net, conductor = pstack["app"], pstack["agent"], pstack["net"], pstack["conductor"]
    a = _first_on_network(app)
    assert a["timings"]["path"] == "warm" and a["timings"]["preplugged"] is False      # none there yet: moved
    moves = len(net.attached)
    assert conductor.plan_warm()["created"] >= 2
    rows = _wait_preplugged(2)
    # built for p1 on NET with the create's groups: the port in p1's project, as a cold create's
    assert {(r["network_id"], r["warm_project_id"], r["warm_groups"]) for r in rows} == \
        {(NET, "p1", db.groups_key(["sg-web"]))}
    made = {r["id"] for r in rows}
    assert [(n, p, q) for s, n, p, q in net.prepared if s in made] == [(NET, "p1", {"security_groups": ["sg-web"]})] * 2
    assert all(r["port_id"] and r["ip_address"] for r in rows)
    assert all(r["decision"]["preplugged"] == {"network_id": NET, "project_id": "p1", "groups": ["sg-web"]}
               for r in rows)
    # the hosts API and the metrics count them apart from the sandbox network's sets
    st, hosts = call(app, "GET", "/v1/hosts", roles="admin,member,reader")
    assert st == 200 and hosts["hosts"][0]["warm_on_networks"] == {"ready": 2, "building": 0}
    st, text = call(app, "GET", "/v1/metrics", roles="admin,member,reader")
    assert 'sandredu_warm_vms_on_networks{host="node1"} 2' in (text.decode() if isinstance(text, bytes) else text)
    sent = []
    real = agent.claim

    def spy(ctx, sandbox_id, owner, **kw):
        sent.append(kw.get("preplugged"))
        return real(ctx, sandbox_id, owner, **kw)
    agent.claim = spy
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201, body
    b = body["sandbox"]
    assert b["id"] in made and b["timings"]["path"] == "warm" and b["timings"]["preplugged"] is True
    assert "network_attach_ms" not in b["timings"] and len(net.attached) == moves      # no move, no port
    assert sent == [{"network_id": NET, "groups": ["sg-web"]}]
    # the answer and the row: its network, its port and its address, as after a move or a cold create
    row = db.sandbox_get(ADMIN, b["id"])
    assert (b["network_id"], b["port_id"], b["ip_address"]) == (NET, row["port_id"], row["ip_address"])
    assert row["status"] == "running" and row["project_id"] == "p1"
    assert row["decision"]["preplugged"] is True and row["decision"]["network"] == {"security_groups": ["sg-web"]}
    assert row["decision"]["built"]["preplugged"]["network_id"] == NET
    # the guest was claimed for its owner
    assert agent.engines["fake"].guests[b["id"]].claimed


def test_its_claim_chooses_a_host_by_its_cpu(pstack, monkeypatch):
    app, asked = pstack["app"], []
    _first_on_network(app)
    assert pstack["conductor"].plan_warm()["created"] >= 2
    made = {r["id"] for r in _wait_preplugged(2)}
    class Order:
        left = set()

        def __init__(self, *a):
            self.a = a

        def __call__(self, load, have, any_that_does=False):         # with row locks it asks for both orders
            any_that_does or asked.append((*self.a, load, have))
            return sorted(have)
    monkeypatch.setattr(hoststate, "by_cpu", Order)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201 and body["sandbox"]["id"] in made
    assert asked == [(["node1"], 1, False, {"node1": (1, 1)}, {"node1"})]    # by what runs there as it claims: the first one


@pytest.mark.parametrize("left", [(1, 0), (0, 1), (0, 0)])
def test_a_vm_left_on_a_busy_host_is_said_whichever_claim_left_it(pstack, monkeypatch, left):
    # two claims are tried: a VM on the project's network, then any other, which would be moved there
    app, asked = pstack["app"], []
    _first_on_network(app)
    assert pstack["conductor"].plan_warm()["created"] >= 2
    _wait_preplugged(2)

    class Order:
        def __init__(self, names, vcpus, anywhere=False):
            self.left = {"node1"} if not anywhere and left[len(asked)] else set()
            asked.append(anywhere)

        def __call__(self, load, have, any_that_does=False):
            return []
    monkeypatch.setattr(hoststate, "by_cpu", Order)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    # left there: a start where the CPU is free comes first (here is no such host), then a warm VM on any host
    assert st == 201 and asked == [False, False] + [True, True] * any(left), body
    assert ("cold_tried_first_ms" in body["sandbox"]["timings"]) == any(left)


def test_creates_with_other_groups_no_groups_or_another_project_never_take_one(pstack, neutron):  # noqa: F811
    app, conductor = pstack["app"], pstack["conductor"]
    _first_on_network(app)
    conductor.plan_warm()
    made = {r["id"] for r in _wait_preplugged(2)}
    neutron[_by_name("other")] = [{"id": "sg-other"}]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["other"]})
    assert st == 201 and body["sandbox"]["timings"]["preplugged"] is False, body
    assert body["sandbox"]["id"] not in made
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})     # the default group
    assert st == 201 and body["sandbox"]["timings"]["preplugged"] is False, body
    assert body["sandbox"]["id"] not in made
    # another project on the same network (shared with it), with the same group: never p1's
    neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": True}
    neutron[_by_name("web", "p2")] = [{"id": "sg-web"}]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]},
                    project="p2")
    assert st == 201 and body["sandbox"]["timings"]["preplugged"] is False, body
    assert body["sandbox"]["id"] not in made
    # and on the sandbox network: never one of them
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201 and body["sandbox"]["id"] not in made and "preplugged" not in body["sandbox"]["timings"]
    assert made <= {r["id"] for r in _preplugged()}                                 # all still waiting


def test_the_sets_go_when_the_projects_last_sandbox_there_ends(pstack):
    app, conductor, agent = pstack["app"], pstack["conductor"], pstack["agent"]
    a = _first_on_network(app)
    conductor.plan_warm()
    _wait_preplugged(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201 and body["sandbox"]["timings"]["preplugged"] is True
    b = body["sandbox"]
    conductor.plan_warm()                                          # the claimed one replaced
    _wait_preplugged(2)
    assert call(app, "DELETE", f"/v1/sandboxes/{a['id']}")[0] == 204
    conductor.plan_warm()
    assert len(_preplugged()) == 2                                 # B is still there: the sets stay
    assert call(app, "DELETE", f"/v1/sandboxes/{b['id']}")[0] == 204
    gone = {r["id"] for r in _preplugged(("warm", "building"))}
    assert conductor.plan_warm()["trimmed"] >= 2
    assert _preplugged(("warm", "building")) == []
    # their VMs and ports went with them (the agent's cleanup)
    agent.drain()
    assert gone <= {c[0] for c in pstack["net"].cleaned}
    assert not any(s in agent.netinfo for s in gone)


def test_the_sets_are_built_again_for_another_cpu(pstack, monkeypatch):
    app, agent, conductor = pstack["app"], pstack["agent"], pstack["conductor"]
    _first_on_network(app)
    conductor.plan_warm()
    old = {r["id"] for r in _wait_preplugged(2)}
    conductor.plan_warm()
    assert {r["id"] for r in _preplugged()} == old
    # [firecracker] cpu_template turned on
    monkeypatch.setattr(agent.engines["fake"], "host_fingerprint", lambda: "fc1.17.0-cpu-0123456789ab")
    agent.report()
    conductor.plan_warm()
    new = {r["id"] for r in _wait_preplugged(2)}
    conductor.plan_warm()
    assert not new & old and {r["id"] for r in _preplugged(("warm", "building"))} == new


def test_turning_the_option_off_removes_the_sets(pstack):
    app, conductor = pstack["app"], pstack["conductor"]
    _first_on_network(app)
    conductor.plan_warm()
    _wait_preplugged(2)
    CONF.set_override("warm_on_networks", False, group="seam")
    conductor.plan_warm()
    assert _preplugged(("warm", "building")) == []
    # and a create there takes the move again
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201 and "preplugged" not in body["sandbox"]["timings"]


def test_a_claim_the_agent_refuses_deletes_the_vm_and_the_create_goes_cold(pstack):
    app, conductor, agent = pstack["app"], pstack["conductor"], pstack["agent"]
    _first_on_network(app)
    conductor.plan_warm()
    made = {r["id"] for r in _wait_preplugged(2)}
    for sid in made:                     # as if their ports had been made for another project: the agent refuses
        agent.netinfo[sid].project_id = "p-other"
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201, body
    sb = body["sandbox"]
    assert sb["timings"]["path"] == "cold" and sb["timings"]["cold_reason"] == "warm_claim_failed"
    assert sb["timings"]["warm_claim_failed"]["error"] == "Conflict"
    assert sb["timings"]["preplugged"] is False                       # taken, but it served nothing
    taken = (made - {r["id"] for r in _preplugged()}).pop()
    assert db.sandbox_get(ADMIN, taken, include_deleted=True)["status"] in ("error", "deleting", "deleted")
    assert not agent.engines["fake"].guests.get(taken) or not agent.engines["fake"].guests[taken].claimed


def test_the_planner_trims_a_set_above_its_count_and_never_builds_on_a_host_without_the_capability(pstack):
    app, conductor, agent = pstack["app"], pstack["conductor"], pstack["agent"]
    _first_on_network(app)
    CONF.set_override("warm_per_network", 3, group="seam")
    conductor.plan_warm()
    _wait_preplugged(3)
    CONF.set_override("warm_per_network", 1, group="seam")
    assert conductor.plan_warm()["trimmed"] >= 2
    assert len(_preplugged(("warm", "building"))) == 1
    # an agent that stops reporting the capability gets no new ones, and loses those it has
    db.host_update(ADMIN, "node1", {"capacity": {**(db.host_get(ADMIN, "node1").get("capacity") or {}),
                                                 "warm_on_networks": False}})
    conductor.plan_warm()
    assert _preplugged(("warm", "building")) == []


# -- the agent's check --------------------------------------------------------------------------------------------
def test_the_agent_hands_a_vm_on_a_projects_network_only_to_that_project_asking_for_it(stack):  # noqa: F811
    agent = stack["agent"]
    agent.netinfo["vm-p"] = NetHandle(netns="n", tap="t", network_id=NET, project_id="p1", groups_asked=("sg-web",))
    agent.netinfo["vm-s"] = NetHandle(netns="n", tap="t", network_id="shared-net")
    ask = {"network_id": NET, "groups": ["sg-web"]}
    agent._hand_over("vm-p", {"project_id": "p1"}, None, ask)                          # its project, asking for it
    agent._hand_over("vm-p", {"project_id": "p1"}, {"network_id": NET, "cidr": "x"}, None)  # moved there for p1
    agent._hand_over("vm-s", {"project_id": "p2"}, None, None)                         # the sandbox network's
    agent._hand_over("vm-none", {"project_id": "p2"}, None, None)                      # no handle, nothing asked
    refused = [
        ("vm-p", {"project_id": "p2"}, None, ask),                                     # another project
        ("vm-p", {"project_id": "p2"}, {"network_id": NET}, None),                     # another project, moved
        ("vm-p", {"project_id": "p1"}, None, None),                                    # an API that did not ask
        ("vm-p", {"project_id": "p1"}, None, {"network_id": NET2, "groups": ["sg-web"]}),   # another network
        ("vm-p", {"project_id": "p1"}, None, {"network_id": NET, "groups": ["sg-x"]}),      # other groups
        ("vm-p", {"project_id": "p1"}, None, {"network_id": NET, "groups": None}),          # the default group
        ("vm-s", {"project_id": "p1"}, None, ask),                                     # not on a project's network
        ("vm-none", {"project_id": "p1"}, None, ask),                                  # no handle (agent restarted)
    ]
    for sid, owner, net, pp in refused:
        with pytest.raises(exception.Conflict) as e:
            agent._hand_over(sid, owner, net, pp)
        assert str(e.value).split("\n", 1)[0] == "Conflict: this warm VM cannot be handed to this claim" or \
            "cannot be handed" in str(e.value).split("\n", 1)[0], (sid, owner, net, pp)
    # refused before its owner process hears of it
    calls = []
    agent.shims.client = lambda sid: type("C", (), {"call": lambda self, op, **kw: calls.append(op)})()
    with pytest.raises(exception.Conflict):
        agent.claim(ADMIN, "vm-p", {"project_id": "p2"}, preplugged=ask)
    assert calls == []


def test_the_rpc_client_sends_preplugged_only_when_given(monkeypatch):
    sent = []
    monkeypatch.setattr(AgentAPI, "_call", lambda self, ctx, host, method, **kw: sent.append(kw) or {})
    api = AgentAPI.__new__(AgentAPI)
    api.claim(ADMIN, "h", "s", {"project_id": "p1"})
    api.claim(ADMIN, "h", "s", {"project_id": "p1"}, preplugged={"network_id": NET, "groups": None})
    assert "preplugged" not in sent[0] and sent[1]["preplugged"] == {"network_id": NET, "groups": None}


def test_the_agent_reports_the_capability_with_networking_only(stack):  # noqa: F811
    agent = stack["agent"]
    agent.report()
    assert (db.host_get(ADMIN, "node1")["capacity"] or {}).get("warm_on_networks") is False   # no network part
    agent.network = PrepNet()
    agent.report()
    assert db.host_get(ADMIN, "node1")["capacity"]["warm_on_networks"] is True
    hoststate.forget_up()
    assert hoststate.preplug_hosts(ADMIN) == ["node1"]


# -- the database -------------------------------------------------------------------------------------------------
def _tpl():
    return db.template_create(ADMIN, {"name": "py", "project_id": "p1", "engine": "firecracker", "local_path": "/x",
                                      "vcpus": 2, "memory_mb": 1024, "disk_gb": 4, "status": "active"})


def _warm(t, sid, project=None, network="shared-net", groups=None, host="h1", status="warm"):
    return db.sandbox_create(ADMIN, {"id": sid, "template_id": t["id"], "engine": "firecracker", "host": host,
                                     "vcpus": 2, "memory_mb": 1024, "disk_gb": 4, "status": status,
                                     "network_id": network, "warm_project_id": project,
                                     "warm_groups": db.groups_key(groups) if project else None,
                                     "decision": {"warm": True, "elastic": None,
                                                  **({"preplugged": {"network_id": network, "project_id": project,
                                                                     "groups": groups}} if project else {})}})


def test_groups_key_tells_none_named_from_an_empty_list_and_ignores_order():
    assert db.groups_key(None) == "default"
    assert db.groups_key([]) != db.groups_key(None)
    assert db.groups_key(["b", "a"]) == db.groups_key(["a", "b"]) != db.groups_key(["a"])
    assert len(db.groups_key(["a" * 36] * 10)) <= 64


def test_the_sandbox_networks_claim_never_takes_a_vm_on_a_projects_network():
    t = _tpl()
    _warm(t, "pp", project="p1", network=NET, groups=["sg-1"])
    owner = {"project_id": "p1", "user_id": "u"}
    assert db.sandbox_claim_warm(ADMIN, t["id"], 2, 1024, owner) is None
    assert db.sandbox_claim_warm(ADMIN, t["id"], 2, 1024, {"project_id": "p2", "user_id": "u"}) is None
    _warm(t, "plain")
    assert db.sandbox_claim_warm(ADMIN, t["id"], 2, 1024, owner)["id"] == "plain"


def test_a_preplugged_claim_takes_only_its_project_network_and_groups():
    t = _tpl()
    _warm(t, "plain")
    _warm(t, "pp", project="p1", network=NET, groups=["sg-1", "sg-2"])
    p1, p2 = {"project_id": "p1", "user_id": "u"}, {"project_id": "p2", "user_id": "u"}
    for owner, ask in ((p2, {"network_id": NET, "groups": ["sg-1", "sg-2"]}),       # another project
                       (p1, {"network_id": NET2, "groups": ["sg-1", "sg-2"]}),      # another network
                       (p1, {"network_id": NET, "groups": ["sg-1"]}),               # other groups
                       (p1, {"network_id": NET, "groups": None}),                   # the default group
                       ({"project_id": None, "user_id": "u"}, {"network_id": NET, "groups": ["sg-1", "sg-2"]})):
        assert db.sandbox_claim_warm(ADMIN, t["id"], 2, 1024, owner, preplugged=ask) is None, (owner, ask)
    got = db.sandbox_claim_warm(ADMIN, t["id"], 2, 1024, {**p1, "decision": {"path": "warm", "preplugged": True}},
                                preplugged={"network_id": NET, "groups": ["sg-2", "sg-1"]}, hosts=["h1"])
    assert got["id"] == "pp" and got["status"] == "claiming" and got["project_id"] == "p1"
    assert got["decision"]["built"]["preplugged"] == {"network_id": NET, "project_id": "p1",
                                                      "groups": ["sg-1", "sg-2"]}
    # given back: warm again, for the same project, network and groups, with what it was built for
    assert db.sandbox_unclaim(ADMIN, "pp")
    row = db.sandbox_get(ADMIN, "pp")
    assert (row["status"], row["project_id"], row["warm_project_id"], row["network_id"]) == ("warm", None, "p1", NET)
    assert row["decision"]["preplugged"]["groups"] == ["sg-1", "sg-2"]
    assert db.sandbox_claim_warm(ADMIN, t["id"], 2, 1024, p1)["id"] == "plain"         # still never the default's


def test_the_counts_keep_the_two_kinds_apart():
    t = _tpl()
    _warm(t, "a")
    _warm(t, "b", project="p1", network=NET, groups=None)
    _warm(t, "c", project="p1", network=NET, groups=None, status="building")
    assert db.warm_counts(ADMIN) == {("h1", t["id"], 2, 1024): 1}
    rows = db.warm_network_rows(ADMIN)
    assert [r["id"] for r in rows] == ["b", "c"]
    assert {db.net_warm_key(r) for r in rows} == {("h1", t["id"], 2, 1024, "p1", NET, "default")}


def _made(sid, project, network, decision, status="running", t=None, claimed_ago_s=10, template_id="t1"):
    return db.sandbox_create(ADMIN, {"id": sid, "template_id": template_id, "engine": "firecracker", "host": "h1",
                                     "vcpus": 2, "memory_mb": 1024, "disk_gb": 4, "status": status,
                                     "project_id": project, "network_id": network, "decision": decision,
                                     "claimed_at": datetime.datetime.utcnow()
                                     - datetime.timedelta(seconds=claimed_ago_s)})


def test_network_demand_needs_a_live_sandbox_and_skips_what_no_such_vm_could_serve():
    since = datetime.datetime.utcnow() - datetime.timedelta(seconds=300)
    g = {"network": {"security_groups": ["sg-1"]}}
    _made("a1", "p1", NET, g)                                                 # live, with groups
    _made("a2", "p2", NET2, {}, status="deleted")                            # ended: no demand
    _made("a3", "p3", "shared-net", {})                                      # the sandbox network
    _made("a4", "p4", NET, {"network": {"port": {"id": "up"}}})              # the owner's own port
    _made("a5", "p5", NET, {"volumes": [{"id": "v"}]})                       # volumes
    _made("a6", "p6", NET, {"snapshot_id": "s"})                             # a snapshot
    _made("a7", "p7", NET, {}, claimed_ago_s=900)                            # long ago
    got = db.network_demand(ADMIN, since, "shared-net")
    assert [(d["project_id"], d["network_id"], d["groups"], d["creates"]) for d in got] == [("p1", NET, ["sg-1"], 1)]
    assert isinstance(got[0]["claimed_at"], str)                             # JSON for a remote seam


def test_network_demand_takes_the_shape_made_most_often_the_latest_among_equals():
    since = datetime.datetime.utcnow() - datetime.timedelta(seconds=300)
    _made("x1", "p1", NET, {}, claimed_ago_s=50, template_id="tA")
    _made("x2", "p1", NET, {}, claimed_ago_s=40, template_id="tB")
    _made("x3", "p1", NET, {}, claimed_ago_s=30, template_id="tB")
    _made("x4", "p1", NET, {}, claimed_ago_s=20, template_id="tA", status="deleted")
    _made("x5", "p1", NET, {}, claimed_ago_s=10, template_id="tC")            # once, most recent
    d = db.network_demand(ADMIN, since, "shared-net")
    assert [(e["template_id"], e["creates"]) for e in d] == [("tA", 5)]       # tA and tB twice: tA the latest


# -- the planner --------------------------------------------------------------------------------------------------
def _host(name, capable=True, disabled=False, engines=("firecracker",)):
    return {"name": name, "disabled": disabled, "engines": list(engines),
            "capacity": {"warm_on_networks": capable}, "last_seen": None}


def _demand(project, network, creates=1, template="t1", groups=None):
    return {"project_id": project, "network_id": network, "template_id": template, "vcpus": 2, "memory_mb": 1024,
            "groups": groups, "creates": creates}


def _view(hosts, demand, network_warm=None):
    tpl = {"id": "t1", "name": "t1", "engine": "firecracker", "status": "active", "vcpus": 2, "memory_mb": 1024,
           "disk_gb": 4, "extra": {"warm": 0}}
    return base.CloudView(hosts=hosts, templates=[tpl], warm={}, network_demand=demand,
                          network_warm=network_warm or {})


def _net(targets):
    return sorted((t.host, t.project_id, t.network_id, t.count) for t in targets if t.network_id)


def test_network_targets_only_with_the_option_and_demand():
    v = _view([_host("h1"), _host("h2")], [_demand("p1", NET)])
    assert base.network_targets(v) == []                                      # the option is off by default
    CONF.set_override("warm_on_networks", True, group="seam")
    assert _net(DefaultSeam().warm_targets(v)) == [("h1", "p1", NET, 1), ("h2", "p1", NET, 1)]   # spread
    assert base.network_targets(_view([_host("h1")], [])) == []
    CONF.set_override("warm_per_network", 0, group="seam")
    assert base.network_targets(v) == []


def test_network_targets_only_on_enabled_up_capable_hosts_holding_the_engine():
    CONF.set_override("warm_on_networks", True, group="seam")
    CONF.set_override("warm_per_network", 4, group="seam")
    old = (datetime.datetime.utcnow() - datetime.timedelta(seconds=3600)).isoformat()
    hosts = [_host("h1", capable=False), _host("h2", disabled=True), {**_host("h3"), "last_seen": old},
             _host("h4", engines=("qemu",)), _host("h5")]
    assert _net(base.network_targets(_view(hosts, [_demand("p1", NET)]))) == [("h5", "p1", NET, 4)]


def test_network_targets_cap_per_set_and_per_host_and_keep_vms_where_they_are():
    CONF.set_override("warm_on_networks", True, group="seam")
    CONF.set_override("warm_per_network", 3, group="seam")
    CONF.set_override("warm_network_max_per_host", 2, group="seam")
    gk = db.groups_key(None)
    v = _view([_host("h1"), _host("h2")], [_demand("p1", NET, creates=5), _demand("p2", NET2, creates=1)],
              network_warm={("h2", "t1", 2, 1024, "p1", NET, gk): 2})
    got = _net(base.network_targets(v))
    per_host = {}
    for h, _, _, n in got:
        per_host[h] = per_host.get(h, 0) + n
    assert all(n <= 2 for n in per_host.values()) and sum(per_host.values()) <= 4
    assert ("h2", "p1", NET, 2) in got                                        # its two stay where they are
    assert sum(n for _, p, _, n in got if p == "p1") == 3 and sum(n for _, p, _, n in got if p == "p2") == 1


def test_network_targets_go_where_the_cpu_is():
    def host(name, busy):
        h = _host(name)
        return {**h, "capacity": {**h["capacity"], "cpu": {"threads": 12, "busy": busy, "sandboxes": 0.0, "waiting": 0.0}}}

    def where(per_set, load, *busy, **kw):
        CONF.set_override("warm_per_network", per_set, group="seam")
        v = _view([host(f"h{i + 1}", b) for i, b in enumerate(busy)], [_demand("p1", NET)], **kw)
        v.load = load
        return {t.host: t.count for t in base.network_targets(v)}
    CONF.set_override("warm_on_networks", True, group="seam")
    assert where(2, {}, 5.0, 1.0, 3.0) == {"h2": 1, "h3": 1}
    assert where(2, {"h2": (6, 6)}, 5.0, 1.0, 3.0) == {"h1": 1, "h3": 1}              # what was started there a moment ago
    assert where(3, {}, 11.9, 1.0, 3.0) == {"h2": 2, "h3": 1}                         # none where it would lack the CPU
    assert where(3, {}, 11.9, 11.9, 11.9) == {"h1": 1, "h2": 1, "h3": 1}
    assert where(2, None, 5.0, 1.0, 3.0) == {"h1": 1, "h2": 1}                        # not by CPU: by name
    gk = db.groups_key(None)                                                          # and none is moved
    assert where(1, {}, 11.9, 1.0, network_warm={("h1", "t1", 2, 1024, "p1", NET, gk): 1}) == {"h1": 1}


def test_a_set_on_a_network_is_never_summed_with_the_sandbox_networks():
    CONF.set_override("min_memory_mb", 2048, group="seam")
    ts = [base.WarmTarget(host="h1", template_id="t1", vcpus=2, memory_mb=1024, count=2),
          base.WarmTarget(host="h1", template_id="t1", vcpus=2, memory_mb=1024, count=1, network_id=NET,
                          project_id="p1")]
    out = base.targets_at_least(ts)
    assert sorted((t.network_id or "", t.count, t.memory_mb) for t in out) == [("", 2, 2048), (NET, 1, 2048)]


def test_the_conductor_holds_the_caps_whatever_the_seam_answers(pstack):
    app, conductor = pstack["app"], pstack["conductor"]
    _first_on_network(app)
    tpl = db.template_list(ADMIN)[0]
    tid, V, M = tpl["id"], tpl["vcpus"], tpl["memory_mb"]
    answer = []
    real = conductor.seam.warm_targets
    conductor.seam.warm_targets = lambda view: [t for t in real(view) if not t.network_id] + answer

    def built():
        rows = _preplugged(("warm", "building"))
        for r in rows:                                        # each pass starts from none
            conductor._delete_warm(ADMIN, r["id"]) if r["status"] == "warm" else None
        pstack["agent"].drain()
        return rows

    # never on the sandbox network, whatever the seam names
    answer[:] = [base.WarmTarget(host="node1", template_id=tid, vcpus=V, memory_mb=M, count=2,
                                 network_id="shared-net", project_id="p1")]
    conductor.plan_warm()
    assert built() == []
    # at most warm_network_max_per_host on a host
    CONF.set_override("warm_network_max_per_host", 1, group="seam")
    answer[:] = [base.WarmTarget(host="node1", template_id=tid, vcpus=V, memory_mb=M, count=9, network_id=NET,
                                 project_id="p1", groups=("sg-web",))]
    conductor.plan_warm()
    pstack["agent"].drain()                                   # every build of this pass has ended
    rows = _preplugged(("warm", "building"))
    assert len(rows) == 1 and rows[0]["network_id"] == NET
    built()
    # at most warm_per_network per set
    CONF.set_override("warm_network_max_per_host", 9, group="seam")
    conductor.plan_warm()
    assert len(wait_built(2)) == 2
    built()
    # at most warm_network_max_per_project for one project, over its networks
    CONF.set_override("warm_network_max_per_project", 3, group="seam")
    answer.append(base.WarmTarget(host="node1", template_id=tid, vcpus=V, memory_mb=M, count=9, network_id=NET2,
                                  project_id="p1", groups=("sg-web",)))
    conductor.plan_warm()
    pstack["agent"].drain()
    assert len(_preplugged(("warm", "building"))) == 3
    built()
    CONF.set_override("warm_network_max_per_project", 9, group="seam")
    answer.pop()
    # only the template's own size, whatever the seam names
    answer[:] = [base.WarmTarget(host="node1", template_id=tid, vcpus=V + 1, memory_mb=M * 2, count=2,
                                 network_id=NET, project_id="p1", groups=("sg-web",))]
    conductor.plan_warm()
    assert built() == []
    answer[:] = [base.WarmTarget(host="node1", template_id=tid, vcpus=V, memory_mb=M, count=2, network_id=NET,
                                 project_id="p1", groups=("sg-web",))]
    # never on a host whose agent does not report warm_on_networks
    db.host_update(ADMIN, "node1", {"capacity": {**(db.host_get(ADMIN, "node1").get("capacity") or {}),
                                                 "warm_on_networks": False}})
    conductor.plan_warm()
    assert built() == []


def wait_built(n, timeout=10):
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        rows = _preplugged(("warm",))
        if len(rows) >= n:
            return rows
        time.sleep(0.01)
    raise AssertionError(f"{n} warm VMs on the network were not built: {_preplugged(('warm', 'building'))}")


# -- the migration ------------------------------------------------------------------------------------------------
def test_the_migration_adds_the_columns_and_swaps_the_index_on_a_database_from_before_it(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = {url}\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db"]
    assert subprocess.run(run + ["sync"], capture_output=True, text=True).returncode == 0
    engine = sa.create_engine(url)
    with engine.begin() as c:                                  # as a 0016 database looks
        c.execute(sa.text("DROP TABLE snapshot_copies"))
        c.execute(sa.text("DROP INDEX sandboxes_warm_host_idx"))
        c.execute(sa.text("DROP INDEX sandboxes_warm_net_idx"))
        c.execute(sa.text("CREATE INDEX sandboxes_warm_idx ON sandboxes (status, template_id, vcpus, memory_mb)"))
        c.execute(sa.text("ALTER TABLE sandboxes DROP COLUMN warm_groups"))
        c.execute(sa.text("ALTER TABLE sandboxes DROP COLUMN warm_project_id"))
        c.execute(sa.text("UPDATE alembic_version SET version_num = '0016_template_builds'"))
    for _ in range(2):
        r = subprocess.run(run + ["sync"], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-2000:]
    insp = sa.inspect(engine)
    assert {"warm_project_id", "warm_groups"} <= {c["name"] for c in insp.get_columns("sandboxes")}
    idx = {i["name"]: i["column_names"] for i in insp.get_indexes("sandboxes")}
    assert idx["sandboxes_warm_net_idx"] == ["status", "template_id", "vcpus", "memory_mb", "warm_project_id",
                                             "network_id", "warm_groups"]
    assert idx["sandboxes_warm_host_idx"] == ["status", "template_id", "vcpus", "memory_mb", "warm_project_id", "host"]
    assert "sandboxes_warm_idx" not in idx and insp.has_table("snapshot_copies")
    # down to 0016 and up again, through Alembic as `db sync` drives it (the CLI has no downgrade)
    import pathlib

    from alembic import command
    from alembic.config import Config

    import sandredu.db as sdb

    cfg = Config()
    cfg.set_main_option("script_location", str(pathlib.Path(sdb.__file__).resolve().parent / "migration"))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0016_template_builds")
    insp = sa.inspect(sa.create_engine(url))
    assert not {"warm_project_id", "warm_groups"} & {c["name"] for c in insp.get_columns("sandboxes")}
    idx = {i["name"]: i["column_names"] for i in insp.get_indexes("sandboxes")}
    assert idx["sandboxes_warm_idx"] == ["status", "template_id", "vcpus", "memory_mb"]
    assert not {"sandboxes_warm_net_idx", "sandboxes_warm_host_idx"} & set(idx) and not insp.has_table("snapshot_copies")
    r = subprocess.run(run + ["sync"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    insp = sa.inspect(sa.create_engine(url))
    assert {"sandboxes_warm_net_idx", "sandboxes_warm_host_idx"} <= {i["name"] for i in insp.get_indexes("sandboxes")}


# -- the cache of the caller's checks ------------------------------------------------------------------------------
def test_the_callers_network_and_group_checks_are_kept_only_with_the_option_and_only_when_found(neutron, monkeypatch):  # noqa: F811,E501
    asked = []
    seen = neutron

    def as_caller(ctx, path, key):
        asked.append(path)
        return seen.get(path)
    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    sg = "0f1e2d3c-4b5a-4968-8776-655443322110"
    seen[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": False}
    seen[f"/v2.0/security-groups/{sg}"] = {"id": sg}
    p1 = context.RequestContext(user_id="u", project_id="p1", roles=["member"])
    p2 = context.RequestContext(user_id="u", project_id="p2", roles=["member"])
    for _ in range(2):
        api_app._check_network(p1, NET)
        api_app._network_request(p1, {"security_groups": [sg]}, NET)
    assert len(asked) == 4                                     # off by default: asked every time
    CONF.set_override("caller_check_cache_s", 60, group="api")
    asked.clear()
    for _ in range(3):
        api_app._check_network(p1, NET)
        api_app._network_request(p1, {"security_groups": [sg]}, NET)
    assert len(asked) == 2                                     # once each, then kept
    with pytest.raises(exception.NotFound):                    # per project: p2 asks Neutron itself, and is refused
        api_app._check_network(p2, NET)
    assert len(asked) == 3
    seen.pop(f"/v2.0/networks/{NET2}", None)
    for _ in range(2):                                         # what Neutron did not find is never kept
        with pytest.raises(exception.NotFound):
            api_app._check_network(p1, NET2)
    assert len(asked) == 5


# -- the review of 2 Dec 2026 ---------------------------------------------------------------------------------------
def test_network_demand_counts_template_sizes_only_and_groups_a_live_sandbox_there_uses():
    since = datetime.datetime.utcnow() - datetime.timedelta(seconds=300)
    sizes = {"t1": (2, 1024)}
    big = {"network": {"security_groups": ["sg-1"]}}
    _made("b1", "p1", NET, big, status="deleted", claimed_ago_s=30)
    db.sandbox_create(ADMIN, {"id": "b2", "template_id": "t1", "engine": "firecracker", "host": "h1", "vcpus": 32,
                              "memory_mb": 131072, "disk_gb": 4, "status": "deleted", "project_id": "p1",
                              "network_id": NET, "decision": big,
                              "claimed_at": datetime.datetime.utcnow() - datetime.timedelta(seconds=20)})
    _made("b3", "p1", NET, big, claimed_ago_s=10)                            # live, the template's size
    got = db.network_demand(ADMIN, since, "shared-net", sizes=sizes)
    assert [(d["vcpus"], d["memory_mb"], d["creates"]) for d in got] == [(2, 1024, 2)]   # the 32-vCPU one left out
    # groups only while a live sandbox there uses them: sg-2, made twice and gone, never gets a set
    for i in range(2):
        _made(f"g{i}", "p2", NET2, {"network": {"security_groups": ["sg-2"]}}, status="deleted", claimed_ago_s=40)
    _made("g9", "p2", NET2, {"network": {"security_groups": ["sg-3"]}}, claimed_ago_s=5)
    got = {d["project_id"]: d for d in db.network_demand(ADMIN, since, "shared-net", sizes=sizes)}
    assert got["p2"]["groups"] == ["sg-3"]
    db.sandbox_update(ADMIN, "g9", {"status": "deleted"})
    assert "p2" not in {d["project_id"] for d in db.network_demand(ADMIN, since, "shared-net", sizes=sizes)}


def test_network_targets_hold_a_per_project_cap_and_the_templates_own_size():
    CONF.set_override("warm_on_networks", True, group="seam")
    CONF.set_override("warm_per_network", 2, group="seam")
    CONF.set_override("warm_network_max_per_host", 9, group="seam")
    CONF.set_override("warm_network_max_per_project", 3, group="seam")
    demand = [_demand("p1", NET, creates=5), _demand("p1", NET2, creates=4), _demand("p2", NET, creates=1),
              {**_demand("p3", NET, creates=9), "vcpus": 32, "memory_mb": 131072}]
    got = _net(base.network_targets(_view([_host("h1"), _host("h2")], demand)))
    by = {}
    for _, p, _, n in got:
        by[p] = by.get(p, 0) + n
    assert by == {"p1": 3, "p2": 2}                                     # p1 capped at 3; p3's size is not t1's


def test_a_vm_built_on_a_projects_network_is_refused_after_its_agent_lost_the_handle(pstack):
    app, conductor, agent = pstack["app"], pstack["conductor"], pstack["agent"]
    _first_on_network(app)
    conductor.plan_warm()
    made = {r["id"] for r in _wait_preplugged(2)}
    for sid in made:                                     # the mark beside each, with what it was built for
        mark = json.loads((agent.shims.workdir(sid) / agent.PREPLUGGED_MARK).read_text())
        assert mark == {"project_id": "p1", "network_id": NET}
    sid = sorted(made)[0]
    del agent.netinfo[sid]                               # as after an agent restart: handles live in memory
    for owner, pp in (({"project_id": "p2"}, None), ({"project_id": "p1"}, None),
                      ({"project_id": "p1"}, {"network_id": NET, "groups": ["sg-web"]})):
        with pytest.raises(exception.Conflict):
            agent._hand_over(sid, owner, None, pp)
    # a sandbox network's warm VM without a handle is claimed as before
    plain = next(r["id"] for r in db.sandbox_list(ADMIN, statuses=["warm"], include_warm=True)
                 if not r.get("warm_project_id"))
    agent.netinfo.pop(plain, None)
    agent._hand_over(plain, {"project_id": "p2"}, None, None)


def test_a_vm_on_a_projects_network_is_never_moved_onto_another(pstack):
    app, conductor, agent = pstack["app"], pstack["conductor"], pstack["agent"]
    _first_on_network(app)
    conductor.plan_warm()
    sid = sorted(r["id"] for r in _wait_preplugged(2))[0]
    with pytest.raises(exception.Conflict, match="only a warm VM on the sandbox network is moved"):
        agent._move(sid, {"network_id": NET2, "project_id": "p2", "request": None})
    assert agent.netinfo[sid].network_id == NET and agent.netinfo[sid].project_id == "p1"


def test_an_admins_answers_are_kept_apart_from_its_projects_members(neutron, monkeypatch):  # noqa: F811
    """Security review of 2 Dec 2026, finding 3: Neutron shows an admin every project's groups, so a member of the
    admin's project must never be answered from what the admin was told. Kept under the admin flag, an admin asks once
    (it was asked on every create: 285 to 405 ms each on a live cloud, 2 Dec 22:22 UTC) and a member asks for itself."""
    asked = []
    sg = "0f1e2d3c-4b5a-4968-8776-655443322110"
    neutron[f"/v2.0/security-groups/{sg}"] = {"id": sg}
    hidden = set()                                 # what Neutron hides from members (another project's group)

    def as_caller(ctx, path, key):
        asked.append((ctx.is_admin, path))
        return None if (path in hidden and not ctx.is_admin) else neutron.get(path)
    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    CONF.set_override("caller_check_cache_s", 60, group="api")
    admin = context.RequestContext(user_id="a", project_id="p1", roles=["admin"], is_admin=True)
    member = context.RequestContext(user_id="m", project_id="p1", roles=["member"])
    hidden.add(f"/v2.0/security-groups/{sg}")
    for _ in range(3):
        assert api_app._network_request(admin, {"security_groups": [sg]}, NET) == (NET, {"security_groups": [sg]})
    assert asked == [(True, f"/v2.0/security-groups/{sg}")]          # the admin asked once, then it was kept
    for _ in range(2):                                                 # POSITIVE CONTROL: the member asks itself
        with pytest.raises(exception.NotFound):
            api_app._network_request(member, {"security_groups": [sg]}, NET)
    assert asked[1:] == [(False, f"/v2.0/security-groups/{sg}")] * 2  # never answered from the admin's answer
    assert all(k[1] is True for k in api_app._CALLER_CHECKS)           # nothing a member was refused was kept


def test_a_set_nobody_wants_loses_its_vms_still_being_built(pstack):
    app, conductor = pstack["app"], pstack["conductor"]
    tid = db.template_list(ADMIN)[0]["id"]
    tpl = db.template_list(ADMIN)[0]
    db.sandbox_create(ADMIN, {"id": "bld-1", "template_id": tid, "engine": "fake", "host": "node1",
                              "vcpus": tpl["vcpus"], "memory_mb": tpl["memory_mb"], "disk_gb": tpl["disk_gb"],
                              "status": "building", "network_id": NET2, "warm_project_id": "p9",
                              "warm_groups": db.groups_key(None), "decision": {"warm": True}})
    conductor.plan_warm()                               # p9 has no live sandbox on NET2: not wanted
    assert db.sandbox_get(ADMIN, "bld-1", include_deleted=True)["status"] in ("deleting", "deleted")


def test_a_sets_pause_holds_on_every_host_and_its_outcomes_have_their_own_method(monkeypatch):
    import threading

    from sandredu.common import rpc
    from sandredu.conductor import rpcapi as crpc
    from sandredu.conductor.manager import ConductorManager

    c = ConductorManager.__new__(ConductorManager)
    c._warm_backoff, c._net_backoff, c._warm_backoff_lock = {}, {}, threading.Lock()
    k1 = ("h1", "t1", 2, 1024, "p1", NET, "default")
    k2 = ("h2", "t1", 2, 1024, "p1", NET, "default")
    c._apply_warm_outcome(k1, failed=True)
    assert list(c._net_backoff) == [k1[1:]] and c._warm_backoff == {}
    assert not c._warm_may_build(k2)                    # the same set on another host: paused too
    c.warm_outcome(None, list(k1), failed=False)         # the four-part method leaves it alone
    assert c._net_backoff
    c.net_warm_outcome(None, list(k1), failed=False)
    assert c._net_backoff == {}
    sent = []
    monkeypatch.setattr(crpc.ConductorAPI, "warm_outcome",
                        lambda self, ctx, server, key, failed: sent.append(("w", key)))
    monkeypatch.setattr(crpc.ConductorAPI, "net_warm_outcome",
                        lambda self, ctx, server, key, failed: sent.append(("n", key)))
    monkeypatch.setattr(crpc.ConductorAPI, "__init__", lambda self, *a, **kw: None)
    monkeypatch.setattr(rpc, "TRANSPORT", object())
    monkeypatch.setattr(db, "lease_holder", lambda ctx, name: "ctl2:1")
    c._leading_plan, c.host = False, "ctl1"             # lease_holder: ctl1:<pid>, not the holder ctl2:1
    c._note_warm_outcome(None, k1, failed=True)
    c._note_warm_outcome(None, ("h1", "t1", 2, 1024), failed=True)
    assert sent == [("n", list(k1)), ("w", ["h1", "t1", 2, 1024])]


def test_the_remote_seam_is_not_sent_the_sets_on_projects_networks(monkeypatch):
    from sandredu.seam import remote

    got = []
    s = remote.RemoteSeam(url="http://seam.invalid", secret="x", start_threads=False)
    monkeypatch.setattr(s, "_call", lambda method, path, body, timeout: got.append(body) or {"targets": []})
    v = _view([_host("h1")], [_demand("p1", NET, groups=["sg-1"])],
              network_warm={("h1", "t1", 2, 1024, "p1", NET, "k"): 1})
    s.warm_targets(v)
    assert got[0]["view"]["network_demand"] == [] and got[0]["view"]["network_warm"] == {}
    assert "p1" not in json.dumps(got[0])

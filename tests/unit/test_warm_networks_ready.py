"""Ports kept ready per (project, network) on a host ([agent] ready_ports; stage 2 of docs/warm-networks.md, section
9): made after a create onto a network of the owner's was answered, taken by the next move or cold create onto that
network for that project that asks for the same groups, deleted with the last sandbox of the project on that network
here and at the agent's start. The network half runs against a fake `sh` and a Neutron that keeps its ports (as the
stage 1 tests, test_warm_networks_attach.py); the agent's half through the test stack (test_warm_networks_claim.py)."""

import threading
import types
import urllib.parse
import uuid

import pytest

from sandredu.conf import CONF
from sandredu.shim.client import ShimError
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_network_integration import NET, _by_name, neutron  # noqa: F401  (fixture reused)
from tests.unit.test_warm_networks_attach import OWN_NET, SBX_NET, SID, SUBNETS, Sh
from tests.unit.test_warm_networks_claim import FakeNet

OTHER_NET = "other-net"
P1, P2 = "p1", "p2"
SID2 = "6b2e1d4f-0a3c-4d8e-9f7b-2c3d4e5f6a71"
SEED = "7c3f2a1b-4d5e-4f60-8a9b-0c1d2e3f4a5b"        # the sandbox whose create leads to a ready port
PRIOR = "9e5f4c3d-6a7b-4c8d-9e0f-2a3b4c5d6e7f"       # an earlier sandbox that named the same groups
SUBNETS_V6 = {"sub-v6": {"cidr": "fd00::/64", "gateway_ip": None, "dns_nameservers": []}}


class Neutron:
    """Neutron with its ports kept: create_port makes one as Neutron would (the project's default group when none is
    named, the groups listed in another order than given, revision 1), find_port answers it as it is now (None once
    deleted), list_ports filters on equality, `adapter.get` lists for the garbage collection, and delete_port_if deletes
    only at the revision given (412, False, otherwise; every time with `refuse_conditional`). `fail`: method ->
    exception; `after_create`: called with each port made; `before_delete`: called with a port's id before each delete
    (a change, or a failure, in between)."""

    def __init__(self):
        self.ports = {}
        self.calls = []
        self.fail = {}
        self.made = 0
        self.after_create = None
        self.before_delete = None
        self.refuse_conditional = False
        self.removed = []
        self.mtus = {SBX_NET: 1442, OWN_NET: 1450, OTHER_NET: 1450}
        self.adapter = types.SimpleNamespace(get=self._get)

    def _call(self, method, *a, **kw):
        self.calls.append((method, a, kw))
        if method in self.fail:
            raise self.fail[method]

    def create_port(self, network_id, project_id, sandbox_id, host, device_owner=None, security_groups=None,
                    name=None):
        self._call("create_port", network_id, project_id, sandbox_id, host, security_groups=security_groups, name=name)
        self.made += 1
        n = self.made
        own = network_id != SBX_NET
        groups = (sorted(security_groups, reverse=True) if security_groups is not None
                  else [f"sg-default-{project_id}"] if project_id else ["sg-sandboxes"])
        pid = f"{n:08x}-0000-4000-8000-{n:012x}"
        self.ports[pid] = {
            "id": pid, "network_id": network_id, "project_id": project_id or "svc", "tenant_id": project_id or "svc",
            "name": name or f"sandredu-{sandbox_id[:8]}", "device_id": sandbox_id,
            "device_owner": device_owner or CONF.neutron.device_owner, "binding:host_id": host,
            "binding:vif_type": "ovs", "admin_state_up": True, "port_security_enabled": True, "revision_number": 1,
            "allowed_address_pairs": [], "security_groups": groups, "mac_address": f"fa:16:3e:00:00:{n:02x}",
            "fixed_ips": [{"subnet_id": "sub-own" if own else "sub-sbx",
                           "ip_address": f"{'203.0.113' if own else '198.51.100'}.{10 + n}"}]}
        if self.after_create is not None:
            self.after_create(dict(self.ports[pid]))
        return dict(self.ports[pid])

    def bind_user_port(self, port_id, sandbox_id, host):
        self._call("bind_user_port", port_id, sandbox_id, host)
        return {"id": port_id, "mac_address": "fa:16:3e:00:01:01", "network_id": OWN_NET, "project_id": P1,
                "security_groups": ["sg-theirs"], "port_security_enabled": True,
                "fixed_ips": [{"subnet_id": "sub-own", "ip_address": "203.0.113.50"}]}

    def release_user_port(self, port_id):
        self._call("release_user_port", port_id)

    def delete_port(self, port_id):
        if self.before_delete is not None:
            self.before_delete(port_id)
        self._call("delete_port", port_id)
        if self.ports.pop(port_id, None) is not None:
            self.removed.append(port_id)

    def delete_port_if(self, port_id, revision):
        if self.before_delete is not None:
            self.before_delete(port_id)
        self._call("delete_port_if", port_id, revision)
        p = self.ports.get(port_id)
        if self.refuse_conditional and revision is not None:
            return False                                    # 412 whatever the revision
        if p is not None and revision is not None and p["revision_number"] != revision:
            return False                                    # 412: changed since that revision
        if self.ports.pop(port_id, None) is not None:
            self.removed.append(port_id)
        return True

    def change(self, port_id, **values):
        """What another client's update does: the values, and a new revision."""
        self.ports[port_id].update(values)
        self.ports[port_id]["revision_number"] += 1

    def find_port(self, port_id):
        self._call("find_port", port_id)
        p = self.ports.get(port_id)
        return dict(p) if p is not None else None

    def list_ports(self, **filters):
        self._call("list_ports", **filters)
        return [dict(p) for p in self.ports.values() if all(str(p.get(k)) == str(v) for k, v in filters.items())]

    def _get(self, url, **kw):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        ports = [dict(p) for p in self.ports.values() if all(str(p.get(k)) == v[0] for k, v in q.items())]
        return types.SimpleNamespace(status_code=200, json=lambda: {"ports": ports})

    def subnet(self, sid):
        return {**SUBNETS, **SUBNETS_V6}[sid]

    def network(self, nid):
        return {"mtu": self.mtus[nid]}

    def port_exists(self, port_id):
        return port_id in self.ports

    def security_group_ids(self):
        return []

    def named(self, *names):
        return [c for c in self.calls if c[0] in names]

    def deleted(self):
        return list(self.removed)


@pytest.fixture
def rnet(monkeypatch):
    import sandredu.agent.network as netmod

    sh = Sh()
    monkeypatch.setattr(netmod, "sh", sh)
    CONF.set_override("sandbox_network_id", SBX_NET, group="neutron")
    CONF.set_override("gateway_check_s", 0, group="agent")
    CONF.set_override("ready_ports", True, group="agent")
    n = Neutron()
    # `live`: the (project, network) pairs with a sandbox on them here, as the agent's _runs_on answers
    out = types.SimpleNamespace(mod=netmod, sh=sh, n=n, flushes=[], live=set())
    monkeypatch.setattr(netmod, "conntrack_flush", lambda ns: out.flushes.append((ns, len(sh.calls))))
    out.alive = lambda project_id, network_id: (project_id, network_id) in out.live

    def manager(pool_size=0):
        mgr = netmod.NetworkManager("h1", neutron=n, pool_size=pool_size)
        mgr.wait_ovn_installed = lambda dev, timeout, **kw: True
        mgr.work.submit = lambda key, fn: fn()             # port work (the ready ports' deletes too) at once
        mgr.ready.spawn = lambda fn: fn()                  # a make at once, not on a thread of its own
        mgr.ready._lost_after = lambda: 0.0
        out.mgr = mgr
        return mgr

    out.manager = manager
    manager()
    yield out
    CONF.clear_override("sandbox_network_id", group="neutron")
    CONF.clear_override("gateway_check_s", group="agent")
    CONF.clear_override("ready_ports", group="agent")


def _clear(rnet):
    rnet.sh.calls.clear()
    rnet.n.calls.clear()
    rnet.flushes.clear()


def _warm(rnet, sid=SID):
    """A warm VM's network as the warm fill makes it: a port of sandredu's on the sandbox network."""
    h = rnet.mgr.prepare(sid, SBX_NET, None)
    _clear(rnet)
    return h


def _seed(rnet, project=P1, network=OWN_NET, groups=("sg-1",), sid=SEED):
    """A sandbox of `project` made on `network` (a cold create asking for `groups`; None: none named) and answered: the
    agent offers its handle, and a ready port is made. Groups named get one only once a later create named them too,
    so an earlier sandbox (PRIOR) named them first, unless the last create there did. Returns (the sandbox's handle,
    the ready port's id)."""
    request = None if groups is None else {"security_groups": list(groups)}
    rnet.live.add((project, network))
    if groups is not None and rnet.mgr.ready._asked.get((project, network)) != tuple(sorted(groups)):
        prior = rnet.mgr.prepare(PRIOR, network, project, request=request)
        assert rnet.mgr.ready_after(prior, rnet.alive) is False            # named once: nothing made yet
    h = rnet.mgr.prepare(sid, network, project, request=request)
    assert rnet.mgr.ready_after(h, rnet.alive) is True
    held = rnet.mgr.ready.held()
    assert list(held) == [(project, network)], held
    _clear(rnet)
    return h, held[(project, network)]


def _norm(calls, subs):
    """The commands with each move's own names (port, interfaces, namespace, addresses) replaced by placeholders."""
    out = []
    for argv, inp in calls:
        text = repr((argv, inp))
        for k in sorted(subs, key=len, reverse=True):
            text = text.replace(k, subs[k])
        out.append(text)
    return out


# -- what a ready port is ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("groups", [("sg-2", "sg-1"), None], ids=["groups-named", "none-named"])
def test_a_ready_port_is_made_after_a_create_in_the_owners_project_bound_here_with_its_groups(rnet, groups):
    """Item 1: in the project, on the network, bound to this host, with the engine's device_owner, the groups Neutron
    reported on the create's port (the project's default group when it named none), and the ready mark as its
    device_id; the create's own port is untouched. Groups named get one once a later create named them too; the name
    is the mark and a whole uuid4 (security review of c836891, Low 5)."""
    request = None if groups is None else {"security_groups": list(groups)}
    rnet.live.add((P1, OWN_NET))
    if groups:
        prior = rnet.mgr.prepare(PRIOR, OWN_NET, P1, request=request)
        _clear(rnet)
        assert rnet.mgr.ready_after(prior, rnet.alive) is False and rnet.n.named("create_port") == []
    h = rnet.mgr.prepare(SEED, OWN_NET, P1, request=request)
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is True
    made = rnet.n.named("create_port")
    expect = ["sg-1", "sg-2"] if groups else ["sg-default-p1"]
    assert len(made) == 1 and made[0][1] == (OWN_NET, P1, rnet.mod.ReadyPorts.READY, "h1")
    name = made[0][2]["name"]
    assert made[0][2]["security_groups"] == expect and name.startswith("sandredu-ready-")
    assert str(uuid.UUID(name[len("sandredu-ready-"):], version=4)) == name[len("sandredu-ready-"):]
    rid = rnet.mgr.ready.held()[(P1, OWN_NET)]
    port = rnet.n.ports[rid]
    assert (port["device_id"], port["device_owner"], port["binding:host_id"], port["project_id"]) == \
        ("sandredu-ready", CONF.neutron.device_owner, "h1", P1)
    assert sorted(port["security_groups"]) == expect and h.groups == tuple(expect)
    assert h.groups_asked == (None if groups is None else ("sg-1", "sg-2"))
    assert rnet.n.ports[h.port_id]["device_id"] == SEED and rnet.sh.calls == []   # the create's port is its own


def test_a_ready_port_neutron_made_with_other_groups_is_not_kept(rnet):
    """Neutron answers the make with groups other than those of the create's port: the port is deleted, never kept."""
    def other_groups(port):
        if port["device_id"] == "sandredu-ready":
            rnet.n.ports[port["id"]]["security_groups"] = ["sg-9"]

    h = rnet.mgr.prepare(SEED, OWN_NET, P1)
    rnet.live.add((P1, OWN_NET))
    rnet.n.after_create = other_groups
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is True
    made = [pid for pid, p in rnet.n.ports.items() if p["device_id"] == "sandredu-ready"]
    assert rnet.mgr.ready.held() == {} and made == [] and len(rnet.n.deleted()) == 1


def test_at_most_one_ready_port_per_project_and_network(rnet):
    """Item 1, one per (project, network): a ready port per groups would add one to the owner's project with every
    create that asks for groups of its own. A create whose groups pass the guard on named groups (the create before it
    named them too) while one waits makes none; another network or project gets its own; once taken, the next answered
    create makes the next one with its groups."""
    _h, rid = _seed(rnet, groups=None)
    for sid in (SID2, PRIOR):                               # the second one passes the guard: sg-2 named twice
        other = rnet.mgr.prepare(sid, OWN_NET, P1, request={"security_groups": ["sg-2"]})
        _clear(rnet)
        assert rnet.mgr.ready_after(other, rnet.alive) is False and rnet.n.named("create_port") == []
    assert rnet.mgr.ready.held() == {(P1, OWN_NET): rid}
    rnet.live.add((P1, OTHER_NET))
    assert rnet.mgr.ready.offer(P1, OTHER_NET, None, ("sg-default-p1",), rnet.alive) is True
    assert set(rnet.mgr.ready.held()) == {(P1, OWN_NET), (P1, OTHER_NET)}
    assert rnet.mgr.ready.take(P1, OWN_NET, None)["id"] == rid
    assert rnet.mgr.ready_after(other, rnet.alive) is True
    assert rnet.n.named("create_port")[-1][2]["security_groups"] == ["sg-2"]


# -- the move takes it ------------------------------------------------------------------------------------------


def test_a_move_takes_the_ready_port_and_moves_onto_it_as_onto_a_new_port(rnet):
    """Items 2 and 5, and the invariant: a moved VM on a ready port gets the same switch, rules and flush as on a new
    port. The take is one look in Neutron instead of the create; every command after it is the new port's, names
    aside."""
    _h, rid = _seed(rnet)
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P1, {"security_groups": ["sg-1"]})
    assert rnet.n.named("create_port") == [] and rnet.n.named("find_port") == [("find_port", (rid,), {})]
    assert h.port_id == rid and h.timings["ready_port"] is True and rnet.mgr.ready.held() == {}
    assert h.groups == ("sg-1",) and h.groups_asked == ("sg-1",) and h.project_id == P1
    took = list(rnet.sh.calls)
    took_flush = list(rnet.flushes)
    took_subs = {h.port_id: "PID", h.ovs_port: "DEV", old.ovs_port: "OLD", old.netns: "NS", h.mac: "MAC",
                 h.ip: "IP", SID: "SID", old.port_id: "OLDPID"}
    # the same move with no ready port: the port made for it
    old2 = _warm(rnet, SID2)
    h2 = rnet.mgr.attach(SID2, old2, OWN_NET, P1, {"security_groups": ["sg-1"]})
    assert len(rnet.n.named("create_port")) == 1 and h2.timings["ready_port"] is False
    made_subs = {h2.port_id: "PID", h2.ovs_port: "DEV", old2.ovs_port: "OLD", old2.netns: "NS", h2.mac: "MAC",
                 h2.ip: "IP", SID2: "SID", old2.port_id: "OLDPID"}
    assert _norm(took, took_subs) == _norm(rnet.sh.calls, made_subs)
    assert [n for _ns, n in took_flush] == [n for _ns, n in rnet.flushes] == [4]     # flushed after the nft
    assert (h.mtu, h.cidr, h.network_id) == (h2.mtu, h2.cidr, h2.network_id)


def test_the_namespace_gets_the_ready_ports_address_and_mac_as_neutron_has_them_now(rnet):
    """Invariant: no stale values from when the port was made. Its owner changed its address meanwhile (and its MAC,
    which only an admin can): the move uses Neutron's answer at the take."""
    _h, rid = _seed(rnet)
    made_ip = rnet.n.ports[rid]["fixed_ips"][0]["ip_address"]
    rnet.n.ports[rid]["fixed_ips"] = [{"subnet_id": "sub-own", "ip_address": "203.0.113.200"}]
    rnet.n.ports[rid]["mac_address"] = "fa:16:3e:00:09:09"
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P1, {"security_groups": ["sg-1"]})
    assert (h.port_id, h.ip, h.mac) == (rid, "203.0.113.200", "fa:16:3e:00:09:09")
    batch = rnet.sh.batches(old.netns)[0]
    assert f"addr add 203.0.113.200/24 dev {h.ovs_port}" in batch and "address fa:16:3e:00:09:09" in batch
    assert "dnat to 169.254.0.2" in rnet.sh.nft(old.netns)[0] and "203.0.113.200" in rnet.sh.nft(old.netns)[0]
    assert made_ip not in repr(rnet.sh.calls)
    add = [a for a, _ in rnet.sh.calls if "add-port" in a][0]
    assert "external_ids:attached-mac=fa:16:3e:00:09:09" in add and f"external_ids:iface-id={rid}" in add


def test_a_create_that_names_no_groups_takes_the_port_made_after_one_that_named_none(rnet):
    """The project's default group: a create that named no groups led to the ready port (made with the group Neutron
    gave that create's port), and the next one that names none gets it, as create_port would have given it."""
    _h, rid = _seed(rnet, groups=None)
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P1, None)
    assert h.port_id == rid and rnet.n.named("create_port") == [] and h.groups == ("sg-default-p1",)


def test_the_groups_match_whatever_their_order(rnet):
    _h, rid = _seed(rnet, groups=("sg-1", "sg-2"))
    old = _warm(rnet)
    assert rnet.mgr.attach(SID, old, OWN_NET, P1, {"security_groups": ["sg-2", "sg-1"]}).port_id == rid


def test_a_cold_create_takes_the_ready_port_too(rnet):
    """The cold path (_prepare) takes it as the move does, and says so in its timings; one asking for other groups
    makes its own."""
    _h, rid = _seed(rnet)
    h = rnet.mgr.prepare(SID2, OWN_NET, P1, request={"security_groups": ["sg-1"]})
    assert h.port_id == rid and rnet.n.named("create_port") == [] and h.timings["ready_port"] is True
    assert h.timings["port_from_pool"] is False and rnet.mgr.ready.held() == {}
    assert f"external_ids:iface-id={rid}" in repr(rnet.sh.calls)
    _seed(rnet, sid="8d4e3b2c-5f6a-4b7c-9d8e-1f2a3b4c5d6e")
    h3 = rnet.mgr.prepare(SID, OWN_NET, P1, request={"security_groups": ["sg-2"]})
    assert len(rnet.n.named("create_port")) == 1 and h3.timings["ready_port"] is False


# -- isolation invariants ----------------------------------------------------------------------------------------


def test_a_ready_port_is_never_made_or_taken_on_the_sandbox_network(rnet):
    sandbox_net = rnet.mgr.prepare(SEED, SBX_NET, P1)
    assert sandbox_net.project_id is None and rnet.mgr.ready_after(sandbox_net, rnet.alive) is False
    rnet.live.add((P1, SBX_NET))
    _clear(rnet)
    assert rnet.mgr.ready.offer(P1, SBX_NET, None, ("sg-sandboxes",), rnet.alive) is False
    assert rnet.mgr.ready.take(P1, SBX_NET, None) is None
    assert rnet.n.calls == [] and rnet.mgr.ready.held() == {}


def test_a_ready_port_is_never_handed_to_another_project(rnet):
    _h, rid = _seed(rnet, groups=None)
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P2, None)
    assert h.port_id != rid and rnet.n.named("create_port")[0][1] == (OWN_NET, P2, SID, "h1")
    assert rnet.n.named("find_port") == [] and rnet.mgr.ready.held() == {(P1, OWN_NET): rid}
    assert rnet.mgr.prepare(SID2, OWN_NET, P2).port_id != rid and rnet.mgr.ready.held() == {(P1, OWN_NET): rid}


@pytest.mark.parametrize("asked", [["sg-2"], ["sg-1", "sg-2"], [], None], ids=["other", "more", "none", "default"])
def test_a_ready_port_is_never_handed_out_with_other_groups(rnet, asked):
    """The exact sorted set: a create that asks for other groups, more, an empty list (no group: drop all) or none
    (the default group) makes its own port with what it asked for, and the ready port waits on."""
    _h, rid = _seed(rnet, groups=("sg-1",))
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P1, None if asked is None else {"security_groups": asked})
    made = rnet.n.named("create_port")
    assert h.port_id != rid and len(made) == 1 and made[0][2]["security_groups"] == asked
    assert rnet.n.named("find_port") == [] and rnet.mgr.ready.held() == {(P1, OWN_NET): rid}
    assert h.timings["ready_port"] is False


def test_a_create_on_the_owners_own_port_never_takes_or_makes_a_ready_port(rnet):
    """port_id at create: the owner's port is bound as in stage 1, the ready port is never looked at or taken (even one
    made after a create that named no groups, as this one names none), and nothing is made after it."""
    _h, rid = _seed(rnet, groups=None)
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P1, {"port": {"id": "up-1"}})
    assert h.port_id == "up-1" and h.user_port and rnet.n.named("bind_user_port")
    assert rnet.n.named("find_port", "create_port") == [] and rnet.mgr.ready.held() == {(P1, OWN_NET): rid}
    rnet.mgr.ready.take(P1, OWN_NET, None)                    # gone now: nothing for the next offer to skip on
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is False and rnet.n.named("create_port") == []
    cold = rnet.mgr.prepare(SID2, OWN_NET, P1, request={"port": {"id": "up-2"}})
    assert cold.user_port and cold.timings["ready_port"] is False
    assert rnet.mgr.ready_after(cold, rnet.alive) is False and rnet.n.named("create_port") == []


@pytest.mark.parametrize("change, deleted", [
    ({}, False),                                                            # gone: deleted out of band
    ({"security_groups": ["sg-9"]}, True),
    ({"binding:host_id": "h2"}, False),
    ({"device_id": "a-server", "device_owner": "compute:nova"}, False),     # its owner took it over
    ({"device_owner": "network:distributed"}, False),
    ({"project_id": P2, "tenant_id": P2}, True),
    ({"network_id": OTHER_NET}, True),
    ({"binding:vif_type": "unbound"}, True),
    ({"admin_state_up": False}, True),
    ({"port_security_enabled": False}, True),
    ({"allowed_address_pairs": [{"ip_address": "0.0.0.0/0"}]}, True),
    ({"fixed_ips": [{"subnet_id": "sub-v6", "ip_address": "fd00::5"}]}, True),
], ids=["gone", "groups", "host", "taken-over", "owner", "project", "network", "unbound", "down", "port-security",
        "address-pairs", "no-ipv4"])
def test_a_ready_port_gone_or_changed_when_taken_is_not_used(rnet, change, deleted):
    """Item 4: the create makes its port as before, with no error, the entry is dropped, and the port goes only when
    it still carries the mark, the engine's device_owner and this host (one taken over by its owner, or bound
    elsewhere, is left alone)."""
    _h, rid = _seed(rnet)
    if change:
        rnet.n.ports[rid].update(change)
    else:
        del rnet.n.ports[rid]
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P1, {"security_groups": ["sg-1"]})
    assert h.port_id != rid and rnet.n.named("create_port")[0][1] == (OWN_NET, P1, SID, "h1")
    assert h.timings["ready_port"] is False and rnet.mgr.ready.held() == {} and len(rnet.flushes) == 1
    assert (rid in rnet.n.deleted()) is deleted
    assert (rid in rnet.n.ports) is (bool(change) and not deleted)


def test_a_ready_port_neutron_cannot_be_asked_about_is_not_used_and_goes_once_it_can(rnet):
    _h, rid = _seed(rnet)
    rnet.n.fail["find_port"] = ConnectionError("Neutron did not answer")
    old = _warm(rnet)
    h = rnet.mgr.attach(SID, old, OWN_NET, P1, {"security_groups": ["sg-1"]})
    assert h.port_id != rid and h.timings["ready_port"] is False and rnet.mgr.ready.held() == {}
    assert rid in rnet.n.ports and rid in rnet.mgr.ready._failed           # its delete waits for an answer
    rnet.n.fail.clear()
    assert rnet.mgr.retry_failed_deletes() == 0                            # not before a minute
    for pid, (first, last) in list(rnet.mgr.ready._failed.items()):
        rnet.mgr.ready._failed[pid] = (first, last - rnet.mgr.ready.RETRY_S - 1)
    assert rnet.mgr.retry_failed_deletes() == 1
    assert rid not in rnet.n.ports and rnet.mgr.ready._failed == {}


def test_one_create_takes_a_ready_port(rnet):
    """Removed from the set under the lock before it is looked at: of two creates at once, one gets it."""
    _h, rid = _seed(rnet)
    start = threading.Barrier(2)
    got = []
    real_find = rnet.n.find_port

    def slow_find(port_id):
        threading.Event().wait(0.05)                     # both takes are under way before either looks
        return real_find(port_id)

    rnet.n.find_port = slow_find

    def take():
        start.wait()
        got.append(rnet.mgr.ready.take(P1, OWN_NET, ("sg-1",)))

    threads = [threading.Thread(target=take) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert sorted(p["id"] if p else "" for p in got) == ["", rid]
    assert rnet.mgr.ready.take(P1, OWN_NET, ("sg-1",)) is None


# -- its end ----------------------------------------------------------------------------------------------------


def test_the_ready_port_goes_with_the_last_sandbox_of_the_project_on_that_network_here(rnet):
    """Item 3: while a sandbox of the project is on the network here the port waits; a sandbox of another project or
    on another network ending changes nothing; the last one's end deletes it (looked at first)."""
    h, rid = _seed(rnet)
    assert rnet.mgr.ready_released(h, rnet.alive) is False and rid in rnet.n.ports       # still one there
    other = types.SimpleNamespace(project_id=P2, network_id=OWN_NET)
    elsewhere = types.SimpleNamespace(project_id=P1, network_id=OTHER_NET)
    rnet.live.clear()
    assert rnet.mgr.ready_released(other, rnet.alive) is False
    assert rnet.mgr.ready_released(elsewhere, rnet.alive) is False and rid in rnet.n.ports
    assert rnet.mgr.ready_released(h, rnet.alive) is True
    assert rid not in rnet.n.ports and rnet.n.named("find_port", "delete_port", "delete_port_if") == [
        ("find_port", (rid,), {}), ("delete_port_if", (rid, 1), {})]           # at the revision it read
    assert rnet.mgr.ready.held() == {}


def test_a_ready_port_made_while_the_last_sandbox_ended_is_deleted_not_kept(rnet):
    """The make runs in the background: the last sandbox may end while Neutron makes the port, and its release finds
    nothing to delete then. The make looks again before it keeps the port, and deletes what it made. With none left
    before it starts, nothing is made."""
    h = rnet.mgr.prepare(SEED, OWN_NET, P1)
    rnet.live.add((P1, OWN_NET))
    rnet.n.after_create = lambda port: rnet.live.clear() if port["device_id"] == "sandredu-ready" else None
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is True
    made = rnet.n.named("create_port")[0]
    rid = [pid for pid, p in rnet.n.ports.items() if p["name"] == made[2]["name"]]
    assert rnet.mgr.ready.held() == {} and rid == [] and len(rnet.n.deleted()) == 1
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is True and rnet.n.named("create_port") == []


def _make_that_failed(rnet, lost_after):
    """A make whose create Neutron committed and answered with an error (or not at all): its port exists, named as
    the make named it. Returns (the sandbox's handle, the port's id)."""
    def made_then_failed(port):
        if port["device_id"] == "sandredu-ready":
            raise TimeoutError("read timed out")

    h = rnet.mgr.prepare(SEED, OWN_NET, P1)
    rnet.live.add((P1, OWN_NET))
    rnet.n.after_create = made_then_failed
    rnet.mgr.ready._lost_after = lambda: lost_after[0]
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is True
    rnet.n.after_create = None
    name = rnet.n.named("create_port")[0][2]["name"]
    lost = [pid for pid, p in rnet.n.ports.items() if p["name"] == name]
    assert len(lost) == 1 and rnet.mgr.ready.held() == {}
    return h, lost[0]


def test_a_failed_make_is_looked_for_until_a_look_succeeds_and_blocks_new_makes_meanwhile(rnet):
    """Security review of c836891, Low 2: a failed make's port may exist (Neutron committed it). It is looked for by
    its name from the report loop once Neutron can no longer commit it, again a minute after a look that failed, and
    deleted once found; no make for that project and network starts meanwhile (each would leave one more such port).
    Once a look found and deleted it, makes start again."""
    lost_after = [0.0]
    rnet.n.fail["list_ports"] = ConnectionError("Neutron did not answer")      # as a look right away would find it
    _h, lost = _make_that_failed(rnet, lost_after)
    rnet.n.fail.clear()
    lost_after[0] = 3600.0
    h2 = rnet.mgr.prepare(SID2, OWN_NET, P1)
    _clear(rnet)
    assert rnet.mgr.ready_after(h2, rnet.alive) is False and rnet.n.named("create_port") == []
    assert rnet.mgr.retry_failed_deletes() == 0 and rnet.n.named("list_ports") == []     # Neutron may still commit
    lost_after[0] = 0.0
    rnet.n.fail["list_ports"] = ConnectionError("Neutron did not answer")
    assert rnet.mgr.retry_failed_deletes() == 1 and lost in rnet.n.ports and rnet.mgr.ready._lost
    assert rnet.mgr.retry_failed_deletes() == 0                                 # the next look a minute later
    rnet.n.fail.clear()
    for rec in rnet.mgr.ready._lost.values():
        rec["last"] -= rnet.mgr.ready.RETRY_S + 1
    assert rnet.mgr.retry_failed_deletes() == 1
    assert lost not in rnet.n.ports and rnet.mgr.ready._lost == {}
    assert rnet.mgr.ready_after(h2, rnet.alive) is True and list(rnet.mgr.ready.held()) == [(P1, OWN_NET)]


def test_a_failed_makes_look_is_given_up_after_an_hour(rnet, caplog):
    """Looked for an hour at most (then the next agent start's purge finds the port: made before that start, used by
    no interface); its project and network get makes again."""
    lost_after = [0.0]
    h, lost = _make_that_failed(rnet, lost_after)
    rnet.n.fail["list_ports"] = ConnectionError("Neutron did not answer")
    for rec in rnet.mgr.ready._lost.values():
        rec["first"] -= rnet.mgr.ready.RETRY_FOR_S + 1
    assert rnet.mgr.retry_failed_deletes() == 0 and rnet.mgr.ready._lost == {} and "giving up looking" in caplog.text
    rnet.n.fail.clear()
    assert rnet.mgr.ready_after(h, rnet.alive) is True and list(rnet.mgr.ready.held()) == [(P1, OWN_NET)]


def test_a_failed_move_on_a_ready_port_deletes_it_as_a_new_port_and_never_gives_it_back(rnet):
    _h, rid = _seed(rnet)
    old = _warm(rnet)
    rnet.sh.fail = lambda a, inp: RuntimeError("nft: Error") if "nft" in a else None
    with pytest.raises(RuntimeError, match="nft"):
        rnet.mgr.attach(SID, old, OWN_NET, P1, {"security_groups": ["sg-1"]})
    assert rid in rnet.n.deleted() and rid not in rnet.n.ports and rnet.mgr.ready.held() == {}


def test_the_ready_ports_code_deletes_only_a_port_with_its_mark_owner_and_host(rnet):
    """A ready port is in its owner's project: one that no longer carries the mark, the engine's device_owner or this
    host is never deleted by the ready ports' code (from a release, a failed take, or the agent's start)."""
    ready = rnet.mod.ReadyPorts.READY
    for change, goes in (({}, True), ({"device_id": "a-server"}, False), ({"device_owner": "compute:nova"}, False),
                         ({"binding:host_id": "h2"}, False)):
        p = rnet.n.create_port(OWN_NET, P1, ready, "h1", security_groups=["sg-1"], name="sandredu-ready-x")
        rnet.n.ports[p["id"]].update(change)
        rnet.mgr.ready.discard(p["id"])
        assert (p["id"] not in rnet.n.ports) is goes, change
        q = rnet.n.create_port(OWN_NET, P1, ready, "h1", security_groups=["sg-1"], name="sandredu-ready-y")
        rnet.n.ports[q["id"]].update(change)
        assert rnet.mgr.ready.purge_listed([dict(rnet.n.ports[q["id"]])], set()) == int(goes), change
        assert (q["id"] not in rnet.n.ports) is goes, change


def test_no_sweep_by_vm_id_or_cleanup_deletes_a_ready_port(rnet):
    """The sweeps of failed moves and the cleanups find a sandbox's ports by its id (device_id) and its interfaces: a
    ready port carries neither, so none of them deletes it, not even those of the sandbox whose create led to it."""
    h, rid = _seed(rnet)
    rnet.mgr._sweep_owner_ports(SEED, OWN_NET, None, keep=h.port_id)
    rnet.mgr._note_move(SEED, OWN_NET, None)
    for rec in rnet.mgr._moves[SEED].values():
        rec[0] -= rnet.mgr._sweep_after() + 1
    rnet.mgr.sweep_moves(SEED, keep=h.port_id)
    rnet.mgr.cleanup(SEED, None)                              # no handle: by its id and its interfaces
    rnet.mgr.cleanup(SID2, None)
    assert h.port_id in rnet.n.deleted()                       # the sandbox's own port went, by its id
    assert rid in rnet.n.ports and rid not in rnet.n.deleted()


def test_the_agents_start_deletes_every_ready_port_of_its_host_and_none_a_sandbox_uses(rnet, monkeypatch):
    """Item 3: the start-up garbage collection hands every port with the mark to the ready ports' code, which deletes
    this host's that no interface here uses; one a sandbox took (it keeps the mark) and uses is kept; another host's
    is not this agent's; other ports go by the rule they always went by."""
    ready = rnet.mod.ReadyPorts.READY
    waiting = rnet.n.create_port(OWN_NET, P1, ready, "h1", security_groups=["sg-1"], name="sandredu-ready-a")["id"]
    taken = rnet.n.create_port(OWN_NET, P1, ready, "h1", security_groups=["sg-1"], name="sandredu-ready-b")["id"]
    theirs = rnet.n.create_port(OWN_NET, P1, ready, "h2", security_groups=["sg-1"], name="sandredu-ready-c")["id"]
    gone = rnet.n.create_port(OWN_NET, P1, "gone-sbx", "h1")["id"]
    live = rnet.n.create_port(OWN_NET, P1, "live-1", "h1")["id"]
    monkeypatch.setattr(rnet.mgr, "ports_in_use", lambda: {taken})
    _clear(rnet)
    out = rnet.mgr.garbage_collect({"live-1"})
    assert sorted(rnet.n.deleted()) == sorted([waiting, gone])
    assert taken in rnet.n.ports and theirs in rnet.n.ports and live in rnet.n.ports
    assert out["ready"] == 1 and out["ports"] == 1


def test_with_the_option_off_nothing_changes(rnet):
    CONF.set_override("ready_ports", False, group="agent")
    # no groups named: the guard on named groups (security review of c836891, Low 4) would hide a make otherwise
    h = rnet.mgr.prepare(SEED, OWN_NET, P1)
    rnet.live.add((P1, OWN_NET))
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is False and rnet.n.calls == [] and rnet.mgr.ready.held() == {}
    assert "ready_port" not in h.timings
    old = _warm(rnet)
    moved = rnet.mgr.attach(SID, old, OWN_NET, P1, None)
    assert "ready_port" not in moved.timings and rnet.n.named("find_port") == []
    assert rnet.n.named("create_port")[0][1] == (OWN_NET, P1, SID, "h1")
    assert rnet.mgr.ready.take(P1, OWN_NET, None) is None


# -- security review of c836891 -------------------------------------------------------------------------------


def _left_by_an_earlier_run(rnet, name="sandredu-ready-0ld", host="h1"):
    """A port with the mark that an earlier run of the agent made, which no run holds now (its set lived in memory)."""
    return rnet.n.create_port(OWN_NET, P1, rnet.mod.ReadyPorts.READY, host, security_groups=["sg-1"], name=name)["id"]


def _restart_with_neutron_down(rnet, in_use=()):
    """The agent starts again while Neutron does not answer its garbage collection's listing. Returns the new manager,
    whose ports_in_use answers `in_use`."""
    mgr = rnet.manager()
    real_get = rnet.n.adapter.get

    def down(url, **kw):
        raise ConnectionError("neutron-server restarting")

    rnet.n.adapter.get = down
    mgr.ports_in_use = lambda: set(in_use)
    mgr.ready.in_use = mgr.ports_in_use
    mgr.garbage_collect(set())
    rnet.n.adapter.get = real_get
    _clear(rnet)
    return mgr


def test_ready_ports_an_earlier_run_left_go_from_the_report_loop_when_the_start_could_not(rnet):
    """Medium 1: the start-up garbage collection's Neutron part failed (neutron-server restarting), so a ready port the
    last run left, which nothing in memory names, stayed; it kept its network from being deleted, held a port of the
    quota and an address. The purge is tried again from the report loop, once a minute, until one pass completes:
    this host's ports with the mark that no interface here uses go. A sandbox that lived on keeps its port."""
    h, rid = _seed(rnet, groups=None)
    mgr = _restart_with_neutron_down(rnet, in_use={h.port_id})
    assert rid in rnet.n.ports and mgr.ready.held() == {}
    assert mgr.retry_failed_deletes() == 1                     # the purge, queued off the report loop
    assert rid not in rnet.n.ports and h.port_id in rnet.n.ports
    assert ("list_ports", (), {"device_id": "sandredu-ready", "device_owner": CONF.neutron.device_owner,
                               "binding:host_id": "h1"}) in rnet.n.calls
    _clear(rnet)
    for _ in range(2):
        mgr.ready._purge_last -= mgr.ready.RETRY_S + 1
        assert mgr.retry_failed_deletes() == 0                 # one pass completed: no more
    assert rnet.n.calls == []


def test_the_retried_purge_waits_for_open_vswitch_and_neutron(rnet):
    """Nothing is deleted while the ports interfaces here use, or Neutron's list, cannot be read; the pass is tried
    again a minute later."""
    rid = _left_by_an_earlier_run(rnet)
    mgr = _restart_with_neutron_down(rnet)

    def ovs_down():
        raise RuntimeError("ovs-vsctl: database connection failed")

    mgr.ready.in_use = ovs_down
    assert mgr.retry_failed_deletes() == 1 and rid in rnet.n.ports
    assert mgr.retry_failed_deletes() == 0                     # a minute later
    mgr.ready.in_use = lambda: set()
    rnet.n.fail["list_ports"] = ConnectionError("Neutron did not answer")
    mgr.ready._purge_last -= mgr.ready.RETRY_S + 1
    assert mgr.retry_failed_deletes() == 1 and rid in rnet.n.ports
    rnet.n.fail.clear()
    mgr.ready._purge_last -= mgr.ready.RETRY_S + 1
    assert mgr.retry_failed_deletes() == 1 and rid not in rnet.n.ports


def test_one_failed_delete_does_not_stop_the_rest_of_the_purge(rnet, monkeypatch):
    """Medium 1: each port of the purge goes on its own; the one whose delete failed goes at the next pass, from the
    report loop, and the garbage collection's own rule still runs after it."""
    first = _left_by_an_earlier_run(rnet, name="sandredu-ready-1")
    second = _left_by_an_earlier_run(rnet, name="sandredu-ready-2")
    gone = rnet.n.create_port(OWN_NET, P1, "gone-sbx", "h1")["id"]
    fails = [first]

    def fail_once(pid):
        if pid in fails:
            fails.remove(pid)
            raise ConnectionError("delete port: 503")

    rnet.n.before_delete = fail_once
    monkeypatch.setattr(rnet.mgr, "ports_in_use", lambda: set())
    out = rnet.mgr.garbage_collect(set())
    assert first in rnet.n.ports and second not in rnet.n.ports and gone not in rnet.n.ports
    assert out["ready"] == 1 and out["ports"] == 1
    assert rnet.mgr.retry_failed_deletes() == 1 and first not in rnet.n.ports


def test_the_report_loops_purge_never_deletes_a_port_this_run_made_or_one_in_use(rnet):
    """Medium 1: only ports an earlier run left: never one this run made while the purge was due (in its set, being
    made, or taken by a create that has not plugged it yet, which no interface names), nor one an interface here uses
    (taken by a sandbox that lives on)."""
    stranded = _left_by_an_earlier_run(rnet, name="sandredu-ready-left")
    used = _left_by_an_earlier_run(rnet, name="sandredu-ready-used")
    mgr = _restart_with_neutron_down(rnet, in_use={used})
    _h, mine = _seed(rnet, groups=None)
    taken = mgr.ready.take(P1, OWN_NET, None)                # taken, not plugged yet: no interface names it
    assert taken["id"] == mine
    assert mgr.retry_failed_deletes() == 1
    assert stranded not in rnet.n.ports and used in rnet.n.ports and mine in rnet.n.ports


def test_no_ready_port_after_a_port_without_port_security(rnet):
    """Low 3: on a network without port security a create that names no groups gets a port that filters nothing. No
    ready port is made after it: kept, it would be handed out unfiltered after the owner turned port security on for
    the network, where a port made then has port security and the project's default group."""
    def no_port_security(port):
        rnet.n.ports[port["id"]].update({"port_security_enabled": False, "security_groups": []})

    rnet.n.after_create = no_port_security
    h = rnet.mgr.prepare(SEED, OWN_NET, P1)
    rnet.live.add((P1, OWN_NET))
    _clear(rnet)
    assert h.groups is None and rnet.mgr.ready_after(h, rnet.alive) is False and rnet.n.named("create_port") == []
    rnet.n.after_create = None                                # the network gives new ports port security now
    h2 = rnet.mgr.prepare(SID2, OWN_NET, P1)
    assert h2.timings["ready_port"] is False and rnet.n.ports[h2.port_id]["port_security_enabled"] is True
    assert rnet.n.ports[h2.port_id]["security_groups"] == ["sg-default-p1"]


def test_a_ready_port_neutron_made_without_port_security_is_not_kept(rnet):
    """Low 3: the network lost its port security between the create and the make: the port made has none, and goes."""
    def no_port_security(port):
        if port["device_id"] == "sandredu-ready":
            rnet.n.ports[port["id"]].update({"port_security_enabled": False})

    h = rnet.mgr.prepare(SEED, OWN_NET, P1)
    rnet.live.add((P1, OWN_NET))
    rnet.n.after_create = no_port_security
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is True
    assert rnet.mgr.ready.held() == {} and len(rnet.n.deleted()) == 1


def test_groups_named_get_a_ready_port_only_once_a_later_create_named_them_too(rnet):
    """Low 4: with redu's group per create no create repeats its groups, and a port waiting with the first one's group
    held it (redu's sweep of the group found it in use) and a port of the quota for nothing. Groups named get a ready
    port only once the create before it on that network here named the same groups; none named, at once. The memory
    goes with the last sandbox of the project there."""
    rnet.live.add((P1, OWN_NET))
    for sid, groups, made in ((SEED, ["sg-a"], False), (SID2, ["sg-b"], False), (PRIOR, ["sg-b"], True)):
        h = rnet.mgr.prepare(sid, OWN_NET, P1, request={"security_groups": groups})
        _clear(rnet)
        assert rnet.mgr.ready_after(h, rnet.alive) is made, groups
        assert bool(rnet.n.named("create_port")) is made, groups
    assert rnet.n.named("create_port")[0][2]["security_groups"] == ["sg-b"]
    rnet.live.clear()
    assert rnet.mgr.ready_released(h, rnet.alive) is True and rnet.mgr.ready.held() == {}
    rnet.live.add((P1, OWN_NET))
    _clear(rnet)
    assert rnet.mgr.ready_after(h, rnet.alive) is False and rnet.n.named("create_port") == []      # a new start
    rnet.live.add((P1, OTHER_NET))
    assert rnet.mgr.ready.offer(P1, OTHER_NET, None, ("sg-default-p1",), rnet.alive) is True


def test_a_ready_ports_delete_is_refused_when_it_changed_after_its_read(rnet):
    """Low 5: a delete is sent at the revision the read just before it saw (If-Match: revision_number), so a port its
    owner changed in between is not deleted with it; the delete waits for the next read, a minute later, and goes only
    if the port still carries the mark, the engine's device_owner and this host."""
    h, rid = _seed(rnet, groups=None)

    def changed_in_between(pid):
        if pid == rid:
            rnet.n.change(pid, name="theirs-now")

    rnet.n.before_delete = changed_in_between
    rnet.live.clear()
    assert rnet.mgr.ready_released(h, rnet.alive) is True
    assert rid in rnet.n.ports and rnet.n.named("delete_port_if") == [("delete_port_if", (rid, 1), {})]
    assert rid in rnet.mgr.ready._failed
    rnet.n.before_delete = None
    for pid, (first, last) in list(rnet.mgr.ready._failed.items()):
        rnet.mgr.ready._failed[pid] = (first, last - rnet.mgr.ready.RETRY_S - 1)
    assert rnet.mgr.retry_failed_deletes() == 1
    assert rid not in rnet.n.ports and rnet.n.named("delete_port_if")[-1] == ("delete_port_if", (rid, 2), {})


def test_the_purge_reads_each_port_again_before_its_delete(rnet, monkeypatch):
    """Low 5: the garbage collection's list may be older than the port: one its owner took over after the list was
    read (a server's port now) is read again before its delete, and left alone."""
    rid = _left_by_an_earlier_run(rnet)
    real_get = rnet.n.adapter.get

    def listed_then_taken_over(url, **kw):
        r = real_get(url, **kw)
        if rid in rnet.n.ports:
            rnet.n.change(rid, device_id="a-server", device_owner="compute:nova")
        return r

    rnet.n.adapter.get = listed_then_taken_over
    monkeypatch.setattr(rnet.mgr, "ports_in_use", lambda: set())
    rnet.mgr.garbage_collect(set())
    assert rid in rnet.n.ports and rnet.n.named("delete_port_if") == []
    assert ("find_port", (rid,), {}) in rnet.n.calls


# -- security review of the fixes (c836891..6d84f62) -----------------------------------------------------------


def _queue_purges(mgr):
    """The port work threads as they are under load: purge passes wait in their queue, other work runs at once.
    Returns the queued passes, oldest first."""
    queued = []
    real_submit = mgr.work.submit
    mgr.work.submit = lambda key, fn: queued.append(fn) if key == "ready-purge" else real_submit(key, fn)
    return queued


def test_no_second_purge_pass_is_queued_while_one_is_pending(rnet):
    """New medium: a pass that waited behind other port work for more than a minute had another queued behind it,
    which then ran after the first completed the purge. Now a pass is queued only once the one before it has run."""
    mgr = _restart_with_neutron_down(rnet)
    queued = _queue_purges(mgr)
    assert mgr.retry_failed_deletes() == 1 and len(queued) == 1
    mgr.ready._purge_last -= mgr.ready.RETRY_S + 1
    assert mgr.retry_failed_deletes() == 0 and len(queued) == 1         # the first still waits: none behind it
    rnet.n.fail["list_ports"] = ConnectionError("Neutron did not answer")
    queued.pop(0)()                                                      # it runs, and does not complete
    rnet.n.fail.clear()
    mgr.ready._purge_last -= mgr.ready.RETRY_S + 1
    assert mgr.retry_failed_deletes() == 1 and len(queued) == 1         # due still: the next one


def test_a_purge_pass_that_runs_after_the_purge_completed_deletes_nothing(rnet):
    """New medium: once a pass completed, the purge is no longer due, the names of the ports this run made are
    forgotten and new ones are not kept; a pass that runs after that (queued before the completion) would take this
    run's ports for an earlier run's, a waiting one, or one a create took and has not plugged yet (no interface names
    it). It now does nothing once the purge is no longer due, not even a listing."""
    mgr = _restart_with_neutron_down(rnet)
    queued = _queue_purges(mgr)
    _h, rid = _seed(rnet, groups=None)                                  # this run's, made while the purge was due
    assert mgr.retry_failed_deletes() == 1
    taken = mgr.ready.take(P1, OWN_NET, None)                           # taken, its interface not made yet
    assert taken["id"] == rid
    queued.pop(0)()                                                      # completes the purge
    assert rid in rnet.n.ports and mgr.ready._purging is False and mgr.ready._mine == set()
    rnet.live.add((P1, OTHER_NET))
    assert mgr.ready.offer(P1, OTHER_NET, None, ("sg-default-p1",), rnet.alive) is True
    waiting = mgr.ready.held()[(P1, OTHER_NET)]                         # made after the completion
    _clear(rnet)
    mgr.ready._purge_now()                                              # a pass queued before the completion
    assert rid in rnet.n.ports and waiting in rnet.n.ports and rnet.n.named("list_ports") == []


def _purge_that_never_completes(rnet, monkeypatch):
    """A port an earlier run left whose every delete fails (its owner made it a trunk's parent, say), the start-up
    purge due because Neutron did not answer the start, a ready port this run made meanwhile, and a clock of the
    test's own. Returns (the manager, the queued passes, the clock)."""
    clock = [1000.0]
    monkeypatch.setattr(rnet.mod.time, "monotonic", lambda: clock[0])
    stuck = _left_by_an_earlier_run(rnet)
    mgr = _restart_with_neutron_down(rnet)
    queued = _queue_purges(mgr)

    def always_fails(pid):
        if pid == stuck:
            raise ConnectionError("delete port: 409 the port is a trunk's parent")

    rnet.n.before_delete = always_fails
    _seed(rnet, groups=None)
    assert mgr.ready._mine                                              # this run's, while the purge is due
    return mgr, queued, clock


def test_the_purge_is_given_up_after_an_hour_with_its_protected_names(rnet, caplog, monkeypatch):
    """New low: a port left by an earlier run that can never be deleted kept the purge due for the agent's life, a
    listing and its attempts every minute, and the names this run made growing by one per make. Given up after an hour
    (logged), the names forgotten with it; no pass is queued after that."""
    mgr, queued, clock = _purge_that_never_completes(rnet, monkeypatch)
    assert mgr.retry_failed_deletes() == 1
    queued.pop(0)()                                                      # the delete fails again
    assert mgr.ready._purging
    clock[0] += 3601                                                    # an hour and a second after the start
    assert mgr.retry_failed_deletes() == 0 and "giving up the purge" in caplog.text
    assert mgr.ready._purging is False and mgr.ready._mine == set() and queued == []
    clock[0] += 61
    assert mgr.retry_failed_deletes() == 0 and queued == []


def test_the_purge_is_never_given_up_under_a_queued_pass(rnet, caplog, monkeypatch):
    """The give-up waits for the pass queued or running to end: given up under it, the names it reads would go while
    it reads them."""
    mgr, queued, clock = _purge_that_never_completes(rnet, monkeypatch)
    assert mgr.retry_failed_deletes() == 1
    clock[0] += 3601
    assert mgr.retry_failed_deletes() == 0 and mgr.ready._purging and mgr.ready._mine
    assert "giving up the purge" not in caplog.text
    queued.pop(0)()
    assert mgr.retry_failed_deletes() == 0 and mgr.ready._purging is False and queued == []


def test_a_neutron_that_refuses_every_conditional_delete_still_gets_ready_ports_deleted(rnet, caplog, monkeypatch):
    """The review's worst case: a Neutron that answers 412 to every conditional delete (production's answers 412 only
    to a stale revision: measured by the coordinating session, 22 Nov 2026 12:57 UTC). After a refusal the port is read
    again; still at the revision the delete was sent at, nothing changed, so it is deleted plainly after that read
    (logged once). Each such delete ends at once: no retry loops on it."""
    monkeypatch.setattr(rnet.mod.ReadyPorts, "_refusal_logged", False, raising=False)
    h, rid = _seed(rnet, groups=None)
    rnet.n.refuse_conditional = True
    rnet.live.clear()
    assert rnet.mgr.ready_released(h, rnet.alive) is True
    assert rid not in rnet.n.ports and rnet.mgr.ready._failed == {}
    assert [c[0] for c in rnet.n.named("find_port", "delete_port_if", "delete_port")] == [
        "find_port", "delete_port_if", "find_port", "delete_port"]
    assert "does not take If-Match on port deletes" in caplog.text
    left = _left_by_an_earlier_run(rnet)
    mgr = _restart_with_neutron_down(rnet)
    rnet.n.refuse_conditional = True
    assert mgr.retry_failed_deletes() == 1 and left not in rnet.n.ports and mgr.ready._purging is False


# -- the agent's half ------------------------------------------------------------------------------------------


class RecordingNet(FakeNet):
    """test_warm_networks_claim's network part, with the handles' project as NetworkManager sets it, and the agent's
    calls into the ready ports recorded: (port id, project, network, whether a sandbox of that project is on that
    network here then, the owner process's state then)."""

    agent = None

    def __init__(self):
        super().__init__()
        self.offered = []
        self.released = []

    def prepare(self, sandbox_id, network_id, project_id, request=None):
        h = super().prepare(sandbox_id, network_id, project_id, request)
        if network_id != "shared-net":
            h.project_id = project_id
        return h

    def attach(self, sandbox_id, old, network_id, project_id, request=None):
        h = super().attach(sandbox_id, old, network_id, project_id, request)
        h.project_id, h.port_id = project_id, f"own-{sandbox_id[:4]}"
        return h

    def _state(self, h):
        sid = next((s for s, x in self.agent.netinfo.items() if x is h), None)
        return self.agent.shims.client(sid).call("status").get("state") if sid else None

    def ready_after(self, h, alive):
        self.offered.append((h.port_id, h.project_id, h.network_id, alive(h.project_id, h.network_id),
                             self._state(h)))
        return True

    def ready_released(self, h, alive):
        self.released.append((h.port_id, h.project_id, h.network_id, alive(h.project_id, h.network_id)))
        return True


@pytest.fixture
def rstack(neutron, stack):  # noqa: F811
    """The stack with networking, as test_warm_networks_claim's: a sandbox network, an agent that moves warm VMs, the
    option on, a template and two warm VMs of it; the network part records the ready ports' calls."""
    CONF.set_override("egress_proxy", False, group="agent")
    CONF.set_override("warm_network_attach", True, group="api")
    CONF.set_override("keep_warm_running", "none", group="agent")
    agent = stack["agent"]
    agent.network = RecordingNet()
    agent.network.agent = agent
    agent.report()
    neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": False}
    neutron[_by_name("web")] = [{"id": "sg-web"}]
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "g", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    assert stack["conductor"].plan_warm()["created"] == 2
    warm = wait_warm(2)
    yield {**stack, "net": agent.network, "warm": warm}
    CONF.clear_override("egress_proxy", group="agent")
    CONF.clear_override("warm_network_attach", group="api")
    CONF.clear_override("keep_warm_running", group="agent")


def _create(app, **body):
    st, r = call(app, "POST", "/v1/sandboxes", {"template": "g", **body})
    assert st == 201, r
    return r["sandbox"]


def test_the_agent_offers_a_moved_creates_port_once_its_claim_answered(rstack):
    """Item 1: after the claim, never before (the owner process holds it as claimed, running, when the offer comes),
    with the moved port and the agent's rule for whether a sandbox of the project is on the network here."""
    sb = _create(rstack["app"], network_id=NET, security_groups=["web"])
    assert sb["timings"]["path"] == "warm"
    assert rstack["net"].offered == [(f"own-{sb['id'][:4]}", "p1", NET, True, "running")]


def test_the_agent_offers_a_cold_creates_port_on_the_owners_network(rstack):
    CONF.set_override("warm_network_attach", False, group="api")
    sb = _create(rstack["app"], network_id=NET)
    assert sb["timings"]["path"] == "cold"
    h = rstack["agent"].netinfo[sb["id"]]
    assert rstack["net"].offered == [(h.port_id, "p1", NET, True, "running")]


def test_no_offer_for_a_claim_that_failed(rstack):
    """The warm VM's claim fails after its move: it is deleted and the create goes cold; only the cold sandbox, whose
    create was answered, is offered."""
    agent = rstack["agent"]
    warm = {w["id"] for w in rstack["warm"]}
    real_client = agent.shims.client

    def client(sid):
        c = real_client(sid)
        if sid in warm and not getattr(c, "spied", False):
            real_call = c.call

            def spy(op, **kw):
                if op == "claim":
                    raise ShimError("internal", "the guest did not answer")
                return real_call(op, **kw)
            c.call, c.spied = spy, True
        return c

    agent.shims.client = client
    sb = _create(rstack["app"], network_id=NET)
    assert sb["timings"]["cold_reason"] == "warm_claim_failed"
    assert [o[0] for o in rstack["net"].offered] == [agent.netinfo[sb["id"]].port_id]


def test_the_last_sandboxs_end_releases_and_paused_or_suspended_ones_still_count(rstack):
    """Item 3, paused and suspended sandboxes: each keeps its namespace, port and owner process (a suspended one only
    loses its VM), so its port keeps the network from being deleted anyway, and the ready port may wait beside it. The
    ready port goes only when the last sandbox of the project on the network here ends."""
    app, agent, net = rstack["app"], rstack["agent"], rstack["net"]
    a = _create(app, network_id=NET)["id"]
    b = _create(app, network_id=NET)["id"]
    app.drain()
    assert call(app, "POST", f"/v1/sandboxes/{a}/action", {"action": "pause"})[0] == 200
    st, r = call(app, "POST", f"/v1/sandboxes/{b}/action", {"action": "suspend"})
    assert st == 200 and r["result"]["state"] == "suspended", r
    assert agent._runs_on("p1", NET) and net.released == []
    assert call(app, "DELETE", f"/v1/sandboxes/{a}")[0] == 204
    assert net.released == [(f"own-{a[:4]}", "p1", NET, True)]          # b, suspended, still counts
    assert call(app, "DELETE", f"/v1/sandboxes/{b}")[0] == 204
    assert net.released[-1] == (f"own-{b[:4]}", "p1", NET, False) and not agent._runs_on("p1", NET)

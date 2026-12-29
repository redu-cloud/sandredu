"""Warm VMs for creates on a network of the owner's ([api] warm_network_attach, docs/warm-networks.md): the API's warm
claim with `network`, the agent's claim that moves the VM (marked as a start), the owner process's `net`, the
agents' capability, the hosts that may get such claims, and the warm sets' demand. The whole control plane runs in
one process (tests/unit/test_api_flow.py) with an agent whose network part is a fake."""

import datetime
import json
import logging
import pathlib
import threading
import uuid

import pytest

from sandredu.agent.network import NetHandle
from sandredu.common import context, exception, hoststate
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.engines import base
from sandredu.shim.core import Shim
from tests.unit.fakes import FakeEngine
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_network_integration import NET, _by_name, _port, neutron  # noqa: F401  (fixture reused)

ADMIN = context.get_admin_context()


class FakeNet:
    """The agent's network part: namespaces and ports as handles, moves recorded. `fail`: what attach raises;
    `gate`: an event attach waits for (a destroy that comes meanwhile)."""

    pool = None
    work = None

    def __init__(self):
        self.made = 0
        self.attached = []
        self.cleaned = []
        self.fail = None
        self.gate = None
        self.entered = threading.Event()
        self.mtu = 1450                        # the owner's network; the sandbox network's is 1442
        self.due = []                          # what moves_due answers
        self.swept = []                        # sweep_moves's calls: (sandbox id, keep)
        self.again = {}                        # what handle_again answers per sandbox (None: cannot be made)
        self.asked_again = []

    def template_netns(self, key):
        return type("Ns", (), {"netns": "sbt-" + key[:10], "close": lambda self: None})()

    def prepare(self, sandbox_id, network_id, project_id, request=None):
        self.made += 1
        return NetHandle(netns=f"sbx-{sandbox_id[:11]}", tap="tap0", ovs_port=f"sb{sandbox_id[:11]}",
                         port_id=f"pool-{self.made}", mac="fa:16:3e:00:00:01", ip=f"198.51.100.{10 + self.made}",
                         network_id=network_id, mtu=1442 if network_id == "shared-net" else self.mtu,
                         recyclable=network_id == "shared-net", user_port=bool((request or {}).get("port")))

    def attach(self, sandbox_id, old, network_id, project_id, request=None):
        self.attached.append((sandbox_id, old.port_id, network_id, project_id, request))
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10)
        if self.fail is not None:
            raise self.fail
        user = (request or {}).get("port", {}).get("id")
        return NetHandle(netns=old.netns, tap=old.tap, ovs_port="sp" + (user or "owner")[:12], port_id=user or "own-1",
                         mac="fa:16:3e:00:00:99", ip="203.0.113.9", network_id=network_id, mtu=self.mtu,
                         user_port=bool(user), cidr="203.0.113.0/24",
                         timings={"attach": True, "port_create_ms": 1.0})

    def cleanup(self, sandbox_id, port_id, recycle_network=None, ovs_port=None, port=None, user_port=False):
        self.cleaned.append((sandbox_id, port_id, user_port))

    def handle_again(self, sandbox_id):
        self.asked_again.append(sandbox_id)
        h = self.again.get(sandbox_id)
        if isinstance(h, Exception):
            raise h
        return h

    def retry_failed_deletes(self):
        return 0

    def moves_due(self):
        return list(self.due)

    def sweep_moves(self, sandbox_id, keep=None):
        self.swept.append((sandbox_id, keep))
        return 1


@pytest.fixture
def wstack(neutron, stack):  # noqa: F811
    """The stack with networking: a sandbox network, an agent that moves warm VMs, the option on, a template and two
    warm VMs of it (each with its handle)."""
    CONF.set_override("egress_proxy", False, group="agent")       # no proxy thread in a namespace that is not there
    CONF.set_override("warm_network_attach", True, group="api")
    CONF.set_override("keep_warm_running", "none", group="agent")
    agent = stack["agent"]
    agent.network = FakeNet()
    agent.report()
    neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": False}
    neutron[_by_name("web")] = [{"id": "sg-web"}]
    neutron["/v2.0/ports/up1"] = _port()
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "g", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    assert stack["conductor"].plan_warm()["created"] == 2
    warm = wait_warm(2)
    assert all(agent.netinfo[w["id"]].network_id == "shared-net" for w in warm)
    yield {**stack, "net": agent.network, "warm": warm}
    CONF.clear_override("egress_proxy", group="agent")
    CONF.clear_override("warm_network_attach", group="api")
    CONF.clear_override("keep_warm_running", group="agent")


def _warm_ids():
    return {r["id"] for r in db.sandbox_list(ADMIN, statuses=["warm"], include_warm=True)}


def _events(app, sid):
    st, r = call(app, "GET", f"/v1/sandboxes/{sid}/events")
    assert st == 200, r
    return r["events"]


def test_a_create_on_the_owners_network_takes_a_warm_vm_and_moves_it(wstack):
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    before = _warm_ids()
    old_ports = {w: agent.netinfo[w].port_id for w in before}
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201, body
    sb = body["sandbox"]
    sid = sb["id"]
    assert sid in before and sb["timings"]["path"] == "warm"
    # the row and the answer have the owner's network, port and address, as after a cold create
    assert (sb["network_id"], sb["port_id"], sb["ip_address"]) == (NET, "own-1", "203.0.113.9")
    row = db.sandbox_get(ADMIN, sid)
    assert (row["network_id"], row["port_id"], row["ip_address"], row["status"]) == (NET, "own-1", "203.0.113.9",
                                                                                     "running")
    assert row["decision"]["network_attach"] is True and row["decision"]["path"] == "warm"
    assert row["decision"]["network"] == {"security_groups": ["sg-web"]}          # forks read it
    assert sb["timings"]["network"] == {"attach": True, "port_create_ms": 1.0}
    # the agent got the network as the API checked it, the owner's project, and the VM's old handle
    assert net.attached == [(sid, old_ports[sid], NET, "p1", {"security_groups": ["sg-web"]})]
    # the handle is the new port's: a delete frees it (the move let the old one go)
    assert agent.netinfo[sid].port_id == "own-1"
    # the guest got the new network's MTU before its claim, and the owner's event log shows the move
    guest = agent.engines["fake"].guests[sid]
    assert guest.files["/sys/class/net/eth0/mtu"] == b"1450"
    kinds = [e["kind"] for e in _events(app, sid)]
    i = kinds.index("sandbox.claim")
    assert kinds[i + 1:i + 3] == ["vm.net_config", "vm.resumed"], kinds
    moved = [e for e in _events(app, sid) if e["kind"] == "vm.net_config"][-1]["data"]
    assert moved == {"interface": "eth0", "network_id": NET, "at": "claim", "cidr": "203.0.113.0/24", "mtu": 1450,
                     "ok": True, "error": None}
    st, _ = call(app, "DELETE", f"/v1/sandboxes/{sid}")
    assert st == 204
    assert net.cleaned == [(sid, "own-1", False)]


def test_the_mtu_goes_to_the_owner_process_only_when_it_changed(wstack):
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    net.mtu = 1442                                   # the owner's network has the sandbox network's MTU
    sent = []
    real_client = agent.shims.client

    def client(sid):
        c = real_client(sid)
        if not getattr(c, "spied", False):              # the client is cached: wrapped once
            real_call = c.call

            def spy(op, **kw):
                if op == "claim":
                    sent.append(kw.get("net"))
                return real_call(op, **kw)
            c.call, c.spied = spy, True
        return c

    agent.shims.client = client
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    assert sent == [{"network_id": NET, "cidr": "203.0.113.0/24"}]       # no mtu key
    moved = [e for e in _events(app, body["sandbox"]["id"]) if e["kind"] == "vm.net_config"][-1]["data"]
    assert moved == {"interface": "eth0", "network_id": NET, "at": "claim", "cidr": "203.0.113.0/24"}
    assert "guest_mtu_ms" not in body["sandbox"]["timings"]["shim"]


def test_the_owners_own_port(wstack):
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "port_id": "up1"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    sid = body["sandbox"]["id"]
    assert net.attached[-1][2:] == (NET, "p1", {"port": {"id": "up1"}})
    assert body["sandbox"]["port_id"] == "up1" and agent.netinfo[sid].user_port is True
    assert db.sandbox_get(ADMIN, sid)["decision"]["network"] == {"port": {"id": "up1"}}
    call(app, "DELETE", f"/v1/sandboxes/{sid}")
    assert net.cleaned == [(sid, "up1", True)]                  # released, never deleted


def test_attach_refused_gives_the_vm_back_and_the_create_goes_cold(wstack):
    """Isolation property 1: the only way back to the warm set, and only with nothing on the host changed."""
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    before = _warm_ids()
    net.fail = exception.AttachRefused(reason="no port on network: 409 OverQuota")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    taken = net.attached[0][0]
    assert taken in before and _warm_ids() == before            # the same VM, warm again
    row = db.sandbox_get(ADMIN, taken)
    assert (row["status"], row["project_id"], row["network_id"]) == ("warm", None, "shared-net")
    # its decision is its own build record again (what the claim kept under "built"), nothing of the claim's: no
    # path, no network (review of 27 Nov, finding 5: with none, the warm plans took it for a stale VM)
    assert row["decision"] == {"warm": True, "reason": "a claim given back", "elastic": None, "image_generation": None,
                               "fingerprint": agent.engines["fake"].host_fingerprint()}
    assert agent.netinfo[taken].network_id == "shared-net" and taken not in [c[0] for c in net.cleaned]
    # its owner process never heard of the claim: still warm and paused, nothing claimed in the guest
    assert agent.shims.client(taken).call("status")["state"] == "warm"
    assert agent.engines["fake"].guests[taken].claimed is None
    assert not [e for e in agent.shims.client(taken).call("events")["events"] if e["kind"] == "sandbox.claim"]
    # the cold create got the network as before
    cold = db.sandbox_get(ADMIN, body["sandbox"]["id"])
    assert cold["decision"]["path"] == "cold" and cold["network_id"] == NET


def test_a_refused_move_whose_claim_grew_the_disk_deletes_the_vm(wstack):
    app, net = wstack["app"], wstack["net"]
    net.fail = exception.AttachRefused(reason="no port")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "disk_gb": 8})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    taken = net.attached[0][0]
    assert db.sandbox_get(ADMIN, taken, include_deleted=True)["status"] in ("deleted", "deleting")


@pytest.mark.parametrize("error", [RuntimeError("ip -batch: Cannot find device"),
                                   exception.Conflict(reason="warm VM has no network handle")])
def test_other_failures_delete_the_vm_and_the_create_goes_cold(wstack, error):
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    net.fail = error
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    taken = net.attached[0][0]
    assert db.sandbox_get(ADMIN, taken, include_deleted=True)["status"] in ("deleted", "deleting")
    assert taken not in _warm_ids()
    # destroyed with the handle it had: the old port, since the move did not finish
    assert (taken, net.attached[0][1], False) in net.cleaned


def test_a_failed_move_onto_the_owners_own_port_is_answered_not_retried_cold(wstack):
    """The owner's port may still be bound to the failed VM, whose cleanup releases it off its path: a cold create
    binding it at once could have it released under the new sandbox."""
    app, net = wstack["app"], wstack["net"]
    net.fail = RuntimeError("nft: Error: Could not process rule")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "port_id": "up1"})
    assert st >= 500, (st, body)
    assert not [r for r in db.sandbox_list(ADMIN) if (r.get("decision") or {}).get("path") == "cold"]   # none made
    taken = net.attached[0][0]
    assert db.sandbox_get(ADMIN, taken, include_deleted=True)["status"] in ("deleted", "deleting")
    net.fail = exception.AttachRefused(reason="no port")         # refused: the agent released it at once
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "port_id": "up1"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body


def test_with_the_option_off_creates_on_other_networks_go_cold(wstack):
    CONF.set_override("warm_network_attach", False, group="api")
    app, net = wstack["app"], wstack["net"]
    before = _warm_ids()
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    assert net.attached == [] and _warm_ids() == before
    assert "network_attach" not in db.sandbox_get(ADMIN, body["sandbox"]["id"])["decision"]


def test_hosts_without_the_capability_get_no_such_claim(wstack):
    app, net = wstack["app"], wstack["net"]
    host = db.host_get(ADMIN, "node1")
    db.host_update(ADMIN, "node1", {"capacity": {**host["capacity"], "network_attach": False}})
    hoststate.forget_up()
    before = _warm_ids()
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    assert net.attached == [] and _warm_ids() == before
    # creates on the sandbox network still take them
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body


def test_volumes_keep_the_cold_path(wstack, monkeypatch):
    app, net = wstack["app"], wstack["net"]
    from sandredu.api import app as api_app

    monkeypatch.setattr(api_app, "_volumes_request", lambda ctx, body: [{"id": "v1", "mount_path": "/data"}])
    monkeypatch.setattr(api_app.API, "_check_volume_slots", lambda self, ctx, template, n: None)
    claims, colds = [], []
    monkeypatch.setattr(db, "sandbox_claim_warm", lambda *a, **kw: claims.append(a) or None)
    wstack["conductor"].create_sandbox = lambda ctx, request: colds.append(request) or (_ for _ in ()).throw(
        exception.NoValidHost(reason="test: cold"))
    st, _ = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "volumes": [{"id": "v1"}]})
    assert st == 503 and claims == [] and net.attached == [] and colds[0]["network_id"] == NET


def test_a_destroy_during_the_move_waits_for_it_then_runs(wstack):
    """Isolation property 7: marked as a start, so the destroy never reads the handle in the middle of a switch, and
    the claim then fails as destroyed (deleted by the API, never given back)."""
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    net.gate = threading.Event()
    out = {}

    def claim():
        try:
            out["r"] = agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1",
                                                                 "request": None})
        except Exception as e:  # noqa: BLE001
            out["e"] = e

    t = threading.Thread(target=claim)
    t.start()
    assert net.entered.wait(5)
    assert agent.destroy(ADMIN, sid, reason="api") == {"destroyed": sid, "deferred": True}
    assert net.cleaned == []                                    # not beside the move
    net.gate.set()
    t.join(10)
    assert isinstance(out.get("e"), exception.SandboxDestroyed), out
    assert net.cleaned == [(sid, "own-1", False)]               # after it, with the new handle


def test_a_destroy_during_a_refused_move_is_not_answered_as_refused(wstack):
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    old_port = agent.netinfo[sid].port_id
    net.gate = threading.Event()
    net.fail = exception.AttachRefused(reason="no port")
    out = {}

    def claim():
        try:
            agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
        except Exception as e:  # noqa: BLE001
            out["e"] = e

    t = threading.Thread(target=claim)
    t.start()
    assert net.entered.wait(5)
    agent.destroy(ADMIN, sid, reason="api")
    net.gate.set()
    t.join(10)
    assert isinstance(out["e"], exception.SandboxDestroyed) and not isinstance(out["e"], exception.AttachRefused)
    assert net.cleaned == [(sid, old_port, False)]


def test_an_owner_process_gone_during_a_refused_move_is_not_answered_as_refused(wstack):
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    net.gate = threading.Event()
    net.fail = exception.AttachRefused(reason="no port")
    out = {}

    def claim():
        try:
            agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
        except Exception as e:  # noqa: BLE001
            out["e"] = e

    t = threading.Thread(target=claim)
    t.start()
    assert net.entered.wait(5)
    agent._cleanup(sid, "owner process gone")                     # the report loop's: deferred to the claim's end
    net.gate.set()
    t.join(10)
    assert not isinstance(out["e"], exception.AttachRefused) and "went during its move" in str(out["e"])
    assert [c[0] for c in net.cleaned] == [sid]


def test_a_warm_vm_without_a_handle_is_refused_not_given_back(wstack):
    """Filled before the agent's last start, its handle is gone: Conflict (the API deletes it), never AttachRefused,
    and nothing is moved."""
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    agent.netinfo.pop(sid)
    with pytest.raises(exception.Conflict, match="no network handle") as ei:
        agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert not isinstance(ei.value, exception.AttachRefused) and net.attached == []
    assert sid not in agent._starting                         # the start's mark is gone again


def _again(sid):
    """The handle NetworkManager.handle_again makes for a warm VM on the sandbox network whose handle was lost."""
    return NetHandle(netns=f"sbx-{sid[:11]}", tap="tap0", ovs_port="sp" + "lost"[:12], port_id="lost-1",
                     mac="fa:16:3e:00:00:77", ip="198.51.100.77", network_id="shared-net", mtu=1442, recyclable=False,
                     cidr="198.51.100.0/24")


def test_a_warm_vm_whose_handle_was_lost_is_moved_with_the_handle_made_again(wstack):
    """redu's speed plan of 4 Dec 2026, S6: filled before the agent's last start, a sandbox network warm VM's handle
    is made again inside the move (Neutron confirms it: test_warm_networks_attach.py), so the create stays warm."""
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    for w in wstack["warm"]:
        agent.netinfo.pop(w["id"])
        net.again[w["id"]] = _again(w["id"])
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    sid = body["sandbox"]["id"]
    assert net.asked_again == [sid] and net.attached == [(sid, "lost-1", NET, "p1", None)]
    assert agent.netinfo[sid].port_id == "own-1" and "handle_again_ms" in body["sandbox"]["timings"]["network"]


def test_a_handle_that_cannot_be_made_again_is_refused_as_before_and_a_preplugged_vm_is_never_asked(wstack):
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    agent.netinfo.pop(sid)
    net.again[sid] = RuntimeError("ovs-vsctl: unix:/run/openvswitch/db.sock: database connection failed")
    with pytest.raises(exception.Conflict, match="no network handle"):
        agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert net.attached == [] and sid not in agent.netinfo
    # built on a project's network (its mark): refused without asking, as before (security review of 2 Dec, finding 2)
    net.again[sid] = _again(sid)
    net.asked_again.clear()
    (agent.shims.workdir(sid) / agent.PREPLUGGED_MARK).write_text(json.dumps({"project_id": "p1", "network_id": NET}))
    with pytest.raises(exception.Conflict, match="no network handle"):
        agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert net.asked_again == [] and net.attached == [] and sid not in agent.netinfo


def test_a_handle_made_again_does_not_move_a_vm_with_an_owner(wstack):
    """The owner process's own check stays after the handle is made again: one owner, once (security review of
    5704c9e)."""
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})         # a plain claim of one warm VM
    assert st == 201, body
    sid = body["sandbox"]["id"]
    agent.netinfo.pop(sid)
    net.again[sid] = _again(sid)
    with pytest.raises(exception.Conflict, match="only a warm VM without an owner is moved"):
        agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert net.attached == [] and agent.netinfo[sid].port_id == "lost-1"     # its delete frees that port


def test_a_handle_made_again_is_kept_when_the_vm_goes_back_to_the_warm_set(wstack):
    """A move refused with nothing changed (AttachRefused) gives the VM back: it keeps the handle made again, so its
    next move or its cleanup has it without asking OVS and Neutron again."""
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    agent.netinfo.pop(sid)
    net.again[sid] = _again(sid)
    net.fail = exception.AttachRefused(reason="no port on the network")
    with pytest.raises(exception.AttachRefused):
        agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert agent.netinfo[sid].port_id == "lost-1" and agent.netinfo[sid].recyclable is False
    net.fail = None
    out = agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert out["port_id"] == "own-1" and net.asked_again == [sid]                # asked once
    assert [a[1] for a in net.attached] == ["lost-1", "lost-1"] and "handle_again_ms" not in out["timings"]


def test_a_claim_after_a_destroy_is_refused_before_anything_moves(wstack):
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    agent.destroy(ADMIN, sid)
    with pytest.raises(exception.SandboxDestroyed):
        agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert net.attached == []


def test_an_old_owner_process_that_ignores_net_is_logged(wstack, caplog):
    app, agent = wstack["app"], wstack["agent"]
    real_client = agent.shims.client

    def client(sid):
        c = real_client(sid)
        real_call = c.call
        c.call = lambda op, **kw: real_call(op, **{k: v for k, v in kw.items() if k != "net"})   # its dispatch
        return c

    agent.shims.client = client
    with caplog.at_level(logging.WARNING):
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    assert "did not write the MTU 1450" in caplog.text


def test_the_report_says_whether_the_host_moves_warm_vms(wstack):
    agent = wstack["agent"]
    assert db.host_get(ADMIN, "node1")["capacity"]["network_attach"] is True
    CONF.set_override("sandbox_network_id", "", group="neutron")
    try:
        agent.report()
        assert db.host_get(ADMIN, "node1")["capacity"]["network_attach"] is False
    finally:
        CONF.set_override("sandbox_network_id", "shared-net", group="neutron")
    agent.network = None
    agent.report()
    assert db.host_get(ADMIN, "node1")["capacity"]["network_attach"] is False


def test_attach_hosts_are_up_enabled_and_capable():
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    old = now - datetime.timedelta(hours=1)
    for name, values in (("a", {"capacity": {"network_attach": True}}),
                         ("b", {"capacity": {"network_attach": False}}),
                         ("c", {"capacity": {}}),                                         # an older agent
                         ("d", {"capacity": {"network_attach": True}}),
                         ("e", {"capacity": {"network_attach": True}})):
        db.host_upsert(ADMIN, name, values)                                              # reported now
    db.host_update(ADMIN, "d", {"last_seen": old})                                       # down
    db.host_update(ADMIN, "e", {"disabled": True})
    assert hoststate.attach_hosts(ADMIN) == ["a"]
    assert sorted(hoststate.up_hosts(ADMIN)) == ["a", "b", "c"]
    db.host_update(ADMIN, "b", {"capacity": {"network_attach": True}})
    assert hoststate.attach_hosts(ADMIN) == ["a"]                # cached for up to 5 s
    hoststate.forget_up()
    assert sorted(hoststate.attach_hosts(ADMIN)) == ["a", "b"]


def test_attach_hosts_are_none_when_the_hosts_cannot_be_read(monkeypatch):
    monkeypatch.setattr(db, "host_list", lambda ctx: (_ for _ in ()).throw(RuntimeError("database gone")))
    assert hoststate.attach_hosts(ADMIN) == [] and hoststate.up_hosts(ADMIN) is None


def test_the_move_has_its_own_bound_and_the_claim_carries_net_only_when_given(monkeypatch):
    """Section 5a: attach_network under [api] warm_network_attach_timeout_s (also on the RPC fallback, a move may
    take OVN's 30 s), the claim under warm_claim_timeout_s with `net` only after a move."""
    from sandredu.agent.rpcapi import AgentAPI

    sent = []
    monkeypatch.setattr(AgentAPI, "_call", lambda self, ctx, host, method, **kw: sent.append((method, kw)) or {})
    api = AgentAPI()
    api.claim(ADMIN, "h1", "sb", owner={})
    api.claim(ADMIN, "h1", "sb", owner={}, net={"network_id": NET, "cidr": "203.0.113.0/24"})
    api.attach_network(ADMIN, "h1", "sb", network={"network_id": NET})
    (m1, c1), (m2, c2), (m3, c3) = sent
    assert (m1, m2, m3) == ("claim", "claim", "attach_network")
    assert "net" not in c1 and c2["net"] == {"network_id": NET, "cidr": "203.0.113.0/24"} and "network" not in c2
    assert c1["timeout"] == CONF.api.warm_claim_timeout_s == 5.0
    assert c3["timeout"] == c3["fallback_timeout"] == CONF.api.warm_network_attach_timeout_s == 35.0
    assert c3["network"] == {"network_id": NET} and c3["sandbox_id"] == "sb"
    from sandredu.agent.datapath import METHODS

    assert "attach_network" in METHODS                           # the signed data path serves it too


def test_demand_counts_creates_on_other_networks_with_the_option_on():
    from sandredu.conductor.manager import ConductorManager

    t = db.template_create(ADMIN, {"name": "py", "project_id": "p1", "engine": "firecracker", "local_path": "/x",
                                   "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "active"})
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    for sid, path, network_id in (("a", "warm", "net-1"), ("b", "cold", "tenant-net"), ("c", "warm", "tenant-net")):
        db.sandbox_create(ADMIN, {"id": sid, "template_id": t["id"], "project_id": "p1", "engine": "firecracker",
                                  "host": "h1", "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "deleted",
                                  "network_id": network_id, "decision": {"path": path},
                                  "claimed_at": now - datetime.timedelta(seconds=10)})
    CONF.set_override("sandbox_network_id", "net-1", group="neutron")
    try:
        assert ConductorManager.recent_creates(None, ADMIN, [t]) == ({t["id"]: 1}, {})
        CONF.set_override("warm_network_attach", True, group="api")
        assert ConductorManager.recent_creates(None, ADMIN, [t]) == ({t["id"]: 2}, {t["id"]: 1})
    finally:
        CONF.clear_override("sandbox_network_id", group="neutron")
        CONF.clear_override("warm_network_attach", group="api")


# -- the owner process ------------------------------------------------------------------------------------------


def _shim(engine, mtu=1442):
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", network=True)
    snap = engine.build_snapshot(tpl, root / "snap")
    sid = str(uuid.uuid4())
    shim = Shim(sid, root / sid[:8], snap, engine, guest_mtu=mtu)
    shim.start(warm=True)
    return shim


def test_the_owner_process_writes_a_new_mtu_before_the_guests_claim():
    engine = FakeEngine()
    shim = _shim(engine)
    guest = engine.guests[shim.sandbox_id]
    order = []
    real_handle = guest.handle
    guest.handle = lambda req: order.append(req["op"]) or real_handle(req)
    r = shim.claim({"project_id": "p1"}, net={"network_id": "own-net", "mtu": 1450})
    assert order.index("write_file") < order.index("claim")
    assert guest.files["/sys/class/net/eth0/mtu"] == b"1450" and shim.guest_mtu == 1450
    assert r["net"] == {"interface": "eth0", "network_id": "own-net", "at": "claim", "mtu": 1450, "ok": True,
                        "error": None}
    assert r["timings"]["guest_mtu_ms"] >= 0 and r["state"] == "running"
    shim.destroy()


def test_a_failed_mtu_write_does_not_fail_the_claim():
    engine = FakeEngine()
    shim = _shim(engine)
    guest = engine.guests[shim.sandbox_id]
    real_handle = guest.handle
    guest.handle = lambda req: ({"id": req["id"], "type": "error", "ok": False, "error": "No such device (os error 19)"}
                                if req["op"] == "write_file" else real_handle(req))
    r = shim.claim({"project_id": "p1"}, net={"network_id": "own-net", "mtu": 1450})
    assert r["state"] == "running" and r["net"]["ok"] is False and "No such device" in r["net"]["error"]
    assert shim.guest_mtu == 1442
    shim.destroy()


def test_without_net_the_claim_is_as_before():
    engine = FakeEngine()
    shim = _shim(engine)
    r = shim.claim({"project_id": "p1"})
    assert "net" not in r and "guest_mtu_ms" not in r["timings"]
    assert [e for e in shim.events() if e["kind"] == "vm.net_config"][-1]["data"].get("at") is None   # the fill's
    shim.destroy()


def test_the_control_socket_passes_net_through():
    from sandredu.shim import server

    seen = {}

    class S:
        def claim(self, owner, **kw):
            seen.update(kw)
            return {}

    server.dispatch(S(), {"op": "claim", "owner": {}, "net": {"network_id": "n"}}, lambda: None)
    assert seen["net"] == {"network_id": "n"}
    server.dispatch(S(), {"op": "claim", "owner": {}}, lambda: None)
    assert seen["net"] is None


def test_the_agents_answer_crosses_rpc_as_json(wstack):
    """oslo.messaging and the data path carry the claim's answer as JSON: a handle object in it would fail there."""
    agent = wstack["agent"]
    sid = wstack["warm"][0]["id"]
    r = agent.attach_network(ADMIN, sid, network={"network_id": NET, "project_id": "p1"})
    assert json.loads(json.dumps(r)) == {"network_id": NET, "port_id": "own-1", "ip_address": "203.0.113.9",
                                         "cidr": "203.0.113.0/24", "mtu": 1450, "mtu_changed": True,
                                         "timings": {"attach": True, "port_create_ms": 1.0}}


# -- section 5a: the move is a call of its own, before the claim -------------------------------------------------


def _record_calls(agent, names):
    """Wrap the agent's methods `names` to record the order they are called in."""
    order = []
    for name in names:
        real = getattr(agent, name)

        def wrapped(*a, _name=name, _real=real, **kw):
            order.append((_name, kw.get("net")))
            return _real(*a, **kw)
        setattr(agent, name, wrapped)
    return order


def test_the_move_is_a_call_of_its_own_before_the_claim(wstack):
    app, agent = wstack["app"], wstack["agent"]
    order = _record_calls(agent, ["attach_network", "claim"])
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    assert order == [("attach_network", None),
                     ("claim", {"network_id": NET, "cidr": "203.0.113.0/24", "mtu": 1450})]
    t = body["sandbox"]["timings"]
    assert t["network_attach_ms"] >= 0 and t["agent_claim_ms"] >= 0 and t["network"]["attach"] is True
    assert "cold_reason" not in t and "warm_claim_failed" not in t


def test_a_move_with_no_answer_in_time_deletes_the_vm_and_goes_cold(wstack):
    """No answer within [api] warm_network_attach_timeout_s: the VM is deleted (its cleanup frees both ports, after
    the move if its agent is still at it), the claim never runs, and the create goes cold."""
    import oslo_messaging as messaging

    app, agent = wstack["app"], wstack["agent"]
    before = _warm_ids()
    order = _record_calls(agent, ["claim"])
    app.agent.attach_network = lambda *a, **kw: (_ for _ in ()).throw(messaging.MessagingTimeout("no reply in 35 s"))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    t = body["sandbox"]["timings"]
    assert t["cold_reason"] == "network_attach_failed" and t["network_attach_failed"]["error"] == "MessagingTimeout"
    gone = before - _warm_ids()
    assert len(gone) == 1
    assert db.sandbox_get(ADMIN, gone.pop(), include_deleted=True)["status"] in ("deleted", "deleting")
    assert order == []                                          # the warm VM was never handed over


@pytest.mark.parametrize("port_id", [False, True], ids=["new-port", "owners-port"])
def test_a_claim_that_fails_after_the_move_deletes_the_vm(wstack, monkeypatch, port_id):
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    monkeypatch.setattr(agent, "claim", lambda *a, **kw: (_ for _ in ()).throw(
        exception.SandreduException("the guest did not answer")))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", **({"port_id": "up1"} if port_id else
                                                                        {"network_id": NET})})
    taken = net.attached[0][0]
    assert db.sandbox_get(ADMIN, taken, include_deleted=True)["status"] in ("deleted", "deleting")
    # its cleanup frees the port it was moved onto: released for the owner's own port, deleted otherwise
    assert (taken, "up1" if port_id else "own-1", port_id) in net.cleaned
    if port_id:
        assert st >= 500, (st, body)                            # answered, not retried cold on that port
    else:
        assert st == 201 and body["sandbox"]["timings"]["cold_reason"] == "warm_claim_failed", body


def test_an_owner_process_from_before_moves_is_not_moved(wstack):
    """It would take neither the deny list's exception at the move nor `net` at the claim, and keep the exception on
    the sandbox network: the agent refuses before anything moves (Conflict: the VM is deleted, the warm planning
    replaces it), and the create goes cold."""
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    real_client = agent.shims.client

    def client(sid):
        c = real_client(sid)
        real_call = c.call

        def call_(op, **kw):
            r = real_call(op, **kw)
            return {k: v for k, v in r.items() if k != "net_at_move"} if op == "status" else r
        c.call = call_
        return c

    agent.shims.client = client
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["cold_reason"] == "network_attach_failed", body
    assert body["sandbox"]["timings"]["network_attach_failed"]["error"] == "Conflict" and net.attached == []


# -- finding 1: the deny list's exception follows the port ------------------------------------------------------


def test_the_deny_lists_exception_follows_the_port_into_the_running_proxy():
    """The owner process's half of finding 1 (the agent's half: NetworkManager.attach's handle carries the new
    subnet, and the claim sends it). Before the VM is resumed, the running proxy spares the owner's subnet and no
    longer the sandbox network's, and an open connection the deny list now covers is closed."""
    from sandredu.shim.egress import EgressProxy

    engine = FakeEngine()
    shim = _shim(engine)
    logged = []
    proxy = EgressProxy("sbx-test", lambda source, kind, data=None, trust="host": logged.append((kind, data)) or
                        {"seq": len(logged)}, lambda data: None,
                        deny_cidrs=["198.51.100.0/24", "203.0.113.0/24"], own_cidrs=["198.51.100.0/24"])
    assert not proxy._platform_denied("198.51.100.9") and proxy._platform_denied("203.0.113.9")

    class Sock:
        shut = False

        def shutdown(self, how):
            self.shut = True

    old_conn, other = Sock(), Sock()
    proxy._conns = {1: {"data": {"dst_ip": "198.51.100.9", "dst_port": 443}, "socks": [old_conn], "cut": False},
                    2: {"data": {"dst_ip": "192.0.2.80", "dst_port": 443}, "socks": [other], "cut": False}}
    shim.egress = proxy
    at_resume = []
    real_resume = engine.resume
    engine.resume = lambda h: (at_resume.append([str(n) for n in proxy.own]), real_resume(h))
    r = shim.claim({"project_id": "p1"}, net={"network_id": "own-net", "cidr": "203.0.113.0/24"})
    assert [str(n) for n in proxy.own] == ["203.0.113.0/24"] and shim.egress_own == ["203.0.113.0/24"]
    assert proxy._platform_denied("198.51.100.9") and not proxy._platform_denied("203.0.113.9")
    assert at_resume == [["203.0.113.0/24"]]                     # updated before the VM ran again
    assert old_conn.shut and not other.shut
    assert r["net"]["egress_own"] == {"open": 2, "closed": 1} and r["net"]["cidr"] == "203.0.113.0/24"
    assert [d["seq"] for k, d in logged if k == "egress.refused" and d["reason"] == "platform"] == [1]
    shim.egress = None
    shim.destroy()


# -- security review of 5704c9e ---------------------------------------------------------------------------------


def _owner_calls(agent, change=None):
    """The agent's calls to owner processes, recorded as (sandbox id, op, args); `change(op, args, result)` may
    replace a result or raise. The clients are cached: each is wrapped once."""
    calls = []
    real_client = agent.shims.client

    def client(sid):
        c = real_client(sid)
        if not getattr(c, "spied", False):
            real_call = c.call

            def spy(op, _sid=sid, **kw):
                calls.append((_sid, op, kw))
                r = real_call(op, **kw)
                return change(op, kw, r) if change else r
            c.call, c.spied = spy, True
        return c

    agent.shims.client = client
    return calls


def _detail(body):
    return body["errors"][0]["detail"]


def test_a_port_create_whose_move_failed_is_answered_without_infrastructure_words(wstack, caplog):
    """Low 1: the sweep after a refused move onto the owner's own port could not be done; the create is answered
    with the error (its VM may still hold the port), in fixed words: no Neutron name, no URL, no port number. What
    Neutron said is in the API's log."""
    from sandredu.agent import network as netmod

    app, net = wstack["app"], wstack["net"]
    down = "Unable to establish connection to http://10.20.30.40:9696/v2.0/ports/up1: Max retries exceeded"
    stub = type("Stub", (), {"_note_move": lambda self, *a: None,
                             "_sweep_owner_ports": lambda self, *a, **kw: (_ for _ in ()).throw(RuntimeError(down))})()
    net.fail = netmod.NetworkManager._refused(stub, "vm-1", NET, "up1", f"no port on network {NET}",
                                              f"ConnectFailure: {down}")
    caplog.set_level(logging.INFO)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "port_id": "up1"})
    assert st == 409, (st, body)
    text = json.dumps(body)
    assert "Neutron" not in text and "http" not in text and "9696" not in text and "10.20.30.40" not in text, text
    assert "could not be checked" in _detail(body)
    assert down in caplog.text                                   # for operators, under the request id


@pytest.mark.parametrize("code, status", [("internal", 500), ("denied", 403)])
@pytest.mark.parametrize("where", ["move", "claim"])
def test_a_port_create_whose_move_or_claim_failed_hides_an_owner_process_internal_error(wstack, monkeypatch, where,
                                                                                       code, status):
    """Low 1, the other errors a create on the owner's own port is answered with: an owner process's internal error
    (from the move, or from the claim after it) names a Python class and its message, which can name the host's
    paths: answered in fixed words (logged whole). Its own words about the request (a rule's denial) are answered as
    they are."""
    from sandredu.shim.client import ShimError

    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    text = ("OSError: [Errno 28] No space left on device: '/var/lib/sandredu/shims/x/scratch.ext4'"
            if code == "internal" else "Denied by rule r1: no claims today")
    if where == "move":
        net.fail = ShimError(code, text)
    else:
        monkeypatch.setattr(agent, "claim", lambda *a, **kw: (_ for _ in ()).throw(ShimError(code, text)))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "port_id": "up1"})
    assert st == status, (st, body)
    if code == "internal":
        assert "/var/lib" not in json.dumps(body) and "owner process failed" in _detail(body)
    else:
        assert _detail(body) == text


def test_the_deny_lists_exception_follows_the_port_at_the_move_itself(wstack):
    """Low 2: right after the switch, inside the move, the owner process gets the new subnet; the claim only repeats
    it. A warm VM the API never claims (it stopped, or the claim failed and the delete did not reach the agent) sits on
    the owner's network with the owner's subnet spared, not the sandbox network's."""
    agent, net = wstack["agent"], wstack["net"]
    sid = wstack["warm"][0]["id"]
    calls = _owner_calls(agent)
    r = agent.attach_network(ADMIN, sid, {"network_id": NET, "project_id": "p1", "request": None})
    assert r["cidr"] == "203.0.113.0/24" and net.attached and agent.netinfo[sid].port_id == "own-1"
    ops = [(op, kw) for s, op, kw in calls if s == sid]
    assert ops == [("status", {}), ("set_egress_own", {"cidrs": ["203.0.113.0/24"]})], ops
    events = agent._shim(sid).call("events", after=0)["events"]
    assert [e["data"]["cidrs"] for e in events if e["kind"] == "egress.own"] == [["203.0.113.0/24"]]


def test_the_owner_process_takes_the_new_subnet_at_the_move_into_its_running_proxy():
    """Low 2, the owner process's half: set_egress_own swaps the proxy's exception under its lock and cuts what the
    deny list now covers, while the VM is warm, and records it; a claimed sandbox's network does not move."""
    from sandredu.shim.core import InvalidState
    from sandredu.shim.egress import EgressProxy

    engine = FakeEngine()
    shim = _shim(engine)
    proxy = EgressProxy("sbx-test", lambda source, kind, data=None, trust="host": {"seq": 1}, lambda data: None,
                        deny_cidrs=["198.51.100.0/24", "203.0.113.0/24"], own_cidrs=["198.51.100.0/24"])

    class Sock:
        shut = False

        def shutdown(self, how):
            self.shut = True

    old_conn = Sock()
    proxy._conns = {1: {"data": {"dst_ip": "198.51.100.9", "dst_port": 443}, "socks": [old_conn], "cut": False}}
    shim.egress = proxy
    r = shim.set_egress_own(["203.0.113.0/24"])
    assert [str(n) for n in proxy.own] == ["203.0.113.0/24"] and shim.egress_own == ["203.0.113.0/24"]
    assert old_conn.shut and r == {"cidrs": ["203.0.113.0/24"], "connections": {"open": 1, "closed": 1}}
    assert shim.state == "warm"
    rec = [e for e in shim.log.read() if e["kind"] == "egress.own"]
    assert rec and rec[-1]["data"] == {"cidrs": ["203.0.113.0/24"], "connections": {"open": 1, "closed": 1}}
    shim.claim({"project_id": "p1"})
    with pytest.raises(InvalidState):
        shim.set_egress_own(["192.0.2.0/24"])
    assert [str(n) for n in proxy.own] == ["203.0.113.0/24"]
    shim.egress = None
    shim.destroy()


def test_a_move_whose_owner_process_does_not_take_the_new_subnet_fails(wstack):
    """The push fails: MoveFailed (fixed words), the handle already the new port's, so that the VM's delete frees it,
    and the create goes cold."""
    from sandredu.shim.client import ShimError

    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]

    def change(op, kw, r):
        if op == "set_egress_own":
            raise ShimError("internal", "RuntimeError: the proxy's thread is gone")
        return r

    _owner_calls(agent, change)
    sid = wstack["warm"][0]["id"]
    with pytest.raises(exception.MoveFailed) as ei:
        agent.attach_network(ADMIN, sid, {"network_id": NET, "project_id": "p1", "request": None})
    first, _, more = str(ei.value).partition("\n")
    assert "egress" in first and "proxy" not in first and "proxy's thread" in more
    assert agent.netinfo[sid].port_id == "own-1"
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["cold_reason"] == "network_attach_failed", body
    assert body["sandbox"]["timings"]["network_attach_failed"]["error"] == "MoveFailed"
    taken = net.attached[-1][0]
    assert db.sandbox_get(ADMIN, taken, include_deleted=True)["status"] in ("deleted", "deleting")
    assert (taken, "own-1", False) in net.cleaned


@pytest.mark.parametrize("state, owner", [("running", {"project_id": "p2"}), ("paused", None), ("warm", {"x": 1})])
def test_a_vm_its_owner_process_does_not_hold_as_warm_and_unowned_is_never_moved(wstack, state, owner):
    """Hardening: one owner, once, held by the agent too, not only by the API's compare-and-set (the owner process
    takes a claim in state running, a cold start's): refused before anything moves, and the create goes cold. The
    refusal's first line names no sandbox: a create on the owner's own port is answered with it, and the VM may be
    another claim's, so its id and state are in the details only (security review of 16150ef)."""
    app, agent, net = wstack["app"], wstack["agent"], wstack["net"]
    _owner_calls(agent, lambda op, kw, r: {**r, "state": state, "owner": owner} if op == "status" else r)
    sid = wstack["warm"][0]["id"]
    with pytest.raises(exception.Conflict, match="only a warm VM without an owner is moved") as ei:
        agent.attach_network(ADMIN, sid, {"network_id": NET, "project_id": "p1", "request": None})
    first, _, more = str(ei.value).partition("\n")
    assert sid not in first and sid in more and state in more
    assert net.attached == []
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET})
    assert st == 201 and body["sandbox"]["timings"]["cold_reason"] == "network_attach_failed", body
    assert net.attached == []
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "port_id": "up1"})
    assert st == 409 and "only a warm VM without an owner is moved" in _detail(body), (st, body)
    assert not any(w["id"] in json.dumps(body) for w in wstack["warm"]), body
    assert net.attached == []


def test_the_report_loop_sweeps_the_networks_of_failed_moves_held_as_a_start(wstack):
    """Low 4: the sweeps that are due run off the report loop; a VM that lives is held as a start meanwhile (no move
    makes a port while they run) and keeps the port it has; a VM that is starting is left to the next report; one
    cleaned up is swept with nothing to keep."""
    import time

    agent, net = wstack["agent"], wstack["net"]
    live, gone = wstack["warm"][0]["id"], wstack["warm"][1]["id"]
    held = []
    real_sweep = net.sweep_moves
    net.sweep_moves = lambda sid, keep=None: (held.append(sid in agent._starting), real_sweep(sid, keep))[1]
    agent._sweep_moves(live)
    assert net.swept == [(live, agent.netinfo[live].port_id)] and held == [True]
    assert live not in agent._starting
    with agent._cleanups_lock:
        agent._starting.add(live)
    agent._sweep_moves(live)                                     # starting: left to the next report
    with agent._cleanups_lock:
        agent._starting.discard(live)
    assert len(net.swept) == 1
    st, _ = call(wstack["app"], "DELETE", f"/v1/sandboxes/{gone}")
    agent._cleanup(gone, "test")
    net.swept.clear()
    agent._sweep_moves(gone)
    assert net.swept == [(gone, None)]
    net.swept.clear()
    net.due = [live]
    agent.report()
    deadline = time.monotonic() + 5
    while not net.swept and time.monotonic() < deadline:
        time.sleep(0.01)
    assert net.swept == [(live, agent.netinfo[live].port_id)]

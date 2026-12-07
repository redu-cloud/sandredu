"""NetworkManager.attach: a warm VM's namespace moved from its port on the sandbox network onto a port of its owner's
network at its claim (docs/warm-networks.md, sections 5 and 7). Run against a fake `sh` and a fake Neutron, as the
other network tests; tests/functional/test_warm_network_attach_netns.py runs the same commands for real."""

import threading
import time
import types

import pytest

from sandredu.common import exception
from sandredu.conf import CONF

SBX_NET = "sbx-net"          # [neutron] sandbox_network_id
OWN_NET = "own-net"          # a network of the owner's
SID = "5a1d0c3e-9f2b-4c7d-8e6a-1b2c3d4e5f60"
SUBNETS = {"sub-sbx": {"cidr": "198.51.100.0/24", "gateway_ip": "198.51.100.1", "dns_nameservers": ["198.51.100.2"]},
           "sub-own": {"cidr": "203.0.113.0/24", "gateway_ip": "203.0.113.1", "dns_nameservers": ["203.0.113.2"]}}


class Neutron:
    """Records every call with its arguments; ports on the sandbox network (MTU 1442) and the owner's (MTU 1450)."""

    def __init__(self):
        self.calls = []
        self.made = 0
        self.fail = {}                   # method name -> exception it raises
        self.got = {}                    # port id -> what find_port answers (None when absent: a 404)
        self.listed = []                 # what list_ports answers
        self.extra = {}                  # attributes every port made or bound on the owner's network also has
        self.mtus = {SBX_NET: 1442, OWN_NET: 1450}

    def _call(self, name, *a, **kw):
        self.calls.append((name, a, kw))
        if name in self.fail:
            raise self.fail[name]

    def create_port(self, *a, **kw):
        self._call("create_port", *a, **kw)
        self.made += 1
        own = a[0] != SBX_NET
        return {"id": f"{self.made:08x}-0000-4000-8000-{self.made:012x}",
                "mac_address": f"fa:16:3e:00:00:{self.made:02x}", "network_id": a[0],
                "fixed_ips": [{"subnet_id": "sub-own" if own else "sub-sbx",
                               "ip_address": f"{'203.0.113' if own else '198.51.100'}.{10 + self.made}"}],
                **(self.extra if own else {})}

    def bind_user_port(self, *a, **kw):
        self._call("bind_user_port", *a, **kw)
        return {"id": a[0], "mac_address": "fa:16:3e:00:01:01", "network_id": OWN_NET,
                "fixed_ips": [{"subnet_id": "sub-own", "ip_address": "203.0.113.50"}], **self.extra}

    def release_user_port(self, port_id):
        self._call("release_user_port", port_id)

    def delete_port(self, port_id):
        self._call("delete_port", port_id)

    def find_port(self, port_id):
        self._call("find_port", port_id)
        return self.got.get(port_id)

    def list_ports(self, **filters):
        self._call("list_ports", **filters)
        return self.listed

    def update_port(self, port_id, values):
        self._call("update_port", port_id, values)
        return {"id": port_id, **values}

    def subnet(self, sid):
        return SUBNETS[sid]

    def network(self, nid):
        return {"mtu": self.mtus[nid]}

    def port_exists(self, port_id):
        return True

    def security_group_ids(self):
        return []

    def named(self, *names):
        return [c for c in self.calls if c[0] in names]

    def last_id(self):
        """The id of the last port create_port made."""
        return f"{self.made:08x}-0000-4000-8000-{self.made:012x}"


class Sh:
    """`sh` for the network module: records (argv, input); `fail(argv, input)` may return an error to raise."""

    def __init__(self):
        self.calls = []
        self.fail = None

    def __call__(self, *a, check=True, input=None):
        self.calls.append((a, input))
        e = self.fail(a, input) if self.fail else None
        if e is not None and check:
            raise e
        return ""

    def batches(self, ns):
        return [inp for a, inp in self.calls if a[:4] == ("ip", "-n", ns, "-batch")]

    def nft(self, ns):
        return [inp for a, inp in self.calls if a[:6] == ("ip", "netns", "exec", ns, "nft", "-f")]


@pytest.fixture
def net(monkeypatch):
    import sandredu.agent.network as netmod

    sh = Sh()
    monkeypatch.setattr(netmod, "sh", sh)
    CONF.set_override("sandbox_network_id", SBX_NET, group="neutron")
    CONF.set_override("gateway_check_s", 0, group="agent")
    n = Neutron()
    out = types.SimpleNamespace(mod=netmod, sh=sh, n=n, waits=[], queued=[], flushes=[], flush_error=None)

    def flush(ns):
        # the namespace, and how many commands had run by then
        out.flushes.append((ns, len(sh.calls)))
        if out.flush_error is not None:
            raise out.flush_error

    monkeypatch.setattr(netmod, "conntrack_flush", flush)

    def manager(pool_size=0):
        mgr = netmod.NetworkManager("h1", neutron=n, pool_size=pool_size)
        mgr.wait_ovn_installed = lambda dev, timeout, **kw: out.waits.append(dev) or True
        if mgr.pool is not None:
            mgr.pool.fill_async = lambda network_id: None        # no refill thread making ports meanwhile
        # port work runs at once, and what was queued is recorded (the rollbacks must not queue)
        mgr.work.submit = lambda key, fn: (out.queued.append(key), fn())
        out.mgr = mgr
        return mgr

    out.manager = manager
    manager()
    yield out
    CONF.clear_override("sandbox_network_id", group="neutron")
    CONF.clear_override("gateway_check_s", group="agent")


def _warm(net, sid=SID):
    """A warm VM's network as the warm fill makes it: a port of sandredu's on the sandbox network."""
    h = net.mgr.prepare(sid, SBX_NET, None)
    net.sh.calls.clear()
    net.n.calls.clear()
    net.waits.clear()
    net.queued.clear()
    return h


def test_the_move_runs_its_commands_in_order(net):
    old = _warm(net)
    ns = old.netns
    h = net.mgr.attach(SID, old, OWN_NET, "p1", {"security_groups": ["sg-1"]})
    pid = h.port_id
    dev = net.mgr.park_name(pid)
    # 1. the port, in the owner's project with the groups the API checked, bound to this host
    assert net.n.calls[0] == ("create_port", (OWN_NET, "p1", SID, "h1"), {"security_groups": ["sg-1"]})
    vs, br = CONF.agent.ovs_vsctl, CONF.agent.ovs_bridge
    argv = [a for a, _ in net.sh.calls]
    # 2. its interface, named after the port, labelled for OVN and for sandredu, moved into the namespace; OVN's wait
    assert argv[0] == (vs, "--", "--if-exists", "del-port", br, dev, "--", "--may-exist", "add-port", br, dev, "--",
                       "set", "Interface", dev, "type=internal", f"external_ids:iface-id={pid}",
                       f"external_ids:attached-mac={h.mac}", "external_ids:iface-status=active",
                       f"external_ids:vm-uuid={SID}", "external_ids:sandredu=1")
    assert argv[1] == ("ip", "link", "set", dev, "netns", ns) and net.waits == [dev]
    # 3. one ip batch, then one nft transaction replacing the four tables, then the conntrack flush
    assert argv[2] == ("ip", "-n", ns, "-batch", "-") and argv[3] == ("ip", "netns", "exec", ns, "nft", "-f", "-")
    assert net.flushes == [(ns, 4)] and h.timings["conntrack_flushed"] is True
    assert net.sh.batches(ns) == ["\n".join([
        f"link set {old.ovs_port} down", f"addr flush dev {old.ovs_port}",
        f"link set {dev} address {h.mac}", f"link set {dev} mtu 1450 up", f"addr add {h.ip}/24 dev {dev}",
        f"route replace default via 203.0.113.1 dev {dev}", "link set tap0 mtu 1450"]) + "\n"]
    assert net.sh.nft(ns) == ["\n".join(net.mod.REPLACE_TABLES + net.mod.nft_rules(dev, h.ip, "203.0.113.2")) + "\n"]
    # 4. the old interface removed (no pool here), then its port deleted
    assert argv[4:] == [(vs, "--if-exists", "del-port", br, old.ovs_port), ("ip", "-n", ns, "link", "del", old.ovs_port)]
    assert net.n.calls[1:] == [("delete_port", (old.port_id,), {})]
    assert (h.netns, h.tap, h.ovs_port, h.network_id, h.mtu, h.recyclable, h.user_port, h.port) == \
        (ns, "tap0", dev, OWN_NET, 1450, False, False, None)
    # the new port's subnet, which the deny list spares from now on (finding 1); the old handle's was the sandbox's
    assert (old.cidr, h.cidr) == ("198.51.100.0/24", "203.0.113.0/24")
    assert h.timings["attach"] is True and h.timings["ovn_installed"] is True and h.timings["mtu_changed"] is True


def test_tap0s_mtu_is_set_only_when_it_changes(net):
    net.n.mtus[OWN_NET] = 1442
    old = _warm(net)
    h = net.mgr.attach(SID, old, OWN_NET, "p1")
    batch = net.sh.batches(old.netns)[0].splitlines()
    assert not [c for c in batch if c.startswith("link set tap0")] and h.timings["mtu_changed"] is False


def test_the_rules_are_those_plug_writes_for_the_new_port(net):
    """One function makes both (nft_rules): what the move writes after the table deletes is what a cold create's
    _plug writes for the same port, the interface's name aside."""
    for conf in ({}, {"egress_non_tcp": "all"}, {"egress_proxy": False}):
        for k, v in conf.items():
            CONF.set_override(k, v, group="agent")
        try:
            old = _warm(net)
            h = net.mgr.attach(SID, old, OWN_NET, "p1")
            moved = net.sh.nft(old.netns)[0]
            port = {"id": h.port_id, "mac_address": h.mac,
                    "fixed_ips": [{"subnet_id": "sub-own", "ip_address": h.ip}]}
            ref_ns, ref_dev = net.mgr.names("cold-1")
            net.mgr._plug("cold-1", OWN_NET, ref_ns, ref_dev, port, False, False, False, time.perf_counter())
            plugged = net.sh.nft(ref_ns)[0]
            prefix = "\n".join(net.mod.REPLACE_TABLES) + "\n"
            assert moved.startswith(prefix)
            assert moved[len(prefix):].replace(h.ovs_port, "DEV") == plugged.replace(ref_dev, "DEV"), conf
            if conf.get("egress_non_tcp") == "all" or conf.get("egress_proxy") is False:
                # no filter table in the rules: the move still deletes the one a warm fill under another
                # configuration would have made
                assert "table inet sandredu_filter {" not in moved and "delete table inet sandredu_filter" in moved
        finally:
            for k in conf:
                CONF.clear_override(k, group="agent")


def test_the_move_replaces_every_table_plug_writes(net):
    """Each table nft_rules writes (the IPv6 drop of ea99e30 among them, in either egress_non_tcp mode) is declared and
    deleted first in the move's transaction, so the move carries all of them as _plug writes them."""
    import re

    for mode in ("dns", "all"):
        CONF.set_override("egress_non_tcp", mode, group="agent")
        try:
            written = {m.group(1) for line in net.mod.nft_rules("sp1", "203.0.113.9", "203.0.113.2")
                       if (m := re.match(r"table (\w+ \w+) \{$", line))}
        finally:
            CONF.clear_override("egress_non_tcp", group="agent")
        assert "ip6 sandredu_v6" in written
        for table in written:
            assert f"table {table}" in net.mod.REPLACE_TABLES and f"delete table {table}" in net.mod.REPLACE_TABLES


@pytest.mark.parametrize("request_", [None, {"security_groups": ["sg-1", "sg-2"]}, {"security_groups": []},
                                      {"port": {"id": "up-1"}}],
                         ids=["default-group", "groups", "no-groups", "owners-port"])
def test_the_port_is_made_as_the_cold_path_makes_it(net, request_):
    """Isolation property 3: the owner's project, the owner's groups or the project's default group, or the owner's
    own port, with the same Neutron calls and arguments as a cold create on that network."""
    def made(sandbox_id):
        return [(name, tuple("SANDBOX" if x == sandbox_id else x for x in a), kw)
                for name, a, kw in net.n.named("create_port", "bind_user_port")]

    net.mgr.prepare("cold-1", OWN_NET, "p1", request=request_)
    cold = made("cold-1")
    old = _warm(net)
    h = net.mgr.attach(SID, old, OWN_NET, "p1", request_)
    assert made(SID) == cold and len(cold) == 1
    assert h.user_port is bool(request_ and request_.get("port"))
    owner_mark = [a for a, _ in net.sh.calls if "add-port" in a and f"external_ids:{net.mod.USER_PORT_MARK}=1" in a]
    assert bool(owner_mark) is h.user_port              # cleanups that find only the interface release it


def test_a_port_neutron_refuses_changes_nothing(net):
    old = _warm(net)
    net.n.fail["create_port"] = RuntimeError("create port: 409 OverQuota")
    with pytest.raises(exception.AttachRefused, match="OverQuota"):
        net.mgr.attach(SID, old, OWN_NET, "p1")
    # nothing on the host; Neutron swept for a port of the owner's naming the VM (there is none)
    assert net.sh.calls == [] and net.n.named("delete_port") == [] and net.queued == [] and net.flushes == []
    assert net.n.named("list_ports") == [("list_ports", (), {"device_id": SID, "network_id": OWN_NET,
                                                             "device_owner": CONF.neutron.device_owner})]


@pytest.mark.parametrize("error", [RuntimeError("create port: 500 Internal Server Error"),
                                   exception.HostMisconfigured(reason="Neutron could not bind port"),
                                   ConnectionError("Neutron did not answer")],
                         ids=["error-answer", "unbound-and-its-delete-failed", "no-answer"])
def test_every_refused_move_sweeps_the_owners_network_first(net, error):
    """Finding 5: an error answer can come after Neutron made the port, and create_port's own delete of an unbound
    port can fail: before the VM goes back to the warm set, every port sandredu made that names the VM on the owner's
    network goes, whatever the error was."""
    old = _warm(net)
    net.n.fail["create_port"] = error
    net.n.listed = [{"id": "made-anyway"}]
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1")
    assert net.n.named("delete_port") == [("delete_port", ("made-anyway",), {})] and net.sh.calls == []


def test_a_sweep_that_cannot_be_done_deletes_the_vm_instead_of_giving_it_back(net):
    """Neutron does not answer the sweep, or its delete fails as the rollback's did: Conflict, never AttachRefused, so
    the API deletes the VM; a port left then names a sandbox that is gone, which the agent's start collects."""
    old = _warm(net)
    net.sh.fail = lambda a, inp: RuntimeError("ovs-vsctl: no bridge") if "add-port" in a else None
    net.n.fail["delete_port"] = RuntimeError("delete port: 503")            # the rollback's delete and the sweep's
    # Neutron still lists the port the move makes next (its delete failed)
    net.n.listed = [{"id": f"{net.n.made + 1:08x}-0000-4000-8000-{net.n.made + 1:012x}"}]
    with pytest.raises(exception.Conflict, match="could not be checked") as ei:
        net.mgr.attach(SID, old, OWN_NET, "p1")
    assert not isinstance(ei.value, exception.AttachRefused)
    assert [c[1][0] for c in net.n.named("delete_port")] == [net.n.last_id(), net.n.last_id()]
    net.n.fail.pop("delete_port")
    net.sh.fail = None
    net.n.fail["list_ports"] = ConnectionError("Neutron did not answer")
    net.n.fail["create_port"] = RuntimeError("create port: 409")
    with pytest.raises(exception.Conflict):
        net.mgr.attach(SID, old, OWN_NET, "p1")


@pytest.mark.parametrize("extra", [{"port_security_enabled": False},
                                   {"allowed_address_pairs": [{"ip_address": "198.51.100.0/24"}]}],
                         ids=["port-security-off", "address-pairs"])
@pytest.mark.parametrize("request_", [None, {"port": {"id": "up-1"}}], ids=["new-port", "owners-port"])
def test_a_port_without_port_security_or_with_address_pairs_is_moved_onto_and_flushed(net, extra, request_):
    """22 Nov 2026 (the review of 16150ef advised it): such a port is moved onto as any other. What stood behind it
    was a flush that failed; a failed flush now fails the move (test_a_flush_that_fails_fails_the_move), so every move
    that succeeds flushed the flows from before it, and the old address is gone from the namespace at the switch.
    Nothing is given back, the VM is not refused, and the namespace is flushed once after the new rules."""
    old = _warm(net)
    net.n.extra = extra
    h = net.mgr.attach(SID, old, OWN_NET, "p1", request_)
    assert h.timings["conntrack_flushed"] is True and [ns for ns, _ in net.flushes] == [old.netns]
    assert h.port_id == ("up-1" if request_ else net.n.last_id()) and h.network_id == OWN_NET
    # the new port is kept (only the warm VM's old one, on the sandbox network, lets go at step 4)
    assert net.n.named("release_user_port") == []
    assert [c[1][0] for c in net.n.named("delete_port")] in ([], [old.port_id])
    assert not net.mgr._has_moves(SID)


@pytest.mark.parametrize("request_", [None, {"port": {"id": "up-1"}}], ids=["new-port", "owners-port"])
def test_a_flush_that_fails_fails_the_move(net, request_):
    """Review of 5704c9e: no flow from before the move outlives it, whatever the port. A flush that fails fails the
    move as a failed switch does: MoveFailed, whose first line is fixed text (the namespace and the errno are for
    operators, in its details), the new interface and port removed at once (the owner's released), the old port
    still named for the VM's cleanup, and the network left to the sweeps by the VM's id."""
    old = _warm(net)
    net.flush_error = OSError(2, "No such file or directory")
    with pytest.raises(exception.MoveFailed) as ei:
        net.mgr.attach(SID, old, OWN_NET, "p1", request_)
    first, _, more = str(ei.value).partition("\n")
    assert "could not be cleared" in first and old.netns not in first and "Errno" not in first
    assert old.netns in more and "No such file" in more
    pid = "up-1" if request_ else net.n.last_id()
    gave_back = net.n.named("release_user_port", "delete_port")
    assert gave_back == [("release_user_port" if request_ else "delete_port", (pid,), {})]
    dev = net.mgr.park_name(pid)
    argv = [a for a, _ in net.sh.calls]
    assert argv[-2:] == [(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev),
                         ("ip", "-n", old.netns, "link", "del", dev)]
    assert net.flushes and net.mgr._has_moves(SID) and old.port_id and old.network_id == SBX_NET


def test_a_move_that_succeeds_says_its_flows_were_flushed(net):
    old = _warm(net)
    h = net.mgr.attach(SID, old, OWN_NET, "p1")
    assert h.timings["conntrack_flushed"] is True and not net.mgr._has_moves(SID)


def test_a_port_neutron_did_not_answer_is_looked_for_and_deleted(net):
    """No answer: Neutron may have made it all the same. Found by the sandbox's id on the owner's network only: with
    renames the warm VM's own port carries the same id, on the sandbox network."""
    old = _warm(net)
    net.n.fail["create_port"] = ConnectionError("Neutron did not answer")
    net.n.listed = [{"id": "made-anyway"}]
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1")
    assert net.n.named("list_ports") == [("list_ports", (), {"device_id": SID, "network_id": OWN_NET,
                                                             "device_owner": CONF.neutron.device_owner})]
    assert net.n.named("delete_port") == [("delete_port", ("made-anyway",), {})] and net.sh.calls == []


def test_an_owners_port_neutron_did_not_answer_is_released_only_if_bound_here(net):
    old = _warm(net)
    net.n.fail["bind_user_port"] = TimeoutError("read timed out")
    net.n.got["up-1"] = {"id": "up-1", "device_id": SID, "device_owner": net.mod.USER_PORT_OWNER}
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1", {"port": {"id": "up-1"}})
    assert net.n.named("release_user_port") == [("release_user_port", ("up-1",), {})]
    net.n.calls.clear()
    net.n.got["up-1"] = {"id": "up-1", "device_id": "a-server", "device_owner": "compute:nova"}   # someone else's now
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1", {"port": {"id": "up-1"}})
    assert net.n.named("release_user_port") == [] and net.sh.calls == []


@pytest.mark.parametrize("step", ["add-port", "move", "lookup"])
def test_an_interface_that_cannot_be_made_is_removed_with_its_port(net, step):
    old = _warm(net)
    ns = old.netns
    if step == "lookup":
        net.n.subnet = lambda sid: (_ for _ in ()).throw(RuntimeError("subnet lookup: 503"))
    else:
        net.sh.fail = lambda a, inp: RuntimeError(f"{step} failed") if (
            ("add-port" in a) if step == "add-port" else (a[:3] == ("ip", "link", "set"))) else None
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1")
    new_pid = net.n.last_id()
    dev = net.mgr.park_name(new_pid)
    argv = [a for a, _ in net.sh.calls]
    assert argv[-2:] == [(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev),
                         ("ip", "-n", ns, "link", "del", dev)]
    # deleted at once, not queued; the namespace and the old port untouched
    assert net.n.named("delete_port") == [("delete_port", (new_pid,), {})] and net.queued == []
    assert net.sh.batches(ns) == [] and net.sh.nft(ns) == [] and old.ovs_port not in " ".join(map(str, argv))


def test_an_owners_port_whose_interface_failed_is_released_at_once_never_deleted(net):
    """At once: the create goes cold next and binds the same port for its new sandbox, which a release still queued
    could undo."""
    old = _warm(net)
    net.sh.fail = lambda a, inp: RuntimeError("ovs-vsctl: no bridge") if "add-port" in a else None
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1", {"port": {"id": "up-1"}})
    assert net.n.named("release_user_port", "delete_port") == [("release_user_port", ("up-1",), {})]
    assert net.queued == []


@pytest.mark.parametrize("fails", ["ip-batch", "nft"])
def test_a_failed_switch_removes_the_new_port_and_leaves_the_old_one_named(net, fails):
    """From the switch on the error is raised as it is (the API deletes the VM): the new interface and port go
    first, and the old port is left to the handle the cleanup reads."""
    old = _warm(net)
    ns = old.netns
    net.sh.fail = lambda a, inp: RuntimeError(f"{fails} failed") if (
        a[:4] == ("ip", "-n", ns, "-batch") if fails == "ip-batch" else "nft" in a) else None
    with pytest.raises(RuntimeError, match=f"{fails} failed") as ei:
        net.mgr.attach(SID, old, OWN_NET, "p1")
    assert not isinstance(ei.value, exception.AttachRefused)
    new_pid = net.n.last_id()
    dev = net.mgr.park_name(new_pid)
    argv = [a for a, _ in net.sh.calls]
    assert argv[-2:] == [(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev),
                         ("ip", "-n", ns, "link", "del", dev)]
    assert net.n.named("delete_port") == [("delete_port", (new_pid,), {})]
    assert not [a for a in argv if old.ovs_port in a and "del-port" in a]           # the old port: the cleanup's


def test_a_failure_letting_go_of_the_old_port_does_not_fail_the_claim(net, caplog):
    old = _warm(net)
    net.mgr._let_go = lambda ns, h: (_ for _ in ()).throw(RuntimeError("ovs-vsctl: database connection failed"))
    h = net.mgr.attach(SID, old, OWN_NET, "p1")
    assert h.network_id == OWN_NET and "letting go of its old port" in caplog.text


def test_the_old_port_joins_the_pool_only_once_ovn_released_its_zone(net):
    """Isolation property 4, without renames (the default): parked or removed first, then the zone check, as a port a
    delete returns."""
    net.manager(pool_size=1)
    old = _warm(net)
    assert old.recyclable and old.port is not None              # a port the pool takes back without a Neutron call
    held = threading.Event()
    net.mgr.pool.released = lambda ids: set() if not held.is_set() else set(ids)
    net.mgr.pool.zone_wait_s = 30
    order = []
    real_give_back = net.mgr.pool.give_back

    def give_back(network_id, port_id, port=None):
        order.append(("give_back", port_id, [a for a, _ in net.sh.calls if old.ovs_port in a]))
        return real_give_back(network_id, port_id, port=port)

    net.mgr.pool.give_back = give_back
    net.mgr.attach(SID, old, OWN_NET, "p1")
    # the interface was removed before the port went back
    assert order and order[0][1] == old.port_id and any("del-port" in a for a in order[0][2])
    time.sleep(0.2)
    assert net.mgr.pool.count(SBX_NET) == 0 and net.mgr.pool.holds(old.port_id)    # waiting for its zone
    held.set()
    deadline = time.monotonic() + 5
    while net.mgr.pool.count(SBX_NET) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert net.mgr.pool.take(SBX_NET)["id"] == old.port_id and net.n.named("delete_port") == []


def test_with_parking_the_old_interface_is_parked_unbound(net):
    CONF.set_override("park_pool_ports", True, group="agent")
    try:
        net.manager(pool_size=1)
        old = _warm(net)
        assert old.ovs_port == net.mgr.park_name(old.port_id)
        net.mgr.pool.released = lambda ids: set(ids)
        net.mgr.attach(SID, old, OWN_NET, "p1")
        parks = [inp for a, inp in net.sh.calls if a[:4] == ("ip", "-n", old.netns, "-batch")
                 and inp and f"netns {net.mod.PARK_NS}" in inp]
        assert parks and parks[0].splitlines() == [f"link set {old.ovs_port} down", f"addr flush dev {old.ovs_port}",
                                                   f"link set {old.ovs_port} netns {net.mod.PARK_NS}"]
        unbind = [a for a, _ in net.sh.calls if a[:2] == (CONF.agent.ovs_vsctl, "remove") and old.ovs_port in a]
        assert unbind and "iface-id" in unbind[0] and "ovn-installed" in unbind[0]
        deadline = time.monotonic() + 5
        while net.mgr.pool.count(SBX_NET) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert net.mgr.pool.take(SBX_NET)["id"] == old.port_id
    finally:
        CONF.clear_override("park_pool_ports", group="agent")


def test_with_a_full_pool_or_no_recycling_the_old_port_is_deleted(net):
    net.manager(pool_size=1)
    old = _warm(net)
    net.mgr.pool.give_back = lambda network_id, port_id, port=None: False      # full
    net.mgr.attach(SID, old, OWN_NET, "p1")
    assert net.n.named("delete_port") == [("delete_port", (old.port_id,), {})] and old.port_id in net.queued
    old2 = _warm(net, sid="6b2e1d4f-0a3c-4d8e-9f7b-2c3d4e5f6a71")
    old2.recyclable = False                                    # a port OVN never installed, or no gateway answer
    net.mgr.attach("6b2e1d4f-0a3c-4d8e-9f7b-2c3d4e5f6a71", old2, OWN_NET, "p1")
    assert ("delete_port", (old2.port_id,), {}) in net.n.calls


def test_a_vm_without_a_port_or_already_there_is_refused_untouched(net):
    old = _warm(net)
    # no port to move from; on the network already; the cloud's sandbox network as the network to move onto
    for bad, network_id in ((dict(port_id=None), OWN_NET), (dict(network_id=OWN_NET), OWN_NET),
                            (dict(network_id="x-net"), SBX_NET)):
        h = types.SimpleNamespace(**{**old.__dict__, **bad})
        with pytest.raises(exception.AttachRefused):
            net.mgr.attach(SID, h, network_id, "p1")
    assert net.sh.calls == [] and net.n.calls == []


# -- security review of 5704c9e ---------------------------------------------------------------------------------

DOWN = "Unable to establish connection to http://10.20.30.40:9696/v2.0/ports: Max retries exceeded"


class ConnectFailure(Exception):
    """As keystoneauth names it: what the agent's Neutron calls raise when Neutron's endpoint does not answer."""


def _no_infrastructure(text):
    return "Neutron" not in text and "http" not in text and "9696" not in text and "10.20.30.40" not in text


@pytest.mark.parametrize("sweep_answers", [True, False], ids=["refused", "sweep-failed"])
def test_a_refusal_says_fixed_words_first_and_what_neutron_said_only_in_its_details(net, sweep_answers):
    """Low 1: the first line of the error is all a caller may read (the API answers a create on the owner's own port
    with it): no Neutron name, no URL, no port number. What Neutron said, and the sweep's failure, are in the lines
    after it, which the API logs."""
    old = _warm(net)
    net.n.fail["create_port"] = ConnectFailure(DOWN)
    if not sweep_answers:
        net.n.fail["list_ports"] = ConnectFailure(DOWN)
    with pytest.raises(exception.AttachRefused if sweep_answers else exception.Conflict) as ei:
        net.mgr.attach(SID, old, OWN_NET, "p1")
    first, _, more = str(ei.value).partition("\n")
    assert _no_infrastructure(first) and f"no port on network {OWN_NET}" in first, first
    assert ("could not be checked" in first) is not sweep_answers
    assert f"ConnectFailure: {DOWN}" in more and (sweep_answers or "the sweep of network" in more)


@pytest.mark.parametrize("request_", [None, {"port": {"id": "up-1"}}], ids=["new-port", "owners-port"])
def test_a_vm_deleted_after_a_sweep_that_failed_has_its_ports_swept_at_its_cleanup(net, request_):
    """Low 4 (i): Neutron answered neither the port's create or bind nor the sweep, so the API deletes the VM. What
    Neutron did for it meanwhile (a port made, or the owner's port bound to it) goes at the VM's cleanup, not at the
    agent's next start, and never the port of its handle, which the cleanup lets go as before."""
    old = _warm(net)
    user = (request_ or {}).get("port", {}).get("id")
    net.n.fail["bind_user_port" if user else "create_port"] = ConnectFailure(DOWN)
    net.n.fail["find_port" if user else "list_ports"] = ConnectFailure(DOWN)
    with pytest.raises(exception.Conflict):
        net.mgr.attach(SID, old, OWN_NET, "p1", request_)
    net.n.fail.clear()                                                   # Neutron answers again
    net.n.got["up-1"] = {"id": "up-1", "device_id": SID, "device_owner": net.mod.USER_PORT_OWNER}
    net.n.listed = [{"id": "made-anyway"}, {"id": old.port_id}]
    net.n.calls.clear()
    net.mgr.cleanup(SID, old.port_id, ovs_port=old.ovs_port, port=old.port)
    if user:
        assert ("release_user_port", ("up-1",), {}) in net.n.calls
    else:
        assert net.n.named("list_ports")[0] == ("list_ports", (), {"device_id": SID, "network_id": OWN_NET,
                                                                   "device_owner": CONF.neutron.device_owner})
        assert ("delete_port", ("made-anyway",), {}) in net.n.calls
    # the handle's own port goes once, by the cleanup, not by the sweep
    assert net.n.named("delete_port").count(("delete_port", (old.port_id,), {})) == 1


def _later(net):
    """As if the move had failed long enough ago that Neutron can no longer commit what the agent gave up on."""
    for rec in net.mgr._moves.get(SID, {}).values():
        rec[0] -= net.mgr._sweep_after() + 1


@pytest.mark.parametrize("request_", [None, {"port": {"id": "up-1"}}], ids=["new-port", "owners-port"])
def test_a_port_neutron_commits_after_the_sweep_goes_at_the_later_sweep(net, request_):
    """Low 4 (ii): a create or bind whose answer never came is committed after the sweep found nothing, naming a VM
    that went back to the warm set (and that the agent's garbage collection skips: it lives). The sweep by the VM's id
    _sweep_after() later deletes the port, or releases the owner's, keeping the port the VM has then (a later move
    onto the same network), and the record goes."""
    old = _warm(net)
    user = (request_ or {}).get("port", {}).get("id")
    net.n.fail["bind_user_port" if user else "create_port"] = TimeoutError("read timed out")
    net.n.got["up-1"] = {"id": "up-1", "device_id": "", "device_owner": ""}      # not bound when swept
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1", request_)
    assert net.mgr._has_moves(SID) and net.mgr.moves_due() == []              # not yet: it may still come
    net.n.fail.clear()
    # committed now, beside the port a later move gave the VM on the same network
    net.n.got["up-1"] = {"id": "up-1", "device_id": SID, "device_owner": net.mod.USER_PORT_OWNER}
    net.n.listed = [{"id": "late"}, {"id": "now-port"}]
    _later(net)
    assert net.mgr.moves_due() == [SID]
    net.n.calls.clear()
    assert net.mgr.sweep_moves(SID, keep="now-port") == 1
    gone = net.n.named("release_user_port", "delete_port")
    assert gone == ([("release_user_port", ("up-1",), {})] if user else [("delete_port", ("late",), {})])
    assert not net.mgr._has_moves(SID) and net.mgr.moves_due() == []
    # the owner's port the VM has now is never released by a sweep
    net.mgr._note_move(SID, OWN_NET, "up-1")
    _later(net)
    net.n.calls.clear()
    net.mgr.sweep_moves(SID, keep="up-1")
    assert net.n.named("release_user_port") == []


def test_a_sweep_too_early_or_failing_keeps_the_record_and_one_too_old_is_given_up(net, caplog):
    old = _warm(net)
    net.n.fail["create_port"] = TimeoutError("read timed out")
    with pytest.raises(exception.AttachRefused):
        net.mgr.attach(SID, old, OWN_NET, "p1")
    net.mgr.sweep_moves(SID)                                  # at the VM's cleanup, say: too early to forget it
    assert net.mgr._has_moves(SID)
    _later(net)
    net.n.fail["list_ports"] = ConnectFailure(DOWN)
    with pytest.raises(ConnectFailure):
        net.mgr.sweep_moves(SID)
    assert net.mgr._has_moves(SID) and net.mgr.moves_due() == []      # again MOVE_SWEEP_RETRY_S after this one
    for rec in net.mgr._moves[SID].values():
        rec[1] -= net.mgr.MOVE_SWEEP_RETRY_S + 1
    assert net.mgr.moves_due() == [SID]
    for rec in net.mgr._moves[SID].values():
        rec[0] -= net.mgr.MOVE_SWEEP_FOR_S
    assert net.mgr.moves_due() == [] and not net.mgr._has_moves(SID) and "giving up" in caplog.text


@pytest.mark.parametrize("fail", ["switch", "flush"])
def test_a_move_that_fails_after_its_port_was_made_leaves_the_network_to_the_sweeps(net, fail):
    """The new port's delete at the failure may fail too: the network is swept by the VM's id at its cleanup."""
    old = _warm(net)
    if fail == "switch":
        net.sh.fail = lambda a, inp: RuntimeError("nft: Error") if "nft" in a else None
    else:
        net.flush_error = OSError(2, "No such file or directory")
    net.n.fail["delete_port"] = ConnectFailure(DOWN)
    with pytest.raises((RuntimeError, exception.MoveFailed)):
        net.mgr.attach(SID, old, OWN_NET, "p1")
    assert net.mgr._has_moves(SID)


# -- a warm VM whose handle the agent lost at its restart (redu's speed plan of 4 Dec 2026, S6) ---------------------

LOST_PORT = "7c3f2e1d-0b4a-4e9f-8a6b-3c4d5e6f7a82"
LOST_MAC = "fa:16:3e:00:00:77"


def _lost(net, port=None, ifaces=None, netns=True):
    """A warm VM on the sandbox network after its agent restarted: its OVS interface and namespace are there, its
    handle is not, and Neutron has its port as the warm fill made it (or `port`)."""
    p = {"id": LOST_PORT, "network_id": SBX_NET, "project_id": "svc", "tenant_id": "svc",
         "device_owner": CONF.neutron.device_owner, "device_id": SID, "binding:host_id": "h1",
         "mac_address": LOST_MAC, "fixed_ips": [{"subnet_id": "sub-sbx", "ip_address": "198.51.100.77"}]}
    if port is not None:
        p = {k: v for k, v in {**p, **port}.items() if v is not DROP}
    net.n.got[LOST_PORT] = p
    net.n.own_project_id = lambda: "svc"
    rows = ifaces if ifaces is not None else [
        (net.mgr.park_name(LOST_PORT), {"iface-id": LOST_PORT, "attached-mac": LOST_MAC, "vm-uuid": SID,
                                        "sandredu": "1"})]
    net.mgr._sandredu_ifaces = lambda check=False, match="": [r for r in rows if match == f"external_ids:vm-uuid={SID}"]
    net.mgr.netns_exists = lambda sid: netns and sid == SID
    return p


DROP = object()


def test_a_lost_handle_is_made_again_for_a_sandbox_network_port_of_sandredus_own_and_moved_as_before(net):
    _lost(net)
    CONF.set_override("direct_port", 8722, group="agent")       # never on the sandbox network (docs/direct.md)
    try:
        h = net.mgr.handle_again(SID)
    finally:
        CONF.clear_override("direct_port", group="agent")
    assert (h.netns, h.tap, h.ovs_port, h.port_id, h.mac, h.ip, h.network_id, h.mtu, h.cidr) == \
        (net.mgr.names(SID)[0], "tap0", net.mgr.park_name(LOST_PORT), LOST_PORT, LOST_MAC, "198.51.100.77", SBX_NET,
         1442, "198.51.100.0/24")
    # of no project, never back to the pool, no direct endpoint, not an owner's port
    assert (h.project_id, h.recyclable, h.direct_port, h.user_port) == (None, False, 0, False)
    assert [c[0] for c in net.n.calls] == ["find_port"] and net.sh.calls == []      # read only
    # the move then runs as for a handle the fill made, and the old port is deleted after it, not pooled
    new = net.mgr.attach(SID, h, OWN_NET, "p1")
    assert new.network_id == OWN_NET and new.project_id == "p1"
    assert ("delete_port", (LOST_PORT,), {}) in net.n.calls
    assert net.sh.batches(h.netns)[0].startswith(f"link set {h.ovs_port} down\naddr flush dev {h.ovs_port}\n")


@pytest.mark.parametrize("port, ifaces, netns", [
    ({"network_id": OWN_NET}, None, True),                       # a port on another network
    ({"project_id": "p1", "tenant_id": "p1"}, None, True),       # in an owner's project
    ({"project_id": DROP, "tenant_id": DROP}, None, True),       # in no project Neutron names
    ({"device_owner": "sandredu:user-port"}, None, True),        # an owner's own port
    ({"device_owner": "network:router_interface"}, None, True),  # not one sandredu made
    ({"binding:host_id": "h2"}, None, True),                     # bound to another host
    ({"binding:host_id": DROP}, None, True),                     # bound nowhere Neutron says
    ({"mac_address": "fa:16:3e:00:00:78"}, None, True),          # not the interface's MAC
    (None, [], True),                                            # no interface names the VM
    (None, [("sp1", {"iface-id": LOST_PORT, "attached-mac": LOST_MAC, "vm-uuid": SID}),
            ("sp2", {"iface-id": "other", "attached-mac": LOST_MAC, "vm-uuid": SID})], True),   # two (a failed move)
    (None, [("sp1", {"iface-id": LOST_PORT, "attached-mac": LOST_MAC, "vm-uuid": SID,
                     "sandredu-user-port": "1"})], True),        # an owner's port, as its interface says
    (None, None, False),                                         # its namespace is gone
])
def test_a_lost_handle_is_not_made_again_from_anything_else(net, port, ifaces, netns):
    _lost(net, port=port, ifaces=ifaces, netns=netns)
    assert net.mgr.handle_again(SID) is None
    assert [c[0] for c in net.n.calls] in ([], ["find_port"]) and net.sh.calls == []    # nothing changed


def test_a_lost_handle_is_not_made_again_for_a_port_neutron_no_longer_has_or_without_a_sandbox_network(net):
    _lost(net)
    del net.n.got[LOST_PORT]                                     # a 404
    assert net.mgr.handle_again(SID) is None
    # sandredu's own project unknown: never a match, also for a port Neutron names no project of
    _lost(net, port={"project_id": DROP, "tenant_id": DROP})
    net.n.own_project_id = lambda: None
    assert net.mgr.handle_again(SID) is None
    # no sandbox network configured: nothing is asked at all
    _lost(net, port={"network_id": None})
    net.n.calls.clear()
    CONF.set_override("sandbox_network_id", None, group="neutron")
    assert net.mgr.handle_again(SID) is None and net.n.calls == []

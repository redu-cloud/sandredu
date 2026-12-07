"""[agent] park_pool_ports: a recycled port keeps its OVS interface, parked in its own namespace, and the next
sandbox moves it in. A sandbox whose port comes from the pool then moves no network device out of the host's root
namespace, which Nova's libvirt 10.0 answers with an mdevctl thread each (issue #19)."""

import threading
import time

import pytest

from sandredu.conf import CONF
from tests.unit.test_network_setup import _Neutron


class FullNeutron(_Neutron):
    """Answers updates with the whole port, as Neutron does (the pool keeps what update_port returns)."""

    def __init__(self):
        super().__init__()
        self.ports = {}

    def create_port(self, *a, **kw):
        p = super().create_port(*a, **kw)
        self.ports[p["id"]] = p
        return p

    def update_port(self, port_id, values):
        super().update_port(port_id, values)
        self.ports[port_id] = {**self.ports[port_id], **values}
        return self.ports[port_id]


class FakeIp:
    """`sh` for the network module: records commands and knows which interfaces are parked, so that moving one out
    of the parking namespace fails as `ip` does when it is not there."""

    def __init__(self):
        self.calls = []
        self.parked = set()

    def __call__(self, *a, check=True, input=None):
        import sandredu.agent.network as netmod

        self.calls.append((a, input))
        if a[:3] == ("ip", "-n", netmod.PARK_NS) and a[3:5] == ("link", "set") and a[6:7] == ("netns",):
            if a[5] not in self.parked:
                raise RuntimeError(f"{' '.join(a)}: 1 Cannot find device \"{a[5]}\"")
            self.parked.discard(a[5])
        if a[:2] == ("ip", "-n") and a[3:4] == ("-batch",) and input and f"netns {netmod.PARK_NS}" in input:
            dev = input.split(" netns ")[0].rsplit(" ", 1)[-1]
            self.parked.add(dev)
        return ""

    def root_moves(self):
        """Interfaces moved out of the host's root namespace: the device events libvirt sees."""
        return [a[3] for a, _ in self.calls if a[:3] == ("ip", "link", "set") and a[4:5] == ("netns",)]

    def adds(self):
        return [a for a, _ in self.calls if a and a[0] == CONF.agent.ovs_vsctl and "add-port" in a]


@pytest.fixture
def parking(monkeypatch):
    import sandredu.agent.network as netmod

    ip = FakeIp()
    monkeypatch.setattr(netmod, "sh", ip)
    CONF.set_override("park_pool_ports", True, group="agent")
    CONF.set_override("sandbox_network_id", "net-1", group="neutron")
    yield ip
    CONF.clear_override("park_pool_ports", group="agent")
    CONF.clear_override("sandbox_network_id", group="neutron")


def _manager(n, size=1):
    import sandredu.agent.network as netmod

    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=size)
    mgr.wait_ovn_installed = lambda port, timeout, **kw: True
    return mgr


def _wait_pool(mgr, count, timeout=5.0):
    deadline = time.monotonic() + timeout
    while mgr.pool.count("net-1") < count and time.monotonic() < deadline:
        time.sleep(0.01)
    assert mgr.pool.count("net-1") >= count


def test_a_recycled_port_keeps_its_interface_and_the_next_sandbox_moves_it_in(parking):
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")                                    # port-1, never plugged yet
    mgr.pool.fill_async = lambda network_id: None             # no refill: the next take is port-1 again
    h1 = mgr.prepare("sb-1", "net-1", None)
    assert h1.port_id == "port-1" and h1.ovs_port == mgr.park_name("port-1")
    assert h1.timings["iface_reused"] is False and parking.root_moves() == [h1.ovs_port]   # made once
    mgr.cleanup("sb-1", h1.port_id, recycle_network="net-1", ovs_port=h1.ovs_port)
    assert h1.ovs_port in parking.parked
    assert not any("del-port" in a and h1.ovs_port in a for a in [c for c, _ in parking.calls][-4:])
    _wait_pool(mgr, 1)                                        # port-1 is back, renamed to a pool port
    parking.calls.clear()
    h2 = mgr.prepare("sb-2", "net-1", None)
    assert h2.port_id == "port-1" and h2.timings["iface_reused"] is True
    assert parking.root_moves() == [] and parking.adds() == []
    ns2, _ = mgr.names("sb-2")
    assert (("ip", "-n", "sbpark", "link", "set", h2.ovs_port, "netns", ns2), None) in parking.calls
    # bound to its port again, labels first (checked), then moved
    label = ((CONF.agent.ovs_vsctl, "set", "Interface", h2.ovs_port, "external_ids:vm-uuid=sb-2",
              "external_ids:iface-id=port-1"), None)
    move = (("ip", "-n", "sbpark", "link", "set", h2.ovs_port, "netns", ns2), None)
    assert parking.calls.index(label) < parking.calls.index(move)


def test_with_no_room_in_the_pool_the_parked_interface_goes_with_the_port(parking):
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    h = mgr.prepare("sb-1", "net-1", None)
    mgr.pool.give_back = lambda network_id, port_id, port=None: False   # full
    parking.calls.clear()
    mgr.cleanup("sb-1", h.port_id, recycle_network="net-1", ovs_port=h.ovs_port)
    dels = [i for i, (a, _) in enumerate(parking.calls) if "del-port" in a and h.ovs_port in a]
    parks = [i for i, (a, inp) in enumerate(parking.calls) if inp and f"netns sbpark" in inp]
    assert len(dels) == 1 and parks and parks[0] < dels[0]   # parked, then removed: the pool had no room
    deadline = time.monotonic() + 5
    while "port-1" not in n.deleted and time.monotonic() < deadline:
        time.sleep(0.01)
    assert n.deleted == ["port-1"]


def test_parking_off_makes_and_removes_an_interface_per_sandbox(monkeypatch):
    import sandredu.agent.network as netmod

    ip = FakeIp()
    monkeypatch.setattr(netmod, "sh", ip)
    CONF.set_override("sandbox_network_id", "net-1", group="neutron")
    try:
        mgr = _manager(FullNeutron())
        mgr.pool.fill("net-1")
        h = mgr.prepare("sb-1", "net-1", None)
        assert h.ovs_port == mgr.names("sb-1")[1] and h.timings["iface_reused"] is False
        mgr.cleanup("sb-1", h.port_id, recycle_network="net-1", ovs_port=h.ovs_port)
    finally:
        CONF.clear_override("sandbox_network_id", group="neutron")
    assert ip.parked == set() and any("del-port" in a and h.ovs_port in a for a, _ in ip.calls)


def test_at_start_parked_interfaces_stay_only_for_pool_ports_while_parking_is_on(parking, monkeypatch):
    n = FullNeutron()
    mgr = _manager(n, size=2)
    rows = [("spaaa", {"iface-id": "port-1", "vm-uuid": "parked"}),
            ("spbbb", {"iface-id": "port-2", "vm-uuid": "parked"}),
            ("spccc", {"iface-id": "port-3", "vm-uuid": "sb-live"}),
            ("spddd", {"iface-id": "port-4", "vm-uuid": "sb-gone"})]
    monkeypatch.setattr(mgr, "_sandredu_ifaces", lambda check=False: rows)
    assert mgr.ports_in_use() == {"port-3", "port-4"}       # parked ones are pool ports to adopt
    mgr.garbage_collect({"sb-live"})
    deleted = [a[-1] for a, _ in parking.calls if "del-port" in a]
    assert deleted == ["spddd"]                               # neither live nor parked
    mgr.pool._held.add("port-1")                              # adopted; port-2 was not (an extra, deleted)
    parking.calls.clear()
    assert mgr.prune_parked() == 1
    assert [a[-1] for a, _ in parking.calls if "del-port" in a] == ["spbbb"]
    CONF.set_override("park_pool_ports", False, group="agent")
    parking.calls.clear()
    assert mgr.prune_parked() == 2                            # parking off: none may stay (two interfaces would
    assert {a[-1] for a, _ in parking.calls if "del-port" in a} == {"spaaa", "spbbb"}   # claim one port)


def test_interfaces_are_read_from_ovs_vsctl_csv(monkeypatch):
    import sandredu.agent.network as netmod

    out = ('spaaa,"{attached-mac=""fa:16:3e:00:00:01"", iface-id=""0b6f6a42-5d3e-4a5b-9c1d-2e3f4a5b6c7d"", '
           'iface-status=active, sandredu=""1"", vm-uuid=parked}"\n'
           'sb1234567890a,"{iface-id=""5a8f0000-0000-4000-8000-000000000001"", sandredu=""1"", '
           'vm-uuid=""5a8f0000-0000-4000-8000-0000000000ff""}"')
    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: out)
    mgr = netmod.NetworkManager("h1", neutron=_Neutron(), pool_size=0)
    rows = dict(mgr._sandredu_ifaces())
    assert rows["spaaa"]["vm-uuid"] == "parked" and rows["spaaa"]["iface-id"].startswith("0b6f6a42")
    assert rows["sb1234567890a"]["vm-uuid"] == "5a8f0000-0000-4000-8000-0000000000ff"
    assert mgr.ports_in_use() == {"5a8f0000-0000-4000-8000-000000000001"}


def test_a_returned_port_the_pool_deletes_takes_its_parked_interface_along(parking):
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    h = mgr.prepare("sb-1", "net-1", None)
    n.gone.add(h.port_id)                                    # its rename back to a pool port fails: 404
    go = threading.Event()
    real_update = n.update_port
    n.update_port = lambda pid, values: go.wait(5) and real_update(pid, values)
    parking.calls.clear()

    def removed():
        return [a for a, _ in parking.calls if "del-port" in a and "add-port" not in a and h.ovs_port in a]
    mgr.cleanup("sb-1", h.port_id, recycle_network="net-1", ovs_port=h.ovs_port)
    assert h.ovs_port in parking.parked and removed() == []  # parked, and the port handed back
    go.set()
    deadline = time.monotonic() + 5
    while (h.port_id not in n.deleted or not removed()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert n.deleted == [h.port_id] and len(removed()) == 1


def test_parking_takes_the_interface_down_flushes_it_and_unbinds_it_from_ovn(parking):
    # bound while parked, it kept the port's conntrack zone (never flushed, so the next sandbox on that address
    # could get the last one's replies) and its ovn-installed (a port deleted meanwhile would not show as dead)
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    h = mgr.prepare("sb-1", "net-1", None)
    ns, _ = mgr.names("sb-1")
    parking.calls.clear()
    mgr.cleanup("sb-1", h.port_id, recycle_network="net-1", ovs_port=h.ovs_port)
    batch = next(inp for a, inp in parking.calls if a[:3] == ("ip", "-n", ns) and inp and "netns sbpark" in inp)
    assert batch.splitlines() == [f"link set {h.ovs_port} down", f"addr flush dev {h.ovs_port}",
                                  f"link set {h.ovs_port} netns sbpark"]
    unbind = (CONF.agent.ovs_vsctl, "remove", "Interface", h.ovs_port, "external_ids", "iface-id", "ovn-installed",
              "--", "set", "Interface", h.ovs_port, "external_ids:vm-uuid=parked",
              f"external_ids:sandredu-port={h.port_id}")
    assert (unbind, None) in parking.calls
    assert not any("del-port" in a for a, _ in parking.calls)


def test_a_parked_interface_whose_labels_cannot_be_written_is_made_anew(parking, monkeypatch):
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    h1 = mgr.prepare("sb-1", "net-1", None)
    mgr.cleanup("sb-1", h1.port_id, recycle_network="net-1", ovs_port=h1.ovs_port)
    _wait_pool(mgr, 1)
    real = parking.__call__

    def ovsdb_down(*a, **kw):
        if a[:3] == (CONF.agent.ovs_vsctl, "set", "Interface"):
            raise RuntimeError("ovs-vsctl: unix:/run/openvswitch/db.sock: database connection failed")
        return real(*a, **kw)
    import sandredu.agent.network as netmod
    monkeypatch.setattr(netmod, "sh", ovsdb_down)
    parking.calls.clear()
    h2 = mgr.prepare("sb-2", "net-1", None)
    # not moved while labelled parked: a fresh interface (its add command takes the old row away first)
    assert h2.timings["iface_reused"] is False
    adds = parking.adds()
    assert len(adds) == 1 and "del-port" in adds[0] and h2.ovs_port in adds[0]


def test_a_cleanup_without_a_handle_removes_the_interface_named_after_its_port(parking):
    n = FullNeutron()
    mgr = _manager(n)
    ns, legacy = mgr.names("sb-9")
    real = parking.__call__

    def find(*a, **kw):
        if a[:1] == (CONF.agent.ovs_vsctl,) and "find" in a and "external_ids:vm-uuid=sb-9" in a:
            parking.calls.append((a, None))
            return '"spport9xxxxxx","{iface-id=""port-9"", vm-uuid=""sb-9""}"'     # name,external_ids as CSV
        return real(*a, **kw)
    import sandredu.agent.network as netmod
    netmod.sh = find
    # as Neutron filters: port-9 is sandredu's (device_owner [neutron] device_owner), not an owner's own port
    n.list_ports = lambda **f: ([{"id": "port-9", "device_id": f.get("device_id")}]
                                if f.get("device_owner") == CONF.neutron.device_owner else [])
    mgr.cleanup("sb-9", None)                                 # an agent restart lost its handle
    calls = [a for a, _ in parking.calls]
    netns_del = calls.index(("ip", "netns", "del", ns))
    found = [i for i, a in enumerate(calls) if "del-port" in a and "spport9xxxxxx" in a]
    assert found and found[0] < netns_del                    # before its namespace takes the device along
    assert any("del-port" in a and mgr.park_name("port-9") in a for a in calls)   # the port's row, by device_id
    assert n.deleted == ["port-9"]


def test_at_start_a_failed_ovs_listing_prunes_and_adopts_nothing(parking, monkeypatch):
    import sandredu.agent.network as netmod

    mgr = _manager(FullNeutron())

    def down(*a, check=True, **kw):
        if "find" in a and check:
            raise RuntimeError("ovs-vsctl: database connection failed")
        return ""
    monkeypatch.setattr(netmod, "sh", down)
    with pytest.raises(RuntimeError):
        mgr.prune_parked()
    with pytest.raises(RuntimeError):
        mgr.ports_in_use()


def test_an_interface_that_cannot_be_unbound_is_removed_not_parked(parking, monkeypatch):
    import sandredu.agent.network as netmod

    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    h = mgr.prepare("sb-1", "net-1", None)
    real = parking.__call__

    def no_unbind(*a, **kw):
        if a[:2] == (CONF.agent.ovs_vsctl, "remove"):
            parking.calls.append((a, None))
            raise RuntimeError("ovs-vsctl: database connection failed")
        return real(*a, **kw)
    monkeypatch.setattr(netmod, "sh", no_unbind)
    parking.calls.clear()
    mgr.cleanup("sb-1", h.port_id, recycle_network="net-1", ovs_port=h.ovs_port)
    calls = [a for a, _ in parking.calls]
    unbind = next(i for i, a in enumerate(calls) if a[:2] == (CONF.agent.ovs_vsctl, "remove"))
    dels = [i for i, a in enumerate(calls) if "del-port" in a and h.ovs_port in a and "add-port" not in a]
    assert dels and dels[0] > unbind                         # still bound: removed, not left parked

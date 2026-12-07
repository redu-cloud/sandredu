"""[agent] rename_pool_ports = false: a recycled port costs Neutron no call (issue #20: under churn every port call
waits seconds), and a returned port goes back into the pool only once OVN has released its conntrack zone."""

import time
import types

import pytest

from sandredu.agent.network import PortPool
from sandredu.conf import CONF
from tests.unit.test_port_parking import FakeIp, FullNeutron, _manager, _wait_pool
from tests.unit.test_port_pool import FakeNeutron

PORT = {"id": "p9", "network_id": "net", "mac_address": "fa:16:3e:00:00:09",
        "fixed_ips": [{"subnet_id": "sub-1", "ip_address": "10.250.0.9"}], "device_owner": PortPool.OWNER}


def _until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)
    return cond()


def test_a_returned_port_waits_for_its_zone_and_costs_no_neutron_call():
    n = FakeNeutron()
    n.updated = []
    pool = PortPool(n, "h1", 2, renames=False)
    zoned = {"p9"}
    pool.released = lambda ids: {i for i in ids if i not in zoned}
    assert pool.give_back("net", "p9", port=dict(PORT))
    time.sleep(0.2)
    assert pool.count("net") == 0 and pool.holds("p9")       # OVN still has its zone: not handed out
    assert pool.fill("net") == 1                              # it counts as on its way back
    zoned.clear()                                             # the zone's flush confirmed, its key gone
    assert _until(lambda: pool.count("net") == 2)
    assert {pool.take("net")["id"], pool.take("net")["id"]} == {"p0", "p9"}
    assert n.updated == [] and n.deleted == []


def test_a_port_whose_zone_stays_is_deleted_not_reused():
    n = FakeNeutron()
    n.updated = []
    pool = PortPool(n, "h1", 2, renames=False)
    pool.zone_wait_s = 0.2
    pool.released = lambda ids: set()
    dropped = []
    pool.on_drop = dropped.append
    assert pool.give_back("net", "p9", port=dict(PORT))
    assert _until(lambda: n.deleted == ["p9"])
    assert _until(lambda: dropped == ["p9"])                  # its parked interface goes too
    assert pool.count("net") == 0 and not pool.holds("p9") and n.updated == []
    assert pool.fill("net") == 2                              # no longer counted as on its way back


def test_unreadable_zones_count_as_not_released():
    n = FakeNeutron()
    pool = PortPool(n, "h1", 2, renames=False)
    pool.zone_wait_s = 0.2

    def down(ids):
        raise RuntimeError("ovs-vsctl: database connection failed")
    pool.released = down
    assert pool.give_back("net", "p9", port=dict(PORT))
    assert _until(lambda: n.deleted == ["p9"]) and pool.count("net") == 0


def test_with_renames_a_returned_port_is_still_renamed():
    n = FakeNeutron()
    n.updated = []
    pool = PortPool(n, "h1", 2)
    assert pool.give_back("net", "p9", port=dict(PORT))       # the attributes alone change nothing
    assert _until(lambda: pool.count("net") == 1)
    assert [u[0] for u in n.updated] == ["p9"] and n.updated[0][1]["device_owner"] == PortPool.OWNER


@pytest.fixture
def no_renames(parking):
    CONF.set_override("rename_pool_ports", False, group="agent")
    yield parking
    CONF.clear_override("rename_pool_ports", group="agent")


@pytest.fixture
def renames(parking):
    """The old default (until P24): a pool port renamed to its sandbox and back."""
    CONF.set_override("rename_pool_ports", True, group="agent")
    yield parking
    CONF.clear_override("rename_pool_ports", group="agent")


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


def _counting(n):
    calls = []
    real_update, real_create = n.update_port, n.create_port
    n.update_port = lambda pid, values: calls.append(("update", pid)) or real_update(pid, values)
    n.create_port = lambda *a, **kw: calls.append(("create", a, kw)) or real_create(*a, **kw)
    return calls


def test_a_sandbox_takes_and_returns_its_port_without_a_neutron_call(no_renames):
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")                                    # port-1
    mgr.pool.fill_async = lambda network_id: None
    calls = _counting(n)
    h1 = mgr.prepare("sb-1", "net-1", None)
    assert h1.port_id == "port-1" and h1.port["id"] == "port-1"
    mgr.cleanup("sb-1", h1.port_id, recycle_network="net-1", ovs_port=h1.ovs_port, port=h1.port)
    _wait_pool(mgr, 1)                                        # the fake bridge has no zone for it
    h2 = mgr.prepare("sb-2", "net-1", None)
    assert h2.port_id == "port-1" and h2.timings["iface_reused"] is True
    time.sleep(0.1)                                           # a queued rename would have run by now
    assert calls == [] and mgr.work.pending() == 0


def test_a_port_made_when_the_pool_is_empty_is_made_as_a_pool_port(no_renames):
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill_async = lambda network_id: None
    calls = _counting(n)
    h = mgr.prepare("sb-1", "net-1", None)
    (kind, args, kw), = calls
    assert kind == "create" and kw.get("device_owner") == PortPool.OWNER and args[2].startswith("pool-")
    assert h.port["id"] == h.port_id and h.timings["port_from_pool"] is False


def test_with_renames_a_sandbox_keeps_no_port_attributes(renames):
    mgr = _manager(FullNeutron())
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    assert mgr.prepare("sb-1", "net-1", None).port is None


def test_a_cleanup_without_a_handle_finds_the_port_through_its_interface(no_renames):
    import sandredu.agent.network as netmod

    n = FullNeutron()
    mgr = _manager(n)
    ns, legacy = mgr.names("sb-7")
    real = no_renames.__call__

    def ovs(*a, **kw):
        if a[:1] == (CONF.agent.ovs_vsctl,) and "find" in a and "external_ids:vm-uuid=sb-7" in a:
            no_renames.calls.append((a, None))
            return f'"{legacy}","{{iface-id=""port-7"", vm-uuid=""sb-7""}}"'
        return real(*a, **kw)
    netmod.sh = ovs
    n.list_ports = lambda **f: []                             # it carries no sandbox id in Neutron
    mgr.cleanup("sb-7", None)                                 # an agent restart lost its handle
    calls = [a for a, _ in no_renames.calls]
    find = next(i for i, a in enumerate(calls) if "find" in a)
    unplug = next(i for i, a in enumerate(calls) if "del-port" in a and legacy in a)
    assert find < unplug < calls.index(("ip", "netns", "del", ns))   # read before the interface goes
    assert n.deleted == ["port-7"]


def test_garbage_collection_keeps_ports_that_interfaces_use(monkeypatch):
    import sandredu.agent.network as netmod

    n = FullNeutron()
    mgr = _manager(n)
    _ns, dev = mgr.names("sb-live")

    def ovs(*a, check=False, input=None):
        if "find" in a and "external_ids:sandredu=1" in a:
            return f'"{dev}","{{iface-id=""port-1"", vm-uuid=""sb-live""}}"'
        return ""
    monkeypatch.setattr(netmod, "sh", ovs)
    # what Neutron says can lag behind what the host does: port-1's device_id still names a gone sandbox (a rename
    # queued or failed) while sb-live's interface uses it
    ports = [{"id": "port-1", "device_id": "sb-gone"}, {"id": "port-2", "device_id": "sb-gone-too"}]
    n.adapter = types.SimpleNamespace(get=lambda url: types.SimpleNamespace(json=lambda: {"ports": ports}))
    out = mgr.garbage_collect({"sb-live"})
    assert n.deleted == ["port-2"] and out["ports"] == 1


def test_zones_released_reads_the_bridges_keys(monkeypatch):
    import sandredu.agent.network as netmod

    seen = []

    def ovs(*a, check=True, input=None):
        seen.append(a)
        return ('{ct-zone-3693ffd6-67b4-4716-982a-42c6a8813702="12", ct-zone-9a2c0b1e_dnat="3", '
                'ovn-nb-cfg="5"}')
    monkeypatch.setattr(netmod, "sh", ovs)
    mgr = _manager(FullNeutron())
    gone = mgr.zones_released({"3693ffd6-67b4-4716-982a-42c6a8813702", "4b1c2d3e-0000-4000-8000-000000000001"})
    assert gone == {"4b1c2d3e-0000-4000-8000-000000000001"}
    assert seen == [(CONF.agent.ovs_vsctl, "get", "Bridge", CONF.agent.ovs_bridge, "external_ids")]
    assert mgr.pool.released == mgr.zones_released


# the review of rename_pool_ports (a791f96)

def _rows(*rows):
    """`ovs-vsctl --format=csv --columns=name,external_ids` output for (name, iface-id, vm-uuid) rows."""
    return "\n".join(f'"{n}","{{iface-id=""{p}"", vm-uuid=""{v}""}}"' for n, p, v in rows)


def test_a_cleanup_without_a_handle_leaves_a_port_another_sandbox_uses(parking):
    # renames on (the default): sb-a's unplug failed unseen, so its row still names port-1, which the pool gave to
    # sb-b since; sb-a's cleanup then ran again without a handle and deleted port-1 under sb-b
    import sandredu.agent.network as netmod

    n = FullNeutron()
    mgr = _manager(n)
    _ns, leg_a = mgr.names("sb-a")
    sb_b = mgr.park_name("port-1")
    real = parking.__call__

    def ovs(*a, **kw):
        if a[:1] == (CONF.agent.ovs_vsctl,) and "find" in a and "external_ids:vm-uuid=sb-a" in a:
            return _rows((leg_a, "port-1", "sb-a"))
        if a[:1] == (CONF.agent.ovs_vsctl,) and "find" in a and "external_ids:sandredu=1" in a:
            return _rows((leg_a, "port-1", "sb-a"), (sb_b, "port-1", "sb-b"))
        return real(*a, **kw)
    netmod.sh = ovs
    n.list_ports = lambda **f: []
    mgr.cleanup("sb-a", None)
    assert n.deleted == []
    assert not any("del-port" in a and sb_b in a for a, _ in parking.calls)      # sb-b's interface stays


def test_at_start_a_pool_port_with_a_zone_waits_for_its_release():
    # an agent restart while ovn-controller was down: the zone would come back unflushed for the next sandbox
    n = FakeNeutron([{"id": f"x{i}", "network_id": "net", "device_owner": PortPool.OWNER} for i in range(2)])
    pool = PortPool(n, "h1", 2)
    zoned = {"x1"}
    pool.released = lambda ids: {i for i in ids if i not in zoned}
    assert pool.adopt(in_use=set()) == {"adopted": 2, "deleted": 0, "waiting": 1}
    assert pool.take("net")["id"] == "x0" and pool.take("net") is None and pool.holds("x1")
    zoned.clear()
    assert _until(lambda: pool.count("net") == 1) and pool.take("net")["id"] == "x1"


def test_a_prepare_that_fails_after_taking_its_port_leaves_nothing(no_renames):
    # its port carries no sandbox id and has no interface yet: no cleanup could find it (it stayed until the next
    # agent start)
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None

    def down(subnet_id):
        raise RuntimeError("subnet: 503")
    n.subnet = down
    with pytest.raises(RuntimeError):
        mgr.prepare("sb-1", "net-1", None)
    ns, _ = mgr.names("sb-1")
    assert _until(lambda: n.deleted == ["port-1"])
    assert (("ip", "netns", "del", ns), None) in no_renames.calls


def test_a_failed_cleanup_without_a_handle_runs_again_with_the_port_it_found(no_renames):
    import sandredu.agent.network as netmod

    n = FullNeutron()
    mgr = _manager(n)
    _ns, leg = mgr.names("sb-7")
    real = no_renames.__call__
    rows = {"sb-7": _rows((leg, "port-7", "sb-7"))}

    def ovs(*a, **kw):
        if a[:1] == (CONF.agent.ovs_vsctl,) and "find" in a:
            return rows.get("sb-7", "")
        if a[:1] == (CONF.agent.ovs_vsctl,) and "del-port" in a and leg in a:
            rows.pop("sb-7", None)                            # the interface goes
        return real(*a, **kw)
    netmod.sh = ovs
    n.list_ports = lambda **f: []
    fails = [RuntimeError("delete port: 503")]
    real_delete = n.delete_port

    def delete(pid):
        if fails:
            raise fails.pop()
        real_delete(pid)
    n.delete_port = delete
    with pytest.raises(RuntimeError):
        mgr.cleanup("sb-7", None)
    mgr.cleanup("sb-7", None)                                 # its interface is gone; the port it named is kept
    assert n.deleted == ["port-7"] and "sb-7" not in mgr._cleanup_ports


def test_a_cleanup_without_a_handle_whose_ovs_read_fails_removes_nothing(no_renames):
    # it raises before removing anything, so the agent's retry can still read the interfaces
    import sandredu.agent.network as netmod

    mgr = _manager(FullNeutron())
    real = no_renames.__call__

    def ovs(*a, check=True, input=None):
        if "find" in a and check:
            raise RuntimeError("ovs-vsctl: database connection failed")
        return real(*a, check=check, input=input)
    netmod.sh = ovs
    with pytest.raises(RuntimeError):
        mgr.cleanup("sb-7", None)
    assert not any("del-port" in a or a[:3] == ("ip", "netns", "del") for a, _ in no_renames.calls)


def test_without_renames_a_port_ovn_never_installed_is_not_recycled(no_renames):
    # the zone check reads a key that an install which never came may not have written
    mgr = _manager(FullNeutron())
    mgr.wait_ovn_installed = lambda port, timeout, **kw: False
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    assert mgr.prepare("sb-1", "net-1", None).recyclable is False


def test_with_renames_a_port_ovn_never_installed_is_still_recycled(renames):
    mgr = _manager(FullNeutron())
    mgr.wait_ovn_installed = lambda port, timeout, **kw: False
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    assert mgr.prepare("sb-1", "net-1", None).recyclable is True


def test_a_returned_port_is_deleted_when_no_checker_can_start(monkeypatch):
    import threading

    import sandredu.agent.network as netmod

    n = FakeNeutron()
    pool = PortPool(n, "h1", 2, renames=False)

    class NoThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(netmod, "threading", types.SimpleNamespace(Thread=NoThread, Lock=threading.Lock))
    assert pool.give_back("net", "p9", port=dict(PORT)) is False        # the caller deletes it
    assert not pool.holds("p9") and pool.fill("net") == 2 and pool._checking is False


def test_a_port_lent_to_a_starting_sandbox_is_not_deleted_by_another_cleanup(parking):
    # until the start plugs it, no interface shows that a sandbox has the port; sb-a's leftover row names it
    # (second look at the review of rename_pool_ports)
    import sandredu.agent.network as netmod

    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    taken = mgr.pool.take("net-1")                            # a start has it and has not plugged it yet
    _ns, leg_a = mgr.names("sb-a")
    real = parking.__call__

    def ovs(*a, **kw):
        if a[:1] == (CONF.agent.ovs_vsctl,) and "find" in a:
            return _rows((leg_a, taken["id"], "sb-a"))
        return real(*a, **kw)
    netmod.sh = ovs
    n.list_ports = lambda **f: []
    mgr.cleanup("sb-a", None)
    assert n.deleted == [] and mgr.pool.holds(taken["id"])
    mgr.pool.settle(taken["id"])
    assert not mgr.pool.holds(taken["id"])


def test_a_start_settles_the_port_it_took(parking):
    n = FullNeutron()
    mgr = _manager(n)
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    h = mgr.prepare("sb-1", "net-1", None)
    assert h.port_id == "port-1" and not mgr.pool.holds("port-1")


def test_with_renames_a_checker_that_could_not_start_at_adoption_is_started_later(monkeypatch):
    import threading

    import sandredu.agent.network as netmod

    n = FakeNeutron([{"id": "x0", "network_id": "net", "device_owner": PortPool.OWNER}])
    pool = PortPool(n, "h1", 2)
    zoned = {"x0"}
    pool.released = lambda ids: {i for i in ids if i not in zoned}
    fails = [1]

    class Once(threading.Thread):
        def start(self):
            if fails:
                fails.pop()
                raise RuntimeError("can't start new thread")
            super().start()
    monkeypatch.setattr(netmod, "threading", types.SimpleNamespace(Thread=Once, Lock=threading.Lock))
    assert pool.adopt(in_use=set())["waiting"] == 1 and pool._checking is False
    zoned.clear()
    pool.fill("net")                                          # every take refills: the checker starts now
    assert _until(lambda: pool.holds("x0") and "x0" in [p["id"] for p in pool._ports.get("net", [])])


def test_renames_are_off_by_default():
    # proposal P24: without the renames cold creates under churn took 490 ms median against about 3.5 s
    assert CONF.agent.rename_pool_ports is False


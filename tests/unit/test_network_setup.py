"""The sandbox network is set up with one `ip -batch` per namespace: 7 processes instead of 13 (each costs a few ms
of every cold create and warm fill)."""

import threading
import time

from sandredu.conf import CONF


def test_prepare_batches_the_ip_commands(monkeypatch):
    import sandredu.agent.network as netmod

    calls = []
    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: calls.append((a, kw.get("input"))) or "")

    class N:
        def create_port(self, network_id, project_id, sandbox_id, host, device_owner=None):
            return {"id": "port-1", "mac_address": "fa:16:3e:00:00:01",
                    "fixed_ips": [{"subnet_id": "sub-1", "ip_address": "10.250.0.7"}]}

        def subnet(self, sid):
            return {"cidr": "10.250.0.0/16", "gateway_ip": "10.250.0.1", "dns_nameservers": ["10.250.0.2"]}

        def network(self, nid):
            return {"mtu": 1442}

    CONF.set_override("use_jailer", True, group="firecracker")
    try:
        mgr = netmod.NetworkManager("h1", neutron=N(), pool_size=0)
        monkeypatch.setattr(mgr, "wait_ovn_installed", lambda port, timeout, **kw: True)
        h = mgr.prepare("sb-1", "net-1", None)
    finally:
        CONF.clear_override("use_jailer", group="firecracker")
    ns, ovs_port = mgr.names("sb-1")
    assert len(calls) == 7, [c[0] for c in calls]
    batches = [inp for a, inp in calls if a[:4] == ("ip", "-n", ns, "-batch")]
    assert len(batches) == 2
    uid, gid = str(CONF.firecracker.jailer_uid), str(CONF.firecracker.jailer_gid)
    assert batches[0].splitlines() == ["link set lo up", f"tuntap add dev tap0 mode tap user {uid} group {gid}",
                                       # the same MAC in every namespace: a guest restored from a snapshot keeps its
                                       # neighbour entry for 169.254.0.1 (measured 2026-11-18)
                                       "link set tap0 address 06:00:a9:fe:00:01",
                                       "addr add 169.254.0.1/30 dev tap0", "link set tap0 mtu 1442 up"]
    assert batches[1].splitlines() == [f"link set {ovs_port} address fa:16:3e:00:00:01",
                                       f"link set {ovs_port} mtu 1442 up", f"addr add 10.250.0.7/16 dev {ovs_port}",
                                       "route add default via 10.250.0.1"]
    assert h.ip == "10.250.0.7" and h.mtu == 1442


def test_template_namespace_in_one_batch(monkeypatch):
    import sandredu.agent.network as netmod

    calls = []
    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: calls.append((a, kw.get("input"))) or "")
    mgr = netmod.NetworkManager("h1", neutron=object(), pool_size=0)
    h = mgr.template_netns("t-1")
    assert [a[:3] for a, _ in calls] == [("ip", "netns", "del"), ("ip", "netns", "add"), ("ip", "-n", h.netns)]
    assert calls[2][1].splitlines()[1:] == ["link set tap0 address 06:00:a9:fe:00:01", "addr add 169.254.0.1/30 dev tap0",
                                            "link set tap0 up"]


class _Neutron:
    """Enough Neutron for prepare(): ports with fixed IPs, a subnet, a network; `gone` port ids answer 404."""

    def __init__(self):
        self.made = 0
        self.gone = set()
        self.deleted = []

    def create_port(self, network_id, project_id, sandbox_id, host, device_owner=None):
        self.made += 1
        return {"id": f"port-{self.made}", "mac_address": f"fa:16:3e:00:00:{self.made:02x}",
                "fixed_ips": [{"subnet_id": "sub-1", "ip_address": f"10.250.0.{10 + self.made}"}]}

    def subnet(self, sid):
        return {"cidr": "10.250.0.0/16", "gateway_ip": "10.250.0.1", "dns_nameservers": []}

    def network(self, nid):
        return {"mtu": 1442}

    def port_exists(self, port_id):
        return port_id not in self.gone

    def update_port(self, port_id, values):
        if port_id in self.gone:
            raise RuntimeError("404 PortNotFound")
        return {"id": port_id, **values}

    def delete_port(self, port_id):
        self.deleted.append(port_id)

    def list_ports(self, **filters):
        return []

    def security_group_ids(self):
        return []


def test_a_pool_port_deleted_meanwhile_is_replaced(monkeypatch):
    # 11 soak sandboxes got a pool port that had been deleted: 30 s for ovn-installed, then no network (RUNLOG
    # 2026-11-07 13:26). Now the sandbox is unplugged and gets a new port.
    import sandredu.agent.network as netmod

    calls = []
    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: calls.append(a) or "")
    n = _Neutron()
    CONF.set_override("sandbox_network_id", "net-1", group="neutron")
    try:
        mgr = netmod.NetworkManager("h1", neutron=n, pool_size=1)
        mgr.pool.fill("net-1")                                   # port-1 in the pool
        n.gone.add("port-1")                                     # deleted behind the pool's back
        waits = []

        def wait(ovs_port, timeout, gone=None, **kw):
            waits.append(gone is not None)
            return not (gone is not None and gone())             # never installed while the port is gone
        monkeypatch.setattr(mgr, "wait_ovn_installed", wait)
        h = mgr.prepare("sb-1", "net-1", None)
    finally:
        CONF.clear_override("sandbox_network_id", group="neutron")
    assert waits == [True, False]                                # the pool port was probed, the new one not
    # a new port (the pool's refill made one meanwhile too, so its number depends on timing)
    assert h.port_id != "port-1" and h.timings["port_from_pool"] is False and h.timings["ovn_installed"]
    ns, ovs_port = mgr.names("sb-1")
    assert ("ip", "netns", "del", ns) in calls                   # the first plug was taken down
    assert any(a[:2] == (CONF.agent.ovs_vsctl, "--if-exists") and ovs_port in a for a in calls)


def test_waiting_for_ovn_stops_when_the_port_is_gone(monkeypatch):
    import sandredu.agent.network as netmod

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: "")      # never installed
    mgr = netmod.NetworkManager("h1", neutron=_Neutron(), pool_size=0)
    t0 = time.monotonic()
    assert mgr.wait_ovn_installed("sbx", timeout=10, gone=lambda: True, probe_after=0.05) is False
    assert time.monotonic() - t0 < 2
    t0 = time.monotonic()
    assert mgr.wait_ovn_installed("sbx", timeout=0.3, gone=lambda: False, probe_after=0.05) is False
    assert time.monotonic() - t0 >= 0.3                          # a port that exists is waited for


def test_a_cleanup_by_device_id_leaves_pool_ports_alone(monkeypatch):
    import sandredu.agent.network as netmod

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: "")
    n = _Neutron()
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=2)
    release = threading.Event()
    real_update = n.update_port
    n.update_port = lambda pid, values: release.wait(5) and real_update(pid, values)   # a slow rename
    n.list_ports = lambda **f: [{"id": "port-9", "device_id": f.get("device_id")}]      # still carries sb-1
    mgr.cleanup("sb-1", "port-9", recycle_network="net-1")      # back to the pool, rename in flight
    mgr.cleanup("sb-1", None)                                   # a second cleanup that looks it up
    release.set()
    deadline = time.monotonic() + 5
    while mgr.pool.count("net-1") < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert n.deleted == [] and mgr.pool.take("net-1")["id"] == "port-9"

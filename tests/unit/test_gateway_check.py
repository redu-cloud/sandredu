"""[agent] gateway_check_s: once OVN marked a port installed, the agent asks the subnet's gateway for its MAC (ARP) from
the sandbox's namespace. A recycled pool port on a Kolla 2026.1 cloud gave every sandbox that got it no egress while
Neutron, OVN's northbound and its southbound all showed it right and bound to the host (reported by the coordinating
session, 2026-11-15; RUNLOG). A pool port without an answer is deleted and replaced; a new port without one is used,
not recycled, and the check rests on that network for a while."""

import socket
import time
import types

import pytest

from sandredu.conf import CONF
from tests.unit.test_network_setup import _Neutron

MAC, IP, GW = "fa:16:3e:00:00:0b", "10.250.0.11", "10.250.0.1"
ROUTER_MAC = "fa:16:3e:aa:bb:cc"


def _reply(target_ip=GW, asker_ip=IP, asker_mac=MAC, sender_mac=ROUTER_MAC):
    """The ARP reply OVN's router pipeline sends back to the asking port."""
    import ipaddress

    me, them = bytes.fromhex(asker_mac.replace(":", "")), bytes.fromhex(sender_mac.replace(":", ""))
    return (me + them + b"\x08\x06" + b"\x00\x01\x08\x00\x06\x04\x00\x02" + them
            + ipaddress.IPv4Address(target_ip).packed + me + ipaddress.IPv4Address(asker_ip).packed).ljust(60, b"\0")


class FakeSocket:
    """An AF_PACKET socket bound to the port: `answer_after` requests are sent before the gateway's reply arrives
    (None: it never does). The kernel does not hand a packet socket the frames it sent itself (measured by the review
    of the check on a veth pair), so `extra` frames are the only other traffic it sees."""

    def __init__(self, answer_after=1, extra=()):
        self.answer_after = answer_after
        self.sent, self.bound, self.closed = [], None, False
        self.inbox = list(extra)
        self.timeout = None
        self.send_times = []

    def bind(self, addr):
        self.bound = addr

    def settimeout(self, t):
        self.timeout = t

    def send(self, frame):
        self.sent.append(frame)
        self.send_times.append(time.monotonic())
        if self.answer_after is not None and len(self.sent) >= self.answer_after:
            self.inbox.append(_reply())

    def recv(self, n):
        if self.inbox:
            return self.inbox.pop(0)
        time.sleep(self.timeout)
        raise socket.timeout("timed out")

    def close(self):
        self.closed = True


def test_the_request_and_the_reply_frames():
    import sandredu.agent.network as netmod

    req = netmod._arp_request(MAC, IP, GW)
    mac = bytes.fromhex(MAC.replace(":", ""))
    assert len(req) == 60 and req[:6] == b"\xff" * 6 and req[6:12] == mac and req[12:14] == b"\x08\x06"
    assert req[14:22] == b"\x00\x01\x08\x00\x06\x04\x00\x01"                  # Ethernet/IPv4, a request
    assert req[22:28] == mac and req[28:32] == bytes([10, 250, 0, 11])          # asked by the port's MAC and IP
    assert req[32:38] == b"\0" * 6 and req[38:42] == bytes([10, 250, 0, 1])     # for the gateway
    assert netmod._is_arp_reply(_reply(), GW, IP)
    assert not netmod._is_arp_reply(req, GW, IP)                                # a request, not an answer
    assert not netmod._is_arp_reply(_reply(asker_ip="10.250.0.12"), GW, IP)     # another port's answer
    assert not netmod._is_arp_reply(_reply(target_ip="10.250.0.2"), GW, IP)     # someone else's address
    assert not netmod._is_arp_reply(_reply()[:41], GW, IP)
    assert not netmod._is_arp_reply(b"\0" * 12 + b"\x08\x00" + _reply()[14:], GW, IP)   # not ARP


def _manager(monkeypatch, sock):
    import sandredu.agent.network as netmod

    made = []
    monkeypatch.setattr(netmod, "_socket_in_netns", lambda ns, *a: made.append((ns, a)) or sock)
    return netmod.NetworkManager("h1", neutron=_Neutron(), pool_size=0), made


def test_an_answer_is_seen_and_the_socket_is_made_for_the_sandbox_namespace(monkeypatch):
    import sandredu.agent.network as netmod

    s = FakeSocket(answer_after=2)
    mgr, made = _manager(monkeypatch, s)
    assert mgr.gateway_answers("sbx-1", "sb1", MAC, IP, GW, timeout=2.0) is True
    assert made == [("sbx-1", (socket.AF_PACKET, socket.SOCK_RAW, socket.htons(netmod.ETH_P_ARP)))]
    assert s.bound == ("sb1", 0) and len(s.sent) == 2 and s.closed
    assert s.send_times[1] - s.send_times[0] >= netmod.ARP_FIRST_GAP_S * 0.9    # asked again after 50 ms


def test_no_answer_within_the_timeout_is_false(monkeypatch):
    s = FakeSocket(answer_after=None, extra=[b"\0" * 60, _reply(asker_ip="10.250.0.12")])   # no answer for us
    mgr, _ = _manager(monkeypatch, s)
    t0 = time.monotonic()
    assert mgr.gateway_answers("sbx-1", "sb1", MAC, IP, GW, timeout=0.3) is False
    took = time.monotonic() - t0
    assert 0.3 <= took < 1.0 and s.closed
    gaps = [round(b - a, 2) for a, b in zip(s.send_times, s.send_times[1:])]
    assert len(s.sent) == 3 and gaps[0] >= 0.045 and gaps[1] >= 0.09           # at 0, 50 and 150 ms


def test_a_check_that_cannot_run_counts_as_none_and_is_logged_once(monkeypatch, caplog):
    import sandredu.agent.network as netmod

    mgr = netmod.NetworkManager("h1", neutron=_Neutron(), pool_size=0)
    # the real helper, on a namespace that does not exist: its thread's error reaches the caller
    with pytest.raises(OSError):
        netmod._socket_in_netns("sbx-no-such-namespace-here", socket.AF_INET, socket.SOCK_DGRAM)
    with caplog.at_level("WARNING", logger="sandredu.agent.network"):
        assert mgr.gateway_answers("sbx-no-such-namespace-here", "sb1", MAC, IP, GW, 0.5) is None
        assert mgr.gateway_answers("sbx-no-such-namespace-here", "sb1", MAC, IP, GW, 0.5) is None
    assert sum("cannot be checked at their gateway" in r.getMessage() for r in caplog.records) == 1

    class Unbindable(FakeSocket):
        def bind(self, addr):
            raise OSError(19, "No such device")
    s = Unbindable()
    monkeypatch.setattr(netmod, "_socket_in_netns", lambda ns, *a: s)
    assert mgr.gateway_answers("sbx-1", "sb1", MAC, IP, GW, 0.5) is None and s.closed and not s.sent
    s = FakeSocket()
    assert mgr.gateway_answers("sbx-1", "sb1", "fa:16:3e:zz:00:0b", IP, GW, 0.5) is None and s.closed   # bad MAC


class _RouterNeutron(_Neutron):
    """A network whose gateway address is a router's port (`router` False: none holds it; an exception: no answer)."""

    def __init__(self, router=True):
        super().__init__()
        self.router = router
        self.asked = 0

    def has_port_with_ip(self, network_id, ip):
        self.asked += 1
        if isinstance(self.router, Exception):
            raise self.router
        return self.router


@pytest.fixture
def shared():
    CONF.set_override("sandbox_network_id", "net-1", group="neutron")
    yield
    CONF.clear_override("sandbox_network_id", group="neutron")
    CONF.clear_override("gateway_check_s", group="agent")


def _until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)
    return cond()


def _plugging(monkeypatch, n, pool_size, silent_ips):
    """A manager whose OVN installs every port at once and whose gateway answers every port but `silent_ips`."""
    import sandredu.agent.network as netmod

    calls = []
    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: calls.append(a) or "")
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=pool_size)
    mgr.wait_ovn_installed = lambda port, timeout, **kw: True
    asked = []

    def answers(ns, dev, mac, ip, gw, timeout):
        asked.append(ip)
        assert gw == GW and timeout == CONF.agent.gateway_check_s
        return ip not in silent_ips
    mgr.gateway_answers = answers
    return mgr, calls, asked


def test_a_pool_port_without_an_answer_is_deleted_and_the_sandbox_gets_a_new_port(monkeypatch, shared):
    n = _RouterNeutron()
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=1, silent_ips={"10.250.0.11"})
    mgr.pool.fill("net-1")                                              # port-1 (10.250.0.11) in the pool
    h = mgr.prepare("sb-1", "net-1", None)
    assert asked[0] == "10.250.0.11" and h.port_id != "port-1" and h.ip in asked[1:]
    assert h.timings["port_from_pool"] is False and h.timings["gateway_answered"] is True
    assert h.timings["gateway_ms"] is not None and h.recyclable
    assert _until(lambda: "port-1" in n.deleted)                        # never handed out again
    ns, ovs_port = mgr.names("sb-1")
    assert ("ip", "netns", "del", ns) in calls                          # the first plug was taken down
    assert any(a[:2] == (CONF.agent.ovs_vsctl, "--if-exists") and ovs_port in a for a in calls)
    assert n.asked == 1                                                 # the router's port looked up once


def test_one_new_port_without_an_answer_is_kept_and_does_not_rest_the_check(monkeypatch, shared):
    # one silent new port says nothing about the network, so recycled pool ports are still checked after it (review
    # of the check: the first silent new port used to rest the check for a minute)
    n = _RouterNeutron()
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=0, silent_ips={"10.250.0.11"})
    h1 = mgr.prepare("sb-1", "net-1", None)
    assert h1.port_id == "port-1" and h1.timings["gateway_answered"] is False and not h1.recyclable
    assert n.deleted == [] and "net-1" not in mgr._gw_silent_until    # in use: deleted when its sandbox goes
    h2 = mgr.prepare("sb-2", "net-1", None)                             # still checked; its answer resets the count
    assert asked == ["10.250.0.11", "10.250.0.12"] and h2.timings["gateway_answered"] is True and h2.recyclable
    assert mgr._gw_fails.get("net-1", 0) == 0


def test_two_ports_in_a_row_without_an_answer_rest_the_check(monkeypatch, shared):
    import sandredu.agent.network as netmod

    n = _RouterNeutron()
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=0,
                                  silent_ips={"10.250.0.11", "10.250.0.12", "10.250.0.14"})
    mgr.prepare("sb-1", "net-1", None)
    h2 = mgr.prepare("sb-2", "net-1", None)
    assert h2.timings["gateway_answered"] is False and not h2.recyclable
    assert mgr._gw_silent_until["net-1"] > time.monotonic()
    h3 = mgr.prepare("sb-3", "net-1", None)                             # resting: not checked
    assert asked == ["10.250.0.11", "10.250.0.12"] and h3.timings["gateway_answered"] is None and h3.recyclable
    mgr._gw_silent_until["net-1"] = time.monotonic() - 1                # a minute later, still silent
    h4 = mgr.prepare("sb-4", "net-1", None)
    assert asked[-1] == "10.250.0.14" and h4.timings["gateway_answered"] is False
    assert mgr._gw_silent_until["net-1"] > time.monotonic()            # rests again at once
    assert netmod.GATEWAY_SILENT_S == 60.0


def test_a_silent_network_costs_no_pool_ports(monkeypatch, shared):
    # once ports in a row got no answer, a pool port without one is not blamed: replacing it would only cost a
    # Neutron delete and create on each create after every rest (review of the check)
    n = _RouterNeutron()
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=1, silent_ips={f"10.250.0.{i}" for i in range(11, 30)})
    mgr._gw_fails["net-1"] = 2                                          # silent before the last rest
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    h = mgr.prepare("sb-1", "net-1", None)
    assert h.port_id == "port-1" and h.timings["port_from_pool"] is True and len(asked) == 1
    assert h.timings["gateway_answered"] is False and not h.recyclable
    time.sleep(0.1)
    assert n.deleted == []


def test_a_failed_replacement_rests_the_check_instead_of_trying_more_ports(monkeypatch, shared):
    n = _RouterNeutron()
    # every port silent: the pool port, then the new one; no third port, and the check rests
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=1, silent_ips={f"10.250.0.{i}" for i in range(11, 30)})
    mgr.pool.fill("net-1")
    h = mgr.prepare("sb-1", "net-1", None)
    assert len(asked) == 2 and h.timings["gateway_answered"] is False and not h.recyclable
    assert mgr._gw_silent_until["net-1"] > time.monotonic()


def test_no_check_without_a_router_port_when_off_or_off_the_shared_network(monkeypatch, shared):
    for neutron, override, network in [(_RouterNeutron(router=False), None, "net-1"),
                                       (_RouterNeutron(), 0.0, "net-1"),
                                       (_RouterNeutron(), None, "net-2")]:
        if override is not None:
            CONF.set_override("gateway_check_s", override, group="agent")
        mgr, calls, asked = _plugging(monkeypatch, neutron, pool_size=0, silent_ips={"10.250.0.11"})
        h = mgr.prepare("sb-1", network, None)
        assert asked == [] and h.timings["gateway_answered"] is None and h.timings["gateway_ms"] is None
        CONF.clear_override("gateway_check_s", group="agent")


def test_an_unknown_router_skips_the_check_and_is_asked_again(monkeypatch, shared):
    n = _RouterNeutron(router=RuntimeError("Neutron answered 503"))
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=0, silent_ips=set())
    mgr.prepare("sb-1", "net-1", None)
    mgr.prepare("sb-2", "net-1", None)
    assert asked == [] and n.asked == 2                                 # not cached: asked for each port
    n.router = True
    h = mgr.prepare("sb-3", "net-1", None)
    assert asked == ["10.250.0.13"] and h.timings["gateway_answered"] is True


def test_no_check_when_ovn_never_installed_the_port(monkeypatch, shared):
    n = _RouterNeutron()
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=0, silent_ips=set())
    mgr.wait_ovn_installed = lambda port, timeout, **kw: False
    h = mgr.prepare("sb-1", "net-1", None)
    assert asked == [] and h.timings["ovn_installed"] is False and h.timings["gateway_answered"] is None


def test_the_log_names_every_interface_that_carries_the_port(monkeypatch):
    import sandredu.agent.network as netmod

    seen = []
    out = {"rows": '"sb0123456789a",7\n"sb9876543210f",9\n'}
    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: seen.append(a) or out["rows"])
    mgr = netmod.NetworkManager("h1", neutron=_Neutron(), pool_size=0)
    rows = mgr._iface_rows("port-1")
    assert rows == [("sb0123456789a", "7"), ("sb9876543210f", "9")]
    assert netmod._iface_text(rows) == "sb0123456789a (ofport 7), sb9876543210f (ofport 9)"
    assert seen[0][-3:] == ("find", "Interface", "external_ids:iface-id=port-1")
    out["rows"] = ""
    assert netmod._iface_text(mgr._iface_rows("port-1")) == "none"


def test_with_parking_a_replaced_pool_port_takes_its_interface_along(monkeypatch, shared):
    CONF.set_override("park_pool_ports", True, group="agent")
    try:
        n = _RouterNeutron()
        mgr, calls, asked = _plugging(monkeypatch, n, pool_size=1, silent_ips={"10.250.0.11"})
        mgr.pool.fill("net-1")
        mgr.pool.fill_async = lambda network_id: None
        h = mgr.prepare("sb-1", "net-1", None)
    finally:
        CONF.clear_override("park_pool_ports", group="agent")
    dev = mgr.park_name("port-1")
    assert any(a[:3] == (CONF.agent.ovs_vsctl, "--if-exists", "del-port") and dev in a for a in calls)
    assert _until(lambda: "port-1" in n.deleted) and h.port_id != "port-1" and h.ovs_port == mgr.park_name(h.port_id)


def test_with_renames_a_replaced_pool_port_is_deleted_after_its_rename(monkeypatch, shared):
    CONF.set_override("rename_pool_ports", True, group="agent")
    try:
        n = _RouterNeutron()
        order = []
        n.update_port = lambda pid, values: order.append(("rename", pid)) or {"id": pid, **values}
        real_delete = n.delete_port
        n.delete_port = lambda pid: order.append(("delete", pid)) or real_delete(pid)
        mgr, calls, asked = _plugging(monkeypatch, n, pool_size=1, silent_ips={"10.250.0.11"})
        mgr.pool.fill("net-1")
        mgr.pool.fill_async = lambda network_id: None
        h = mgr.prepare("sb-1", "net-1", None)
    finally:
        CONF.clear_override("rename_pool_ports", group="agent")
    assert _until(lambda: ("delete", "port-1") in order) and h.port_id != "port-1"
    assert order.index(("rename", "port-1")) < order.index(("delete", "port-1"))


def _two_interfaces(monkeypatch, rows):
    """`sh` that finds `rows` (CSV of name,ofport) for port-1's iface-id and records every call."""
    import sandredu.agent.network as netmod

    calls = []

    def sh(*a, **kw):
        calls.append(a)
        return rows if "find" in a and "external_ids:iface-id=port-1" in a else ""
    monkeypatch.setattr(netmod, "sh", sh)
    return calls


def test_a_pool_port_ovn_never_installed_while_another_interface_has_it_is_replaced(monkeypatch, shared):
    # ovn-controller marks only the interface it bound installed: a leftover interface with the port's id keeps it
    n = _RouterNeutron()
    mgr, _, asked = _plugging(monkeypatch, n, pool_size=1, silent_ips=set())
    _two_interfaces(monkeypatch, '"sb0123456789a",36\n"sbleftover0001",12\n')
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    waits = iter([False, True])
    mgr.wait_ovn_installed = lambda port, timeout, **kw: next(waits)
    h = mgr.prepare("sb-1", "net-1", None)
    assert h.port_id != "port-1" and h.timings["ovn_installed"] is True and h.recyclable
    assert _until(lambda: "port-1" in n.deleted)


def test_a_port_ovn_never_installed_alone_is_kept_and_its_interface_logged(monkeypatch, shared, caplog):
    n = _RouterNeutron()
    mgr, _, asked = _plugging(monkeypatch, n, pool_size=1, silent_ips=set())
    _two_interfaces(monkeypatch, '"sb0123456789a",36\n')
    mgr.pool.fill("net-1")
    mgr.pool.fill_async = lambda network_id: None
    mgr.wait_ovn_installed = lambda port, timeout, **kw: False
    with caplog.at_level("WARNING", logger="sandredu.agent.network"):
        h = mgr.prepare("sb-1", "net-1", None)
    assert h.port_id == "port-1" and h.timings["ovn_installed"] is False and not h.recyclable and asked == []
    assert any("sb0123456789a (ofport 36)" in r.getMessage() for r in caplog.records)
    assert n.deleted == []


def test_the_router_lookup_asks_neutron_for_the_gateway_address():
    import sandredu.agent.network as netmod

    class Adapter:
        def __init__(self, ports, status=200):
            self.ports, self.status, self.asked = ports, status, []

        def get(self, url, params=None, raise_exc=True):
            self.asked.append((url, params, raise_exc))
            return types.SimpleNamespace(status_code=self.status, json=lambda: {"ports": self.ports}, text="busy")

    a = Adapter([{"id": "router-port"}])
    assert netmod.Neutron(adapter=a).has_port_with_ip("net-1", GW) is True
    assert a.asked == [("/v2.0/ports", {"network_id": "net-1", "fixed_ips": f"ip_address={GW}", "fields": "id"},
                        False)]
    assert netmod.Neutron(adapter=Adapter([])).has_port_with_ip("net-1", GW) is False
    with pytest.raises(RuntimeError):
        netmod.Neutron(adapter=Adapter([], status=503)).has_port_with_ip("net-1", GW)


def test_a_gateway_no_port_holds_is_logged_once(monkeypatch, shared, caplog):
    n = _RouterNeutron(router=False)
    mgr, calls, asked = _plugging(monkeypatch, n, pool_size=0, silent_ips=set())
    with caplog.at_level("INFO", logger="sandredu.agent.network"):
        mgr.prepare("sb-1", "net-1", None)
        mgr._net_cache.clear()                                          # a minute later: asked again
        mgr.prepare("sb-2", "net-1", None)
    assert asked == [] and n.asked == 2
    assert sum("no Neutron port holds the gateway" in r.getMessage() for r in caplog.records) == 1

"""Egress: names the guest claims are checked, and only TCP (through the proxy) and DNS leave the sandbox
(security review, finding 3)."""

import socket
import struct
import threading
import types

from sandredu.conf import CONF
from sandredu.shim.egress import EgressProxy, resolve_a


def _answer(query: bytes, records: list[tuple[int, bytes]], rcode: int = 0) -> bytes:
    """A DNS response to `query`: answers as (type, rdata), names as pointers to the question."""
    qid = query[:2]
    question = query[12:]
    out = qid + struct.pack(">HHHHH", 0x8180 | rcode, 1, len(records), 0, 0) + question
    for rtype, rdata in records:
        out += b"\xc0\x0c" + struct.pack(">HHIH", rtype, 1, 60, len(rdata)) + rdata
    return out


def _fake_resolver(records, rcode=0):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))

    def serve():
        try:
            q, addr = s.recvfrom(4096)
            s.sendto(_answer(q, records, rcode), addr)
        except OSError:
            pass

    threading.Thread(target=serve, daemon=True).start()
    return s


def test_resolve_a_reads_answers(monkeypatch):
    cname = b"\x03cdn\x07example\x03net\x00"
    srv = _fake_resolver([(5, cname), (1, bytes([151, 101, 0, 223])), (1, bytes([151, 101, 64, 223]))])
    port = srv.getsockname()[1]
    real_sendto = socket.socket.sendto
    # resolve_a talks to port 53; send it to the fake resolver's port instead
    monkeypatch.setattr(socket.socket, "sendto", lambda self, data, addr: real_sendto(
        self, data, (addr[0], port) if addr[1] == 53 else addr))
    try:
        assert resolve_a("pypi.org", "127.0.0.1") == ["151.101.0.223", "151.101.64.223"]
    finally:
        srv.close()
    srv = _fake_resolver([], rcode=3)                       # NXDOMAIN
    monkeypatch.setattr(socket.socket, "sendto", lambda self, data, addr: real_sendto(
        self, data, (addr[0], srv.getsockname()[1]) if addr[1] == 53 else addr))
    try:
        assert resolve_a("nope.invalid", "127.0.0.1") == []
    finally:
        srv.close()
    assert resolve_a("bücher.example", "127.0.0.1") == []      # not plain ASCII: not looked up
    assert resolve_a("a" * 64 + ".com", "127.0.0.1") == []


def test_names_the_guest_claims_are_checked(monkeypatch):
    p = EgressProxy("ns", log_event=lambda *a: {"seq": 1}, decide=lambda d: types.SimpleNamespace(allowed=True),
                    resolver="169.254.0.1")
    known = {"pypi.org": ["151.101.0.223", "151.101.64.223"]}
    monkeypatch.setattr(p, "_addresses", lambda host: known.get(host, []))
    d = {"dst_ip": "151.101.64.223", "host": "pypi.org"}
    assert p._check_name("pypi.org", "151.101.64.223", d) == "151.101.64.223" and d["host"] == "pypi.org"
    # a forged name: the connection goes to the name's own address, not the requested one
    d = {"dst_ip": "203.0.113.9", "host": "pypi.org"}
    assert p._check_name("pypi.org", "203.0.113.9", d) == "151.101.0.223"
    assert d["dst_ip"] == "151.101.0.223" and d["dst_ip_requested"] == "203.0.113.9" and d["host"] == "pypi.org"
    # a name the resolver does not know cannot pass a rule
    d = {"dst_ip": "203.0.113.9", "host": "internal.corp"}
    assert p._check_name("internal.corp", "203.0.113.9", d) == "203.0.113.9"
    assert d["host"] == "" and d["host_claimed"] == "internal.corp"
    # an address literal counts only when it is the destination
    d = {"dst_ip": "203.0.113.9", "host": "203.0.113.9"}
    assert p._check_name("203.0.113.9", "203.0.113.9", d) == "203.0.113.9" and d["host"] == "203.0.113.9"
    d = {"dst_ip": "203.0.113.9", "host": "151.101.0.223"}
    p._check_name("151.101.0.223", "203.0.113.9", d)
    assert d["host"] == "" and d["host_claimed"] == "151.101.0.223"


def test_an_allowlist_rule_no_longer_passes_a_forged_name(monkeypatch):
    from sandredu.shim.rules import RuleSet

    rules = RuleSet([{"id": "allow-pypi", "source": "net", "kind": "egress.connect",
                      "match": {"host": "^(?!pypi\\.org$)"}, "action": "deny"}])
    p = EgressProxy("ns", log_event=lambda *a: {"seq": 1}, decide=lambda d: rules.evaluate("net", "egress.connect", d),
                    resolver="169.254.0.1")
    monkeypatch.setattr(p, "_addresses", lambda host: {"pypi.org": ["151.101.0.223"]}.get(host, []))
    d = {"dst_ip": "203.0.113.9", "dst_port": 443, "host": "pypi.org", "proto": "tls"}
    target = p._check_name("pypi.org", "203.0.113.9", d)
    assert rules.evaluate("net", "egress.connect", d).allowed and target == "151.101.0.223"
    d = {"dst_ip": "203.0.113.9", "dst_port": 443, "host": "evil.example", "proto": "tls"}
    p._check_name("evil.example", "203.0.113.9", d)
    assert not rules.evaluate("net", "egress.connect", d).allowed


def _ruleset(monkeypatch, **conf):
    import sandredu.agent.network as netmod

    for k, v in conf.items():
        CONF.set_override(k, v, group="agent")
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

    mgr = netmod.NetworkManager("h1", neutron=N(), pool_size=0)
    monkeypatch.setattr(mgr, "wait_ovn_installed", lambda port, timeout, **kw: True)
    try:
        mgr.prepare("sb-1", "net-1", "p1")
    finally:
        for k in conf:
            CONF.clear_override(k, group="agent")
    return next(inp for a, inp in calls if "nft" in a)


def test_only_tcp_and_dns_leave_the_namespace(monkeypatch):
    rs = _ruleset(monkeypatch)
    assert "chain forward { type filter hook forward priority filter; policy drop;" in rs
    assert "ct state established,related accept" in rs
    assert 'ip daddr 10.250.0.2 udp dport 53 accept' in rs
    assert "chain out { type nat hook output priority -100;" in rs and "dnat to 10.250.0.2" in rs
    assert "ip saddr 169.254.0.1 snat to 10.250.0.7" in rs           # so the proxy's own queries get answers
    assert "redirect to :15001" in rs
    # without the proxy or with `all`, IPv4 UDP and ICMP are routed out; IPv6 is never forwarded (test_netns_ipv6.py)
    rs = _ruleset(monkeypatch, egress_non_tcp="all")
    assert "table inet sandredu_filter" not in rs and "table ip6 sandredu_v6 {" in rs
    rs = _ruleset(monkeypatch, egress_proxy=False)
    assert "table inet sandredu_filter" not in rs and "redirect" not in rs and "table ip6 sandredu_v6 {" in rs

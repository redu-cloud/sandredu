"""Sandboxes have IPv4 only (release review of 21 Nov 2026). The egress proxy, its rules, the platform's deny list (IPv4
networks only: hostcheck.config_problems) and the namespace's NAT are IPv4. With [agent] egress_non_tcp = all no filter
stood between the guest's IPv6 and the network, only the namespace's IPv6 forwarding setting, which a host whose new
namespaces inherit its own (net.core.devconf_inherit_init_net 1 or 3, with its IPv6 forwarding on) turns on; then the
guest's IPv6 went out past the proxy and the deny list. Every sandbox namespace now drops all forwarded IPv6, in either
mode."""

import pytest

from sandredu.conf import CONF


class _Neutron:
    def create_port(self, network_id, project_id, sandbox_id, host, device_owner=None):
        return {"id": "port-1", "mac_address": "fa:16:3e:00:00:01",
                "fixed_ips": [{"subnet_id": "sub-1", "ip_address": "10.250.0.7"}]}

    def subnet(self, sid):
        return {"cidr": "10.250.0.0/16", "gateway_ip": "10.250.0.1", "dns_nameservers": ["10.250.0.2"]}

    def network(self, nid):
        return {"mtu": 1442}


@pytest.mark.parametrize("non_tcp", ["dns", "all"])
def test_no_ipv6_is_forwarded_between_the_guest_and_the_network_in_either_mode(monkeypatch, non_tcp):
    import sandredu.agent.network as netmod

    calls = []
    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: calls.append((a, kw.get("input"))) or "")
    CONF.set_override("egress_non_tcp", non_tcp, group="agent")
    try:
        mgr = netmod.NetworkManager("h1", neutron=_Neutron(), pool_size=0)
        monkeypatch.setattr(mgr, "wait_ovn_installed", lambda port, timeout, **kw: True)
        mgr.prepare("sb-1", "net-1", None)
    finally:
        CONF.clear_override("egress_non_tcp", group="agent")
    nft = [inp for a, inp in calls if a[-3:] == ("nft", "-f", "-")]
    assert len(nft) == 1
    lines = nft[0].splitlines()
    assert "table ip6 sandredu_v6 {" in lines, nft[0]
    i = lines.index("table ip6 sandredu_v6 {")
    # a base chain whose policy drops and that accepts nothing: a drop at the hook is final for every packet
    assert lines[i + 1:i + 4] == [" chain forward { type filter hook forward priority filter; policy drop;", " }",
                                  "}"]

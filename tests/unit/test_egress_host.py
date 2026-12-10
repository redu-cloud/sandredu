"""The host itself is never a destination of a sandbox's egress proxy, whatever [agent] egress_deny_cidrs holds (release
review of 21 Nov 2026). The proxy refused loopback, 0.0.0.0, multicast and link-local addresses, and the deny list's
networks; an address of the host outside the list (a public one, or any with an empty list) went on to the sandbox's
rules and was connected, also when a name the guest sent resolved to it. The host's own addresses are the LOCAL routes
of the owner process's network namespace (the host's: /proc/self/net/fib_trie), refused as `local`."""

import socket
import time

import pytest

from sandredu.shim import egress
from tests.unit.test_egress_deny import _proxy, _run

# A deny list of the private and special ranges (21 Nov 2026), its IPv4 part: the IPv6 ranges are not proxied at all (IPv4 only)
RULING_V4 = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"]

# a host with a management address (10.20.30.119), a public one (203.0.113.10) and a prefix bound to lo (198.51.100.0/24),
# as the kernel writes fib_trie: a leaf, then one line per route of it (scope, type)
FIB = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 10.20.30.0/24 2 0 2
        +-- 10.20.30.0/25 2 0 1
           |-- 10.20.30.0
              /24 link UNICAST
           |-- 10.20.30.119
              /32 host LOCAL
        |-- 10.20.30.255
           /32 link BROADCAST
     +-- 127.0.0.0/8 2 0 2
        +-- 127.0.0.0/31 1 0 0
           |-- 127.0.0.0
              /8 host LOCAL
           |-- 127.0.0.1
              /32 host LOCAL
        |-- 127.255.255.255
           /32 link BROADCAST
     |-- 198.51.100.0
        /24 host LOCAL
     +-- 203.0.113.0/24 2 0 2
        |-- 203.0.113.0
           /24 link UNICAST
        |-- 203.0.113.10
           /32 host LOCAL
        |-- 203.0.113.255
           /32 link BROADCAST
Local:
  +-- 0.0.0.0/0 3 0 5
     |-- 10.20.30.119
        /32 host LOCAL
"""


@pytest.fixture
def host_fib(tmp_path, monkeypatch):
    path = tmp_path / "fib_trie"
    path.write_text(FIB)
    monkeypatch.setattr(egress, "HOST_FIB", str(path), raising=False)
    return path


@pytest.mark.parametrize("deny", [[], RULING_V4])
def test_the_hosts_own_addresses_are_refused_whatever_the_deny_list_holds(host_fib, deny):
    # its own subnet holds the host's management address: the subnet stays open, the host does not
    p, _, _ = _proxy(deny=deny, own=["10.20.30.0/24"])
    for ip in ("203.0.113.10", "10.20.30.119", "198.51.100.7", "127.0.0.1", "0.0.0.0"):
        assert p._local(ip, 443), ip
    for ip in ("203.0.113.11", "10.20.30.120", "93.184.216.34"):        # neighbours of the host are not the host
        assert not p._local(ip, 443), ip
    assert not p._platform_denied("10.20.30.120")                        # its own subnet, as before


def test_a_connection_to_the_host_is_refused_before_the_sandboxs_rules(host_fib, monkeypatch):
    p, log, decided = _proxy(deny=RULING_V4, own=["10.20.30.0/24"])
    tried = _run(p, monkeypatch, ("203.0.113.10", 8443))
    assert tried == [] and decided == []
    note = [d for k, d in log if k == "egress.refused"]
    assert note and note[0]["reason"] == "local" and note[0]["dst_ip"] == "203.0.113.10"


def test_a_name_that_resolves_to_the_host_is_refused(host_fib, monkeypatch):
    p, log, decided = _proxy(deny=[], resolver="169.254.0.1")
    monkeypatch.setattr(p, "_addresses", lambda host: ["203.0.113.10"] if host == "agent.attacker.example" else [])
    tried = _run(p, monkeypatch, ("93.184.216.34", 80), first=b"GET / HTTP/1.1\r\nHost: agent.attacker.example\r\n\r\n")
    assert tried == [] and decided == []
    note = [d for k, d in log if k == "egress.refused"]
    assert note and note[0]["reason"] == "local" and note[0]["host"] == "agent.attacker.example"


def test_an_address_the_host_gets_later_is_refused_too_and_a_failed_read_keeps_the_last_list(host_fib, monkeypatch):
    p, _, _ = _proxy(deny=[])
    assert not p._local("203.0.113.20", 443)
    host_fib.write_text(FIB + "     |-- 203.0.113.20\n        /32 host LOCAL\n")
    now = time.monotonic() + egress.HOST_REFRESH_S + 1
    monkeypatch.setattr(egress.time, "monotonic", lambda: now)
    assert p._local("203.0.113.20", 443)
    host_fib.unlink()                                                   # unreadable now: the last list stays
    now += egress.HOST_REFRESH_S + 1
    assert p._local("203.0.113.20", 443) and p._local("203.0.113.10", 443)


def test_the_list_is_the_local_routes_of_fib_trie(host_fib):
    got = [str(n) for n in egress.host_local_networks(str(host_fib))]
    assert got == ["10.20.30.119/32", "127.0.0.0/8", "127.0.0.1/32", "198.51.100.0/24", "203.0.113.10/32"]
    assert egress.host_local_networks(str(host_fib) + ".missing") == []


def test_the_agent_refuses_to_start_when_the_proxy_could_not_read_the_hosts_addresses(tmp_path, monkeypatch):
    from sandredu.agent import hostcheck
    from sandredu.conf import CONF

    assert not [p for p in hostcheck.config_problems() if "own addresses" in p]       # this machine's own: readable
    monkeypatch.setattr(egress, "HOST_FIB", str(tmp_path / "missing"))
    assert [p for p in hostcheck.config_problems() if "own addresses" in p]
    CONF.set_override("egress_proxy", False, group="agent")
    try:
        assert not [p for p in hostcheck.config_problems() if "own addresses" in p]   # no proxy, nothing to read
    finally:
        CONF.clear_override("egress_proxy", group="agent")


def test_this_hosts_own_address_is_refused_by_a_proxy_made_as_the_owner_process_makes_it():
    """The real kernel's view: the address this machine's traffic leaves from, read without the parser."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))                                # no packet is sent for a UDP connect
        mine = probe.getsockname()[0]
    except OSError:
        pytest.skip("no IPv4 route on this machine")
    finally:
        probe.close()
    p, _, _ = _proxy(deny=[], own=[])
    assert p._local(mine, 22), mine

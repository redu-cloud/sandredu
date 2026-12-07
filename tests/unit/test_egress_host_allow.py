"""[agent] egress_host_allow (27 Nov 2026): the host's own address and port pairs a sandbox may reach although the
egress proxy refuses the host's own addresses. Measured on production: redu's single public entry point (Nginx Proxy
Manager on 80 and 443, every *.redu.cloud name) is on one host's own public address, so a sandbox placed on
that host reached no *.redu.cloud name at all (egress.refused, reason local). Only an exact address and port of
the list goes on; the host's other ports on that address, its other addresses, loopback, link-local and the proxy's
own port stay refused, and the platform's deny list and the sandbox's rules still apply after."""

import json
import pathlib
import types
import uuid

import pytest

from sandredu.agent import hostcheck
from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim import egress
from sandredu.shim.core import Shim
from tests.unit.fakes import FakeEngine
from tests.unit.test_egress_deny import _proxy, _run
from tests.unit.test_egress_host import host_fib  # noqa: F401  (a fixture: the host 10.20.30.119, 203.0.113.10, ...)

ENTRY = ["203.0.113.10:443", "203.0.113.10:80"]          # the host's public address, the entry point


def test_an_allowed_address_and_port_is_not_local(host_fib):
    p, _, _ = _proxy(deny=[], host_allow=ENTRY)
    assert not p._local("203.0.113.10", 443) and not p._local("203.0.113.10", 80)


def test_the_same_address_on_another_port_stays_refused(host_fib):
    p, _, _ = _proxy(deny=[], host_allow=ENTRY)
    for port in (22, 81, 9070, 9071, 8443):
        assert p._local("203.0.113.10", port), port


def test_the_hosts_other_addresses_stay_refused(host_fib):
    p, _, _ = _proxy(deny=[], host_allow=ENTRY)
    assert p._local("10.20.30.119", 443) and p._local("198.51.100.7", 443)


def test_loopback_link_local_and_the_proxys_own_port_are_never_allowed(host_fib):
    p, _, _ = _proxy(deny=[], host_allow=["127.0.0.1:443", "169.254.169.254:80", "0.0.0.0:443",
                                          f"203.0.113.10:{egress.DEFAULT_PORT}"])
    assert p._local("127.0.0.1", 443) and p._local("169.254.169.254", 80) and p._local("0.0.0.0", 443)
    assert p._local("203.0.113.10", egress.DEFAULT_PORT)
    assert not p._local("169.254.0.1", 53) and p._local("169.254.0.1", 80)     # the resolver's DNS only, as before


def test_an_empty_list_is_todays_behaviour(host_fib):
    for allow in (None, [], ["not an entry", "203.0.113.10", "203.0.113.10:0", "[2001:db8::1]:443"]):
        p, _, _ = _proxy(deny=[], host_allow=allow)
        assert p.host_allow == set() and p._local("203.0.113.10", 443), allow


def test_through_the_proxy_the_allowed_pair_goes_on_to_the_rules_and_another_port_is_refused(host_fib, monkeypatch):
    p, log, decided = _proxy(deny=[], host_allow=ENTRY)
    assert _run(p, monkeypatch, ("203.0.113.10", 443)) == [("203.0.113.10", 443)]
    assert decided and decided[0]["dst_ip"] == "203.0.113.10"
    p, log, decided = _proxy(deny=[], host_allow=ENTRY)
    assert _run(p, monkeypatch, ("203.0.113.10", 22)) == [] and decided == []
    assert [d for k, d in log if k == "egress.refused"][0]["reason"] == "local"


def test_the_check_after_the_name_lookup_is_the_same(host_fib, monkeypatch):
    # a guest that connects to a public address and names a host whose address is the host's own: the second check
    # (after the lookup) applies the same rule, by the port the guest connected to
    for port, through in ((443, True), (8443, False)):
        p, log, decided = _proxy(deny=[], host_allow=ENTRY, resolver="169.254.0.1")
        monkeypatch.setattr(p, "_addresses", lambda host: ["203.0.113.10"] if host == "api.example.test" else [])
        tried = _run(p, monkeypatch, ("93.184.216.34", port),
                     first=b"GET / HTTP/1.1\r\nHost: api.example.test\r\n\r\n")
        if through:
            assert tried == [("203.0.113.10", port)] and decided, (port, log)
        else:
            assert tried == [] and decided == [], port
            assert [d for k, d in log if k == "egress.refused"][0]["reason"] == "local"


def test_the_platforms_deny_list_still_applies_after(host_fib, monkeypatch):
    p, log, decided = _proxy(deny=["10.0.0.0/8"], own=[], host_allow=["10.20.30.119:443"])
    assert not p._local("10.20.30.119", 443)                              # past the host check
    assert _run(p, monkeypatch, ("10.20.30.119", 443)) == [] and decided == []
    assert [d for k, d in log if k == "egress.refused"][0]["reason"] == "platform"


@pytest.mark.parametrize("allow, proxy, problem", [
    (["192.0.2.20:443", "192.0.2.20:80"], True, None),
    ([], False, None),
    (["192.0.2.20"], True, "not an IPv4 ADDRESS:PORT"),
    (["192.0.2.20:0"], True, "not an IPv4 ADDRESS:PORT"),
    (["[2001:db8::1]:443"], True, "not an IPv4 ADDRESS:PORT"),
    (["127.0.0.1:443"], True, "never lets a sandbox reach it"),
    (["169.254.169.254:80"], True, "never lets a sandbox reach it"),
    (["192.0.2.20:15001"], True, "the egress proxy's own port"),
    (["192.0.2.20:443"], False, "egress_proxy is off"),
])
def test_the_agent_refuses_to_start_with_a_list_that_would_not_do_what_it_says(allow, proxy, problem):
    CONF.set_override("egress_deny_cidrs", [], group="agent")
    CONF.set_override("egress_host_allow", allow, group="agent")
    CONF.set_override("egress_proxy", proxy, group="agent")
    CONF.set_override("egress_port", 15001, group="agent")
    found = [f for f in hostcheck.config_problems() if "egress_host_allow" in f]
    if problem is None:
        assert found == []
    else:
        assert len(found) == 1 and problem in found[0], found


def test_the_owner_process_gives_its_proxy_the_list(monkeypatch):
    seen = {}

    class Proxy:
        def __init__(self, netns, log_event, decide, **kw):
            seen.update(kw)

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(egress, "EgressProxy", Proxy)
    engine = FakeEngine()
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", network=True)
    sid = str(uuid.uuid4())
    shim = Shim(sid, root / sid[:8], engine.build_snapshot(tpl, root / "snap"), engine, netns="sbx-test",
                egress_port=15001, egress_host_allow=ENTRY)
    shim.start(warm=True)
    assert seen["host_allow"] == ENTRY
    shim.destroy()


def test_the_agent_writes_it_into_the_owner_process_configuration(tmp_path):
    from sandredu.agent.shims import ShimSupervisor

    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    CONF.set_override("vmm_socket", str(tmp_path / "no-vmm.sock"), group="agent")
    sup = ShimSupervisor(tmp_path / "sandboxes", {"fake": FakeEngine()}, {})
    with pytest.raises(Exception):  # noqa: B017 - whatever the missing vmm raises
        sup.start("sb-1", "fake", types.SimpleNamespace(directory=tmp_path / "snap"), warm=True, netns="sbx-1",
                  egress_port=15001, egress_host_allow=ENTRY)
    cfg = json.loads((tmp_path / "sandboxes" / "sb-1.shim.json").read_text())
    assert cfg["egress_host_allow"] == ENTRY


# -- its review (27 Nov) ------------------------------------------------------------------------------------------
def test_a_listed_address_has_only_its_listed_ports_on_every_host(monkeypatch):
    # finding 2: on another host the address is not its own, so the host check let every port of it through (22,
    # 81: SSH and a proxy's admin page on the entry point); an address named in the list is the
    # cloud's entry point: only its listed ports, wherever the sandbox runs
    monkeypatch.setattr(egress, "host_local_networks", lambda path=None: [])      # a host where it is not local
    p, log, decided = _proxy(deny=[], host_allow=ENTRY)
    assert not p._local("203.0.113.10", 443) and not p._local("203.0.113.10", 80)
    for port in (22, 81, 9070):
        assert p._local("203.0.113.10", port), port
    assert not p._local("203.0.113.11", 22)                     # an address the list does not name: as before
    assert _run(p, monkeypatch, ("203.0.113.10", 81)) == [] and decided == []
    assert [d for k, d in log if k == "egress.refused"][0]["reason"] == "local"


@pytest.mark.parametrize("entry", ["192.0.2.20:²", "192.0.2.20:٤٤٣",
                                   "192.0.2.20:４４３", "192.0.2.20:" + "4" * 5000, "192.0.2.20:65536"])
def test_ports_are_ascii_digits_and_the_agent_reports_others_cleanly(entry):
    # finding 3: str.isdigit() took "²" (int() then raised in the agent's check and in each proxy) and other scripts'
    # digits (read as 443)
    assert egress.host_allow_pairs([entry]) == set()
    CONF.set_override("egress_deny_cidrs", [], group="agent")
    CONF.set_override("egress_host_allow", [entry], group="agent")
    CONF.set_override("egress_proxy", True, group="agent")
    found = [f for f in hostcheck.config_problems() if "egress_host_allow" in f]
    assert len(found) == 1 and "not an IPv4 ADDRESS:PORT" in found[0], found

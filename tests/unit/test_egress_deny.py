"""The platform's deny list for sandbox egress ([agent] egress_deny_cidrs, 21 Nov 2026; redu's ROADMAP: sandboxes could
reach internal ranges). Each sandbox's egress proxy refuses connections to those networks before the sandbox's own
rules (also when a name the guest sent resolves into them), never within the subnet of the sandbox's own port, and
counts the refusals in egress.refused (reason platform). The agent refuses to start with a list that would not do what
it says."""

import json
import pathlib
import socket
import threading
import types
import uuid

import pytest

from sandredu.agent import hostcheck
from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim import egress
from sandredu.shim.core import Shim
from sandredu.shim.egress import EgressProxy
from tests.unit.fakes import FakeEngine

DENY = ["10.0.0.0/8", "172.16.0.0/12"]
OWN = ["10.250.0.0/22"]


def _proxy(deny=DENY, own=OWN, **kw):
    log, decided = [], []

    def decide(data):
        decided.append(dict(data))
        return types.SimpleNamespace(allowed=True)

    p = EgressProxy("ns-test", log_event=lambda src, kind, data: log.append((kind, dict(data))) or {"seq": len(log)},
                    decide=decide, deny_cidrs=deny, own_cidrs=own, peek_timeout=0.05, **kw)
    return p, log, decided


def test_the_deny_list_covers_its_networks_and_never_the_sandboxs_own_subnet():
    p, _, _ = _proxy()
    assert p._platform_denied("10.1.2.3") and p._platform_denied("172.20.0.1") and p._platform_denied("10.0.0.0")
    assert not p._platform_denied("10.250.1.5") and not p._platform_denied("10.250.3.255")     # its own subnet
    assert p._platform_denied("10.250.4.1")                                                   # just past it
    assert not p._platform_denied("93.184.216.34") and not p._platform_denied("not an address")
    assert not _proxy(deny=[])[0]._platform_denied("10.1.2.3")                                # no list: nothing


def _run(p, monkeypatch, dst, first=b""):
    """One guest connection to `dst` through the proxy's handler; upstream connects are recorded, never made."""
    tried = []

    def create_connection(addr, timeout=None):
        tried.append(addr)
        raise OSError("no network here")

    monkeypatch.setattr(egress, "original_dst", lambda conn: dst)
    monkeypatch.setattr(egress.socket, "create_connection", create_connection)
    guest, inner = socket.socketpair()
    if first:
        guest.sendall(first)
    p._open = 1
    t = threading.Thread(target=p._handle_counted, args=(inner,), daemon=True)
    t.start()
    t.join(5)
    guest.close()
    return tried


def test_a_denied_address_is_refused_before_the_sandboxs_rules_and_counted(monkeypatch):
    p, log, decided = _proxy()
    tried = _run(p, monkeypatch, ("10.20.30.119", 5000))
    assert tried == [] and decided == []                        # no rule was asked, nothing was connected
    kinds = [k for k, d in log]
    assert "egress.connect" not in kinds
    note = [d for k, d in log if k == "egress.refused"]
    assert note and note[0]["reason"] == "platform" and note[0]["dst_ip"] == "10.20.30.119"
    assert note[0]["refused"] == {"busy": 0, "rate": 0, "local": 0, "platform": 1}


def test_a_name_that_resolves_into_the_deny_list_is_refused(monkeypatch):
    p, log, decided = _proxy(resolver="169.254.0.1")
    monkeypatch.setattr(p, "_addresses", lambda host: ["10.0.0.5"] if host == "internal.attacker.example" else [])
    tried = _run(p, monkeypatch, ("203.0.113.9", 80),
                 first=b"GET / HTTP/1.1\r\nHost: internal.attacker.example\r\n\r\n")
    assert tried == [] and decided == []
    note = [d for k, d in log if k == "egress.refused"]
    assert note and note[0]["reason"] == "platform" and note[0]["host"] == "internal.attacker.example"


def test_the_sandboxs_own_subnet_and_the_internet_go_on_to_its_rules(monkeypatch):
    for dst in (("10.250.0.7", 22), ("93.184.216.34", 443)):
        p, log, decided = _proxy()
        tried = _run(p, monkeypatch, dst)
        assert tried == [dst] and decided and decided[0]["dst_ip"] == dst[0], dst
        assert not [d for k, d in log if k == "egress.refused"]


class _ChangeOnEntry:
    """decide_lock, with a change run the first time a thread takes it (before it holds it): what another thread
    does between a connection's checks outside the lock and its decision under it."""

    def __init__(self, inner, change):
        self.inner, self.change = inner, change

    def __enter__(self):
        change, self.change = self.change, None
        if change is not None:
            change()
        return self.inner.__enter__()

    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)


def test_a_connection_decided_while_the_exception_moves_is_checked_again_under_the_lock(monkeypatch):
    """Security review of 5704c9e, Low 3: the move's new exception (set_own_cidrs, under decide_lock) lands after a
    connection to the old subnet passed the deny list outside the lock and before it is decided and registered under
    it. set_own_cidrs found nothing registered to cut: the decision checks the list again, so it is refused, not
    connected."""
    p, log, decided = _proxy()
    dst = ("10.250.0.7", 22)                                   # in the sandbox's own subnet until the move
    assert not p._platform_denied(dst[0])
    p.decide_lock = _ChangeOnEntry(p.decide_lock, lambda: p.set_own_cidrs(["10.251.0.0/22"]))
    tried = _run(p, monkeypatch, dst)
    assert [str(n) for n in p.own] == ["10.251.0.0/22"]
    assert tried == [] and decided == [] and not [k for k, d in log if k == "egress.connect"]
    note = [d for k, d in log if k == "egress.refused"]
    assert note and note[0]["reason"] == "platform" and note[0]["dst_ip"] == dst[0]


def test_without_a_list_a_refusal_notes_shape_is_as_before():
    p, log, _ = _proxy(deny=[])
    a, b = socket.socketpair()
    p._refuse(b, "busy")
    a.close()
    assert [d for k, d in log if k == "egress.refused"][0]["refused"] == {"busy": 1, "rate": 0, "local": 0}


def test_the_owner_process_gives_its_proxy_the_list_and_its_own_subnet(monkeypatch):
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
                egress_port=15001, egress_deny=DENY, egress_own=OWN)
    shim.start(warm=True)
    assert seen["deny_cidrs"] == DENY and seen["own_cidrs"] == OWN
    shim.destroy()


def test_the_agent_writes_them_into_the_owner_process_configuration(tmp_path):
    """What an owner process started by the vmm reads (sandredu/cmd/shim.py): the configuration file the agent writes
    before it asks the vmm to spawn one (no vmm listens here, so the spawn fails after the file is written)."""
    from sandredu.agent.shims import ShimSupervisor

    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    CONF.set_override("vmm_socket", str(tmp_path / "no-vmm.sock"), group="agent")
    sup = ShimSupervisor(tmp_path / "sandboxes", {"fake": FakeEngine()}, {})
    with pytest.raises(Exception):  # noqa: B017 - whatever the missing vmm raises
        sup.start("sb-1", "fake", types.SimpleNamespace(directory=tmp_path / "snap"), warm=True, netns="sbx-1",
                  egress_port=15001, egress_deny=DENY, egress_own=OWN)
    cfg = json.loads((tmp_path / "sandboxes" / "sb-1.shim.json").read_text())
    assert cfg["egress_deny"] == DENY and cfg["egress_own"] == OWN


@pytest.mark.parametrize("deny, proxy, problem", [
    (["10.0.0.0/8", "172.16.0.0/12"], True, None),
    (["10.0.0.1/8"], True, "host bits"),
    (["not-a-network"], True, "host bits"),
    (["fd00::/8"], True, "not IPv4"),
    (["10.0.0.0/8"], False, "egress_proxy is off"),
    ([], False, None),
])
def test_the_agent_refuses_to_start_with_a_list_that_would_not_do_what_it_says(deny, proxy, problem):
    CONF.set_override("egress_deny_cidrs", deny, group="agent")
    CONF.set_override("egress_proxy", proxy, group="agent")
    found = hostcheck.config_problems()
    if problem is None:
        assert found == []
    else:
        assert len(found) == 1 and problem in found[0], found

"""Setups sandredu does not support are refused early and clearly (docs/install/manual.md, Requirements): the agent's
checks at start (sandredu/agent/hostcheck.py), the engines' host checks, the network's (an OVN chassis, IPv4), port
creation (an IPv4 address only, a failed binding refused) and the vmm's cgroup message."""

import json

import pytest

from sandredu.agent import hostcheck
from sandredu.agent import network
from sandredu.common import cgroups, exception
from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.engines.cloud_hypervisor import CloudHypervisorEngine
from sandredu.engines.firecracker import FirecrackerEngine
from sandredu.engines.qemu import QemuEngine


class Eng:
    def __init__(self, found=(), error=None):
        self.found, self.error = list(found), error

    def host_problems(self):
        if self.error:
            raise self.error
        return self.found


def test_an_arm_host_and_each_engines_problems_are_named_once():
    assert hostcheck.problems({}, None, machine="x86_64") == []
    found = hostcheck.problems({"b": Eng(["x"]), "a": Eng(error=RuntimeError("boom")), "c": Eng(["x"])}, None,
                               machine="aarch64")
    assert "this host is aarch64" in found[0] and "x86_64 only" in found[0]
    assert found[1:] == ["engine a: its host check failed: boom", "engine b: x", "engine c: x"]


def test_the_agent_logs_every_problem_and_refuses(monkeypatch):
    said = []
    log = type("L", (), {"critical": lambda self, msg, *a: said.append(msg % a)})()
    monkeypatch.setattr(hostcheck.platform, "machine", lambda: "x86_64")
    assert hostcheck.refuse({"q": Eng(["no QEMU"])}, None, log) is True
    assert said[0].endswith("engine q: no QEMU") and "refuses to start (1 problem(s)" in said[1]
    said.clear()
    assert hostcheck.refuse({"q": Eng()}, None, log) is False and said == []


def test_binaries_devices_and_cgroup_v2(tmp_path):
    exe = tmp_path / "vmm"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert base.binary_problem("X", str(exe), "[x] bin") is None
    missing = tmp_path / "none"
    assert base.binary_problem("X", str(missing), "[x] bin") == f"X not found at {missing} ([x] bin)"
    assert base.binary_problem("X", None, "[x] bin") == "X not found at (not set) ([x] bin)"
    assert "is missing: why" in base.device_problem(str(tmp_path / "kvm"), "why")
    assert "is not a character device" in base.device_problem(str(exe), "why")
    assert base.device_problem("/dev/null", "why") is None
    assert "no cgroup v2 hierarchy" in cgroups.v2_problem(tmp_path)              # cgroup v1: no cgroup.controllers
    (tmp_path / "cgroup.controllers").write_text("cpuset io pids\n")
    assert cgroups.v2_problem(tmp_path) == f"the cgroup v2 controller(s) cpu, memory are not available at {tmp_path}"
    (tmp_path / "cgroup.controllers").write_text("cpuset cpu io memory pids\n")
    assert cgroups.v2_problem(tmp_path) is None


def test_each_engine_names_what_it_needs(monkeypatch, tmp_path):
    monkeypatch.setattr(cgroups, "v2_problem", lambda root=None: "no v2 here")
    monkeypatch.setattr(base, "device_problem", lambda path, why: f"{path} is missing: {why}")
    none = str(tmp_path / "none")
    fc = FirecrackerEngine(firecracker_bin=none, jailer_bin=none, use_jailer=True, cgroup_limits=True).host_problems()
    assert any(p.startswith("Firecracker not found") for p in fc)
    assert any(p.startswith("the jailer not found") for p in fc)
    assert "[firecracker] cgroup_limits are on (with the jailer) but no v2 here" in fc
    assert any(p.startswith("/dev/kvm is missing: Firecracker needs KVM") for p in fc)
    ch = CloudHypervisorEngine(ch_bin=none, cgroup_limits=True).host_problems()
    assert "[cloud_hypervisor] cgroup_limits are on but no v2 here" in ch and len(ch) == 3
    q = QemuEngine(qemu_bin=none, accel="tcg", cgroup_limits=False).host_problems()
    assert len(q) == 2 and any(p.startswith("/dev/vhost-vsock is missing") for p in q)    # no /dev/kvm for tcg
    q = QemuEngine(qemu_bin=none, accel="kvm", cgroup_limits=True).host_problems()
    assert any(p.startswith("/dev/kvm is missing: [qemu] accel = kvm") for p in q)
    assert "[qemu] cgroup_limits are on but no v2 here" in q


class FakeNeutron:
    def __init__(self, subnet="s4", error=None):
        self.subnet, self.error = subnet, error

    def ipv4_subnet(self, network_id):
        if self.error:
            raise self.error
        return self.subnet

    def security_group_ids(self):
        return ["sg-1"]


@pytest.fixture
def ovs(monkeypatch):
    """ovs-vsctl as the test says: external ids, whether the bridge exists, or no Open vSwitch at all."""
    state = {"ovn-remote": '"tcp:10.0.0.1:6642"', "hostname": "node1", "bridge": 0, "down": False}

    def sh(*cmd, check=True, input=None):
        if state["down"]:
            raise RuntimeError("ovs-vsctl: unix:/run/openvswitch/db.sock: database connection failed")
        assert cmd[1:6] == ("--timeout=5", "--if-exists", "get", "Open_vSwitch", "."), cmd
        return state[cmd[6].split(":", 1)[1]]

    monkeypatch.setattr(network, "sh", sh)
    monkeypatch.setattr(network.subprocess, "run",
                        lambda cmd, **kw: type("R", (), {"returncode": state["bridge"]})())
    CONF.set_override("sandbox_network_id", "net1", group="neutron")
    CONF.set_override("security_groups", ["sandredu-sandboxes"], group="neutron")    # an isolating group is set
    yield state
    CONF.clear_override("sandbox_network_id", group="neutron")
    CONF.clear_override("security_groups", group="neutron")


def _problems(neutron=None):
    return network.NetworkManager("node1", neutron=neutron or FakeNeutron(), pool_size=0).host_problems()


def test_an_ovn_chassis_named_like_the_agent_passes(ovs):
    assert _problems() == []


def test_a_python_without_setns_is_refused_for_networked_sandboxes(ovs, monkeypatch):
    # the egress proxy and the gateway check need os.setns (Python 3.12); on 3.10 every networked start failed
    monkeypatch.delattr(network.os, "setns", raising=False)
    found = _problems()
    assert len(found) == 1 and "need Python 3.12 or newer" in found[0] and "os.setns" in found[0], found


def test_ml2_ovs_linux_bridge_and_misnamed_chassis_are_refused(ovs):
    ovs["ovn-remote"] = ""                                       # ML2/OVS: Open vSwitch, but no ovn-controller here
    assert "is not an OVN chassis" in _problems()[0] and "ML2/OVS and Linux bridge are not supported" in _problems()[0]
    ovs["ovn-remote"], ovs["hostname"] = "tcp:x", "node1.lan"
    assert "named node1.lan" in _problems()[0] and "binds ports to node1" in _problems()[0]
    ovs["hostname"], ovs["bridge"] = "", 2                     # no hostname key: nothing to compare; no br-int
    assert _problems() == [f"the integration bridge {CONF.agent.ovs_bridge} does not exist ([agent] ovs_bridge)"]
    ovs["down"] = True                                           # Linux bridge: no Open vSwitch at all
    found = _problems()
    assert len(found) == 1 and found[0].startswith("ovs-vsctl cannot read Open vSwitch here")


def test_a_sandbox_network_without_ipv4_is_refused_and_an_unanswered_check_is_not(ovs):
    assert "has no IPv4 subnet" in _problems(FakeNeutron(subnet=None))[0]
    assert _problems(FakeNeutron(error=RuntimeError("neutron down"))) == []


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


class FakeAdapter:
    def __init__(self, v4=("s4",), vif="ovs"):
        self.v4, self.vif, self.calls = list(v4), vif, []

    def get(self, url, raise_exc=True):
        self.calls.append(("GET", url))
        assert url.startswith("/v2.0/subnets?") and "ip_version=4" in url
        return Resp(200, {"subnets": [{"id": s} for s in self.v4]})

    def post(self, url, json=None, raise_exc=True):
        self.calls.append(("POST", url, json))
        port = {"id": "p1", "fixed_ips": [{"subnet_id": json["port"]["fixed_ips"][0]["subnet_id"],
                                           "ip_address": "10.250.0.5"}]}
        if self.vif is not None:
            port["binding:vif_type"] = self.vif
        return Resp(201, {"port": port})

    def delete(self, url, raise_exc=True):
        self.calls.append(("DELETE", url))
        return Resp(204, {})


def test_ports_get_only_an_ipv4_address():
    a = FakeAdapter(v4=("s4", "s4b"))
    n = network.Neutron(adapter=a)
    assert n.create_port("net1", "proj", "sbx", "node1")["id"] == "p1"
    post = [c for c in a.calls if c[0] == "POST"][0]
    assert post[2]["port"]["fixed_ips"] == [{"subnet_id": "s4"}]
    n.create_port("net1", "proj", "sbx2", "node1")
    assert sum(1 for c in a.calls if c[0] == "GET") == 1          # the subnet is cached


def test_a_network_without_ipv4_gets_no_port():
    a = FakeAdapter(v4=())
    with pytest.raises(exception.HostMisconfigured, match="has no IPv4 subnet"):
        network.Neutron(adapter=a).create_port("net6", "proj", "sbx", "node1")
    assert not [c for c in a.calls if c[0] == "POST"]


def test_a_missing_ipv4_subnet_is_asked_again_and_a_found_one_kept_a_minute(monkeypatch):
    """4 s after Neutron's server restarted, one lookup got no subnets, and the agent kept that a minute: every create
    and pool fill on the host was refused for that minute (RUNLOG 2026-11-13, 21:29:26)."""
    clock = [1000.0]
    monkeypatch.setattr(network.time, "monotonic", lambda: clock[0])
    a = FakeAdapter(v4=())
    n = network.Neutron(adapter=a)

    def gets():
        return sum(1 for c in a.calls if c[0] == "GET")

    def subnet_of(sandbox_id):
        return n.create_port("net1", "proj", sandbox_id, "node1")["fixed_ips"][0]["subnet_id"]

    with pytest.raises(exception.HostMisconfigured, match="has no IPv4 subnet"):
        subnet_of("sbx1")
    a.v4 = ["s4"]                                       # Neutron answers as it should a second later
    clock[0] += 1
    assert subnet_of("sbx2") == "s4" and gets() == 2
    a.v4 = []                                           # the subnet found is kept for a minute
    clock[0] += network.IPV4_SUBNET_CACHE_S - 1
    assert subnet_of("sbx3") == "s4" and gets() == 2
    clock[0] += 2                                       # then looked up again
    with pytest.raises(exception.HostMisconfigured, match="has no IPv4 subnet"):
        subnet_of("sbx4")
    assert gets() == 3
    a.v4 = ["s4b"]                                      # and that refusal is not kept either
    assert subnet_of("sbx5") == "s4b" and gets() == 4
    assert len([c for c in a.calls if c[0] == "POST"]) == 3


@pytest.mark.parametrize("vif", ["binding_failed", "unbound"])
def test_a_port_neutron_could_not_bind_is_deleted_and_refused(vif):
    a = FakeAdapter(vif=vif)
    # the host on the second line (P30; tests/unit/test_error_hosts.py)
    want = f"could not bind port p1 to the sandbox's host .binding:vif_type {vif}.\nhost node9: "
    with pytest.raises(exception.HostMisconfigured, match=want):
        network.Neutron(adapter=a).create_port("net1", "proj", "sbx", "node9")
    assert ("DELETE", "/v2.0/ports/p1") in a.calls


def test_a_port_whose_binding_this_user_cannot_see_is_kept():
    assert network.Neutron(adapter=FakeAdapter(vif=None)).create_port("net1", "proj", "sbx", "node1")["id"] == "p1"


def test_the_ipv4_address_of_a_dual_stack_port_is_used():
    port = {"id": "p", "fixed_ips": [{"ip_address": "fd00::5", "subnet_id": "s6"},
                                     {"ip_address": "10.0.0.5", "subnet_id": "s4"}]}
    assert network.ipv4_fixed_ip(port)["subnet_id"] == "s4"
    with pytest.raises(exception.HostMisconfigured, match="has no IPv4 address"):
        network.ipv4_fixed_ip({"id": "p", "fixed_ips": [{"ip_address": "fd00::5", "subnet_id": "s6"}]})


def test_the_vmm_no_longer_says_vms_run_without_limits(tmp_path):
    from sandredu.cmd import vmm

    said = vmm.prepare_cgroups(root=str(tmp_path / "no-cgroup-fs"))
    assert said.startswith("cgroup delegation not possible here") and "cannot start" in said
    assert "run without per-VM limits" not in said


@pytest.mark.parametrize("engine,option", [(QemuEngine, "[qemu] cgroup_limits"),
                                           (CloudHypervisorEngine, "[cloud_hypervisor] cgroup_limits")])
def test_a_vm_whose_cgroup_cannot_be_made_says_why(engine, option):
    # a cgroup parent that does not exist, as where controllers were never delegated: the write used to fail with a
    # bare "No such file or directory: .../cpu.max"
    eng = engine(cgroup_limits=True, parent_cgroup="sandredu-test-no-such-parent/x")
    opt = option.replace("[", ".").replace("]", ".")
    with pytest.raises(base.EngineError, match=rf"cgroup limits are on \({opt}\) but VM vm1 cannot get its own cgroup"):
        eng._make_cgroup("vm1", 1, 512)

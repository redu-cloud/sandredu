"""The QEMU engine without QEMU: its command line, acceleration choice, confinement, vsock ids, declared capabilities
and wiring (the functional test in tests/functional/test_qemu_engine.py boots real VMs under TCG)."""

import pathlib

import pytest

from sandredu import engines
from sandredu.conf import CONF
from sandredu.engines import qemu
from sandredu.engines.qemu import QemuEngine
from sandredu.guest_client import GuestClient, GuestUnavailable


def test_tcg_on_q35_by_default_with_vhost_vsock_and_a_small_translation_cache():
    cmd = QemuEngine().command(pathlib.Path("/w"), "console=ttyS0", 2, 1024, 70000, network=False)
    assert cmd[cmd.index("-machine") + 1] == "q35"
    assert cmd[cmd.index("-accel") + 1] == "tcg,tb-size=64" and cmd[cmd.index("-cpu") + 1] == "max"
    assert "vhost-vsock-pci,guest-cid=70000" in cmd and "virtio-blk-pci,drive=scratch" in cmd
    assert "-no-reboot" in cmd and "-netdev" not in cmd
    assert cmd[cmd.index("-sandbox") + 1].startswith("on,obsolete=deny")
    assert cmd[cmd.index("-smp") + 1] == "2" and cmd[cmd.index("-m") + 1] == "1024"


def test_kvm_microvm_and_network():
    cmd = QemuEngine(accel="kvm", machine="microvm", seccomp=False).command(
        pathlib.Path("/w"), "x", 1, 512, 70001, network=True)
    assert cmd[cmd.index("-accel") + 1] == "kvm" and cmd[cmd.index("-cpu") + 1] == "host"
    assert "vhost-vsock-device,guest-cid=70001" in cmd and "-sandbox" not in cmd
    assert cmd[cmd.index("-netdev") + 1].startswith("tap,id=net0,ifname=tap0,script=no")
    assert any(c.startswith("virtio-net-device,netdev=net0,mac=06:00:a9:fe:00:02") for c in cmd)


def test_auto_takes_kvm_only_when_dev_kvm_opens(monkeypatch):
    monkeypatch.setattr(qemu.os, "access", lambda path, mode: path == "/dev/kvm")
    assert QemuEngine(accel="auto").accel() == "kvm"
    monkeypatch.setattr(qemu.os, "access", lambda path, mode: False)
    assert QemuEngine(accel="auto").accel() == "tcg"


def test_the_fingerprint_names_the_version_and_acceleration_not_the_cpu():
    eng = QemuEngine(accel="tcg")
    eng._version = "8.2.2"
    assert eng.host_fingerprint() == "qemu8.2.2-tcg"


def test_unprivileged_namespaced_and_in_its_cgroup(monkeypatch, tmp_path):
    eng = QemuEngine(run_as_uid=42500, cgroup_limits=True, parent_cgroup="x")
    monkeypatch.setattr(eng, "_make_cgroup", lambda vm_id, vcpus, mem: tmp_path)
    monkeypatch.setattr(qemu.os.path, "exists", lambda p: p == "/dev/vhost-vsock")
    monkeypatch.setattr(qemu.os, "stat", lambda p: type("S", (), {"st_gid": 993})())
    cmd = eng._wrap(["qemu-system-x86_64"], "sbx-1", "vm1", 1, 512, confine=True)
    assert cmd[:3] == ["sh", "-c", 'echo $$ > "$0" && exec "$@"']
    i = cmd.index("ip")
    assert cmd[i:i + 4] == ["ip", "netns", "exec", "sbx-1"]
    assert "--reuid=42500" in cmd and "--groups=993" in cmd and "--no-new-privs" in cmd


def test_a_taken_vsock_id_is_retried_with_another(monkeypatch, tmp_path):
    cids, procs = [], []

    class Proc:
        pid = 1

        def __init__(self, cmd, **kw):
            cids.append(int(next(c for c in cmd if c.startswith("vhost-vsock")).split("=")[1]))
            self.first = not procs
            procs.append(self)
            if self.first:
                (tmp_path / qemu.LOG_NAME).write_text("vhost-vsock: unable to set guest cid: Address already in use\n")
            else:
                (tmp_path / qemu.QMP_NAME).touch()

        def poll(self):
            return 1 if self.first else None

        def wait(self, timeout=None):
            return 1

    monkeypatch.setattr(qemu.subprocess, "Popen", Proc)
    monkeypatch.setattr(qemu, "QMP", lambda path, timeout: "qmp")
    monkeypatch.setattr(qemu.os, "killpg", lambda pid, sig: None)
    proc, cid, q = QemuEngine()._start(tmp_path, "x", 1, 512, False, None, None, False)
    assert len(cids) == 2 and cid == cids[1] != cids[0] and q == "qmp"


def test_vsock_addresses_for_the_guest_client():
    assert GuestClient("vsock:70000").vsock_cid() == 70000
    assert GuestClient("/run/x/v.sock").vsock_cid() is None
    with pytest.raises(GuestUnavailable):
        GuestClient("vsock:2").vsock_cid()                  # the host's own id
    with pytest.raises(GuestUnavailable):
        GuestClient("vsock:x").vsock_cid()


def test_declared_capabilities_and_the_api_limits():
    caps = engines.capabilities_of("qemu")
    assert caps.snapshot_restore is False and caps.fork is False and caps.pause and caps.network
    assert caps.guest_channel == "vsock" and caps.max_vcpus == 4 and caps.max_memory_mb == 8192


def test_the_agent_passes_the_qemu_section_and_owns_taps_for_an_unprivileged_qemu():
    from sandredu.agent import network
    from sandredu.agent.manager import engine_options

    CONF.set_override("unprivileged", True, group="qemu")
    CONF.set_override("accel", "auto", group="qemu")
    try:
        opts = engine_options("qemu")
        assert opts["accel"] == "auto" and opts["run_as_uid"] == CONF.firecracker.jailer_uid
        assert network.tap_owner_args() == ["user", str(CONF.firecracker.jailer_uid), "group",
                                            str(CONF.firecracker.jailer_gid)]
    finally:
        CONF.clear_override("unprivileged", group="qemu")
        CONF.clear_override("accel", group="qemu")


ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_every_qemu_option_is_in_the_operator_guide():
    import re

    from sandredu.conf import engine_qemu_opts

    guide = (ROOT / "docs" / "admin" / "operator-guide.md").read_text()
    rows = "\n".join(line for line in guide.splitlines() if line.startswith("| `[qemu]"))
    for opt in engine_qemu_opts:
        assert re.search(rf"\b{opt.name}\b", rows), opt.name


def test_the_three_node_files_have_the_lines_a_switch_to_qemu_rewrites():
    import re

    # the three-PC test runs without KVM by rewriting these lines (sandredu_engines, nova_compute_virt_type)
    tn = ROOT / "kolla" / "three-node"
    assert re.search(r"^sandredu_engines: ", (tn / "globals.d" / "sandredu.yml").read_text(), re.M)
    assert re.search(r"^nova_compute_virt_type: ", (tn / "globals.yml").read_text(), re.M)


def test_engines_md_says_what_the_qemu_engine_declares():
    doc = (ROOT / "docs" / "engines.md").read_text()
    sec = doc[doc.index("## QEMU, for hosts without KVM"):doc.index("## Kernelless")]
    caps = engines.capabilities_of("qemu")
    assert "`snapshot_restore=False`, `fork=False`" in sec
    assert f"at most {caps.max_vcpus} vCPUs and {caps.max_memory_mb} MiB" in sec

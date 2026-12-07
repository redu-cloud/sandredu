"""Elastic sandboxes on Cloud Hypervisor and QEMU (docs/elastic.md, D13): each engine's elastic build (every vCPU of
the range with those above the count offline, the floor as boot memory and the rest as virtio-mem, its own size
plugged before the warm-up), the range and size its VMs carry, its resize (the cgroup caps around the memory moved by
virtio-mem) and what a failure leaves; Cloud Hypervisor's memory file made sparse after an elastic snapshot."""

import json
import pathlib

import pytest

from sandredu import engines as engines_mod
from sandredu.engines import base
from sandredu.engines import cloud_hypervisor as ch_mod
from sandredu.engines import qemu as qemu_mod
from sandredu.engines.cloud_hypervisor import CloudHypervisorEngine
from sandredu.engines.qemu import QemuEngine
from sandredu.engines.uds_http import APIError

EL = {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2048}
MIB = 1 << 20


def _caps(cg):
    if cg is None:
        return None
    return tuple((cg / f).read_text() if (cg / f).is_file() else None for f in ("cpu.max", "memory.max"))


def test_both_engines_resize_where_their_own_cgroup_holds_the_vcpu_cap():
    assert engines_mod.can_resize("cloud-hypervisor") and engines_mod.can_resize("qemu")
    assert CloudHypervisorEngine(cgroup_limits=True).capabilities().resize is True
    assert CloudHypervisorEngine(cgroup_limits=False).capabilities().resize is False
    assert QemuEngine(cgroup_limits=True).capabilities().resize is True
    assert QemuEngine(cgroup_limits=False).capabilities().resize is False
    assert QemuEngine(cgroup_limits=True, machine="microvm").capabilities().resize is False    # no PCI there


class _Guest:
    """A guest agent that sets the CPUs asked online and notes each command with the API calls made before it."""

    def __init__(self, calls):
        self.execs, self.calls = [], calls

    def connect(self, deadline_s=None):
        pass

    def ping(self):
        return {"agent": "test"}

    def exec(self, argv, **kw):
        self.execs.append((list(argv), len(self.calls)))
        if base.GUEST_CPUS in argv:
            n = int(argv[-1])
            return {"exit_code": 0, "stdout": (b"0" if n == 1 else f"0-{n - 1}".encode()), "stderr": b""}
        return {"exit_code": 0, "stdout": b"", "stderr": b""}

    def close(self):
        pass


# --- Cloud Hypervisor -------------------------------------------------------------------------------------------------

class FakeCH:
    """Cloud Hypervisor v54.0's API as far as elastic memory goes: vm.resize's desired_ram is plugged at once, or the
    guest stops at `reach` MiB in all, and a request equal to the last one is refused as v54.0 refuses it
    (cloud-hypervisor@v54.0:virtio-devices/src/mem.rs:223-227); vm.info answers memory_actual_size and the request
    in its config (fails with `fail_get`, or for the `fail_reads_after_put` reads after the next request); each call
    notes the cgroup's caps as they were then. vm.snapshot writes a memory file with data in a few pages and zeros
    elsewhere."""

    def __init__(self, actual=512, reach=None, fail_get=False, boot=512, fail_reads_after_put=0):
        self.calls, self.cg, self.actual, self.reach, self.fail_get = [], None, actual, reach, fail_get
        self.memory, self.boot, self.requested = None, boot, actual
        self.fail_reads_after_put, self.failing = fail_reads_after_put, 0

    def put(self, path, body=None):
        self.calls.append(("PUT", path, body, _caps(self.cg)))
        if path == "/api/v1/vm.resize" and "desired_ram" in (body or {}):
            want = body["desired_ram"] // MIB
            if want == self.requested:
                raise APIError("PUT", path, 500, "new size and requested_size are identical")
            self.requested = want
            self.actual = want if self.reach is None else self.reach
            self.failing, self.fail_reads_after_put = self.fail_reads_after_put, 0
        if path == "/api/v1/vm.snapshot":
            d = pathlib.Path(body["destination_url"][len("file://"):])
            (d / "config.json").write_text("{}")
            (d / "state.json").write_text("{}")
            with open(d / "memory-ranges", "wb") as f:
                f.write(self.memory)

    def get(self, path):
        assert path == "/api/v1/vm.info"
        if self.fail_get or self.failing:
            self.failing = max(0, self.failing - 1)
            raise OSError("the VMM's API did not answer")
        extra = self.requested - self.boot
        return {"memory_actual_size": self.actual * MIB,
                "config": {"memory": {"size": self.boot * MIB, "hotplugged_size": extra * MIB if extra > 0 else None}}}


def _ch(tmp_path, monkeypatch, api, size):
    engine = CloudHypervisorEngine(memory_overhead_mb=128, cgroup_limits=True)
    cg = tmp_path / "cg"
    cg.mkdir(exist_ok=True)
    api.cg, api.actual, api.requested = cg, size["memory_mb"], size["memory_mb"]
    monkeypatch.setattr(engine, "_cgroup_dir", lambda vm_id: cg)
    monkeypatch.setattr(engine, "_api", lambda h: api)
    h = base.VMHandle(engine="cloud-hypervisor", sandbox_id="s1", workdir=tmp_path, api_socket=tmp_path / "ch.sock",
                      meta={"vm_id": "s1", "confined": {"cgroup": True}, "elastic": {**EL, "region_mib": 1536},
                            "size": dict(size)})
    return engine, h, cg


def test_cloud_hypervisor_grows_the_caps_before_the_guest_plugs_memory(tmp_path, monkeypatch):
    api = FakeCH()
    engine, h, cg = _ch(tmp_path, monkeypatch, api, {"vcpus": 1, "memory_mb": 512})
    assert engine.resize(h, 2, 1024, timeout=1)["memory_mb"] == 1024
    assert [c for c in api.calls if c[0] == "PUT"] == [
        ("PUT", "/api/v1/vm.resize", {"desired_ram": 1024 * MIB}, ("200000 100000", str((1024 + 128) * MIB)))]
    assert h.meta["size"] == {"vcpus": 2, "memory_mb": 1024}


def test_cloud_hypervisor_keeps_what_a_guest_would_not_give_back_and_stops_asking(tmp_path, monkeypatch):
    """A shrink the guest cannot finish: the request goes back to what it has, so it stops trying, and the memory cap
    comes down to that; the vCPU cap only after the memory went."""
    api = FakeCH(reach=768)
    engine, h, cg = _ch(tmp_path, monkeypatch, api, {"vcpus": 2, "memory_mb": 1536})
    (cg / "cpu.max").write_text("200000 100000")
    out = engine.resize(h, 1, 512, timeout=0.2)
    assert out == {"vcpus": 1, "memory_mb": 768, "ms": out["ms"]}
    puts = [c for c in api.calls if c[0] == "PUT"]
    assert [c[2] for c in puts] == [{"desired_ram": 512 * MIB}, {"desired_ram": 768 * MIB}]
    assert puts[0][3][0] == "200000 100000"
    assert (cg / "memory.max").read_text() == str((768 + 128) * MIB) and (cg / "cpu.max").read_text() == "100000 100000"
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 768}


def test_cloud_hypervisor_sets_its_caps_to_what_the_vm_has_when_it_fails(tmp_path, monkeypatch):
    """The VMM stops answering after the request: the vCPU cap goes back to the count the guest keeps and the memory
    is counted at the larger of before and asked (it may still plug that much), marked as not known. Asked for that
    same size again once the VMM answers, it sends no request equal to the last (refused by v54.0) and counts what
    the guest has (second review: no test had the request done and the VMM silent)."""
    api = FakeCH(reach=1024, fail_reads_after_put=1000)
    engine, h, cg = _ch(tmp_path, monkeypatch, api, {"vcpus": 1, "memory_mb": 512})
    (cg / "cpu.max").write_text("100000 100000")
    with pytest.raises(OSError):
        engine.resize(h, 3, 1536, timeout=1)
    assert [c[2] for c in api.calls if c[1] == "/api/v1/vm.resize"] == [{"desired_ram": 1536 * MIB}]
    assert (cg / "cpu.max").read_text() == "100000 100000"
    assert (cg / "memory.max").read_text() == str((1536 + 128) * MIB)
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 1536} and h.meta["size_unsure"] is True
    api.failing = 0                                   # the VMM answers again; the guest plugged only 1024
    out = engine.resize(h, 1, 1536, timeout=0.2)
    assert out["memory_mb"] == 1024 and "size_unsure" not in h.meta
    assert [c[2] for c in api.calls if c[1] == "/api/v1/vm.resize"] == [{"desired_ram": 1536 * MIB},
                                                                         {"desired_ram": 1024 * MIB}]
    assert (cg / "memory.max").read_text() == str((1024 + 128) * MIB)


def test_cloud_hypervisor_counts_what_the_vm_has_when_a_cap_write_fails(tmp_path, monkeypatch):
    """Review of c1c15a8: the read-back after a failure sent the request it had just read, which Cloud Hypervisor
    v54.0 refuses as identical, so a growth whose vCPU cap could not be written was counted and capped at the size
    asked while the guest kept the size before."""
    api = FakeCH()
    engine, h, cg = _ch(tmp_path, monkeypatch, api, {"vcpus": 1, "memory_mb": 512})
    (cg / "cpu.max").mkdir()                     # every write of the vCPU cap fails
    with pytest.raises(OSError):
        engine.resize(h, 2, 1024, timeout=1)
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 512} and "size_unsure" not in h.meta
    assert (cg / "memory.max").read_text() == str((512 + 128) * MIB)
    assert not [c for c in api.calls if c[1] == "/api/v1/vm.resize"]       # the request never changed


def test_cloud_hypervisor_retries_a_shrink_the_guest_finished_while_a_read_failed(tmp_path, monkeypatch):
    """Review of c1c15a8: a shrink whose read failed once after the guest gave everything back was counted at the
    size before, and every retry of the same size was refused as an identical request."""
    api = FakeCH(fail_reads_after_put=1)          # the first read after the request fails (second review: armed
    engine, h, cg = _ch(tmp_path, monkeypatch, api, {"vcpus": 1, "memory_mb": 1024})     # on it, not by count)
    with pytest.raises(OSError):
        engine.resize(h, 1, 512, timeout=1)
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 512} and api.requested == 512 and "size_unsure" not in h.meta
    assert [c[2] for c in api.calls if c[1] == "/api/v1/vm.resize"] == [{"desired_ram": 512 * MIB}]
    assert engine.resize(h, 1, 512, timeout=1)["memory_mb"] == 512           # the retry is not refused


def test_a_size_counted_without_the_vmms_answer_is_asked_again(tmp_path):
    """Review of c1c15a8 (every engine): after a failure the VMM did not answer, the size was counted at the larger of
    before and asked, and a resize to that same size sent nothing and answered it while the guest could have less."""
    cg = tmp_path / "cg"
    cg.mkdir()
    h = base.VMHandle(engine="any", sandbox_id="s1", workdir=tmp_path,
                      meta={"elastic": {**EL, "region_mib": 1536}, "size": {"vcpus": 1, "memory_mb": 512}})
    asked = []

    def no_answer(*a):
        raise OSError("the VMM's API did not answer")

    with pytest.raises(OSError):
        base.resize_vm(h, 1, 1024, 1, cg, lambda mb: mb * MIB, lambda total, wait: asked.append(total) or no_answer(),
                       no_answer)
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 1024} and h.meta["size_unsure"] is True
    out = base.resize_vm(h, 1, 1024, 1, cg, lambda mb: mb * MIB, lambda total, wait: asked.append(total) or 512,
                         lambda: 512)                                        # the guest never got the request
    assert asked == [1024, 1024] and out["memory_mb"] == 512 and "size_unsure" not in h.meta
    assert (cg / "memory.max").read_text() == str(512 * MIB) and h.meta["size"]["memory_mb"] == 512


def test_cloud_hypervisor_refuses_a_vm_without_a_range_a_cgroup_or_a_size_inside_it(tmp_path, monkeypatch):
    engine, h, _ = _ch(tmp_path, monkeypatch, FakeCH(), {"vcpus": 1, "memory_mb": 512})
    for v, m in ((5, 512), (1, 2050), (1, 510), (1, 513)):
        with pytest.raises(ValueError, match="outside"):
            engine.resize(h, v, m)
    h.meta["confined"] = {"cgroup": False}                  # a VM started while the limits were off
    with pytest.raises(base.Unsupported, match="cgroup"):
        engine.resize(h, 2, 512)
    h.meta["elastic"] = None
    with pytest.raises(base.Unsupported, match="not elastic"):
        engine.resize(h, 1, 512)


def _memory_file():
    """Two pages of data in 1 MiB of zeros, and one in the next MiB: what a guest's memory looks like to a snapshot."""
    m = bytearray(2 * MIB + 8192)
    m[4096:8192] = b"k" * 4096
    m[8192:8198] = b"data\x00\x01"
    m[MIB + 12288:MIB + 12290] = b"zz"
    return bytes(m)


def _ch_build(tmp_path, monkeypatch, extra, warmup=None):
    for f in ("vmlinux", "rootfs.ext4", "scratch.ext4"):
        (tmp_path / f).write_text("x")
    engine = CloudHypervisorEngine()
    api = FakeCH()
    api.memory = _memory_file()
    guest = _Guest(api.calls)
    monkeypatch.setattr(engine, "_spawn", lambda *a, **kw: (None, tmp_path / "ch.sock"))
    monkeypatch.setattr(engine, "_wait_api", lambda proc, path: api)
    monkeypatch.setattr(engine, "_kill", lambda proc: None)
    monkeypatch.setattr(engine, "version", lambda: "v54.0")
    monkeypatch.setattr(engine, "host_fingerprint", lambda: "fp")
    monkeypatch.setattr(ch_mod, "GuestClient", lambda path, timeout=None: guest)
    tpl = base.TemplateArtifacts(name="t", kernel=tmp_path / "vmlinux", rootfs=tmp_path / "rootfs.ext4",
                                 scratch=tmp_path / "scratch.ext4", boot_args="console=ttyS0", vcpus=2,
                                 memory_mb=1024, network=False, extra=extra)
    snap = engine.build_snapshot(tpl, tmp_path / "snap", warmup=(lambda g: warmup(api)) if warmup else None)
    return snap, api, guest


def test_an_elastic_cloud_hypervisor_template_boots_its_range_and_snapshots_at_its_size(tmp_path, monkeypatch):
    """Every vCPU of the range, those above its count offline from the start (maxcpus=); the floor as boot memory and
    the rest of the range as virtio-mem (whole 128 MiB slots), plugged memory online and removable; its own memory
    plugged and its vCPU count checked before the warm-up; the range in the snapshot's meta."""
    at_warmup = []
    snap, api, guest = _ch_build(tmp_path, monkeypatch,
                                 {"elastic": {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2000}},
                                 warmup=lambda api: at_warmup.append([c[1] for c in api.calls]))
    cfg = next(c[2] for c in api.calls if c[1] == "/api/v1/vm.create")
    assert cfg["cpus"] == {"boot_vcpus": 4, "max_vcpus": 4}
    assert cfg["memory"] == {"size": 512 * MIB, "hotplug_method": "VirtioMem", "hotplug_size": 1536 * MIB}
    assert "maxcpus=2" in cfg["payload"]["cmdline"].split()
    assert "memhp_default_state=online_movable" in cfg["payload"]["cmdline"].split()
    assert [c[2] for c in api.calls if c[1] == "/api/v1/vm.resize"] == [{"desired_ram": 1024 * MIB}]
    assert at_warmup and "/api/v1/vm.resize" in at_warmup[0], at_warmup          # plugged before the warm-up
    cpus = [e for e in guest.execs if base.GUEST_CPUS in e[0]]
    assert cpus and cpus[0][0][-1] == "2" and cpus[0][0][:2] == ["/usr/bin/env", "-i"]
    assert snap.vcpus == 2 and snap.memory_mb == 1024
    assert snap.meta["elastic"] == {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2000, "region_mib": 1536}
    assert json.loads((tmp_path / "snap" / "snapshot.json").read_text())["meta"]["elastic"]["region_mib"] == 1536
    mem = tmp_path / "snap" / "snap" / "memory-ranges"
    assert mem.read_bytes() == _memory_file()                                   # the same content, as holes
    assert mem.stat().st_blocks * 512 < len(_memory_file()) // 2, mem.stat().st_blocks


def test_a_plain_cloud_hypervisor_template_boots_as_before(tmp_path, monkeypatch):
    snap, api, guest = _ch_build(tmp_path, monkeypatch, {})
    cfg = next(c[2] for c in api.calls if c[1] == "/api/v1/vm.create")
    assert cfg["cpus"] == {"boot_vcpus": 2, "max_vcpus": 2} and cfg["memory"] == {"size": 1024 * MIB}
    assert "maxcpus" not in cfg["payload"]["cmdline"] and "memhp" not in cfg["payload"]["cmdline"]
    assert not [c for c in api.calls if c[1] == "/api/v1/vm.resize"]
    assert [e[0] for e in guest.execs] == [["sync"]] and snap.meta["elastic"] is None
    mem = tmp_path / "snap" / "snap" / "memory-ranges"
    assert mem.stat().st_blocks * 512 >= len(_memory_file())                    # written as it came


def test_a_cloud_hypervisor_range_with_fixed_memory_has_no_region(tmp_path, monkeypatch):
    """A range whose top is its floor (elastic_range allows it: vCPUs only): no virtio-mem, so the restore stays
    copy-on-write and the memory file is left as written; the vCPUs above the count still start offline."""
    snap, api, guest = _ch_build(tmp_path, monkeypatch,
                                 {"elastic": {"max_vcpus": 4, "min_memory_mb": 1024, "max_memory_mb": 1024}})
    cfg = next(c[2] for c in api.calls if c[1] == "/api/v1/vm.create")
    assert cfg["cpus"] == {"boot_vcpus": 4, "max_vcpus": 4} and cfg["memory"] == {"size": 1024 * MIB}
    assert "maxcpus=2" in cfg["payload"]["cmdline"].split() and "memhp" not in cfg["payload"]["cmdline"]
    assert not [c for c in api.calls if c[1] == "/api/v1/vm.resize"]
    assert [e for e in guest.execs if base.GUEST_CPUS in e[0]] and snap.meta["elastic"]["region_mib"] == 0
    mem = tmp_path / "snap" / "snap" / "memory-ranges"
    assert mem.stat().st_blocks * 512 >= len(_memory_file())


def test_the_sparse_rewrite_keeps_the_content_and_follows_no_link(tmp_path):
    engine = CloudHypervisorEngine()
    p = tmp_path / "memory-ranges"
    p.write_bytes(_memory_file())
    engine._sparse_rewrite(p, 64 * MIB)
    assert p.read_bytes() == _memory_file() and p.stat().st_nlink == 1
    assert oct(p.stat().st_mode & 0o777) == "0o644"                          # readable by the clones, as before
    target = tmp_path / "elsewhere"
    target.write_bytes(b"\x00" * 8192)
    link = tmp_path / "linked"
    link.symlink_to(target)
    with pytest.raises((base.EngineError, OSError)):
        engine._sparse_rewrite(link, 64 * MIB)
    assert link.is_symlink() and target.read_bytes() == b"\x00" * 8192


def test_the_sparse_rewrite_refuses_a_file_larger_than_the_vms_memory(tmp_path):
    """Review of c1c15a8: the build VMM writes this file and is not trusted; a huge sparse file would have kept root's
    rewrite busy for hours. Cloud Hypervisor writes only the VM's saved memory, so the bound is the VM's memory."""
    p = tmp_path / "memory-ranges"
    with open(p, "wb") as f:
        f.truncate(3 * MIB)
    ino = p.stat().st_ino
    with pytest.raises(base.EngineError, match="larger than the VM's memory"):
        CloudHypervisorEngine()._sparse_rewrite(p, 2 * MIB)
    assert p.stat().st_ino == ino and p.stat().st_size == 3 * MIB and not (tmp_path / "memory-ranges.sparse").exists()


def test_a_cloud_hypervisor_vm_carries_its_range_and_size(tmp_path, monkeypatch):
    engine = CloudHypervisorEngine()
    d = tmp_path / "snapdir"
    (d / "snap").mkdir(parents=True)
    for f in ("rootfs.ext4", "scratch.ext4"):
        (d / f).write_text("x")
    (d / "snap" / "config.json").write_text("{}")
    (d / "snap" / "state.json").write_text("{}")
    (d / "snap" / "memory-ranges").write_bytes(b"m")
    snap = base.Snapshot(id="t@fp", engine="cloud-hypervisor", directory=d,
                         files={"snapdir": "snap", "rootfs": "rootfs.ext4", "scratch": "scratch.ext4"},
                         host_fingerprint="fp", vcpus=2, memory_mb=1024, network=False,
                         meta={"built_in": str(d), "elastic": {**EL, "region_mib": 1536}})

    class _Proc:
        pid = 4242

        def poll(self):
            return None

    monkeypatch.setattr(engine, "_spawn", lambda *a, **kw: (_Proc(), tmp_path / "ch.sock"))
    monkeypatch.setattr(engine, "_wait_api", lambda proc, path: FakeCH())
    h = engine.restore(snap, base.VMSpec(sandbox_id="s1", workdir=tmp_path / "vm"))
    assert h.meta["elastic"] == {**EL, "region_mib": 1536} and h.meta["size"] == {"vcpus": 2, "memory_mb": 1024}
    assert json.loads(json.dumps(h.to_dict()))["meta"]["size"] == {"vcpus": 2, "memory_mb": 1024}


# --- QEMU -------------------------------------------------------------------------------------------------------------

class FakeQMP:
    """QEMU's monitor as far as elastic memory goes: requested-size is plugged at once, or the guest stops at `reach`
    MiB of the device (or `boot_plugged` until it is asked again); qom-get fails with `fail_get`."""

    def __init__(self, plugged=0, reach=None, fail_get=False):
        self.calls, self.cg, self.plugged, self.reach, self.fail_get, self.closed = [], None, plugged, reach, \
            fail_get, 0

    def cmd(self, name, **args):
        self.calls.append((name, args, _caps(self.cg)))
        if name == "qom-set":
            assert args["path"] == qemu_mod.VMEM_PATH and args["property"] == "requested-size"
            self.plugged = args["value"] // MIB if self.reach is None else self.reach
            return {}
        if name == "qom-get":
            assert args["path"] == qemu_mod.VMEM_PATH and args["property"] == "size"
            if self.fail_get:
                raise base.EngineError("QMP closed during qom-get")
            return self.plugged * MIB
        return {}

    def close(self):
        self.closed += 1


def test_an_elastic_qemu_command_line_has_the_range():
    engine = QemuEngine(accel="kvm")
    el = {**EL, "region_mib": 1536}
    cmd = engine.command(pathlib.Path("/w"), "console=ttyS0", 2, 1024, 70000, False, elastic=el)
    assert cmd[cmd.index("-smp") + 1] == "4" and cmd[cmd.index("-m") + 1] == "512M,maxmem=2048M"
    assert "memory-backend-ram,id=vmem0mem,size=1536M" in cmd
    assert "virtio-mem-pci,id=vmem0,memdev=vmem0mem,requested-size=512M" in cmd
    plain = engine.command(pathlib.Path("/w"), "console=ttyS0", 2, 1024, 70000, False)
    assert plain[plain.index("-smp") + 1] == "2" and plain[plain.index("-m") + 1] == "1024"
    assert not any("virtio-mem" in x for x in plain)


def test_a_qemu_range_with_fixed_memory_has_no_device():
    cmd = QemuEngine(accel="kvm").command(pathlib.Path("/w"), "console=ttyS0", 2, 1024, 70000, False,
                                          elastic={"max_vcpus": 4, "min_memory_mb": 1024, "max_memory_mb": 1024,
                                                   "region_mib": 0})
    assert cmd[cmd.index("-smp") + 1] == "4" and cmd[cmd.index("-m") + 1] == "1024"
    assert not any("virtio-mem" in x or "memory-backend" in x for x in cmd)


def test_qemu_takes_no_image_lock_on_the_shared_rootfs():
    """The rootfs is hardlinked into the VMs of every engine on a host, and Cloud Hypervisor's whole-file read lock on
    it made QEMU refuse to start (measured in the test VM, RUNLOG 2026-11-14); the scratch disk keeps its lock."""
    cmd = QemuEngine(accel="kvm").command(pathlib.Path("/w"), "console=ttyS0", 1, 512, 70000, False)
    drives = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-drive"]
    assert [d for d in drives if d.startswith("id=rootfs,")][0].endswith(",readonly=on,file.locking=off")
    assert "locking" not in [d for d in drives if d.startswith("id=scratch,")][0]


def _qemu_build(tmp_path, monkeypatch, extra, qmp=None, warmup=None):
    for f in ("vmlinux", "rootfs.ext4", "scratch.ext4"):
        (tmp_path / f).write_text("x")
    engine = QemuEngine()
    qmp = qmp or FakeQMP()
    guest = _Guest(qmp.calls)
    started = {}

    def start(workdir, cmdline, vcpus, memory_mb, network, netns, vm_id, confine, elastic=None):
        started.update(cmdline=cmdline, vcpus=vcpus, memory_mb=memory_mb, elastic=elastic)
        if elastic:
            qmp.plugged = memory_mb - elastic["min_memory_mb"]          # the guest plugs it as it boots
        return None, 70000, qmp

    monkeypatch.setattr(engine, "_start", start)
    monkeypatch.setattr(engine, "_wait_guest", lambda proc, cid, deadline: (guest, {"agent": "test"}))
    monkeypatch.setattr(engine, "_kill", lambda proc: None)
    monkeypatch.setattr(engine, "version", lambda: "8.2.2")
    tpl = base.TemplateArtifacts(name="t", kernel=tmp_path / "vmlinux", rootfs=tmp_path / "rootfs.ext4",
                                 scratch=tmp_path / "scratch.ext4", boot_args="console=ttyS0", vcpus=2,
                                 memory_mb=1024, network=False, extra=extra)
    snap = engine.build_snapshot(tpl, tmp_path / "snap", warmup=(lambda g: warmup(qmp)) if warmup else None)
    return snap, qmp, guest, started


def test_an_elastic_qemu_template_is_checked_at_its_size_and_every_boot_gets_its_range(tmp_path, monkeypatch):
    """The validation boot runs as every boot of the template will: its range on QEMU's command line, maxcpus= and
    no bounce buffer on the kernel's (measured: maxmem made the guest map 64 MiB for one), its memory plugged and its
    vCPU count checked before the warm-up; the kernel's arguments and the range are in the snapshot's meta."""
    at_warmup = []
    snap, qmp, guest, started = _qemu_build(
        tmp_path, monkeypatch, {"elastic": {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2000}},
        warmup=lambda q: at_warmup.append(list(q.calls)))
    el = {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2000, "region_mib": 1536}
    assert started["elastic"] == el and started["vcpus"] == 2 and started["memory_mb"] == 1024
    args = started["cmdline"].split()
    assert {"maxcpus=2", "memhp_default_state=online_movable", "swiotlb=noforce"} <= set(args)
    assert at_warmup and ("qom-get", {"path": qemu_mod.VMEM_PATH, "property": "size"}, None) in at_warmup[0]
    cpus = [e for e in guest.execs if base.GUEST_CPUS in e[0]]
    assert cpus and cpus[0][0][-1] == "2"
    assert snap.meta["elastic"] == el and snap.meta["cmdline"] == started["cmdline"]


def test_a_plain_qemu_template_boots_as_before(tmp_path, monkeypatch):
    snap, qmp, guest, started = _qemu_build(tmp_path, monkeypatch, {})
    assert started["elastic"] is None and "maxcpus" not in started["cmdline"] and "swiotlb" not in started["cmdline"]
    assert not qmp.calls and not guest.execs and snap.meta["elastic"] is None


def test_a_qemu_template_with_fixed_memory_waits_for_no_plug(tmp_path, monkeypatch):
    snap, qmp, guest, started = _qemu_build(
        tmp_path, monkeypatch, {"elastic": {"max_vcpus": 4, "min_memory_mb": 1024, "max_memory_mb": 1024}})
    args = started["cmdline"].split()
    assert "maxcpus=2" in args and "swiotlb=noforce" not in args and "memhp_default_state=online_movable" not in args
    assert not [c for c in qmp.calls if c[0].startswith("qom")]
    assert [e for e in guest.execs if base.GUEST_CPUS in e[0]] and snap.meta["elastic"]["region_mib"] == 0


def _qemu_snapshot(tmp_path, el):
    d = tmp_path / "snapdir"
    d.mkdir()
    for f in ("rootfs.ext4", "vmlinux", "scratch.ext4"):
        (d / f).write_text("x")
    return base.Snapshot(id="t@fp", engine="qemu", directory=d,
                         files={"rootfs": "rootfs.ext4", "kernel": "vmlinux", "scratch": "scratch.ext4"},
                         host_fingerprint="fp", vcpus=2, memory_mb=1024, network=False,
                         meta={"cmdline": "console=ttyS0 maxcpus=2", "elastic": el})


class _Proc:
    pid = 4343

    def poll(self):
        return None


def test_a_qemu_vm_is_handed_out_only_once_its_memory_is_plugged(tmp_path, monkeypatch):
    engine = QemuEngine(boot_timeout=0.3)
    el = {**EL, "region_mib": 1536}
    qmp = FakeQMP()
    started = {}

    def start(workdir, cmdline, vcpus, memory_mb, network, netns, vm_id, confine, elastic=None):
        started.update(elastic=elastic, vcpus=vcpus, memory_mb=memory_mb)
        return _Proc(), 70001, qmp

    killed = []
    monkeypatch.setattr(engine, "_start", start)
    monkeypatch.setattr(engine, "_wait_guest", lambda proc, cid, deadline: (_Guest([]), {}))
    monkeypatch.setattr(engine, "_kill", lambda proc: killed.append(proc))
    qmp.plugged = 512
    h = engine.restore(_qemu_snapshot(tmp_path, el), base.VMSpec(sandbox_id="s1", workdir=tmp_path / "vm"),
                       resume=False)
    assert started["elastic"] == el and ("stop", {}, None) in qmp.calls
    assert h.meta["elastic"] == el and h.meta["size"] == {"vcpus": 2, "memory_mb": 1024} and not killed
    qmp2 = FakeQMP(plugged=128)                       # a guest that plugs less than its size: not handed out
    monkeypatch.setattr(engine, "_start", lambda *a, **kw: (_Proc(), 70002, qmp2))
    (tmp_path / "b").mkdir()
    with pytest.raises(base.EngineError, match="plugged 128 of 512"):
        engine.restore(_qemu_snapshot(tmp_path / "b", el), base.VMSpec(sandbox_id="s2", workdir=tmp_path / "vm2"))
    assert killed and qmp2.closed


def _qemu(tmp_path, monkeypatch, qmp, size):
    engine = QemuEngine(memory_overhead_mb=256, tcg_tb_size_mb=64, cgroup_limits=True)
    cg = tmp_path / "cg"
    cg.mkdir(exist_ok=True)
    qmp.cg, qmp.plugged = cg, size["memory_mb"] - EL["min_memory_mb"]
    monkeypatch.setattr(engine, "_cgroup_dir", lambda vm_id: cg)
    monkeypatch.setattr(engine, "_qmp", lambda h: qmp)
    h = base.VMHandle(engine="qemu", sandbox_id="s1", workdir=tmp_path, api_socket=tmp_path / "qmp.sock",
                      meta={"vm_id": "s1", "confined": {"cgroup": True}, "elastic": {**EL, "region_mib": 1536},
                            "size": dict(size)})
    return engine, h, cg


def test_qemu_grows_the_caps_before_the_guest_plugs_memory(tmp_path, monkeypatch):
    qmp = FakeQMP()
    engine, h, cg = _qemu(tmp_path, monkeypatch, qmp, {"vcpus": 1, "memory_mb": 512})
    assert engine.resize(h, 2, 1024, timeout=1)["memory_mb"] == 1024
    sets = [c for c in qmp.calls if c[0] == "qom-set"]
    assert sets == [("qom-set", {"path": qemu_mod.VMEM_PATH, "property": "requested-size", "value": 512 * MIB},
                     ("200000 100000", str((1024 + 256 + 64) * MIB)))]
    assert h.meta["size"] == {"vcpus": 2, "memory_mb": 1024} and qmp.closed


def test_qemu_keeps_what_a_guest_would_not_give_back_and_stops_asking(tmp_path, monkeypatch):
    qmp = FakeQMP(reach=256)
    engine, h, cg = _qemu(tmp_path, monkeypatch, qmp, {"vcpus": 2, "memory_mb": 1536})
    (cg / "cpu.max").write_text("200000 100000")
    out = engine.resize(h, 1, 512, timeout=0.2)
    assert out == {"vcpus": 1, "memory_mb": 768, "ms": out["ms"]}
    assert [c[1]["value"] for c in qmp.calls if c[0] == "qom-set"] == [0, 256 * MIB]
    assert (cg / "memory.max").read_text() == str((768 + 256 + 64) * MIB)
    assert (cg / "cpu.max").read_text() == "100000 100000" and h.meta["size"] == {"vcpus": 1, "memory_mb": 768}


def test_qemu_sets_its_caps_to_what_the_vm_has_when_it_fails_half_way(tmp_path, monkeypatch):
    """The monitor fails on the plug's first read, after the guest got half way: the size is read back (and the
    request set to it) and the caps follow it."""
    qmp = FakeQMP()
    engine, h, cg = _qemu(tmp_path, monkeypatch, qmp, {"vcpus": 1, "memory_mb": 512})
    (cg / "cpu.max").write_text("100000 100000")
    real = qmp.cmd
    n = {"get": 0}

    def cmd(name, **args):
        if name == "qom-get":
            n["get"] += 1
            if n["get"] == 1:
                qmp.plugged = 256
                raise base.EngineError("QMP closed during qom-get")
            return real(name, **args)
        if name == "qom-set" and n["get"] == 0:
            qmp.calls.append((name, args, _caps(qmp.cg)))       # asked; the guest plugs on its own time
            return {}
        return real(name, **args)

    qmp.cmd = cmd
    with pytest.raises(base.EngineError):
        engine.resize(h, 3, 1536, timeout=1)
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 768}
    assert [c[1]["value"] for c in qmp.calls if c[0] == "qom-set"][-1] == 256 * MIB
    assert (cg / "cpu.max").read_text() == "100000 100000"
    assert (cg / "memory.max").read_text() == str((768 + 256 + 64) * MIB)


def test_qemu_refuses_a_vm_without_a_range_or_a_cgroup(tmp_path, monkeypatch):
    engine, h, _ = _qemu(tmp_path, monkeypatch, FakeQMP(), {"vcpus": 1, "memory_mb": 512})
    with pytest.raises(ValueError, match="outside"):
        engine.resize(h, 5, 512)
    h.meta["confined"] = {"cgroup": False}
    with pytest.raises(base.Unsupported, match="cgroup"):
        engine.resize(h, 2, 512)
    h.meta["elastic"] = None
    with pytest.raises(base.Unsupported, match="not elastic"):
        engine.resize(h, 1, 512)


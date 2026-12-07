"""QEMU engine (third engine, decision D2's plugins): for hosts without KVM, by software emulation (TCG).

Each VM boots from the template's kernel and disks on QEMU's `q35` machine (direct kernel boot through PVH, virtio over
PCI). The `microvm` machine crashed the template's 6.18 kernel early in about four boots of five under TCG with QEMU
8.2.2 (in kmem_cache_init_late, measured on 2026-11-12), q35 booted 12 of 12. There is no memory snapshot to
restore: under TCG a restore from a saved state took longer than a boot
(measured on the host on 2026-11-12: boot to the guest agent 1.2 to 3.2 s, a restore 3.9 s), so a "snapshot" here is
the template's files after one validation boot, and warm VMs are booted ahead of time and paused like the other
engines' restored ones: a claim is still a resume. `[qemu] accel = kvm` (or `auto` with /dev/kvm) runs the same
machine with KVM.

The guest channel is virtio-vsock through the kernel's vhost-vsock (`/dev/vhost-vsock`), which works under TCG
(measured): the host connects with AF_VSOCK to the context id (CID) the engine gives each VM, GuestClient's
`vsock:<cid>` address, instead of Firecracker's hybrid vsock socket. QEMU is driven over QMP on a Unix socket.
Confinement: QEMU's seccomp sandbox (`-sandbox`), and like Cloud Hypervisor an unprivileged uid without capabilities
and a cgroup per VM.
"""

from __future__ import annotations

import json
import os
import pathlib
import random
import shutil
import signal
import socket
import stat
import subprocess
import time
from typing import Any, Callable, Optional

from sandredu.engines import base
from sandredu.engines.firecracker import GUEST_NET, _link_or_copy, _sparse_copy
from sandredu.guest_client import GuestClient, GuestUnavailable

QMP_NAME = "qmp.sock"
SERIAL_NAME = "serial.log"
LOG_NAME = "qemu.log"
ROOTFS_NAME = "rootfs.ext4"
SCRATCH_NAME = "scratch.ext4"
KERNEL_NAME = "vmlinux"
CID_MIN, CID_MAX = 1 << 16, (1 << 31) - 1     # CIDs are host-wide: random ones, retried when taken
CID_TRIES = 8
VMEM_PATH = "/machine/peripheral/vmem0"      # an elastic VM's virtio-mem device (its QOM path; docs/elastic.md)
# An elastic VM's kernel arguments: the vCPUs above its count stay offline (`maxcpus=`, filled in); with a virtio-mem
# region, plugged memory comes online and removable, and no bounce buffer: maxmem puts the region above 4 GiB, which
# made the guest map a 64 MiB software IO TLB (MemTotal 416 MiB against 480 at 512; measured, RUNLOG 2026-11-14); its
# virtio devices do not use the DMA API (no VIRTIO_F_ACCESS_PLATFORM), so they need none
ELASTIC_ARGS = " maxcpus={vcpus}"
REGION_ARGS = " memhp_default_state=online_movable swiotlb=noforce"


def _now() -> float:
    return time.monotonic()


class QMP:
    """A QMP client: one JSON object per line on QEMU's monitor socket."""

    def __init__(self, path: pathlib.Path, timeout: float = 10.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.f = self.sock.makefile("rwb")
        json.loads(self.f.readline())                 # the greeting
        self.cmd("qmp_capabilities")

    def cmd(self, name: str, **args: Any) -> Any:
        self.f.write(json.dumps({"execute": name, "arguments": args}).encode() + b"\n")
        self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                raise base.EngineError(f"QMP closed during {name}")
            r = json.loads(line)
            if "return" in r:
                return r["return"]
            if "error" in r:
                raise base.EngineError(f"QMP {name}: {r['error'].get('desc', r['error'])}")
            # an event: skip it

    def close(self) -> None:
        # the file from makefile() holds the descriptor open too: with only the socket closed QEMU still saw this
        # client and did not greet the next one (QMP serves one at a time; measured: a pause timed out)
        for x in (self.f, self.sock):
            try:
                x.close()
            except OSError:
                pass


class QemuEngine(base.Engine):
    name = "qemu"
    resizable = True           # elastic sandboxes (docs/elastic.md); capabilities().resize says if this host can

    def __init__(self, qemu_bin: str = "qemu-system-x86_64", accel: str = "tcg", machine: str = "q35",
                 boot_timeout: float = 120.0, tcg_tb_size_mb: int = 64, seccomp: bool = True,
                 cgroup_limits: bool = False, memory_overhead_mb: int = 256, parent_cgroup: Optional[str] = None,
                 run_as_uid: Optional[int] = None, run_as_gid: Optional[int] = None, api_timeout: float = 10.0,
                 **_ignored: Any):
        self.qemu_bin = qemu_bin
        self.accel_setting = accel
        self.machine = machine
        self.boot_timeout = boot_timeout
        self.tcg_tb_size_mb = tcg_tb_size_mb
        self.seccomp = seccomp
        self.cgroup_limits = cgroup_limits
        self.memory_overhead_mb = memory_overhead_mb
        from sandredu.common import cgroups
        self.parent_cgroup = parent_cgroup or cgroups.vm_parent()
        self.run_as_uid = run_as_uid
        self.run_as_gid = run_as_gid if run_as_gid is not None else run_as_uid
        self.api_timeout = api_timeout
        self._version: Optional[str] = None

    # -- facts ----------------------------------------------------------------------------------------------
    def version(self) -> str:
        if self._version is None:
            out = subprocess.run([self.qemu_bin, "--version"], capture_output=True, text=True, check=True).stdout
            words = out.split()
            self._version = words[words.index("version") + 1] if "version" in words else "unknown"
        return self._version

    def accel(self) -> str:
        """tcg or kvm: `auto` takes KVM when /dev/kvm can be opened for writing here."""
        if self.accel_setting == "auto":
            return "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
        return self.accel_setting

    def host_problems(self) -> list[str]:
        from sandredu.common import cgroups

        found = [base.binary_problem("QEMU", self.qemu_bin, "[qemu] qemu_bin"),
                 base.device_problem("/dev/vhost-vsock", "the qemu engine's guest channel needs the vhost_vsock "
                                     "module (modprobe vhost_vsock; the Kolla role loads it)")]
        if self.accel_setting == "kvm":
            found.append(base.device_problem("/dev/kvm", "[qemu] accel = kvm needs KVM (tcg or auto run without it)"))
        if self.cgroup_limits:
            cg = cgroups.v2_problem()
            found.append(cg and f"[qemu] cgroup_limits are on but {cg}")
        return [p for p in found if p]

    def capabilities(self) -> base.Capabilities:
        # Booted, not restored (no memory snapshot): warm VMs are booted ahead of time instead. No fork. Under TCG
        # every vCPU is emulated, so the limits are small (issue #8: the API refuses larger templates up front).
        return base.Capabilities(guest=base.GuestKind.LINUX, snapshot_restore=False, fork=False, pause=True,
                                 network=True, guest_channel="vsock", gpu=False, confidential=False,
                                 max_vcpus=4, max_memory_mb=8192,
                                 # an elastic VM's vCPU cap is its own cgroup's cpu.max, and its memory a virtio-mem
                                 # PCI device (q35; microvm has no PCI)
                                 resize=bool(self.cgroup_limits) and not self.machine.startswith("microvm"))

    def host_fingerprint(self) -> str:
        # nothing is restored from a memory state, so any host with this QEMU and acceleration boots the same files
        return f"qemu{self.version()}-{self.accel()}"

    # -- process --------------------------------------------------------------------------------------------
    def command(self, workdir: pathlib.Path, cmdline: str, vcpus: int, memory_mb: int, cid: int,
                network: bool, elastic: Optional[dict[str, int]] = None) -> list[str]:
        """QEMU's command line for one VM whose files are in `workdir`. An elastic VM (docs/elastic.md) gets every
        vCPU of its range (those above `vcpus` stay offline: ELASTIC_ARGS on its kernel's command line), its floor as
        boot memory and the rest of its range as a virtio-mem device with `memory_mb` less the floor plugged."""
        accel = self.accel()
        bus = "device" if self.machine.startswith("microvm") else "pci"      # virtio over MMIO or over PCI
        smp, mem = str(int(vcpus)), str(int(memory_mb))
        region = int(elastic["region_mib"]) if elastic else 0       # 0 when the range's memory is fixed
        if elastic:
            floor = int(elastic["min_memory_mb"])
            smp, mem = str(int(elastic["max_vcpus"])), f"{floor}M,maxmem={floor + region}M" if region else str(floor)
        cmd = [self.qemu_bin, "-name", f"sandredu,process=qemu-{workdir.name}",
               "-machine", self.machine, "-cpu", "max" if accel == "tcg" else "host",
               "-accel", f"tcg,tb-size={int(self.tcg_tb_size_mb)}" if accel == "tcg" else "kvm",
               "-m", mem, "-smp", smp,
               "-nodefaults", "-no-user-config", "-nographic", "-no-reboot",
               "-serial", f"file:{workdir / SERIAL_NAME}",
               "-kernel", str(workdir / KERNEL_NAME), "-append", cmdline,
               # the rootfs is the template's file, hardlinked read-only into every VM of every engine on the host:
               # no image lock on it. Cloud Hypervisor holds a read lock over each disk's bytes, [0, size)
               # (cloud-hypervisor@v54.0:block/src/io/fcntl.rs:150-156), which QEMU's lock bytes take for a conflict
               # ("Failed to get "consistent read" lock": measured with Cloud Hypervisor's VMs of the same image
               # running, RUNLOG 2026-11-14); the scratch disk is the VM's own and keeps its lock
               "-drive", f"id=rootfs,file={workdir / ROOTFS_NAME},format=raw,if=none,readonly=on,file.locking=off",
               "-device", f"virtio-blk-{bus},drive=rootfs",
               "-drive", f"id=scratch,file={workdir / SCRATCH_NAME},format=raw,if=none",
               "-device", f"virtio-blk-{bus},drive=scratch",
               "-object", "rng-random,id=rng0,filename=/dev/urandom", "-device", f"virtio-rng-{bus},rng=rng0",
               "-device", f"vhost-vsock-{bus},guest-cid={int(cid)}",
               "-qmp", f"unix:{workdir / QMP_NAME},server=on,wait=off"]
        if network:
            n = GUEST_NET
            cmd += ["-netdev", f"tap,id=net0,ifname={n['tap']},script=no,downscript=no",
                    "-device", f"virtio-net-{bus},netdev=net0,mac={n['guest_mac']}"]
        if region:
            cmd += ["-object", f"memory-backend-ram,id=vmem0mem,size={region}M",
                    "-device", f"virtio-mem-pci,id=vmem0,memdev=vmem0mem,"
                               f"requested-size={int(memory_mb) - int(elastic['min_memory_mb'])}M"]
        if self.seccomp:
            cmd += ["-sandbox", "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny"]
        return cmd

    def _cgroup_dir(self, vm_id: str) -> pathlib.Path:
        return pathlib.Path("/sys/fs/cgroup") / self.parent_cgroup / vm_id

    def _make_cgroup(self, vm_id: str, vcpus: int, memory_mb: int) -> pathlib.Path:
        cg = self._cgroup_dir(vm_id)
        try:
            cg.mkdir(exist_ok=True)
            (cg / "cpu.max").write_text(f"{vcpus * 100000} 100000")
            (cg / "memory.max").write_text(
                str((memory_mb + self.memory_overhead_mb + self.tcg_tb_size_mb) * 1024 * 1024))
        except OSError as e:
            # a bare "No such file or directory: .../cpu.max" said nothing about why (cgroup v1, or controllers that
            # were not delegated to sandredu-vmm, whose log says whether they were)
            raise base.EngineError(
                f"cgroup limits are on ([qemu] cgroup_limits) but VM {vm_id} cannot get its own cgroup at {cg} "
                f"({e}): this needs cgroup v2 with the cpu and memory controllers delegated to sandredu-vmm, or "
                "turn the limits off") from e
        return cg

    def _remove_cgroup(self, vm_id: Optional[str]) -> None:
        if not (self.cgroup_limits and vm_id):
            return
        cg = self._cgroup_dir(vm_id)
        for _ in range(20):
            try:
                cg.rmdir()
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.05)

    def _wrap(self, cmd: list[str], netns: Optional[str], vm_id: Optional[str], vcpus: int, memory_mb: int,
              confine: bool) -> list[str]:
        if confine and self.run_as_uid is not None:
            groups = sorted({os.stat(d).st_gid for d in ("/dev/vhost-vsock", "/dev/kvm") if os.path.exists(d)})
            cmd = ["setpriv", f"--reuid={self.run_as_uid}", f"--regid={self.run_as_gid}",
                   f"--groups={','.join(str(g) for g in groups) or self.run_as_gid}",
                   "--inh-caps=-all", "--bounding-set=-all", "--no-new-privs", "--"] + cmd
        if netns:
            cmd = ["ip", "netns", "exec", netns] + cmd
        if confine and self.cgroup_limits and vm_id and vcpus and memory_mb:
            cg = self._make_cgroup(vm_id, vcpus, memory_mb)
            cmd = ["sh", "-c", 'echo $$ > "$0" && exec "$@"', str(cg / "cgroup.procs")] + cmd
        return cmd

    def _start(self, workdir: pathlib.Path, cmdline: str, vcpus: int, memory_mb: int, network: bool,
               netns: Optional[str], vm_id: Optional[str], confine: bool,
               elastic: Optional[dict[str, int]] = None) -> tuple[subprocess.Popen, int, QMP]:
        """Start QEMU with a free vsock CID (a taken one makes it exit at once: try another) and connect to QMP."""
        last = ""
        for _ in range(CID_TRIES):
            cid = random.randint(CID_MIN, CID_MAX)
            qmp_path = workdir / QMP_NAME
            if qmp_path.exists():
                qmp_path.unlink()
            cmd = self._wrap(self.command(workdir, cmdline, vcpus, memory_mb, cid, network, elastic=elastic), netns,
                             vm_id, vcpus, memory_mb, confine)
            with open(workdir / LOG_NAME, "ab") as log:
                proc = subprocess.Popen(cmd, cwd=str(workdir), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                        start_new_session=True, close_fds=True)
            deadline = _now() + self.api_timeout
            while _now() < deadline:
                if proc.poll() is not None:
                    break
                if qmp_path.exists():
                    try:
                        return proc, cid, QMP(qmp_path, timeout=self.api_timeout)
                    except OSError:
                        pass
                time.sleep(0.005)
            self._kill(proc)
            last = (workdir / LOG_NAME).read_text(errors="replace")[-600:]
            if "guest cid" not in last.lower():
                break                                  # not a CID clash: no point in another
        raise base.EngineError(f"qemu did not start: {last.strip()[-400:]}")

    def _wait_guest(self, proc: subprocess.Popen, cid: int, deadline_s: float) -> tuple[GuestClient, dict]:
        """Connect to the booting guest's agent; fails early when QEMU exits."""
        deadline = _now() + deadline_s
        while True:
            if proc.poll() is not None:
                raise base.EngineError(f"qemu exited with {proc.returncode} while the guest booted")
            g = GuestClient(f"vsock:{cid}", timeout=min(30.0, deadline_s))
            try:
                g.connect(deadline_s=min(2.0, max(0.1, deadline - _now())))
                return g, g.ping()
            except (GuestUnavailable, OSError):
                g.close()
                if _now() >= deadline:
                    raise base.EngineError(f"the guest agent did not answer within {deadline_s:.0f} s")

    @staticmethod
    def _kill(proc: Optional[subprocess.Popen]) -> None:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def _cmdline(self, boot_args: str, network: bool) -> str:
        if not network:
            return boot_args
        n = GUEST_NET
        return f"{boot_args} ip={n['guest_ip']}::{n['gateway']}:{n['netmask']}::eth0:off"

    def _share_read_only(self, p: pathlib.Path, single_link: bool = False) -> None:
        if self.run_as_gid is not None and os.geteuid() == 0:
            base.own_file(p, 0, self.run_as_gid, 0o640, single_link=single_link)
        else:
            fd = base.open_regular(p, single_link=single_link)
            try:
                if os.fstat(fd).st_mode & 0o444 != 0o444:
                    os.fchmod(fd, 0o644)
            finally:
                os.close(fd)

    # -- template "snapshot": the files, after one validation boot ------------------------------------------
    def build_snapshot(self, template: base.TemplateArtifacts, directory: pathlib.Path,
                       warmup: Optional[Callable[[GuestClient], None]] = None) -> base.Snapshot:
        """Boot the template once, as a clone would, to check that it comes up and its agent answers, and run the
        warm-up command there; keep the template's files (the scratch disk as built, not as the boot left it)."""
        directory.mkdir(parents=True, exist_ok=True)
        directory = directory.resolve()
        assert template.kernel and template.rootfs and template.scratch
        _link_or_copy(template.rootfs, directory / ROOTFS_NAME)
        _link_or_copy(template.kernel, directory / KERNEL_NAME)
        _sparse_copy(template.scratch, directory / SCRATCH_NAME)
        boot = directory / "boot"
        if boot.exists():
            shutil.rmtree(boot)
        boot.mkdir()
        _link_or_copy(directory / ROOTFS_NAME, boot / ROOTFS_NAME)
        _link_or_copy(directory / KERNEL_NAME, boot / KERNEL_NAME)
        _sparse_copy(directory / SCRATCH_NAME, boot / SCRATCH_NAME)
        unprivileged = self.run_as_uid is not None and os.geteuid() == 0
        if unprivileged:
            os.chown(boot, self.run_as_uid, self.run_as_gid)
            os.chown(boot / SCRATCH_NAME, self.run_as_uid, self.run_as_gid)
            for p in (directory / ROOTFS_NAME, directory / KERNEL_NAME):
                self._share_read_only(p)
        cmdline = self._cmdline(template.boot_args, template.network)
        el = template.extra.get("elastic")
        elastic = {**el, "region_mib": base.elastic_region_mib(el)} if el else None
        if elastic:
            cmdline += ELASTIC_ARGS.format(vcpus=int(template.vcpus)) + (REGION_ARGS if elastic["region_mib"] else "")
        timings: dict[str, float] = {}
        t0 = _now()
        proc, cid, qmp = self._start(boot, cmdline, template.vcpus, template.memory_mb, template.network,
                                     template.extra.get("netns"), None, unprivileged, elastic=elastic)
        try:
            guest, pong = self._wait_guest(proc, cid, self.boot_timeout)
            timings["boot_to_guest_s"] = _now() - t0
            if elastic:
                # the validation boot checks what every boot of it will do: its memory plugged, its vCPUs online
                if elastic["region_mib"]:
                    self._wait_plugged(qmp, template.memory_mb - elastic["min_memory_mb"], self.boot_timeout)
                r = guest.exec(base.guest_cpus_argv(template.vcpus), timeout_ms=30000)
                if r.get("exit_code") != 0 or base.cpus_online(r.get("stdout", b"")) != template.vcpus:
                    raise base.EngineError(f"the guest did not set {template.vcpus} vCPUs online (exit "
                                           f"{r.get('exit_code')}; it printed {r.get('stdout', b'')[-120:]!r}): "
                                           f"{r.get('stderr', b'')[:200]!r}")
            qmp.close()
            if warmup is not None:
                warmup(guest)
            guest.close()
        finally:
            qmp.close()
            self._kill(proc)
            shutil.rmtree(boot, ignore_errors=True)
        for p in (directory / ROOTFS_NAME, directory / KERNEL_NAME, directory / SCRATCH_NAME):
            self._share_read_only(p, single_link=p.name == SCRATCH_NAME)
        fp = self.host_fingerprint()
        snap = base.Snapshot(
            id=f"{template.name}@{fp}", engine=self.name, directory=directory,
            files={"rootfs": ROOTFS_NAME, "kernel": KERNEL_NAME, "scratch": SCRATCH_NAME},
            host_fingerprint=fp, vcpus=template.vcpus, memory_mb=template.memory_mb, network=template.network,
            meta={"template": template.name, "guest": pong, "timings": timings, "cmdline": cmdline,
                  "boot": True, "accel": self.accel(), "qemu": self.version(), "built_at": time.time(),
                  "elastic": elastic})
        (directory / "snapshot.json").write_text(json.dumps(
            {"id": snap.id, "engine": snap.engine, "files": snap.files, "host_fingerprint": snap.host_fingerprint,
             "vcpus": snap.vcpus, "memory_mb": snap.memory_mb, "network": snap.network, "meta": snap.meta},
            indent=2, default=str))
        return snap

    load_snapshot = staticmethod(base.load_snapshot)

    # -- clones: a boot each --------------------------------------------------------------------------------
    def prepare_workdir(self, snapshot: base.Snapshot, spec: base.VMSpec) -> pathlib.Path:
        wd = spec.workdir.resolve() if spec.workdir.exists() else spec.workdir
        wd.mkdir(parents=True, exist_ok=True)
        wd = wd.resolve()
        _link_or_copy(snapshot.path("rootfs"), wd / ROOTFS_NAME)
        _link_or_copy(snapshot.path("kernel"), wd / KERNEL_NAME)
        _sparse_copy(snapshot.path("scratch"), wd / SCRATCH_NAME)
        if self.run_as_uid is not None and os.geteuid() == 0:
            for p in (wd, wd / SCRATCH_NAME):
                os.chown(p, self.run_as_uid, self.run_as_gid)
            for p in (wd / ROOTFS_NAME, wd / KERNEL_NAME):
                self._share_read_only(p)
        return wd

    def restore(self, snapshot: base.Snapshot, spec: base.VMSpec, resume: bool = True) -> base.VMHandle:
        """Boot a VM from the snapshot's files and return once its guest agent answers (the owner process connects
        right after; a boot under TCG takes seconds, longer than its own connect deadline allows on a busy host)."""
        timings: dict[str, float] = {}
        t0 = _now()
        wd = self.prepare_workdir(snapshot, spec)
        timings["prepare_s"] = _now() - t0
        cmdline = snapshot.meta.get("cmdline") or ""
        el = snapshot.meta.get("elastic")
        t1 = _now()
        proc, cid, qmp = self._start(wd, cmdline, snapshot.vcpus, snapshot.memory_mb, snapshot.network, spec.netns,
                                     spec.sandbox_id, True, elastic=el)
        try:
            timings["spawn_qmp_s"] = _now() - t1
            guest, _ = self._wait_guest(proc, cid, self.boot_timeout)
            guest.close()
            timings["boot_to_guest_s"] = _now() - t1
            if el and el.get("region_mib"):
                # the guest plugs its memory above the floor as it boots: the VM is its size only once it has
                self._wait_plugged(qmp, snapshot.memory_mb - el["min_memory_mb"],
                                   max(1.0, self.boot_timeout - (_now() - t1)))
                timings["plugged_s"] = _now() - t1
            if not resume:
                qmp.cmd("stop")
        except Exception:
            qmp.close()
            self._kill(proc)
            self._remove_cgroup(spec.sandbox_id)
            raise
        qmp.close()
        h = base.VMHandle(engine=self.name, sandbox_id=spec.sandbox_id, workdir=wd, pid=proc.pid,
                          api_socket=wd / QMP_NAME, guest_socket=pathlib.Path(f"vsock:{cid}"),
                          state="running" if resume else "paused",
                          meta={"snapshot": snapshot.id, "timings": timings, "vm_id": spec.sandbox_id, "cid": cid,
                                "accel": self.accel(),
                                "confined": {"seccomp": self.seccomp, "cgroup": self.cgroup_limits,
                                             "uid": self.run_as_uid},
                                # its elastic range and the size it has now (docs/elastic.md)
                                "elastic": el, "size": {"vcpus": snapshot.vcpus, "memory_mb": snapshot.memory_mb}})
        h.meta["_proc"] = proc
        return h

    def _qmp(self, handle: base.VMHandle) -> QMP:
        assert handle.api_socket is not None
        return QMP(handle.api_socket, timeout=self.api_timeout)

    def _do(self, handle: base.VMHandle, name: str, **args: Any) -> Any:
        q = self._qmp(handle)
        try:
            return q.cmd(name, **args)
        finally:
            q.close()

    # -- elastic sandboxes (docs/elastic.md) ------------------------------------------------------------------------
    @staticmethod
    def _plugged_mib(q: QMP) -> int:
        """What the virtio-mem device has plugged now, in MiB."""
        return int(q.cmd("qom-get", path=VMEM_PATH, property="size")) // base.MIB

    @classmethod
    def _wait_plugged(cls, q: QMP, want_mib: int, timeout: float) -> None:
        """Wait until the guest has plugged `want_mib` (the size the VM boots at); EngineError when it does not."""
        deadline = _now() + timeout
        got = cls._plugged_mib(q)
        while got != want_mib and _now() < deadline:
            time.sleep(0.02)
            got = cls._plugged_mib(q)
        if got != want_mib:
            raise base.EngineError(f"the guest plugged {got} of {want_mib} MiB of memory in {timeout:.0f} s (its "
                                   "kernel needs CONFIG_VIRTIO_MEM)")

    @classmethod
    def _plug(cls, q: QMP, want_mib: int, timeout: float) -> int:
        """Ask the guest for `want_mib` of the virtio-mem device and wait until it has plugged or unplugged to that;
        on timeout set the request back to what it reached (so it stops trying) and return that."""
        q.cmd("qom-set", path=VMEM_PATH, property="requested-size", value=int(want_mib) * base.MIB)
        deadline = _now() + timeout
        while True:
            got = cls._plugged_mib(q)
            if got == want_mib or _now() >= deadline:
                break
            time.sleep(0.05)
        if got != want_mib:
            q.cmd("qom-set", path=VMEM_PATH, property="requested-size", value=got * base.MIB)
        return got

    def _cgroup(self, handle: base.VMHandle) -> Optional[pathlib.Path]:
        """The VM's own cgroup (<parent>/<vm id>), where its CPU and memory caps are; None without."""
        if not (self.cgroup_limits and (handle.meta.get("confined") or {}).get("cgroup") and handle.meta.get("vm_id")):
            return None
        return self._cgroup_dir(handle.meta["vm_id"])

    def resize(self, handle: base.VMHandle, vcpus: int, memory_mb: int, timeout: float = 30.0) -> dict[str, Any]:
        floor = int((handle.meta.get("elastic") or {}).get("min_memory_mb") or 0)

        def plug(total_mib: int, wait: float) -> int:
            q = self._qmp(handle)
            try:
                return floor + self._plug(q, total_mib - floor, wait)
            finally:
                q.close()

        def plugged() -> int:
            q = self._qmp(handle)
            try:
                n = self._plugged_mib(q)
                q.cmd("qom-set", path=VMEM_PATH, property="requested-size", value=n * base.MIB)
                return floor + n
            finally:
                q.close()

        return base.resize_vm(handle, vcpus, memory_mb, timeout, self._cgroup(handle),
                              lambda mb: (mb + self.memory_overhead_mb + self.tcg_tb_size_mb) * base.MIB, plug,
                              plugged)

    def pause(self, handle: base.VMHandle) -> None:
        self._do(handle, "stop")
        handle.state = "paused"

    def resume(self, handle: base.VMHandle) -> None:
        self._do(handle, "cont")
        handle.state = "running"

    def resize_disk(self, handle: base.VMHandle, name: str, size_bytes: int) -> None:
        """Grow the scratch disk with QMP block_resize: QEMU grows the file and tells the guest (virtio-blk)."""
        if name != "scratch":
            raise ValueError("only the scratch disk grows")
        self._do(handle, "block_resize", device="scratch", size=int(size_bytes))

    def destroy(self, handle: base.VMHandle) -> None:
        proc = handle.meta.get("_proc")
        if proc is not None:
            self._kill(proc)
        elif handle.pid:
            try:
                os.killpg(handle.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        handle.state = "stopped"
        self._remove_cgroup(handle.meta.get("vm_id"))
        shutil.rmtree(handle.workdir, ignore_errors=True)

    def stats(self, handle: base.VMHandle) -> dict[str, Any]:
        out: dict[str, Any] = {"state": handle.state, "accel": handle.meta.get("accel")}
        if handle.pid:
            try:
                with open(f"/proc/{handle.pid}/status") as f:
                    for line in f:
                        if line.startswith(("VmRSS:", "RssAnon:", "RssFile:")):
                            k, v = line.split(":", 1)
                            out[k] = v.strip()
            except FileNotFoundError:
                out["state"] = "gone"
        return out


def available(qemu_bin: str = "qemu-system-x86_64") -> bool:
    """QEMU and vhost-vsock are both here: what a host needs for this engine, with KVM or without."""
    if shutil.which(qemu_bin) is None or not os.path.exists("/dev/vhost-vsock"):
        return False
    return stat.S_ISCHR(os.stat("/dev/vhost-vsock").st_mode)

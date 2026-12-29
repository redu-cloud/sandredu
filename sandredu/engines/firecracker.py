"""Firecracker engine.

Template build (off the critical path): cold-boot the template with a read-only shared rootfs and a writable scratch
disk, wait for sandredu-guest over vsock, run the warm-up (loads binaries into the guest page cache, so clones start
warm), sync, pause, take a full snapshot. Clone (warm set, off the critical path): give the clone a private
directory with a hardlink to the shared rootfs and a copy of the scratch disk as it was at snapshot time, start
Firecracker there, load the snapshot (memory file mapped privately, so clones share the host page cache until they
write), resume, connect to the guest, pause. Claim (critical path): resume.

Paths: drives and the vsock socket are configured with RELATIVE paths at template boot. Firecracker opens them
relative to its working directory, so every clone resolves them inside its own directory. With the jailer, the
working directory is the jail root, which is the same idea (firecracker@v1.17.0:docs/jailer.md).

API used (firecracker@v1.17.0:src/firecracker/swagger/firecracker.yaml): PUT /boot-source, /drives/{id},
/machine-config, /vsock, /network-interfaces/{id}, /entropy, /actions; PATCH /vm, /network-interfaces/{id} (a
sandbox's bandwidth cap, docs/net-rate.md); PUT /snapshot/create and /snapshot/load (with `vsock_override`,
`network_overrides`, `clock_realtime`, lines 1697-1790).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import time
import uuid
from typing import Any, Callable, Optional

from sandredu.engines import base
from sandredu.engines.uds_http import APIError, UnixHTTPClient
from sandredu.guest_client import GuestClient, GuestError

LOG = logging.getLogger(__name__)

GUEST_CID = 3
VSOCK_NAME = "v.sock"
API_NAME = "fc.sock"
ROOTFS_NAME = "rootfs.ext4"
SCRATCH_NAME = "scratch.ext4"
# a user snapshot written inside the jail (decision D14), moved out after: never "vmstate" or "mem", which are links
# to the template's snapshot files there
SNAP_STATE_NAME = "user-snap.vmstate"
SNAP_MEM_NAME = "user-snap.mem"
PLACEHOLDER = "vol%d.img"          # a volume slot's empty stand-in (docs/volumes.md)
PLACEHOLDER_BYTES = 4096
VOLUME_NODE = "vol%d.dev"          # the attached volume's device node, next to the VM's other files
GUEST_NET = {"guest_ip": "169.254.0.2", "gateway": "169.254.0.1", "netmask": "255.255.255.252",
             "guest_mac": "06:00:a9:fe:00:02", "tap": "tap0"}
NET_IFACE = "eth0"                 # the NIC's iface_id, as the template build creates it
# A bandwidth cap's token bucket (docs/net-rate.md) refills in this many ms, or more for a cap so small that 100 ms of
# it would be under NET_RATE_MIN_BUCKET bytes. The bucket must hold more than the largest frame the net device charges
# to its limiter in one go (MAX_BUFFER_SIZE, 65562 bytes: firecracker@v1.17.0:src/vmm/src/devices/virtio/net/mod.rs:11):
# a larger frame empties it and is logged as an error, every time (src/vmm/src/rate_limiter/mod.rs, reduce()).
NET_RATE_REFILL_MS = 100
NET_RATE_MIN_BUCKET = 128 * 1024


def rate_limiter(mbit: Optional[int]) -> dict[str, Any]:
    """Firecracker's RateLimiter for a cap of `mbit` Mbit/s (1 Mbit = 10**6 bits): one bandwidth bucket of bytes that
    refills `size` tokens every `refill_time` ms, so the rate is exactly mbit * 125 bytes a millisecond. The bucket
    starts full, so a burst of `size` bytes (100 ms at the cap: 1,250,000 bytes at 100 Mbit/s) passes at once, then
    the cap holds; no one_time_burst. None: a bucket of size 0, which removes a limiter
    (firecracker@v1.17.0:docs/api_requests/patch-network-interface.md, "Removing Rate Limiting"; TokenBucket::new
    returns None for a size or refill time of 0: src/vmm/src/rate_limiter/mod.rs:87-91)."""
    if mbit is None:
        return {"bandwidth": {"size": 0, "refill_time": 0}}
    per_ms = int(mbit) * 125
    refill = max(NET_RATE_REFILL_MS, -(-NET_RATE_MIN_BUCKET // per_ms))
    return {"bandwidth": {"size": per_ms * refill, "refill_time": refill}}


def net_rate_body(mbit: Optional[int]) -> dict[str, Any]:
    """PATCH /network-interfaces/eth0's body for a cap of `mbit` (None: none), the same both ways: rx is what the
    guest receives, tx what it sends (PartialNetworkInterface, src/firecracker/swagger/firecracker.yaml:1622-1635)."""
    rl = rate_limiter(mbit)
    return {"iface_id": NET_IFACE, "rx_rate_limiter": rl, "tx_rate_limiter": dict(rl)}


def volume_drive(i: int) -> dict:
    """Volume slot i's drive as the snapshot build puts it. Writeback: the device offers the guest VirtIO flush, and
    Firecracker answers a flush with an fsync of the volume's device, so what the guest syncs is on the volume.
    Firecracker's default, Unsafe, offers no flush, and data the guest synced could stay in the host's page cache
    (firecracker@v1.17.0:docs/api_requests/block-caching.md:16-28,34-41). A PATCH cannot change it
    (PartialDrive, src/firecracker/swagger/firecracker.yaml:1607-1620), so it is set here, before the snapshot."""
    return {"drive_id": f"vol{i}", "path_on_host": PLACEHOLDER % i, "is_root_device": False,
            "is_read_only": False, "cache_type": "Writeback"}


def _now() -> float:
    return time.monotonic()


def _sparse_copy(src: pathlib.Path, dst: pathlib.Path) -> bool:
    """`dst` as a copy of `src`: sharing its blocks where the filesystem can (base.share_blocks: no data is written,
    whatever the size), otherwise its bytes, holes and blocks of zeros left out. True when they share."""
    fd = os.open(src, os.O_RDONLY | os.O_CLOEXEC)
    try:
        return _copy_from_fd(fd, dst)
    finally:
        os.close(fd)


def _copy_from_fd(fd: int, dst: pathlib.Path) -> bool:
    """A copy of the file `fd` is open on, as _sparse_copy makes one: the descriptor itself, or for the bytes cp on
    /dev/fd/N, which opens that file, never a path a VMM could have put a link in place of."""
    if base.share_blocks(fd, dst):
        return True
    subprocess.run(["cp", "--sparse=always", "--reflink=never", f"/dev/fd/{fd}", str(dst)], check=True, pass_fds=(fd,))
    return False


def _copy_regular(src: pathlib.Path, dst: pathlib.Path, single_link: bool = True) -> bool:
    """A copy (_copy_from_fd) of a file a VMM can write (in its jail), opened without following links and only when it is
    a regular file (with one link unless single_link is false): a VMM that put a link there to another file the host can
    read (another project's snapshot memory, the service's configuration) would otherwise have it copied into a
    snapshot as root, and handed to the next VM made from it (review of d3b45e6, finding 2)."""
    fd = base.open_regular(src, single_link=single_link)
    try:
        return _copy_from_fd(fd, dst)
    finally:
        os.close(fd)


def _move(src: pathlib.Path, dst: pathlib.Path) -> None:
    """A file a VMM wrote in its jail moved out of it: renamed when on one filesystem (then checked to be the file that
    was opened, which a swap during the rename would change), otherwise copied from the open file and the source
    removed. Never through a link the VMM put there, and never a file with other hard links (review of d3b45e6,
    finding 2)."""
    fd = base.open_regular(src)
    try:
        st = os.fstat(fd)
        try:
            os.replace(src, dst)
        except OSError:
            _copy_from_fd(fd, dst)
            src.unlink()
            return
        moved = os.stat(dst, follow_symlinks=False)
        if (moved.st_dev, moved.st_ino) != (st.st_dev, st.st_ino):
            dst.unlink()
            raise base.EngineError(f"{src} was replaced while it was moved out of the jail; refusing it")
    finally:
        os.close(fd)


def _link_or_copy(src: pathlib.Path, dst: pathlib.Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        _sparse_copy(src, dst)


class _TimerOff(base.EngineError):
    """The booted guest measured its timer wrong: a boot to do again."""


class FirecrackerEngine(base.Engine):
    resizable = True           # elastic sandboxes (docs/elastic.md); capabilities().resize says if this host can
    snapshots = True           # user snapshots and fork (decision D14): snapshot() and a restore from it
    suspends = True            # suspend to disk (decision D14, item 4): suspend_snapshot(), stop(), restore_suspended()
    net_rate_limits = True     # bandwidth caps (docs/net-rate.md): the NIC's rate limiters, set by PATCH after a load
    name = "firecracker"

    def __init__(self, firecracker_bin: str = "firecracker", jailer_bin: Optional[str] = None,
                 use_jailer: bool = False, jailer_uid: int = 0, jailer_gid: int = 0,
                 chroot_base: str = "/srv/jailer", log_level: str = "Warning", api_timeout: float = 10.0,
                 boot_timeout: float = 60.0, cgroup_limits: bool = True, memory_overhead_mb: int = 128,
                 parent_cgroup: Optional[str] = None, volume_slots: int = 0, cpu_template: str = "",
                 guest_boot_args: str = ""):
        self.firecracker_bin = firecracker_bin
        self.cpu_template = cpu_template          # the file with the CPU every host's sandboxes share (common_cpu.py)
        self._cpu: Any = False                    # its content once checked here; None: this host's own CPU
        self.guest_boot_args = " ".join(guest_boot_args.split())       # for the kernel of every template, after its own
        # placeholder drives every snapshot carries, so a restored VM can take Cinder volumes: Firecracker has no
        # block hotplug, but a running VM's drive may be pointed at another file or device (PATCH /drives,
        # firecracker@v1.17.0:docs/api_requests/patch-block.md, "a placeholder drive ... updated with the real one")
        self.volume_slots = max(0, int(volume_slots))
        self.jailer_bin = jailer_bin
        self.use_jailer = use_jailer
        self.jailer_uid = jailer_uid
        self.jailer_gid = jailer_gid
        self.chroot_base = pathlib.Path(chroot_base)
        self.log_level = log_level
        self.api_timeout = api_timeout
        self.boot_timeout = boot_timeout
        self.cgroup_limits = cgroup_limits
        self.memory_overhead_mb = memory_overhead_mb
        # relative to /sys/fs/cgroup; by default under the vmm's own cgroup (sandredu/common/cgroups.py)
        from sandredu.common import cgroups
        self.parent_cgroup = parent_cgroup or cgroups.vm_parent()
        self._version: Optional[str] = None
        # KVM_CLOCK_REALTIME is only in the snapshot when the host clocksource allows it (true on bare metal with
        # TSC, false inside a nested VM: measured 2026-11-07). None = not probed yet on this host.
        self._clock_realtime: Optional[bool] = None

    # -- identity -------------------------------------------------------------------------------------------
    def version(self) -> str:
        if self._version is None:
            out = subprocess.run([self.firecracker_bin, "--version"], capture_output=True, text=True, check=True)
            self._version = out.stdout.split()[1] if out.stdout else "unknown"
        return self._version

    def host_problems(self) -> list[str]:
        from sandredu.common import cgroups

        found = [base.binary_problem("Firecracker", self.firecracker_bin, "[firecracker] firecracker_bin"),
                 base.device_problem("/dev/kvm", "Firecracker needs KVM (a host without it can run the qemu engine)")]
        if self.use_jailer:
            found.append(base.binary_problem("the jailer", self.jailer_bin or "jailer", "[firecracker] jailer_bin"))
            if self.cgroup_limits:
                cg = cgroups.v2_problem()
                found.append(cg and f"[firecracker] cgroup_limits are on (with the jailer) but {cg}")
        return [p for p in found if p]

    def capabilities(self) -> base.Capabilities:
        return base.Capabilities(guest=base.GuestKind.LINUX, snapshot_restore=True, fork=True, pause=True,
                                 network=True, guest_channel="vsock", gpu=False, confidential=False,
                                 max_vcpus=32, max_memory_mb=32768, volumes=self.volume_slots,
                                 # the vCPU cap of an elastic VM is its own cgroup, which only the jailer gives it
                                 # (review of e30ca54: without, root in the guest could bring every vCPU online)
                                 resize=bool(self.use_jailer and self.cgroup_limits))

    def layout(self) -> str:
        # "wb": the slots' drives are Writeback (volume_drive); snapshots made before, with Unsafe ones, are not used
        more = f"-args{hashlib.sha256(self.guest_boot_args.encode()).hexdigest()[:8]}" if self.guest_boot_args else ""
        return (f"vol{self.volume_slots}wb" if self.volume_slots else "") + more

    def common_cpu(self) -> Optional[dict[str, Any]]:
        """The CPU template for new sandboxes ([firecracker] cpu_template), once this host is known to have all of it;
        None without one, or when this host lacks something: its sandboxes then get its own CPU, as without the option,
        and their snapshots start only here. Read once."""
        if self._cpu is False:
            self._cpu = None
            if self.cpu_template:
                from sandredu.engines import common_cpu     # here: owner processes, which start with sandboxes, need none

                try:
                    t = json.loads(pathlib.Path(self.cpu_template).read_text())
                    lacks = common_cpu.problems(t, common_cpu.host_cpu())
                except (OSError, ValueError, LookupError, TypeError) as e:
                    lacks = [f"{type(e).__name__}: {e}"]
                if lacks:
                    LOG.error("[firecracker] cpu_template %s is not used: this host cannot give sandboxes that CPU (%s). "
                              "Snapshots of its sandboxes start only here", self.cpu_template, "; ".join(lacks))
                else:
                    self._cpu = t
        return self._cpu

    def host_fingerprint(self) -> str:
        """The CPU new sandboxes get here: the common one, the same on every host that has it, else this host's own."""
        t = self.common_cpu()
        return self._cpu_fingerprint(t) if t else self._own_fingerprint()

    def starts(self, snapshot: base.Snapshot) -> bool:
        # also what was taken before cpu_template was set (this host's own CPU), or changed: the snapshot says which
        # CPU it has, and this host may still have all of that
        fp = snapshot.host_fingerprint
        if fp in (self.host_fingerprint(), self._own_fingerprint()):
            return True
        t = snapshot.meta.get("cpu_template")
        if not t or fp != self._cpu_fingerprint(t):
            return False
        from sandredu.engines import common_cpu
        return not common_cpu.problems(t, common_cpu.host_cpu())

    def _cpu_fingerprint(self, template: dict[str, Any]) -> str:
        from sandredu.engines import common_cpu
        return f"fc{self.version()}-cpu-{common_cpu.tag(template)}"

    def _own_fingerprint(self) -> str:
        info: dict[str, str] = {}
        with open("/proc/cpuinfo") as f:
            for line in f:
                if ":" not in line:
                    if info:
                        break
                    continue
                k, v = (x.strip() for x in line.split(":", 1))
                if k in ("vendor_id", "cpu family", "model", "model name", "flags") and k not in info:
                    info[k] = v
        raw = json.dumps({"cpu": info, "firecracker": self.version()}, sort_keys=True)
        return f"fc{self.version()}-{hashlib.sha256(raw.encode()).hexdigest()[:12]}"

    # -- process --------------------------------------------------------------------------------------------
    def jail_root(self, vm_id: str) -> pathlib.Path:
        """<chroot_base>/<exec file name>/<id>/root, the jailer's layout (firecracker@v1.17.0:docs/jailer.md)."""
        return self.chroot_base / pathlib.Path(self.firecracker_bin).name / vm_id / "root"

    def _spawn(self, workdir: pathlib.Path, vm_id: str, netns: Optional[str] = None,
               jailed: bool = False, vcpus: int = 1, memory_mb: int = 512,
               cgroups: bool = True) -> tuple[subprocess.Popen, pathlib.Path]:
        api = workdir / API_NAME
        if api.exists():
            api.unlink()
        if jailed:
            # Jailer: chroot = <chroot_base>/firecracker/<id>/root, which is `workdir` (prepared by the caller);
            # firecracker runs as jailer_uid inside it, in the sandbox netns, in its own cgroup v2 with CPU and
            # memory caps (guest memory + overhead), seccomp on (firecracker's default filter).
            cmd = [self.jailer_bin or "jailer", "--id", vm_id, "--exec-file", self.firecracker_bin,
                   "--uid", str(self.jailer_uid), "--gid", str(self.jailer_gid),
                   "--chroot-base-dir", str(self.chroot_base), "--cgroup-version", "2"]
            if self.cgroup_limits and cgroups:
                cmd += ["--parent-cgroup", self.parent_cgroup,
                        "--cgroup", f"cpu.max={vcpus * 100000} 100000",
                        "--cgroup", f"memory.max={(memory_mb + self.memory_overhead_mb) * 1024 * 1024}"]
            if netns:
                cmd += ["--netns", f"/var/run/netns/{netns}"]
            cmd += ["--", "--api-sock", "/" + API_NAME, "--level", self.log_level]
            cwd = None
        else:
            cmd = [self.firecracker_bin, "--api-sock", API_NAME, "--id", vm_id, "--level", self.log_level]
            if netns:
                cmd = ["ip", "netns", "exec", netns] + cmd
            cwd = str(workdir)
        # opened only around Popen, and closed whatever happens (the child keeps its own descriptor)
        with open(workdir / "firecracker.log", "ab") as log:
            proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True, close_fds=True)
        return proc, api

    def _wait_api(self, proc: subprocess.Popen, api: pathlib.Path) -> UnixHTTPClient:
        deadline = _now() + self.api_timeout
        client = UnixHTTPClient(str(api), timeout=self.api_timeout)
        while _now() < deadline:
            if proc.poll() is not None:
                # say why: the jailer and firecracker write their errors to firecracker.log next to the socket
                tail = ""
                try:
                    tail = (api.parent / "firecracker.log").read_text(errors="replace")[-600:].strip()
                except OSError:
                    pass
                raise base.EngineError(f"firecracker exited with {proc.returncode} before its API came up"
                                       + (f": {tail}" if tail else ""))
            if api.exists():
                try:
                    client.get("/")
                    return client
                except (OSError, APIError):
                    pass
            time.sleep(0.0005)
        raise base.EngineError("firecracker API did not come up")

    def _connect_guest(self, sock_path: pathlib.Path, timeout: float) -> GuestClient:
        g = GuestClient(str(sock_path), timeout=timeout)
        g.connect(deadline_s=timeout)
        return g

    # -- template snapshot ----------------------------------------------------------------------------------
    TIMER_BOOTS = 5

    def build_snapshot(self, template: base.TemplateArtifacts, directory: pathlib.Path,
                       warmup: Optional[Callable[[GuestClient], None]] = None) -> base.Snapshot:
        """Boots again, TIMER_BOOTS times in all, while the guest measured its timer wrong (_timer_off); then it keeps
        what it has: timers some percent late are better than no template."""
        for left in range(self.TIMER_BOOTS - 1, -1, -1):
            try:
                return self._build_snapshot(template, directory, warmup, any_timer=not left)
            except _TimerOff as e:
                LOG.warning("template %s: %s; booting it again", template.name, e)
                shutil.rmtree(directory)
        raise AssertionError("not reached")

    @staticmethod
    def _timer_off(guest: GuestClient) -> float:
        """How far the guest's timer is off, as a share of its rate. One whose timers are not set in TSC cycles measures
        its APIC timer once, over the first 100 ms or so of its boot: on a busy host that can come out wrong, and every
        sandbox of the template would have it. KVM's runs at 1 GHz, 16 to a tick, which is this multiplier in Linux.
        The answer is the guest's, whose image a member may have made: searched once from front to back, whatever it is."""
        try:
            text = guest.read_file("/proc/timer_list", max_bytes=1 << 20)[:1 << 20]
        except (OSError, GuestError):
            return 0.0
        m = re.search(rb"\bmult: {1,20}(\d{1,10})\b", text.partition(b"Clock Event Device: lapic\n")[2])
        return abs(int(m.group(1)) / ((1 << 32) / 16) - 1) if m else 0.0       # a kernel that does not tell: as it is

    def _build_snapshot(self, template: base.TemplateArtifacts, directory: pathlib.Path,
                        warmup: Optional[Callable[[GuestClient], None]], any_timer: bool) -> base.Snapshot:
        directory.mkdir(parents=True, exist_ok=True)
        assert template.kernel and template.rootfs and template.scratch
        _link_or_copy(template.rootfs, directory / ROOTFS_NAME)
        _sparse_copy(template.scratch, directory / SCRATCH_NAME)
        vm_id = "tpl-" + uuid.uuid4().hex[:12]
        # The build boots a member-supplied image, so it runs under the jailer like every clone (issue #4): files
        # linked into the jail, paths inside the chroot, the snapshot moved out afterwards. Without cgroup limits:
        # builds run in the agent, whose cgroup cannot enable controllers (the vmm's can).
        jailed = self.use_jailer and os.geteuid() == 0
        wd = self.jail_root(vm_id) if jailed else directory
        kernel = str(template.kernel.resolve())
        if jailed:
            wd.mkdir(parents=True, exist_ok=True)
            _link_or_copy(directory / ROOTFS_NAME, wd / ROOTFS_NAME)
            _link_or_copy(template.kernel, wd / "vmlinux")
            os.replace(directory / SCRATCH_NAME, wd / SCRATCH_NAME)
            os.chown(wd, self.jailer_uid, self.jailer_gid)
            os.chown(wd / SCRATCH_NAME, self.jailer_uid, self.jailer_gid)
            kernel = "vmlinux"
        self._make_placeholders(wd, owned=jailed)
        timings: dict[str, float] = {}
        t0 = _now()
        # a template with a NIC boots inside a namespace that holds tap0; each clone later has its own tap0
        proc, api_path = self._spawn(wd, vm_id, netns=template.extra.get("netns"), jailed=jailed,
                                     vcpus=template.vcpus, memory_mb=template.memory_mb, cgroups=False)
        try:
            api = self._wait_api(proc, api_path)
            boot_args = " ".join(x for x in (template.boot_args, self.guest_boot_args) if x)
            # an elastic template (docs/elastic.md) boots at the top of its vCPU range and the floor of its memory,
            # with the rest of its memory range as a virtio-mem region (only that region plugs and unplugs; vCPUs
            # cannot be added to a running VM: /machine-config is pre-boot only)
            el = template.extra.get("elastic")
            boot_vcpus = el["max_vcpus"] if el else template.vcpus
            boot_mem = el["min_memory_mb"] if el else template.memory_mb
            region = base.elastic_region_mib(el) if el else 0
            if region:
                boot_args += " memhp_default_state=online_movable"    # plugged memory online, and removable
            if template.network:
                n = GUEST_NET
                boot_args += f" ip={n['guest_ip']}::{n['gateway']}:{n['netmask']}::eth0:off"
            cpu = self.common_cpu()
            host_clock = False
            if cpu:
                from sandredu.engines import common_cpu
                api.put("/cpu-config", cpu)
                host_clock = common_cpu.host_clock(cpu)
                if host_clock:
                    # timers in nanoseconds: one set in TSC cycles would be off on a host with another TSC rate. And the
                    # TSC no clock at all: else the kernel wakes twice a second to compare it with kvm-clock
                    boot_args += " lapic=notscdeadline tsc=unstable"
            api.put("/boot-source", {"kernel_image_path": kernel, "boot_args": boot_args})
            api.put("/drives/rootfs", {"drive_id": "rootfs", "path_on_host": ROOTFS_NAME,
                                       "is_root_device": True, "is_read_only": True})
            api.put("/drives/scratch", {"drive_id": "scratch", "path_on_host": SCRATCH_NAME,
                                        "is_root_device": False, "is_read_only": False})
            for i in range(self.volume_slots):     # after scratch: the guest names them vdc, vdd, ...
                api.put(f"/drives/vol{i}", volume_drive(i))
            api.put("/machine-config", {"vcpu_count": boot_vcpus, "mem_size_mib": boot_mem, "smt": False})
            if region:
                api.put("/hotplug/memory", {"total_size_mib": region})
            api.put("/vsock", {"guest_cid": GUEST_CID, "uds_path": VSOCK_NAME})
            api.put("/entropy", {})
            if template.network:
                # never a rate limiter here: the snapshot would carry it into every clone, capped or not
                # (docs/net-rate.md); a sandbox's cap is set after its own load
                api.put(f"/network-interfaces/{NET_IFACE}", {"iface_id": NET_IFACE, "host_dev_name": GUEST_NET["tap"],
                                                             "guest_mac": GUEST_NET["guest_mac"]})
            api.put("/actions", {"action_type": "InstanceStart"})
            timings["start_api_s"] = _now() - t0
            guest = self._connect_guest(wd / VSOCK_NAME, self.boot_timeout)
            timings["boot_to_guest_s"] = _now() - t0
            pong = guest.ping()
            off = self._timer_off(guest) if host_clock else 0.0
            if off > 0.005:
                if not any_timer:
                    raise _TimerOff(f"its guest's timer is {off:.1%} off")
                LOG.warning("template %s: its guest's timer is %.1f %% off, and stays so", template.name, off * 100)
            if el:
                # the template's own size before its warm-up and snapshot (review of e30ca54: the warm-up ran with
                # the floor's memory): memory above the floor plugged, vCPUs above its count offline, so every VM
                # restored from it starts at that size
                want = template.memory_mb - boot_mem
                if want and self._plug(api, want, self.boot_timeout) != want:
                    raise base.EngineError(f"the guest plugged less than {want} MiB of hotplugged memory in "
                                           f"{self.boot_timeout:.0f} s (its kernel needs CONFIG_VIRTIO_MEM)")
                r = guest.exec(base.guest_cpus_argv(template.vcpus), timeout_ms=30000)
                if r.get("exit_code") != 0 or base.cpus_online(r.get("stdout", b"")) != template.vcpus:
                    raise base.EngineError(f"the guest did not set {template.vcpus} vCPUs online (exit "
                                           f"{r.get('exit_code')}; it printed {r.get('stdout', b'')[-120:]!r}): "
                                           f"{r.get('stderr', b'')[:200]!r}")
            if warmup is not None:
                warmup(guest)
            guest.exec(["sync"])
            guest.close()
            api.patch("/vm", {"state": "Paused"})
            # Writing the memory takes about a second a GiB on a fast disk and longer on a slow one: the build gets as
            # long as a sandbox snapshot does (_snapshot_timeout), not the API timeout. A fixed 10 s failed both 2 GiB
            # templates (docker, desktop-browser) on a live cloud, 21 Nov 2026.
            api.timeout = max(self.api_timeout, 30.0 + template.memory_mb / 100.0)
            t1 = _now()
            if jailed:
                api.put("/snapshot/create", {"snapshot_type": "Full", "snapshot_path": "vmstate",
                                             "mem_file_path": "mem"})
            else:
                api.put("/snapshot/create", {"snapshot_type": "Full", "snapshot_path": str(directory / "vmstate"),
                                             "mem_file_path": str(directory / "mem")})
            timings["snapshot_create_s"] = _now() - t1
        finally:
            self._kill(proc)
            if jailed:
                # the snapshot and the scratch disk as the build left it, out of the jail; then the jail goes
                for name in ("vmstate", "mem", SCRATCH_NAME):
                    if (wd / name).exists():
                        os.replace(wd / name, directory / name)
                self._remove_jail(vm_id)
            for name in (API_NAME, VSOCK_NAME):
                p = directory / name
                if p.exists():
                    p.unlink()
        for name in ("vmstate", "mem", SCRATCH_NAME):
            # read by jailed (non-root) clones, written by none: root-owned when built as root. The jailed VMM could
            # write the jail, so these are checked and changed without following links (base.own_file)
            base.own_file(directory / name, 0 if os.geteuid() == 0 else None, 0, 0o644)
        snap = base.Snapshot(
            id=f"{template.name}@{self.host_fingerprint()}",
            engine=self.name,
            directory=directory,
            files={"vmstate": "vmstate", "memory": "mem", "rootfs": ROOTFS_NAME, "scratch": SCRATCH_NAME},
            host_fingerprint=self.host_fingerprint(),
            vcpus=template.vcpus,
            memory_mb=template.memory_mb,
            network=template.network,
            meta={"template": template.name, "guest": pong, "timings": timings,
                  "firecracker": self.version(), "built_at": time.time(), "volume_slots": self.volume_slots,
                  "elastic": {**el, "region_mib": region} if el else None, "cpu_template": self.common_cpu()},
        )
        (directory / "snapshot.json").write_text(json.dumps(
            {"id": snap.id, "engine": snap.engine, "files": snap.files, "host_fingerprint": snap.host_fingerprint,
             "vcpus": snap.vcpus, "memory_mb": snap.memory_mb, "network": snap.network, "meta": snap.meta},
            indent=2, default=str))
        return snap

    load_snapshot = staticmethod(base.load_snapshot)

    # -- clones ---------------------------------------------------------------------------------------------
    def vm_dir(self, spec: base.VMSpec) -> pathlib.Path:
        """Where the VM's files live: the jail root with the jailer, the sandbox workdir without."""
        return self.jail_root(spec.sandbox_id.replace("_", "-")[:64]) if self.use_jailer else spec.workdir

    def prepare_workdir(self, snapshot: base.Snapshot, spec: base.VMSpec, link_scratch: bool = False) -> None:
        """Private files of a clone: shared rootfs (hardlink) + scratch disk as at snapshot time (a copy that shares
        its blocks where the filesystem can: base.share_blocks).

        With the jailer the snapshot's state and memory files are hardlinked into the jail as well (Firecracker can
        only open paths inside its chroot); hardlinks keep one page cache for every clone. `link_scratch`: the
        scratch disk linked instead of copied, for a snapshot used once (a suspended sandbox waking: its own disk,
        which nothing else reads), so a wake does not copy a disk of gigabytes.
        """
        wd = self.vm_dir(spec)
        wd.mkdir(parents=True, exist_ok=True)
        _link_or_copy(snapshot.path("rootfs"), wd / ROOTFS_NAME)
        if link_scratch:
            _link_or_copy(snapshot.path("scratch"), wd / SCRATCH_NAME)
        else:
            _sparse_copy(snapshot.path("scratch"), wd / SCRATCH_NAME)
        self._make_placeholders(wd, owned=self.use_jailer, slots=int(snapshot.meta.get("volume_slots") or 0))
        if self.use_jailer:
            _link_or_copy(snapshot.path("vmstate"), wd / "vmstate")
            _link_or_copy(snapshot.path("memory"), wd / "mem")
            os.chown(wd / SCRATCH_NAME, self.jailer_uid, self.jailer_gid)
            os.chown(wd, self.jailer_uid, self.jailer_gid)

    def restore(self, snapshot: base.Snapshot, spec: base.VMSpec, resume: bool = True,
                prepared: bool = False, connect_guest: bool = True, link_scratch: bool = False,
                cgroups: bool = True) -> base.VMHandle:
        timings: dict[str, float] = {}
        t0 = _now()
        if not prepared:
            self.prepare_workdir(snapshot, spec, link_scratch=link_scratch)
        timings["prepare_s"] = _now() - t0
        jailed = self.use_jailer
        wd = self.vm_dir(spec)
        vm_id = spec.sandbox_id.replace("_", "-")[:64]
        t1 = _now()
        proc, api_path = self._spawn(wd, vm_id, netns=spec.netns, jailed=jailed, vcpus=snapshot.vcpus or 1,
                                     memory_mb=snapshot.memory_mb or 512, cgroups=cgroups)
        try:
            api = self._wait_api(proc, api_path)
        except Exception:
            self._kill(proc)                      # an API that never came up may still have a live process
            if jailed:
                self._remove_jail(vm_id)
            raise
        timings["spawn_api_s"] = _now() - t1
        load: dict[str, Any] = {
            # inside the jail, paths are relative to the chroot
            "snapshot_path": "/vmstate" if jailed else str(snapshot.path("vmstate")),
            "mem_backend": {"backend_type": "File",
                            "backend_path": "/mem" if jailed else str(snapshot.path("memory"))},
            "resume_vm": resume,
            "vsock_override": {"uds_path": ("/" + VSOCK_NAME) if jailed else str(wd / VSOCK_NAME)},
            "clock_realtime": True,
        }
        cpu = snapshot.meta.get("cpu_template")
        if cpu:
            from sandredu.engines import common_cpu
            # moves kvm-clock on by the snapshot's age. A guest that reads time from the TSC is not touched by it, and
            # goes on from where it was; one that reads kvm-clock would find days gone by, and all its timers due.
            # Either's time of day is set by the seam (guest `claim` and `set_time`)
            load["clock_realtime"] = not common_cpu.host_clock(cpu)
        if snapshot.network and spec.tap_name:
            load["network_overrides"] = [{"iface_id": NET_IFACE, "host_dev_name": spec.tap_name}]
        # The bandwidth cap (docs/net-rate.md). A load cannot set one (NetworkOverride has iface_id and host_dev_name
        # only: src/firecracker/swagger/firecracker.yaml:1697-1713), and the net device comes back with the limiters
        # its snapshot holds (src/vmm/src/devices/virtio/net/persist.rs:96-97): none in a template's, the cap of the
        # sandbox a user or suspend snapshot was taken of. So the VM is loaded paused, its limiters set by PATCH
        # (post-boot, allowed on a paused VM), then resumed: no frame passes at any other rate. A sandbox with a cap
        # always gets the PATCH; one without, only to remove a cap its snapshot carries. Neither: as before.
        carried = snapshot.meta.get("net_rate_mbit")
        set_rate = bool(snapshot.network) and (spec.net_rate_mbit is not None or carried is not None)
        if set_rate:
            load["resume_vm"] = False
        marker = snapshot.directory / "clock_realtime"
        if self._clock_realtime is None and marker.exists():
            self._clock_realtime = marker.read_text().strip() == "1"
        if self._clock_realtime is False:
            load.pop("clock_realtime")
        t2 = _now()
        try:
            api.put("/snapshot/load", load)
            if self._clock_realtime is None:
                self._clock_realtime = True
        except APIError as e:
            if "clock_realtime" not in e.body or "clock_realtime" not in load:
                self._kill(proc)
                if jailed:
                    self._remove_jail(vm_id)
                raise
            # a failed load ends the Firecracker process: start a fresh one and load without clock_realtime;
            # the guest clock is set by the claim (guest `claim` op) instead
            self._clock_realtime = False
            try:
                marker.write_text("0\n")   # shared by every owner process restoring this snapshot
            except OSError:
                pass
            self._kill(proc)
            if jailed:
                # the jailer refuses a jail it has already populated ("Failed to create /dev/net/tun via mknod
                # inside the jail: File exists", measured in the VM, RUNLOG 04:09): start from a clean one
                self._remove_jail(vm_id)
                self.prepare_workdir(snapshot, spec, link_scratch=link_scratch)
            proc, api_path = self._spawn(wd, vm_id, netns=spec.netns, jailed=jailed, vcpus=snapshot.vcpus or 1,
                                         memory_mb=snapshot.memory_mb or 512, cgroups=cgroups)
            try:
                api = self._wait_api(proc, api_path)
                load.pop("clock_realtime")
                api.put("/snapshot/load", load)
            except Exception:
                self._kill(proc)
                if jailed:
                    self._remove_jail(vm_id)
                raise
        except Exception:
            # no answer (the API client's timeout, a cut connection): the load may still finish, and with resume_vm
            # the VM would run on files the caller takes for untouched (a suspend's scratch disk, linked for a wake:
            # review of 8b02acf, finding F3). It ends here, as for an error the API answered
            self._kill(proc)
            if jailed:
                self._remove_jail(vm_id)
            raise
        timings["snapshot_load_s"] = _now() - t2
        if set_rate:
            t3 = _now()
            try:
                api.patch(f"/network-interfaces/{NET_IFACE}", net_rate_body(spec.net_rate_mbit))
                if resume:
                    api.patch("/vm", {"state": "Resumed"})
            except Exception:
                # a VM whose cap may not hold never runs (and one that may run is ended): as for a failed load
                self._kill(proc)
                if jailed:
                    self._remove_jail(vm_id)
                raise
            timings["net_rate_s"] = _now() - t3
        handle = base.VMHandle(engine=self.name, sandbox_id=spec.sandbox_id, workdir=wd, pid=proc.pid,
                               api_socket=api_path, guest_socket=wd / VSOCK_NAME,
                               state="running" if resume else "paused",
                               meta={"snapshot": snapshot.id, "timings": timings, "jailed": jailed,
                                     "vm_id": vm_id,
                                     # whether it has a NIC, and its bandwidth cap (None: none; without a NIC nothing
                                     # passes, so any cap holds)
                                     "network": bool(snapshot.network), "net_rate_mbit": spec.net_rate_mbit,
                                     # the slots this VM has: its snapshot's, which may predate a changed setting
                                     "volume_slots": int(snapshot.meta.get("volume_slots") or 0),
                                     # its elastic range and the size it has now (docs/elastic.md)
                                     "elastic": snapshot.meta.get("elastic"),
                                     "size": {"vcpus": snapshot.vcpus, "memory_mb": snapshot.memory_mb}})
        handle.meta["_proc"] = proc  # not serialized; the shim keeps the Popen
        return handle

    TRY_SCRATCH = "try-scratch"

    def try_load(self, snapshot: base.Snapshot, netns: Optional[str] = None, tap_name: Optional[str] = None) -> None:
        # nothing reads the disk of a VM that never runs: an empty one of its size stands in, so none is copied. Without
        # cgroup limits, as a build: this runs in the agent, whose cgroup cannot give any
        scratch = snapshot.directory / self.TRY_SCRATCH
        vm = f"try-{uuid.uuid4().hex[:12]}"
        workdir = snapshot.directory / vm
        try:
            with open(scratch, "xb") as f:           # never through a file of that name that came with the copy
                f.truncate(snapshot.path("scratch").stat().st_size)
            self.destroy(self.restore(
                dataclasses.replace(snapshot, files={**snapshot.files, "scratch": self.TRY_SCRATCH}),
                base.VMSpec(sandbox_id=vm, workdir=workdir, netns=netns, tap_name=tap_name), resume=False, cgroups=False))
        finally:
            scratch.unlink(missing_ok=True)
            shutil.rmtree(workdir, ignore_errors=True)

    def _api(self, handle: base.VMHandle, timeout: Optional[float] = None) -> UnixHTTPClient:
        assert handle.api_socket is not None
        return UnixHTTPClient(str(handle.api_socket), timeout=timeout or self.api_timeout)

    def _snapshot_timeout(self, handle: base.VMHandle) -> float:
        """How long PUT /snapshot/create may take: Firecracker answers once the memory is written, about 1 GiB a
        second here (512 MiB in 765 ms, RUNLOG 2026-11-18), so 30 s plus a second for every 100 MiB, never less than
        the API timeout. A fixed 10 s failed every VM of more than about 6 to 10 GiB after pausing it (review of
        d3b45e6, finding 5)."""
        size = handle.meta.get("size") or {}
        mem = int(size.get("memory_mb") or handle.meta.get("memory_mb") or 0)
        return max(self.api_timeout, 30.0 + mem / 100.0)

    # -- elastic sandboxes (docs/elastic.md) ------------------------------------------------------------------------
    @staticmethod
    def _plug(api: UnixHTTPClient, want_mib: int, timeout: float) -> int:
        """Ask the guest for `want_mib` of the hotpluggable region and wait until it has plugged or unplugged to
        that; on timeout set the request back to what it reached (so it stops trying) and return that."""
        api.patch("/hotplug/memory", {"requested_size_mib": want_mib})
        deadline = _now() + timeout
        while True:
            got = int(api.get("/hotplug/memory").get("plugged_size_mib") or 0)
            if got == want_mib or _now() >= deadline:
                break
            time.sleep(0.05)
        if got != want_mib:
            api.patch("/hotplug/memory", {"requested_size_mib": got})
        return got

    def _cgroup(self, handle: base.VMHandle) -> Optional[pathlib.Path]:
        """The VM's own cgroup (the jailer's <parent>/<vm id>), where its CPU and memory caps are; None without."""
        if not (self.cgroup_limits and handle.meta.get("jailed") and handle.meta.get("vm_id")):
            return None
        return pathlib.Path("/sys/fs/cgroup") / self.parent_cgroup / handle.meta["vm_id"]

    def resize(self, handle: base.VMHandle, vcpus: int, memory_mb: int, timeout: float = 30.0) -> dict[str, Any]:
        floor = int((handle.meta.get("elastic") or {}).get("min_memory_mb") or 0)

        def plug(total_mib: int, wait: float) -> int:
            return floor + self._plug(self._api(handle), total_mib - floor, wait)

        def plugged() -> int:
            n = int(self._api(handle).get("/hotplug/memory").get("plugged_size_mib") or 0)
            self._api(handle).patch("/hotplug/memory", {"requested_size_mib": n})
            return floor + n

        return base.resize_vm(handle, vcpus, memory_mb, timeout, self._cgroup(handle),
                              lambda mb: (mb + self.memory_overhead_mb) * base.MIB, plug, plugged)

    def set_net_rate(self, handle: base.VMHandle, mbit: Optional[int]) -> None:
        """The bandwidth cap of a VM that runs or waits paused (a warm VM's, at its claim): PATCH
        /network-interfaces/eth0, post-boot only, whatever the vCPUs' state (firecracker@v1.17.0:
        src/firecracker/swagger/firecracker.yaml:736-763; it swaps the token buckets and nothing else:
        src/vmm/src/rate_limiter/mod.rs:475-486). Raises when Firecracker did not take it; the VM keeps the cap it
        had then, as far as is known (the caller must not hand it out)."""
        if handle.meta.get("network"):
            self._api(handle).patch(f"/network-interfaces/{NET_IFACE}", net_rate_body(mbit))
        handle.meta["net_rate_mbit"] = mbit

    def pause(self, handle: base.VMHandle) -> None:
        self._api(handle).patch("/vm", {"state": "Paused"})
        handle.state = "paused"

    def resume(self, handle: base.VMHandle) -> None:
        self._api(handle).patch("/vm", {"state": "Resumed"})
        handle.state = "running"

    def _make_placeholders(self, wd: pathlib.Path, owned: bool, slots: Optional[int] = None) -> None:
        """The empty files the volume slots stand on until a volume comes (one 4 KiB sparse file each)."""
        for i in range(self.volume_slots if slots is None else slots):
            p = wd / (PLACEHOLDER % i)
            with open(p, "wb") as f:
                f.truncate(PLACEHOLDER_BYTES)
            if owned:
                os.chown(p, self.jailer_uid, self.jailer_gid)

    def volume_slot_count(self, handle: base.VMHandle) -> int:
        return int((handle.meta or {}).get("volume_slots", self.volume_slots))

    def attach_volume(self, handle: base.VMHandle, slot: int, device_path: str) -> str:
        """A device node for the volume where the VMM resolves its paths (the jail root with the jailer, which
        cannot see the host's /dev), owned by the VMM's uid, then the slot's drive pointed at it: Firecracker opens
        it and tells the guest the new size (PATCH /drives/{id})."""
        slots = self.volume_slot_count(handle)
        if not 0 <= slot < slots:
            raise base.EngineError(f"this VM has {slots} volume slot(s) ([firecracker] volume_slots when its snapshot "
                                   f"was made), not slot {slot}")
        st = os.stat(device_path)
        if not stat.S_ISBLK(st.st_mode):
            raise base.EngineError(f"{device_path} is not a block device")
        node = pathlib.Path(handle.workdir) / (VOLUME_NODE % slot)
        if node.exists() or node.is_symlink():
            node.unlink()
        os.mknod(node, stat.S_IFBLK | 0o600, st.st_rdev)
        if self.use_jailer:
            # the jail root is the running VMM's to write: a link put in the node's place is not followed (the rule
            # of security review finding 9, docs/admin/operator-guide.md)
            os.chown(node, self.jailer_uid, self.jailer_gid, follow_symlinks=False)
        self._api(handle).patch(f"/drives/vol{slot}", {"drive_id": f"vol{slot}", "path_on_host": VOLUME_NODE % slot})
        return "vd" + chr(ord("c") + slot)

    def detach_volume(self, handle: base.VMHandle, slot: int) -> None:
        """Back to the placeholder: Firecracker closes the device, the host may disconnect it."""
        self._api(handle).patch(f"/drives/vol{slot}", {"drive_id": f"vol{slot}", "path_on_host": PLACEHOLDER % slot})
        node = pathlib.Path(handle.workdir) / (VOLUME_NODE % slot)
        if node.exists():
            node.unlink()

    def resize_disk(self, handle: base.VMHandle, name: str, size_bytes: int) -> None:
        """Grow the scratch file, then update the drive: Firecracker re-reads the file's size and tells the guest
        (PATCH /drives/{id}, firecracker@v1.17.0:src/firecracker/swagger/firecracker.yaml:313)."""
        if name != "scratch":
            raise ValueError("only the scratch disk grows")
        base.grow_file(pathlib.Path(handle.workdir) / SCRATCH_NAME, size_bytes)   # the VMM can write that directory
        # the drive's path as the VMM sees it: relative to its working directory, the jail root when jailed
        self._api(handle).patch(f"/drives/{name}", {"drive_id": name, "path_on_host": SCRATCH_NAME})

    def snapshot(self, handle: base.VMHandle, directory: pathlib.Path, snapshot_id: Optional[str] = None,
                 base_snapshot: Optional[base.Snapshot] = None, resume: bool = True,
                 move_scratch: bool = False, kind: str = "user") -> base.Snapshot:
        """A running sandbox's state as a restorable snapshot (decision D14: snapshots, fork, suspend to disk): pause,
        write a full snapshot (vmstate and memory) and the scratch disk as it is now, link the rootfs, write
        snapshot.json, and resume when it was running (unless `resume` is false: a suspend ends the VM next).

        Under the jailer Firecracker can only write inside its chroot, so the state is written there under names of
        its own and moved out: `vmstate` and `mem` in the jail are hard links to the template's snapshot files, and
        writing over them would change the template for every clone. `base_snapshot` (what the VM was started from)
        gives the sizes, the network and the meta a restore needs; the size the VM has now (an elastic sandbox may
        have been resized) wins over its size.

        `move_scratch` (a suspend: the VM ends next and wakes from this snapshot): the scratch disk is moved out of the
        VM's directory instead of copied, last, and moved back when anything fails, so the VM can go on as it was."""
        was_running = handle.state == "running"
        directory.mkdir(parents=True, exist_ok=True)
        api = self._api(handle, timeout=self._snapshot_timeout(handle))
        jailed = bool(handle.meta.get("jailed"))
        # before the VM pauses: both may run the firecracker binary the first time, and an error once a suspend had
        # moved the scratch disk out left the disk outside the VM's directory (review of 8b02acf, finding F4)
        # the CPU this VM was started with, which is not always the one new VMs get here (cpu_template set since)
        fp = base_snapshot.host_fingerprint if base_snapshot is not None else self.host_fingerprint()
        cpu = base_snapshot.meta.get("cpu_template") if base_snapshot is not None else self.common_cpu()
        fc_version = self.version()
        if was_running and not move_scratch and base.shares_blocks(directory):
            # blocks are shared once they are on the disk: what the VM wrote and the host still holds in memory is
            # written out here, while the VM runs, so that its pause below does not wait for it (up to gigabytes)
            fd = base.open_regular(handle.workdir / SCRATCH_NAME)
            try:
                os.fdatasync(fd)
            finally:
                os.close(fd)
        if was_running:
            self.pause(handle)
        t0 = _now()
        try:
            if jailed:
                api.put("/snapshot/create", {"snapshot_type": "Full", "snapshot_path": SNAP_STATE_NAME,
                                             "mem_file_path": SNAP_MEM_NAME})
                _move(handle.workdir / SNAP_STATE_NAME, directory / "vmstate")
                _move(handle.workdir / SNAP_MEM_NAME, directory / "mem")
            else:
                api.put("/snapshot/create", {"snapshot_type": "Full", "snapshot_path": str(directory / "vmstate"),
                                             "mem_file_path": str(directory / "mem")})
            # the rootfs is read-only in the VM and the same file as the one it started from: linked from there (root's
            # own file, outside the jail), and only when that is gone copied from the jail's, opened without
            # following links (review of d3b45e6, finding 2)
            started = base_snapshot.path("rootfs") if base_snapshot is not None and "rootfs" in base_snapshot.files \
                else None
            if started is not None and started.is_file() and not started.is_symlink():
                _link_or_copy(started, directory / ROOTFS_NAME)
            else:
                _copy_regular(handle.workdir / ROOTFS_NAME, directory / ROOTFS_NAME, single_link=False)
            shared = False
            if move_scratch:
                _move(handle.workdir / SCRATCH_NAME, directory / SCRATCH_NAME)
            else:
                shared = _copy_regular(handle.workdir / SCRATCH_NAME, directory / SCRATCH_NAME)
            took = _now() - t0
            # the memory holds the owner's data: readable by root and the jailer's group (a restore maps it read-only
            # inside a jail), not by everyone as a template's is
            for name in ("vmstate", "mem", SCRATCH_NAME):
                base.own_file(directory / name, 0 if os.geteuid() == 0 else None, self.jailer_gid, 0o640)
            size = handle.meta.get("size") or {}
            bs = base_snapshot
            network = bool(bs.network) if bs else bool(handle.meta.get("network"))
            snap = base.Snapshot(
                id=snapshot_id or f"snap-{handle.sandbox_id}-{int(time.time())}", engine=self.name,
                directory=directory,
                files={"vmstate": "vmstate", "memory": "mem", "rootfs": ROOTFS_NAME, "scratch": SCRATCH_NAME},
                host_fingerprint=fp,
                vcpus=int(size.get("vcpus") or (bs.vcpus if bs else 0) or 1),
                memory_mb=int(size.get("memory_mb") or (bs.memory_mb if bs else 0) or 512),
                network=network,
                meta={"parent": handle.sandbox_id, "kind": kind, "taken_at": time.time(),
                      "took_s": round(took, 3), "firecracker": fc_version,
                      "volume_slots": int(handle.meta.get("volume_slots") or 0),
                      "elastic": handle.meta.get("elastic"), "cpu_template": cpu,
                      # the cap its net device's limiters hold, which a restore of it starts with (docs/net-rate.md)
                      "net_rate_mbit": handle.meta.get("net_rate_mbit") if network else None,
                      "template": (bs.meta.get("template") if bs else None), "from_snapshot": bs.id if bs else None})
            (directory / "snapshot.json").write_text(json.dumps(
                {"id": snap.id, "engine": snap.engine, "files": snap.files, "host_fingerprint": snap.host_fingerprint,
                 "vcpus": snap.vcpus, "memory_mb": snap.memory_mb, "network": snap.network, "meta": snap.meta},
                indent=2, default=str))
        except Exception as e:
            for name in (SNAP_STATE_NAME, SNAP_MEM_NAME):
                try:
                    (handle.workdir / name).unlink()
                except OSError:
                    pass
            if move_scratch:
                # everything the suspend wrote goes, and the disk goes back, so the VM can go on as it was; when the
                # disk cannot go back it is the VM's only copy, and the caller must keep it where it is
                for name in ("vmstate", "mem", ROOTFS_NAME, "snapshot.json"):
                    try:
                        (directory / name).unlink()
                    except OSError:
                        pass
                if not self._scratch_back(handle, directory):
                    if was_running and resume:
                        self.resume(handle)
                    raise base.DiskStranded(f"sandbox {handle.sandbox_id}: its scratch disk could not be moved back "
                                            f"after a failed suspend; it stays at {directory / SCRATCH_NAME}") from e
            if was_running and resume:
                self.resume(handle)
            raise
        if was_running and resume:
            self.resume(handle)
        if shared:
            # after the VM goes on: this reads the whole disk, of the snapshot's own copy, which nothing writes
            base.dig_holes(directory / SCRATCH_NAME)
        return snap

    @staticmethod
    def _scratch_back(handle: base.VMHandle, directory: pathlib.Path) -> bool:
        """A suspend that failed after it moved the scratch disk out: the disk back in the VM's directory, so the VM
        goes on with it (Firecracker kept the file open, but a later snapshot or disk growth opens it by its name). A
        half move (a copy whose source could not be removed) leaves the VM's own file and drops the copy. True when the
        VM's directory has its disk after it."""
        src, dst = directory / SCRATCH_NAME, handle.workdir / SCRATCH_NAME
        try:
            if dst.exists():
                src.unlink(missing_ok=True)
            elif src.exists():
                _move(src, dst)
        except Exception:  # noqa: BLE001 - the suspend's own error is what the caller sees
            LOG.exception("sandbox %s: its scratch disk could not be moved back after a failed suspend",
                          handle.sandbox_id)
        return dst.exists()

    # -- suspend to disk (decision D14, item 4) ---------------------------------------------------------------
    def suspend_snapshot(self, handle: base.VMHandle, directory: pathlib.Path,
                         base_snapshot: Optional[base.Snapshot] = None) -> base.Snapshot:
        """The VM's memory and state written to `directory`, its scratch disk moved there (it ends next, so nothing
        is copied: a disk of gigabytes is a rename), the VM left paused for stop()."""
        return self.snapshot(handle, directory, snapshot_id=f"suspend-{handle.sandbox_id}",
                             base_snapshot=base_snapshot, resume=False, move_scratch=True, kind="suspend")

    def stop(self, handle: base.VMHandle) -> None:
        """The VM's process killed and what only it used removed: its jail (and cgroup), or without the jailer its
        files in the sandbox directory, which is the owner process's too (its control socket, its event log and the
        suspend snapshot stay)."""
        self.destroy(handle, keep_files=True)
        if not handle.meta.get("jailed"):
            self._clear_vm_files(pathlib.Path(handle.workdir), self.volume_slot_count(handle))

    @staticmethod
    def _clear_vm_files(wd: pathlib.Path, slots: int) -> None:
        """Without the jailer, the VM's own files in the sandbox directory (never the owner process's)."""
        names = [ROOTFS_NAME, SCRATCH_NAME, API_NAME, VSOCK_NAME, "vmstate", "mem"]
        names += [PLACEHOLDER % i for i in range(slots)] + [VOLUME_NODE % i for i in range(slots)]
        for name in names:
            try:
                (wd / name).unlink()
            except FileNotFoundError:
                pass

    def restore_suspended(self, snapshot: base.Snapshot, spec: base.VMSpec) -> base.VMHandle:
        """Running again from its suspend snapshot, the scratch disk linked back (never copied): the snapshot is used
        up when this returns. A load that fails ends before the VM ran, so its disk is as it was. What an earlier wake
        that failed half way, or a stop that could not remove everything, left of this VM goes first (its VM is not
        running): the links into it would otherwise meet files of the same names, and this wake fail, and every one
        after it."""
        # a VMM of this sandbox that outlived a failed restore must not run on beside the new one, on the same disk
        # (review of 8b02acf, finding F3; restore itself now ends one whose load got no answer)
        from sandredu.vmm.server import kill_leftovers
        kill_leftovers(spec.sandbox_id)
        if self.use_jailer:
            self._remove_jail(spec.sandbox_id.replace("_", "-")[:64])
        else:
            self._clear_vm_files(self.vm_dir(spec), int(snapshot.meta.get("volume_slots") or 0))
        # loaded paused, and resumed only once the load has answered: a load whose answer is lost then never ran the
        # VM on its disk before it is killed (the skeptic's check of finding F3)
        handle = self.restore(snapshot, spec, resume=False, link_scratch=True)
        try:
            self.resume(handle)
        except Exception:
            self._kill(handle.meta.get("_proc"))
            if handle.meta.get("jailed"):
                self._remove_jail(handle.meta.get("vm_id", ""))
            raise
        return handle

    @staticmethod
    def _kill(proc: Optional[subprocess.Popen]) -> None:
        if proc is None:
            return
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def destroy(self, handle: base.VMHandle, keep_files: bool = False) -> None:
        proc = handle.meta.get("_proc")
        if proc is not None:
            self._kill(proc)
        elif handle.pid:
            try:
                os.killpg(handle.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        handle.state = "stopped"
        if not keep_files and handle.workdir.exists():
            shutil.rmtree(handle.workdir, ignore_errors=True)
        if handle.meta.get("jailed"):
            self._remove_jail(handle.meta.get("vm_id", ""))

    def garbage_collect(self, live_ids: set[str], min_age_s: float = 300.0) -> int:
        """Jails of VMs that are gone: an owner process that dies with its container (a sandredu_vmm restart) never
        runs destroy, and its jail keeps hardlinks to snapshot and rootfs files that were deleted since (measured
        in the VM: 77 jails, 7 live sandboxes, 17 GB, RUNLOG 04:14). Never touches a jail younger than min_age_s
        (one being set up right now)."""
        base_dir = self.chroot_base / pathlib.Path(self.firecracker_bin).name
        if not base_dir.is_dir():
            return 0
        live = {i.replace("_", "-")[:64] for i in live_ids}
        removed = 0
        now = time.time()
        for d in list(base_dir.iterdir()):
            try:
                young = now - d.stat().st_mtime < min_age_s
            except FileNotFoundError:
                continue
            if d.name in live or young:
                continue
            self._remove_jail(d.name)
            removed += 1
        return removed

    def _remove_jail(self, vm_id: str) -> None:
        """The jail directory <chroot_base>/firecracker/<id> and the VM's cgroup, once its process is gone."""
        if not vm_id:
            return
        shutil.rmtree(self.jail_root(vm_id).parent, ignore_errors=True)
        cg = pathlib.Path("/sys/fs/cgroup") / self.parent_cgroup / vm_id
        for _ in range(20):
            try:
                cg.rmdir()
                break
            except FileNotFoundError:
                break
            except OSError:
                time.sleep(0.05)                   # processes still leaving the cgroup

    def stats(self, handle: base.VMHandle) -> dict[str, Any]:
        out: dict[str, Any] = {"state": handle.state}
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

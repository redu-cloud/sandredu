"""Cloud Hypervisor engine (second engine behind the same interface, decision D2).

API: REST over a Unix socket, `PUT /api/v1/vm.create|vm.boot|vm.pause|vm.resume|vm.snapshot|vm.restore`
(cloud-hypervisor@v54.0:vmm/src/api/openapi/cloud-hypervisor.yaml). A snapshot directory holds `config.json` (VM
config with absolute paths), `state.json` and `memory-ranges` (cloud-hypervisor@v54.0:docs/snapshot_restore.md).

Clones: every clone gets its own restore directory: `state.json` and `memory-ranges` are hardlinked (one page cache;
`memory_restore_mode: CopyOnWrite` maps the memory file copy-on-write, the equivalent of Firecracker's private file
mapping, except for an elastic template's VMs: Cloud Hypervisor copies resizable RAM, see `_sparse_rewrite`), and
`config.json` is rewritten so disks and the vsock socket point into the clone's own directory. The
guest channel is the same hybrid vsock (`CONNECT <port>` / `OK <port>`) as Firecracker, so GuestClient is shared.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import pathlib
import shutil
import signal
import subprocess
import time
from typing import Any, Callable, Optional

from sandredu.engines import base
from sandredu.engines.firecracker import GUEST_NET, _link_or_copy, _sparse_copy
from sandredu.engines.uds_http import APIError, UnixHTTPClient
from sandredu.guest_client import GuestClient

API_NAME = "ch.sock"
VSOCK_NAME = "v.sock"
ROOTFS_NAME = "rootfs.ext4"
SCRATCH_NAME = "scratch.ext4"
SNAP_DIR = "snap"
MEMORY_NAME = "memory-ranges"          # the guest memory file of a snapshot (cloud-hypervisor@v54.0)
KERNEL_NAME = "vmlinux"
GUEST_CID = 3
SPARSE_CHUNK = 1 << 20
SPARSE_PAGE = 4096


def _now() -> float:
    return time.monotonic()


def _rewrite_paths(obj: Any, old: str, new: str) -> Any:
    if isinstance(obj, dict):
        return {k: _rewrite_paths(v, old, new) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_rewrite_paths(v, old, new) for v in obj]
    if isinstance(obj, str) and obj.startswith(old):
        return new + obj[len(old):]
    return obj


class CloudHypervisorEngine(base.Engine):
    name = "cloud-hypervisor"
    resizable = True           # elastic sandboxes (docs/elastic.md); capabilities().resize says if this host can

    def __init__(self, ch_bin: str = "cloud-hypervisor", api_timeout: float = 10.0, boot_timeout: float = 60.0,
                 memory_restore_mode: str = "CopyOnWrite", landlock: bool = False, cgroup_limits: bool = False,
                 memory_overhead_mb: int = 128, parent_cgroup: Optional[str] = None, run_as_uid: Optional[int] = None,
                 run_as_gid: Optional[int] = None, **_ignored: Any):
        """Confinement (the jailer's job for Firecracker), each optional:
        - landlock: the VMM may touch only the paths of its VM config and its own directory, from vm.create (or
          right after the snapshot memory is mapped on restore: cloud-hypervisor@v54.0:vmm/src/lib.rs:2135-2152);
        - cgroup_limits: its own cgroup v2 `<parent_cgroup>/<sandbox id>` with cpu.max = vCPUs and memory.max =
          guest memory + memory_overhead_mb, entered before exec (sandredu_vmm delegates the controllers);
        - run_as_uid/gid: the VMM drops to this uid (plus /dev/kvm's group) with no capabilities and no_new_privs;
          the sandbox's TAP must be owned by the same uid (`sandredu/agent/network.py: tap_owner_args`).
        """
        self.ch_bin = ch_bin
        self.api_timeout = api_timeout
        self.boot_timeout = boot_timeout
        self.memory_restore_mode = memory_restore_mode
        self.landlock = landlock
        self.cgroup_limits = cgroup_limits
        self.memory_overhead_mb = memory_overhead_mb
        # relative to /sys/fs/cgroup; by default under the vmm's own cgroup (sandredu/common/cgroups.py)
        from sandredu.common import cgroups
        self.parent_cgroup = parent_cgroup or cgroups.vm_parent()
        self.run_as_uid = run_as_uid
        self.run_as_gid = run_as_gid if run_as_gid is not None else run_as_uid
        self._version: Optional[str] = None

    def version(self) -> str:
        if self._version is None:
            out = subprocess.run([self.ch_bin, "--version"], capture_output=True, text=True, check=True)
            self._version = out.stdout.split()[-1] if out.stdout else "unknown"
        return self._version

    def host_problems(self) -> list[str]:
        from sandredu.common import cgroups

        found = [base.binary_problem("Cloud Hypervisor", self.ch_bin, "[cloud_hypervisor] ch_bin"),
                 base.device_problem("/dev/kvm", "Cloud Hypervisor needs KVM (a host without it can run the qemu "
                                     "engine)")]
        if self.cgroup_limits:
            cg = cgroups.v2_problem()
            found.append(cg and f"[cloud_hypervisor] cgroup_limits are on but {cg}")
        return [p for p in found if p]

    def capabilities(self) -> base.Capabilities:
        # Cloud Hypervisor itself can pass GPUs through and run SEV-SNP/TDX guests, but this engine configures
        # neither, and it has no snapshot() of a running VM, so no fork (issue #8)
        return base.Capabilities(guest=base.GuestKind.LINUX, snapshot_restore=True, fork=False, pause=True,
                                 network=True, guest_channel="vsock", gpu=False, confidential=False,
                                 # an elastic VM's vCPU cap is its own cgroup's cpu.max (docs/elastic.md)
                                 resize=bool(self.cgroup_limits))

    def host_fingerprint(self) -> str:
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
        raw = json.dumps({"cpu": info, "cloud-hypervisor": self.version()}, sort_keys=True)
        return f"ch{self.version()}-{hashlib.sha256(raw.encode()).hexdigest()[:12]}"

    # -- process --------------------------------------------------------------------------------------------
    def _cgroup_dir(self, vm_id: str) -> pathlib.Path:
        return pathlib.Path("/sys/fs/cgroup") / self.parent_cgroup / vm_id

    def _make_cgroup(self, vm_id: str, vcpus: int, memory_mb: int) -> pathlib.Path:
        cg = self._cgroup_dir(vm_id)
        try:
            cg.mkdir(exist_ok=True)
            (cg / "cpu.max").write_text(f"{vcpus * 100000} 100000")
            (cg / "memory.max").write_text(str((memory_mb + self.memory_overhead_mb) * 1024 * 1024))
        except OSError as e:
            # a bare "No such file or directory: .../cpu.max" said nothing about why (cgroup v1, or controllers that
            # were not delegated to sandredu-vmm, whose log says whether they were)
            raise base.EngineError(
                f"cgroup limits are on ([cloud_hypervisor] cgroup_limits) but VM {vm_id} cannot get its own cgroup "
                f"at {cg} ({e}): this needs cgroup v2 with the cpu and memory controllers delegated to "
                "sandredu-vmm, or turn the limits off") from e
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
                time.sleep(0.05)               # processes still leaving the cgroup

    def _spawn(self, workdir: pathlib.Path, netns: Optional[str] = None, vm_id: Optional[str] = None,
               vcpus: int = 0, memory_mb: int = 0, confine: bool = False) -> tuple[subprocess.Popen, pathlib.Path]:
        api = workdir / API_NAME
        if api.exists():
            api.unlink()
        cmd = [self.ch_bin, "--api-socket", f"path={api}"]
        if confine and self.run_as_uid is not None:
            kvm_gid = os.stat("/dev/kvm").st_gid
            cmd = ["setpriv", f"--reuid={self.run_as_uid}", f"--regid={self.run_as_gid}", f"--groups={kvm_gid}",
                   "--inh-caps=-all", "--bounding-set=-all", "--no-new-privs", "--"] + cmd
        if netns:
            cmd = ["ip", "netns", "exec", netns] + cmd
        if confine and self.cgroup_limits and vm_id and vcpus and memory_mb:
            cg = self._make_cgroup(vm_id, vcpus, memory_mb)
            # the child enters its cgroup before exec, so nothing it allocates is charged elsewhere
            cmd = ["sh", "-c", 'echo $$ > "$0" && exec "$@"', str(cg / "cgroup.procs")] + cmd
        # opened only around Popen, and closed whatever happens (the child keeps its own descriptor)
        with open(workdir / "cloud-hypervisor.log", "ab") as log:
            proc = subprocess.Popen(cmd, cwd=str(workdir), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True, close_fds=True)
        return proc, api

    def _wait_api(self, proc: subprocess.Popen, api: pathlib.Path) -> UnixHTTPClient:
        deadline = _now() + self.api_timeout
        client = UnixHTTPClient(str(api), timeout=self.api_timeout)
        while _now() < deadline:
            if proc.poll() is not None:
                raise base.EngineError(f"cloud-hypervisor exited with {proc.returncode} before its API came up")
            if api.exists():
                try:
                    client.get("/api/v1/vmm.ping")
                    return client
                except (OSError, APIError):
                    pass
            time.sleep(0.0005)
        raise base.EngineError("cloud-hypervisor API did not come up")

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

    # -- template snapshot ----------------------------------------------------------------------------------
    def build_snapshot(self, template: base.TemplateArtifacts, directory: pathlib.Path,
                       warmup: Optional[Callable[[GuestClient], None]] = None) -> base.Snapshot:
        directory.mkdir(parents=True, exist_ok=True)
        directory = directory.resolve()
        assert template.kernel and template.rootfs and template.scratch
        _link_or_copy(template.rootfs, directory / ROOTFS_NAME)
        _sparse_copy(template.scratch, directory / SCRATCH_NAME)
        # the kernel inside the build directory, so the VMM needs nothing outside it (Landlock, unprivileged uid)
        _link_or_copy(template.kernel, directory / KERNEL_NAME)
        unprivileged = self.run_as_uid is not None and os.geteuid() == 0
        if unprivileged:
            # The build boots a member-supplied image like any clone: as the VM uid without capabilities (issue
            # #4). It may write only the build directory, its scratch disk and the snapshot it takes; rootfs and
            # kernel stay root-owned and only readable. No cgroup limits here: builds run in the agent, whose cgroup
            # is not delegated (the vmm's is).
            (directory / SNAP_DIR).mkdir(exist_ok=True)
            for p in (directory, directory / SNAP_DIR, directory / SCRATCH_NAME):
                os.chown(p, self.run_as_uid, self.run_as_gid)
            for p in (directory / ROOTFS_NAME, directory / KERNEL_NAME):
                self._share_read_only(p)
        timings: dict[str, float] = {}
        # an elastic template (docs/elastic.md) boots every vCPU of its range, those above its count offline
        # (maxcpus=), and its floor as boot memory with the rest of its range as a virtio-mem region; its own size is
        # plugged before the warm-up and the snapshot, so every VM restored from it starts at that size. Cloud
        # Hypervisor's own vCPU hotplug is not used: the cgroup cap holds the count on every engine, and the guest's
        # CPUs online follow it the same way everywhere (measured, RUNLOG 2026-11-14)
        el = template.extra.get("elastic")
        region = base.elastic_region_mib(el) if el else 0
        boot_vcpus = el["max_vcpus"] if el else template.vcpus
        t0 = _now()
        proc, api_path = self._spawn(directory, netns=template.extra.get("netns"), confine=unprivileged)
        try:
            api = self._wait_api(proc, api_path)
            cfg: dict[str, Any] = {
                "cpus": {"boot_vcpus": boot_vcpus, "max_vcpus": boot_vcpus},
                "memory": {"size": (el["min_memory_mb"] if el else template.memory_mb) * base.MIB},
                "payload": {"kernel": str(directory / KERNEL_NAME), "cmdline": template.boot_args},
                # image_type is required by v54 ("Image type required for disk", measured)
                "disks": [{"path": str(directory / ROOTFS_NAME), "readonly": True, "image_type": "Raw"},
                          {"path": str(directory / SCRATCH_NAME), "image_type": "Raw"}],
                "vsock": {"cid": GUEST_CID, "socket": str(directory / VSOCK_NAME)},
                "rng": {"src": "/dev/urandom"},
                "serial": {"mode": "File", "file": str(directory / "serial.log")},
                "console": {"mode": "Off"},
            }
            if el:
                cfg["payload"]["cmdline"] += f" maxcpus={template.vcpus}"
            if region:                         # none when the range's memory is fixed (its top is its floor)
                cfg["memory"].update(hotplug_method="VirtioMem", hotplug_size=region * base.MIB)
                cfg["payload"]["cmdline"] += " memhp_default_state=online_movable"
            if self.landlock:
                # the config's own paths are added by CH; the directory covers the snapshot it writes here, and
                # after a restore (paths rewritten) the clone's directory
                cfg["landlock_enable"] = True
                cfg["landlock_rules"] = self._landlock_rules(directory, template.network)
            if template.network:
                n = GUEST_NET
                cfg["payload"]["cmdline"] += f" ip={n['guest_ip']}::{n['gateway']}:{n['netmask']}::eth0:off"
                # each clone runs in its own namespace with its own tap0, so the restored config needs no change
                cfg["net"] = [{"tap": n["tap"], "mac": n["guest_mac"]}]
            api.put("/api/v1/vm.create", cfg)
            api.put("/api/v1/vm.boot")
            timings["start_api_s"] = _now() - t0
            guest = GuestClient(str(directory / VSOCK_NAME), timeout=self.boot_timeout)
            guest.connect(deadline_s=self.boot_timeout)
            timings["boot_to_guest_s"] = _now() - t0
            pong = guest.ping()
            if el:
                want = template.memory_mb
                if want > el["min_memory_mb"] and self._plug(api, want, self.boot_timeout) != want:
                    raise base.EngineError(f"the guest plugged less than {want} MiB of memory in "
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
            api.put("/api/v1/vm.pause")
            t1 = _now()
            (directory / SNAP_DIR).mkdir(exist_ok=True)
            api.put("/api/v1/vm.snapshot", {"destination_url": f"file://{directory / SNAP_DIR}"})
            timings["snapshot_create_s"] = _now() - t1
            # clones hardlink these files; an unprivileged VMM must be able to read them (never write them)
            for p in [directory / ROOTFS_NAME, directory / SCRATCH_NAME, *(directory / SNAP_DIR).iterdir()]:
                self._share_read_only(p, single_link=p.name != ROOTFS_NAME)
        finally:
            self._kill(proc)
            for name in (API_NAME, VSOCK_NAME):
                p = directory / name
                if p.exists():
                    p.unlink()
            if unprivileged:
                # back to root: no VMM (all run as the same uid) may change what later clones start from; that
                # includes what the build VMM left behind (measured: its empty ch.sock.lock and serial.log). The VMM
                # could write here, so nothing is followed: a link in place of a directory or file fails the build
                for p in (directory, directory / SNAP_DIR):
                    if os.path.lexists(p):
                        base.own_dir(p, 0, self.run_as_gid, 0o750)
                for p in directory.iterdir():
                    st = p.lstat()
                    if st.st_uid != self.run_as_uid:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        base.own_file(p, 0, self.run_as_gid, 0o640)
                    elif not stat.S_ISDIR(st.st_mode):
                        p.unlink()                        # a link, socket or fifo the VMM left: not followed
        if region:
            t2 = _now()
            # no more than the VM's memory: what Cloud Hypervisor writes is its saved ranges, boot memory and what is
            # plugged (review of c1c15a8: a hostile build VMM's huge sparse file would have kept root busy for hours)
            self._sparse_rewrite(directory / SNAP_DIR / MEMORY_NAME, (el["min_memory_mb"] + region) * base.MIB)
            timings["sparse_s"] = _now() - t2
        snap = base.Snapshot(
            id=f"{template.name}@{self.host_fingerprint()}", engine=self.name, directory=directory,
            files={"snapdir": SNAP_DIR, "rootfs": ROOTFS_NAME, "scratch": SCRATCH_NAME},
            host_fingerprint=self.host_fingerprint(), vcpus=template.vcpus, memory_mb=template.memory_mb,
            network=template.network,
            meta={"template": template.name, "guest": pong, "timings": timings, "built_in": str(directory),
                  "cloud-hypervisor": self.version(), "built_at": time.time(),
                  "elastic": {**el, "region_mib": region} if el else None})
        (directory / "snapshot.json").write_text(json.dumps(
            {"id": snap.id, "engine": snap.engine, "files": snap.files, "host_fingerprint": snap.host_fingerprint,
             "vcpus": snap.vcpus, "memory_mb": snap.memory_mb, "network": snap.network, "meta": snap.meta},
            indent=2, default=str))
        return snap

    load_snapshot = staticmethod(base.load_snapshot)

    # -- clones ---------------------------------------------------------------------------------------------
    def prepare_workdir(self, snapshot: base.Snapshot, spec: base.VMSpec) -> pathlib.Path:
        wd = spec.workdir.resolve() if spec.workdir.exists() else spec.workdir
        wd.mkdir(parents=True, exist_ok=True)
        wd = wd.resolve()
        _link_or_copy(snapshot.path("rootfs"), wd / ROOTFS_NAME)
        _sparse_copy(snapshot.path("scratch"), wd / SCRATCH_NAME)
        src = snapshot.path("snapdir")
        rd = wd / "restore"
        rd.mkdir(exist_ok=True)
        for name in os.listdir(src):
            if name != "config.json":
                _link_or_copy(src / name, rd / name)
        cfg = json.loads((src / "config.json").read_text())
        built_in = snapshot.meta.get("built_in") or str(snapshot.directory)
        cfg = _rewrite_paths(cfg, built_in, str(wd))
        # the engine's current setting wins over the one the snapshot was built with
        cfg["landlock_enable"] = bool(self.landlock)
        cfg["landlock_rules"] = self._landlock_rules(wd, bool(cfg.get("net"))) if self.landlock else None
        (rd / "config.json").write_text(json.dumps(cfg))
        if self.run_as_uid is not None:
            # the clone's own files belong to the VM uid; the files shared with the snapshot (rootfs, state,
            # memory) stay root-owned and only readable, so no VMM can change what later clones start from
            for p in (wd, rd, wd / SCRATCH_NAME, rd / "config.json"):
                os.chown(p, self.run_as_uid, self.run_as_gid)
            for p in (wd / ROOTFS_NAME, *(q for q in rd.iterdir() if q.name != "config.json")):
                self._share_read_only(p)
        return rd

    @staticmethod
    def _landlock_rules(directory: pathlib.Path, network: bool) -> list[dict[str, str]]:
        """Landlock rules beyond the paths CH adds from the VM config itself.

        CH v54 adds no rule for net devices (no ApplyLandlock for NetConfig in
        cloud-hypervisor@v54.0:vmm/src/vm_config.rs), and with vm.create the ruleset is in force before vm.boot opens
        the TAP: opening it reads /sys/class/net/<tap>/tun_flags (net_util/src/open_tap.rs:43-48), which resolves
        below /sys/devices/virtual/net, then opens /dev/net/tun. Without these two rules a confined boot fails with
        "Failed to read the TAP flags from sysfs: Permission denied" (measured, RUNLOG 2026-11-07 05:38). Restores
        worked without them because CH applies the ruleset after restoring the devices
        (cloud-hypervisor@v54.0:vmm/src/lib.rs:2135-2152); they are added there too, so a restore does not depend on
        that order.
        """
        rules = [{"path": str(directory), "access": "rw"}]
        if network:
            rules += [{"path": "/dev/net/tun", "access": "rw"}, {"path": "/sys/devices/virtual/net", "access": "r"}]
        return rules

    def resize_disk(self, handle: base.VMHandle, name: str, size_bytes: int) -> None:
        """Grow the scratch disk with vm.resize-disk (cloud-hypervisor@v54.0:vmm/src/api/openapi/
        cloud-hypervisor.yaml:205-224, VmResizeDisk {id, desired_size}); the file is grown first."""
        if name != "scratch":
            raise ValueError("only the scratch disk grows")
        base.grow_file(pathlib.Path(handle.workdir) / SCRATCH_NAME, size_bytes)   # the VMM can write that directory
        api = self._api(handle)
        disks = (api.get("/api/v1/vm.info") or {}).get("config", {}).get("disks") or []
        disk_id = next((d.get("id") for d in disks if str(d.get("path", "")).endswith("/" + SCRATCH_NAME)), None)
        if not disk_id:
            raise base.EngineError(f"no scratch disk in the VM's config: {[d.get('path') for d in disks]}")
        api.put("/api/v1/vm.resize-disk", {"id": disk_id, "desired_size": size_bytes})

    def _share_read_only(self, p: pathlib.Path, single_link: bool = False) -> None:
        """root-owned, read-only for the VM group (0640) when the VMM runs unprivileged, else 0644. Never through a
        link: a file the VMM could replace must be the file itself (base.own_file)."""
        if self.run_as_gid is not None and os.geteuid() == 0:
            base.own_file(p, 0, self.run_as_gid, 0o640, single_link=single_link)
        else:
            fd = base.open_regular(p, single_link=single_link)
            try:
                if os.fstat(fd).st_mode & 0o444 != 0o444:
                    os.fchmod(fd, 0o644)
            finally:
                os.close(fd)

    def restore(self, snapshot: base.Snapshot, spec: base.VMSpec, resume: bool = True,
                prepared: bool = False) -> base.VMHandle:
        timings: dict[str, float] = {}
        t0 = _now()
        rd = self.prepare_workdir(snapshot, spec)
        wd = rd.parent
        timings["prepare_s"] = _now() - t0
        t1 = _now()
        proc, api_path = self._spawn(wd, netns=spec.netns, vm_id=spec.sandbox_id, vcpus=snapshot.vcpus,
                                     memory_mb=snapshot.memory_mb, confine=True)
        try:
            api = self._wait_api(proc, api_path)
        except Exception:
            self._kill(proc)
            self._remove_cgroup(spec.sandbox_id)
            raise
        timings["spawn_api_s"] = _now() - t1
        t2 = _now()
        body: dict[str, Any] = {"source_url": f"file://{rd}", "resume": resume}
        if self.memory_restore_mode:
            body["memory_restore_mode"] = self.memory_restore_mode
        try:
            api.put("/api/v1/vm.restore", body)
        except Exception:
            self._kill(proc)
            self._remove_cgroup(spec.sandbox_id)
            raise
        timings["snapshot_load_s"] = _now() - t2
        h = base.VMHandle(engine=self.name, sandbox_id=spec.sandbox_id, workdir=wd, pid=proc.pid,
                          api_socket=api_path, guest_socket=wd / VSOCK_NAME,
                          state="running" if resume else "paused",
                          meta={"snapshot": snapshot.id, "timings": timings, "vm_id": spec.sandbox_id,
                                "confined": {"landlock": self.landlock, "cgroup": self.cgroup_limits,
                                             "uid": self.run_as_uid},
                                # its elastic range and the size it has now (docs/elastic.md)
                                "elastic": snapshot.meta.get("elastic"),
                                "size": {"vcpus": snapshot.vcpus, "memory_mb": snapshot.memory_mb}})
        h.meta["_proc"] = proc
        return h

    def _api(self, handle: base.VMHandle) -> UnixHTTPClient:
        assert handle.api_socket is not None
        return UnixHTTPClient(str(handle.api_socket), timeout=self.api_timeout)

    # -- elastic sandboxes (docs/elastic.md) ------------------------------------------------------------------------
    def _sparse_rewrite(self, path: pathlib.Path, max_bytes: int) -> None:
        """The snapshot's memory file again with its zero pages as holes: the same content (a hole reads as zeros).
        Resizable RAM makes Cloud Hypervisor restore by an eager copy instead of copy-on-write
        (cloud-hypervisor@v54.0:docs/snapshot_restore.md:162-169), and that copy reads only the file's data extents
        (vmm/src/memory_manager.rs `fill_saved_regions`, with `next_data_extent` of vmm/src/sparse.rs:24): measured in
        the test VM, 513 MiB private
        per VM and 116 to 924 ms per restore with the file as written, 73 MiB and 30 to 34 ms with it sparse (RUNLOG
        2026-11-14). Runs after the build VMM is gone and the directory is root's again; the file is opened without
        following links (the VMM could write that directory), and the copy replaces it with root's ownership and mode
        as for the other snapshot files."""
        src = base.open_regular(path)
        tmp = path.with_name(path.name + ".sparse")
        try:
            size = os.fstat(src).st_size           # read once: the check and the copy see the same size (second review)
            if size > max_bytes:
                raise base.EngineError(f"{path} is larger than the VM's memory ({size} bytes, at most {max_bytes}): "
                                       "refusing it")
            if os.path.lexists(tmp):
                os.unlink(tmp)                         # left by a build that died here
            dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                zero = bytes(SPARSE_CHUNK)
                off = 0
                while off < size:
                    chunk = os.pread(src, SPARSE_CHUNK, off)
                    if not chunk:
                        break
                    if chunk != zero[:len(chunk)]:
                        mv, n = memoryview(chunk), len(chunk)

                        def is_zero(k: int) -> bool:
                            return mv[k:k + SPARSE_PAGE] == zero[:min(SPARSE_PAGE, n - k)]

                        i = 0
                        while i < n:                    # runs of pages that are not all zeros, each written once
                            if is_zero(i):
                                i += SPARSE_PAGE
                                continue
                            j = i + SPARSE_PAGE
                            while j < n and not is_zero(j):
                                j += SPARSE_PAGE
                            run, pos = mv[i:j], off + i
                            while run:
                                w = os.pwrite(dst, run, pos)
                                run, pos = run[w:], pos + w
                            i = j
                    off += len(chunk)
                os.ftruncate(dst, size)
                os.fsync(dst)
            finally:
                os.close(dst)
            os.replace(tmp, path)
        finally:
            os.close(src)
        self._share_read_only(path, single_link=True)

    @staticmethod
    def _memory_now(api: UnixHTTPClient, info: Optional[dict[str, Any]] = None) -> int:
        """The guest's memory as the VMM has it, in MiB: boot memory plus what virtio-mem has plugged
        (cloud-hypervisor@v54.0:vmm/src/lib.rs:2868-2874, memory_actual_size)."""
        info = api.get("/api/v1/vm.info") if info is None else info
        return int((info or {}).get("memory_actual_size") or 0) // base.MIB

    @staticmethod
    def _ask(api: UnixHTTPClient, total_mib: int, info: Optional[dict[str, Any]] = None) -> None:
        """vm.resize desired_ram to `total_mib`, unless that is the request already: Cloud Hypervisor refuses a request
        equal to the last one ("new size ... and requested_size are identical",
        cloud-hypervisor@v54.0:virtio-devices/src/mem.rs:223-227; review of c1c15a8: the read-back after a failure
        sent exactly that, and was refused). The last request is in the VM's config: its boot memory plus
        `hotplugged_size` (vmm/src/vm.rs:2130-2138)."""
        info = api.get("/api/v1/vm.info") if info is None else info
        mem = ((info or {}).get("config") or {}).get("memory") or {}
        if (int(mem.get("size") or 0) + int(mem.get("hotplugged_size") or 0)) // base.MIB != total_mib:
            api.put("/api/v1/vm.resize", {"desired_ram": total_mib * base.MIB})

    def _plug(self, api: UnixHTTPClient, total_mib: int, timeout: float) -> int:
        """Ask for `total_mib` of guest memory in all (vm.resize desired_ram; virtio-mem plugs or unplugs the part
        above the boot memory) and wait until the guest has it; on timeout set the request back to what it reached
        (so it stops trying) and return that."""
        self._ask(api, total_mib)
        deadline = _now() + timeout
        while True:
            info = api.get("/api/v1/vm.info")
            got = self._memory_now(api, info)
            if got == total_mib or _now() >= deadline:
                break
            time.sleep(0.05)
        if got != total_mib:
            self._ask(api, got, info)
        return got

    def _cgroup(self, handle: base.VMHandle) -> Optional[pathlib.Path]:
        """The VM's own cgroup (<parent>/<vm id>), where its CPU and memory caps are; None without."""
        if not (self.cgroup_limits and (handle.meta.get("confined") or {}).get("cgroup") and handle.meta.get("vm_id")):
            return None
        return self._cgroup_dir(handle.meta["vm_id"])

    def resize(self, handle: base.VMHandle, vcpus: int, memory_mb: int, timeout: float = 30.0) -> dict[str, Any]:
        def plugged() -> int:
            api = self._api(handle)
            info = api.get("/api/v1/vm.info")
            got = self._memory_now(api, info)
            self._ask(api, got, info)
            return got

        return base.resize_vm(handle, vcpus, memory_mb, timeout, self._cgroup(handle),
                              lambda mb: (mb + self.memory_overhead_mb) * base.MIB,
                              lambda total_mib, wait: self._plug(self._api(handle), total_mib, wait), plugged)

    def pause(self, handle: base.VMHandle) -> None:
        self._api(handle).put("/api/v1/vm.pause")
        handle.state = "paused"

    def resume(self, handle: base.VMHandle) -> None:
        self._api(handle).put("/api/v1/vm.resume")
        handle.state = "running"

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

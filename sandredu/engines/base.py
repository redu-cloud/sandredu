"""The engine plugin interface.

An engine turns a template into restorable state, and that state into running sandboxes. Everything above the
engine (API, scheduler, the decision seam, Placement, OVN, the per-sandbox owner process and its event log) is the
same for every engine. Engines are loaded with stevedore from the ``sandredu.engines`` namespace.

The interface is shaped by the critical path (docs/decisions.md P1): ``restore`` and ``pause`` happen before an
agent asks; a claim is ``resume`` plus one guest round trip. Engines that cannot snapshot still fit: they report
``snapshot_restore=False`` and the agent keeps their warm set as booted, paused VMs instead.

Checked against three engines (docs/engines.md): Firecracker (implemented), Cloud Hypervisor (REST API with
vm.snapshot / vm.restore / vm.pause / vm.resume, hybrid vsock), and a kernelless engine in the Hyperlight style
(no Linux guest: ``linux_guest=False``, exec becomes a function call).
"""

from __future__ import annotations

import abc
import dataclasses
import enum
import errno
import fcntl
import logging
import os
import pathlib
import stat
import time
from typing import Any, Callable, Optional

LOG = logging.getLogger(__name__)


class GuestKind(str, enum.Enum):
    LINUX = "linux"            # a Linux guest with sandredu-guest; exec runs POSIX processes
    UNIKERNEL = "unikernel"    # one application image; exec maps to the image's entry point
    FUNCTION = "function"      # kernelless (Hyperlight style); exec maps to a guest function call


@dataclasses.dataclass(frozen=True)
class Capabilities:
    """What an engine can do. The API checks template sizes against max_vcpus and max_memory_mb; the other fields
    describe the engine (fork is refused for every engine until it works end to end)."""

    guest: GuestKind = GuestKind.LINUX
    snapshot_restore: bool = False   # can create a VM from a memory snapshot
    fork: bool = False               # can snapshot a running sandbox and restore copies of it
    pause: bool = False
    network: bool = False            # TAP-backed virtio-net
    guest_channel: str = "vsock"     # how the host reaches the guest agent: vsock | none | function-call
    gpu: bool = False
    confidential: bool = False       # AMD SEV-SNP / Intel TDX guests
    max_vcpus: int = 32
    max_memory_mb: int = 32768
    volumes: int = 0                 # Cinder volumes one sandbox can have attached (docs/volumes.md); 0: none
    resize: bool = False             # vCPUs and memory of a running VM within its template's range (docs/elastic.md)

    def as_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["guest"] = self.guest.value
        return d


@dataclasses.dataclass
class TemplateArtifacts:
    """Local files of a template (resolved from Glance and cached on local disk by the agent)."""

    name: str
    kernel: Optional[pathlib.Path]
    rootfs: Optional[pathlib.Path]
    scratch: Optional[pathlib.Path]       # pre-formatted writable disk; each clone gets a copy
    boot_args: str
    vcpus: int = 1
    memory_mb: int = 512
    network: bool = True                  # attach a NIC at template boot (cannot be hot-added later)
    extra: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class Snapshot:
    """A restorable state: a template's golden snapshot, or a fork of a running sandbox."""

    id: str
    engine: str
    directory: pathlib.Path               # holds the state files and the disks exactly as at snapshot time
    files: dict[str, str]                 # role -> file name inside `directory` (vmstate, memory, disks)
    host_fingerprint: str                 # only hosts with the same fingerprint may restore it
    vcpus: int
    memory_mb: int
    network: bool
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)

    def path(self, role: str) -> pathlib.Path:
        return self.directory / self.files[role]


@dataclasses.dataclass
class VMSpec:
    """Per-sandbox runtime inputs for restore."""

    sandbox_id: str
    workdir: pathlib.Path                 # private directory of this VM (the jail root when the jailer is used)
    netns: Optional[str] = None           # network namespace holding the TAP (docs/network.md)
    tap_name: Optional[str] = None
    cgroup: Optional[str] = None          # cgroup v2 path for this VM's processes
    # the sandbox's bandwidth cap (docs/net-rate.md), Mbit/s each way on its NIC, set before its VM runs; None: none
    net_rate_mbit: Optional[int] = None


@dataclasses.dataclass
class VMHandle:
    """Engine-owned runtime state of one VM. Serializable so a restarted shim can re-attach."""

    engine: str
    sandbox_id: str
    workdir: pathlib.Path
    pid: Optional[int] = None
    api_socket: Optional[pathlib.Path] = None
    guest_socket: Optional[pathlib.Path] = None   # hybrid vsock UDS (host side of the guest channel)
    state: str = "unknown"                         # booting | running | paused | stopped
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        # meta keys starting with "_" hold live objects (the VMM's Popen): not serialisable, not state
        meta = {k: v for k, v in self.meta.items() if not k.startswith("_")}
        d = dataclasses.asdict(dataclasses.replace(self, meta=meta))
        for k in ("workdir", "api_socket", "guest_socket"):
            if d[k] is not None:
                d[k] = str(d[k])
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "VMHandle":
        d = dict(d)
        for k in ("workdir", "api_socket", "guest_socket"):
            if d.get(k) is not None:
                d[k] = pathlib.Path(d[k])
        return cls(**d)


def load_snapshot(directory: pathlib.Path) -> Snapshot:
    """Read `snapshot.json` written by an engine's build_snapshot()."""
    import json

    directory = pathlib.Path(directory)
    d = json.loads((directory / "snapshot.json").read_text())
    return Snapshot(id=d["id"], engine=d["engine"], directory=directory, files=d["files"],
                    host_fingerprint=d["host_fingerprint"], vcpus=d["vcpus"], memory_mb=d["memory_mb"],
                    network=d["network"], meta=d.get("meta", {}))


class EngineError(Exception):
    pass


# A VMM boots a member's image, so the files and directories it can write must be handled as if it were hostile:
# root once chowned, chmodded and truncated them by path, following any link the VMM had put in their place
# (security review, finding 9). These open without following links and act on the descriptor.

def open_regular(path: os.PathLike | str, flags: int = os.O_RDONLY, single_link: bool = True) -> int:
    """A descriptor for a regular file at `path`, never through a symlink. single_link also refuses a file with other
    hard links (one the VMM made to a file it can reach); files root linked on purpose (rootfs, kernel) pass False."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (single_link and st.st_nlink != 1):
            raise EngineError(f"{path}: not a regular file{' with one link' if single_link else ''}; refusing it")
    except BaseException:
        os.close(fd)
        raise
    return fd


def own_file(path: os.PathLike | str, uid: Optional[int], gid: Optional[int], mode: int,
             single_link: bool = True) -> None:
    """chown (when uid is given) and chmod a regular file without following links."""
    fd = open_regular(path, single_link=single_link)
    try:
        if uid is not None:
            os.fchown(fd, uid, -1 if gid is None else gid)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def own_dir(path: os.PathLike | str, uid: Optional[int], gid: Optional[int], mode: int) -> None:
    """chown (when uid is given) and chmod a directory without following links."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if uid is not None:
            os.fchown(fd, uid, -1 if gid is None else gid)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def grow_file(path: os.PathLike | str, size_bytes: int) -> None:
    """Extend a regular file to size_bytes (never shrink it) without following links."""
    fd = open_regular(path, os.O_WRONLY)
    try:
        if os.fstat(fd).st_size < size_bytes:
            os.ftruncate(fd, size_bytes)
    finally:
        os.close(fd)


# ioctl(dst, FICLONE, src): dst becomes a copy of src that shares its blocks on disk, and either file's later writes go to
# blocks of its own (linux v6.8:include/uapi/linux/fs.h, FICLONE = _IOW(0x94, 9, int); ioctl_ficlonerange(2)). XFS made
# with reflink (mkfs.xfs' default) and btrfs do it; ext4 does not.
FICLONE = 0x40049409
# what the kernel answers when it cannot share these two files' blocks at all: a full copy does the work
_CANNOT_SHARE = (errno.EOPNOTSUPP, errno.ENOTTY, errno.EXDEV, errno.EINVAL, errno.ENOSYS)


def share_blocks(src_fd: int, dst: os.PathLike | str) -> bool:
    """`dst`, a new file, as a copy of the open file `src_fd` that shares its blocks on disk: nothing is read or written
    but the filesystem's own records, whatever the file's size, and what either file's user writes later is that file's
    alone. False, with nothing at `dst`, when the filesystem cannot: the caller copies the bytes. (Nothing, not an empty
    file: ext4 writes a file that was emptied and filled again to the disk as it is closed, auto_da_alloc, so the copy
    would wait for the disk, a snapshot's while its VM is paused. Review of 8bb4c5a.)

    A file already at `dst` is replaced, never written into: it can be a hard link to a file others use (a template's
    root filesystem in a sandbox's directory, left by a start that failed), which emptying it would destroy for all of
    them. One that is the source itself is refused, as cp refuses it."""
    src = os.fstat(src_fd)
    flags, mode = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, stat.S_IMODE(src.st_mode) & 0o777
    try:
        out = os.open(dst, flags, mode)
    except FileExistsError:
        there = os.stat(dst, follow_symlinks=False)
        if (there.st_dev, there.st_ino) == (src.st_dev, src.st_ino):
            raise EngineError(f"{dst} is the file it would be a copy of; refusing to copy it onto itself")
        os.unlink(dst)
        out = os.open(dst, flags, mode)
    try:
        fcntl.ioctl(out, FICLONE, src_fd)
        if os.fstat(out).st_size == src.st_size:         # FICLONE has no length to answer: a short one is not trusted
            return True
        LOG.warning("%s: only a part of its source was shared; copying all of it", dst)
    except OSError as e:
        if e.errno not in _CANNOT_SHARE:
            LOG.warning("%s could not share its source's blocks (%s); copying them", dst, e)
    finally:
        os.close(out)
    os.unlink(dst)
    return False


def shares_blocks(directory: os.PathLike | str) -> Optional[bool]:
    """Whether copies inside `directory` share their blocks, tried with two small files there; None when that could not
    be tried. On a host where they do not, every sandbox made from a snapshot copies its whole disk (docs/admin/shared-disks.md)."""
    a, b = (pathlib.Path(directory) / f".shares-blocks-{os.getpid()}-{n}" for n in "ab")
    try:
        try:
            a.write_bytes(b"\1" * 4096)
            fd = os.open(a, os.O_RDONLY | os.O_CLOEXEC)
            try:
                return share_blocks(fd, b)
            finally:
                os.close(fd)
        finally:
            for p in (a, b):
                p.unlink(missing_ok=True)
    except OSError as e:
        LOG.warning("whether copies in %s share their blocks could not be tried: %s", directory, e)
        return None


_HOLE = 4096                    # cp's own unit: a block of zeros of this size is left out (coreutils' sparse_copy)
_PUNCH_HOLE_KEEP_SIZE = 0x03    # linux/falloc.h: FALLOC_FL_KEEP_SIZE | FALLOC_FL_PUNCH_HOLE


def dig_holes(path: os.PathLike | str) -> None:
    """The file's blocks of zeros given back to the filesystem (they read as zeros all the same), as `cp
    --sparse=always` leaves them out of the copy it writes. A copy that shares blocks has every block its source has,
    zeros too, so a snapshot's size on disk, which its owner may pay for, would be larger than a full copy's. Reads
    the file; a failure leaves it readable as it is, and larger. (`fallocate --dig-holes` does not do: util-linux 2.39.3
    left 2,856 of 4,000 scattered blocks of zeros in a copy on XFS, measured.)"""
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    libc.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]
    zeros = bytes(_HOLE)

    def give_back(start: int, end: int) -> None:
        if libc.fallocate(fd, _PUNCH_HOLE_KEEP_SIZE, start, end - start) != 0:
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))

    fd = -1
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        size, end = os.fstat(fd).st_size, 0
        while end < size:
            try:
                at = os.lseek(fd, end, os.SEEK_DATA)
            except OSError as e:
                if e.errno == errno.ENXIO:       # only a hole is left
                    break
                raise
            end = os.lseek(fd, at, os.SEEK_HOLE)
            first = None                         # where the blocks of zeros before `at` began
            while at < end:
                chunk = os.pread(fd, min(1 << 20, end - at), at)
                if not chunk:
                    break
                for i in range(0, len(chunk), _HOLE):
                    if chunk[i:i + _HOLE] == zeros:
                        first = at + i if first is None else first
                    elif first is not None:
                        give_back(first, at + i)
                        first = None
                at += len(chunk)
            if first is not None:
                give_back(first, at)
    except OSError as e:
        LOG.warning("%s: its blocks of zeros could not be given back, so its size on disk counts them: %s", path, e)
    finally:
        if fd >= 0:
            os.close(fd)


class Unsupported(EngineError):
    pass


NET_RATE_MBIT_MAX = 10000      # a sandbox's bandwidth cap: 1 to this many Mbit/s (docs/net-rate.md)


def net_rate_mbit(value: Any, what: str = "net_rate_mbit") -> Optional[int]:
    """A sandbox's bandwidth cap as a create gives it (docs/net-rate.md): None (no cap), or a whole number of Mbit/s
    (1 Mbit = 1,000,000 bits) from 1 to NET_RATE_MBIT_MAX, the same each way. ValueError names `what` otherwise."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= NET_RATE_MBIT_MAX:
        raise ValueError(f"{what} must be a whole number of Mbit/s from 1 to {NET_RATE_MBIT_MAX}, or null for no cap")
    return value


class DiskStranded(EngineError):
    """A suspend failed after the engine moved the VM's disk out of its directory, and could not move it back: the
    directory the suspend wrote to holds the VM's only copy of that disk and must be kept (decision D14, item 4)."""


# Elastic sandboxes (docs/elastic.md). Memory moves in virtio-mem blocks, and Firecracker's hotpluggable region is whole
# slots (firecracker@29d66eb:docs/memory-hotplug.md: block 2 MiB and slot 128 MiB by default)
MEM_BLOCK_MIB = 2
MEM_SLOT_MIB = 128


ELASTIC_KEYS = ("max_vcpus", "min_memory_mb", "max_memory_mb")
MIB = 1024 * 1024


def elastic_region_mib(el: dict[str, int]) -> int:
    """The virtio-mem region an elastic range needs above its floor: the range in whole slots (Firecracker's region is
    whole slots; Cloud Hypervisor aligns its virtio-mem region to 128 MiB, cloud-hypervisor@v54.0:
    virtio-devices/src/mem.rs:53)."""
    return -(-(int(el["max_memory_mb"]) - int(el["min_memory_mb"])) // MEM_SLOT_MIB) * MEM_SLOT_MIB


# A VM's top memory is at most this many times its boot memory (the floor of its range). Everything above the boot
# memory is hot-plugged movable memory, which the guest kernel cannot use for its own allocations, and the memory map
# of what is plugged (64 B per 4 KiB) comes out of the boot memory too: virtio-mem adds its memory without
# MHP_MEMMAP_ON_MEMORY (linux@v6.18.56:drivers/virtio/virtio_mem.c:656-657, mm/memory_hotplug.c:1566), so
# memory_hotplug.memmap_on_memory does not move it (measured, docs/elastic.md). 4 keeps movable to kernel memory at
# 3:1, the kernel guide's "3:1 or even 4:1" (linux@v6.18.56:Documentation/admin-guide/mm/memory-hotplug.rst:579-580).
TOP_PER_BOOT = 4


def elastic_setting(extra: Optional[dict[str, Any]]) -> Optional[dict[str, int]]:
    """A template's `extra.elastic` on its own (docs/elastic.md): the operator's limits for its sandboxes, `max_vcpus`
    (1 to 64), `min_memory_mb` (the floor, at least 128) and `max_memory_mb` (the top, at most 262144, the floor plus
    whole blocks). All three are needed (review of e30ca54: keys left out took the size checked against, so the API
    and a VM created at another size had different ranges). Each sandbox's own range comes from it and the size the
    sandbox is created at (sandbox_range). None when it sets none; ValueError, saying why, for one that is wrong."""
    el = (extra or {}).get("elastic")
    if el is None:
        return None
    if not isinstance(el, dict):
        raise ValueError("extra.elastic must be an object")
    unknown = set(el) - set(ELASTIC_KEYS)
    if unknown:
        raise ValueError(f"extra.elastic does not know {sorted(unknown)}")
    missing = [k for k in ELASTIC_KEYS if k not in el]
    if missing:
        raise ValueError(f"extra.elastic needs all of {', '.join(ELASTIC_KEYS)} (missing {', '.join(missing)})")
    try:
        out = {k: int(el[k]) for k in ELASTIC_KEYS}
    except (TypeError, ValueError):
        raise ValueError("extra.elastic's values must be whole numbers")
    if not 1 <= out["max_vcpus"] <= 64:
        raise ValueError("extra.elastic.max_vcpus must be from 1 to 64")
    if not 128 <= out["min_memory_mb"] <= out["max_memory_mb"] <= 262144:
        raise ValueError("extra.elastic needs 128 <= min_memory_mb <= max_memory_mb <= 262144")
    if (out["max_memory_mb"] - out["min_memory_mb"]) % MEM_BLOCK_MIB:
        raise ValueError(f"extra.elastic.max_memory_mb must be min_memory_mb plus whole {MEM_BLOCK_MIB} MiB blocks")
    return out


def sandbox_range(setting: dict[str, int], memory_mb: int) -> dict[str, int]:
    """The range of one sandbox created with memory_mb under a template's setting (21 Nov 2026): vCPUs 1 to the
    setting's max_vcpus, and memory up to min(the setting's top, TOP_PER_BOOT x memory_mb). Its floor, which is its
    VM's boot memory, is the lowest that top allows (a quarter of it, in whole blocks above the template's floor),
    never under the template's floor and never over memory_mb: a sandbox created at most at a quarter of the top
    boots with the memory it was created with and can only grow (512 MiB under a top of 8192: 512 to 2048; 2048:
    2048 to 8192), one created above it boots with a quarter of the top and can also shrink to it (4096: 2048 to
    8192). A template whose top is at most TOP_PER_BOOT times its floor gives every sandbox its whole range, as
    before. memory_mb must be inside the setting (elastic_range checks it)."""
    floor, top = setting["min_memory_mb"], min(setting["max_memory_mb"], TOP_PER_BOOT * memory_mb)
    low = -(-top // TOP_PER_BOOT)
    if low > floor:
        floor += -(-(low - floor) // MEM_BLOCK_MIB) * MEM_BLOCK_MIB
    top = floor + (top - floor) // MEM_BLOCK_MIB * MEM_BLOCK_MIB
    return {"max_vcpus": setting["max_vcpus"], "min_memory_mb": floor, "max_memory_mb": top}


def elastic_range(extra: Optional[dict[str, Any]], vcpus: int, memory_mb: int) -> Optional[dict[str, int]]:
    """The range a sandbox created at this size gets from its template's `extra.elastic` (elastic_setting, then
    sandbox_range): `max_vcpus`, `min_memory_mb` (its VM's boot memory, the floor) and `max_memory_mb`, the keys an
    engine builds the VM's range from (its snapshot holds it). The size must be inside the setting: at most max_vcpus
    vCPUs, memory from the template's floor to its top and whole blocks above the floor. None when the template sets
    no range; ValueError, saying why, for a setting that is wrong or a size outside it."""
    setting = elastic_setting(extra)
    if setting is None:
        return None
    if vcpus > setting["max_vcpus"]:
        raise ValueError(f"{vcpus} vCPUs is more than extra.elastic.max_vcpus ({setting['max_vcpus']})")
    if not setting["min_memory_mb"] <= memory_mb <= setting["max_memory_mb"]:
        raise ValueError(f"extra.elastic needs min_memory_mb ({setting['min_memory_mb']}) <= {memory_mb} (memory_mb) "
                         f"<= max_memory_mb ({setting['max_memory_mb']})")
    if (memory_mb - setting["min_memory_mb"]) % MEM_BLOCK_MIB:
        raise ValueError(f"memory_mb must be min_memory_mb plus whole {MEM_BLOCK_MIB} MiB blocks")
    # (a range that changes nothing at this size is still a range: second review, it was None here and a range at
    # another size, so the API and a VM created at another size disagreed on whether it was elastic)
    return sandbox_range(setting, memory_mb)


def public_range(el: Optional[dict[str, Any]]) -> Optional[dict[str, int]]:
    """An engine's record of a VM's range (a snapshot's or a handle's meta["elastic"], with region_mib) as the
    agent reports it: the three keys a range has, or None."""
    if not el:
        return None
    return {k: int(el[k]) for k in ELASTIC_KEYS}


def range_view(el: Optional[dict[str, Any]]) -> Optional[dict[str, int]]:
    """A VM's range as the API shows it in a sandbox's `resize` (docs/redu.md): the sizes a resize may ask, vCPUs
    from 1 and memory in MEM_BLOCK_MIB steps above min_memory_mb. None for a VM without one."""
    if not el:
        return None
    return {"min_vcpus": 1, "max_vcpus": int(el["max_vcpus"]), "min_memory_mb": int(el["min_memory_mb"]),
            "max_memory_mb": int(el["max_memory_mb"]), "memory_step_mb": MEM_BLOCK_MIB}


# The guest's part of a vCPU change: the vCPUs from $1 up go offline and those below it online (cpu0 has no switch).
# Run as root from an empty env (guest_cpus_argv), like the volume scripts; prints the CPUs online after.
GUEST_CPUS = r'''
want=$1
for c in /sys/devices/system/cpu/cpu[0-9]*; do
  [ -e "$c/online" ] || continue
  n=${c##*/cpu}
  if [ "$n" -lt "$want" ]; then v=1; else v=0; fi
  [ "$(cat "$c/online")" = "$v" ] || echo "$v" > "$c/online" || exit 1
done
cat /sys/devices/system/cpu/online
'''


def check_elastic_size(el: dict[str, int], vcpus: int, memory_mb: int) -> None:
    """ValueError when a size is outside an elastic VM's range (1 to max_vcpus vCPUs; the floor to the top of its
    memory, in whole blocks above the floor)."""
    if not 1 <= vcpus <= el["max_vcpus"] or not el["min_memory_mb"] <= memory_mb <= el["max_memory_mb"] or \
            (memory_mb - el["min_memory_mb"]) % MEM_BLOCK_MIB:
        raise ValueError(f"{vcpus} vCPUs and {memory_mb} MiB are outside this sandbox's range: 1 to "
                         f"{el['max_vcpus']} vCPUs, {el['min_memory_mb']} to {el['max_memory_mb']} MiB in "
                         f"{MEM_BLOCK_MIB} MiB steps")


def resize_vm(handle: "VMHandle", vcpus: int, memory_mb: int, timeout: float, cg: Optional[pathlib.Path],
              memory_max: Callable[[int], int], plug: Callable[[int, float], int],
              plugged: Callable[[], int]) -> dict[str, Any]:
    """Engine.resize for an engine whose elastic VM has a virtio-mem device and a cgroup of its own, `cg`, whose
    cpu.max holds the vCPU count (docs/elastic.md; Firecracker, Cloud Hypervisor and QEMU). The caps go up before
    the memory is plugged (more time first, room for the memory) and down after it went; `plug(total_mib, timeout)`
    asks the device for that much guest memory in all, waits, and returns the total reached (the request set back to
    it when the guest stops short); `memory_max(mb)` is the cgroup's memory.max in bytes for a guest of mb MiB. A
    failure sets the caps to what the VM has: its vCPUs as before (the owner process brings the guest's back), its
    memory as `plugged()` reads it back (setting the request to it) or, when that fails too, the larger of before and
    asked, which the request may still reach (more counted than used, never less); each cap on its own. The size
    reached is kept in handle.meta["size"]. A size counted without the VMM's answer is marked (`size_unsure`), and the
    next resize asks the device again even for that same size (review of c1c15a8: it sent nothing then and answered
    the counted size while the guest could have less). Unsupported without a range or a cgroup, ValueError outside
    the range."""
    el = handle.meta.get("elastic")
    if not el:
        raise Unsupported("this sandbox's template is not elastic (docs/elastic.md)")
    size = handle.meta.get("size") or {}
    cur_v, cur_m = int(size.get("vcpus") or el["max_vcpus"]), int(size.get("memory_mb") or el["min_memory_mb"])
    check_elastic_size(el, vcpus, memory_mb)
    if cg is None:
        raise Unsupported("this VM has no cgroup of its own, which holds an elastic VM's vCPU cap")

    def memory_cap(mb: int) -> None:
        (cg / "memory.max").write_text(str(memory_max(mb)))

    def cpu_cap(n: int) -> None:
        (cg / "cpu.max").write_text(f"{n * 100000} 100000")

    unsure = bool(handle.meta.get("size_unsure"))
    t0 = time.monotonic()
    try:
        if memory_mb > cur_m:
            memory_cap(memory_mb)              # room for the memory before the guest plugs it
        if vcpus > cur_v:
            cpu_cap(vcpus)                     # more time first; less only after the memory went
        reached = cur_m
        if memory_mb != cur_m or unsure:
            reached = plug(memory_mb, timeout)
            if reached < max(memory_mb, cur_m):
                memory_cap(reached)            # down to what the guest has (less than asked, or it shrank)
        if vcpus < cur_v:
            cpu_cap(vcpus)
    except Exception:
        # (review of e30ca54: a failure here left the caps up or down and the size unrecorded)
        try:
            mem = plugged()
            handle.meta.pop("size_unsure", None)
        except Exception:  # noqa: BLE001 - the VMM does not answer: count what it may reach
            mem = max(cur_m, memory_mb)
            handle.meta["size_unsure"] = True
        for cap, value in ((cpu_cap, cur_v), (memory_cap, mem)):     # each on its own (second review)
            try:
                cap(value)
            except OSError:
                pass
        handle.meta["size"] = {"vcpus": cur_v, "memory_mb": mem}
        raise
    handle.meta.pop("size_unsure", None)
    handle.meta["size"] = {"vcpus": vcpus, "memory_mb": reached}
    return {"vcpus": vcpus, "memory_mb": reached, "ms": round((time.monotonic() - t0) * 1000, 1)}


def guest_cpus_argv(vcpus: int) -> list[str]:
    """The guest agent's argv for GUEST_CPUS: from an empty env, as the volume scripts run (shim/core.py)."""
    return ["/usr/bin/env", "-i", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL=C",
            "/bin/sh", "-c", GUEST_CPUS, "sandredu-cpus", str(int(vcpus))]


def cpus_online(stdout: bytes) -> Optional[int]:
    """How many CPUs GUEST_CPUS's last line says are online; None when there is no such line (the script did not run:
    the sandbox's env can stop programs before they start, as LD_TRACE_LOADED_OBJECTS does)."""
    lines = stdout.decode("utf-8", "replace").strip().splitlines()
    try:
        return online_count(lines[-1]) if lines else None
    except ValueError:
        return None


def online_count(cpulist: str) -> int:
    """How many CPUs a kernel CPU list ("0-1,3") names."""
    n = 0
    for part in cpulist.strip().split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        n += (int(hi) - int(lo) + 1) if hi else 1
    return n


def binary_problem(what: str, path: Optional[str], option: str) -> Optional[str]:
    """None when `path` (a name looked up in PATH, or an absolute path) is an executable file, else why not."""
    import shutil

    found = (path if os.path.isabs(path) else shutil.which(path)) if path else None
    if found and os.path.isfile(found) and os.access(found, os.X_OK):
        return None
    return f"{what} not found at {path or '(not set)'} ({option})"


def device_problem(path: str, why: str) -> Optional[str]:
    """None when `path` is a character device, else what is wrong and why the engine needs it."""
    try:
        st = os.stat(path)
    except OSError:
        return f"{path} is missing: {why}"
    if not stat.S_ISCHR(st.st_mode):
        return f"{path} is not a character device: {why}"
    return None


class Engine(abc.ABC):
    """Base class for sandredu engines."""

    name: str = "base"
    # whether engines of this kind can resize a running VM at all (elastic sandboxes); a host's own engine says in
    # capabilities().resize whether it can as configured
    resizable = False
    # suspend to disk (decision D14, item 4): an engine that sets it implements stop() so that it keeps the owner
    # process's directory, where the suspend snapshot is (engines.can_suspend)
    suspends = False
    # a bandwidth cap on the sandbox's NIC (docs/net-rate.md): an engine that sets it applies VMSpec.net_rate_mbit in
    # restore() (and so restore_suspended()) before the VM runs, raising before it runs when it cannot; implements
    # set_net_rate(); keeps the cap it applied in handle.meta["net_rate_mbit"] and records it in its snapshots' meta
    # (engines.can_limit_net)
    net_rate_limits = False

    def set_net_rate(self, handle: "VMHandle", mbit: Optional[int]) -> None:
        """Set (or with None, remove) the bandwidth cap on a VM that exists: a warm VM's at its claim. Raises when the
        cap may not hold; the caller then must not hand the VM out."""
        raise Unsupported(f"engine {self.name} cannot cap a sandbox's bandwidth")

    def layout(self) -> str:
        """A tag for what a snapshot of this engine holds beyond the template and the fingerprint (volume slots),
        part of the snapshot's key so that a snapshot without them is never used where they are needed."""
        return ""

    def attach_volume(self, handle: "VMHandle", slot: int, device_path: str) -> str:
        """Give the running VM the host block device `device_path` in volume slot `slot` (below
        capabilities().volumes); return the guest's device name (`vdc`). The guest must not use the slot's device
        meanwhile; the owner process mounts it afterwards (docs/volumes.md)."""
        raise Unsupported(f"engine {self.name} cannot attach volumes")

    def detach_volume(self, handle: "VMHandle", slot: int) -> None:
        """Take the device out of the slot again (the guest has unmounted it), so the host can let it go."""
        raise Unsupported(f"engine {self.name} cannot attach volumes")

    def volume_slot_count(self, handle: "VMHandle") -> int:
        """The volume slots this VM has: those of the snapshot it came from, which may differ from the engine's
        setting now (a VM restored before a change of it). An attach to a running sandbox takes a free one."""
        return 0

    def host_problems(self) -> list[str]:
        """What this host lacks for this engine as configured (binaries, devices, cgroup v2 when limits are on), each
        a sentence an operator can act on. The agent refuses to start while there is any (sandredu/agent/hostcheck.py),
        instead of failing at every VM start. Default: nothing known to check."""
        return []

    def disk_bytes(self, handle: "VMHandle", name: str) -> int:
        """Current size of one of the VM's disk files (`scratch`)."""
        return (pathlib.Path(handle.workdir) / f"{name}.ext4").stat().st_size

    def resize_disk(self, handle: "VMHandle", name: str, size_bytes: int) -> None:
        """Grow one of the VM's disks while it runs; the guest then grows its filesystem (op grow_scratch)."""
        raise NotImplementedError(f"engine {self.name} cannot resize disks")

    def resize(self, handle: "VMHandle", vcpus: int, memory_mb: int, timeout: float = 30.0) -> dict[str, Any]:
        """The VMM's part of resizing a running VM within its elastic range (docs/elastic.md): its cgroup's caps
        and the memory plugged. The guest's vCPUs online are the owner process's part (GUEST_CPUS): before this when
        it gets fewer, after it when more. Returns the size reached ({"vcpus", "memory_mb"}); memory the guest
        could not plug or unplug in `timeout` is not counted, and the request is set back to what it reached."""
        raise Unsupported(f"engine {self.name} cannot resize a running VM")

    def garbage_collect(self, live_ids: set[str]) -> int:
        """Remove what VMs that no longer exist left behind outside their sandbox directory (jails). Default: none."""
        return 0

    @abc.abstractmethod
    def capabilities(self) -> Capabilities:
        """Static capabilities of this engine on this host."""

    @abc.abstractmethod
    def host_fingerprint(self) -> str:
        """Identifies hosts whose snapshots are interchangeable (CPU model and flags, engine version)."""

    def starts(self, snapshot: Snapshot) -> bool:
        """Whether this host has the CPU and engine the snapshot was taken with."""
        return snapshot.host_fingerprint == self.host_fingerprint()

    def try_load(self, snapshot: Snapshot, netns: Optional[str] = None, tap_name: Optional[str] = None) -> None:
        """Whether this host can load a snapshot that came from another one: loaded once, never run, and ended. Raises
        when it cannot. An engine without it takes the fingerprint's word."""

    @abc.abstractmethod
    def build_snapshot(self, template: TemplateArtifacts, directory: pathlib.Path, warmup=None) -> Snapshot:
        """Cold-boot the template once, wait for the guest agent, run `warmup(guest)` and snapshot it.

        Off the critical path: the agent runs it when a template first lands on a host.
        """

    @abc.abstractmethod
    def restore(self, snapshot: Snapshot, spec: VMSpec, resume: bool = True) -> VMHandle:
        """Create a VM from a snapshot. Off the critical path (warm set), unless the seam kept no warm VM."""

    @abc.abstractmethod
    def pause(self, handle: VMHandle) -> None:
        """Stop the vCPUs; memory stays. Warm VMs wait paused."""

    @abc.abstractmethod
    def resume(self, handle: VMHandle) -> None:
        """Start the vCPUs again. This is the claim on the critical path."""

    def snapshot(self, handle: VMHandle, directory: pathlib.Path, snapshot_id: Optional[str] = None,
                 base_snapshot: Optional[Snapshot] = None, resume: bool = True) -> Snapshot:
        """A running sandbox's state as a snapshot in `directory`, with its snapshot.json, which restore() takes like a
        template's (decision D14: snapshots, fork, suspend to disk). Resumes the VM after unless `resume` is false.
        Optional: engines that cannot raise Unsupported, and declare fork=False."""
        raise Unsupported(f"{self.name} cannot snapshot a running sandbox")

    # -- suspend to disk (decision D14, item 4) -----------------------------------------------------------------
    # A suspended sandbox's memory and disks are on its host's disk and its VM is gone: the sandbox keeps its owner
    # process, its network and its id, and wakes from these files. Engines with `snapshots` only (can_snapshot).
    def suspend_snapshot(self, handle: VMHandle, directory: pathlib.Path,
                         base_snapshot: Optional[Snapshot] = None) -> Snapshot:
        """The VM's state written to `directory` for a suspend, the VM left paused (stop() ends it next). The
        snapshot is the sandbox's own and used once, so an engine may move its disks there instead of copying them;
        when it raises it must leave the VM able to go on (its disks back in place, what it wrote removed), or raise
        DiskStranded when a disk could not go back: the caller then keeps `directory` as it is."""
        return self.snapshot(handle, directory, snapshot_id=f"suspend-{handle.sandbox_id}",
                             base_snapshot=base_snapshot, resume=False)

    def stop(self, handle: VMHandle) -> None:
        """End a suspended sandbox's VM: its process and what only it used (a jail), never the owner process's
        directory, where the suspend snapshot is. No default: destroy() removes the VM's directory, which is usually
        the sandbox's (review of 8b02acf, finding F9), so an engine that `suspends` implements it."""
        raise Unsupported(f"engine {self.name} cannot suspend a sandbox to disk")

    def restore_suspended(self, snapshot: Snapshot, spec: VMSpec) -> VMHandle:
        """The sandbox's VM again from its suspend snapshot, running. The snapshot is used up once this returns (an
        engine may have linked its disks into the VM, which writes them now): the caller deletes it then. When it
        raises, the VM never ran and the snapshot is as it was."""
        return self.restore(snapshot, spec, resume=True)

    @abc.abstractmethod
    def destroy(self, handle: VMHandle) -> None:
        """Stop the VM and remove its private files."""

    def stats(self, handle: VMHandle) -> dict[str, Any]:
        return {}

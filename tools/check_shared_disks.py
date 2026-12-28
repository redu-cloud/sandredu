#!/usr/bin/env python3
"""Sandboxes started from a snapshot on this host's state directory, with real Firecracker VMs in their jails: what each
start writes to the disk and holds up on it, and whether every sandbox's disk stays its own (docs/admin/shared-disks.md).

Run as root on a test machine with /dev/kvm, never on a host that serves sandboxes: it fills the disk it measures. No
OpenStack, no network, no sandredu service. A sandbox fills its disk, is snapshotted, and N sandboxes are started from
the snapshot one after another. Beside them a small file is
written and synced on the host's own filesystem every half second: its longest wait is what the host's other programs
(`podman`, for one) wait for.

Checked, each named in the output, exit code 1 if any fails:
- every sandbox reads the snapshot's file as the snapshot has it, and after each has written its own bytes over a part of
  it, reads its own there and the snapshot's everywhere else (also after its cache is dropped);
- the snapshot's disk is byte for byte what it was, before and after all of that;
- the snapshot's size as the engine reports it at the take, before any sync (what its owner pays for), is that of full
  copies on the host's own filesystem, but for the few KB of the filesystems' own lists of a file's pieces;
- the sandboxes go on, and a suspended one wakes with its disk, after the snapshot is deleted.

Usage: tools/check_shared_disks.py --state /srv/sr/sandredu --disk vdb --probe-dir /srv/sr [--starts 8] [--fill-mb 256]
           [--snapshot DIR (one made before, e.g. on the filesystem this one was moved from)] [--keep-snapshot] [--json F]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandredu.engines import base, load_engine  # noqa: E402
from sandredu.guest_client import GuestClient  # noqa: E402

UID = 42500                      # the role's jailer uid and gid (kolla/ansible/roles/sandredu)
FILE = "/root/big"
HEAD_MB = 16                     # what each sandbox writes over, of its own
ROLES = ("vmstate", "memory", "scratch")
LISTS = 64 << 10                 # a filesystem counts the blocks of a file's extent list in its size: ext4 and XFS differ
failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok    ' if ok else 'FAILED'} {name}{': ' + detail if detail else ''}", flush=True)
    if not ok:
        failures.append(name)


def written(disk: str) -> int:
    return int(pathlib.Path(f"/sys/class/block/{disk}/stat").read_text().split()[6]) * 512


def read(disk: str) -> int:
    return int(pathlib.Path(f"/sys/class/block/{disk}/stat").read_text().split()[2]) * 512


def drop_caches() -> None:
    subprocess.run(["sync"], check=True)
    pathlib.Path("/proc/sys/vm/drop_caches").write_text("3")


def settle(disk: str, limit: float = 180.0) -> float:
    """Seconds until everything written has reached the disk."""
    t = time.monotonic()
    subprocess.run(["sync"], check=True, timeout=limit)
    return time.monotonic() - t


def on_disk(p: pathlib.Path) -> int:
    return p.stat().st_blocks * 512


def sha(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


class Probe(threading.Thread):
    """A small synced write on the host's own filesystem every half second, and how long each took."""

    def __init__(self, directory: pathlib.Path):
        super().__init__(daemon=True)
        self.path, self.took, self.end = directory / "probe", [], threading.Event()

    def run(self) -> None:
        while not self.end.is_set():
            t = time.monotonic()
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.write(fd, b"x" * 4096)
            os.fsync(fd)
            os.close(fd)
            self.took.append(time.monotonic() - t)
            self.end.wait(0.5)

    def stop(self) -> dict:
        self.end.set()
        self.join()
        self.path.unlink(missing_ok=True)
        return {"n": len(self.took), "longest_s": round(max(self.took), 3),
                "over_1s": sum(1 for x in self.took if x > 1)}


class VM:
    def __init__(self, engine, handle, sid: str):
        self.engine, self.h, self.sid = engine, handle, sid
        self.guest = GuestClient(str(handle.guest_socket))
        self.guest.connect(deadline_s=30)

    def sh(self, script: str, timeout_ms: int = 300000) -> str:
        r = self.guest.exec(["sh", "-c", script], timeout_ms=timeout_ms)
        if r["exit_code"] != 0:
            raise RuntimeError(f"{self.sid}: {script!r}: {r}")
        return r["stdout"].decode().strip()

    def parts(self, fill_mb: int) -> tuple[str, str]:
        """sha256 of the part each sandbox writes over, and of the rest, read from its disk and not its cache."""
        self.sh("sync; echo 3 > /proc/sys/vm/drop_caches")
        head = self.sh(f"dd if={FILE} bs=1M count={HEAD_MB} status=none | sha256sum")
        rest = self.sh(f"dd if={FILE} bs=1M skip={HEAD_MB} status=none | sha256sum")
        return head.split()[0], rest.split()[0]

    def close(self) -> None:
        self.guest.close()

    def destroy(self) -> None:
        self.close()
        self.engine.destroy(self.h)


def each(f, items) -> list:
    """f of every item, four at a time (each reads its whole disk)."""
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        return list(pool.map(f, items))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--state", type=pathlib.Path, required=True, help="the state directory (emptied of what this made)")
    ap.add_argument("--disk", required=True, help="the block device under it, as in /sys/class/block")
    ap.add_argument("--probe-dir", type=pathlib.Path, required=True, help="a directory of the host's own filesystem")
    ap.add_argument("--starts", type=int, default=8)
    ap.add_argument("--fill-mb", type=int, default=256)
    ap.add_argument("--memory-mb", type=int, default=256)
    ap.add_argument("--template", default="ubuntu-24.04-node")
    ap.add_argument("--snapshot", type=pathlib.Path)
    ap.add_argument("--keep-snapshot", action="store_true", help="for a later run on another filesystem")
    ap.add_argument("--json", type=pathlib.Path)
    a = ap.parse_args()
    cache = ROOT / ".cache"
    a.state.mkdir(parents=True, exist_ok=True)
    engine = load_engine("firecracker", firecracker_bin=str(cache / "bin/firecracker"),
                         jailer_bin=str(cache / "bin/jailer"), use_jailer=True, jailer_uid=UID, jailer_gid=UID,
                         chroot_base=str(a.state / "jail"), cgroup_limits=False)
    out: dict = {"filesystem": subprocess.run(["findmnt", "-no", "FSTYPE,SOURCE", "-T", str(a.state)],
                                              capture_output=True, text=True).stdout.strip(),
                 "shares": getattr(base, "shares_blocks", lambda d: "not known (an engine from before)")(a.state), "starts": []}
    print(f"state directory on {out['filesystem']}; copies share their blocks: {out['shares']}", flush=True)

    def spec(sid: str) -> base.VMSpec:
        d = a.state / "sandboxes" / sid
        d.mkdir(parents=True, exist_ok=True)
        return base.VMSpec(sandbox_id=sid, workdir=d)

    def start(snap: base.Snapshot) -> VM:
        sid = str(uuid.uuid4())
        return VM(engine, engine.restore(snap, spec(sid), resume=True), sid)

    # the template's own snapshot (what every new sandbox starts from)
    tdir, tsnap = a.state / "templates" / a.template, a.state / "templates" / f"{a.template}-snap"
    if not (tsnap / "snapshot.json").exists():
        src = cache / "templates" / a.template
        tdir.mkdir(parents=True, exist_ok=True)
        for f in ("vmlinux", "rootfs.ext4", "scratch.ext4"):
            subprocess.run(["cp", "--sparse=always", str(src / f), str(tdir / f)], check=True)
        meta = json.loads((src / "template.json").read_text())
        plain = load_engine("firecracker", firecracker_bin=str(cache / "bin/firecracker"))
        plain.build_snapshot(base.TemplateArtifacts(name=a.template, kernel=tdir / "vmlinux", rootfs=tdir / "rootfs.ext4",
                                                    scratch=tdir / "scratch.ext4", boot_args=meta["boot_args"], vcpus=1,
                                                    memory_mb=a.memory_mb, network=False), tsnap)
    template = engine.load_snapshot(tsnap)

    snapdir = a.snapshot or a.state / "snapshots" / str(uuid.uuid4())
    if a.snapshot is None:
        vm = start(template)
        # random bytes, then as many zeros written out (a full copy leaves those out), then a file deleted again
        vm.sh(f"dd if=/dev/urandom of={FILE} bs=1M count={a.fill_mb} status=none; "
              f"dd if=/dev/zero of=/root/zeros bs=1M count=64 status=none; sync")
        want = vm.parts(a.fill_mb)
        settle(a.disk)
        vm.sh("dd if=/dev/urandom of=/root/late bs=1M count=120 status=none; sync")     # not on the host's disk yet
        paused = [0.0]
        resume, pause, at = engine.resume, engine.pause, {}

        def timed_pause(h):
            at["p"] = time.monotonic()
            pause(h)

        def timed_resume(h):
            resume(h)
            paused[0] = time.monotonic() - at["p"]

        engine.pause, engine.resume = timed_pause, timed_resume
        vm.close()
        w, t = written(a.disk), time.monotonic()
        engine.snapshot(vm.h, snapdir, base_snapshot=template)
        took = time.monotonic() - t
        reported = {r: on_disk(engine.load_snapshot(snapdir).path(r)) for r in ROLES}     # as shim/core.py: at once
        del engine.pause, engine.resume
        settle(a.disk)
        out["snapshot"] = {"took_s": round(took, 2), "vm_paused_s": round(paused[0], 2),
                           "written_mb": (written(a.disk) - w) >> 20}
        print(f"snapshot taken: {out['snapshot']}", flush=True)
        vm.guest.connect(deadline_s=30)
        check("the sandbox goes on after its snapshot", vm.parts(a.fill_mb) == want)
        vm.sh("rm -f /root/late; echo after > /root/after; sync")
        vm.destroy()
        (snapdir / "want.json").write_text(json.dumps({"want": want, "reported": reported}))
    kept = json.loads((snapdir / "want.json").read_text())
    want, reported = tuple(kept["want"]), kept["reported"]
    snap = engine.load_snapshot(snapdir)
    disk = snap.path("scratch")

    # its size: that of full copies on the host's own filesystem (ext4, what its owner paid for before). Zeros left out of
    # the disk's, as cp did; the memory file's holes as they are
    full = {}
    for role in ROLES:
        to = a.probe_dir / "full-copy"
        subprocess.run(["cp", f"--sparse={'always' if role == 'scratch' else 'auto'}", "--reflink=never",
                        str(snap.path(role)), str(to)], check=True)
        full[role] = on_disk(to)
        to.unlink()
    later = {r: on_disk(snap.path(r)) for r in ROLES}
    out["sizes"] = {"reported": reported, "later": later, "full_copies": full}
    for name, sizes in (("as reported at the take", reported), ("later", later)):
        off = {r: sizes[r] - full[r] for r in ROLES}
        check(f"the snapshot's size on disk, {name}, is that of full copies", all(abs(x) <= LISTS for x in off.values()),
              f"{sum(sizes.values())} and {sum(full.values())} bytes; apart: {off}")
    before = sha(disk)

    # the starts, one after another
    drop_caches()
    probe = Probe(a.probe_dir)
    probe.start()
    vms, w0, r0, t0 = [], written(a.disk), read(a.disk), time.monotonic()
    for i in range(a.starts):
        w, t = written(a.disk), time.monotonic()
        vms.append(start(snap))
        vms[-1].sh("true")
        out["starts"].append({"s": round(time.monotonic() - t, 3), "written_mb": (written(a.disk) - w) >> 20})
    out["starts_took_s"] = round(time.monotonic() - t0, 2)
    out["quiet_after_s"] = round(settle(a.disk), 2)
    out["probe"] = probe.stop()
    out["written_mb"], out["read_mb"] = (written(a.disk) - w0) >> 20, (read(a.disk) - r0) >> 20
    print(f"{a.starts} starts: {[s['s'] for s in out['starts']]} s; {out['written_mb']} MiB written, {out['read_mb']} MiB "
          f"read; the disk was quiet {out['quiet_after_s']} s after the last; a small synced write beside them waited "
          f"{out['probe']['longest_s']} s at most", flush=True)

    # every disk its own
    t = time.monotonic()
    vms[0].parts(a.fill_mb)
    out["first_read_s"] = round(time.monotonic() - t, 2)
    check("every sandbox reads the snapshot's file", all(g == want for g in each(lambda v: v.parts(a.fill_mb), vms)))
    check("none has what the first sandbox wrote after its snapshot", all(
        v.sh("ls /root/after 2>/dev/null | wc -l") == "0" for v in vms))
    own = [hashlib.sha256(bytes([65 + i]) * (HEAD_MB << 20)).hexdigest() for i in range(len(vms))]
    for i, v in enumerate(vms):
        v.sh(f"head -c {HEAD_MB << 20} /dev/zero | tr '\\0' '{chr(65 + i)}' | dd of={FILE} bs=1M conv=notrunc status=none; "
             f"echo {i} > /root/mine; sync")
    drop_caches()
    got = each(lambda v: v.parts(a.fill_mb), vms)
    check("each reads its own bytes where it wrote, the snapshot's elsewhere", got == [(o, want[1]) for o in own])
    check("each has only its own small file", [v.sh("cat /root/mine") for v in vms] == [str(i) for i in range(len(vms))])
    drop_caches()
    check("the snapshot's disk is what it was", sha(disk) == before)
    fresh = start(snap)
    check("a sandbox started from it now reads the snapshot's file", fresh.parts(a.fill_mb) == want)
    check("and nothing of the others", fresh.sh("ls /root/mine 2>/dev/null | wc -l") == "0")
    fresh.destroy()

    # a suspend moves the disk, a wake links it back
    v = vms[0]
    v.close()
    sdir = a.state / "sandboxes" / v.sid / "suspended"
    ssnap = engine.suspend_snapshot(v.h, sdir, base_snapshot=snap)
    engine.stop(v.h)
    if a.keep_snapshot:
        print(f"snapshot kept: {snapdir}", flush=True)
    else:
        shutil.rmtree(snapdir)
        drop_caches()
        check("the others go on after the snapshot is deleted", 
              each(lambda v: v.parts(a.fill_mb), vms[1:]) == [(o, want[1]) for o in own[1:]])
    v2 = VM(engine, engine.restore_suspended(ssnap, spec(v.sid)), v.sid)
    check("a suspended sandbox wakes with its disk", v2.parts(a.fill_mb) == (own[0], want[1]))
    for x in [v2] + vms[1:]:
        x.destroy()
    shutil.rmtree(a.state / "sandboxes")
    left = [str(p) for p in (a.state / "jail").rglob("scratch.ext4")]
    check("no sandbox's disk is left", not left, " ".join(left))
    out["failures"] = failures
    if a.json:
        a.json.write_text(json.dumps(out, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k != "starts"}), flush=True)
    print("FAILED: " + "; ".join(failures) if failures else "all checks passed", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

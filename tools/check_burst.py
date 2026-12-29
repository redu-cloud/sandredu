#!/usr/bin/env python3
"""Real microVMs on one host: how fast is each of N sandboxes when all of them work at the same moment, and how much of their
work do VMs beside them still get done, which stand for Nova's (docs/placement.md, "Nova's VMs first")?

The sandboxes are restored from one snapshot and all do the same piece of work at once: hashing, many short processes, new
memory, compiling, git, npm, the disk, wake-ups between two processes. Under each of --policies: `half`, a cap of half the CPUs
on all of them together ([agent] sandboxes_cpu_share = 0.5), or `w10`, the weight 10 against the 100 of the VMs beside them
([agent] sandboxes_cpu_weight; `w0` is cpu.idle). Every second --repeat runs in the opposite order. Printed for each work,
policy and N: the mean sandbox's seconds, and how many times the first --counts' best that is, for the mean and the slowest; then what
the VMs beside them did of their work alone, counted only while all N sandboxes work, and how late they woke; then how much of
the CPUs other programs of this machine took meanwhile. With --quiet, a piece in which that was more than 5 % is run again.
All that is in sandboxes that have done the piece before; the last line has the first time in fresh ones, all at once under
the last policy, when their files come from the disk and their memory is new.

Needs /dev/kvm and a user session of systemd (it delegates the cgroups); no root, no jailer, no network, no OpenStack. The load is
real: all of --cpus for some minutes, and up to 4 GB of memory.

Usage: tools/check_burst.py [--cpus 0,1,2,3] [--counts 1,2,4,8] [--policies half,w10] [--beside 2:0.5] [--repeat 2]
                            [--quiet 600] [--work hash,git] [--template DIR] [--firecracker BIN] [--out FILE]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import shutil
import signal
import statistics
import sys
import tempfile
import threading
import time
import uuid
from typing import Optional

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# Firecracker in a cgroup of its own with the limit of its vCPUs, as the jailer makes it, on --cpus only
WRAP = """#!/bin/sh
mkdir -p "$CB_GROUP" && echo "$CB_MAX" > "$CB_GROUP/cpu.max" && echo $$ > "$CB_GROUP/cgroup.procs"
exec taskset -c "$CB_CPUS" %s "$@"
"""
HASH = """import hashlib, threading
def f():
    b = bytes(65536)
    for _ in range(5000): hashlib.sha512(b).digest()
t = [threading.Thread(target=f) for _ in range(2)]
[x.start() for x in t]; [x.join() for x in t]"""
MEMORY = """import os
for k in range(2):
    if os.fork() == 0:
        for r in range(2):
            n = 60 << 20; b = bytearray(n); b[::4096] = b'x' * (n >> 12); del b
        os._exit(0)
os.wait(); os.wait()"""
WAKES = """import os
a = os.pipe(); b = os.pipe()
if os.fork() == 0:
    os.close(a[1])
    while os.read(a[0], 1): os.write(b[1], b'x')
    os._exit(0)
os.close(a[0])
for _ in range(15000):
    os.write(a[1], b'x'); os.read(b[0], 1)
os.close(a[1]); os.wait()"""
LIB = "/usr/lib/python3.12"
WORK = {
    "hash": ["python3", "-c", HASH],
    "processes": ["bash", "-c", "f() { i=0; while [ $i -lt 500 ]; do /bin/true; i=$((i+1)); done; }; f & f & wait"],
    "memory": ["python3", "-c", MEMORY],
    "compile": ["bash", "-c", f"cd {LIB}; python3 -m compileall -q -f asyncio email xml json http concurrent & "
                              "python3 -m compileall -q -f unittest multiprocessing importlib logging ctypes & wait"],
    "git": ["bash", "-c", f"cd /tmp; rm -rf g; git init -q g; cp -r {LIB}/[a-m]* g/; cd g; git add -A; "
                          "git -c user.name=a -c user.email=b@c commit -qm x"],
    "npm": ["bash", "-c", "f() { npm --version; npm --version; npm --version; }; f > /dev/null & f > /dev/null & wait"],
    "disk": ["bash", "-c", "dd if=/dev/zero of=/tmp/x bs=1M count=300 conv=fsync 2> /dev/null; rm /tmp/x"],
    "wakes": ["python3", "-c", WAKES],
}
# a VM beside them: a millisecond of hashing, then asleep for as long as leaves it --beside busy; when each piece was done (the
# guest's clock, us), and how late it had woken for it
BESIDE = """import hashlib, json, time
b = bytes(65536); did = []; late = 0; end = time.time() + %f; rest = %f
while time.time() < end:
    for _ in range(8): hashlib.sha512(b).digest()
    did.append((int(1e6 * time.time()), int(1e6 * late)))
    if rest:
        s = time.monotonic(); time.sleep(rest); late = time.monotonic() - s - rest
print(json.dumps(did))"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cpus", default=",".join(str(c) for c in sorted(os.sched_getaffinity(0))),
                    help="the CPUs that stand for the host's; name both threads of each core")
    ap.add_argument("--counts", default="1,2,4,8")
    ap.add_argument("--policies", default="half,w10")
    ap.add_argument("--beside", default="2:0.5", help="VMs of 1 vCPU beside them, and how busy each is; 0: none")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--quiet", type=float, default=0, help="seconds to spend at most on running disturbed pieces again")
    ap.add_argument("--work", default=",".join(WORK))
    ap.add_argument("--template", default=str(ROOT / ".cache/templates/ubuntu-24.04-node"))
    ap.add_argument("--firecracker", default=str(ROOT / ".cache/bin/firecracker"))
    ap.add_argument("--out", help="every result, as JSON")
    a = ap.parse_args()
    if not os.environ.get("CB_IN"):
        os.execvp("systemd-run", ["systemd-run", "--user", "--scope", "-q", "--collect", "-p", "Delegate=yes", "-p", "MemoryMax=4500M",
                                  "-p", "MemorySwapMax=0", "--setenv=CB_IN=1", sys.executable, *sys.argv])
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))                    # a time limit's: what follows cleans up
    from sandredu.engines import base, load_engine
    from sandredu.guest_client import GuestClient

    counts, policies, names = [int(x) for x in a.counts.split(",")], a.policies.split(","), a.work.split(",")
    group = pathlib.Path("/sys/fs/cgroup" + pathlib.Path("/proc/self/cgroup").read_text().strip()[3:])
    for d in ("check", "sandboxes", "beside"):
        (group / d).mkdir()
    (group / "check/cgroup.procs").write_text(str(os.getpid()))
    for d in (group, group / "sandboxes", group / "beside"):
        (d / "cgroup.subtree_control").write_text("+cpu")
    ours, theirs = group / "sandboxes", group / "beside"
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="sr-cb-"))                      # short: Unix socket paths
    (tmp / "firecracker").write_text(WRAP % a.firecracker)
    (tmp / "firecracker").chmod(0o755)
    engine = load_engine("firecracker", firecracker_bin=str(tmp / "firecracker"))
    files = pathlib.Path(a.template)
    boot_args = json.loads((files / "template.json").read_text())["boot_args"]

    def policy(name: str) -> None:
        cap = f"{len(a.cpus.split(',')) * 50000} 100000" if name == "half" else "max 100000"
        (ours / "cpu.max").write_text(cap)
        (ours / "cpu.idle").write_text("1" if name == "w0" else "0")
        if name != "w0":
            (ours / "cpu.weight").write_text(name[1:] if name.startswith("w") else "100")

    def used() -> tuple[float, float, float]:
        """CPU seconds so far: of everything on --cpus, and of what runs here; and the time."""
        cpus, busy = {f"cpu{c}" for c in a.cpus.split(",")}, 0
        for line in pathlib.Path("/proc/stat").read_text().splitlines():
            name, *n = line.split()
            if name in cpus:
                busy += sum(int(x) for x in n[:3] + n[5:8])                    # not idle, not waiting for the disk
        here = (group / "cpu.stat").read_text().split()[1]                     # usage_usec
        return busy / os.sysconf("SC_CLK_TCK"), int(here) / 1e6, time.monotonic()

    def limits(where: pathlib.Path, vcpus: int) -> None:
        os.environ.update(CB_GROUP=str(where), CB_MAX=f"{vcpus * 100000} 100000", CB_CPUS=a.cpus)

    def snapshot(vcpus: int):
        def warm(guest) -> None:
            for argv in (["true"], ["node", "-v"], ["python3", "-c", "import hashlib, threading"], ["git", "--version"],
                         ["npm", "--version"]):
                guest.exec(argv, timeout_ms=60000)
        limits(ours / "build", vcpus)
        at = tmp / f"snapshot{vcpus}"
        engine.build_snapshot(base.TemplateArtifacts(
            name="burst", kernel=files / "vmlinux", rootfs=files / "rootfs.ext4", scratch=files / "scratch.ext4",
            boot_args=boot_args, vcpus=vcpus, memory_mb=512, network=False), at, warmup=warm)
        return engine.load_snapshot(at)
    live = []

    def start(snap, where: pathlib.Path, vcpus: int):
        sid = str(uuid.uuid4())
        limits(where / sid[:8], vcpus)
        vm = engine.restore(snap, base.VMSpec(sandbox_id=sid, workdir=tmp / sid), resume=True)
        guest = GuestClient(str(vm.guest_socket))
        live.append((vm, guest))
        guest.connect(deadline_s=20)
        guest.claim(sid)
        return guest

    def together(guests, argv, ms: int = 120000) -> list[tuple[float, float, bytes]]:
        """When each began and ended (this host's time of day), and what it printed."""
        go = threading.Barrier(len(guests))

        def one(guest):
            go.wait()
            t = time.time()
            r = guest.exec(argv, timeout_ms=ms)
            if r["exit_code"]:
                raise SystemExit(f"{argv}: {r}")
            return t, time.time(), r["stdout"]
        with concurrent.futures.ThreadPoolExecutor(len(guests)) as pool:
            return list(pool.map(one, guests))
    results = []
    try:
        policy("w100")
        snap = snapshot(2)
        guests = [start(snap, ours, 2) for _ in range(max(counts))]
        n_beside, _, busy = a.beside.partition(":")
        beside = []
        if int(n_beside):
            one_vcpu = snapshot(1)
            beside = [start(one_vcpu, theirs, 1) for _ in range(int(n_beside))]

        def ahead(guest) -> float:
            """How far the guest's clock is ahead of this host's: of five answers the one that took the least."""
            got = []
            for _ in range(5):
                t0, t1, out = together([guest], ["date", "+%s.%N"])[0]
                got.append((t1 - t0, float(out) - (t0 + t1) / 2))
            return min(got)[1]
        offs = [ahead(g) for g in beside]
        rest = 0.001 * (1 - float(busy)) / float(busy) if beside and float(busy) < 1 else 0

        def beside_run(secs: float) -> list[list]:
            return [json.loads(out) for _, _, out in together(beside, ["python3", "-c", BESIDE % (secs, rest)], 60000)]

        def beside_did(did, begin: float, end: float) -> Optional[tuple[float, float]]:
            """Pieces a second in that time, of them all, and how late the latest 1 % of their wake-ups in it were (us). None
            when they had hardly begun by its end."""
            n, late = 0.0, []
            for off, pieces in zip(offs, did):
                begin, end = max(begin, pieces[0][0] / 1e6 - off), min(end, pieces[-1][0] / 1e6 - off)
            if end - begin < 0.05:
                return None
            for off, pieces in zip(offs, did):
                its = [x[1] for x in pieces if begin < x[0] / 1e6 - off <= end]
                n, late = n + len(its), late + its
            late.sort()
            return n / (end - begin), late[int(len(late) * .99)] if late else 0
        policy(policies[-1])
        first = {w: statistics.mean(t1 - t0 for t0, t1, _ in together(guests, WORK[w])) for w in names}
        alone, longest, again, until = [], {}, 0, time.monotonic() + a.quiet
        for k in range(a.repeat):
            if beside:
                t = time.time()
                alone += filter(None, [beside_did(beside_run(1.5), t + 0.3, t + 1.3)])
            cells = [(w, how, n) for w in names for how in policies for n in counts]
            todo = cells if k % 2 == 0 else cells[::-1]
            while todo:
                (w, how, n), before = todo[0], used()
                policy(how)
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    # a little longer than the work took so far: what counts is only the time in which all of them work
                    f = pool.submit(beside_run, 0.5 + 1.3 * longest.get((w, n), 2.0)) if beside else None
                    time.sleep(0.3)                          # they have begun by then
                    did = together(guests[:n], WORK[w])
                    each = [t1 - t0 for t0, t1, _ in did]
                    longest[w, n] = max(*each, 0.0, longest.get((w, n), 0.0))
                    then = f and beside_did(f.result(), max(t0 for t0, _, _ in did), min(t1 for _, t1, _ in did))
                all_, here, took = (y - x for x, y in zip(before, used()))
                others = max(0.0, all_ - here) / took / len(a.cpus.split(","))
                if others > 0.05 and time.monotonic() < until:
                    again += 1
                    continue
                results.append({"work": w, "policy": how, "n": n, "repeat": k, "each": each, "beside": then, "others": others})
                todo = todo[1:]
        print(f"{'work':10} {'policy':6} " + " ".join(f"{f'{n} at once':>20}" for n in counts))
        for w in names:
            def mid(how: str, n: int, of) -> float:
                return statistics.median(of(r["each"]) for r in results if (r["work"], r["policy"], r["n"]) == (w, how, n))
            one = min(mid(how, counts[0], statistics.mean) for how in policies)
            for how in policies:
                print(f"{w:10} {how:6} " + " ".join(
                    f"{mid(how, n, statistics.mean):6.2f} s {mid(how, n, statistics.mean) / one:4.1f}x {mid(how, n, max) / one:4.1f}x"
                    for n in counts))
        if beside:
            did, late = (statistics.median(x[k] for x in alone) for k in (0, 1))
            print(f"the VMs beside them: their work, in percent of the same alone ({did:.0f} pieces a second), and how late the latest 1 % "
                  f"of their wake-ups were (alone {late:.0f} us)")
            for how in policies:
                got = [[r["beside"] for r in results if (r["policy"], r["n"]) == (how, n) and r["beside"]] for n in counts]
                print(f"{'':10} {how:6} " + " ".join(
                    f"{statistics.mean(x[0] for x in g) / did:8.0%} {statistics.median(x[1] for x in g):8.0f} us" if g else f"{'-':>20}"
                    for g in got))
        got = sorted(r["others"] for r in results)
        print(f"other programs took {got[len(got) // 2]:.0%} of these CPUs meanwhile, {got[-1]:.0%} at most; {again} pieces run again")
        print(f"the first time, {len(guests)} at once, {policies[-1]}: " + ", ".join(f"{w} {s:.2f} s" for w, s in first.items()))
        if a.out:
            pathlib.Path(a.out).write_text(json.dumps(results))
    finally:
        for vm, guest in live:
            try:
                guest.close()
                engine.destroy(vm)
            except Exception as e:  # noqa: BLE001 - the others go too
                print("destroy:", e)
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

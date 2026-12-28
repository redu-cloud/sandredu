#!/usr/bin/env python3
"""Real microVMs: a snapshot taken on one machine and started on another (docs/snapshots-any-host.md).

On each machine:       sandredu-manage cpu show > <name>.json; then once: sandredu-manage cpu common *.json > cpu.json
On the first machine:  tools/check_any_host.py take DIR --template T --firecracker BIN --cpu-template cpu.json
Copy DIR to the other: tools/check_any_host.py start DIR --firecracker BIN --cpu-template cpu.json [--runs 20]

T: a directory with vmlinux, rootfs.ext4 and scratch.ext4 (a template with node). `take` starts a sandbox, starts a
program in it that hashes and encrypts with the CPU's own instructions and notes the time as it goes, and takes a
snapshot. `start` starts sandboxes from it and prints: whether that program goes on with right results, which clock and
timer the guest uses, how fast its clock runs against the machine's, how exact a 2 ms timer is, and the time from the
start to the first command, that the time since the snapshot did not pass in the guest, and that its memory can grow.
Without --cpu-template both use the machine's own CPU, as before the option: what `start` then says is what the option is
for (--force starts it in spite of its fingerprint). No network, no jailer, no root beyond /dev/kvm."""
import argparse
import json
import pathlib
import shutil
import statistics
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from sandredu.engines import base, common_cpu  # noqa: E402
from sandredu.engines.firecracker import FirecrackerEngine  # noqa: E402

BOOT_ARGS = ("console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet")
# goes on across the snapshot: AES, SHA and big numbers through OpenSSL (which chose its code by the CPU at its start),
# and floating point; every round must give what the first gave
WORK = """
const c=require('crypto'),fs=require('fs');const d=Buffer.alloc(1<<20,7);let first=null,n=0,bad=0;
function round(){const h=c.createHash('sha512').update(d).digest('hex');
const e=c.createCipheriv('aes-256-gcm',Buffer.alloc(32,1),Buffer.alloc(12,2));const x=e.update(d);e.final();
const m=c.createHash('sha256').update(x).update(e.getAuthTag()).digest('hex');
let f=0;for(let i=1;i<2e5;i++)f+=Math.sqrt(i)*Math.sin(i);
const r=h+m+f.toFixed(6);if(first===null)first=r;else if(r!==first)bad++;n++;
fs.writeFileSync('/tmp/work',JSON.stringify({n,bad,at:Date.now()}));setTimeout(round,50)}round()
"""
TIMER = ("const L=[];let t=process.hrtime.bigint();function f(){const u=process.hrtime.bigint();L.push(Number(u-t)/1e6);"
         "t=u;if(L.length<300)setTimeout(f,2);else{L.sort((a,b)=>a-b);console.log(L[150].toFixed(3),L[297].toFixed(3))}}"
         "setTimeout(f,2)")
READ = ("const N=2e6;let a=process.hrtime.bigint();for(let i=0;i<N;i++)process.hrtime.bigint();"
        "console.log((Number(process.hrtime.bigint()-a)/N).toFixed(1))")
FILL = ("const b=[];for(let i=0;i<600;i++)b.push(Buffer.alloc(1<<20,i%251+1));"
        "console.log(b.filter((x,i)=>x.every(v=>v===i%251+1)).length)")


def run(guest, *argv, wait_ms=60000):
    r = guest.exec(list(argv), timeout_ms=wait_ms)
    if r.get("exit_code") != 0:
        raise SystemExit(f"{argv[:2]} in the guest: {r.get('exit_code')} {(r.get('stderr') or b'')[-300:]!r}")
    return (r.get("stdout") or b"").decode().strip()


def ahead(guest) -> tuple[float, float]:
    """(this machine's time, how far the guest's clock is ahead of it), from the fastest of ten answers."""
    best = (9.0, 0.0, 0.0)
    for _ in range(10):
        t0 = time.time()
        w = float(run(guest, "date", "+%s.%N"))
        t1 = time.time()
        best = min(best, (t1 - t0, t0, w - (t0 + t1) / 2))
    return best[1], best[2]


def uptime(guest) -> float:
    return float(run(guest, "cat", "/proc/uptime").split()[0])


def start(engine, snap, root):
    vm = f"v-{uuid.uuid4().hex[:8]}"
    t0 = time.perf_counter()
    h = engine.restore(snap, base.VMSpec(sandbox_id=vm, workdir=root / vm))
    g = engine._connect_guest(h.guest_socket, 20)
    g.exec(["true"], timeout_ms=10000)
    return h, g, (time.perf_counter() - t0) * 1000


def take(a, engine, root) -> dict:
    T = pathlib.Path(a.template)
    art = base.TemplateArtifacts(name="t", kernel=T / "vmlinux", rootfs=T / "rootfs.ext4", scratch=T / "scratch.ext4",
                                 boot_args=BOOT_ARGS, vcpus=2, memory_mb=512, network=False,
                                 extra={"elastic": {"max_vcpus": 2, "min_memory_mb": 512, "max_memory_mb": 1024}})
    built = engine.build_snapshot(art, root / "template")
    h, g, _ = start(engine, built, root)
    try:
        run(g, "sh", "-c", 'printf %s "$0" > /tmp/w.js; nohup node /tmp/w.js >/tmp/w.log 2>&1 & '
                         'for i in $(seq 300); do [ -s /tmp/work ] && break; sleep .1; done; sleep 1', WORK)
        before = json.loads(run(g, "cat", "/tmp/work"))
        up = uptime(g)
        g.close()
        dest = pathlib.Path(a.dir)
        shutil.rmtree(dest, ignore_errors=True)
        snap = engine.snapshot(h, dest, snapshot_id="any-host", base_snapshot=built)
    finally:
        engine.destroy(h)
    (dest / "uptime").write_text(json.dumps([up, time.time()]))
    return {"fingerprint": snap.host_fingerprint, "rounds before the snapshot": before}


def check(a, engine, root) -> dict:
    snap = base.load_snapshot(pathlib.Path(a.dir))
    ours = engine.starts(snap)
    if not ours and not a.force:
        raise SystemExit(f"refused: the snapshot is of {snap.host_fingerprint}, this machine has "
                         f"{engine.host_fingerprint()}")
    engine.try_load(snap)
    h, g, ms = start(engine, snap, root)
    out = {"fingerprint is this machine's": ours}
    try:
        up, then = json.loads((pathlib.Path(a.dir) / "uptime").read_text())
        out["uptime went on by, s, of the seconds since the snapshot"] = [round(uptime(g) - up, 1),
                                                                          round(time.time() - then, 1)]
        g.request("set_time", unix_ns=time.time_ns())              # as every start of a sandbox does
        one = json.loads(run(g, "cat", "/tmp/work"))
        t0, a0 = ahead(g)
        out["guest clock minus machine clock, s"] = round(a0, 3)
        out["clock source"] = run(g, "cat", "/sys/devices/system/clocksource/clocksource0/current_clocksource")
        out["timer, its share off"] = [run(g, "cat", "/sys/devices/system/clockevents/clockevent0/current_device"),
                                       round(engine._timer_off(g), 5) if common_cpu.host_clock(engine.common_cpu()) else None]
        out["2 ms timer, ms: median, p99"] = run(g, "node", "-e", TIMER)
        out["one clock read, ns"] = run(g, "node", "-e", READ)
        time.sleep(max(0.0, 15 - (time.time() - t0)))
        t1, a1 = ahead(g)
        out["guest seconds per real second"] = round(1 + (a1 - a0) / (t1 - t0), 5)
        seen = int(run(g, "awk", "/^MemTotal/ {print $2}", "/proc/meminfo"))
        got = engine._plug(engine._api(h), 512, 20)                # memory that was never in the snapshot
        out["memory added, MiB: asked, given, seen, written and read back"] = [
            512, got, round((int(run(g, "awk", "/^MemTotal/ {print $2}", "/proc/meminfo")) - seen) / 1024),
            int(run(g, "node", "-e", FILL))]
        two = json.loads(run(g, "cat", "/tmp/work"))
        out["the program goes on"] = {"rounds": [one["n"], two["n"]], "wrong results": two["bad"]}
        out["kernel says"] = [ln for ln in run(g, "sh", "-c", "dmesg | grep -iE 'unstable|watchdog|warn|bug|trap' | tail -5"
                                               " || true").split("\n") if ln]
    finally:
        g.close()
        engine.destroy(h)
    times = []
    for i in range(a.runs + 1):
        h, g, ms = start(engine, snap, root)
        g.close()
        engine.destroy(h)
        if i:
            times.append(ms)
    if times:
        q = sorted(times)
        out["start to first command, ms"] = {"median": round(statistics.median(q), 1), "p90": round(q[int(len(q) * .9)], 1),
                                             "max": round(q[-1], 1), "n": len(q)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["take", "start"])
    ap.add_argument("dir", help="the snapshot's directory")
    ap.add_argument("--template", help="take: the directory with vmlinux, rootfs.ext4 and scratch.ext4")
    ap.add_argument("--firecracker", required=True)
    ap.add_argument("--cpu-template", default="")
    ap.add_argument("--workdir", default=None, help="short, on the disk the VMs' files go to (default: beside DIR)")
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--force", action="store_true", help="start: also a snapshot of another machine's CPU")
    a = ap.parse_args()
    engine = FirecrackerEngine(firecracker_bin=a.firecracker, cpu_template=a.cpu_template)
    root = pathlib.Path(tempfile.mkdtemp(prefix="ah-", dir=a.workdir or pathlib.Path(a.dir).resolve().parent))
    try:
        print(json.dumps((take if a.what == "take" else check)(a, engine, root), indent=1))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

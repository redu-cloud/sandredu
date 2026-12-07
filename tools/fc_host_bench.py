#!/usr/bin/env python3
"""Engine-level timing on this host (no OpenStack, no network, no root): Firecracker restore, claim and exec.

What it measures, per iteration (all wall clock on the host, time.perf_counter):
- warm path (the critical path in P1): resume a restored, paused clone + guest `claim` + first command;
- cold path (no warm VM): prepare files + spawn Firecracker + load snapshot + connect guest + claim + first command;
- exec round trip of `true` and `node -v` on a claimed sandbox.
The first command is `node -v`, as in the ComputeSDK benchmark (create request to first command succeeding).

Usage: tools/fc_host_bench.py [--iterations N] [--rebuild] [--template ubuntu-24.04-node]
Writes a JSON result to .cache/bench/fc_host_bench-<UTC time>.json and prints a summary.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import statistics
import sys
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandredu.engines import base  # noqa: E402
from sandredu.engines import load_engine  # noqa: E402
from sandredu.guest_client import GuestClient  # noqa: E402


def pct(values: list[float], p: float) -> float:
    v = sorted(values)
    if not v:
        return float("nan")
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def summarize(name: str, values: list[float]) -> dict:
    ms = [x * 1000 for x in values]
    return {"name": name, "n": len(ms), "median_ms": round(statistics.median(ms), 3),
            "p95_ms": round(pct(ms, 0.95), 3), "min_ms": round(min(ms), 3), "max_ms": round(max(ms), 3)}


def warmup(guest: GuestClient) -> None:
    # Pull the binaries the first command needs into the guest page cache before the snapshot.
    for argv in (["true"], ["node", "-v"], ["sh", "-c", "echo warm"]):
        r = guest.exec(argv, timeout_ms=30000)
        if r.get("exit_code") != 0:
            raise RuntimeError(f"warm-up {argv} failed: {r}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=20)
    ap.add_argument("--template", default="ubuntu-24.04-node")
    ap.add_argument("--memory-mb", type=int, default=512)
    ap.add_argument("--vcpus", type=int, default=1)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--engine", default="firecracker", choices=["firecracker", "cloud-hypervisor"])
    args = ap.parse_args()

    tdir = ROOT / ".cache" / "templates" / args.template
    tpl_meta = json.loads((tdir / "template.json").read_text())
    if args.engine == "firecracker":
        engine = load_engine("firecracker", firecracker_bin=str(ROOT / ".cache" / "bin" / "firecracker"))
        suffix = ""
    else:
        engine = load_engine("cloud-hypervisor", ch_bin=str(ROOT / ".cache" / "bin" / "cloud-hypervisor"))
        suffix = "-ch"
    snapdir = ROOT / ".cache" / "snapshots" / f"{args.template}-{args.vcpus}c{args.memory_mb}m-nonet{suffix}"
    result: dict = {"host": os.uname().nodename, "engine": args.engine, "engine_version": engine.version(),
                    "fingerprint": engine.host_fingerprint(), "template": tpl_meta,
                    "vcpus": args.vcpus, "memory_mb": args.memory_mb, "started_utc": time.strftime("%FT%TZ", time.gmtime())}

    if args.rebuild or not (snapdir / "snapshot.json").exists():
        tpl = base.TemplateArtifacts(name=args.template, kernel=tdir / "vmlinux", rootfs=tdir / "rootfs.ext4",
                                     scratch=tdir / "scratch.ext4", boot_args=tpl_meta["boot_args"],
                                     vcpus=args.vcpus, memory_mb=args.memory_mb, network=False)
        t = time.perf_counter()
        snap = engine.build_snapshot(tpl, snapdir, warmup=warmup)
        result["template_build_s"] = round(time.perf_counter() - t, 3)
        result["template_build_timings"] = snap.meta.get("timings")
    snap = engine.load_snapshot(snapdir)
    result["snapshot_files"] = {k: (snapdir / v).stat().st_size for k, v in snap.files.items()}

    sbx_root = ROOT / ".cache" / "sandboxes"
    warm_path, cold_path, exec_true, exec_node, restore_warm, first_cmd_only = [], [], [], [], [], []
    rss_after = []
    for i in range(args.iterations):
        # ---- warm path: restore + connect + pause happen first (off the critical path) ----
        sid = str(uuid.uuid4())
        spec = base.VMSpec(sandbox_id=sid, workdir=sbx_root / sid)
        t = time.perf_counter()
        h = engine.restore(snap, spec, resume=True)
        g = GuestClient(str(h.guest_socket))
        g.connect(deadline_s=10)
        g.ping()
        engine.pause(h)
        restore_warm.append(time.perf_counter() - t)
        # critical path starts at the create request: resume + claim + first command
        t = time.perf_counter()
        engine.resume(h)
        g.claim(sid)
        r = g.exec(["node", "-v"])
        t_end = time.perf_counter()
        assert r["exit_code"] == 0 and r["stdout"].startswith(b"v"), r
        warm_path.append(t_end - t)
        first_cmd_only.append(r["duration_us"] / 1e6)
        for _ in range(3):
            t = time.perf_counter(); g.exec(["true"]); exec_true.append(time.perf_counter() - t)
            t = time.perf_counter(); g.exec(["node", "-v"]); exec_node.append(time.perf_counter() - t)
        rss_after.append(engine.stats(h).get("VmRSS"))
        g.close()
        engine.destroy(h)

        # ---- cold path: nothing prepared ----
        sid = str(uuid.uuid4())
        spec = base.VMSpec(sandbox_id=sid, workdir=sbx_root / sid)
        t = time.perf_counter()
        h = engine.restore(snap, spec, resume=True)
        g = GuestClient(str(h.guest_socket))
        g.connect(deadline_s=10)
        g.claim(sid)
        r = g.exec(["node", "-v"])
        cold_path.append(time.perf_counter() - t)
        assert r["exit_code"] == 0, r
        g.close()
        engine.destroy(h)

    result["results"] = [
        summarize("warm: resume + claim + first command (node -v)", warm_path),
        summarize("cold: prepare + spawn + load + connect + claim + node -v", cold_path),
        summarize("warm set fill: restore + connect + ping + pause (off path)", restore_warm),
        summarize("exec round trip: true", exec_true),
        summarize("exec round trip: node -v", exec_node),
        summarize("guest-side duration of first node -v", first_cmd_only),
    ]
    result["firecracker_rss_after_claim"] = rss_after[:5]
    out = ROOT / ".cache" / "bench" / f"{args.engine}_host_bench-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str))
    for r in result["results"]:
        print(f"{r['name']:<70} n={r['n']:<4} median {r['median_ms']:>9.3f} ms  p95 {r['p95_ms']:>9.3f} ms  "
              f"min {r['min_ms']:>8.3f}  max {r['max_ms']:>8.3f}")
    print("template build:", result.get("template_build_s"), result.get("template_build_timings"))
    print("snapshot files (bytes):", result["snapshot_files"])
    print("firecracker RSS after claim (first 5):", result["firecracker_rss_after_claim"])
    print("result file:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

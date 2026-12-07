#!/usr/bin/env python3
"""Summarise a soak run directory (soak.json, samples.jsonl, consistency.txt from scripts/vm/soak-run.sh).

Prints: cycles and failures; per-hour medians and p95 of create, exec, files and delete; warm and cold counts;
and for each sampled service the first and last value and the change per hour of memory, threads and descriptors,
plus namespaces, br-int ports, the state directory and the VM's available memory. A steady rise per hour points to
a leak. Usage: soak_report.py <soak directory>
"""

from __future__ import annotations

import json
import pathlib
import sys
from datetime import datetime


def _t(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    d = pathlib.Path(sys.argv[1])
    soak = json.loads((d / "soak.json").read_text()) if (d / "soak.json").exists() else {}
    summary = {k: v for k, v in (soak.get("summary") or {}).items() if k != "first_errors"}
    print(json.dumps({k: soak.get(k) for k in ("started_utc", "finished_utc", "template", "concurrency") if k in soak}))
    print(json.dumps(summary))
    for e in (soak.get("summary") or {}).get("first_errors", [])[:5]:
        print("  first error:", json.dumps(e)[:300])
    reports = soak.get("reports") or []
    if reports:
        print("windows (one per --report-every cycles): t_s, cycles, failed in window, create / exec / files / delete "
              "median (p95) ms")
        step = max(1, len(reports) // 16)                 # about 16 lines whatever the length
        for r in reports[::step] + ([reports[-1]] if (len(reports) - 1) % step else []):
            cols = [f"{k[:-7]} {r.get(k)} ({r.get(k[:-7] + '_p95')})" for k in
                    ("create_ms_median", "exec_ms_median", "files_ms_median", "delete_ms_median") if k in r]
            if "window_cold" in r:                          # since 2026-11-07: creates that found no warm VM
                cols.append(f"cold {r['window_cold']}/{r['window']}")
            if "create_ms_median_warm" in r:                # since 2026-11-07 21:10: medians by path
                cols.append("warm create / exec " + " / ".join(str(r.get(k)) for k in
                                                               ("create_ms_median_warm", "exec_ms_median_warm")))
                cols.append("cold " + " / ".join(str(r.get(k)) for k in
                                                 ("create_ms_median_cold", "exec_ms_median_cold")))
            print(f"  {r['t_s']:>8.0f} s {r['cycles']:>6} {r['window_failed']:>3}  " + ", ".join(cols))
    samples = [json.loads(line) for line in (d / "samples.jsonl").read_text().splitlines() if line.strip()] \
        if (d / "samples.jsonl").exists() else []
    if len(samples) >= 2:
        first, last = samples[0], samples[-1]
        hours = max((_t(last["t"]) - _t(first["t"])).total_seconds() / 3600, 1e-9)
        print(f"samples: {len(samples)} from {first['t']} to {last['t']} ({hours:.2f} h)")
        # vmm_standby: owner processes waiting with no sandbox (samples since 2026-11-07 evening); vmm was Kolla's
        # dumb-init before then, the vmm itself after
        for svc in ("api", "conductor", "agent", "vmm", "vmm_children", "vmm_standby"):
            a, b = first.get(svc) or {}, last.get(svc) or {}
            parts = []
            for k in ("rss_mb", "threads", "fds", "procs"):
                if k in a and k in b:
                    parts.append(f"{k} {a[k]} -> {b[k]} ({(b[k] - a[k]) / hours:+.1f}/h)")
            print(f"  {svc}: " + ", ".join(parts))
        busy = sorted(x["cpu_busy_pct"] for x in samples if x.get("cpu_busy_pct") is not None)
        if busy:                                          # samples since 2026-11-07 21:30
            load = sorted(x["load1"] for x in samples if x.get("load1") is not None)
            print(f"  cpu busy since the previous sample: median {busy[len(busy) // 2]} %, max {busy[-1]} %; "
                  f"1-minute load: median {load[len(load) // 2]}, max {load[-1]}")
        for k in ("netns", "br_int_ports", "state_mb", "mem_available_mb"):
            if k in first and k in last and first[k] is not None and last[k] is not None:
                print(f"  {k}: {first[k]} -> {last[k]} ({(last[k] - first[k]) / hours:+.1f}/h)")
        # the first minutes include start-up (thread pools, caches, the first warm fills): growth after them is what
        # tells a leak (the agent's threads went 23 -> 106 in the 2025.1 soak's first 5 minutes, then stayed)
        settled = [x for x in samples if (_t(x["t"]) - _t(first["t"])).total_seconds() >= 900]
        if len(settled) >= 2:
            a, b = settled[0], settled[-1]
            h = max((_t(b["t"]) - _t(a["t"])).total_seconds() / 3600, 1e-9)
            print(f"after the first 15 minutes ({a['t']} to {b['t']}, {h:.2f} h):")
            for svc in ("api", "conductor", "agent", "vmm", "vmm_children", "vmm_standby"):
                x, y = a.get(svc) or {}, b.get(svc) or {}
                if "rss_mb" in x and "rss_mb" in y:
                    print(f"  {svc}: rss_mb {x['rss_mb']} -> {y['rss_mb']} ({(y['rss_mb'] - x['rss_mb']) / h:+.1f}/h), "
                          f"threads {x.get('threads')} -> {y.get('threads')}, fds {x.get('fds')} -> {y.get('fds')}")
            if a.get("mem_available_mb") is not None and b.get("mem_available_mb") is not None:
                print(f"  mem_available_mb: {a['mem_available_mb']} -> {b['mem_available_mb']}")
    if (d / "consistency.txt").exists():
        print("consistency:")
        print((d / "consistency.txt").read_text().strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

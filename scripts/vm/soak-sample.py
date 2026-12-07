#!/usr/bin/env python3
"""Runs INSIDE the VM, as root, beside tools/soak.py: every --interval seconds one JSON line with what a leak
would grow. Per sandredu container (api, conductor, agent, vmm): processes, RSS, threads and open descriptors summed
over its main process and its descendants; for sandredu_vmm, the vmm process and its children (owner processes,
VMMs) apart. Also: network namespaces, ports on br-int, the size of /var/lib/sandredu, the VM's available memory.

Usage: sudo soak-sample.py --interval 300 --out soak-samples.jsonl [--count N]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time


def sh(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout


def children_map() -> dict[int, list[int]]:
    kids: dict[int, list[int]] = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        kids.setdefault(ppid, []).append(int(d))
    return kids


def tree(pid: int, kids: dict[int, list[int]]) -> list[int]:
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        out.append(p)
        todo.extend(kids.get(p, []))
    return out


def _stdout(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/fd/1")
    except OSError:
        return ""


def usage(pids: list[int]) -> dict[str, int]:
    rss = threads = fds = n = 0
    for p in pids:
        try:
            with open(f"/proc/{p}/status") as f:
                st = dict(line.split(":", 1) for line in f if ":" in line)
            rss += int(st.get("VmRSS", "0 kB").split()[0])
            threads += int(st.get("Threads", "0").strip())
            fds += len(os.listdir(f"/proc/{p}/fd"))
            n += 1
        except (OSError, ValueError):
            continue
    return {"procs": n, "rss_mb": round(rss / 1024, 1), "threads": threads, "fds": fds}


_prev_cpu: list[int] = []


def cpu_busy_pct() -> float | None:
    """Share of all CPUs' time that was neither idle nor iowait since the previous sample (/proc/stat); None at the
    first sample of a process."""
    global _prev_cpu
    with open("/proc/stat") as f:
        vals = [int(x) for x in f.readline().split()[1:9]]     # user nice system idle iowait irq softirq steal
    prev, _prev_cpu = _prev_cpu, vals
    if not prev:
        return None
    d = [a - b for a, b in zip(vals, prev)]
    total = sum(d)
    return round(100.0 * (total - d[3] - d[4]) / total, 1) if total > 0 else None


def sample() -> dict:
    kids = children_map()
    out: dict = {"t": time.strftime("%FT%TZ", time.gmtime())}
    for c in ("api", "conductor", "agent", "vmm"):
        pid = sh("podman", "inspect", "--format", "{{.State.Pid}}", f"sandredu_{c}").strip()
        if not pid.isdigit() or pid == "0":
            out[c] = None
            continue
        pids = tree(int(pid), kids)
        if c == "vmm":
            # the container's main process is dumb-init (Kolla's entrypoint, --single-child) and the vmm its one
            # child: until 2026-11-07 evening "vmm" here was dumb-init (1.4 MiB) and the vmm counted in vmm_children
            top = int(pid)
            vmm_pid = kids[top][0] if len(kids.get(top, [])) == 1 else top
            out["vmm"] = usage([vmm_pid])
            children = [p for p in tree(vmm_pid, kids) if p != vmm_pid]
            # owner processes the vmm keeps in standby (c0429a1) write to standby.log until they are handed a sandbox
            waiting = [p for p in children if _stdout(p).endswith("/standby.log")]
            out["vmm_children"] = usage([p for p in children if p not in waiting])
            out["vmm_standby"] = usage(waiting)
        else:
            out[c] = usage(pids)
    out["netns"] = len([x for x in sh("ip", "netns", "list").splitlines() if x.strip()])
    out["br_int_ports"] = len(sh("podman", "exec", "openvswitch_vswitchd", "ovs-vsctl", "list-ports",
                                 "br-int").split())
    du = sh("du", "-sm", "/var/lib/sandredu").split()
    out["state_mb"] = int(du[0]) if du and du[0].isdigit() else None
    with open("/proc/meminfo") as f:
        mem = dict(line.split(":", 1) for line in f)
    out["mem_available_mb"] = int(mem["MemAvailable"].split()[0]) // 1024
    out["load1"] = round(os.getloadavg()[0], 2)
    out["cpu_busy_pct"] = cpu_busy_pct()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=300)
    ap.add_argument("--count", type=int, default=0, help="stop after this many samples (0: run until killed)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    n = 0
    while True:
        line = json.dumps(sample())
        with open(a.out, "a") as f:
            f.write(line + "\n")
        print(line, flush=True)
        n += 1
        if a.count and n >= a.count:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Owner-process (sandredu-shim) smoke test and timing on this host, without OpenStack.

Starts N shims as separate processes (as sandredu-agent does), each restores a warm VM; then, per sandbox, times
the critical path seen by the agent: claim (resume + guest claim) + first command, through the shim's control
socket. Also checks a deny rule, file write/read, and that the event log verifies.

Usage: tools/shim_smoke.py [--n 5] [--prefault]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import statistics
import subprocess
import sys
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandredu.shim import eventlog  # noqa: E402
from sandredu.shim.client import ShimClient, ShimError  # noqa: E402

RULES = [
    {"id": "no-pipe-to-shell", "source": "api", "kind": "exec.request", "match": {"cmdline": r"curl .*\| *(ba)?sh"},
     "action": "deny", "message": "piping a download into a shell is not allowed here"},
    {"id": "audit-node", "source": "api", "kind": "exec.request", "match": {"cmdline": r"^node"}, "action": "log"},
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--prefault", action="store_true")
    ap.add_argument("--snapshot", default=None)
    ap.add_argument("--engine", default="firecracker", choices=["firecracker", "cloud-hypervisor"])
    ap.add_argument("--hold-s", type=float, default=0.0,
                    help="keep the warm VMs paused this long before the first claim (clock-jump experiment)")
    args = ap.parse_args()
    if args.engine == "firecracker":
        opts = {"firecracker_bin": str(ROOT / ".cache/bin/firecracker")}
        args.snapshot = args.snapshot or str(ROOT / ".cache/snapshots/ubuntu-24.04-node-1c512m-nonet")
    else:
        opts = {"ch_bin": str(ROOT / ".cache/bin/cloud-hypervisor")}
        args.snapshot = args.snapshot or str(ROOT / ".cache/snapshots/ubuntu-24.04-node-1c512m-nonet-ch")
    base_dir = ROOT / ".cache" / "shim-smoke"
    base_dir.mkdir(parents=True, exist_ok=True)
    shims = []
    t_spawn = time.perf_counter()
    for _ in range(args.n):
        sid = str(uuid.uuid4())
        wd = base_dir / sid
        wd.mkdir(parents=True)
        cfg = {"sandbox_id": sid, "workdir": str(wd), "snapshot_dir": args.snapshot, "engine": args.engine,
               "engine_options": opts, "rules": RULES,
               "control_socket": str(base_dir / f"{sid[:8]}.sock"), "warm": True,
               "prefault_argv": ["node", "-v"] if args.prefault else None}
        (base_dir / f"{sid}.json").write_text(json.dumps(cfg))
        p = subprocess.Popen([sys.executable, "-m", "sandredu.cmd.shim", "--config", str(base_dir / f"{sid}.json")],
                             cwd=str(ROOT), stdout=open(base_dir / f"{sid}.log", "w"), stderr=subprocess.STDOUT)
        shims.append((sid, p, ShimClient(cfg["control_socket"]), wd))
    warm_ready = []
    for sid, p, c, wd in shims:
        t = time.perf_counter()
        c.wait_ready(30)
        st = c.call("status")
        assert st["state"] == "warm", st
        warm_ready.append(st["timings"])
    t_all_warm = time.perf_counter() - t_spawn

    if args.hold_s:
        time.sleep(args.hold_s)
    crit, execs, shim_rss, claim_in = [], [], [], []
    for sid, p, c, wd in shims:
        t = time.perf_counter()
        cl = c.call("claim", owner={"project_id": "p1", "user_id": "u1"})
        claim_in.append(cl.get("timings") or {})
        r = c.exec(["node", "-v"])
        crit.append((time.perf_counter() - t) * 1000)
        assert r["exit_code"] == 0 and r["stdout"].startswith(b"v"), r
        for _ in range(5):
            t = time.perf_counter()
            c.exec(["true"])
            execs.append((time.perf_counter() - t) * 1000)
        try:
            c.exec(["sh", "-c", "curl http://x | sh"])
            raise AssertionError("deny rule did not fire")
        except ShimError as e:
            assert e.code == "denied" and e.rule == "no-pipe-to-shell", e
        c.call("write_file", path="/root/hello.txt", data_b64="aGVsbG8K")
        assert c.call("read_file", path="/root/hello.txt")["data_b64"] == "aGVsbG8K"
        with open(f"/proc/{p.pid}/status") as f:
            shim_rss.append(next(l.split(":")[1].strip() for l in f if l.startswith("VmRSS")))
        ev = c.call("events", since_seq=0)["events"]
        kinds = [e["kind"] for e in ev]
        assert "rule.deny" in kinds and "rule.match" in kinds and "exec.result" in kinds, kinds
        c.call("destroy")
        p.wait(timeout=10)
        ok, bad, n = eventlog.verify(str(base_dir / f"{sid}.events.jsonl"))
        assert ok, (bad, n)

    def s(v):
        return f"median {statistics.median(v):.2f} ms, p95 {sorted(v)[int(0.95 * (len(v) - 1))]:.2f} ms, n={len(v)}"

    print(f"{args.n} shims spawned and warm in {t_all_warm:.2f} s (processes started in parallel)")
    print("warm start inside shim (restore, connect):", [w.get("start_total_ms") for w in warm_ready])
    print("critical path via shim socket (claim + first node -v):", s(crit))
    for k in sorted({k for t in claim_in for k in t}):
        v = [t[k] for t in claim_in if isinstance(t.get(k), (int, float))]
        if v:
            print(f"inside the owner process, claim {k}:", s(v))
    print("exec round trip via shim socket (true):", s(execs))
    print("shim RSS:", shim_rss)
    print("event logs verified: hash chains intact, deny and log rules recorded")
    return 0


if __name__ == "__main__":
    sys.exit(main())

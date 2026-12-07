#!/usr/bin/env python3
"""Size and time of event log summaries (the long retention, docs/admin/operator-guide.md section 8): synthetic logs
written as EventLog writes them, summarised with eventlog.summarise, in a new directory under the one given (removed
at the end). Prints one line per log: records, bytes in full and as a summary, the summary's mode and records, time.

Usage: tools/measure_event_summary.py <scratch directory>
"""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
import tempfile
import time

from sandredu.shim import eventlog

SID = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"


def agent_session(path: pathlib.Path, rounds: int) -> None:
    """An agent's session: per round an exec with its request and result, a guest process start and exit, and one
    egress connection with its close."""
    log = eventlog.EventLog(str(path), SID)
    log.append("api", "sandbox.claim", {"owner": {"project_id": "a" * 32, "user_id": "b" * 32},
                                        "request_id": "req-" + "c" * 32, "rules": []})
    for i in range(rounds):
        rq = log.append("api", "exec.request", {
            "argv": ["bash", "-lc", f"npm install left-pad@{i} && node build.js --out /root/app/dist"],
            "cmdline": f"bash -lc 'npm install left-pad@{i} && node build.js --out /root/app/dist'",
            "cwd": "/root/app", "request_id": "req-" + "d" * 32, "timeout_ms": 60000})
        log.append("guest", "proc.exec", {"pid": 1000 + i, "ppid": 1, "argv": ["npm", "install", f"left-pad@{i}"],
                                          "cmdline": f"npm install left-pad@{i}", "t_ns": time.time_ns()},
                   trust="guest")
        c = log.append("net", "egress.connect", {"dst_ip": "104.16.0.35", "dst_port": 443,
                                                 "host": "registry.npmjs.org", "proto": "tls", "src_port": 40000 + i})
        log.append("net", "egress.close", {"seq": c["seq"], "bytes_up": 1834, "bytes_down": 51234,
                                           "duration_ms": 412.3})
        log.append("guest", "proc.exit", {"pid": 1000 + i, "exit_code": 0, "exit_signal": 0,
                                          "t_ns": time.time_ns()}, trust="guest")
        log.append("api", "exec.result", {"request_seq": rq["seq"], "exit_code": 0, "signal": None,
                                          "guest_duration_us": 2345678, "host_round_trip_ms": 2351.2,
                                          "stdout_bytes": 1532, "stderr_bytes": 87})
    log.append("engine", "vm.destroyed", {"reason": "api"})
    log.close()


def busy_month(path: pathlib.Path, days: int, kinds: int) -> None:
    """A sandbox alive `days` days with `kinds` kinds of host record in every hour (the hour buckets' worst case)."""
    prev = eventlog.GENESIS
    t0 = 1_796_000_000 * 10**9
    with open(path, "w") as f:
        seq = 0
        for h in range(days * 24):
            for k in range(kinds):
                seq += 1
                rec = {"seq": seq, "t_ns": t0 + h * eventlog.HOUR_NS + k, "mono_ns": seq, "sandbox_id": SID,
                       "source": "api", "kind": f"kind.{k}", "trust": "host",
                       "data": {"bytes": 1000, "duration_ms": 1.5}, "prev": prev}
                rec["h"] = prev = eventlog._digest(rec)
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def measure(name: str, path: pathlib.Path) -> None:
    full_bytes = path.stat().st_size
    with open(path, "rb") as f:
        n = sum(1 for line in f if line.strip())
    t0 = time.perf_counter()
    s = eventlog.summarise(path)
    took = time.perf_counter() - t0
    info = eventlog.summary_info(s)
    with open(s, "rb") as f:
        m = sum(1 for _ in f)
    size = s.stat().st_size
    print(f"{name}: {n} records, full {full_bytes} B ({full_bytes / n:.0f} B/record); summary {info['mode']} mode, "
          f"{m} records, {size} B ({size / m:.0f} B/record); {took * 1000:.1f} ms ({took / n * 1e6:.1f} us/record)")
    s.unlink()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    d = pathlib.Path(tempfile.mkdtemp(prefix="summary-", dir=argv[1]))
    try:
        for rounds in (100, 1666, 2000):
            p = d / f"session-{rounds}.events.jsonl"
            agent_session(p, rounds)
            measure(f"agent session, {rounds} rounds", p)
        p = d / "busy.events.jsonl"
        busy_month(p, 30, 15)
        measure("30 days, 15 kinds every hour", p)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

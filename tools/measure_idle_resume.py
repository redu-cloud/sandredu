#!/usr/bin/env python3
"""The first exec after an idle pause, against a real sandredu API: create a sandbox with metadata.idle_pause_s,
run one command, wait until the owner process logs vm.paused (reason idle), then time the next exec (which resumes
the VM). Repeated --iterations times; prints one JSON line per run and a summary.

Usage: measure_idle_resume.py --template ubuntu-node-v2 [--iterations 10] [--idle-pause-s 3] [--out file.json]
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time

import openstack


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--iterations", type=int, default=10)
    ap.add_argument("--idle-pause-s", type=int, default=3)
    ap.add_argument("--command", default="node -v")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    s = conn.session
    ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
    s.get_token()
    argv = a.command.split()
    records = []
    started = time.strftime("%FT%TZ", time.gmtime())
    for i in range(a.iterations):
        sb = s.post(ep + "/v1/sandboxes", json={"template": a.template,
                                                 "metadata": {"idle_pause_s": a.idle_pause_s}}).json()["sandbox"]
        sid = sb["id"]
        rec = {"i": i, "id": sid, "engine": sb.get("engine")}
        try:
            s.post(ep + f"/v1/sandboxes/{sid}/exec", json={"argv": argv})
            t0 = time.time()
            paused = False
            while time.time() - t0 < a.idle_pause_s + 60:
                ev = s.get(ep + f"/v1/sandboxes/{sid}/events", params={"since": 0, "limit": 10000}).json()["events"]
                if any(e["kind"] == "vm.paused" and (e.get("data") or {}).get("reason") == "idle" for e in ev):
                    paused = True
                    break
                time.sleep(0.5)
            rec["paused_after_s"] = round(time.time() - t0, 1) if paused else None
            if paused:
                t1 = time.perf_counter()
                r = s.post(ep + f"/v1/sandboxes/{sid}/exec", json={"argv": argv}).json()
                rec["resume_exec_ms"] = round((time.perf_counter() - t1) * 1000, 2)
                rec["ok"] = r.get("exit_code") == 0
                rec["guest_cmd_ms"] = r.get("duration_ms")
                t2 = time.perf_counter()
                s.post(ep + f"/v1/sandboxes/{sid}/exec", json={"argv": argv})
                rec["next_exec_ms"] = round((time.perf_counter() - t2) * 1000, 2)
                ev = s.get(ep + f"/v1/sandboxes/{sid}/events", params={"since": 0, "limit": 10000}).json()["events"]
                resumed = [e for e in ev if e["kind"] == "vm.resumed" and "auto" in str((e.get("data") or {}).get("reason"))]
                rec["resume_timings"] = (resumed[-1].get("data") or {}).get("timings") if resumed else None
            else:
                rec["ok"] = False
        finally:
            s.delete(ep + f"/v1/sandboxes/{sid}")
        records.append(rec)
        print(json.dumps({k: rec.get(k) for k in ("i", "engine", "ok", "paused_after_s", "resume_exec_ms",
                                                    "next_exec_ms", "guest_cmd_ms")}), flush=True)
    good = [r for r in records if r.get("ok")]
    summary = {"n": len(records), "ok": len(good)}
    if good:
        for k in ("resume_exec_ms", "next_exec_ms"):
            summary[k + "_median"] = round(statistics.median(r[k] for r in good), 1)
    print(json.dumps(summary))
    if a.out:
        with open(a.out, "w") as f:
            json.dump({"started_utc": started, "finished_utc": time.strftime("%FT%TZ", time.gmtime()),
                       "template": a.template, "idle_pause_s": a.idle_pause_s, "summary": summary,
                       "records": records}, f, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Soak test: create, exec, write and read a file, delete, over and over, for hours, against a real sandredu API.

Each cycle checks what it got back (exit code and output, the file's content), records the time of each step and
every failure, and the run prints a summary line every --report-every cycles (stdout, JSON lines) and writes the
whole result at the end (--out). Pair it with scripts/vm/soak-sample.sh, which samples the services' memory,
threads and descriptors, the owner processes, namespaces and Placement allocations while it runs, so leaks show.

Usage: soak.py --template ubuntu-node-v2 --hours 6 [--concurrency 2] [--out soak.json]
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import threading
import time
import uuid

import openstack


def pct(v, p):
    v = sorted(v)
    if not v:
        return None
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--hours", type=float, default=1.0)
    ap.add_argument("--cycles", type=int, default=0, help="stop after this many cycles (0: run for --hours)")
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--report-every", type=int, default=200)
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    conn = openstack.connect(cloud=a.cloud)
    sess = conn.session
    ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
    sess.get_token()
    hdr = {"OpenStack-API-Version": "sandbox 1.0"}

    def call(method, path, body=None, raw=None, ok=(200, 201, 204)):
        kw = {"json": body} if raw is None else {"data": raw}
        r = sess.request(ep + path, method, headers=hdr, raise_exc=False, **kw)
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path.split('?')[0]}: {r.status_code} {r.text[:200]}")
        return r

    started = time.time()
    deadline = started + a.hours * 3600
    lock = threading.Lock()
    stats = {"cycles": 0, "ok": 0, "failed": 0, "paths": {}, "errors": {}, "first_errors": []}
    window: list[dict] = []          # timings since the last report
    reports: list[dict] = []

    def cycle(k: int) -> None:
        t0 = time.perf_counter()
        rec = {}
        sid = None
        try:
            sb = call("POST", "/v1/sandboxes", {"template": a.template}).json()["sandbox"]
            sid = sb["id"]
            rec["path"] = (sb.get("timings") or {}).get("path")
            t1 = time.perf_counter()
            r = call("POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["node", "-v"], "timeout_ms": 30000}).json()
            if r.get("exit_code") != 0 or not r.get("stdout", "").startswith("v"):
                raise RuntimeError(f"exec: exit {r.get('exit_code')} stdout {r.get('stdout', '')[:40]!r}")
            t2 = time.perf_counter()
            body = uuid.uuid4().hex.encode() * 64
            call("PUT", f"/v1/sandboxes/{sid}/files?path=/root/soak.bin", raw=body)
            got = call("GET", f"/v1/sandboxes/{sid}/files?path=/root/soak.bin").content
            if got != body:
                raise RuntimeError(f"file: {len(got)} bytes back, {len(body)} written")
            t3 = time.perf_counter()
            call("DELETE", f"/v1/sandboxes/{sid}")
            sid = None
            t4 = time.perf_counter()
            rec.update(ok=True, create_ms=(t1 - t0) * 1000, exec_ms=(t2 - t1) * 1000, files_ms=(t3 - t2) * 1000,
                       delete_ms=(t4 - t3) * 1000, total_ms=(t4 - t0) * 1000)
        except Exception as e:  # noqa: BLE001
            rec.update(ok=False, error=str(e)[:300])
            if sid:
                try:
                    call("DELETE", f"/v1/sandboxes/{sid}")
                except Exception:  # noqa: BLE001
                    pass
        with lock:
            stats["cycles"] += 1
            stats["ok" if rec["ok"] else "failed"] += 1
            if rec.get("path"):
                stats["paths"][rec["path"]] = stats["paths"].get(rec["path"], 0) + 1
            if not rec["ok"]:
                key = rec["error"].split(":")[0][:80]
                stats["errors"][key] = stats["errors"].get(key, 0) + 1
                if len(stats["first_errors"]) < 50:
                    stats["first_errors"].append({"cycle": k, "t": round(time.time() - started, 1),
                                                  "error": rec["error"]})
            window.append(rec)
            if stats["cycles"] % a.report_every == 0:
                good = [w for w in window if w["ok"]]
                rep = {"t_s": round(time.time() - started, 1), "cycles": stats["cycles"], "ok": stats["ok"],
                       "failed": stats["failed"], "window": len(window), "window_failed": len(window) - len(good),
                       # creates of the window that found no warm VM (the soak's p95 is theirs)
                       "window_cold": sum(1 for w in window if w.get("path") == "cold")}
                for f in ("create_ms", "exec_ms", "files_ms", "delete_ms", "total_ms"):
                    vals = [w[f] for w in good]
                    if vals:
                        rep[f + "_median"] = round(statistics.median(vals), 1)
                        rep[f + "_p95"] = pct(vals, 0.95)
                # by path (since 2026-11-07 21:10): with half the creates cold, the medians above mix two kinds of
                # sandbox, and a change in the cold share moved them
                for path in ("warm", "cold"):
                    for f in ("create_ms", "exec_ms"):
                        vals = [w[f] for w in good if w.get("path") == path]
                        if vals:
                            rep[f"{f}_median_{path}"] = round(statistics.median(vals), 1)
                reports.append(rep)
                print(json.dumps(rep), flush=True)
                window.clear()

    counter = iter(range(10 ** 9))

    def worker():
        while time.time() < deadline:
            k = next(counter)
            if a.cycles and k >= a.cycles:
                return
            cycle(k)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(a.concurrency)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    out = {"started_utc": time.strftime("%FT%TZ", time.gmtime(started)),
           "finished_utc": time.strftime("%FT%TZ", time.gmtime()), "template": a.template,
           "concurrency": a.concurrency, "summary": stats, "reports": reports}
    print(json.dumps({"final": {k: v for k, v in stats.items() if k != "first_errors"}}), flush=True)
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=2)
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

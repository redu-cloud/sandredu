#!/usr/bin/env python3
"""Exec latency on a running sandbox: one sandbox, then N commands in a row, each timed from the API request to the
response (client wall clock), next to the timings the service reports.

Runs against a real sandredu API (Keystone token from clouds.yaml, endpoint from the catalog). The token is fetched
once before the loop, as an SDK client would. The sandbox is created (not timed) and deleted at the end.

Usage: measure_exec.py --template ubuntu-node --iterations 200 [--command "true"] [--out file.json]
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import statistics
import time

import openstack


def pct(v, p):
    v = sorted(v)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node")
    ap.add_argument("--iterations", type=int, default=200)
    ap.add_argument("--command", default="true", help="command run each time (shell words)")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    started_utc = time.strftime("%FT%TZ", time.gmtime())

    conn = openstack.connect(cloud=a.cloud)
    sess = conn.session
    ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
    sess.get_token()
    hdr = {"OpenStack-API-Version": "sandbox 1.0"}
    argv = shlex.split(a.command)

    def call(method, path, body=None, ok=(200, 201, 204)):
        r = sess.request(ep + path, method, json=body, headers=hdr, raise_exc=False)
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:400]}")
        return r.json() if r.content else None

    sb = call("POST", "/v1/sandboxes", {"template": a.template})["sandbox"]
    records = []
    try:
        for i in range(a.iterations):
            t0 = time.perf_counter()
            r = call("POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": argv, "timeout_ms": 30000})
            ms = round((time.perf_counter() - t0) * 1000, 2)
            records.append({"i": i, "ok": r.get("exit_code") == 0, "exec_ms": ms, "server_exec": r.get("timings"),
                            "guest_cmd_ms": r.get("duration_ms")})
    finally:
        call("DELETE", f"/v1/sandboxes/{sb['id']}")

    good = [r["exec_ms"] for r in records if r["ok"]]
    guest = [r["guest_cmd_ms"] for r in records if r["ok"] and isinstance(r.get("guest_cmd_ms"), (int, float))]
    summary = {"n": len(records), "ok": len(good), "failed": len(records) - len(good)}
    if good:
        summary.update({"median_ms": round(statistics.median(good), 2), "p95_ms": round(pct(good, 0.95), 2),
                        "p99_ms": round(pct(good, 0.99), 2), "min_ms": round(min(good), 2),
                        "max_ms": round(max(good), 2)})
    if guest:
        summary["median_guest_cmd_ms"] = round(statistics.median(guest), 2)
    out = {"started_utc": started_utc, "finished_utc": time.strftime("%FT%TZ", time.gmtime()), "endpoint": ep,
           "template": a.template, "command": a.command, "sandbox": sb["id"], "host": sb.get("host"),
           "summary": summary, "records": records}
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=1)
    print(json.dumps(summary))
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

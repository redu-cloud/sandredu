#!/usr/bin/env python3
"""Create to first command, measured the way the ComputeSDK benchmark does it: wall clock from the create request
to the first command (`node -v`) succeeding, one sandbox at a time, N iterations.

Runs against a real sandredu API (Keystone token from clouds.yaml, endpoint from the catalog). Like an SDK client,
it gets a token once before the loop; the token cost is not in each iteration (it is not in ComputeSDK's either,
inferred: their harness creates the provider client before timing).

Between iterations it deletes the sandbox (not timed) and, with --wait-warm, waits until the service holds a warm VM
again, so each create meets the warm set as designed (P1: create = claim a restored, paused VM). Each record notes
the path the service took (warm or cold) from the response.

With --wait-settled it also waits until no warm VM is being built: claims refill the warm set at once (since
140e16e), so without it a create and its first command share the host with the refill of the previous one.

Usage: measure_first_command.py --template ubuntu-node --iterations 100 [--wait-warm | --wait-settled] [--out f.json]
       [--network <network id>]: every create on that network (`network_id`, a network of the caller's), which
       takes a warm VM with [api] warm_network_attach on (docs/warm-networks.md); each record's
       `server_create.network` then says what the move cost
Each one-at-a-time record also has `start_unix` and `delete_unix`: the wall clock of its create's start and of its
delete request, to line records up with the services' logs (Neutron's, the agent's).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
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
    ap.add_argument("--iterations", type=int, default=100)
    ap.add_argument("--wait-warm", action="store_true")
    ap.add_argument("--wait-settled", action="store_true",
                    help="before each create, wait until no warm VM is being built (the earlier creates' refills "
                         "done), for numbers of a quiet host; without it creates overlap the refills, as in use")
    ap.add_argument("--command", default="node -v")
    ap.add_argument("--network", default="",
                    help="network_id of every create (a network of the caller's); default: the cloud's sandbox network")
    ap.add_argument("--gap-s", type=float, default=0.0,
                    help="seconds to wait before each create, after any --wait-warm or --wait-settled wait: the work "
                         "the previous create and delete left in the background (port deletes off the delete's path, "
                         "the port pool's refills, Neutron's port status updates) then ends before the next create "
                         "(not with --burst)")
    ap.add_argument("--out", default="")
    ap.add_argument("--burst", type=int, default=0,
                    help="N concurrent creates at once (after N warm VMs are ready), repeated --iterations times")
    a = ap.parse_args()
    started_utc = time.strftime("%FT%TZ", time.gmtime())

    conn = openstack.connect(cloud=a.cloud)
    sess = conn.session
    ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
    sess.get_token()   # authenticate once, as an SDK client would
    hdr = {"OpenStack-API-Version": "sandbox 1.0"}
    argv = a.command.split()
    create = {"template": a.template, **({"network_id": a.network} if a.network else {})}

    def call(method, path, body=None, ok=(200, 201, 204)):
        r = sess.request(ep + path, method, json=body, headers=hdr, raise_exc=False)
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:400]}")
        return r.json() if r.content else None

    tid = next(t["id"] for t in call("GET", "/v1/templates")["templates"]
               if a.template in (t["name"], t["id"]))

    def warm_count():
        hosts = call("GET", "/v1/hosts")["hosts"]
        return sum(n for h in hosts for k, n in (h.get("warm") or {}).items() if k.startswith(tid + ":"))

    def settled():
        # a warm VM of the template is ready and no warm VM of any template is being built
        hosts = call("GET", "/v1/hosts")["hosts"]
        building = sum(n for h in hosts for n in (h.get("warm_building") or {}).values())
        ready = sum(n for h in hosts for k, n in (h.get("warm") or {}).items() if k.startswith(tid + ":"))
        return ready > 0 and building == 0

    records = []
    if a.burst:
        import threading

        for rnd in range(a.iterations):
            t_wait = time.monotonic()
            while (warm_now := warm_count()) < a.burst and time.monotonic() - t_wait < 300:
                time.sleep(0.5)
            # the round starts anyway after 300 s: record how many warm VMs it met
            round_info = {"round": rnd, "warm_at_start": warm_now,
                          "waited_s": round(time.monotonic() - t_wait, 1),
                          "started_utc": time.strftime("%FT%TZ", time.gmtime())}
            if warm_now < a.burst:
                print(json.dumps({"warning": "round starts with fewer warm VMs than creates", **round_info}),
                      flush=True)
            barrier = threading.Barrier(a.burst)
            out: list = [None] * a.burst

            def one(k):
                barrier.wait()
                t0 = time.perf_counter()
                sb = None
                try:
                    sb = call("POST", "/v1/sandboxes", create)["sandbox"]
                    t1 = time.perf_counter()
                    r = call("POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": argv, "timeout_ms": 30000})
                    t2 = time.perf_counter()
                    out[k] = {"i": rnd * a.burst + k, "ok": r.get("exit_code") == 0, "path": sb["timings"]["path"],
                              "create_ms": round((t1 - t0) * 1000, 2), "first_cmd_ms": round((t2 - t1) * 1000, 2),
                              "total_ms": round((t2 - t0) * 1000, 2), "id": sb["id"],
                              "server_create": sb.get("timings"), "server_exec": r.get("timings"),
                              "guest_cmd_ms": r.get("duration_ms")}
                except Exception as e:  # noqa: BLE001
                    # keep the id of a sandbox that was made, so it is deleted like the others (a 429 on the exec
                    # left one running on 2026-11-07, holding the room a warm VM needed)
                    out[k] = {"i": rnd * a.burst + k, "ok": False, "path": (sb or {}).get("timings", {}).get("path"),
                              "error": str(e)[:300], "id": (sb or {}).get("id"),
                              "create_ms": 0, "first_cmd_ms": 0, "total_ms": 0}

            th = [threading.Thread(target=one, args=(k,)) for k in range(a.burst)]
            [t.start() for t in th]
            [t.join() for t in th]
            for rec in out:
                rec.update(round_info)
                records.append(rec)
                print(json.dumps({k: rec.get(k) for k in ("i", "ok", "path", "create_ms", "first_cmd_ms",
                                                          "total_ms", "warm_at_start")}), flush=True)
                if rec.get("id"):
                    call("DELETE", f"/v1/sandboxes/{rec['id']}")
    for i in range(0 if a.burst else a.iterations):
        if a.wait_settled:
            t_wait = time.monotonic()
            while not settled() and time.monotonic() - t_wait < 120:
                time.sleep(0.2)
        elif a.wait_warm:
            t_wait = time.monotonic()
            while warm_count() == 0 and time.monotonic() - t_wait < 120:
                time.sleep(0.2)
        if a.gap_s:
            time.sleep(a.gap_s)
        t_wall = time.time()        # the create's start on the wall clock, to line records up with the services' logs
        t0 = time.perf_counter()
        sb = call("POST", "/v1/sandboxes", create)["sandbox"]
        t1 = time.perf_counter()
        try:
            r = call("POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": argv, "timeout_ms": 30000})
        except Exception:
            call("DELETE", f"/v1/sandboxes/{sb['id']}")
            raise
        t2 = time.perf_counter()
        ok = r.get("exit_code") == 0 and r.get("stdout", "").startswith("v")
        rec = {"i": i, "ok": ok, "path": (sb.get("timings") or {}).get("path"),
               "create_ms": round((t1 - t0) * 1000, 2), "first_cmd_ms": round((t2 - t1) * 1000, 2),
               "total_ms": round((t2 - t0) * 1000, 2), "server_create": sb.get("timings"),
               "server_exec": r.get("timings"), "guest_cmd_ms": r.get("duration_ms"),
               "stdout": r.get("stdout", "").strip(), "id": sb["id"],   # for tools/warm_age_vs_latency.py
               "start_unix": round(t_wall, 3)}
        records.append(rec)
        print(json.dumps({k: rec[k] for k in ("i", "ok", "path", "create_ms", "first_cmd_ms", "total_ms")}),
              flush=True)
        rec["delete_unix"] = round(time.time(), 3)
        call("DELETE", f"/v1/sandboxes/{sb['id']}")

    def summary(sel, name):
        # n counts every attempt; the timing statistics are over the successful ones only.
        good = [r for r in sel if r.get("ok")]
        tot = [r["total_ms"] for r in good]
        base = {"name": name, "n": len(sel), "ok": len(good), "failed": len(sel) - len(good)}
        if not tot:
            return base
        return {**base, "median_ms": round(statistics.median(tot), 1), "p95_ms": round(pct(tot, 0.95), 1),
                "min_ms": round(min(tot), 1), "max_ms": round(max(tot), 1),
                "median_create_ms": round(statistics.median([r["create_ms"] for r in good]), 1),
                "median_first_cmd_ms": round(statistics.median([r["first_cmd_ms"] for r in good]), 1)}

    # Files written before 2026-11-07 02:45 UTC have only "started_utc", and it holds the finish time.
    out = {"started_utc": started_utc, "finished_utc": time.strftime("%FT%TZ", time.gmtime()),
           "endpoint": ep, "template": a.template, "network": a.network or None, "gap_s": a.gap_s,
           "command": a.command, "wait_warm": a.wait_warm, "wait_settled": a.wait_settled, "burst": a.burst,
           "summary": [summary(records, "all"), summary([r for r in records if r["path"] == "warm"], "warm"),
                       summary([r for r in records if r["path"] == "cold"], "cold")],
           "records": records}
    print(json.dumps(out["summary"], indent=2))
    if a.out:
        with open(a.out, "w") as f:
            json.dump(out, f, indent=2, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())

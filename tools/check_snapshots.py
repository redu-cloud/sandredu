#!/usr/bin/env python3
"""User snapshots and fork end to end (decision D14), through the API as a project member would.

In sandbox A: a file on its disk, and a counter process that writes to /tmp (a tmpfs: memory only) every second.
A snapshot of A; A goes on. Sandbox B from the snapshot: the file is there, the counter's value is there and still
going up (the process came along in memory), the same boot (boot_id), its own network (a fetch through its own
egress), its own disk (a file written in B is not in A). A fork of A, C: the same checks. The snapshot deleted: B and
C go on. Times every step; deletes everything it made.

Prints one JSON line with every check and `ok`.
Usage: check_snapshots.py [--template ubuntu-node-v2]
"""
from __future__ import annotations

import argparse
import json
import time

import openstack

from sandredu.client import Client

COUNTER = "nohup sh -c 'i=0; while true; do i=$((i+1)); echo $i > /tmp/counter; sleep 1; done' >/dev/null 2>&1 &"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--template", default="ubuntu-node-v2")
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    checks: dict[str, object] = {}
    times: dict[str, float] = {}
    made: list[str] = []
    snap_id = None

    def sh(sid: str, command: str, timeout_ms: int = 30000) -> str:
        r = c.sandbox_exec(sid, ["sh", "-c", command], timeout_ms=timeout_ms)
        if r.get("exit_code") != 0:
            raise RuntimeError(f"{command!r} in {sid}: exit {r.get('exit_code')}: {r.get('stderr')}")
        return (r.get("stdout") or "").strip()

    def timed(name: str, fn):
        t0 = time.monotonic()
        out = fn()
        times[name] = round(time.monotonic() - t0, 3)
        return out

    def counter(sid: str) -> int:
        return int(sh(sid, "cat /tmp/counter") or 0)

    try:
        a_sb = timed("create_a", lambda: c.sandbox_create(a.template, timeout_s=1800, name="snap-check-a"))
        made.append(a_sb["id"])
        A = a_sb["id"]
        sh(A, "echo from-a > /root/state.txt; " + COUNTER)
        time.sleep(3)
        a_before = counter(A)
        boot_a = sh(A, "cat /proc/sys/kernel/random/boot_id")
        snap = timed("snapshot", lambda: c.request("POST", f"/v1/sandboxes/{A}/snapshots",
                                                    json={"name": "snap-check"})["snapshot"])
        snap_id = snap["id"]
        checks["snapshot"] = {k: snap.get(k) for k in ("status", "size_bytes", "vcpus", "memory_mb", "engine")}
        a_after = counter(A)
        time.sleep(2)
        checks["a_goes_on"] = counter(A) > a_after >= a_before
        b_sb = timed("create_b_from_snapshot", lambda: c.request("POST", "/v1/sandboxes",
                                                                 json={"snapshot": snap_id, "name": "snap-check-b",
                                                                       "timeout_s": 1800})["sandbox"])
        made.append(b_sb["id"])
        B = b_sb["id"]
        checks["b_path"] = (b_sb.get("timings") or {}).get("path")
        checks["b_file"] = sh(B, "cat /root/state.txt") == "from-a"
        b1 = counter(B)
        time.sleep(2)
        b2 = counter(B)
        checks["b_counter"] = {"at_snapshot_at_least": a_after, "b_first": b1, "b_two_seconds_later": b2}
        checks["b_process_came_along"] = b1 >= a_before and b2 > b1
        checks["b_same_boot"] = sh(B, "cat /proc/sys/kernel/random/boot_id") == boot_a
        checks["b_network"] = "Origin: Ubuntu" in sh(
            B, "wget -q -O - http://archive.ubuntu.com/ubuntu/dists/noble/Release 2>/dev/null | head -c 60 || "
               "curl -s -m 20 http://archive.ubuntu.com/ubuntu/dists/noble/Release | head -c 60", 60000)
        sh(B, "echo only-in-b > /root/b.txt")
        checks["disks_apart"] = sh(A, "test -e /root/b.txt && echo yes || echo no") == "no"
        fork = timed("fork", lambda: c.request("POST", f"/v1/sandboxes/{A}/action",
                                               json={"action": "fork", "name": "snap-check-c", "timeout_s": 1800}))
        C = fork["sandbox"]["id"]
        made.append(C)
        checks["fork_result"] = fork.get("result")
        checks["c_file"] = sh(C, "cat /root/state.txt") == "from-a"
        c1 = counter(C)
        time.sleep(2)
        checks["c_process_came_along"] = counter(C) > c1 > 0
        checks["fork_left_no_snapshot"] = [s["id"] for s in c.request("GET", "/v1/snapshots")["snapshots"]] == [snap_id]
        timed("delete_snapshot", lambda: c.request("DELETE", f"/v1/snapshots/{snap_id}"))
        snap_id = None
        checks["b_and_c_go_on"] = all(c.sandbox_get(s)["status"] == "running" for s in (B, C)) and \
            counter(B) > b2
        checks["snapshots_after"] = len(c.request("GET", "/v1/snapshots")["snapshots"])
    except Exception as e:  # noqa: BLE001
        checks["error"] = f"{type(e).__name__}: {e}"
    finally:
        if snap_id:
            try:
                c.request("DELETE", f"/v1/snapshots/{snap_id}")
            except Exception as e:  # noqa: BLE001
                checks["cleanup_snapshot"] = f"failed: {e}"
        for sid in made:
            try:
                c.sandbox_delete(sid)
            except Exception as e:  # noqa: BLE001
                checks[f"cleanup_{sid}"] = f"failed: {e}"
    keys = ["a_goes_on", "b_file", "b_process_came_along", "b_same_boot", "b_network", "disks_apart", "c_file",
            "c_process_came_along", "fork_left_no_snapshot", "b_and_c_go_on"]
    ok = "error" not in checks and all(checks.get(k) is True for k in keys) and checks.get("snapshots_after") == 0
    print(json.dumps({"ok": ok, "template": a.template, "seconds": times, "checks": checks}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

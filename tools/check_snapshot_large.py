#!/usr/bin/env python3
"""A snapshot of a sandbox whose memory alone is past 2 GiB (the review of d3b45e6, finding 1), through the API.

A template with the images of an existing one at --memory MiB (no warm VMs: --memory of guest memory each), a sandbox
from it with a file on its disk, a snapshot of it: its row available with size_bytes past 2**31 - 1 (a 32-bit column
refused that, and the row stayed `creating`). The sandbox deleted, then one made from the snapshot: the file is there.
Deletes everything it made, and reports any snapshot row left behind.

Prints one JSON line with every check and `ok`.
Usage: check_snapshot_large.py [--template ubuntu-node-v2] [--memory 2304]
"""
from __future__ import annotations

import argparse
import json
import time

import openstack

from sandredu.client import Client

INT32_MAX = 2 ** 31 - 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--memory", type=int, default=2304)
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    checks: dict[str, object] = {}
    times: dict[str, float] = {}
    made: list[str] = []
    snap_id = tpl_id = None

    def sh(sid: str, command: str) -> str:
        r = c.sandbox_exec(sid, ["sh", "-c", command], timeout_ms=30000)
        if r.get("exit_code") != 0:
            raise RuntimeError(f"{command!r}: exit {r.get('exit_code')}: {r.get('stderr')}")
        return (r.get("stdout") or "").strip()

    try:
        base = next(t for t in c.template_list() if t["name"] == a.template or t["id"] == a.template)
        body = {k: base.get(k) for k in ("engine", "rootfs_image_id", "kernel_image_id", "boot_args", "warmup",
                                          "vcpus", "disk_gb") if base.get(k) is not None}
        tpl = c.request("POST", "/v1/templates", json={**body, "name": f"large-snap-check-{int(time.time())}",
                                                       "memory_mb": a.memory, "extra": {"warm": 0}})["template"]
        tpl_id = tpl["id"]
        t0 = time.monotonic()
        while c.request("GET", f"/v1/templates/{tpl_id}")["template"].get("status") != "active":
            if time.monotonic() - t0 > 600:
                raise RuntimeError("the template did not become active in 600 s")
            time.sleep(5)
        times["template_active"] = round(time.monotonic() - t0, 1)
        t0 = time.monotonic()
        sb = c.sandbox_create(tpl_id, timeout_s=1800, name="large-snap-check")
        times["create"] = round(time.monotonic() - t0, 1)
        made.append(sb["id"])
        checks["guest_memtotal_mb"] = int(sh(sb["id"], "awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo"))
        sh(sb["id"], "echo large-snapshot > /root/marker.txt")
        t0 = time.monotonic()
        st = c.request("POST", f"/v1/sandboxes/{sb['id']}/snapshots", json={"name": "large-snap-check"}, ok=(201, 500))
        times["snapshot"] = round(time.monotonic() - t0, 1)
        snap = (st or {}).get("snapshot") or {}
        snap_id = snap.get("id")
        checks["snapshot"] = {k: snap.get(k) for k in ("status", "size_bytes", "memory_mb")} if snap else st
        checks["size_past_int32"] = isinstance(snap.get("size_bytes"), int) and snap["size_bytes"] > INT32_MAX
        if snap.get("status") == "available":
            c.sandbox_delete(sb["id"])
            made.remove(sb["id"])
            t0 = time.monotonic()
            child = c.request("POST", "/v1/sandboxes", json={"snapshot": snap_id, "timeout_s": 900,
                                                             "name": "large-snap-child"})["sandbox"]
            times["create_from_snapshot"] = round(time.monotonic() - t0, 1)
            made.append(child["id"])
            checks["child_has_the_file"] = sh(child["id"], "cat /root/marker.txt") == "large-snapshot"
    except Exception as e:  # noqa: BLE001
        checks["error"] = f"{type(e).__name__}: {e}"
    finally:
        for sid in list(made):
            try:
                c.sandbox_delete(sid)
            except Exception as e:  # noqa: BLE001
                checks[f"cleanup_{sid}"] = f"failed: {e}"
        if snap_id:
            try:
                c.request("DELETE", f"/v1/snapshots/{snap_id}")
            except Exception as e:  # noqa: BLE001
                checks["cleanup_snapshot"] = f"failed: {e}"
        try:
            checks["snapshot_rows_left"] = [(s["id"], s["status"]) for s in c.request("GET", "/v1/snapshots")["snapshots"]]
        except Exception as e:  # noqa: BLE001
            checks["snapshot_rows_left"] = f"unknown: {e}"
        if tpl_id:
            try:
                c.request("DELETE", f"/v1/templates/{tpl_id}")
            except Exception as e:  # noqa: BLE001
                checks["cleanup_template"] = f"failed: {e}"
    ok = ("error" not in checks and checks.get("size_past_int32") is True and checks.get("child_has_the_file") is True
          and checks.get("snapshot_rows_left") == [])
    print(json.dumps({"ok": ok, "memory_mb": a.memory, "seconds": times, "checks": checks}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""The parent's guest events after a snapshot (the review of d3b45e6, finding 4), through the API as a project member.

A sandbox runs a marked command and its guest reports it (`guest` `proc.exec`: the control, that events reach the
log at all); a snapshot of it is taken; it runs a second marked command. Does the guest's report of the second reach
the parent's log? Firecracker resets the guest's vsock transport when it writes a snapshot, and the guest then closes
the event stream: before the fix nothing opened it again. Also: whether a sandbox made from the snapshot reports its
own commands. Deletes everything it made.

Prints one JSON line with every check and `ok`.
Usage: check_snapshot_events.py [--template ubuntu-node-v2]
"""
from __future__ import annotations

import argparse
import json
import time
import uuid

import openstack

from sandredu.client import Client


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--wait", type=float, default=5.0, help="seconds to wait for a guest event to reach the log")
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    checks: dict[str, object] = {}
    made: list[str] = []
    snap_id = None
    tag = uuid.uuid4().hex[:8]

    def run(sid: str, marker: str) -> None:
        r = c.sandbox_exec(sid, ["/bin/echo", marker], timeout_ms=10000)
        if r.get("exit_code") != 0:
            raise RuntimeError(f"echo in {sid}: exit {r.get('exit_code')}")

    def reported(sid: str, marker: str) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < a.wait:
            for e in c.sandbox_events_all(sid):
                if e.get("source") == "guest" and e.get("kind") == "proc.exec" and marker in json.dumps(e, default=str):
                    return True
            time.sleep(0.5)
        return False

    def engine_records(sid: str, kind: str) -> int:
        return sum(1 for e in c.sandbox_events_all(sid) if e.get("source") == "engine" and e.get("kind") == kind)

    try:
        sb = c.sandbox_create(a.template, timeout_s=900, name="snap-events-check")
        made.append(sb["id"])
        A = sb["id"]
        run(A, f"before-snapshot-{tag}")
        checks["control_reported_before_the_snapshot"] = reported(A, f"before-snapshot-{tag}")
        snap = c.request("POST", f"/v1/sandboxes/{A}/snapshots", json={"name": "snap-events-check"})["snapshot"]
        snap_id = snap["id"]
        checks["snapshot_status"] = snap.get("status")
        run(A, f"after-snapshot-{tag}")
        checks["parent_reported_after_the_snapshot"] = reported(A, f"after-snapshot-{tag}")
        checks["parent_events_unavailable_records"] = engine_records(A, "guest.events_unavailable")
        child = c.request("POST", "/v1/sandboxes", json={"snapshot": snap_id, "name": "snap-events-child",
                                                         "timeout_s": 900})["sandbox"]
        made.append(child["id"])
        run(child["id"], f"in-child-{tag}")
        checks["child_reported"] = reported(child["id"], f"in-child-{tag}")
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
    keys = ["control_reported_before_the_snapshot", "parent_reported_after_the_snapshot", "child_reported"]
    ok = "error" not in checks and all(checks.get(k) is True for k in keys)
    print(json.dumps({"ok": ok, "template": a.template, "checks": checks}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

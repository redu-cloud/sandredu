#!/usr/bin/env python3
"""Check that an exec longer than a minute comes back through the deployed API (load balancers and uWSGI's HTTP
router have 60 s defaults). Creates a sandbox, runs `sleep <seconds>` with a deadline 60 s longer, prints one JSON
line with the HTTP status, the time it took and the exit code, then deletes the sandbox.

Usage: check_long_exec.py [--template ubuntu-node-v2] [--seconds 75]
"""

from __future__ import annotations

import argparse
import json
import os
import time

import openstack


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--seconds", type=int, default=75)
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    s = conn.session
    ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
    sid = s.post(ep + "/v1/sandboxes", json={"template": a.template}).json()["sandbox"]["id"]
    out = {"endpoint": ep, "seconds": a.seconds}
    try:
        t = time.perf_counter()
        r = s.post(ep + f"/v1/sandboxes/{sid}/exec", raise_exc=False, timeout=a.seconds + 120,
                   json={"argv": ["sleep", str(a.seconds)], "timeout_ms": (a.seconds + 60) * 1000})
        out["took_s"] = round(time.perf_counter() - t, 1)
        out["status"] = r.status_code
        try:
            body = r.json()
            out["exit_code"] = body.get("exit_code")
            out["errors"] = body.get("errors")
        except ValueError:
            out["body"] = r.text[:300]
    except Exception as e:  # noqa: BLE001 - a dropped connection is a result here
        out["error"] = f"{type(e).__name__}: {e}"[:300]
        out["took_s"] = round(time.perf_counter() - t, 1)
    finally:
        s.delete(ep + f"/v1/sandboxes/{sid}", raise_exc=False)
    out["ok"] = out.get("status") == 200 and out.get("exit_code") == 0
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

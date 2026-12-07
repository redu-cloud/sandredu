"""By hand, in the test VM: a disabled host's warm VMs are not claimed (course cloud finding, 2026-11-14): disable
the host, create 1 s and 6 s later, enable it again. Prints one JSON line."""
import json
import time

import openstack
from sandredu.client import APIError, Client

conn = openstack.connect(cloud="kolla-admin")
c = Client(conn.session)
host = c.request("GET", "/v1/hosts")["hosts"][0]
out = {"host": host["name"], "warm_before": host.get("warm")}
made = []


def create():
    t0 = time.monotonic()
    try:
        sb = c.sandbox_create("ubuntu-node-v2")
        made.append(sb["id"])
        return {"status": 201, "path": (sb.get("timings") or {}).get("path"), "host": sb.get("host"),
                "ms": round((time.monotonic() - t0) * 1000, 1)}
    except APIError as e:
        return {"status": e.status, "detail": json.dumps(e.body)[:200], "ms": round((time.monotonic() - t0) * 1000, 1)}


try:
    c.request("PATCH", f"/v1/hosts/{host['name']}", json={"disabled": True})
    t0 = time.monotonic()
    time.sleep(1)
    out["after_1s"] = create()
    time.sleep(max(0.0, 6 - (time.monotonic() - t0)))
    out["after_6s"] = create()
finally:
    c.request("PATCH", f"/v1/hosts/{host['name']}", json={"disabled": False})
    for sid in made:
        c.sandbox_delete(sid)
out["ok"] = all(out.get(k, {}).get("path") != "warm" for k in ("after_1s", "after_6s"))
print(json.dumps(out))

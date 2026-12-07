#!/usr/bin/env python3
"""Minimal sandredu client: Keystone auth from clouds.yaml (keystoneauth session), endpoint from the catalog
(service type `sandbox`). Used for manual checks and for the create-to-first-command measurement.

    sbx.py template-create --name ubuntu-node --rootfs <glance id> --kernel <glance id> --warmup 'node -v'
    sbx.py create --template ubuntu-node
    sbx.py exec <sandbox id> -- node -v
    sbx.py events <sandbox id>
    sbx.py delete <sandbox id>
    sbx.py hosts
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import time

import openstack


class Client:
    def __init__(self, cloud: str | None = None):
        self.conn = openstack.connect(cloud=cloud or os.environ.get("OS_CLOUD", "kolla-admin"))
        self.sess = self.conn.session
        self.endpoint = self.conn.endpoint_for("sandbox", interface="public").rstrip("/")

    def req(self, method: str, path: str, body=None, raw: bytes | None = None, ok=(200, 201, 204)):
        kw = {"raise_exc": False, "headers": {"OpenStack-API-Version": "sandbox 1.0"}}
        if body is not None:
            kw["json"] = body
        if raw is not None:
            kw["data"] = raw
        r = self.sess.request(self.endpoint + path, method, **kw)
        if r.status_code not in ok:
            raise SystemExit(f"{method} {path}: {r.status_code} {r.text[:800]}")
        if r.headers.get("Content-Type", "").startswith("application/json") and r.content:
            return r.json()
        return r.content

    def create(self, template: str, **kw):
        return self.req("POST", "/v1/sandboxes", {"template": template, **kw})["sandbox"]

    def exec(self, sid: str, argv: list[str], **kw):
        return self.req("POST", f"/v1/sandboxes/{sid}/exec", {"argv": argv, **kw})

    def delete(self, sid: str):
        return self.req("DELETE", f"/v1/sandboxes/{sid}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("template-create")
    t.add_argument("--name", required=True)
    t.add_argument("--rootfs", required=True)
    t.add_argument("--kernel", required=True)
    t.add_argument("--warmup", default="node -v")
    t.add_argument("--vcpus", type=int, default=1)
    t.add_argument("--memory-mb", type=int, default=512)
    t.add_argument("--public", action="store_true")
    t.add_argument("--warm", type=int, default=None, help="warm VMs per host (default seam)")
    sub.add_parser("templates")
    c = sub.add_parser("create")
    c.add_argument("--template", required=True)
    c.add_argument("--name")
    e = sub.add_parser("exec")
    e.add_argument("sid")
    e.add_argument("argv", nargs=argparse.REMAINDER)
    for n in ("show", "events", "delete"):
        p = sub.add_parser(n)
        p.add_argument("sid")
    sub.add_parser("list")
    sub.add_parser("hosts")
    a = ap.parse_args()
    cl = Client(a.cloud)
    if a.cmd == "template-create":
        out = cl.req("POST", "/v1/templates", {
            "name": a.name, "engine": "firecracker", "rootfs_image_id": a.rootfs, "kernel_image_id": a.kernel,
            "warmup": [shlex.split(a.warmup)], "vcpus": a.vcpus, "memory_mb": a.memory_mb,
            "visibility": "public" if a.public else "private",
            "extra": {"warm": a.warm} if a.warm is not None else None})
    elif a.cmd == "templates":
        out = cl.req("GET", "/v1/templates")
    elif a.cmd == "create":
        t0 = time.perf_counter()
        out = cl.create(a.template, name=a.name)
        out["client_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    elif a.cmd == "exec":
        argv = a.argv[1:] if a.argv[:1] == ["--"] else a.argv
        t0 = time.perf_counter()
        out = cl.exec(a.sid, argv)
        out["client_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    elif a.cmd == "show":
        out = cl.req("GET", f"/v1/sandboxes/{a.sid}")
    elif a.cmd == "events":
        out = cl.req("GET", f"/v1/sandboxes/{a.sid}/events")
    elif a.cmd == "delete":
        out = cl.delete(a.sid) or {"deleted": a.sid}
    elif a.cmd == "list":
        out = cl.req("GET", "/v1/sandboxes")
    elif a.cmd == "hosts":
        out = cl.req("GET", "/v1/hosts")
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Live check of file reads in parts (issue #12) against a deployed API: writes a file larger than one answer in the
guest, then (1) a plain GET must answer 413, (2) Range parts must answer 206 with Content-Range, (3) the Python
client's file_get must return the whole file with the guest's sha256. Prints one JSON line and deletes the sandbox.

Usage: check_file_ranges.py --template ubuntu-node-v4 [--mib 20]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time

import openstack

from sandredu.client import Client


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v4")
    ap.add_argument("--mib", type=int, default=20)
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    c = Client(conn.session)
    sid = c.sandbox_create(a.template)["id"]
    out: dict = {"template": a.template, "mib": a.mib}
    try:
        r = c.sandbox_exec(sid, ["/bin/sh", "-c", f"head -c {a.mib}M /dev/urandom > /root/big && "
                                                  "sha256sum /root/big | cut -d' ' -f1"])
        want = r["stdout"].strip()
        url = f"/v1/sandboxes/{sid}/files"
        plain = c.http.request(url, "GET", params={"path": "/root/big"}, raise_exc=False)
        out["plain_status"] = plain.status_code
        part = c.http.request(url, "GET", params={"path": "/root/big"}, raise_exc=False,
                              headers={"Range": "bytes=1000-1999"})
        out["part_status"] = part.status_code
        out["part_range"] = part.headers.get("Content-Range")
        out["part_bytes"] = len(part.content)
        t = time.perf_counter()
        data = c.file_get(sid, "/root/big")
        out["whole_s"] = round(time.perf_counter() - t, 2)
        out["whole_bytes"] = len(data)
        out["sha256_ok"] = hashlib.sha256(data).hexdigest() == want
    finally:
        c.sandbox_delete(sid)
    out["ok"] = (out.get("plain_status") == 413 and out.get("part_status") == 206 and out.get("part_bytes") == 1000
                 and out.get("sha256_ok") is True and out.get("whole_bytes") == a.mib << 20)
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

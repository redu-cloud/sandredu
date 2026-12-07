#!/usr/bin/env python3
"""Live check that a sandbox cannot reach link-local addresses (the cloud metadata service at 169.254.169.254)
through the egress proxy, by address or by a name that resolves there (nip.io), while DNS and HTTPS still work.
Prints one JSON line, deletes the sandbox.

Usage: check_egress_local.py [--template ubuntu-node-v2] [--site https://pypi.org/simple/]
"""

from __future__ import annotations

import argparse
import json
import os

import openstack

from sandredu.client import Client

CURL = "curl -s -o /dev/null -m 5 -w '%{http_code}' "


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--site", default="https://pypi.org/simple/")
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    sid = c.sandbox_create(a.template)["id"]
    out: dict = {"template": a.template}
    try:
        for key, cmd in (("metadata", CURL + "http://169.254.169.254/openstack/latest/meta_data.json"),
                         # the same through a name: nip.io's wildcard DNS answers 169.254.169.254 for this name, so
                         # the proxy's name check must refuse the address it resolves to (review, 2026-11-07)
                         ("metadata_by_name", CURL + "-H 'Host: 169.254.169.254.nip.io' http://1.1.1.1/"),
                         ("site", CURL + a.site),
                         ("dns", "getent hosts pypi.org | head -1")):
            r = c.sandbox_exec(sid, ["/bin/sh", "-c", cmd], timeout_ms=20000)
            out[key] = {"exit_code": r["exit_code"], "stdout": r["stdout"].strip()[:80]}
        kinds = [e for e in c.sandbox_events_all(sid) if e["kind"] == "egress.refused"]
        out["refused_records"] = [e["data"] for e in kinds]
    finally:
        c.sandbox_delete(sid)
    out["ok"] = (out["metadata"]["stdout"] in ("000", "") and out["metadata_by_name"]["stdout"] in ("000", "")
                 and out["site"]["stdout"] == "200" and bool(out["dns"]["stdout"]))
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

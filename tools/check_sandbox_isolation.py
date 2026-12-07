#!/usr/bin/env python3
"""Can one sandbox reach another on the sandbox network? Creates two sandboxes, listens on TCP 8080 in the second,
connects from the first to its address, prints what happened, deletes both. Exit 0: isolated (no connection);
exit 1: reachable. With --ids A B it uses two running sandboxes instead and leaves them (on several hosts: create
each while only its host is enabled, as in the three-PC test), and prints each one's host.
Usage: check_sandbox_isolation.py --template ubuntu-node-v2 [--cloud kolla-admin] [--ids A B]
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time

import openstack

SERVER = ("const s=require('net').createServer(c=>{c.end('hi\\n');s.close()});s.listen(8080);"
          "setTimeout(()=>process.exit(0),8000)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node")
    ap.add_argument("--ids", nargs=2, metavar=("A", "B"), help="two running sandboxes to use (not deleted)")
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    sess = conn.session
    ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")

    def call(method, path, body=None):
        r = sess.request(ep + path, method, json=body, raise_exc=False)
        return r.status_code, (r.json() if r.content else None)

    if a.ids:
        sa, sb = (call("GET", f"/v1/sandboxes/{i}")[1]["sandbox"] for i in a.ids)
    else:
        sa = call("POST", "/v1/sandboxes", {"template": a.template})[1]["sandbox"]
        sb = call("POST", "/v1/sandboxes", {"template": a.template})[1]["sandbox"]
    out: dict = {"a": sa.get("ip_address"), "b": sb.get("ip_address"),
                 "a_host": sa.get("host"), "b_host": sb.get("host")}
    try:
        srv = threading.Thread(target=lambda: out.__setitem__("server", call(
            "POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": ["node", "-e", SERVER], "timeout_ms": 15000})[1]))
        srv.start()
        time.sleep(1.5)
        client = ("const c=require('net').connect(8080,'%s');c.on('data',d=>{console.log('got',String(d).trim());"
                  "process.exit(0)});c.on('error',e=>{console.log('error',e.code);process.exit(2)});"
                  "setTimeout(()=>{console.log('timeout');process.exit(3)},4000)") % sb["ip_address"]
        st, r = call("POST", f"/v1/sandboxes/{sa['id']}/exec", {"argv": ["node", "-e", client], "timeout_ms": 10000})
        out["client"] = {"status": st, "exit_code": (r or {}).get("exit_code"), "stdout": (r or {}).get("stdout")}
        srv.join()
    finally:
        if not a.ids:
            call("DELETE", f"/v1/sandboxes/{sa['id']}")
            call("DELETE", f"/v1/sandboxes/{sb['id']}")
    reachable = out.get("client", {}).get("exit_code") == 0
    out["result"] = "REACHABLE" if reachable else "isolated"
    print(json.dumps(out, default=str))
    return 1 if reachable else 0


if __name__ == "__main__":
    raise SystemExit(main())

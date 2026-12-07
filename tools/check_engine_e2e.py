#!/usr/bin/env python3
"""End to end on one template through the API, for any engine: create a sandbox with rules, run a command (with
what the guest says about its CPU), write a file and read it back, DNS, an HTTPS site the egress rule allows and one
it refuses, the cloud metadata address refused, a command a rule refuses, delete. Prints one JSON line with every
check and `ok`; deletes the sandbox it made and nothing else.

Usage: check_engine_e2e.py --template ubuntu-node-qemu [--allowed pypi.org] [--refused github.com]
"""

from __future__ import annotations

import argparse
import json
import os
import time

import openstack

from sandredu.client import APIError, Client

CURL = "curl -s -o /dev/null -m 20 -w '%{http_code}' "


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", required=True)
    ap.add_argument("--allowed", default="pypi.org")
    ap.add_argument("--refused", default="github.com")
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    rules = [{"id": "no-reboot", "source": "api", "kind": "exec.request", "match": {"cmdline": "^reboot"},
              "action": "deny", "message": "no reboots here"},
             {"id": "egress-allowlist", "source": "net", "kind": "egress.connect",
              "match": {"host": "^(?!%s$)" % a.allowed.replace(".", "\\.")}, "action": "deny"}]
    out: dict = {"template": a.template}
    t0 = time.monotonic()
    sb = c.sandbox_create(a.template, metadata={"rules": rules})
    sid = sb["id"]
    out["create"] = {"ms": round((time.monotonic() - t0) * 1000, 1), "path": (sb.get("timings") or {}).get("path"),
                     "host": sb.get("host")}

    def run(cmd: str, timeout_ms: int = 30000) -> dict:
        t = time.monotonic()
        r = c.sandbox_exec(sid, ["/bin/sh", "-c", cmd], timeout_ms=timeout_ms)
        return {"exit_code": r["exit_code"], "stdout": r["stdout"].strip()[:160],
                "ms": round((time.monotonic() - t) * 1000, 1)}

    try:
        out["command"] = run("cat /proc/1/comm; uname -r; grep -m1 'model name' /proc/cpuinfo | cut -d: -f2-")
        data = os.urandom(64 * 1024)
        c.file_put(sid, "/root/e2e/blob.bin", data)
        out["files"] = {"put_get_equal": c.file_get(sid, "/root/e2e/blob.bin") == data,
                        "guest_size": run("stat -c %s /root/e2e/blob.bin")["stdout"]}
        out["dns"] = run(f"getent hosts {a.allowed} | head -1")
        out["allowed_site"] = run(CURL + f"https://{a.allowed}/")
        out["refused_site"] = run(CURL + f"https://{a.refused}/")
        out["metadata"] = run(CURL + "http://169.254.169.254/openstack/latest/meta_data.json")
        try:
            c.sandbox_exec(sid, ["reboot"])
            out["denied_command"] = {"status": 200}
        except APIError as e:
            out["denied_command"] = {"status": e.status}
        # a rule's refusal is `rule.deny` (the HTTPS site, the reboot); a link-local address is `egress.refused`
        # with reason local, noted at most once a minute (sandredu/shim/egress.py)
        ev = list(c.sandbox_events_all(sid))        # a generator: read it once (measured: counted only once)
        out["events"] = {k: sum(1 for e in ev if e["kind"] == k)
                         for k in ("egress.connect", "egress.refused", "exec.request", "rule.deny")}
        out["denied_hosts"] = sorted({e["data"]["host"] for e in ev
                                      if e["kind"] == "rule.deny" and e["data"].get("host")})
        out["refused_reasons"] = sorted({e["data"].get("reason") for e in ev if e["kind"] == "egress.refused"})
    finally:
        t = time.monotonic()
        c.sandbox_delete(sid)
        gone = None
        while time.monotonic() - t < 60:
            try:
                st = c.sandbox_get(sid).get("status")
                if st == "deleted":
                    gone = st
                    break
            except APIError as e:
                if e.status == 404:
                    gone = 404
                    break
            time.sleep(0.5)
        out["delete"] = {"gone": gone, "ms": round((time.monotonic() - t) * 1000, 1)}
    cmd = out["command"]
    out["ok"] = bool(cmd["exit_code"] == 0 and cmd["stdout"].startswith("sandredu-guest")
                     and out["files"]["put_get_equal"] and out["files"]["guest_size"] == str(len(data))
                     and out["dns"]["stdout"] and out["allowed_site"]["stdout"] not in ("000", "")
                     and out["refused_site"]["stdout"] in ("000", "") and out["metadata"]["stdout"] in ("000", "")
                     and out["denied_command"]["status"] == 403 and a.refused in out["denied_hosts"]
                     and "local" in out["refused_reasons"] and out["delete"]["gone"] is not None)
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

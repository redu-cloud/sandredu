#!/usr/bin/env python3
"""Live check that a recycled port's conntrack entries are gone before the pool can hand the port out again
([agent] rename_pool_ports, issue #20). Runs inside the test VM (sudo for OVS in Kolla's openvswitch_vswitchd).

1. a sandbox; its port and the port's conntrack zone (the key `ct-zone-<port>` on br-int, as ovn-controller keeps it);
2. a command in the guest holds a TCP connection out (through the owner's proxy, from the port's address) while the
   zone's entries are dumped: there must be some for the port's address;
3. the sandbox deleted while that connection is open; the time until the zone's key is gone (the agent hands the
   port out again only then, when renames are off);
4. the zone dumped again: no entry for the port's address may be left; and the port in Neutron (still a pool port
   without renames: no Neutron call was made).

Prints one JSON line per step and a summary; exits 1 when an entry outlives the key. Expect to adjust it on its first
run.

Usage: check_zone_flush.py [--template ubuntu-node-v2] [--target pypi.org] [--rounds 3]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import threading
import time

import openstack

from sandredu.client import APIError, Client

OVS = ["sudo", "podman", "exec", "openvswitch_vswitchd"]


def ovs(*args: str) -> str:
    return subprocess.run(OVS + list(args), capture_output=True, text=True, check=True).stdout.strip()


def zone_of(port_id: str) -> int | None:
    out = ovs("ovs-vsctl", "--if-exists", "get", "Bridge", "br-int", f"external_ids:ct-zone-{port_id}")
    return int(out.strip('"')) if out.strip('"').isdigit() else None


def entries(zone: int, ip: str) -> list[str]:
    """conntrack entries of `zone` that name `ip` (ovs-appctl reads the kernel's table by netlink)."""
    out = ovs("ovs-appctl", "dpctl/dump-conntrack", f"zone={zone}")
    return [line for line in out.splitlines() if re.search(r"=%s[,)]" % re.escape(ip), line)]


def say(step: str, **out) -> dict:
    print(json.dumps({"step": step, **out}), flush=True)
    return out


def one_round(c: Client, conn, template: str, target: str, hold_s: int) -> dict:
    sb = c.sandbox_create(template)
    sid, port, ip = sb["id"], sb.get("port_id"), sb.get("ip_address")
    out: dict = {"sandbox": sid, "port": port, "ip": ip}
    if not port or not ip:
        return say("no port on the sandbox", **out)
    zone = zone_of(port)
    out["zone"] = zone
    # TLS, as agents' traffic mostly is: the owner's proxy reads the name from the ClientHello, then connects out
    script = ("const s=require('tls').connect({host:%r,port:443,servername:%r});"
              "s.on('secureConnect',()=>console.log('up'));s.on('error',e=>console.log('error',e.code));"
              "setTimeout(()=>process.exit(0),%d)") % (target, target, hold_s * 1000)
    held: dict = {}

    def hold() -> None:
        try:
            held["result"] = c.sandbox_exec(sid, ["node", "-e", script], timeout_ms=(hold_s + 30) * 1000)
        except APIError as e:                       # the delete below ends it
            held["result"] = {"status": e.status}
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    before: list[str] = []
    for _ in range(40):                             # until the connection shows in the zone (10 s at most)
        time.sleep(0.25)
        if zone is not None:
            before = entries(zone, ip)
            if before:
                break
    out["entries_before"] = len(before)
    out["entry_example"] = before[0][:200] if before else None
    t0 = time.monotonic()
    c.sandbox_delete(sid)
    gone_s = None
    while time.monotonic() - t0 < 15:
        if zone_of(port) is None:
            gone_s = round(time.monotonic() - t0, 3)
            break
        time.sleep(0.01)
    out["key_gone_after_s"] = gone_s
    out["entries_after"] = len(entries(zone, ip)) if zone is not None else None
    p = conn.network.find_port(port)
    out["port_after"] = {"exists": p is not None, "device_owner": getattr(p, "device_owner", None),
                         "name": getattr(p, "name", None)}
    t.join(timeout=hold_s + 40)
    out["command"] = held.get("result", {}).get("status") or (held.get("result") or {}).get("exit_code")
    return say("round", **out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--target", default="pypi.org")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--hold-s", type=int, default=30)
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    c = Client(conn.session)
    rounds = [one_round(c, conn, a.template, a.target, a.hold_s) for _ in range(a.rounds)]
    bad = [r for r in rounds if r.get("entries_after")]
    summary = {"rounds": len(rounds), "with_entries_before": sum(1 for r in rounds if r.get("entries_before")),
               # a sandbox whose zone key is not there once it runs: the check would take "no key" for released
               # (review of rename_pool_ports, point 5)
               "no_zone_key_while_running": sum(1 for r in rounds if r.get("port") and r.get("zone") is None),
               "entries_left_after_key_gone": len(bad),
               "key_gone_after_s": [r.get("key_gone_after_s") for r in rounds]}
    print(json.dumps({"summary": summary}))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())

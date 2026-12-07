#!/usr/bin/env python3
"""Sandboxes in OpenStack networking, live, against a deployed cloud (credentials from clouds.yaml):

1. a network of the project's, with a router to the external network;
2. two sandboxes there with the project's default group: they reach each other (TCP 8080);
3. two with an egress-only group chosen at create (`security_groups`): they do not;
4. a port of the project's with a fixed IP and a group that lets TCP 8080 in, given at create (`port_id`): the
   sandbox has that address, and a floating IP on the port reaches the sandbox from this machine;
5. after that sandbox's delete the port is still there, unbound and free;
6. lists filtered by metadata, status and template, and paged with limit and marker.

Prints one JSON line with every check and `ok`; removes what it made.
Usage: check_network_integration.py --template ubuntu-node-v2 [--external public] [--router sandredu-router]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import threading
import time

import openstack

from sandredu.client import APIError, Client

SERVER = ("const s=require('net').createServer(c=>{c.end('hi\\n')});s.listen(8080);"
          "setTimeout(()=>process.exit(0),%d)")
CLIENT = ("const c=require('net').connect(8080,'%s');c.on('data',d=>{console.log('got',String(d).trim());"
          "process.exit(0)});c.on('error',e=>{console.log('error',e.code);process.exit(2)});"
          "setTimeout(()=>{console.log('timeout');process.exit(3)},4000)")
TAG = "network-integration-check"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--external", default="public")
    ap.add_argument("--router", default="sandredu-router")
    ap.add_argument("--cidr", default="10.252.0.0/24")
    ap.add_argument("--fixed-ip", default="10.252.0.50")
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    c = Client(conn.session)
    net = conn.network
    out: dict = {}
    made: dict = {"sandboxes": []}

    def create(name, **fields):
        sb = c.sandbox_create(a.template, name=name, metadata={"check": TAG, "pair": name[:-1]}, **fields)
        made["sandboxes"].append(sb["id"])
        return sb

    def serve(sb, seconds=12):
        t = threading.Thread(target=lambda: c.sandbox_exec(sb["id"], ["node", "-e", SERVER % (seconds * 1000)],
                                                           timeout_ms=(seconds + 5) * 1000), daemon=True)
        t.start()
        time.sleep(1.5)
        return t

    def reach(src, dst):
        srv = serve(dst, 8)
        r = c.sandbox_exec(src["id"], ["node", "-e", CLIENT % dst["ip_address"]], timeout_ms=10000)
        srv.join(15)
        return r["stdout"].strip()

    try:
        made["network"] = n = net.create_network(name="sandredu-check-own")
        made["subnet"] = sn = net.create_subnet(network_id=n.id, ip_version=4, cidr=a.cidr,
                                                 name="sandredu-check-own-v4")
        router = net.find_router(a.router, ignore_missing=False)
        net.add_interface_to_router(router, subnet_id=sn.id)
        made["router_if"] = (router, sn.id)
        made["sg_closed"] = closed = net.create_security_group(name="sandredu-check-closed",
                                                               description="egress only")
        made["sg_web"] = web = net.create_security_group(name="sandredu-check-web", description="tcp 8080 in")
        net.create_security_group_rule(security_group_id=web.id, direction="ingress", ethertype="IPv4",
                                       protocol="tcp", port_range_min=8080, port_range_max=8080,
                                       remote_ip_prefix="0.0.0.0/0")

        a1, a2 = create("default1", network_id=n.id), create("default2", network_id=n.id)
        out["default_group"] = {"ips": [a1["ip_address"], a2["ip_address"]], "a_to_b": reach(a1, a2)}
        b1 = create("closed1", network_id=n.id, security_groups=["sandredu-check-closed"])
        b2 = create("closed2", network_id=n.id, security_groups=[closed.id])
        out["chosen_closed_group"] = {"a_to_b": reach(b1, b2),
                                      "port_groups": net.get_port(b2["port_id"]).security_group_ids == [closed.id]}

        made["port"] = port = net.create_port(network_id=n.id, name="sandredu-check-port", security_group_ids=[web.id],
                                              fixed_ips=[{"subnet_id": sn.id, "ip_address": a.fixed_ip}])
        e = create("port1", port_id=port.id)
        bound = net.get_port(port.id)
        out["own_port"] = {"sandbox_ip": e["ip_address"], "sandbox_port": e["port_id"] == port.id,
                           "device_owner": bound.device_owner, "binding_host": bound.binding_host_id}
        ext = net.find_network(a.external, ignore_missing=False)
        made["fip"] = fip = net.create_ip(floating_network_id=ext.id, port_id=port.id)
        srv = serve(e, 15)
        got = ""
        t0 = time.monotonic()
        while time.monotonic() - t0 < 10 and not got:
            try:
                with socket.create_connection((fip.floating_ip_address, 8080), timeout=3) as s:
                    got = s.recv(64).decode().strip()
            except OSError as err:
                got = ""
                last = str(err)
                time.sleep(1)
        srv.join(20)
        out["floating_ip"] = {"address": fip.floating_ip_address, "got": got or last}

        c.sandbox_delete(e["id"])
        for _ in range(60):
            try:
                c.sandbox_get(e["id"])
                time.sleep(0.5)
            except APIError as err:
                if err.status == 404:
                    break
        made["sandboxes"].remove(e["id"])
        left = net.get_port(port.id)
        out["port_after_delete"] = {"exists": True, "device_id": left.device_id, "device_owner": left.device_owner,
                                    "binding_host": left.binding_host_id, "ip": left.fixed_ips[0]["ip_address"]}

        mine = {s["id"] for s in c.sandbox_list(metadata=f"check={TAG}")}
        pairs = {s["name"] for s in c.sandbox_list(metadata=["pair=default", f"check={TAG}"])}
        page = c.request("GET", "/v1/sandboxes", params={"metadata": f"check={TAG}", "limit": 2})
        nxt = page.get("sandboxes_links", [{}])[0].get("href", "")
        rest = c.request("GET", "/v1/sandboxes", params={"metadata": f"check={TAG}", "limit": 2,
                                                         "marker": page["sandboxes"][-1]["id"]})
        out["lists"] = {"by_metadata": len(mine), "by_two_metadata": sorted(pairs),
                        "running": len([s for s in c.sandbox_list(status="running", metadata=f"check={TAG}")]),
                        "by_template": len(c.sandbox_list(template=a.template, metadata=f"check={TAG}")),
                        "page_1": len(page["sandboxes"]), "next_link": "marker=" in nxt,
                        "page_2": len(rest["sandboxes"]),
                        "pages_disjoint": not ({s["id"] for s in page["sandboxes"]}
                                               & {s["id"] for s in rest["sandboxes"]})}
    except Exception as err:  # noqa: BLE001 - what was measured before it is still printed
        out["error"] = f"{type(err).__name__}: {err}"
    finally:
        for sid in made["sandboxes"]:
            try:
                c.sandbox_delete(sid)
            except APIError:
                pass
        for sid in made["sandboxes"]:                     # their ports go with them; groups are free only then
            for _ in range(60):
                try:
                    c.sandbox_get(sid)
                    time.sleep(0.5)
                except APIError:
                    break
        time.sleep(3)                                     # port deletes run off the delete's path
        if made.get("fip"):
            net.delete_ip(made["fip"])
        if made.get("port"):
            net.delete_port(made["port"])
        for key in ("sg_closed", "sg_web"):
            if made.get(key):
                try:
                    net.delete_security_group(made[key])
                except Exception as err:  # noqa: BLE001
                    out.setdefault("cleanup_errors", []).append(f"{key}: {err}")
        if made.get("router_if"):
            net.remove_interface_from_router(made["router_if"][0], subnet_id=made["router_if"][1])
        if made.get("network"):
            try:
                net.delete_network(made["network"])
            except Exception as err:  # noqa: BLE001
                out.setdefault("cleanup_errors", []).append(f"network: {err}")
    d, k, p, f, after = (out.get(x, {}) for x in ("default_group", "chosen_closed_group", "own_port", "floating_ip",
                                                   "port_after_delete"))
    lists = out.get("lists", {})
    out["ok"] = bool(d.get("a_to_b") == "got hi" and k.get("a_to_b") == "timeout" and k.get("port_groups")
                     and p.get("sandbox_ip") == a.fixed_ip and p.get("sandbox_port")
                     and p.get("device_owner") == "sandredu:user-port" and f.get("got") == "hi"
                     and after.get("device_id") == "" and after.get("device_owner") == ""
                     and not after.get("binding_host") and lists.get("by_metadata") == 4
                     and lists.get("by_two_metadata") == ["default1", "default2"] and lists.get("page_1") == 2
                     and lists.get("next_link") and lists.get("page_2") == 2 and lists.get("pages_disjoint")
                     and not out.get("cleanup_errors") and not out.get("error"))
    print(json.dumps(out, default=str))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""A floating IP for a sandbox through sandredu's API (decision D14), end to end, as the project's user.

A network of the project's with a router to the external network, a group letting TCP 8080 in, a sandbox on that
network with that group serving a page; POST /v1/sandboxes/{id}/floating_ip, then the page fetched from outside the
sandbox through the address; asked again, the same address; DELETE takes it away (gone from Neutron); a second one,
then the sandbox's delete deletes it too (gone from Neutron). The review of b574558: one asked with keep_on_delete is
only detached by the sandbox's delete and stays in the project; one sandredu made on the port earlier (its description)
is recorded, not made twice; one of the caller's own on the port is refused; a full quota is 413. Deletes everything it
made.

Prints one JSON line with every check and `ok`.
Usage: check_floating_ip.py --template ubuntu-node-v2 [--external public] [--router sandredu-router]
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request

import openstack

from sandredu.client import Client

SERVER = "require('http').createServer((q, s) => s.end('fip-check-ok')).listen(8080)"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--external", default="public")
    ap.add_argument("--router", default="sandredu-router")
    ap.add_argument("--cidr", default="10.253.0.0/24")
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    net = conn.network
    c = Client(conn.session)
    checks: dict[str, object] = {}
    times: dict[str, float] = {}
    made: dict[str, object] = {"sandboxes": [], "fips": []}

    def fip_gone(fip_id: str, within: float = 30.0) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < within:
            if net.find_ip(fip_id) is None:
                return True
            time.sleep(1)
        return False

    def fetch(addr: str, within: float = 30.0) -> str:
        t0 = time.monotonic()
        last = ""
        while time.monotonic() - t0 < within:
            try:
                with urllib.request.urlopen(f"http://{addr}:8080/", timeout=3) as r:
                    return r.read().decode()
            except OSError as e:
                last = str(e)
                time.sleep(1)
        return f"failed: {last}"

    def sandbox(name: str) -> dict:
        sb = c.sandbox_create(a.template, name=name, network_id=made["network"].id,
                              security_groups=[made["sg"].id], timeout_s=1800)
        made["sandboxes"].append(sb["id"])
        c.exec_start(sb["id"], ["node", "-e", SERVER])
        return sb

    try:
        ext = net.find_network(a.external, ignore_missing=False)
        made["network"] = n = net.create_network(name="sandredu-fip-check")
        made["subnet"] = sn = net.create_subnet(network_id=n.id, ip_version=4, cidr=a.cidr, name="sandredu-fip-check-v4")
        router = net.find_router(a.router, ignore_missing=False)
        net.add_interface_to_router(router, subnet_id=sn.id)
        made["router_if"] = (router, sn.id)
        made["sg"] = sg = net.create_security_group(name="sandredu-fip-check-web", description="tcp 8080 in")
        net.create_security_group_rule(security_group_id=sg.id, direction="ingress", ethertype="IPv4", protocol="tcp",
                                       port_range_min=8080, port_range_max=8080, remote_ip_prefix="0.0.0.0/0")
        s1 = sandbox("fip-check-1")
        t0 = time.monotonic()
        f1 = c.request("POST", f"/v1/sandboxes/{s1['id']}/floating_ip", json={"floating_network_id": ext.id},
                       ok=(201,))["floating_ip"]
        times["floating_ip_create"] = round(time.monotonic() - t0, 3)
        n_fip = net.get_ip(f1["id"])
        checks["in_the_callers_project"] = n_fip.project_id == conn.current_project_id
        checks["on_the_sandboxs_port"] = n_fip.port_id == s1["port_id"]
        t1 = time.monotonic()
        checks["page_through_the_floating_ip"] = fetch(f1["address"]) == "fip-check-ok"
        times["first_page"] = round(time.monotonic() - t1, 3)
        again = c.request("POST", f"/v1/sandboxes/{s1['id']}/floating_ip", json={"floating_network_id": ext.id},
                          ok=(200,))["floating_ip"]
        checks["asked_again_same"] = again["id"] == f1["id"]
        checks["in_the_view"] = c.sandbox_get(s1["id"]).get("floating_ip_address") == f1["address"]
        c.request("DELETE", f"/v1/sandboxes/{s1['id']}/floating_ip")
        checks["delete_removes_it"] = fip_gone(f1["id"]) and c.sandbox_get(s1["id"]).get("floating_ip_address") is None
        f2 = c.request("POST", f"/v1/sandboxes/{s1['id']}/floating_ip", json={"floating_network_id": ext.id},
                       ok=(201,))["floating_ip"]
        t2 = time.monotonic()
        c.sandbox_delete(s1["id"])
        made["sandboxes"].remove(s1["id"])
        checks["sandbox_delete_removes_it"] = fip_gone(f2["id"])
        times["gone_after_sandbox_delete"] = round(time.monotonic() - t2, 3)
        # the cloud's sandbox network: refused
        s3 = c.sandbox_create(a.template, name="fip-check-shared", timeout_s=600)
        made["sandboxes"].append(s3["id"])
        r = c.request("POST", f"/v1/sandboxes/{s3['id']}/floating_ip", json={"floating_network_id": ext.id},
                      ok=(409,))
        checks["shared_network_refused"] = "network of yours" in json.dumps(r)
        # keep_on_delete: the sandbox's delete only detaches it, and it stays in the caller's project
        s4 = sandbox("fip-check-keep")
        f4 = c.request("POST", f"/v1/sandboxes/{s4['id']}/floating_ip", json={"floating_network_id": ext.id,
                                                                                "keep_on_delete": True},
                       ok=(201,))["floating_ip"]
        made["fips"].append(f4["id"])
        checks["keep_in_the_view"] = f4.get("keep_on_delete") is True and \
            c.sandbox_get(s4["id"]).get("floating_ip_keep") is True
        c.sandbox_delete(s4["id"])
        made["sandboxes"].remove(s4["id"])
        time.sleep(3)
        kept = net.find_ip(f4["id"])
        checks["kept_after_the_sandbox_delete"] = bool(kept) and kept.port_id is None and \
            kept.project_id == conn.current_project_id
        # one sandredu made earlier on the port (a create whose answer was lost): recorded, not made twice
        s5 = sandbox("fip-check-adopt")
        pre = net.create_ip(floating_network_id=ext.id, port_id=s5["port_id"],
                            description=f"sandredu sandbox {s5['id']}")
        made["fips"].append(pre.id)
        before = len(list(net.ips(project_id=conn.current_project_id)))
        f5 = c.request("POST", f"/v1/sandboxes/{s5['id']}/floating_ip", json={"floating_network_id": ext.id},
                       ok=(200,))["floating_ip"]
        checks["earlier_one_recorded_not_made_twice"] = f5["id"] == pre.id and \
            len(list(net.ips(project_id=conn.current_project_id))) == before
        # one of the caller's own on the port: refused
        s6 = sandbox("fip-check-own")
        own = net.create_ip(floating_network_id=ext.id, port_id=s6["port_id"], description="attached by hand")
        made["fips"].append(own.id)
        r = c.request("POST", f"/v1/sandboxes/{s6['id']}/floating_ip", json={"floating_network_id": ext.id},
                      ok=(409,))
        checks["callers_own_refused"] = "did not make" in json.dumps(r)
        # a full quota: 413 (Neutron answers it 409 OverQuota)
        s7 = sandbox("fip-check-quota")
        used = len(list(net.ips(project_id=conn.current_project_id)))
        quota_before = net.get_quota(conn.current_project_id).floating_ips
        made["quota"] = quota_before
        net.update_quota(conn.current_project_id, floating_ips=used)
        r = c.request("POST", f"/v1/sandboxes/{s7['id']}/floating_ip", json={"floating_network_id": ext.id},
                      ok=(413, 409, 201))
        checks["full_quota_413"] = r.get("errors", [{}])[0].get("status") == 413 if isinstance(r, dict) else False
    except Exception as e:  # noqa: BLE001
        checks["error"] = f"{type(e).__name__}: {e}"
    finally:
        if "quota" in made:
            try:
                net.update_quota(conn.current_project_id, floating_ips=made["quota"])
            except Exception as e:  # noqa: BLE001
                checks["cleanup_quota"] = f"failed: {e}"
        for sid in list(made["sandboxes"]):
            try:
                c.sandbox_delete(sid)
            except Exception as e:  # noqa: BLE001
                checks[f"cleanup_{sid}"] = f"failed: {e}"
        time.sleep(3)
        for fid in made["fips"]:
            try:
                net.delete_ip(fid, ignore_missing=True)
            except Exception as e:  # noqa: BLE001
                checks[f"cleanup_fip_{fid}"] = f"failed: {e}"
        try:
            if "router_if" in made:
                router, subnet_id = made["router_if"]
                net.remove_interface_from_router(router, subnet_id=subnet_id)
            for key, fn in (("sg", net.delete_security_group), ("network", net.delete_network)):
                if key in made:
                    for _ in range(10):
                        try:
                            fn(made[key])
                            break
                        except Exception:  # noqa: BLE001 - ports of deleted sandboxes may still be going
                            time.sleep(2)
        except Exception as e:  # noqa: BLE001
            checks["cleanup"] = f"failed: {e}"
    keys = ["in_the_callers_project", "on_the_sandboxs_port", "page_through_the_floating_ip", "asked_again_same",
            "in_the_view", "delete_removes_it", "sandbox_delete_removes_it", "shared_network_refused", "keep_in_the_view",
            "kept_after_the_sandbox_delete", "earlier_one_recorded_not_made_twice", "callers_own_refused",
            "full_quota_413"]
    ok = "error" not in checks and all(checks.get(k) is True for k in keys)
    print(json.dumps({"ok": ok, "template": a.template, "seconds": times, "checks": checks}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

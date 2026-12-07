#!/usr/bin/env python3
"""How long the guest's DNS lookups take in a sandbox made from a user snapshot, with and without Docker running in the
sandbox the snapshot was taken of (measured 2026-11-18: before tap0 had one MAC everywhere, the first two lookups timed
out at 20 s each in every such sandbox). Six lookups each in the base and in the new sandbox, and the guest's neighbour
entry for 169.254.0.1. Prints one JSON line. Deletes what it made.

Usage: check_restore_dns.py   (cloud kolla-admin, template ubuntu-node-v2)
"""
from __future__ import annotations

import json

import openstack

from sandredu.client import Client


c = Client(openstack.connect(cloud="kolla-admin").session)
LOOKUP = ("for i in 1 2 3 4 5 6; do s=$(date +%s%N); getent hosts archive.ubuntu.com >/dev/null && r=ok || r=fail; "
          "e=$(date +%s%N); echo \"$r $(( (e - s) / 1000000 ))ms\"; done")
DOCKER = ("export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y -qq --no-install-recommends "
          "docker.io >/dev/null 2>&1; mkdir -p /run/sandredu-scratch; mountpoint -q /run/sandredu-scratch || mount -o "
          "noatime /dev/vdb /run/sandredu-scratch; mkdir -p /run/sandredu-scratch/docker /var/lib/docker; mount --bind "
          "/run/sandredu-scratch/docker /var/lib/docker; nohup dockerd --storage-driver=overlay2 >/tmp/d.log 2>&1 & "
          "for i in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 0.5; done; docker info --format '{{.ServerVersion}}'")
out = {}
made, snaps = [], []
def sh(sid, cmd, t=60):
    r = c.sandbox_exec(sid, ["sh", "-c", cmd], timeout_ms=t * 1000)
    return (r.get("stdout") or "").strip().splitlines()
try:
    for case in ("plain", "docker"):
        sb = c.sandbox_create("ubuntu-node-v2", memory_mb=1024, timeout_s=1200, name=f"dns-{case}")
        made.append(sb["id"])
        if case == "docker":
            out[f"{case}_docker"] = sh(sb["id"], DOCKER, 600)[-1:]
        out[f"{case}_base_lookups"] = sh(sb["id"], LOOKUP, 120)
        snap = c.request("POST", f"/v1/sandboxes/{sb['id']}/snapshots", json={"name": f"dns-{case}"})["snapshot"]
        snaps.append(snap["id"])
        child = c.request("POST", "/v1/sandboxes", json={"snapshot": snap["id"], "timeout_s": 600})["sandbox"]
        made.append(child["id"])
        out[f"{case}_child_lookups"] = sh(child["id"], LOOKUP, 180)
        out[f"{case}_child_conntrack"] = sh(child["id"], "cat /proc/sys/net/netfilter/nf_conntrack_count 2>/dev/null || echo no-conntrack; ip neigh | head -3")
except Exception as e:  # noqa: BLE001
    out["error"] = f"{type(e).__name__}: {e}"
finally:
    for s in snaps:
        try:
            c.request("DELETE", f"/v1/snapshots/{s}")
        except Exception as e:  # noqa: BLE001
            out[f"cleanup_{s}"] = str(e)
    for m in made:
        try:
            c.sandbox_delete(m)
        except Exception as e:  # noqa: BLE001
            out[f"cleanup_{m}"] = str(e)
print(json.dumps(out))

#!/usr/bin/env python3
"""Cinder volumes on sandboxes, live against a deployed cloud with Cinder (docs/volumes.md):

1. a new (blank) volume attached at create: formatted, mounted at /data, `in-use` in Cinder;
2. a file written there is still there in a second sandbox that attaches the same volume after the first is gone,
   and that create does not format it again;
3. the volume is `available` again after each delete;
4. how long a create took with the volume, next to one without (the cold path plus Cinder and the host's connection);
5. the event log's `volume.attached` and `volume.detached`;
6. the guest sees a write cache on the volume (`write back`): the slot's drive offers it flushes, so what the guest
   syncs reaches the volume (Firecracker's Unsafe drives showed `write through`, measured 2026-11-12);
7. a create that names the volume twice, once with its id in capitals, is refused (400).

Prints one JSON line with every check and `ok`; deletes the sandboxes and the volume it made.
Usage: check_volumes.py --template ubuntu-node-v2
"""

from __future__ import annotations

import argparse
import json
import os
import time

import openstack

from sandredu.client import APIError, Client


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    c = Client(conn.session)
    bs = conn.block_storage
    out: dict = {}
    made: list[str] = []

    def status(vid):
        return bs.get_volume(vid).status

    def wait_status(vid, want, limit=90):
        t0 = time.monotonic()
        while time.monotonic() - t0 < limit:
            if status(vid) == want:
                return round(time.monotonic() - t0, 1)
            time.sleep(1)
        return None

    def gone(sid):
        c.sandbox_delete(sid)
        made.remove(sid)
        for _ in range(120):
            try:
                c.sandbox_get(sid)
                time.sleep(0.5)
            except APIError as e:
                if e.status == 404:
                    return

    vol = bs.create_volume(size=1, name="sandredu-check-volume")
    try:
        out["volume_available_s"] = wait_status(vol.id, "available")
        try:                        # one volume under two spellings: Cinder finds it by its id in capitals too
            dup = c.sandbox_create(a.template, volumes=[{"id": vol.id}, {"id": vol.id.upper()}])
            made.append(dup["id"])
            out["two_spellings"] = 201
        except APIError as e:
            out["two_spellings"] = e.status
        t0 = time.monotonic()
        sb = c.sandbox_create(a.template, volumes=[{"id": vol.id, "mount_path": "/data"}])
        made.append(sb["id"])
        out["first"] = {"create_ms": round((time.monotonic() - t0) * 1000, 1), "volumes": sb["volumes"],
                        "path": (sb.get("timings") or {}).get("path"), "cinder": status(vol.id)}
        r = c.sandbox_exec(sb["id"], ["sh", "-c", "mount | grep ' /data ' | cut -d' ' -f1,3,5; "
                                                  "echo kept-$(cat /proc/sys/kernel/random/uuid) > /data/proof.txt; "
                                                  "sync; cat /data/proof.txt; cat /sys/block/vdc/queue/write_cache"])
        mount_line, proof, cache = (r["stdout"].strip().split("\n") + ["", "", ""])[:3]
        out["first"].update({"mount": mount_line, "proof": proof, "write_cache": cache})
        gone(sb["id"])
        out["available_after_first_s"] = wait_status(vol.id, "available")

        t0 = time.monotonic()
        sb = c.sandbox_create(a.template, volumes=[{"id": vol.id, "mount_path": "/data"}])
        made.append(sb["id"])
        out["second"] = {"create_ms": round((time.monotonic() - t0) * 1000, 1), "volumes": sb["volumes"]}
        out["second"]["proof"] = c.sandbox_exec(sb["id"], ["cat", "/data/proof.txt"])["stdout"].strip()
        sid2 = sb["id"]
        gone(sid2)
        ev2 = [e["kind"] for e in c.sandbox_events_all(sid2)]      # the deleted sandbox's archived log
        out["second"]["events"] = {k: ev2.count(k) for k in ("volume.attached", "volume.detached")}
        out["available_after_second_s"] = wait_status(vol.id, "available")

        t0 = time.monotonic()
        plain = c.sandbox_create(a.template)
        made.append(plain["id"])
        out["without_volume"] = {"create_ms": round((time.monotonic() - t0) * 1000, 1),
                                 "path": (plain.get("timings") or {}).get("path")}
        gone(plain["id"])
    except Exception as e:  # noqa: BLE001 - what was measured before it is still printed
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        for sid in list(made):
            try:
                gone(sid)
            except Exception:  # noqa: BLE001
                pass
        try:
            wait_status(vol.id, "available", 60)
            bs.delete_volume(vol.id)
        except Exception as e:  # noqa: BLE001
            out["cleanup_error"] = f"{type(e).__name__}: {e}"
    f, s = out.get("first", {}), out.get("second", {})
    fv, sv = (f.get("volumes") or [{}])[0], (s.get("volumes") or [{}])[0]
    out["ok"] = bool(fv.get("formatted") is True and fv.get("guest_device") == "vdc" and f.get("cinder") == "in-use"
                     and f.get("mount", "").startswith("/dev/vdc /data ext4") and f.get("proof", "").startswith("kept-")
                     and f.get("write_cache") == "write back" and out.get("two_spellings") == 400
                     and out.get("available_after_first_s") is not None and sv.get("formatted") is False
                     and s.get("proof") == f.get("proof") and s.get("events") == {"volume.attached": 1,
                                                                                    "volume.detached": 1}
                     and out.get("available_after_second_s") is not None and not out.get("error")
                     and not out.get("cleanup_error"))
    print(json.dumps(out, default=str))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

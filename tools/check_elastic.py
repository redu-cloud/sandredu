#!/usr/bin/env python3
"""Elastic sandboxes (docs/elastic.md), live against a deployed cloud: a template made elastic (the images of an
existing one, `extra.elastic`), then a sandbox from it:

1. it starts at the template's size: the guest sees that many CPUs online and about that much memory;
2. a resize up (vCPUs and memory) answers 200 in the time measured, the guest sees the new CPUs and memory, and
   Placement books the new size;
3. a resize down gives memory back (the guest's MemTotal drops) and takes CPUs offline, and the VM's CPU cap holds:
   with a CPU brought back online as root and two busy loops, the guest gets about one CPU of time; a resize of
   memory alone keeps the vCPUs;
4. a shrink under use: at 1024 MiB with 600 MiB held in tmpfs, a resize to the floor answers 502 with the size the
   guest could give back (Placement books that size) and the guest still answers; once the file is gone, 200;
5. a size outside the range answers 400, a paused sandbox 409;
6. the elastic template's creates against the plain one's (the times and the path each took).

Prints one JSON line with every check and `ok`; deletes what it made.
Usage: check_elastic.py --template ubuntu-node-v2 [--engine qemu] [--max-vcpus 4 --min-memory 512 --max-memory 2048]
[--vcpus-unbooked]
(--engine: the elastic template's engine, when it is not the existing template's; --vcpus-unbooked: the cloud runs
shared mode with [placement] book_vcpus = false, so Placement books no vCPUs and the checks expect none)
"""

from __future__ import annotations

import argparse
import json
import time

import openstack

from sandredu.client import APIError, Client


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--template", required=True, help="an existing template whose images the elastic one uses")
    ap.add_argument("--max-vcpus", type=int, default=4)
    ap.add_argument("--min-memory", type=int, default=512)
    ap.add_argument("--max-memory", type=int, default=2048)
    ap.add_argument("--engine", help="the elastic template's engine (default: the existing template's)")
    ap.add_argument("--vcpus-unbooked", action="store_true",
                    help="shared mode with [placement] book_vcpus = false: the booked vCPUs are expected to be none")
    a = ap.parse_args()
    conn = openstack.connect(cloud="kolla-admin")
    c = Client(conn.session)
    out: dict = {}
    made: list[str] = []
    tpl_id = None

    def timed(fn, *args, **kw):
        t0 = time.monotonic()
        try:
            r = fn(*args, **kw)
            return {"status": 200, "body": r, "ms": round((time.monotonic() - t0) * 1000, 1)}
        except APIError as e:
            return {"status": e.status, "detail": json.dumps(e.body)[:500],
                    "ms": round((time.monotonic() - t0) * 1000, 1)}

    def guest(sid):
        r = c.sandbox_exec(sid, ["sh", "-c", "nproc; cat /sys/devices/system/cpu/online; "
                                             "awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo"])
        lines = r.get("stdout", "").split()
        return {"nproc": int(lines[0]), "online": lines[1], "memtotal_mb": int(lines[2])} if len(lines) == 3 else r

    def booked(sid):
        allocs = conn.placement.get(f"/allocations/{sid}", microversion="1.39").json().get("allocations") or {}
        res = {k: v for x in allocs.values() for k, v in (x.get("resources") or {}).items()}
        return {"vcpus": res.get("VCPU", res.get("CUSTOM_SANDREDU_VCPU")),
                "memory_mb": res.get("MEMORY_MB", res.get("CUSTOM_SANDREDU_MEMORY_MB"))}

    try:
        base = next(t for t in c.template_list() if t["name"] == a.template or t["id"] == a.template)
        el = {"max_vcpus": a.max_vcpus, "min_memory_mb": a.min_memory, "max_memory_mb": a.max_memory}
        name = f"{base['name']}-elastic-{int(time.time())}"
        body = {k: base.get(k) for k in ("engine", "rootfs_image_id", "kernel_image_id", "boot_args", "warmup",
                                          "vcpus", "memory_mb", "disk_gb") if base.get(k) is not None}
        if a.engine:
            body["engine"] = a.engine
        tpl = c.request("POST", "/v1/templates", json={**body, "name": name, "extra": {"elastic": el}})["template"]
        tpl_id = tpl["id"]
        out["template"] = {"name": name, "engine": body.get("engine"), "vcpus": tpl.get("vcpus"),
                           "memory_mb": tpl.get("memory_mb"), "elastic": el}
        t0 = time.monotonic()
        sb = c.sandbox_create(tpl_id)
        out["create_ms"] = round((time.monotonic() - t0) * 1000, 1)
        sid = sb["id"]
        made.append(sid)
        out["start"] = {"guest": guest(sid), "booked": booked(sid)}
        up = {"vcpus": min(a.max_vcpus, int(tpl["vcpus"]) + 1),
              "memory_mb": min(a.max_memory, int(tpl["memory_mb"]) + 512)}
        out["up"] = {"resize": timed(c.sandbox_resize, sid, **up), "guest": guest(sid), "booked": booked(sid)}
        down = {"vcpus": 1, "memory_mb": a.min_memory}
        out["down"] = {"resize": timed(c.sandbox_resize, sid, **down), "guest": guest(sid), "booked": booked(sid)}
        # the cap holds what the guest's own count does not: root brings a CPU back online, two loops spin for 3 s,
        # and the guest's busy time (USER_HZ jiffies) against the time that passed (centiseconds) is about 1
        cap = c.sandbox_exec(sid, ["sh", "-c", "echo 1 > /sys/devices/system/cpu/cpu1/online; "
                                               "a=$(awk '/^cpu /{print $2+$3+$4+$7+$8}' /proc/stat); t0=$(date +%s%N); "
                                               "for i in 1 2; do timeout 3 sh -c 'while :; do :; done' & done; wait; "
                                               "b=$(awk '/^cpu /{print $2+$3+$4+$7+$8}' /proc/stat); "
                                               "t1=$(date +%s%N); echo $((b - a)) $(((t1 - t0) / 10000000)); "
                                               "echo 0 > /sys/devices/system/cpu/cpu1/online"])
        busy = (cap.get("stdout") or "").split()
        out["cap"] = {"out": cap.get("stdout", "").strip(), "cpus_used":
                      round(int(busy[0]) / max(1, int(busy[1])), 2) if len(busy) == 2 else None}
        out["memory_alone"] = {"resize": timed(c.sandbox_resize, sid, memory_mb=a.min_memory + 512),
                               "guest": guest(sid)}
        # memory the guest uses cannot be given back: 600 MiB in tmpfs (no swap) at min + 512, then the floor asked
        fill = c.sandbox_exec(sid, ["sh", "-c", "mount -o remount,size=1500M /dev/shm && "
                                                "head -c 600M /dev/zero > /dev/shm/fill && echo filled"])
        under = timed(c.sandbox_resize, sid, memory_mb=a.min_memory)
        sb_after = c.sandbox_get(sid)
        out["under_use"] = {"fill": (fill.get("stdout") or "").strip(), "resize": under, "booked": booked(sid),
                            "sandbox_memory_mb": sb_after.get("memory_mb"), "guest": guest(sid)}
        c.sandbox_exec(sid, ["rm", "-f", "/dev/shm/fill"])
        out["after_freeing"] = {"resize": timed(c.sandbox_resize, sid, memory_mb=a.min_memory), "guest": guest(sid),
                                "booked": booked(sid)}
        out["outside"] = timed(c.sandbox_resize, sid, vcpus=a.max_vcpus + 1)
        c.sandbox_action(sid, "pause")
        out["paused"] = timed(c.sandbox_resize, sid, vcpus=1)
        c.sandbox_action(sid, "resume")
        t0 = time.monotonic()
        sb2 = c.sandbox_create(tpl_id)
        out["second_create"] = {"ms": round((time.monotonic() - t0) * 1000, 1),
                                "path": (sb2.get("timings") or {}).get("path")}
        made.append(sb2["id"])
        t0 = time.monotonic()
        sb3 = c.sandbox_create(base["id"])
        out["plain_create"] = {"ms": round((time.monotonic() - t0) * 1000, 1),
                               "path": (sb3.get("timings") or {}).get("path")}
        made.append(sb3["id"])
    except Exception as e:  # noqa: BLE001 - what was measured is still printed
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        for sid in made:
            try:
                c.sandbox_delete(sid)
            except Exception as e:  # noqa: BLE001
                out.setdefault("cleanup_error", []).append(f"{sid}: {e}")
        if tpl_id:
            try:
                c.request("DELETE", f"/v1/templates/{tpl_id}")
            except Exception as e:  # noqa: BLE001
                out.setdefault("cleanup_error", []).append(f"template {tpl_id}: {e}")
    st, upr, dn = out.get("start") or {}, out.get("up") or {}, out.get("down") or {}
    tv, tm = (out.get("template") or {}).get("vcpus"), (out.get("template") or {}).get("memory_mb")

    def booked_vcpus(n):                       # what Placement should hold for n vCPUs: none with --vcpus-unbooked
        return None if a.vcpus_unbooked else n
    checks = {
        "starts_at_its_size": (st.get("guest") or {}).get("nproc") == tv
        and (st.get("booked") or {}).get("vcpus") == booked_vcpus(tv)
        and (st.get("booked") or {}).get("memory_mb") == tm,
        "grows": (upr.get("resize") or {}).get("status") == 200 and (upr.get("guest") or {}).get("nproc", 0) > (tv or 0)
        and (upr.get("guest") or {}).get("memtotal_mb", 0) > (st.get("guest") or {}).get("memtotal_mb", 0)
        and (upr.get("booked") or {}).get("vcpus") == booked_vcpus((upr.get("guest") or {}).get("nproc")),
        "shrinks": (dn.get("resize") or {}).get("status") == 200 and (dn.get("guest") or {}).get("nproc") == 1
        and (dn.get("guest") or {}).get("memtotal_mb", 1 << 30) < (upr.get("guest") or {}).get("memtotal_mb", 0)
        and (dn.get("booked") or {}).get("memory_mb") == a.min_memory,
        "cap_holds": (out.get("cap") or {}).get("cpus_used") is not None and out["cap"]["cpus_used"] < 1.3,
        "memory_alone_keeps_vcpus": ((out.get("memory_alone") or {}).get("guest") or {}).get("nproc") == 1,
        "under_use_keeps_what_it_could_not_give": (out.get("under_use") or {}).get("fill") == "filled"
        and ((out.get("under_use") or {}).get("resize") or {}).get("status") == 502
        and a.min_memory < ((out.get("under_use") or {}).get("booked") or {}).get("memory_mb", 0) <= a.min_memory + 512
        and out["under_use"]["booked"]["memory_mb"] == out["under_use"].get("sandbox_memory_mb")
        and "nproc" in ((out.get("under_use") or {}).get("guest") or {}),
        "after_freeing_shrinks": (((out.get("after_freeing") or {}).get("resize") or {}).get("status") == 200
                                  and ((out.get("after_freeing") or {}).get("booked") or {}).get("memory_mb")
                                  == a.min_memory),
        "outside_refused": (out.get("outside") or {}).get("status") == 400,
        "paused_refused": (out.get("paused") or {}).get("status") == 409,
        "clean": not out.get("error") and not out.get("cleanup_error"),
    }
    out["checks"] = checks
    out["ok"] = all(checks.values())
    print(json.dumps(out, default=str))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

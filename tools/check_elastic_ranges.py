#!/usr/bin/env python3
"""A range per sandbox (docs/elastic.md, 21 Nov 2026), live against a deployed cloud: a template made elastic
from an existing one's images with limits whose top is more than 4 times the floor (default 1 to 4 vCPUs, 512 to
8192 MiB), then sandboxes created at two sizes:

1. each shows its own range in its view (`resize`): created at 512, 512 to 2048; at 1024, 1024 to 4096;
2. each grows inside its range (200, the guest sees the memory) and a size outside it answers 400 naming the range;
3. a fork of the second after it grew keeps the range its VM was built with (1024 to 4096), not the one a create at
   its size gets;
4. the template's view shows its limits.

Prints one JSON line with every check and `ok`; deletes what it made.
Usage: check_elastic_ranges.py --template ubuntu-node-v2 [--max-vcpus 4 --min-memory 512 --max-memory 8192]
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
    ap.add_argument("--max-memory", type=int, default=8192)
    a = ap.parse_args()
    c = Client(openstack.connect(cloud="kolla-admin").session)
    out: dict = {}
    made: list[str] = []
    tpl_id = None

    def timed(fn, *args, **kw):
        t0 = time.monotonic()
        try:
            r = fn(*args, **kw)
            return {"status": 200, "ms": round((time.monotonic() - t0) * 1000, 1),
                    "resize": (r.get("sandbox") or {}).get("resize"), "result": r.get("result")}
        except APIError as e:
            return {"status": e.status, "detail": json.dumps(e.body)[:400],
                    "ms": round((time.monotonic() - t0) * 1000, 1)}

    def memtotal(sid):
        r = c.sandbox_exec(sid, ["sh", "-c", "awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo"])
        return int((r.get("stdout") or "0").strip() or 0)

    def size_of(sid):
        sb = c.sandbox_get(sid)
        return {"memory_mb": sb.get("memory_mb"), "resize": sb.get("resize")}

    try:
        base = next(t for t in c.template_list() if t["name"] == a.template or t["id"] == a.template)
        limits = {"max_vcpus": a.max_vcpus, "min_memory_mb": a.min_memory, "max_memory_mb": a.max_memory}
        name = f"{base['name']}-ranges-{int(time.time())}"
        body = {k: base.get(k) for k in ("engine", "rootfs_image_id", "kernel_image_id", "boot_args", "warmup",
                                          "disk_gb") if base.get(k) is not None}
        tpl = c.request("POST", "/v1/templates", json={**body, "name": name, "vcpus": 1, "memory_mb": a.min_memory,
                                                       "extra": {"elastic": limits, "warm": 0}})["template"]
        tpl_id = tpl["id"]
        out["template"] = {"name": name, "elastic": tpl.get("elastic")}
        for key, mem in (("small", a.min_memory), ("big", 2 * a.min_memory)):
            t0 = time.monotonic()
            sb = c.sandbox_create(tpl_id, memory_mb=mem)
            made.append(sb["id"])
            out[key] = {"id": sb["id"], "create_ms": round((time.monotonic() - t0) * 1000, 1),
                        "memory_mb": sb.get("memory_mb"), "resize": sb.get("resize"), "memtotal_mb": memtotal(sb["id"])}
        small, big = out["small"]["id"], out["big"]["id"]
        top_small = (out["small"]["resize"] or {}).get("max_memory_mb") or 0
        out["small_up"] = {**timed(c.sandbox_resize, small, vcpus=2, memory_mb=top_small),
                           "memtotal_mb": memtotal(small)}
        out["small_over"] = timed(c.sandbox_resize, small, memory_mb=top_small + 2)
        out["small_down"] = {**timed(c.sandbox_resize, small, vcpus=1, memory_mb=a.min_memory),
                             "memtotal_mb": memtotal(small)}
        out["big_under"] = timed(c.sandbox_resize, big, memory_mb=a.min_memory)
        out["big_up"] = {**timed(c.sandbox_resize, big, memory_mb=4 * a.min_memory), "memtotal_mb": memtotal(big)}
        fork = c.sandbox_fork(big)["sandbox"]
        made.append(fork["id"])
        out["fork"] = {"id": fork["id"], "memory_mb": fork.get("memory_mb"), "resize": fork.get("resize"),
                       "memtotal_mb": memtotal(fork["id"])}
        out["fork_over"] = timed(c.sandbox_resize, fork["id"], memory_mb=a.max_memory)
        out["fork_up"] = {**timed(c.sandbox_resize, fork["id"], memory_mb=4 * 2 * a.min_memory),
                          "memtotal_mb": memtotal(fork["id"])}
        out["sizes_after"] = {k: size_of(out[k]["id"]) for k in ("small", "big", "fork")}
        out["template_view"] = c.request("GET", f"/v1/templates/{tpl_id}")["template"].get("elastic")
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

    def rng(r):
        return ((r or {}).get("min_memory_mb"), (r or {}).get("max_memory_mb"), (r or {}).get("max_vcpus"))

    m = a.min_memory
    g = out.get
    checks = {
        "template_shows_its_limits": (g("template") or {}).get("elastic") == {"max_vcpus": a.max_vcpus,
                                                                             "min_memory_mb": m,
                                                                             "max_memory_mb": a.max_memory},
        "small_range": rng((g("small") or {}).get("resize")) == (m, min(a.max_memory, 4 * m), a.max_vcpus),
        "big_range": rng((g("big") or {}).get("resize")) == (2 * m, min(a.max_memory, 8 * m), a.max_vcpus),
        "small_grows_to_its_top": (g("small_up") or {}).get("status") == 200
        and (g("small_up") or {}).get("memtotal_mb", 0) > (g("small") or {}).get("memtotal_mb", 1 << 30),
        "over_its_top_400_names_it": (g("small_over") or {}).get("status") == 400
        and f"{m} to {min(a.max_memory, 4 * m)} MiB" in (g("small_over") or {}).get("detail", ""),
        "small_shrinks": (g("small_down") or {}).get("status") == 200
        and (g("small_down") or {}).get("memtotal_mb", 1 << 30) < (g("small_up") or {}).get("memtotal_mb", 0),
        "under_its_floor_400_names_it": (g("big_under") or {}).get("status") == 400
        and f"{2 * m} to {min(a.max_memory, 8 * m)} MiB" in (g("big_under") or {}).get("detail", ""),
        "big_grows": (g("big_up") or {}).get("status") == 200,
        "fork_keeps_its_vms_range": rng((g("fork") or {}).get("resize")) == rng((g("big") or {}).get("resize"))
        and (g("fork") or {}).get("memory_mb") == 4 * m,
        "fork_refuses_what_a_create_at_its_size_would_get": (g("fork_over") or {}).get("status") == 400,
        "fork_grows_to_its_top": (g("fork_up") or {}).get("status") == 200,
        "clean": not g("error") and not g("cleanup_error"),
    }
    out["checks"] = checks
    out["ok"] = all(checks.values())
    print(json.dumps(out, default=str))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

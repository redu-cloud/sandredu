#!/usr/bin/env python3
"""Can a sandbox created at 512 MiB grow live to 8192 MiB and back (docs/elastic.md, "Lifting the 4x rule")? Engine
level, as tools/probe_elastic_engines.py: run as root in the test VM's vmm container (Firecracker, /dev/kvm,
/dev/vhost-vsock), on a template's files, without a network, without the jailer (the guest's side is the question).

Each variant builds a snapshot with the engine's own build (FirecrackerEngine.build_snapshot: the boot memory, a
virtio-mem region up to the top, `memhp_default_state=online_movable`), restores one VM from it as a sandbox is, and:
1. reads the guest at its size: meminfo, each zone's managed and free memory, the memory map's pages
   (nr_memmap_pages), the memory blocks by zone, memory_hotplug's parameters, the kernel's command line;
2. grows it to the top (PATCH /hotplug/memory, until Firecracker reports it plugged: the engine's _plug, the part of
   a resize that takes the time), timed, and reads the guest again;
3. loads it: processes (kernel stacks and page tables), files on the scratch disk (inodes and dentries), memory in
   tmpfs and a process's own (movable pages), sized to what the test VM has free; reads the guest under the load;
4. asks for the boot size under that load (20 s, as a resize waits) and records where it stops;
5. ends the load and asks for the boot size again, timed; then grows and shrinks once more, idle, timed;
6. collects the kernel's log lines since the start that name a failure, the guest's facts and Firecracker's RSS.

Variants (--variants): movable (the engine as built: 512 MiB boot, region to the top), memmap (the same with
memory_hotplug.memmap_on_memory=1), auto-movable (memhp_default_state=online with
memory_hotplug.online_policy=auto-movable: the kernel onlines part of what is plugged as kernel memory, keeping
movable to kernel memory at auto_movable_ratio), quarter (the 4x rule: boot memory a quarter of the top, as a
sandbox created at 2048 under a top of 8192 gets).

Prints one JSON document and removes its work directory.
Usage (in the VM):
  sudo podman exec -i sandredu_vmm /var/lib/kolla/venv/bin/python3 - --kernel K --rootfs R --scratch S \
      --cmdline "..." [--variants movable,memmap,auto-movable,quarter] < probe_elastic_top.py
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
import traceback

from sandredu.engines import base
from sandredu.engines.firecracker import FirecrackerEngine

FACTS = r'''
grep -E '^(MemTotal|MemFree|MemAvailable|Slab|SUnreclaim|KernelStack|PageTables|Shmem):' /proc/meminfo |
  awk '{printf "meminfo %s %d\n", $1, $2/1024}'
awk '/^Node/ {z=$4} /^ +pages free/ {f[z]=$3} /^ +present/ {p[z]=$2} /^ +managed/ {m[z]=$2}
     END {for (z in m) if (p[z] > 0) printf "zone %s %d %d %d\n", z, p[z]/256, m[z]/256, f[z]/256}' /proc/zoneinfo
grep -E '^nr_memmap' /proc/vmstat | awk '{printf "vmstat %s %d\n", $1, $2/256}'
for b in /sys/devices/system/memory/memory*; do echo "blocks $(cat $b/state) $(cat $b/valid_zones 2>/dev/null | cut -d' ' -f1)"; done | sort | uniq -c | awk '{print $2, $3, $4, $1}'
for p in /sys/module/memory_hotplug/parameters/*; do echo "param ${p##*/} $(cat $p)"; done
echo "blocksize $(cat /sys/devices/system/memory/block_size_bytes)"
echo "procs $(ls -d /proc/[0-9]* | wc -l) uid $(id -u) dmesg_lines $(dmesg | wc -l)"
echo "cmdline $(cat /proc/cmdline)"
'''

# the load: processes, files on the scratch disk, tmpfs and a process's own memory; their pids in /run/probe-pids
LOAD = r'''
procs=$1; files=$2; shm=$3; anon=$4
: > /run/probe-pids
i=0; while [ $i -lt "$procs" ]; do sleep 3600 </dev/null >/dev/null 2>&1 & echo $! >> /run/probe-pids; i=$((i+1)); done
mkdir -p /root/probe-files && cd /root/probe-files && seq -f "f%g" 1 "$files" | xargs touch && cd /
mount -o remount,size=$((shm + 256))M /dev/shm && head -c "${shm}M" /dev/zero > /dev/shm/probe-fill
if command -v node >/dev/null 2>&1 && [ "$anon" -gt 0 ]; then
  node -e "const b = Buffer.alloc($anon * 1048576, 1); setInterval(() => b[0]++, 1000)" </dev/null >/dev/null 2>&1 &
  echo $! >> /run/probe-pids
  n=0; while [ $n -lt 300 ]; do r=$(awk '/VmRSS/ {print int($2/1024)}' /proc/$!/status 2>/dev/null); [ "${r:-0}" -ge "$anon" ] && break; sleep 0.1; n=$((n+1)); done
  echo "anon_rss_mb ${r:-0}"
else
  echo "anon_rss_mb none"
fi
echo "procs $(wc -l < /run/probe-pids) files $(ls /root/probe-files | wc -l) shm_mb $(du -m /dev/shm/probe-fill | cut -f1)"
'''

UNLOAD = r'''
kill $(cat /run/probe-pids) 2>/dev/null; rm -f /run/probe-pids /dev/shm/probe-fill; rm -rf /root/probe-files
mount -o remount,size=50% /dev/shm; sleep 1; echo unloaded
'''

# the kernel's log since a line count (the guest's own, read with dmesg as root), and which of its lines name a failure
DMESG = r'''dmesg | tail -n +$(($1 + 1)) | tail -300'''
FAILURE = re.compile(r"fail|error|warn|bug|oom|out of memory|killed process|call trace|unable|stall|hung|refus", re.I)


def now() -> float:
    return time.monotonic()


def ms(t0: float) -> float:
    return round((now() - t0) * 1000, 1)


def sh(g, script: str, *args: str, timeout_ms: int = 60000) -> dict:
    r = g.exec(["/bin/sh", "-c", script, "sh", *args], timeout_ms=timeout_ms)
    return {"exit": r.get("exit_code"), "out": r.get("stdout", b"").decode(errors="replace"),
            "err": r.get("stderr", b"").decode(errors="replace")[-400:]}


def facts(g) -> dict:
    r = sh(g, FACTS)
    out: dict = {"meminfo": {}, "zones": {}, "vmstat": {}, "blocks": {}, "params": {}}
    for ln in r["out"].splitlines():
        p = ln.split()
        if not p:
            continue
        if p[0] == "meminfo":
            out["meminfo"][p[1].rstrip(":")] = int(p[2])
        elif p[0] == "zone":
            out["zones"][p[1]] = {"present_mb": int(p[2]), "managed_mb": int(p[3]), "free_mb": int(p[4])}
        elif p[0] == "vmstat":
            out["vmstat"][p[1] + "_mb"] = int(p[2])
        elif p[0] == "blocks":
            out["blocks"][f"{p[1]} {p[2]}" if len(p) > 3 else p[1]] = int(p[-1])
        elif p[0] == "param":
            out["params"][p[1]] = " ".join(p[2:])
        elif p[0] == "blocksize":
            out["block_mib"] = int(p[1], 16) // base.MIB
        elif p[0] == "procs":
            out.update(procs=int(p[1]), uid=int(p[3]), dmesg_lines=int(p[5]))
        elif p[0] == "cmdline":
            out["cmdline"] = " ".join(p[1:])
    if r["exit"] != 0:
        out["error"] = r
    return out


def rss_mb(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status") as f:
            return next(int(ln.split()[1]) // 1024 for ln in f if ln.startswith("VmRSS:"))
    except (FileNotFoundError, StopIteration):
        return -1


def vm_available_mb() -> int:
    with open("/proc/meminfo") as f:
        return next(int(ln.split()[1]) // 1024 for ln in f if ln.startswith("MemAvailable:"))


class ProbeFC(FirecrackerEngine):
    """The engine, with the kernel's command line rewritten as it goes to Firecracker (the auto-movable variant
    replaces the online_movable the engine adds for an elastic VM)."""
    rewrite = None

    def _wait_api(self, proc, api_path):
        api = super()._wait_api(proc, api_path)
        if self.rewrite is not None:
            put, rewrite = api.put, self.rewrite

            def put_rewritten(path, body=None):
                if path == "/boot-source":
                    body = {**body, "boot_args": rewrite(body["boot_args"])}
                return put(path, body)
            api.put = put_rewritten
        return api


def plug(eng, h, total_mb: int, floor: int, timeout: float) -> dict:
    api = eng._api(h)
    t0 = now()
    got = eng._plug(api, total_mb - floor, timeout)
    took = ms(t0)
    return {"asked_mb": total_mb, "reached_mb": floor + got, "ms": took, "device": api.get("/hotplug/memory")}


def variant(a, work: pathlib.Path, name: str) -> dict:
    boot = a.top // 4 if name == "quarter" else a.boot
    extra = {"memmap": " memory_hotplug.memmap_on_memory=1"}.get(name, "")
    eng = ProbeFC(firecracker_bin=a.fc_bin, use_jailer=False, cgroup_limits=False, boot_timeout=90)
    if name == "auto-movable":
        eng.rewrite = lambda s: s.replace("memhp_default_state=online_movable",
                                          "memhp_default_state=online memory_hotplug.online_policy=auto-movable")
    d = work / name
    arts = base.TemplateArtifacts(name=f"probe-top-{name}", kernel=pathlib.Path(a.kernel),
                                  rootfs=pathlib.Path(a.rootfs), scratch=pathlib.Path(a.scratch),
                                  boot_args=a.cmdline + extra, vcpus=2, memory_mb=boot, network=False,
                                  extra={"elastic": {"max_vcpus": 2, "min_memory_mb": boot, "max_memory_mb": a.top}})
    out: dict = {"boot_mb": boot, "top_mb": a.top, "region_mib": base.elastic_region_mib(arts.extra["elastic"])}
    t0 = now()
    snap = eng.build_snapshot(arts, d / "snap")
    out["build_ms"] = ms(t0)
    t0 = now()
    h = eng.restore(snap, base.VMSpec(sandbox_id=f"probe-top-{name}", workdir=d / "vm"))
    out["restore_ms"] = ms(t0)
    g = eng._connect_guest(h.guest_socket, 30)
    try:
        out["at_boot"] = facts(g)
        out["rss_at_boot_mb"] = rss_mb(h.pid)
        out["grow"] = plug(eng, h, a.top, boot, 120)
        out["at_top"] = facts(g)
        # the load, sized to what the test VM can back (it has 8 GiB in all)
        avail = vm_available_mb()
        user = max(512, min(a.user_mb, avail - a.vm_reserve_mb))
        shm, anon = user * 2 // 3, user - user * 2 // 3
        out["load_asked"] = {"vm_available_mb": avail, "procs": a.procs, "files": a.files, "shm_mb": shm,
                             "anon_mb": anon}
        t0 = now()
        out["load"] = sh(g, LOAD, str(a.procs), str(a.files), str(shm), str(anon), timeout_ms=600000)
        out["load"]["ms"] = ms(t0)
        out["under_load"] = facts(g)
        out["rss_under_load_mb"] = rss_mb(h.pid)
        out["shrink_under_load"] = plug(eng, h, boot, boot, 20)
        out["after_shrink_under_load"] = facts(g)
        out["unload"] = sh(g, UNLOAD, timeout_ms=120000)
        out["shrink_after_load"] = plug(eng, h, boot, boot, 60)
        out["after_shrink"] = facts(g)
        out["rss_after_shrink_mb"] = rss_mb(h.pid)
        out["grow_idle"] = plug(eng, h, a.top, boot, 120)
        out["shrink_idle"] = plug(eng, h, boot, boot, 60)
        out["end"] = facts(g)
        out["guest_answers"] = sh(g, "echo ok")["out"].strip() == "ok"
    except Exception as e:  # noqa: BLE001 - recorded, the next variant still runs
        out["error"] = f"{type(e).__name__}: {e}"
        out["trace"] = traceback.format_exc()[-1200:]
    finally:
        try:
            lines = sh(g, DMESG, str(out.get("at_boot", {}).get("dmesg_lines", 0)))["out"].splitlines()
            out["dmesg_since_restore"] = lines
            out["dmesg_failures"] = [ln for ln in lines if FAILURE.search(ln)]
        except Exception as e:  # noqa: BLE001
            out["dmesg_error"] = f"{type(e).__name__}: {e}"
        g.close()
        eng.destroy(h)
        shutil.rmtree(d, ignore_errors=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--rootfs", required=True)
    ap.add_argument("--scratch", required=True)
    ap.add_argument("--cmdline", required=True, help="the template's boot args, without a network")
    ap.add_argument("--fc-bin", default="firecracker")
    ap.add_argument("--variants", default="movable,memmap,auto-movable,quarter")
    ap.add_argument("--boot", type=int, default=512)
    ap.add_argument("--top", type=int, default=8192)
    ap.add_argument("--procs", type=int, default=1000)
    ap.add_argument("--files", type=int, default=100000)
    ap.add_argument("--user-mb", type=int, default=3072, help="tmpfs and process memory under the load, at most")
    ap.add_argument("--vm-reserve-mb", type=int, default=1536, help="test VM memory the load leaves free")
    ap.add_argument("--work", default="/var/lib/sandredu")
    a = ap.parse_args()
    work = pathlib.Path(tempfile.mkdtemp(prefix="probe-top-", dir=a.work))
    out: dict = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cmdline": a.cmdline,
                 "firecracker": ProbeFC(firecracker_bin=a.fc_bin).version(), "variants": {}}
    try:
        for name in [v for v in a.variants.split(",") if v]:
            out["variants"][name] = variant(a, work, name)
            print(f"{name} done", file=sys.stderr, flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out["ended"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    json.dump(out, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main())

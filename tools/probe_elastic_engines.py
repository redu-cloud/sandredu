#!/usr/bin/env python3
"""What Cloud Hypervisor and QEMU do with the devices an elastic template needs (docs/elastic.md), measured before
elastic sandboxes are built for them. Engine level, no OpenStack: run as root in the test VM's vmm container (it has
the VMM binaries, /dev/kvm and /dev/vhost-vsock), on a template's files, without a network.

Cloud Hypervisor restores its VMs from a snapshot, copy-on-write (sandredu/engines/cloud_hypervisor.py), and its docs
say resizable RAM makes that an eager copy (cloud-hypervisor@v54.0:docs/snapshot_restore.md:162-169). Variants:
- plain: 1 vCPU, 512 MiB (the baseline);
- virtio-mem: 4 vCPUs with maxcpus=1 on the kernel's command line, 512 MiB plus a 1536 MiB virtio-mem region;
- balloon: 4 vCPUs (maxcpus=1), 2048 MiB with a balloon of 1536 MiB inflated before the snapshot;
- cpu-hotplug: 1 vCPU booted of 4 (Cloud Hypervisor's own vCPU resize), 512 MiB.
Each is built (boot, guest agent, snapshot), then restored N times one after another with the engine's own restore:
the restore's time, the clone's RSS (anonymous and file) after it and after a command, the VMM's log lines about the
restore (`-v`), the guest's MemTotal and CPUs online. On the last clone, the resizes the variant can do, timed until
the VMM (`memory_actual_size`) and the guest show them.

QEMU boots each VM (no snapshot): plain (-smp 1, -m 512) against elastic (-smp 4 with maxcpus=1, -m 512M with maxmem
and a 1536 MiB virtio-mem-pci device, requested 0): boot to the guest agent, then the requested size up and down
(qom-set; the size plugged read with qom-get) and vCPUs online and offline (base.GUEST_CPUS), per accelerator.

Prints one JSON document and removes its work directory.
Usage (in the VM):
  sudo podman exec -i sandredu_vmm /var/lib/kolla/venv/bin/python3 - --kernel K --rootfs R --scratch S \
      --cmdline "..." [--clones 3] [--qemu-accels tcg,kvm] [--only ch|qemu] < probe_elastic_engines.py
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback

from sandredu.engines import base
from sandredu.engines.cloud_hypervisor import CloudHypervisorEngine
from sandredu.engines.firecracker import _link_or_copy, _sparse_copy
from sandredu.engines.qemu import QMP, QemuEngine
from sandredu.guest_client import GuestClient

MIB = 1024 * 1024
FACTS = ("awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo; cat /sys/devices/system/cpu/online; "
         "cat /sys/devices/system/cpu/present; awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo")


def now() -> float:
    return time.monotonic()


def ms(t0: float) -> float:
    return round((now() - t0) * 1000, 1)


def rss(pid: int) -> dict:
    out = {}
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith(("VmRSS:", "RssAnon:", "RssFile:")):
                    k, v = line.split(":", 1)
                    out[k] = int(v.split()[0]) // 1024          # MiB
    except FileNotFoundError:
        out["gone"] = True
    return out


def facts(g: GuestClient) -> dict:
    r = g.exec(["/bin/sh", "-c", FACTS], timeout_ms=20000)
    lines = r.get("stdout", b"").decode().split()
    if r.get("exit_code") != 0 or len(lines) != 4:
        return {"error": r}
    return {"memtotal_mb": int(lines[0]), "online": lines[1], "present": lines[2], "available_mb": int(lines[3])}


def cpus(g: GuestClient, n: int) -> dict:
    t0 = now()
    r = g.exec(base.guest_cpus_argv(n), timeout_ms=20000)
    return {"ms": ms(t0), "exit": r.get("exit_code"), "online": base.cpus_online(r.get("stdout", b"")),
            "stderr": r.get("stderr", b"").decode(errors="replace")[-200:]}


def files_of(d: pathlib.Path) -> dict:
    return {p.name: {"mib": round(p.stat().st_size / MIB, 1), "allocated_mib": round(p.stat().st_blocks * 512 / MIB, 1)}
            for p in sorted(d.iterdir()) if p.is_file()}


# -- Cloud Hypervisor -----------------------------------------------------------------------------------------------
class VerboseCH(CloudHypervisorEngine):
    """The engine with `-v`, so the VMM logs its restore mode (memory_manager.rs logs the fall-back at info)."""

    def _spawn(self, workdir, netns=None, vm_id=None, vcpus=0, memory_mb=0, confine=False):
        api = workdir / "ch.sock"
        if api.exists():
            api.unlink()
        with open(workdir / "cloud-hypervisor.log", "ab") as log:
            proc = subprocess.Popen([self.ch_bin, "--api-socket", f"path={api}", "-v"], cwd=str(workdir),
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                    close_fds=True)
        return proc, api


def ch_info(api) -> dict:
    i = api.get("/api/v1/vm.info") or {}
    return {"memory_actual_mib": (i.get("memory_actual_size") or 0) // MIB, "state": i.get("state")}


def ch_wait_memory(api, want_mib: int, timeout: float) -> dict:
    t0 = now()
    while True:
        got = ch_info(api)["memory_actual_mib"]
        if got == want_mib or now() - t0 > timeout:
            return {"ms": ms(t0), "memory_actual_mib": got, "reached": got == want_mib}
        time.sleep(0.02)


def ch_variant(eng: VerboseCH, a, work: pathlib.Path, name: str, cpus_cfg: dict, memory: dict,
               balloon_mib: int = 0, extra: str = "", sparse: bool = False) -> dict:
    out: dict = {"cpus": cpus_cfg, "memory": {k: (v // MIB if isinstance(v, int) else v) for k, v in memory.items()},
                 "balloon_mib": balloon_mib, "cmdline_extra": extra, "sparse": sparse}
    d = work / f"ch-{name}"
    d.mkdir()
    _link_or_copy(pathlib.Path(a.kernel), d / "vmlinux")
    _link_or_copy(pathlib.Path(a.rootfs), d / "rootfs.ext4")
    _sparse_copy(pathlib.Path(a.scratch), d / "scratch.ext4")
    proc, api_path = eng._spawn(d)
    try:
        api = eng._wait_api(proc, api_path)
        cfg = {"cpus": cpus_cfg, "memory": memory,
               "payload": {"kernel": str(d / "vmlinux"), "cmdline": a.cmdline + extra},
               "disks": [{"path": str(d / "rootfs.ext4"), "readonly": True, "image_type": "Raw"},
                         {"path": str(d / "scratch.ext4"), "image_type": "Raw"}],
               "vsock": {"cid": 3, "socket": str(d / "v.sock")}, "rng": {"src": "/dev/urandom"},
               "serial": {"mode": "File", "file": str(d / "serial.log")}, "console": {"mode": "Off"}}
        if balloon_mib:
            cfg["balloon"] = {"size": balloon_mib * MIB}
        t0 = now()
        api.put("/api/v1/vm.create", cfg)
        api.put("/api/v1/vm.boot")
        g = GuestClient(str(d / "v.sock"), timeout=60)
        g.connect(deadline_s=60)
        out["build_boot_to_guest_ms"] = ms(t0)
        if balloon_mib:
            out["build_balloon"] = ch_wait_memory(api, memory["size"] // MIB - balloon_mib, 60)
        out["build_guest"] = facts(g)
        out["build_rss"] = rss(proc.pid)
        g.exec(["sync"])
        g.close()
        api.put("/api/v1/vm.pause")
        (d / "snap").mkdir()
        t1 = now()
        api.put("/api/v1/vm.snapshot", {"destination_url": f"file://{d / 'snap'}"})
        out["snapshot_ms"] = ms(t1)
    finally:
        eng._kill(proc)
        for n in ("ch.sock", "v.sock"):
            if (d / n).exists():
                (d / n).unlink()
    out["snapshot_files"] = files_of(d / "snap")
    if sparse:
        # the zero pages of the memory file as holes: the same content (a hole reads as zeros), and Cloud Hypervisor's
        # eager copy reads only the data extents (cloud-hypervisor@v54.0:vmm/src/memory_manager.rs, next_data_extent)
        t1 = now()
        m = d / "snap" / "memory-ranges"
        subprocess.run(["cp", "--sparse=always", str(m), str(m) + ".sparse"], check=True)
        os.replace(str(m) + ".sparse", m)
        out["sparse_ms"] = ms(t1)
        out["snapshot_files_sparse"] = files_of(d / "snap")
    snap = base.Snapshot(id=name, engine="cloud-hypervisor", directory=d,
                         files={"snapdir": "snap", "rootfs": "rootfs.ext4", "scratch": "scratch.ext4"},
                         host_fingerprint="probe", vcpus=1, memory_mb=512, network=False, meta={"built_in": str(d)})
    out["clones"] = []
    for i in range(a.clones):
        spec = base.VMSpec(sandbox_id=f"probe-{name}-{i}", workdir=work / f"ch-{name}-c{i}")
        t0 = now()
        h = eng.restore(snap, spec, resume=True)
        c: dict = {"restore_ms": ms(t0), "snapshot_load_ms": round(h.meta["timings"]["snapshot_load_s"] * 1000, 1),
                   "rss_after_restore": rss(h.pid)}
        g = GuestClient(str(h.guest_socket), timeout=30)
        try:
            t1 = now()
            g.connect(deadline_s=10)
            c["first_guest_ms"] = ms(t1)
            c["guest"] = facts(g)
            c["rss_after_command"] = rss(h.pid)
            log = (h.workdir / "cloud-hypervisor.log").read_text(errors="replace")
            c["log"] = [ln[-160:] for ln in log.splitlines() if "estore" in ln or "copy" in ln.lower()][:6]
            if i == a.clones - 1:
                c["resize"] = {}
                ch_resizes(eng, h, g, name.split("-sparse")[0], memory, balloon_mib, c["resize"])
        except Exception as e:  # noqa: BLE001 - recorded, the next variant still runs
            c["error"] = f"{type(e).__name__}: {e}"
            c["trace"] = traceback.format_exc()[-800:]
            sl = h.workdir / "serial.log"
            c["serial"] = sl.read_text(errors="replace")[-3000:] if sl.exists() else "(none)"
        finally:
            g.close()
            eng.destroy(h)
        out["clones"].append(c)
    shutil.rmtree(d, ignore_errors=True)
    return out


def ch_resizes(eng, h, g, name, memory, balloon_mib, r: dict) -> None:
    api = eng._api(h)
    size_mib = memory["size"] // MIB
    if name == "virtio-mem":
        for label, want in (("up_1024", 1024), ("down_512", 512), ("up_2048", 2048), ("down_512_again", 512)):
            t0 = now()
            api.put("/api/v1/vm.resize", {"desired_ram": want * MIB})
            r[label] = {"vmm": ch_wait_memory(api, want, 20), "total_ms": ms(t0), "guest": facts(g),
                        "rss": rss(h.pid)}
        r["cpus_up_2"] = cpus(g, 2)
        r["cpus_down_1"] = cpus(g, 1)
        api.put("/api/v1/vm.resize", {"desired_ram": 1024 * MIB})
        r["used_up_1024"] = {"vmm": ch_wait_memory(api, 1024, 20)}
        r["used_fill_600"] = g.exec(["/bin/sh", "-c", "mount -o remount,size=1500M /dev/shm; head -c 600M /dev/zero > /dev/shm/fill; echo $?"],
                                    timeout_ms=30000).get("stdout", b"").decode().strip()
        r["used_guest"] = facts(g)
        t0 = now()
        api.put("/api/v1/vm.resize", {"desired_ram": 512 * MIB})
        r["used_down_512"] = {"vmm": ch_wait_memory(api, 512, 10), "total_ms": ms(t0)}
        r["used_down_512_guest"] = facts(g)
        r["used_dmesg"] = g.exec(["/bin/sh", "-c", "dmesg | grep -i -E 'out of memory|killed process|oom' | tail -3"],
                                 timeout_ms=10000).get("stdout", b"").decode().strip()
    elif name == "balloon":
        for label, want in (("up_1024", 1024), ("down_512", 512), ("up_2048", 2048), ("down_512_again", 512)):
            t0 = now()
            api.put("/api/v1/vm.resize", {"desired_balloon": (size_mib - want) * MIB})
            r[label] = {"vmm": ch_wait_memory(api, want, 20), "total_ms": ms(t0), "guest": facts(g),
                        "rss": rss(h.pid)}
        r["cpus_up_2"] = cpus(g, 2)
        r["cpus_down_1"] = cpus(g, 1)
        # the same shrink under use as virtio-mem's: grown to 1024, 600 MiB in tmpfs, then 512 asked
        api.put("/api/v1/vm.resize", {"desired_balloon": (size_mib - 1024) * MIB})
        r["used_up_1024"] = {"vmm": ch_wait_memory(api, 1024, 20)}
        r["used_fill_600"] = g.exec(["/bin/sh", "-c", "mount -o remount,size=1500M /dev/shm; head -c 600M /dev/zero > /dev/shm/fill; echo $?"],
                                    timeout_ms=30000).get("stdout", b"").decode().strip()
        r["used_guest"] = facts(g)
        t0 = now()
        api.put("/api/v1/vm.resize", {"desired_balloon": (size_mib - 512) * MIB})
        r["used_down_512"] = {"vmm": ch_wait_memory(api, 512, 10), "total_ms": ms(t0)}
        r["used_down_512_guest"] = facts(g)
        r["used_dmesg"] = g.exec(["/bin/sh", "-c", "dmesg | grep -i -E 'out of memory|killed process|oom' | tail -3"],
                                 timeout_ms=10000).get("stdout", b"").decode().strip()
    elif name == "cpu-hotplug":
        t0 = now()
        api.put("/api/v1/vm.resize", {"desired_vcpus": 2})
        r["vmm_up_2_ms"] = ms(t0)
        seen = None
        t1 = now()
        while now() - t1 < 10:
            f = facts(g)
            if f.get("present") not in (None, "0"):
                seen = f
                break
            time.sleep(0.05)
        r["guest_sees_cpu1"] = {"ms": ms(t1), "facts": seen}
        r["online_2"] = cpus(g, 2)
        t2 = now()
        api.put("/api/v1/vm.resize", {"desired_vcpus": 1})
        r["vmm_down_1_ms"] = ms(t2)
        time.sleep(1)
        r["after_down"] = facts(g)


def run_ch(a, work: pathlib.Path) -> dict:
    eng = VerboseCH(ch_bin=a.ch_bin, memory_restore_mode="CopyOnWrite", boot_timeout=60)
    res: dict = {"version": eng.version()}
    variants = [
        ("plain", {"boot_vcpus": 1, "max_vcpus": 1}, {"size": 512 * MIB}, 0, ""),
        ("virtio-mem", {"boot_vcpus": 4, "max_vcpus": 4},
         {"size": 512 * MIB, "hotplug_method": "VirtioMem", "hotplug_size": 1536 * MIB}, 0,
         " maxcpus=1 memhp_default_state=online_movable"),
        ("balloon", {"boot_vcpus": 4, "max_vcpus": 4}, {"size": 2048 * MIB}, 1536, " maxcpus=1"),
        ("cpu-hotplug", {"boot_vcpus": 1, "max_vcpus": 4}, {"size": 512 * MIB}, 0, ""),
    ]
    variants += [(n + "-sparse", c, m, b, x) for n, c, m, b, x in variants if n in ("virtio-mem", "balloon")]
    for name, c, m, b, x in variants:
        if a.ch_variants and name not in a.ch_variants.split(","):
            continue
        try:
            res[name] = ch_variant(eng, a, work, name, c, m, b, x, sparse=name.endswith("-sparse"))
        except Exception as e:  # noqa: BLE001
            res[name] = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1200:]}
    return res


# -- QEMU -----------------------------------------------------------------------------------------------------------
def qemu_boot(a, work: pathlib.Path, accel: str, elastic: bool, i: int, cpus_el: bool = True,
              mem_el: bool = True) -> dict:
    eng = QemuEngine(qemu_bin=a.qemu_bin, accel=accel, seccomp=True, boot_timeout=180)
    d = work / f"qemu-{accel}-{'el' if elastic else 'plain'}-{i}"
    d.mkdir()
    _link_or_copy(pathlib.Path(a.kernel), d / "vmlinux")
    _link_or_copy(pathlib.Path(a.rootfs), d / "rootfs.ext4")
    _sparse_copy(pathlib.Path(a.scratch), d / "scratch.ext4")
    cid = random.randint(1 << 16, (1 << 31) - 1)
    cpus_el, mem_el = cpus_el and elastic, mem_el and elastic
    cmdline = a.cmdline + (" maxcpus=1" if cpus_el else "") + (" memhp_default_state=online_movable" if mem_el else "")
    if mem_el and a.qemu_mem_cmdline:
        cmdline += " " + a.qemu_mem_cmdline
    cmd = eng.command(d, cmdline, 4 if cpus_el else 1, 512, cid, network=False)
    # the template's rootfs is hardlinked from Cloud Hypervisor's snapshot, whose warm VMs hold a lock on it
    # (measured: "Failed to get "consistent read" lock"); the probe's VMs only read it
    cmd = [x + ",file.locking=off" if x.startswith("id=rootfs,") else x for x in cmd]
    if mem_el:
        cmd[cmd.index("-m") + 1] = "512M,maxmem=2048M"
        cmd += ["-object", "memory-backend-ram,id=vmem0,size=1536M",
                "-device", "virtio-mem-pci,id=vm0,memdev=vmem0,requested-size=0"]
    out: dict = {"accel": accel, "elastic": elastic, "cpus_el": cpus_el, "mem_el": mem_el}
    t0 = now()
    with open(d / "qemu.log", "ab") as log:
        proc = subprocess.Popen(cmd, cwd=str(d), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True, close_fds=True)
    g = None
    try:
        g, _ = eng._wait_guest(proc, cid, 180)
        out["boot_to_guest_ms"] = ms(t0)
        out["guest"] = facts(g)
        out["rss"] = rss(proc.pid)
        r = g.exec(["/bin/sh", "-c", "dmesg | grep -i -m3 -E 'software IO TLB|swiotlb|PCI-DMA'"], timeout_ms=10000)
        out["dmesg_swiotlb"] = r.get("stdout", b"").decode(errors="replace").strip().splitlines()
        if cpus_el and mem_el and i == 0:
            q = QMP(d / "qmp.sock")
            try:
                r: dict = {}
                for label, want in (("up_1024", 512), ("down_512", 0), ("up_2048", 1536), ("down_512_again", 0)):
                    t1 = now()
                    q.cmd("qom-set", path="/machine/peripheral/vm0", property="requested-size", value=want * MIB)
                    while True:
                        size = int(q.cmd("qom-get", path="/machine/peripheral/vm0", property="size"))
                        if size == want * MIB or now() - t1 > 20:
                            break
                        time.sleep(0.02)
                    r[label] = {"ms": ms(t1), "plugged_mib": size // MIB, "guest": facts(g), "rss": rss(proc.pid)}
                r["cpus_up_2"] = cpus(g, 2)
                r["guest_after_up"] = facts(g)
                r["cpus_down_1"] = cpus(g, 1)
                out["resize"] = r
            finally:
                q.close()
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
        out["log"] = (d / "qemu.log").read_text(errors="replace")[-600:]
        out["serial"] = (d / "serial.log").read_text(errors="replace")[-600:] if (d / "serial.log").exists() else ""
    finally:
        if g is not None:
            g.close()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        shutil.rmtree(d, ignore_errors=True)
    return out


def run_qemu(a, work: pathlib.Path) -> dict:
    res: dict = {"version": QemuEngine(qemu_bin=a.qemu_bin).version()}
    for accel in a.qemu_accels.split(","):
        if accel == "kvm" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
            res[accel] = {"skipped": "no /dev/kvm"}
            continue
        if a.qemu_split:
            # which part of the elastic command line costs the guest memory
            res[accel] = {"cpus_only": [qemu_boot(a, work, accel, True, i + 1, mem_el=False) for i in range(a.boots)],
                          "memory_only": [qemu_boot(a, work, accel, True, i + 1, cpus_el=False)
                                          for i in range(a.boots)]}
            continue
        res[accel] = {"plain": [qemu_boot(a, work, accel, False, i) for i in range(a.boots)],
                      "elastic": [qemu_boot(a, work, accel, True, i) for i in range(a.boots)]}
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--rootfs", required=True)
    ap.add_argument("--scratch", required=True)
    ap.add_argument("--cmdline", required=True, help="the template's boot args, without a network")
    ap.add_argument("--clones", type=int, default=3)
    ap.add_argument("--boots", type=int, default=3)
    ap.add_argument("--ch-bin", default="cloud-hypervisor")
    ap.add_argument("--qemu-bin", default="qemu-system-x86_64")
    ap.add_argument("--qemu-accels", default="tcg,kvm")
    ap.add_argument("--qemu-split", action="store_true", help="boot the vCPU part and the memory part on their own")
    ap.add_argument("--qemu-mem-cmdline", default="", help="kernel arguments added with the memory part")
    ap.add_argument("--only", choices=("ch", "qemu"))
    ap.add_argument("--ch-variants", default="", help="comma-separated: plain, virtio-mem, balloon, cpu-hotplug, "
                    "virtio-mem-sparse, balloon-sparse (default: all)")
    ap.add_argument("--work", default="/var/lib/sandredu")
    a = ap.parse_args()
    work = pathlib.Path(tempfile.mkdtemp(prefix="probe-elastic-", dir=a.work))
    out: dict = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cmdline": a.cmdline}
    try:
        if a.only in (None, "ch"):
            out["cloud-hypervisor"] = run_ch(a, work)
        if a.only in (None, "qemu"):
            out["qemu"] = run_qemu(a, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out["ended"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    json.dump(out, sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())

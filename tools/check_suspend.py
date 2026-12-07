#!/usr/bin/env python3
"""Suspend to disk (decision D14, item 4), measured through the API as a project member would, on the host it runs on
(the test VM's all-in-one host: it reads the VM's process and the host's memory from /proc).

A sandbox of `--template` holds state in its memory (a process counting in a loop, `--fill-mb` of random bytes in
/dev/shm) and a file on its disk. Then: suspend it (how long, what it wrote, is its VM's process gone, how much host
memory came back, what it still books in Placement); its next command wakes it (how long, the counting process still
the same one and still counting, the memory and the file as they were, the guest's clock, its network); a second
suspend and a wake by the resume action. With `--docker`: Docker installed and a container running in it first
(about 30 s), and the container still answers after the wake. Times every step; deletes everything it made.

Prints one JSON line with every check and `ok`.
`memory_read_before` and `memory_kept` time the same read of the bytes in /dev/shm before the suspend and right after
the wake: after a wake the VM's memory comes from its file on disk as the guest touches it.

Usage: check_suspend.py [--template ubuntu-node-v2] [--memory-mb 1024] [--fill-mb 400] [--docker]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time

import openstack

from sandredu.client import Client

COUNTER = ("setsid nohup sh -c 'i=0; while :; do i=$((i+1)); echo $i > /tmp/counter; sleep 1; done' "
           ">/dev/null 2>&1 & echo $!")
DOCKER = ("set -e; export DEBIAN_FRONTEND=noninteractive; apt-get update -qq; apt-get install -y -qq "
          "--no-install-recommends docker.io busybox-static >/tmp/apt.log 2>&1; mkdir -p /run/sandredu-scratch; "
          "mountpoint -q /run/sandredu-scratch || mount -o noatime /dev/vdb /run/sandredu-scratch; mkdir -p "
          "/run/sandredu-scratch/docker /var/lib/docker; mountpoint -q /var/lib/docker || mount --bind "
          "/run/sandredu-scratch/docker /var/lib/docker; nohup dockerd --storage-driver=overlay2 >/tmp/dockerd.log "
          "2>&1 & for i in $(seq 60); do docker info >/dev/null 2>&1 && break; sleep 0.5; done; rm -rf /tmp/bb; "
          "mkdir -p /tmp/bb; cp /bin/busybox /tmp/bb/busybox; tar -C /tmp/bb -c . | docker import - local/busybox:1 "
          ">/dev/null; docker run -d --name web local/busybox:1 /busybox sleep 100000 >/dev/null; sleep 1; "
          "docker inspect -f '{{.State.Running}}' web")


def mem_available_kb() -> int:
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    return 0


def vm_pids(sid: str) -> list[int]:
    """The sandbox's VMM processes on this host (Firecracker under the jailer runs with --id <its id>)."""
    out = subprocess.run(["pgrep", "-f", "--", f"--id {sid[:64]}"], capture_output=True, text=True).stdout
    return [int(p) for p in out.split()]


def rss_kb(pids: list[int]) -> int:
    total = 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1])
        except OSError:
            pass
    return total


VM_CLASSES = ("VCPU", "MEMORY_MB", "CUSTOM_SANDREDU_VCPU", "CUSTOM_SANDREDU_MEMORY_MB")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--memory-mb", type=int, default=1024)
    ap.add_argument("--fill-mb", type=int, default=400)
    ap.add_argument("--docker", action="store_true")
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    c = Client(conn.session)
    checks: dict[str, object] = {}
    times: dict[str, float] = {}
    sid = None

    def run(name: str, command: str, timeout_s: int = 120, expect: str | None = None) -> str:
        t0 = time.monotonic()
        r = c.sandbox_exec(sid, ["sh", "-c", command], timeout_ms=timeout_s * 1000)
        times[name] = round(time.monotonic() - t0, 3)
        out = (r.get("stdout") or "").strip()
        ok = r.get("exit_code") == 0 and (expect is None or expect in out)
        checks[name] = {"ok": ok, "stdout": out[-300:], **({} if ok else {"stderr": (r.get("stderr") or "")[-300:],
                                                                         "exit_code": r.get("exit_code")})}
        return out

    def booked() -> dict[str, int]:
        r = conn.session.get(f"/allocations/{sid}", endpoint_filter={"service_type": "placement"},
                             headers={"OpenStack-API-Version": "placement 1.38"})
        out: dict[str, int] = {}
        for res in (r.json().get("allocations") or {}).values():
            out.update(res.get("resources") or {})
        return out

    def status() -> str:
        return c.request("GET", f"/v1/sandboxes/{sid}")["sandbox"]["status"]

    try:
        t0 = time.monotonic()
        sid = c.sandbox_create(a.template, memory_mb=a.memory_mb, timeout_s=3600, name="suspend-check")["id"]
        times["create"] = round(time.monotonic() - t0, 3)
        if a.docker:
            run("docker_container_running", DOCKER, timeout_s=1200, expect="true")
        pid = run("counter_started", COUNTER)
        run("fill_memory", f"head -c {a.fill_mb}M /dev/urandom > /dev/shm/blob && sha256sum /dev/shm/blob | "
                           "cut -c1-16")
        blob = checks["fill_memory"]["stdout"] if isinstance(checks["fill_memory"], dict) else ""
        run("write_file", "echo kept-on-disk > /root/notes.txt && sync && cat /root/notes.txt", expect="kept-on-disk")
        # the same read as memory_kept after the wake, before the suspend: what reading the memory costs either way
        run("memory_read_before", "sha256sum /dev/shm/blob | cut -c1-16", expect=blob)
        time.sleep(3)
        before = run("counter_before", "cat /tmp/counter")
        pids = vm_pids(sid)
        rss_before, avail_before = rss_kb(pids), mem_available_kb()
        booked_before = booked()
        checks["vm_before"] = {"ok": bool(pids), "pids": pids, "rss_kb": rss_before, "booked": booked_before}

        t0 = time.monotonic()
        r = c.sandbox_suspend(sid)
        times["suspend"] = round(time.monotonic() - t0, 3)
        time.sleep(1)
        left, avail_after = vm_pids(sid), mem_available_kb()
        held = booked()
        checks["suspend"] = {"ok": status() == "suspended" and not left and not set(VM_CLASSES) & set(held),
                             "result": r.get("result"), "status": status(),
                             "vm_pids_left": left, "host_mem_available_gained_kb": avail_after - avail_before,
                             "booked": held}

        time.sleep(5)
        t0 = time.monotonic()
        after = run("woken_by_command", "cat /tmp/counter")
        times["wake_by_command_total"] = round(time.monotonic() - t0, 3)
        time.sleep(2)
        later = run("counter_goes_on", f"kill -0 {pid} && cat /tmp/counter")
        checks["counter"] = {"ok": int(after or 0) >= int(before or 0) and int(later or 0) > int(after or 0),
                             "before": before, "after_wake": after, "two_s_later": later, "pid": pid}
        run("memory_kept", "sha256sum /dev/shm/blob | cut -c1-16", expect=blob)
        run("file_kept", "cat /root/notes.txt", expect="kept-on-disk")
        guest_now = run("guest_clock", "date +%s.%N")
        checks["guest_clock"] = {"ok": abs(float(guest_now or 0) - time.time()) < 3.0,
                                 "skew_s": round(float(guest_now or 0) - time.time(), 3)}
        run("network", "getent hosts archive.ubuntu.com >/dev/null && wget -q -T 10 -O - "
                       "http://archive.ubuntu.com/ubuntu/dists/noble/Release | head -c 60", expect="Origin: Ubuntu")
        if a.docker:
            # the container that ran before the suspend still runs and answers, and a new one starts
            run("docker_container_after_wake", "docker exec web /busybox echo still-here && docker inspect -f "
                                               "'{{.State.Running}}' web && docker run --rm local/busybox:1 /busybox "
                                               "echo new-container", expect="new-container")
        pids2 = vm_pids(sid)
        again = booked()
        checks["vm_after_wake"] = {"ok": bool(pids2) and status() == "running" and again == booked_before,
                                   "rss_kb_right_after": rss_kb(pids2), "booked": again}

        t0 = time.monotonic()
        c.sandbox_suspend(sid)
        times["suspend_again"] = round(time.monotonic() - t0, 3)
        t0 = time.monotonic()
        c.sandbox_action(sid, "resume")
        times["wake_by_resume"] = round(time.monotonic() - t0, 3)
        run("after_second_wake", "cat /root/notes.txt", expect="kept-on-disk")
    except Exception as e:  # noqa: BLE001
        checks["error"] = f"{type(e).__name__}: {e}"
    finally:
        if sid:
            try:
                c.sandbox_delete(sid)
            except Exception as e:  # noqa: BLE001
                checks["cleanup"] = f"failed: {e}"
    names = ["counter_started", "fill_memory", "write_file", "memory_read_before", "vm_before", "suspend", "woken_by_command", "counter", "memory_kept",
             "file_kept", "guest_clock", "network", "vm_after_wake", "after_second_wake"]
    if a.docker:
        names += ["docker_container_running", "docker_container_after_wake"]
    ok = "error" not in checks and all(isinstance(checks.get(n), dict) and checks[n].get("ok") for n in names)
    print(json.dumps({"ok": ok, "template": a.template, "memory_mb": a.memory_mb, "fill_mb": a.fill_mb,
                      "docker": a.docker, "seconds": times, "checks": checks}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

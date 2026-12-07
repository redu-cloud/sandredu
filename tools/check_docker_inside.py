#!/usr/bin/env python3
"""Docker inside a sandbox, end to end (decision D14, item 1), through the API as a project member would.

In a sandbox of `--template`: install Docker from Ubuntu's archive (docker.io, with busybox-static for a local image),
put /var/lib/docker on the scratch disk's ext4 (the sandbox's root is an overlay, and Docker's overlay2 driver cannot
stack on one), start dockerd as a background command, then import a local image (no registry pull: busybox from the
same archive), run a container, reach the network from inside it (the archive's Release file through docker0's NAT
and the sandbox's own egress) and build an image from a Dockerfile. Times every step; deletes the sandbox it made.

Prints one JSON line with every check and `ok`.
Usage: check_docker_inside.py [--template ubuntu-node-v2] [--memory-mb 1024]
"""
from __future__ import annotations

import argparse
import json
import time

import openstack

from sandredu.client import Client

SETUP_STORAGE = ("set -e; mkdir -p /run/sandredu-scratch; mountpoint -q /run/sandredu-scratch || "
                 "mount -o noatime /dev/vdb /run/sandredu-scratch; mkdir -p /run/sandredu-scratch/docker "
                 "/var/lib/docker; mountpoint -q /var/lib/docker || mount --bind /run/sandredu-scratch/docker "
                 "/var/lib/docker; findmnt -no FSTYPE --target /var/lib/docker")
LOCAL_IMAGE = ("set -e; rm -rf /tmp/bb; mkdir -p /tmp/bb; cp /bin/busybox /tmp/bb/busybox; "
               "tar -C /tmp/bb -c . | docker import - local/busybox:1 >/dev/null; docker images --format "
               "'{{.Repository}}:{{.Tag}} {{.Size}}' local/busybox")
DOCKERFILE = 'FROM local/busybox:1\nRUN ["/busybox", "sh", "-c", "/busybox echo built-in-a-sandbox > /built"]\n'


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--memory-mb", type=int, default=1024)
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    checks: dict[str, object] = {}
    times: dict[str, float] = {}

    def run(name: str, command: str, timeout_s: int = 120, expect: str | None = None) -> dict:
        t0 = time.monotonic()
        r = c.sandbox_exec(sid, ["sh", "-c", command], timeout_ms=timeout_s * 1000)
        times[name] = round(time.monotonic() - t0, 2)
        ok = r.get("exit_code") == 0 and (expect is None or expect in (r.get("stdout") or ""))
        checks[name] = {"ok": ok, "exit_code": r.get("exit_code"), "signal": r.get("signal"),
                        "stdout": (r.get("stdout") or "")[-400:], "stderr": (r.get("stderr") or "")[-400:]}
        return r

    t0 = time.monotonic()
    sb = c.sandbox_create(a.template, memory_mb=a.memory_mb, timeout_s=3600, name="docker-inside-check")
    sid = sb["id"]
    times["create"] = round(time.monotonic() - t0, 2)
    try:
        run("kernel_and_cgroup", "uname -r; stat -fc %T /sys/fs/cgroup; cat /sys/fs/cgroup/cgroup.controllers",
            expect="cgroup2fs")
        run("apt_install", "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y -qq "
            "--no-install-recommends docker.io busybox-static >/tmp/apt.log 2>&1; rc=$?; tail -3 /tmp/apt.log; "
            "dpkg-query -W -f '${Package} ${Version}\\n' docker.io containerd runc busybox-static iptables; "
            "exit $rc", timeout_s=1200, expect="docker.io")
        run("storage_on_ext4", SETUP_STORAGE, expect="ext4")
        t1 = time.monotonic()
        bg = c.exec_start(sid, ["sh", "-c", "exec dockerd --storage-driver=overlay2 >/tmp/dockerd.log 2>&1"])
        ready = False
        while time.monotonic() - t1 < 90:
            r = c.sandbox_exec(sid, ["sh", "-c", "docker info --format '{{.Driver}} {{.CgroupDriver}} "
                                                 "{{.CgroupVersion}} {{.ServerVersion}}' 2>/dev/null"],
                               timeout_ms=15000)
            if r.get("exit_code") == 0 and (r.get("stdout") or "").strip():
                ready = True
                checks["dockerd_info"] = (r.get("stdout") or "").strip()
                break
            time.sleep(1)
        times["dockerd_ready"] = round(time.monotonic() - t1, 2)
        checks["dockerd_ready"] = {"ok": ready, "exec": bg.get("id")}
        if not ready:
            run("dockerd_log", "tail -40 /tmp/dockerd.log")
        else:
            run("local_image", LOCAL_IMAGE, expect="local/busybox:1")
            run("container_runs", "docker run --rm local/busybox:1 /busybox echo hello-from-a-container",
                expect="hello-from-a-container")
            run("container_network", "docker run --rm local/busybox:1 /busybox wget -q -O - "
                "http://archive.ubuntu.com/ubuntu/dists/noble/Release | head -c 120", timeout_s=120,
                expect="Origin: Ubuntu")
            run("docker_build", f"set -e; rm -rf /tmp/ctx; mkdir -p /tmp/ctx; printf '%s' '{DOCKERFILE}' > "
                "/tmp/ctx/Dockerfile; DOCKER_BUILDKIT=0 docker build -q -t local/built:1 /tmp/ctx >/dev/null; "
                "docker run --rm local/built:1 /busybox cat /built", timeout_s=180, expect="built-in-a-sandbox")
            run("memory_after", "free -m | sed -n 2p; df -h /var/lib/docker | tail -1")
    finally:
        try:
            c.sandbox_delete(sid)
        except Exception as e:  # noqa: BLE001
            checks["delete"] = f"failed: {e}"
    names = ["kernel_and_cgroup", "apt_install", "storage_on_ext4", "dockerd_ready", "local_image",
             "container_runs", "container_network", "docker_build"]
    ok = all(isinstance(checks.get(n), dict) and checks[n].get("ok") for n in names)
    print(json.dumps({"ok": ok, "template": a.template, "memory_mb": a.memory_mb, "sandbox": sid,
                      "seconds": times, "checks": checks}))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

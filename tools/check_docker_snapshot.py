#!/usr/bin/env python3
"""Docker ready in a new sandbox in about a second: a user snapshot of a sandbox with Docker installed and running
(decision D14, item 1b), through the API as a project member would.

A template with Docker in its root filesystem needs an image build of its own (scripts/build-template.sh has no apt
step); a snapshot needs nothing new. In a sandbox of `--template`: Docker from Ubuntu's archive (docker.io and
busybox-static, as tools/check_docker_inside.py), /var/lib/docker on the scratch disk's ext4, dockerd started detached
from a command (a background command would refuse the snapshot), a local image imported (no registry pull). A
snapshot of it; then a sandbox from the snapshot: is dockerd answering at once, does a container run, does a container
reach the network; and a fork, the same. Times every step; deletes everything it made.

Prints one JSON line with every check and `ok`.
Usage: check_docker_snapshot.py [--template ubuntu-node-v2] [--memory-mb 1024]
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
START_DOCKERD = "nohup dockerd --storage-driver=overlay2 >/tmp/dockerd.log 2>&1 &"
LOCAL_IMAGE = ("set -e; rm -rf /tmp/bb; mkdir -p /tmp/bb; cp /bin/busybox /tmp/bb/busybox; "
               "tar -C /tmp/bb -c . | docker import - local/busybox:1 >/dev/null; docker images --format "
               "'{{.Repository}}:{{.Tag}}' local/busybox")
INFO = "docker info --format '{{.Driver}} {{.ServerVersion}}' 2>/dev/null"
RUN = "docker run --rm local/busybox:1 /busybox echo hello-from-a-container"
NET = ("docker run --rm local/busybox:1 /busybox wget -q -O - http://archive.ubuntu.com/ubuntu/dists/noble/Release "
       "| head -c 120")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--memory-mb", type=int, default=1024)
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    checks: dict[str, object] = {}
    times: dict[str, float] = {}
    made: list[str] = []
    snap_id = None

    def run(sid: str, name: str, command: str, timeout_s: int = 120, expect: str | None = None) -> bool:
        t0 = time.monotonic()
        r = c.sandbox_exec(sid, ["sh", "-c", command], timeout_ms=timeout_s * 1000)
        times[name] = round(time.monotonic() - t0, 2)
        ok = r.get("exit_code") == 0 and (expect is None or expect in (r.get("stdout") or ""))
        checks[name] = {"ok": ok, "exit_code": r.get("exit_code"), "stdout": (r.get("stdout") or "")[-200:],
                        **({} if ok else {"stderr": (r.get("stderr") or "")[-300:]})}
        return ok

    def docker_ready(sid: str, name: str, within: float = 90) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < within:
            r = c.sandbox_exec(sid, ["sh", "-c", INFO], timeout_ms=15000)
            if r.get("exit_code") == 0 and (r.get("stdout") or "").strip():
                times[name] = round(time.monotonic() - t0, 2)
                checks[name] = {"ok": True, "info": (r.get("stdout") or "").strip()}
                return True
            time.sleep(0.5)
        checks[name] = {"ok": False}
        return False

    try:
        t0 = time.monotonic()
        sb = c.sandbox_create(a.template, memory_mb=a.memory_mb, timeout_s=3600, name="docker-snapshot-check")
        times["create_base"] = round(time.monotonic() - t0, 2)
        base = sb["id"]
        made.append(base)
        if not (run(base, "apt_install", "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get "
                    "install -y -qq --no-install-recommends docker.io busybox-static >/tmp/apt.log 2>&1; rc=$?; "
                    "dpkg-query -W -f '${Package} ${Version}\\n' docker.io; exit $rc", timeout_s=1200,
                    expect="docker.io")
                and run(base, "storage_on_ext4", SETUP_STORAGE, expect="ext4")
                and run(base, "start_dockerd", START_DOCKERD)
                and docker_ready(base, "dockerd_ready_base")
                and run(base, "local_image", LOCAL_IMAGE, expect="local/busybox:1")):
            raise RuntimeError("the base sandbox did not get Docker running")
        run(base, "base_container_network", NET, expect="Origin: Ubuntu")
        t0 = time.monotonic()
        snap = c.request("POST", f"/v1/sandboxes/{base}/snapshots", json={"name": "docker-ready"})["snapshot"]
        times["snapshot"] = round(time.monotonic() - t0, 2)
        snap_id = snap["id"]
        checks["snapshot"] = {k: snap.get(k) for k in ("status", "size_bytes", "memory_mb")}
        t0 = time.monotonic()
        child = c.request("POST", "/v1/sandboxes", json={"snapshot": snap_id, "name": "docker-from-snapshot",
                                                         "timeout_s": 900})["sandbox"]
        times["create_from_snapshot"] = round(time.monotonic() - t0, 2)
        made.append(child["id"])
        docker_ready(child["id"], "dockerd_ready_in_child", within=30)
        run(child["id"], "child_container_runs", RUN, expect="hello-from-a-container")
        if not run(child["id"], "child_container_network", NET, expect="Origin: Ubuntu"):
            # what the guest itself resolves, and what a container is given
            run(child["id"], "child_guest_resolves", "getent hosts archive.ubuntu.com | head -1; cat /etc/resolv.conf")
            run(child["id"], "child_container_resolv", "docker run --rm local/busybox:1 /busybox cat /etc/resolv.conf; "
                "docker run --rm local/busybox:1 /busybox nslookup archive.ubuntu.com 2>&1 | head -6")
            run(child["id"], "child_container_by_address", "docker run --rm local/busybox:1 /busybox wget -q -T 10 -O - "
                "http://$(getent hosts archive.ubuntu.com | awk '{print $1; exit}')/ubuntu/dists/noble/Release "
                "--header 'Host: archive.ubuntu.com' | head -c 60")
        t0 = time.monotonic()
        fork = c.request("POST", f"/v1/sandboxes/{base}/action", json={"action": "fork", "name": "docker-fork",
                                                                        "timeout_s": 900})
        times["fork"] = round(time.monotonic() - t0, 2)
        made.append(fork["sandbox"]["id"])
        run(fork["sandbox"]["id"], "fork_container_runs", RUN, expect="hello-from-a-container")
        run(base, "base_still_runs_containers", RUN, expect="hello-from-a-container")
    except Exception as e:  # noqa: BLE001
        checks["error"] = f"{type(e).__name__}: {e}"
    finally:
        if snap_id:
            try:
                c.request("DELETE", f"/v1/snapshots/{snap_id}")
            except Exception as e:  # noqa: BLE001
                checks["cleanup_snapshot"] = f"failed: {e}"
        for sid in made:
            try:
                c.sandbox_delete(sid)
            except Exception as e:  # noqa: BLE001
                checks[f"cleanup_{sid}"] = f"failed: {e}"
    names = ["apt_install", "storage_on_ext4", "dockerd_ready_base", "local_image", "base_container_network",
             "dockerd_ready_in_child",
             "child_container_runs", "child_container_network", "fork_container_runs", "base_still_runs_containers"]
    ok = "error" not in checks and all(isinstance(checks.get(n), dict) and checks[n].get("ok") for n in names)
    print(json.dumps({"ok": ok, "template": a.template, "memory_mb": a.memory_mb, "seconds": times,
                      "checks": checks}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

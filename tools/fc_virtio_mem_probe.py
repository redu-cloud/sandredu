#!/usr/bin/env python3
"""Boot one Firecracker microVM with a virtio-mem region and ask its guest to plug memory: does live resize work on
this host? Prints the host's address width, the region's address as the guest found it, what the guest plugged, and
the guest's virtio_mem lines. Deletes what it made.

Made 21 Nov 2026 for a production host (Xeon E-2176G, 39 physical address bits): Firecracker 1.17 puts the region at
512 GiB, out of that CPU's reach, so the guest cannot reserve it ("could not reserve device region") and plugs
nothing. Run as root on a host with KVM:

    fc_virtio_mem_probe.py --firecracker BIN --kernel vmlinux --rootfs rootfs.ext4 [--region-mib 7680] [--plug-mib 1024]

The VM boots as an elastic template does in sandredu/engines/firecracker.py: the template's boot args (without
`quiet`, so the guest's virtio_mem lines reach the console) plus memhp_default_state=online_movable, a read-only
rootfs, a scratch drive, vsock and entropy, then a PATCH /hotplug/memory as a resize sends.
"""
import argparse
import http.client
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import tempfile
import time

BOOT_ARGS = "console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest"


class _Uds(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=10)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(self._path)
        self.sock = s


def call(sock: str, method: str, path: str, body=None) -> dict:
    c = _Uds(sock)
    c.request(method, path, body=None if body is None else json.dumps(body),
              headers={"Content-Type": "application/json", "Accept": "application/json"})
    r = c.getresponse()
    data = r.read()
    c.close()
    if r.status >= 300:
        raise RuntimeError(f"{method} {path}: {r.status} {data[:300].decode(errors='replace')}")
    return json.loads(data) if data else {}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--firecracker", required=True)
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--rootfs", required=True)
    ap.add_argument("--region-mib", type=int, default=7680)    # an elastic template's 512 MiB to 8 GiB range
    ap.add_argument("--plug-mib", type=int, default=1024)
    ap.add_argument("--boot-mib", type=int, default=512)
    ap.add_argument("--vcpus", type=int, default=2)
    ap.add_argument("--boot-args", default=BOOT_ARGS)
    ap.add_argument("--wait-s", type=float, default=30.0)
    a = ap.parse_args()

    out: dict = {"host_address_sizes": next((ln.split(":", 1)[1].strip() for ln in open("/proc/cpuinfo")
                                             if ln.startswith("address sizes")), "?")}
    wd = pathlib.Path(tempfile.mkdtemp(prefix="fc-vmem-"))
    sock = str(wd / "api.sock")
    scratch = wd / "scratch.ext4"
    subprocess.run(["truncate", "-s", "1G", str(scratch)], check=True)
    subprocess.run(["mkfs.ext4", "-q", "-F", str(scratch)], check=True)
    console = open(wd / "console.log", "wb")
    proc = subprocess.Popen([a.firecracker, "--api-sock", sock, "--level", "Warning"],
                            stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT)
    try:
        for _ in range(200):
            if os.path.exists(sock):
                break
            time.sleep(0.05)
        out["firecracker_version"] = call(sock, "GET", "/version").get("firecracker_version")
        call(sock, "PUT", "/boot-source", {"kernel_image_path": a.kernel,
                                           "boot_args": a.boot_args + " memhp_default_state=online_movable"})
        call(sock, "PUT", "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": a.rootfs,
                                             "is_root_device": True, "is_read_only": True})
        call(sock, "PUT", "/drives/scratch", {"drive_id": "scratch", "path_on_host": str(scratch),
                                              "is_root_device": False, "is_read_only": False})
        call(sock, "PUT", "/machine-config", {"vcpu_count": a.vcpus, "mem_size_mib": a.boot_mib, "smt": False})
        call(sock, "PUT", "/hotplug/memory", {"total_size_mib": a.region_mib})
        call(sock, "PUT", "/vsock", {"guest_cid": 3, "uds_path": str(wd / "v.sock")})
        call(sock, "PUT", "/entropy", {})
        try:
            call(sock, "PUT", "/actions", {"action_type": "InstanceStart"})
        except RuntimeError as e:
            out["start_error"] = str(e)       # the patched build refuses a region it cannot place, at boot
            raise SystemExit
        time.sleep(5)                         # the guest's virtio_mem driver probes early in its boot
        t0 = time.time()
        try:
            call(sock, "PATCH", "/hotplug/memory", {"requested_size_mib": a.plug_mib})
        except RuntimeError as e:
            out["patch_error"] = str(e)
        while time.time() - t0 < a.wait_s:
            if int(call(sock, "GET", "/hotplug/memory").get("plugged_size_mib") or 0) >= a.plug_mib:
                break
            time.sleep(0.5)
        out["plug_wait_s"] = round(time.time() - t0, 1)
        out["hotplug"] = call(sock, "GET", "/hotplug/memory")
    finally:
        proc.kill()
        proc.wait()
        console.close()
        text = (wd / "console.log").read_text(errors="replace")
        out["guest_virtio_mem_lines"] = [ln.strip() for ln in text.splitlines()
                                         if re.search(r"virtio[_-]mem|out of reach|OutOfReach", ln)][:12]
        out["console_tail"] = [ln.strip() for ln in text.splitlines()[-3:]]
        shutil.rmtree(wd, ignore_errors=True)
        print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()

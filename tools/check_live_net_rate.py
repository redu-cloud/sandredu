#!/usr/bin/env python3
"""Measure a sandbox's bandwidth cap (docs/net-rate.md) with real Firecracker on this host, without root: it runs in a
user and network namespace of its own, where it makes tap0 itself, so nothing on the host changes.

    unshare -rn .venv/bin/python tools/check_live_net_rate.py --template .cache/templates/ubuntu-node \\
        --firecracker .cache/fc-bin/redu1/firecracker-v1.17.0-redu1-x86_64 --workdir <short new dir under .cache>

The work directory's path must be short: each VM's vsock socket is <workdir>/<8 characters>/v.sock, and a Unix
socket's path has at most 107 bytes (a load into a long one fails "path must be shorter than SUN_LEN").

It builds the template's snapshot with a NIC, as the agent does, then runs owner processes (sandredu.shim.core.Shim)
from it and times TCP transfers between the guest (Node.js, through the guest agent's exec) and this namespace (tap0's
side, 169.254.0.1), each way: up (the guest sends: Firecracker's tx limiter) and down (the guest receives: rx).

  warm_claim   a warm VM, paused, given the cap at its claim (PATCH, then resume)
  cold_start   a cold start with the cap (loaded paused, PATCH, resumed)
  no_cap       no cap: the baseline, as before
  snap_no_cap  a snapshot of the capped sandbox, restored without a cap (the cap it carries removed)
  woken        the capped sandbox suspended to disk and woken (the cap set before it runs again)

One JSON line per transfer: Mbit/s over the whole transfer and after its first 5 MiB (the bucket's burst passes at
once), and the sandbox's live byte count (Shim.net_bytes) before and after it, then checks of that count (it holds
across pause and a suspend, matches tap0's own counters, starts again for a sandbox made from a snapshot) and a
summary line. Each new sandbox gets a new tap0, as each gets its own namespace on a host. Needs /dev/kvm and
/dev/net/tun; the VM has the template's size (512 MiB)."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sandredu.engines import base  # noqa: E402
from sandredu.engines.firecracker import FirecrackerEngine  # noqa: E402
from sandredu.shim.core import Shim  # noqa: E402

HOST_IP = "169.254.0.1"
MIB = 1024 * 1024
STEADY = 5 * MIB

UPLOAD = r"""
const net = require('net'); const n = +process.argv[1];
const s = net.connect(5001, '169.254.0.1', () => {
  const b = Buffer.alloc(65536, 120); let left = n;
  (function w() {
    while (left > 0) { const c = Math.min(left, b.length); left -= c;
      if (!s.write(c === b.length ? b : b.subarray(0, c))) { s.once('drain', w); return; } }
    s.end();
  })();
});
s.on('close', () => process.exit(0));
"""

DOWNLOAD = r"""
const net = require('net'); const M = 5 * 1024 * 1024;
const s = net.connect(5002, '169.254.0.1'); let n = 0, t0 = null, t5 = null;
s.on('data', d => { const t = process.hrtime.bigint(); if (t0 === null) t0 = t;
  const before = n; n += d.length; if (before < M && n >= M) t5 = t; });
s.on('end', () => { const t = process.hrtime.bigint();
  console.log(JSON.stringify({bytes: n, s: Number(t - t0) / 1e9, s5: t5 ? Number(t - t5) / 1e9 : null, after5: n - M})); });
"""


def sh(*argv: str) -> None:
    subprocess.run(argv, check=True)


def setup_namespace() -> None:
    if os.geteuid() != 0:
        sys.exit("run it inside `unshare -rn` (root in a user and network namespace of its own)")
    sh("ip", "link", "set", "lo", "up")
    fresh_tap()


def fresh_tap() -> None:
    """tap0 made again, with counters at 0: on a host each sandbox has a namespace and a tap0 of its own."""
    subprocess.run(["ip", "link", "del", "tap0"], capture_output=True)
    sh("ip", "tuntap", "add", "dev", "tap0", "mode", "tap")
    sh("ip", "addr", "add", f"{HOST_IP}/30", "dev", "tap0")
    sh("ip", "link", "set", "tap0", "up")


def tap_counters() -> tuple[int, int]:
    """tap0's own counters as `ip` reads them in this namespace: received (the guest sent), transmitted."""
    st = json.loads(subprocess.run(["ip", "-s", "-j", "link", "show", "tap0"], capture_output=True, text=True,
                                   check=True).stdout)[0]["stats64"]
    return int(st["rx"]["bytes"]), int(st["tx"]["bytes"])


def mbit(nbytes: int, seconds: float) -> float:
    return round(nbytes * 8 / seconds / 1e6, 1) if seconds > 0 else 0.0


def upload(shim: Shim, nbytes: int) -> dict:
    """The guest sends nbytes; timed here, from the first byte to the last."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST_IP, 5001))
    srv.listen(1)
    got: dict = {}

    def serve() -> None:
        c, _ = srv.accept()
        n, t0, t5 = 0, None, None
        while True:
            b = c.recv(1 << 20)
            t = time.monotonic()
            if not b:
                break
            if t0 is None:
                t0 = t
            before, n = n, n + len(b)
            if before < STEADY <= n:
                t5 = t
            got["t_last"] = t
        c.close()
        got.update(bytes=n, t0=t0, t5=t5)

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    r = shim.exec(["node", "-e", UPLOAD, str(nbytes)], timeout_ms=600000)
    th.join(60)
    srv.close()
    if r.get("exit_code") != 0 or got.get("bytes") != nbytes:
        raise RuntimeError(f"upload failed: {r} {got}")
    return {"dir": "up", "bytes": nbytes, "mbit": mbit(nbytes, got["t_last"] - got["t0"]),
            "mbit_after_5mib": mbit(nbytes - STEADY, got["t_last"] - got["t5"]),
            "seconds": round(got["t_last"] - got["t0"], 3)}


def download(shim: Shim, nbytes: int) -> dict:
    """The guest receives nbytes; timed in the guest, from the first byte to the end."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST_IP, 5002))
    srv.listen(1)

    def serve() -> None:
        c, _ = srv.accept()
        block = b"y" * (1 << 20)
        left = nbytes
        while left > 0:
            k = min(left, len(block))
            c.sendall(block[:k])
            left -= k
        c.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    r = shim.exec(["node", "-e", DOWNLOAD], timeout_ms=600000)
    th.join(60)
    srv.close()
    out = json.loads((r.get("stdout") or b"{}").decode().strip() or "{}")
    if r.get("exit_code") != 0 or out.get("bytes") != nbytes:
        raise RuntimeError(f"download failed: {r}")
    return {"dir": "down", "bytes": nbytes, "mbit": mbit(nbytes, out["s"]),
            "mbit_after_5mib": mbit(out["after5"], out["s5"]), "seconds": round(out["s"], 3)}


def measure(name: str, shim: Shim, nbytes: int, results: list) -> None:
    for fn in (upload, download):
        before = shim.net_bytes()
        m = {"case": name, "net_rate_mbit": shim.net_rate_mbit, **fn(shim, nbytes)}
        after = shim.net_bytes()
        sent = after["sent_bytes"] - before["sent_bytes"]
        received = after["received_bytes"] - before["received_bytes"]
        moved = sent if m["dir"] == "up" else received
        m.update(counted_sent=sent, counted_received=received, counted_over_payload=round(moved / nbytes, 4))
        print(json.dumps(m), flush=True)
        results.append(m)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--template", required=True, type=pathlib.Path)
    ap.add_argument("--firecracker", required=True)
    ap.add_argument("--workdir", required=True, type=pathlib.Path, help="short: a Unix socket path goes under it")
    ap.add_argument("--mbit", type=int, default=100)
    ap.add_argument("--mb", type=int, default=50, help="MiB per capped transfer (uncapped ones send 4 times more)")
    a = ap.parse_args()
    setup_namespace()
    tpl = json.loads((a.template / "template.json").read_text())
    eng = FirecrackerEngine(firecracker_bin=a.firecracker, use_jailer=False, cgroup_limits=False)
    a.workdir.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    snap = eng.build_snapshot(base.TemplateArtifacts(
        name=tpl["name"], kernel=a.template / tpl["kernel"], rootfs=a.template / tpl["rootfs"],
        scratch=a.template / tpl["scratch"], boot_args=tpl["boot_args"], vcpus=1, memory_mb=512, network=True),
        a.workdir / "template-snapshot")
    print(json.dumps({"built": snap.id, "s": round(time.monotonic() - t0, 1), "network": snap.network,
                      "firecracker": eng.version()}), flush=True)
    capped, free = a.mb * MIB, 4 * a.mb * MIB
    results: list = []
    over: list = []          # VMs whose Firecracker log says a frame was larger than the bucket

    def done(shim: Shim) -> None:
        log = pathlib.Path(shim.handle.workdir) / "firecracker.log" if shim.handle else None
        if log is not None and log.exists() and "tokens from bucket" in log.read_text(errors="replace"):
            over.append(shim.sandbox_id)
        shim.destroy()

    def owner(rate=None, snapshot=snap):
        fresh_tap()
        sid = str(uuid.uuid4())
        return Shim(sid, a.workdir / sid[:8], snapshot, eng, tap="tap0", net_rate_mbit=rate)

    checks: dict = {}

    s = owner()
    s.start(warm=True)
    checks["warm_vm_before_claim"] = {"tap0": tap_counters()}
    s.claim({"project_id": "check"}, net_rate_mbit=a.mbit)
    checks["warm_vm_counts_from_its_claim"] = s.net_bytes()
    measure("warm_claim", s, capped, results)
    done(s)

    s = owner(a.mbit)
    s.start(warm=False)
    s.claim({"project_id": "check"})
    measure("cold_start", s, capped, results)
    # the count is tap0's own: the owner process's reading against `ip`'s, the VM idle
    raw, by_ip = s._tap_bytes(), tap_counters()
    checks["owner_process_reads_tap0"] = {"owner_process": raw, "ip": by_ip, "same": raw == by_ip}
    n0 = s.net_bytes()
    s.pause()
    n1 = s.net_bytes()
    s.resume()
    checks["pause_resume"] = {"before": n0, "paused": n1, "after": s.net_bytes()}
    out = a.workdir / "user-snapshot"
    s.take_snapshot(str(out))
    carried = base.load_snapshot(out).meta.get("net_rate_mbit")
    print(json.dumps({"snapshot_carries": carried}), flush=True)
    n2 = s.net_bytes()
    s.suspend()
    n3 = s.net_bytes()                          # no VMM now: read with `ip`
    s.resume(reason="check")
    checks["suspend_wake"] = {"before": n2, "suspended": n3, "woken": s.net_bytes()}
    measure("woken", s, capped, results)
    done(s)

    s = owner()
    s.start(warm=False)
    s.claim({"project_id": "check"})
    measure("no_cap", s, free, results)
    done(s)

    s = owner(None, base.load_snapshot(out))
    s.start(warm=False)
    s.claim({"project_id": "check"})
    checks["new_sandbox_from_snapshot_starts_at"] = s.net_bytes()
    measure("snap_no_cap", s, free, results)
    done(s)
    print(json.dumps({"checks": checks}), flush=True)
    print(json.dumps({"summary": {r["case"] + "_" + r["dir"]: r["mbit_after_5mib"] for r in results},
                      "counted_over_payload": {r["case"] + "_" + r["dir"]: r["counted_over_payload"] for r in results},
                      "snapshot_carries": carried, "bucket_overconsumption_logs": over,
                      "total_s": round(time.monotonic() - t0, 1)}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""How long an owner process takes to start on this host, in the parts the agent times since 6c301b0 (issue #16):

- spawn_ms: starting `python -m sandredu.cmd.shim` (here with the local launcher; under Kolla the vmm's spawn call);
- socket_ready_ms: until its control socket accepts (Python start, imports, engine and snapshot load, bind);
- status_wait_ms: the status call, which the owner answers once its start() ended (restore, guest connect);

and the owner's own start timings (start_total_ms, restore_ms, guest_connect_ms). A cold start (warm=False) from a
snapshot built by tools/fc_host_bench.py, Firecracker without the jailer: no OpenStack, no network, no root.
Each sandbox is destroyed before the next, and the work directory is removed at the end.

With `--launcher vmm` the owner processes are started as under Kolla: by a sandredu-vmm server (run here in this
process) through its socket, with `--standby N` owner processes started ahead of need (0: off); `--gap-ms` waits
between starts, so the vmm can start the next standby ones meanwhile.

Usage: tools/shim_start_bench.py [--iterations 20] [--launcher local|vmm] [--standby 2] [--gap-ms 300]
                                 [--snapshot .cache/snapshots/ubuntu-24.04-node-1c512m-nonet]
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import statistics
import sys
import tempfile
import threading
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandredu.agent.shims import ShimSupervisor  # noqa: E402
from sandredu.conf import CONF  # noqa: E402
from sandredu.engines import base  # noqa: E402
from sandredu.engines.firecracker import FirecrackerEngine  # noqa: E402

KEYS = ("total_ms", "spawn_ms", "socket_ready_ms", "status_wait_ms", "start_total_ms", "restore_ms",
        "guest_connect_ms")


def stats(values: list[float]) -> dict[str, float]:
    v = sorted(values)
    return {"n": len(v), "median": round(statistics.median(v), 1), "p90": round(v[min(len(v) - 1, int(0.9 * len(v)))], 1),
            "min": round(v[0], 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=20)
    ap.add_argument("--snapshot", default=str(ROOT / ".cache/snapshots/ubuntu-24.04-node-1c512m-nonet"))
    ap.add_argument("--firecracker", default=str(ROOT / ".cache/bin/firecracker"))
    ap.add_argument("--launcher", choices=("local", "vmm"), default="local")
    ap.add_argument("--standby", type=int, default=2)
    ap.add_argument("--gap-ms", type=float, default=300.0)
    a = ap.parse_args()
    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", a.launcher, group="agent")
    snap = base.load_snapshot(pathlib.Path(a.snapshot))
    options = {"firecracker": {"firecracker_bin": a.firecracker, "use_jailer": False}}
    # a short directory: control socket paths must stay under 108 bytes
    work = pathlib.Path(tempfile.mkdtemp(prefix="sr-bench-"))
    rows: list[dict[str, float]] = []
    srv = reg = None
    from_standby = 0
    try:
        sup = ShimSupervisor(work, {"firecracker": FirecrackerEngine(firecracker_bin=a.firecracker)}, options)
        if a.launcher == "vmm":
            from sandredu.vmm.server import Registry, VMMServer

            reg = Registry(str(work), standby=a.standby)
            srv = VMMServer(str(work / "vmm.sock"), reg)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            CONF.set_override("vmm_socket", str(work / "vmm.sock"), group="agent")
            time.sleep(1.0)                                 # the first standby ones import sandredu
        for _ in range(a.iterations):
            if reg is not None and reg.standby_count():
                from_standby += 1
            sid = str(uuid.uuid4())
            t0 = time.perf_counter()
            st = sup.start(sid, "firecracker", snap, warm=False)
            total = (time.perf_counter() - t0) * 1000
            sup.destroy(sid, reason="bench")
            t = st.get("timings") or {}
            rows.append({"total_ms": total, **{k: t[k] for k in KEYS[1:] if isinstance(t.get(k), (int, float))}})
            time.sleep(a.gap_ms / 1000)
    finally:
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if reg is not None:
            for proc in [*reg.procs.values(), *reg._standby]:
                if proc.poll() is None:
                    proc.kill()
        shutil.rmtree(work, ignore_errors=True)
    out = {k: stats([r[k] for r in rows if k in r]) for k in KEYS if any(k in r for r in rows)}
    # what the three parts leave out (the status wait overlaps the owner's own start, which begins as soon as its
    # socket is bound, while the agent looks for the socket every 5 ms)
    gaps = [r["total_ms"] - r["spawn_ms"] - r["socket_ready_ms"] - r["status_wait_ms"]
            for r in rows if all(k in r for k in ("spawn_ms", "socket_ready_ms", "status_wait_ms"))]
    if gaps:
        out["total_less_the_three_parts_ms"] = stats(gaps)
    out["PYTHONDONTWRITEBYTECODE"] = os.environ.get("PYTHONDONTWRITEBYTECODE", "")
    out["launcher"] = a.launcher
    if a.launcher == "vmm":
        out["standby"] = a.standby
        out["starts_that_found_a_standby_process"] = from_standby
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

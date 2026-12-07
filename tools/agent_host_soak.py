#!/usr/bin/env python3
"""The agent's own memory over many sandboxes, on this host: no OpenStack, no network, no root (issue #17).

Runs the agent in this process with real Firecracker, through sandredu-vmm (started as its own process, as in a
deployment) and its owner processes in standby, and repeats: a cold build with its claim (from the template's
snapshot), one command, a destroy. After a warm-up it takes a memory report (sandredu.common.debug.MemoryReporter:
Python objects by type, malloc), and another at the end, and prints what grew. The vmm, owner processes and
Firecracker are other processes, so what grows here is the agent's.

With --warm each cycle is a warm fill (as the conductor's cast starts one), a claim, one command and a destroy.

Usage: tools/agent_host_soak.py [--cycles 300] [--warmup 30] [--warm] [--template .cache/templates/ubuntu-24.04-node]
Needs /dev/kvm, .cache/bin/firecracker and a template (scripts/build-template.sh).
"""

from __future__ import annotations

import argparse
import base64
import json
import pathlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandredu.common import context  # noqa: E402
from sandredu.common.debug import MemoryReporter  # noqa: E402
from sandredu.conf import CONF  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cycles", type=int, default=300)
    ap.add_argument("--warmup", type=int, default=30)
    ap.add_argument("--warm", action="store_true", help="warm fills and claims instead of cold builds")
    ap.add_argument("--template", default=str(ROOT / ".cache/templates/ubuntu-24.04-node"))
    ap.add_argument("--firecracker", default=str(ROOT / ".cache/bin/firecracker"))
    a = ap.parse_args()
    from sandredu.agent.manager import AgentManager
    from sandredu.engines.firecracker import FirecrackerEngine

    tpl = pathlib.Path(a.template)
    meta = json.loads((tpl / "template.json").read_text())
    work = pathlib.Path(tempfile.mkdtemp(prefix="sr-hs-"))          # short: Unix socket paths
    state = work / "state"
    (state / "sandboxes").mkdir(parents=True)
    for opt, value, group in [("state_path", str(state), None), ("firecracker_bin", a.firecracker, "firecracker"),
                              ("use_jailer", False, "firecracker"), ("shim_mode", "process", "agent"),
                              ("shim_launcher", "vmm", "agent"), ("vmm_socket", str(work / "vmm.sock"), "agent"),
                              ("vmm_standby", 2, "agent"), ("network_enabled", False, "agent")]:
        CONF.set_override(opt, value, group=group)
    vmm = subprocess.Popen([sys.executable, "-m", "sandredu.cmd.vmm", "--socket", str(work / "vmm.sock"),
                            "--log-dir", str(state / "sandboxes")], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": str(ROOT)})
    deadline = time.monotonic() + 30
    while not (work / "vmm.sock").exists():
        assert time.monotonic() < deadline and vmm.poll() is None, "the vmm did not start"
        time.sleep(0.05)
    agent = AgentManager(host="h1", placement=None, network=None, conductor=None,
                         engines={"firecracker": FirecrackerEngine(firecracker_bin=a.firecracker)})
    template = {"id": "tpl-hs", "name": "node", "engine": "firecracker", "local_path": str(tpl),
                "boot_args": meta["boot_args"], "warmup": [["node", "-v"]], "vcpus": 1, "memory_mb": 512,
                "visibility": "public"}
    ctx = context.get_admin_context()
    rep = MemoryReporter()
    times: list[float] = []
    first: list[str] = []
    try:
        for i in range(a.warmup + a.cycles):
            if i % 10 == 0:
                agent.report()                                       # what the report loop does every 10 s
            if i == a.warmup:
                agent.drain()
                first = rep.report()
            sid = str(uuid.uuid4())
            sandbox = {"id": sid, "engine": "firecracker", "vcpus": 1, "memory_mb": 512, "disk_gb": 4,
                       "network_id": None, "metadata": {}}
            owner = {"project_id": "p1", "user_id": "u1"}
            t0 = time.perf_counter()
            if a.warm:
                agent.fill_warm(ctx, sandbox, template)                 # a thread, as for the conductor's cast
                agent.drain()
                state = agent.claim(ctx, sid, owner=owner)["state"]
            else:
                state = agent.build_sandbox(ctx, sandbox, template, owner=owner)["claim"]["state"]
            out = agent.exec(ctx, sid, ["sh", "-c", "echo ok"])
            assert state == "running" and base64.b64decode(out["stdout_b64"]).strip() == b"ok", out
            agent.destroy(ctx, sid)
            times.append((time.perf_counter() - t0) * 1000)
        agent.drain()
        last = rep.report()
    finally:
        agent.stop()
        vmm.terminate()                       # its waiting owner processes end when their stdin closes
        vmm.wait(30)
        shutil.rmtree(work, ignore_errors=True)
    times.sort()
    kind = "warm fill" if a.warm else "cold build"
    print(f"{a.cycles} cycles after {a.warmup} to warm up: {kind}, claim, one command, destroy; median "
          f"{times[len(times) // 2]:.1f} ms, p90 {times[int(len(times) * 0.9)]:.1f} ms")
    print("first report (after the warm-up):")
    print("\n".join("  " + line for line in first[:3]))
    print(f"last report ({a.cycles} sandboxes later):")
    print("\n".join("  " + line for line in last))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

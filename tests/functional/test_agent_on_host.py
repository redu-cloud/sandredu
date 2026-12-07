"""The agent, sandredu-vmm and owner processes with real Firecracker on this host: no OpenStack, no network, no root.
A warm fill from the local template (its snapshot built on first use), owner processes from the vmm's standby (the
size the agent sends at its report), a claim and commands, a cold build with its claim, destroys. The path every
deployment runs through, which the unit tests cover only with fakes and inline owner processes.

Skipped unless /dev/kvm, .cache/bin/firecracker and the template in .cache/templates/ubuntu-24.04-node exist (build
them with scripts/build-template.sh and scripts/fetch-downloads.sh).
"""

import base64
import json
import pathlib
import threading
import time
import uuid

import pytest

from sandredu.common import context
from sandredu.conf import CONF

ROOT = pathlib.Path(__file__).resolve().parents[2]
FC = ROOT / ".cache/bin/firecracker"
TPL = ROOT / ".cache/templates/ubuntu-24.04-node"

pytestmark = [pytest.mark.kvm, pytest.mark.skipif(
    not (FC.exists() and (TPL / "template.json").exists() and pathlib.Path("/dev/kvm").exists()),
    reason="needs /dev/kvm, .cache/bin/firecracker and the template in .cache/templates")]


def _wait(cond, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_the_agent_runs_warm_and_cold_sandboxes_through_the_vmm_and_its_standby(short_tmp):
    from sandredu.agent.manager import AgentManager
    from sandredu.engines.firecracker import FirecrackerEngine
    from sandredu.vmm.server import Registry, VMMServer

    work = short_tmp("sr-ag-")
    state = work / "state"
    (state / "sandboxes").mkdir(parents=True)
    overrides = [("state_path", str(state), None), ("firecracker_bin", str(FC), "firecracker"),
                 ("use_jailer", False, "firecracker"), ("shim_mode", "process", "agent"),
                 ("shim_launcher", "vmm", "agent"), ("vmm_socket", str(work / "vmm.sock"), "agent"),
                 ("vmm_standby", 2, "agent"), ("network_enabled", False, "agent")]
    for opt, value, group in overrides:
        CONF.set_override(opt, value, group=group)
    reg = Registry(str(state / "sandboxes"), standby=0)       # as the vmm starts, before the agent says how many
    srv = VMMServer(str(work / "vmm.sock"), reg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    agent = None
    sids: list[str] = []
    try:
        agent = AgentManager(host="h1", placement=None, network=None, conductor=None,
                             engines={"firecracker": FirecrackerEngine(firecracker_bin=str(FC))})
        agent.report()                                        # the vmm's list, then the standby size
        _wait(lambda: reg.standby_count() == 2)
        time.sleep(2.0)                                       # alive is not ready: they import sandredu first
        meta = json.loads((TPL / "template.json").read_text())
        template = {"id": "tpl-host", "name": "node", "engine": "firecracker", "local_path": str(TPL),
                    "boot_args": meta["boot_args"], "warmup": [["node", "-v"]], "vcpus": 1, "memory_mb": 512,
                    "visibility": "public"}
        ctx = context.get_admin_context()

        def sandbox():
            sid = str(uuid.uuid4())
            sids.append(sid)
            return {"id": sid, "engine": "firecracker", "vcpus": 1, "memory_mb": 512, "disk_gb": 4,
                    "network_id": None, "metadata": {}}

        # a warm fill, as the conductor's cast starts one (builds the template's snapshot first)
        warm = sandbox()
        waiting = {p.pid for p in reg._standby}
        r = agent._start(ctx, warm, template, warm=True)
        assert r["state"] == "warm" and reg.procs[warm["id"]].pid in waiting, (r, waiting)
        assert r["timings"]["shim"]["socket_ready_ms"] < 50, r["timings"]
        claimed = agent.claim(ctx, warm["id"], owner={"project_id": "p1", "user_id": "u1"})
        assert claimed["state"] == "running", claimed
        out = agent.exec(ctx, warm["id"], ["node", "-e", "console.log(6 * 7)"])
        assert out["exit_code"] == 0 and base64.b64decode(out["stdout_b64"]).strip() == b"42", out

        # a cold build: start and claim in one call
        time.sleep(1.0)                                       # the vmm refills its standby meanwhile
        cold = sandbox()
        r = agent.build_sandbox(ctx, cold, template, owner={"project_id": "p1", "user_id": "u1"})
        assert r["claim"]["state"] == "running", r
        out = agent.exec(ctx, cold["id"], ["sh", "-c", "cat /proc/1/comm"])
        assert out["exit_code"] == 0 and base64.b64decode(out["stdout_b64"]).strip() == b"sandredu-guest", out

        for sid in sids:
            assert agent.destroy(ctx, sid)["destroyed"] == sid
        agent.drain()
        _wait(lambda: all(p.poll() is not None for sid, p in reg.procs.items() if sid in sids))
        assert all(agent._nothing_left(sid) for sid in sids)
        assert [s for s in agent.shims.live() if s in sids] == []
    finally:
        if agent is not None:
            for sid in sids:
                try:
                    agent.destroy(context.get_admin_context(), sid)
                except Exception:  # noqa: BLE001 - cleaning up after a failure
                    pass
            agent.stop()
        srv.shutdown()
        srv.server_close()
        for p in [*reg.procs.values(), *reg._standby]:
            if p.poll() is None:
                p.kill()
        for opt, _value, group in overrides:
            CONF.clear_override(opt, group=group)

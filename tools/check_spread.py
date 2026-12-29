#!/usr/bin/env python3
"""Real microVMs: does the work of N sandboxes made from one snapshot grow with N (docs/placement.md, "Where a sandbox gets
its CPU")? Two sandbox hosts on this machine, each a real agent and sandredu-vmm in processes and cgroups of their own, and one
conductor and API in this process on SQLite; only Placement is made up. A host is as large as [agent] sandboxes_cpu_share
lets its sandboxes be (--cap-cpus), and counts what runs in its own cgroup, not the whole machine.

A sandbox is snapshotted on one host, the snapshot is copied to the other (over TLS, as between real hosts), then 1, 2 ..
--sandboxes sandboxes are created from it at the same moment and hash as fast as they can for --seconds. Printed for each: on
which host they are, the rounds a second of all of them and of the slowest, and the part of that time in which a thread of
theirs waited for a CPU on each host. All of it --repeat times without [seam] place_by_cpu and as often with it, in turns, or
only one of the two with --only on|off; at the end the middle ones.

Needs /dev/kvm and a user session of systemd (it delegates the cgroups); no root, no network, no OpenStack, no jailer. The
load is real: about --sandboxes CPUs for some minutes.

Usage: tools/check_spread.py [--sandboxes 4] [--cap-cpus 2] [--seconds 10] [--repeat 1] [--only on|off] [--template DIR]
                             [--firecracker BIN] [--cpu-template FILE]
"""

from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import json
import os
import pathlib
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from multiprocessing.managers import BaseManager

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
HOSTS, SECRET = ("node1", "node2"), "a-check's secret"
WORK = ("const c=require('crypto'),b=Buffer.alloc(65536,7),end=Date.now()+%d;let n=0;"
        "while(Date.now()<end){c.createHash('sha512').update(b).digest();n++}console.log(n)")
# Firecracker is started by the vmm in the vmm's own cgroup; with the jailer, which needs root, each VM gets one below
# `sandredu`, whose cpu.max the cap is. This does the same without root.
WRAP = """#!/bin/sh
b=/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup); d=${b%%/vmm}/sandredu
[ -d "$d" ] && mkdir "$d/v$$" && echo $$ > "$d/v$$/cgroup.procs"
exec %s "$@"
"""


class Link(BaseManager):
    """Calls between the processes, in place of the message bus."""


def settings(a, base: pathlib.Path) -> None:
    from sandredu.conf import CONF
    from sandredu.db import api  # noqa: F401  (its options)

    CONF([], project="sandredu", default_config_files=[])
    for opt, value, group in [
            ("connection", f"sqlite:///{base}/db.sqlite?timeout=20", "database"), ("secret", SECRET, "data_path"),
            ("copies", 1, "snapshots"), ("copy_mb_s", 1000, "snapshots"), ("copy_keep_free_percent", 1, "snapshots"),
            ("firecracker_bin", str(base / "firecracker"), "firecracker"), ("use_jailer", False, "firecracker"),
            ("cpu_template", a.cpu_template, "firecracker"), ("engines", ["firecracker"], "agent"),
            ("shim_mode", "process", "agent"), ("shim_launcher", "vmm", "agent"), ("network_enabled", False, "agent"),
            ("sandboxes_cpu_share", a.cap_cpus / os.cpu_count(), "agent"), ("warm_per_template", 0, "seam")]:
        CONF.set_override(opt, value, group=group)


def host(a) -> int:
    """One sandbox host: its vmm and its agent, which reports every two seconds."""
    from sandredu.agent.datapath import DataPathServer
    from sandredu.agent.manager import AgentManager
    from sandredu.common import hostcpu
    from sandredu.common.datapath import derive_host_key
    from sandredu.conf import CONF
    from sandredu.placement import client as pclient

    own = pathlib.Path("/sys/fs/cgroup" + pathlib.Path("/proc/self/cgroup").read_text().strip()[3:]) / "cpu.stat"
    hostcpu.busy_seconds = lambda: int(own.read_text().split()[1]) / 1e6                # of this host's processes and VMs
    hostcpu.WINDOW_S = 4.0                                                              # a run does not see the one before it
    base = pathlib.Path(a.base)
    state = base / a.host
    (state / "sandboxes").mkdir(parents=True)
    settings(a, base)
    CONF.set_override("state_path", str(state))
    CONF.set_override("vmm_socket", str(state / "vmm.sock"), group="agent")
    vmm = subprocess.Popen([sys.executable, "-m", "sandredu.cmd.vmm", "--socket", str(state / "vmm.sock"), "--log-dir",
                            str(state / "sandboxes")], env={**os.environ, "PYTHONPATH": str(ROOT)},
                           stdout=open(state / "vmm.log", "w"), stderr=subprocess.STDOUT)
    while not (state / "vmm.sock").exists():
        if vmm.poll() is not None:
            raise SystemExit("the vmm did not start")
        time.sleep(0.05)
    Link.register("conductor")
    Link.register("placement")
    up = Link(address=str(base / "control.sock"), authkey=SECRET.encode())
    up.connect()
    agent = AgentManager(host=a.host, placement=pclient.PlacementClient(adapter=up.placement()),
                         conductor=up.conductor())
    dp = DataPathServer(agent, "127.0.0.1", 0, derive_host_key(SECRET, a.host), 60)
    agent.copy_certificate = dp.certificate(None, a.host)
    dp.start()
    agent.data_url = lambda: f"http://127.0.0.1:{dp.server_address[1]}"
    Link.register("agent", callable=lambda: agent)
    server = Link(address=str(state / "agent.sock"), authkey=SECRET.encode())
    s = server.get_server()
    threading.Thread(target=s.serve_forever, daemon=True).start()
    end = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: end.set())
    while not end.wait(2):
        try:
            agent.report()
        except Exception as e:  # noqa: BLE001 - SQLite has one writer; the next report comes in two seconds
            print("a report failed:", str(e)[:200], flush=True)
    agent.stop()
    dp.shutdown()
    vmm.terminate()
    vmm.wait(30)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sandboxes", type=int, default=4)
    ap.add_argument("--cap-cpus", type=float, default=2, help="CPUs all sandboxes of one host may use together")
    ap.add_argument("--seconds", type=int, default=10)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--only", choices=("on", "off"))
    ap.add_argument("--template", default=str(ROOT / ".cache/templates/ubuntu-24.04-node"))
    ap.add_argument("--firecracker", default=str(ROOT / ".cache/bin/firecracker"))
    ap.add_argument("--cpu-template", default="")
    ap.add_argument("--host", help=argparse.SUPPRESS)
    ap.add_argument("--base", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.host:
        return host(a)

    from sandredu.api import app as api_app
    from sandredu.cmd.manage import db_sync
    from sandredu.common import context, hostcpu
    from sandredu.conductor.manager import ConductorManager
    from sandredu.conf import CONF
    from sandredu.db import api as db
    from sandredu.placement import client as pclient
    from tests.unit.fake_placement import FakePlacement
    from tests.unit.fakes import DirectAgentAPI, DirectConductorAPI
    from tests.unit.test_api_flow import call

    base = pathlib.Path(tempfile.mkdtemp(prefix="sr-sp-"))                # short: Unix socket paths
    (base / "firecracker").write_text(WRAP % a.firecracker)
    (base / "firecracker").chmod(0o755)
    settings(a, base)
    CONF.set_override("state_path", str(base / "control"))
    db_sync()
    fp = FakePlacement()
    for n in HOSTS:
        fp.add_root(n, f"root-{n}", {"VCPU": 64, "MEMORY_MB": 65536 if n == HOSTS[0] else 32768, "DISK_GB": 1000})
    placement, agents = pclient.PlacementClient(adapter=fp), {}
    agent_api = DirectAgentAPI(agents)
    conductor = ConductorManager(host="ctl", placement=placement, agent=agent_api, service_project_id="svc",
                                 service_user_id="sandredu")
    capi = DirectConductorAPI(conductor)
    Link.register("conductor", callable=lambda: capi)
    Link.register("placement", callable=lambda: fp)
    s = Link(address=str(base / "control.sock"), authkey=SECRET.encode()).get_server()
    threading.Thread(target=s.serve_forever, daemon=True).start()
    app, ctx = api_app.API(conductor=capi, agent=agent_api), context.get_admin_context()
    procs, failed = [], []
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))                    # a time limit's: what follows cleans up
    try:
        for n in HOSTS:
            args = [sys.executable, str(pathlib.Path(__file__).resolve()), "--host", n, "--base", str(base),
                    "--cap-cpus", str(a.cap_cpus), "--cpu-template", a.cpu_template]
            procs.append(subprocess.Popen(
                ["systemd-run", "--user", "--scope", "-q", "--collect", "-p", "Delegate=yes", "-p", "MemoryMax=3G", "-p", "MemorySwapMax=0",
                 "--unit", f"{base.name}-{n}", *args], stdout=open(base / f"{n}.log", "w"), stderr=subprocess.STDOUT))
        Link.register("agent")

        def until(what: str, pred, limit: float = 90) -> None:
            t = time.monotonic()
            while not pred():
                if time.monotonic() - t > limit or any(p.poll() is not None for p in procs):
                    raise SystemExit(f"{what}: not within {limit:.0f} s; " + "; ".join(
                        f"{n}: {(base / f'{n}.log').read_text()[-1500:]}" for n in HOSTS))
                time.sleep(0.2)
        until("both hosts listen", lambda: all((base / n / "agent.sock").exists() for n in HOSTS))
        for n in HOSTS:
            link = Link(address=str(base / n / "agent.sock"), authkey=SECRET.encode())
            link.connect()
            agents[n] = link.agent()
        until("both hosts say what their CPUs do",
              lambda: len([h for h in db.host_list(ctx) if hostcpu.known(h)]) == len(HOSTS))
        print("caps:", {h["name"]: h["capacity"]["sandboxes_cpu_max"] for h in db.host_list(ctx)}, flush=True)

        def ok(got, want=(200, 201, 202, 204)):
            if got[0] not in want:
                raise SystemExit(f"{got}\n" + "\n".join((base / f"{n}.log").read_text()[-2500:] for n in HOSTS))
            return got[1]
        meta = json.loads((pathlib.Path(a.template) / "template.json").read_text())
        ok(call(app, "POST", "/v1/templates", {"name": "node", "engine": "firecracker", "vcpus": 1, "memory_mb": 512,
                                               "local_path": a.template, "boot_args": meta["boot_args"],
                                               "visibility": "public"}, roles="admin,member,reader"))
        first = ok(call(app, "POST", "/v1/sandboxes", {"template": "node"}))["sandbox"]["id"]
        snap = ok(call(app, "POST", f"/v1/sandboxes/{first}/snapshots", {}))["snapshot"]["id"]
        ok(call(app, "DELETE", f"/v1/sandboxes/{first}"))
        t = time.monotonic()

        def copied() -> bool:
            conductor.copy_snapshots()
            return [c["status"] for c in db.snapshot_copies(ctx, snapshot_id=snap)] == ["ready"]
        until("the snapshot's copy", copied)
        print(f"snapshot of {db.snapshot_get(ctx, snap)['host']}, copied to "
              f"{db.snapshot_copies(ctx, snapshot_id=snap)[0]['host']} in {time.monotonic() - t:.1f} s", flush=True)

        def one(sid: str) -> int:
            r = ok(call(app, "POST", f"/v1/sandboxes/{sid}/exec", {
                "argv": ["node", "-e", WORK % (a.seconds * 1000)], "timeout_ms": (a.seconds + 60) * 1000}))
            return int(base64.b64decode(r["stdout_b64"]) if "stdout_b64" in r else r["stdout"])
        sizes = [n for n in (1, 2, 4, 8, 16) if n < a.sandboxes] + [a.sandboxes]
        groups = {n: pathlib.Path("/sys/fs/cgroup" + subprocess.run(
            ["systemctl", "--user", "show", "-p", "ControlGroup", "--value", f"{base.name}-{n}.scope"], capture_output=True,
            text=True, check=True).stdout.strip()) / "sandredu/cpu.pressure" for n in HOSTS}

        def waited() -> dict[str, float]:
            return {n: int(p.read_text().split("total=")[1].split()[0]) / 1e6 for n, p in groups.items()}
        got: dict[tuple[str, int], list[tuple[float, float]]] = collections.defaultdict(list)
        turns = [a.only] * a.repeat if a.only else [h for i in range(a.repeat) for h in (("off", "on"), ("on", "off"))[i % 2]]
        for how in turns:
            CONF.set_override("place_by_cpu", how == "on", group="seam")
            for n in sizes:
                with concurrent.futures.ThreadPoolExecutor(n) as pool:
                    t = time.monotonic()
                    made = list(pool.map(lambda _: ok(call(app, "POST", "/v1/sandboxes", {"snapshot": snap}))[
                        "sandbox"]["id"], range(n)))
                    took = time.monotonic() - t
                    where = collections.Counter(db.sandbox_get(ctx, sid)["host"] for sid in made)
                    before = waited()
                    counts = list(pool.map(one, made))
                    wait = {k: round((v - before[k]) / a.seconds, 2) for k, v in waited().items()}
                for sid in made:
                    ok(call(app, "DELETE", f"/v1/sandboxes/{sid}"))
                got[how, n].append((sum(counts) / a.seconds, min(counts) / a.seconds))
                print(f"place_by_cpu {how:3} {n:2} sandboxes on {dict(sorted(where.items()))}: {got[how, n][-1][0]:8.0f} rounds/s "
                      f"in all, the slowest {got[how, n][-1][1]:6.0f}; made in {took:.2f} s; waiting {wait}", flush=True)
                until("the hosts idle again", lambda: all(h["capacity"]["cpu"] and h["capacity"]["cpu"]["sandboxes"] < 0.2
                                                          for h in db.host_list(ctx)))
        middle = {k: [statistics.median(x) for x in zip(*v)] for k, v in got.items()}
        for how in dict.fromkeys(turns):
            print(f"place_by_cpu {how:3}, the middle of {a.repeat}: " + "; ".join(
                f"{n} sandboxes {middle[how, n][0]:.0f} ({middle[how, n][0] / middle[how, sizes[0]][0]:.2f}x of one), the slowest "
                f"{middle[how, n][1]:.0f}" for n in sizes), flush=True)
        if not a.only and middle["on", sizes[-1]][0] < 1.4 * middle["off", sizes[-1]][0]:
            failed.append(f"{sizes[-1]} sandboxes did not do clearly more with place_by_cpu")
    finally:
        app.drain()
        s.listener.close()                                      # before its socket's folder goes
        for p in procs:
            p.terminate()
        for n in HOSTS:
            subprocess.run(["systemctl", "--user", "kill", "-s", "TERM", f"{base.name}-{n}.scope"], capture_output=True)
        for p in procs:
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
        for n in HOSTS:
            subprocess.run(["systemctl", "--user", "stop", f"{base.name}-{n}.scope"], capture_output=True)
        if os.environ.get("KEEP"):
            print("kept", base)
        else:
            shutil.rmtree(base, ignore_errors=True)
    print("FAILED: " + "; ".join(failed) if failed else "ok")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

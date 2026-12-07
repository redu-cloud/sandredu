#!/usr/bin/env python3
"""Measure save and restore across a host's maintenance (decision D20, "Save and restore") with real Firecracker on
this host, without root: everything runs in a user, network and mount namespace of its own, so nothing on the host
changes.

    unshare -rnm .venv/bin/python tools/check_save_restore.py --template .cache/templates/ubuntu-node \\
        --firecracker .cache/fc-bin/redu1/firecracker-v1.17.0-redu1-x86_64 --workdir <short new dir>

The work directory's path must be short: each VM's vsock socket is <workdir>/sandboxes/<sandbox id>/v.sock, and a Unix
socket's path has at most 107 bytes.

What runs as on a host: sandredu-vmm (`python -m sandredu.cmd.vmm`), the parent of every owner process; the agent's own
code for the maintenance (AgentManager.save_sandboxes, startup, restore_sandboxes); owner processes
(`sandredu.cmd.shim`) and Firecracker. Stand-ins: the network (each sandbox's namespace with tap0, and its port's
address on a veth whose peer is on a bridge in this namespace, with the namespace's nft tables as
`network.nft_rules` writes them; no Neutron, OVS or OVN), the conductor and the API (this tool calls the agent and the
owner processes itself).

  1. Three sandboxes from the template's snapshot (with a NIC). Each guest runs a Node.js server on port 8080, started
     detached, that counts in memory every 100 ms and answers {pid, count, started}; one also has secrets, and a
     background command. One is then paused, one suspended to disk.
  2. "image": the sandboxes saved; the vmm and every process of the run killed (as podman's stop of the container's
     cgroup); a new vmm from a second code tree (a copy of this one); a new agent, whose start restores them.
  3. "reboot": saved again; everything killed and every sandbox namespace deleted (a reboot loses them); a new vmm and
     a new agent, whose restore makes each namespace again from what the save kept (the stand-in's replug).
After each: the same sandbox ids and addresses; the running one's server answers at its address with the same pid and
a count that went on; the paused one is paused, then resumed and counts on; the suspended one is suspended, then woken
by a command and counts on; one hash chain in each event log; the restored owner processes run the new vmm's code.
One JSON line per check, then a summary. Needs /dev/kvm and /dev/net/tun."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sandredu.conf import CONF  # noqa: E402

COUNTER_JS = r"""
const http = require('http');
let n = 0; const started = Date.now();
setInterval(() => { n++; }, 100);
http.createServer((q, s) => { s.end(JSON.stringify({pid: process.pid, count: n, started})); })
  .listen(8080, '0.0.0.0');
"""
BRIDGE, PREFIX = "br-standin", "10.99.0"


def sh(*argv: str, input: str | None = None) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True, input=input).stdout


def out(**kw) -> None:
    print(json.dumps(kw, default=str), flush=True)


class StandInNetwork:
    """The agent's network part here: no Neutron, OVS or OVN. A sandbox's namespace is made as `_plug` makes it (lo,
    tap0 at 169.254.0.1/30 with TAP_MAC, its port's interface with the port's address, a default route, forwarding,
    the nft tables of network.nft_rules); the port's interface is a veth whose peer is on a bridge in this namespace."""
    pool = None

    def __init__(self) -> None:
        self.next = 10

    @staticmethod
    def names(sid: str) -> tuple[str, str]:
        from sandredu.agent.network import NetworkManager
        return NetworkManager.names(sid)

    def prepare(self, sid: str):
        ip = f"{PREFIX}.{self.next}"
        self.next += 1
        ns, ovs = self.names(sid)
        return self._plug(sid, ns, ovs, ip, f"port-{sid[:8]}")

    def _plug(self, sid: str, ns: str, ovs: str, ip: str, port_id: str):
        from sandredu.agent import network as net

        sh("ip", "netns", "add", ns)
        sh("ip", "-n", ns, "link", "set", "lo", "up")
        sh("ip", "-n", ns, "tuntap", "add", "dev", net.TAP, "mode", "tap")
        sh("ip", "-n", ns, "link", "set", net.TAP, "address", net.TAP_MAC)
        sh("ip", "-n", ns, "addr", "add", f"{net.TAP_IP}/30", "dev", net.TAP)
        sh("ip", "-n", ns, "link", "set", net.TAP, "up")
        peer = "p" + ovs[2:]
        sh("ip", "link", "add", ovs, "type", "veth", "peer", "name", peer)
        sh("ip", "link", "set", ovs, "netns", ns)
        sh("ip", "link", "set", peer, "master", BRIDGE)
        sh("ip", "link", "set", peer, "up")
        sh("ip", "-n", ns, "addr", "add", f"{ip}/24", "dev", ovs)
        sh("ip", "-n", ns, "link", "set", ovs, "up")
        sh("ip", "-n", ns, "route", "add", "default", "via", f"{PREFIX}.1")
        sh("ip", "netns", "exec", ns, "sysctl", "-qw", "net.ipv4.ip_forward=1")
        sh("ip", "netns", "exec", ns, "nft", "-f", "-", input="\n".join(net.nft_rules(ovs, ip, None)) + "\n")
        return net.NetHandle(netns=ns, tap=net.TAP, ovs_port=ovs, port_id=port_id, ip=ip, network_id="net-standin",
                             mtu=1500, cidr=f"{PREFIX}.0/24")

    def netns_exists(self, sid: str) -> bool:
        return os.path.exists(f"/run/netns/{self.names(sid)[0]}")

    def facts(self, sid: str, h=None):
        """From its handle, else read from its namespace (as the real one reads the OVS interface after an agent
        restart: the agent that saves may not be the one that started the sandbox)."""
        if h is not None:
            return {"port_id": h.port_id, "ovs_port": h.ovs_port, "ip": h.ip, "user_port": False}
        ns, _ = self.names(sid)
        for r in json.loads(sh("ip", "-n", ns, "-j", "addr", "show")):
            if r.get("ifname") in ("lo", "tap0"):
                continue
            for ai in r.get("addr_info") or []:
                if ai.get("family") == "inet":
                    return {"port_id": f"port-{sid[:8]}", "ovs_port": r["ifname"], "ip": ai["local"],
                            "user_port": False}
        return None

    def replug(self, sid: str, facts: dict):
        return self._plug(sid, self.names(sid)[0], facts["ovs_port"], facts["ip"], facts["port_id"])

    def cleanup(self, sid: str, *a, **kw) -> None:
        subprocess.run(["ip", "netns", "del", self.names(sid)[0]], capture_output=True)

    def garbage_collect(self, live) -> dict:
        return {}

    def prune_parked(self) -> int:
        return 0

    def retry_failed_deletes(self) -> None:
        pass

    def moves_due(self) -> list:
        return []


def configure(state: pathlib.Path, fc: str) -> None:
    CONF([], project="sandredu", default_config_files=[])
    CONF.set_override("state_path", str(state))
    CONF.set_override("host", "check")
    for k, v in (("shim_mode", "process"), ("shim_launcher", "vmm"), ("vmm_socket", str(state / "vmm.sock")),
                 ("egress_proxy", True), ("vmm_standby", 0), ("engines", ["firecracker"])):
        CONF.set_override(k, v, group="agent")
    # no jailer here, and only this namespace's root is mapped: the memory files are given to group 0 (a chown to the
    # default 42500 fails with EINVAL in a user namespace)
    for k, v in (("firecracker_bin", fc), ("use_jailer", False), ("cgroup_limits", False), ("jailer_uid", 0),
                 ("jailer_gid", 0)):
        CONF.set_override(k, v, group="firecracker")


def start_vmm(tree: pathlib.Path, state: pathlib.Path) -> subprocess.Popen:
    sock = state / "vmm.sock"
    p = subprocess.Popen([sys.executable, "-m", "sandredu.cmd.vmm", "--socket", str(sock), "--log-dir",
                          str(state / "sandboxes")], env={**os.environ, "PYTHONPATH": str(tree)},
                         stdout=open(state / f"vmm-{int(time.time() * 1000)}.log", "ab"), stderr=subprocess.STDOUT,
                         start_new_session=True)
    from sandredu.vmm.server import VMMClient
    for _ in range(400):
        try:
            VMMClient(str(sock)).call("ping")         # the new vmm, not the dead one's socket file
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    return p


def ours(workdir: pathlib.Path) -> list[int]:
    """This run's processes, and nothing else: the vmm and the owner processes (`sandredu.cmd.vmm` or
    `sandredu.cmd.shim` with this work directory in their arguments) and the Firecracker VMMs (the program's name, and
    their working directory under this work directory)."""
    found = []
    me = os.getpid()
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == me:
            continue
        try:
            argv = pathlib.Path(f"/proc/{d}/cmdline").read_bytes().split(b"\0")
            cwd = os.readlink(f"/proc/{d}/cwd")
        except OSError:
            continue
        args = [x.decode(errors="replace") for x in argv if x]
        if not args:
            continue
        mine = (any(a in ("sandredu.cmd.vmm", "sandredu.cmd.shim") for a in args)
                and any(str(workdir) in a for a in args))
        vmm = os.path.basename(args[0]).startswith("firecracker") and cwd.startswith(str(workdir) + "/")
        if mine or vmm:
            found.append(int(d))
    return found


def kill_all(workdir: pathlib.Path) -> list[int]:
    """Every process of this run (the vmm, owner processes, Firecracker), SIGKILL, as podman's stop kills the
    container's cgroup."""
    killed = []
    for pid in ours(workdir):
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except ProcessLookupError:
            pass
    time.sleep(0.5)
    return killed


def app(ip: str) -> dict:
    with urllib.request.urlopen(f"http://{ip}:8080/", timeout=5) as r:
        return json.loads(r.read())


def new_agent(net: StandInNetwork):
    from sandredu.agent.manager import AgentManager
    a = AgentManager(host="check", placement=None, network=net, conductor=None)
    return a


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--template", required=True, type=pathlib.Path)
    ap.add_argument("--firecracker", required=True)
    ap.add_argument("--workdir", required=True, type=pathlib.Path, help="short: Unix socket paths go under it")
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("run it inside `unshare -rnm` (root in a user, network and mount namespace of its own)")
    wd = a.workdir.resolve()
    if wd.exists():
        sys.exit(f"{wd} exists: give a new directory")
    wd.mkdir(parents=True)
    state = wd
    sh("mount", "-t", "tmpfs", "tmpfs", "/run")         # this mount namespace's own /run, for /run/netns
    os.makedirs("/run/netns")
    sh("ip", "link", "set", "lo", "up")
    sh("ip", "link", "add", BRIDGE, "type", "bridge")
    sh("ip", "addr", "add", f"{PREFIX}.1/24", "dev", BRIDGE)
    sh("ip", "link", "set", BRIDGE, "up")
    # the template's snapshot is built with a NIC, as the agent builds it, in this namespace's own tap0
    sh("ip", "tuntap", "add", "dev", "tap0", "mode", "tap")
    sh("ip", "addr", "add", "169.254.0.1/30", "dev", "tap0")
    sh("ip", "link", "set", "tap0", "up")
    configure(state, str(pathlib.Path(a.firecracker).resolve()))
    from sandredu.common import context
    from sandredu.engines import base
    from sandredu.engines.firecracker import FirecrackerEngine
    from sandredu.shim import eventlog

    tree_b = wd / "tree-b"
    shutil.copytree(ROOT / "sandredu", tree_b / "sandredu", ignore=shutil.ignore_patterns("__pycache__"))
    (tree_b / "sandredu" / "_tree_mark.py").write_text("MARK = 'tree-b'\n")
    t_all = time.monotonic()
    tpl = json.loads((a.template / "template.json").read_text())
    eng = FirecrackerEngine(firecracker_bin=CONF.firecracker.firecracker_bin, use_jailer=False, cgroup_limits=False)
    snap = eng.build_snapshot(base.TemplateArtifacts(
        name=tpl["name"], kernel=a.template / tpl["kernel"], rootfs=a.template / tpl["rootfs"],
        scratch=a.template / tpl["scratch"], boot_args=tpl["boot_args"], vcpus=1, memory_mb=512, network=True),
        wd / "tpl")
    out(step="template", snapshot=snap.id, firecracker=eng.version())
    ctx = context.get_admin_context()
    net = StandInNetwork()
    vmm = start_vmm(ROOT, state)
    agent = new_agent(net)
    names = ("running", "paused", "suspended")
    sb: dict[str, dict] = {}
    failures: list[str] = []

    def check(name: str, ok: bool, **kw) -> None:
        out(check=name, ok=bool(ok), **kw)
        if not ok:
            failures.append(name)

    try:
        for role in names:
            sid = str(uuid.uuid4())
            h = net.prepare(sid)
            agent.netinfo[sid] = h
            agent.shims.start(sid, "firecracker", snap, warm=False, netns=h.netns, tap=h.tap, rules=[],
                              egress_port=CONF.agent.egress_port, idle_pause_s=0, egress_deny=[], egress_own=[h.cidr],
                              egress_host_allow=[])
            c = agent.shims.client(sid)
            c.call("claim", owner={"project_id": "check", "user_id": "tool"}, env={"ROLE": role})
            c.call("write_file", path="/root/counter.js", data_b64=__import__("base64").b64encode(
                COUNTER_JS.encode()).decode())
            r = c.exec(["/bin/sh", "-c", "setsid nohup node /root/counter.js > /root/counter.log 2>&1 &"],
                       timeout_ms=10000)
            sb[sid] = {"role": role, "ip": h.ip}
            check(f"{role}: server started", r.get("exit_code") == 0, exec=r.get("exit_code"))
        time.sleep(2.0)
        for sid, s in sb.items():
            s["first"] = app(s["ip"])
            check(f"{s['role']}: serves at its address", s["first"]["count"] > 5, ip=s["ip"], app=s["first"])
        run_sid = next(k for k, v in sb.items() if v["role"] == "running")
        run = agent.shims.client(run_sid)
        run.call("secrets", secrets=[{"name": "API_KEY", "value": "sk-check-value", "hosts": ["api.example.com"]}])
        ca_guest = run.call("read_file", path="/etc/sandredu/secrets-ca.pem")["data_b64"]
        env_guest = run.call("read_file", path="/run/sandredu-env")["data_b64"]
        bg = run.call("exec_start", argv=["/bin/sh", "-c", "i=0; while :; do i=$((i+1)); echo $i; echo $i > "
                                          "/root/bg.count; sleep 1; done"])
        time.sleep(2.0)
        for sid, s in sb.items():
            if s["role"] == "paused":
                agent.shims.client(sid).call("pause")
            elif s["role"] == "suspended":
                r = agent.shims.client(sid).call("suspend", reason="api")
                check("suspended: suspended to disk", r.get("state") == "suspended", took_ms=r.get("took_ms"))

        for phase in ("image", "reboot"):
            for s in sb.values():
                if s["role"] == "running":
                    s["before"] = app(s["ip"])
                    s["before_t"] = time.monotonic()
            t0 = time.monotonic()
            saved = agent.save_sandboxes(ctx, wait_s=10)
            out(step=f"{phase}: save", **saved)
            check(f"{phase}: every sandbox saved", sorted(saved["saved"]) == sorted(sb) and not saved["not_saved"])
            killed = kill_all(wd)
            if phase == "reboot":
                for sid in sb:
                    net.cleanup(sid)
                check("reboot: namespaces gone", not any(net.netns_exists(sid) for sid in sb))
            t_down = time.monotonic()
            out(step=f"{phase}: everything killed", processes=len(killed), save_s=round(t_down - t0, 2))
            tree = tree_b if phase == "image" else ROOT
            vmm = start_vmm(tree, state)
            agent = new_agent(net)
            agent.startup()
            # then as the agent's report loop does, every report while any is saved (here every second, for a minute)
            for _ in range(60):
                if agent._restore_thread is not None:
                    agent._restore_thread.join(300)
                if not agent.shims.saved():
                    break
                time.sleep(1.0)
                agent._restore_when_due()
            took = round(time.monotonic() - t_down, 2)
            out(step=f"{phase}: restored", left_saved=agent.shims.saved(), restore_s=took)
            check(f"{phase}: nothing left saved", agent.shims.saved() == [])
            for sid, s in sb.items():
                st = agent.shims.client(sid).call("status")
                role = s["role"]
                want = {"running": "running", "paused": "paused", "suspended": "suspended"}[role]
                check(f"{phase}: {role} is {want}", st.get("state") == want, restored=st.get("restored"))
                pid = st.get("shim_pid")
                envp = pathlib.Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace") if pid else ""
                check(f"{phase}: {role}'s owner process runs the new vmm's code",
                      f"PYTHONPATH={tree}" in envp.split("\0"), tree=str(tree))
                c = agent.shims.client(sid)
                if role == "paused":
                    c.call("resume")
                elif role == "suspended":
                    c.call("resume", reason="check")
                now = app(s["ip"])
                before = s.pop("before", None) or s.get("last") or s["first"]
                extra = {}
                if role == "running":
                    # the time it did not run: wall time since the reading before the save, less the 100 ms ticks
                    wall = time.monotonic() - s.pop("before_t")
                    extra["stopped_s"] = round(wall - (now["count"] - before["count"]) * 0.1, 1)
                time.sleep(0.5)
                later = app(s["ip"])
                # the same process with its memory (same pid and start, its count kept, not started again from 0), and
                # counting on (a first read can come within one 100 ms tick of the restore)
                check(f"{phase}: {role}'s process went on at the same address", now["pid"] == before["pid"]
                      and now["started"] == before["started"] and now["count"] >= before["count"]
                      and later["pid"] == now["pid"] and later["count"] > now["count"],
                      ip=s["ip"], before=before, after=now, later=later, **extra)
                s["last"] = later
                ok, bad, n = eventlog.verify(str(state / "sandboxes" / sid / "events.jsonl"))
                check(f"{phase}: {role}'s event log is one chain", ok, records=n, first_bad=bad)
                if role == "paused":
                    c.call("pause")
                elif role == "suspended":
                    c.call("suspend", reason="api")
            run = agent.shims.client(run_sid)
            check(f"{phase}: the guest's secrets CA and env are as they were",
                  run.call("read_file", path="/etc/sandredu/secrets-ca.pem")["data_b64"] == ca_guest
                  and run.call("read_file", path="/run/sandredu-env")["data_b64"] == env_guest)
            got = run.call("exec_get", exec_id=bg["id"])
            two = run.exec(["/bin/sh", "-c", "cat /root/bg.count; sleep 3; cat /root/bg.count"], timeout_ms=10000)
            counts = [int(x) for x in two["stdout"].decode().split()]
            check(f"{phase}: the background command is kept as lost and runs on in the guest",
                  got.get("status") == "lost" and "saved for its host's maintenance" in (got.get("error") or "")
                  and len(counts) == 2 and counts[1] > counts[0], status=got.get("status"), counts=counts)
    finally:
        try:
            for sid in list(sb):
                try:
                    agent.shims.client(sid).call("destroy", reason="check done")
                except Exception:  # noqa: BLE001
                    pass
                net.cleanup(sid)
        finally:
            killed = kill_all(wd)
            time.sleep(1.0)
            out(step="cleanup", killed=len(killed), left=ours(wd))
            shutil.rmtree(wd, ignore_errors=True)
    out(summary={"failures": failures, "checks_failed": len(failures), "total_s": round(time.monotonic() - t_all, 1)})
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

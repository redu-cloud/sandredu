"""sandredu-vmm: the long-lived parent of every owner process on a host (proposal P9).

The agent asks it to start owner processes (sandredu-shim); they become ITS children, in ITS container. Restarting
or upgrading the agent container then leaves running sandboxes alone, the way restarting nova_compute leaves QEMU
(a child of nova_libvirt) alone. The agent still talks to each owner process directly over its control socket.

Protocol: framed JSON over a Unix socket (default /var/lib/sandredu/vmm.sock):
    {"op": "spawn", "sandbox_id": ..., "config": "<path of the shim JSON config>"} -> {"pid": n}
    {"op": "list"} -> {"shims": [{"sandbox_id", "pid", "alive", "returncode"}]}
    {"op": "kill", "sandbox_id": ..., "signal": 15} -> {"killed": bool}
    {"op": "kill_vmms", "sandbox_id": ...} -> {"killed": [pid, ...]}   VMMs a dead owner process left behind
    {"op": "ping"} -> {"pid": vmm pid, "shims": n, "standby": n, "started_at": unix time, "boot_id": the host's}
    {"op": "standby", "size": n} -> {"standby": n}   how many owner processes to keep in standby
    {"op": "cpu_cap", "cpus": x, "weight": w} -> {"cpu_max": "600000 100000" | "max 100000" | null, "weight": w | null,
                                    "stat": {...} | null}   all VMs together at x CPUs, their weight against the rest of
                                    the host, and what they used (common/cgroups.py)

Pre-started owner processes (issue #16): the vmm keeps N owner processes started with `--standby`, with the
interpreter up and sandredu imported, waiting on a pipe. N comes from the agent (`[agent] vmm_standby`, sent at every
report) and not from the vmm's command line, whose change makes Kolla restart the vmm and so end every sandbox on the
host (ninth review); `--standby` sets it until the agent does. A spawn hands one of them the sandbox's config and
log path instead of starting Python, and another one is started in the background. On the bare host an owner
process's start through the vmm took 22.8 ms median with 2 in standby against 79.9 ms without (RUNLOG 2026-11-07);
each waiting one holds about 10 MB of private memory. A spawn right after another may get one still importing, which
is still sooner than a new interpreter.

The cap on all sandboxes together (decision D24) comes the same way: the agent sends `[agent] sandboxes_cpu_share` of
the host's CPU threads at every report (0: no cap), and the vmm writes it as the cpu.max of the VMs' parent cgroup,
only when it changes (common/cgroups.py set_vms_cpu_max). The answer is what is in effect, null where that cgroup has
no cpu controller and no cap is asked. A vmm from before answers "unknown op", which the agent logs once. So does
`[agent] sandboxes_cpu_weight`, for VMs in a cgroup of their own at the top of the host's tree (null elsewhere).
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import socketserver
import subprocess
import sys
import threading
from typing import Any, Optional

from sandredu.common import cgroups, uds
from sandredu.common.framing import recv_frame, send_frame


VMM_NAMES = ("firecracker", "jailer", "cloud-hypervisor")
STARTED_AT = __import__("time").time()          # this process's start (the module is imported at the vmm's start)


def boot_id() -> Optional[str]:
    """The kernel's id of this boot: another after every reboot."""
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return None


def kill_leftovers(sandbox_id: str, proc: str = "/proc") -> list[int]:
    """SIGKILL the VMM processes of one sandbox that outlived their owner process.

    An owner process starts its VMM in a session of its own, so the VMM keeps running when the owner process dies
    (issue #3). VMMs are recognised by their program name and by the sandbox id in their command line (Firecracker:
    --id; Cloud Hypervisor: the API socket in the sandbox directory); nothing else is touched."""
    killed = []
    if not sandbox_id or len(sandbox_id) < 8:
        return killed
    for pid_dir in os.listdir(proc):
        if not pid_dir.isdigit() or int(pid_dir) == os.getpid():
            continue
        try:
            with open(os.path.join(proc, pid_dir, "cmdline"), "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        if not argv or os.path.basename(argv[0]) not in VMM_NAMES:
            continue
        if any(sandbox_id in a for a in argv[1:]):
            try:
                os.kill(int(pid_dir), signal.SIGKILL)
                killed.append(int(pid_dir))
            except ProcessLookupError:
                pass
    return killed


class Registry:
    # where the VMs' parent cgroup is found for the CPU cap: /sys/fs/cgroup and this process's own cgroup unless set
    # (tests point them at a directory of their own)
    cgroup_root: Optional[pathlib.Path] = None
    proc_cgroup: Optional[str] = None

    def __init__(self, log_dir: str, standby: int = 0):
        self.log_dir = log_dir
        self.procs: dict[str, subprocess.Popen] = {}
        self.lock = threading.Lock()
        self._cpu_lock = threading.Lock()            # one compare and write of the CPU cap at a time
        self.standby_size = max(0, int(standby))
        self._standby: list[subprocess.Popen] = []
        self._standby_starting = 0
        if self.standby_size:
            self.refill()

    @staticmethod
    def command(*args: str) -> list[str]:
        return [sys.executable, "-m", "sandredu.cmd.shim", *args]

    def spawn(self, sandbox_id: str, config: str) -> int:
        log_path = os.path.join(self.log_dir, f"{sandbox_id}.shim.log")
        with self.lock:
            old = self.procs.get(sandbox_id)
            if old is not None and old.poll() is None:
                return old.pid
            p = self._take_standby(config, log_path)
            if p is None:
                with open(log_path, "ab") as log:   # closed even if Popen fails
                    p = subprocess.Popen(self.command("--config", config), stdin=subprocess.DEVNULL, stdout=log,
                                         stderr=log, start_new_session=True, close_fds=True)
            self.procs[sandbox_id] = p
        if self.standby_size:
            threading.Thread(target=self.refill, daemon=True, name="standby-refill").start()
        return p.pid

    def _take_standby(self, config: str, log_path: str) -> Optional[subprocess.Popen]:
        """With the lock held: hand a waiting owner process this sandbox; None when none is waiting."""
        line = (json.dumps({"config": config, "log": log_path}) + "\n").encode()
        while self._standby:
            p = self._standby.pop(0)
            if p.poll() is not None:
                continue                    # it ended while it waited (its output is in standby.log)
            try:
                assert p.stdin is not None
                p.stdin.write(line)
                p.stdin.close()
            except OSError:
                continue                    # it ended just now
            return p
        return None

    def refill(self) -> None:
        """Start owner processes in standby until `standby_size` wait, outside the lock (a start takes a fork)."""
        with self.lock:
            self._standby = [p for p in self._standby if p.poll() is None]
            need = self.standby_size - len(self._standby) - self._standby_starting
            if need <= 0:
                return
            self._standby_starting += need
        started = []
        try:
            for _ in range(need):
                with open(os.path.join(self.log_dir, "standby.log"), "ab") as log:
                    started.append(subprocess.Popen(self.command("--standby"), stdin=subprocess.PIPE, stdout=log,
                                                    stderr=log, start_new_session=True, close_fds=True))
        except OSError as e:
            print(f"sandredu-vmm: starting an owner process in standby failed: {e}", file=sys.stderr, flush=True)
        finally:
            with self.lock:
                self._standby_starting -= need
                self._standby.extend(started)
                extra = self._trim_locked()                        # the size went down while these started
            self._dismiss(extra)

    def _trim_locked(self) -> list[subprocess.Popen]:
        """With the lock held: drop the ended ones, then take off the newest beyond the size (to be dismissed); a
        trim that came before the ended ones were dropped kept a dead one over a live one (eleventh review)."""
        self._standby = [p for p in self._standby if p.poll() is None]
        extra = []
        while len(self._standby) > self.standby_size:
            extra.append(self._standby.pop())
        return extra

    @staticmethod
    def _dismiss(procs: list[subprocess.Popen]) -> None:
        """End owner processes in standby: their stdin closes, they exit, and a thread reaps them (tenth review:
        they stayed zombies until the vmm's next start of a process)."""
        for p in procs:                    # every stdin first: a reaper that cannot start must not keep the rest
            try:
                assert p.stdin is not None
                p.stdin.close()
            except OSError:
                pass
        for p in procs:
            try:
                threading.Thread(target=p.wait, daemon=True, name="standby-reap").start()
            except RuntimeError:            # out of threads: poll() reaps it at the next refill
                pass

    def standby_count(self) -> int:
        with self.lock:
            return sum(1 for p in self._standby if p.poll() is None)

    def set_standby(self, size: int) -> int:
        """Keep `size` owner processes in standby from now on: more are started, extra ones are told to end (their
        stdin closes and they exit)."""
        size = max(0, int(size))
        with self.lock:
            self.standby_size = size
            extra = self._trim_locked()
        self._dismiss(extra)
        if size:
            self.refill()
        return size

    def set_cpu(self, cpus: float, weight: Optional[int] = None) -> tuple[Optional[str], Optional[int]]:
        """All VMs of the host together at most `cpus` CPUs (0: no cap), with this weight against the rest of the host
        (None, an agent from before it: left as it is), as the agent says at every report. Returns what is in effect of
        both; None: not possible here. The weight first: a cap that goes never leaves them without either."""
        with self._cpu_lock:
            now = cgroups.set_vms_cpu_weight(weight, root=self.cgroup_root) if weight is not None else None
            return cgroups.set_vms_cpu_max(cpus, root=self.cgroup_root, proc_cgroup=self.proc_cgroup), now

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            out = []
            for sid, p in list(self.procs.items()):
                rc = p.poll()
                out.append({"sandbox_id": sid, "pid": p.pid, "alive": rc is None, "returncode": rc})
                if rc is not None:
                    self.procs.pop(sid, None)   # reaped; reported once
            return out

    def kill(self, sandbox_id: str, sig: int) -> bool:
        with self.lock:
            p = self.procs.get(sandbox_id)
        if p is None or p.poll() is not None:
            return False
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            return False
        return True


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        reg: Registry = self.server.registry  # type: ignore[attr-defined]
        while True:
            try:
                req = recv_frame(self.request)
            except Exception:
                return
            if req is None:
                return
            op = req.get("op")
            try:
                if op == "spawn":
                    res = {"pid": reg.spawn(req["sandbox_id"], req["config"])}
                elif op == "list":
                    res = {"shims": reg.list()}
                elif op == "kill":
                    res = {"killed": reg.kill(req["sandbox_id"], int(req.get("signal", signal.SIGTERM)))}
                elif op == "kill_vmms":
                    res = {"killed": kill_leftovers(req["sandbox_id"])}
                elif op == "ping":
                    # which vmm this is: the agent restores sandboxes saved for a maintenance only under another one
                    # (decision D20), and a pid alone repeats in a container's own pid namespace
                    res = {"pid": os.getpid(), "shims": len(reg.procs), "standby": reg.standby_count(),
                           "started_at": STARTED_AT, "boot_id": boot_id()}
                elif op == "standby":
                    res = {"standby": reg.set_standby(int(req["size"]))}
                elif op == "cpu_cap":
                    cap, weight = reg.set_cpu(req["cpus"], req.get("weight"))
                    res = {"cpu_max": cap, "weight": weight,
                           "stat": cgroups.vms_cpu(root=reg.cgroup_root, proc_cgroup=reg.proc_cgroup)}
                else:
                    raise ValueError(f"unknown op {op!r}")
                resp = {"id": req.get("id", 0), "ok": True, "result": res}
            except Exception as e:  # noqa: BLE001
                resp = {"id": req.get("id", 0), "ok": False, "error": f"{type(e).__name__}: {e}"}
            try:
                send_frame(self.request, resp)
            except OSError:
                return


class VMMServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, registry: Registry):
        if os.path.exists(path):
            os.unlink(path)
        self.registry = registry
        super().__init__(path, _Handler, bind_and_activate=False)
        uds.bind(self.socket, path)
        self.server_address = path
        self.server_activate()
        os.chmod(path, 0o600)


class VMMClient:
    """Agent side: start owner processes inside the vmm container."""

    def __init__(self, path: str):
        self.path = path

    def call(self, op: str, **args: Any) -> Any:
        import socket
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(30)
        try:
            uds.connect(s, self.path)
            send_frame(s, {"id": 1, "op": op, **args})
            resp = recv_frame(s)
        finally:
            s.close()
        if not resp or not resp.get("ok"):
            raise RuntimeError(f"vmm {op}: {resp.get('error') if resp else 'no answer'}")
        return resp["result"]

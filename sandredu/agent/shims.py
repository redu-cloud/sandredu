"""Supervision of the per-sandbox owner processes on one host."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import threading
import time
from typing import Any, Optional

from oslo_log import log as logging

from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim import server as shim_server
from sandredu.shim.client import ShimClient, ShimError
from sandredu.shim.core import SNAPSHOT_CAP, Shim

LOG = logging.getLogger(__name__)


def _guest_events() -> dict:
    """The owner process's budget for guest events ([agent] events_guest_max_mb, events_guest_rate)."""
    return {"max_bytes": CONF.agent.events_guest_max_mb * 1024 * 1024, "rate": CONF.agent.events_guest_rate}


class InlineShimClient:
    """Same interface as ShimClient, with the Shim in this process ([agent] shim_mode = inline, for tests)."""

    def __init__(self, shim: Shim):
        self.shim = shim

    def call(self, op: str, bound_s: Optional[float] = None, **args: Any) -> Any:
        """`bound_s`: ShimClient's bound on the answer's wait; the call runs here, in this thread."""
        from sandredu.guest_client import GuestError
        from sandredu.shim.core import (Busy, Denied, InUse, InvalidState, NoEgressProxy, PastEnd, Saved,
                                        Suspended, UnknownExec, Unsupported)

        if self.shim.state == "saved" and op != "status":
            # its process would have ended: a saved sandbox's calls go nowhere (ShimSupervisor.client says saved)
            raise ShimError("saved", "the sandbox is saved for its host's maintenance")
        req = {"op": op}
        req.update({k: v for k, v in args.items() if v is not None})
        try:
            return shim_server.dispatch(self.shim, req, lambda: None)
        except Denied as e:
            raise ShimError("denied", e.message or str(e), e.rule_id)
        except Saved as e:
            raise ShimError("saved", str(e))
        except Suspended as e:
            raise ShimError("suspended", str(e))
        except InvalidState as e:
            raise ShimError("invalid_state", str(e))
        except UnknownExec as e:
            raise ShimError("not_found", str(e))
        except Busy as e:
            raise ShimError("busy", str(e))
        except InUse as e:
            raise ShimError("in_use", str(e))
        except NoEgressProxy as e:
            raise ShimError("no_egress_proxy", str(e))
        except Unsupported as e:
            raise ShimError("unsupported", str(e))
        except PastEnd as e:
            raise ShimError("past_end", str(e))
        except GuestError as e:
            raise ShimError("guest", str(e))

    def open_stream(self, timeout: float = 30.0, **args: Any) -> tuple[Any, Any]:
        """As ShimClient.open_stream, with the owner process's end of a socket pair served in a thread here."""
        import socket

        from sandredu.common.framing import recv_frame, send_frame

        ours, theirs = socket.socketpair()

        def serve() -> None:
            try:
                req = recv_frame(theirs)
                if req is not None:
                    shim_server.serve_stream(self.shim, theirs, req)
            finally:
                theirs.close()

        threading.Thread(target=serve, daemon=True, name="inline-stream").start()
        try:
            ours.settimeout(timeout)
            send_frame(ours, {"id": 1, "op": "stream_open", **{k: v for k, v in args.items() if v is not None}})
            resp = recv_frame(ours)
        except Exception:
            ours.close()
            raise
        if resp is None or not resp.get("ok"):
            ours.close()
            resp = resp or {"code": "gone", "error": "shim closed the connection"}
            raise ShimError(resp.get("code", "internal"), resp.get("error", ""), resp.get("rule"))
        ours.settimeout(None)
        return ours, resp.get("result")

    def close(self) -> None:
        pass


class ShimSupervisor:
    def __init__(self, sandboxes_dir: pathlib.Path, engines: dict[str, base.Engine],
                 engine_options: dict[str, dict[str, Any]]):
        self.dir = sandboxes_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.engines = engines
        self.engine_options = engine_options
        self.clients: dict[str, Any] = {}
        self.procs: dict[str, subprocess.Popen] = {}
        # sandbox id -> (inode, ctime_ns) of a directory a destroy could not remove; the agent forgets an entry with
        # its cleanup record (AgentManager._prune_cleanups)
        self.stuck: dict[str, tuple[int, int]] = {}
        self._lock = threading.Lock()

    def workdir(self, sandbox_id: str) -> pathlib.Path:
        return self.dir / sandbox_id

    def start(self, sandbox_id: str, engine: str, snapshot: base.Snapshot, warm: bool,
              rules: Optional[list] = None, netns: Optional[str] = None, tap: Optional[str] = None,
              prefault_argv: Optional[list[str]] = None, extra: Optional[dict[str, Any]] = None,
              egress_port: Optional[int] = None, idle_pause_s: int = 0,
              guest_mtu: Optional[int] = None, pause_warm: bool = True,
              egress_deny: Optional[list[str]] = None, egress_own: Optional[list[str]] = None,
              egress_host_allow: Optional[list[str]] = None, net_rate_mbit: Any = SNAPSHOT_CAP,
              direct_bind: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        wd = self.workdir(sandbox_id)
        wd.mkdir(parents=True, exist_ok=True)
        cfg = {"sandbox_id": sandbox_id, "workdir": str(wd), "snapshot_dir": str(snapshot.directory),
               "engine": engine, "engine_options": self.engine_options.get(engine, {}), "rules": rules or [],
               "netns": netns, "tap": tap, "prefault_argv": prefault_argv, "warm": warm,
               "egress_port": egress_port, "idle_pause_s": idle_pause_s, "guest_mtu": guest_mtu,
               "pause_warm": pause_warm, "control_socket": str(wd / "shim.sock"), "extra": extra or {},
               "guest_events": _guest_events(), "egress_deny": list(egress_deny or []),
               "egress_own": list(egress_own or []), "egress_host_allow": list(egress_host_allow or []),
               # inbound traffic wakes it once idle pause put it to sleep, also suspended (docs/wake-on-traffic.md)
               "wake_on_traffic": bool(CONF.agent.wake_suspended_on_traffic)}
        if net_rate_mbit is not SNAPSHOT_CAP:
            # its bandwidth cap (docs/net-rate.md), set before its VM runs, None for none; without the key the owner
            # process keeps the cap its snapshot carries. One from before caps ignores it, and its start's answer then
            # lacks the key (the agent refuses that start when it asked for a cap)
            cfg["net_rate_mbit"] = net_rate_mbit
        if direct_bind:
            # a warm VM's direct endpoint socket, bound ahead by its owner process and not listening (docs/direct.md);
            # one from before ignores the key, and its claims make the socket as before
            cfg["direct_bind"] = dict(direct_bind)
        (self.dir / f"{sandbox_id}.shim.json").write_text(json.dumps(cfg, indent=2))
        if CONF.agent.shim_mode == "inline":
            shim = Shim(sandbox_id, wd, snapshot, self.engines[engine], rules=rules, netns=netns, tap=tap,
                        prefault_argv=prefault_argv, egress_port=egress_port, idle_pause_s=idle_pause_s,
                        guest_mtu=guest_mtu, pause_warm=pause_warm, guest_events=_guest_events(),
                        egress_deny=egress_deny, egress_own=egress_own, egress_host_allow=egress_host_allow,
                        wake_on_traffic=bool(CONF.agent.wake_suspended_on_traffic), net_rate_mbit=net_rate_mbit,
                        direct_bind=direct_bind)
            st = shim.start(warm=warm)
            with self._lock:
                self.clients[sandbox_id] = InlineShimClient(shim)
            return st
        proc = None
        t0 = time.perf_counter()
        if CONF.agent.shim_launcher == "vmm":
            from sandredu.vmm.server import VMMClient
            VMMClient(CONF.agent.vmm_socket).call("spawn", sandbox_id=sandbox_id,
                                                  config=str(self.dir / f"{sandbox_id}.shim.json"))
        else:
            py = CONF.agent.shim_python or sys.executable
            with open(self.dir / f"{sandbox_id}.shim.log", "ab") as log:     # closed even if Popen fails
                proc = subprocess.Popen([py, "-m", "sandredu.cmd.shim", "--config",
                                         str(self.dir / f"{sandbox_id}.shim.json")],
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                        close_fds=True)
        t_spawned = time.perf_counter()
        client = ShimClient(cfg["control_socket"])
        try:
            client.wait_ready(deadline_s=30)
            t_ready = time.perf_counter()
            st = client.call("status")   # blocks until the shim finished start()
        except Exception:
            if proc is not None and proc.poll() is None:
                proc.kill()
            raise
        if st.get("state") not in ("warm", "running"):
            raise ShimError("start_failed", f"shim for {sandbox_id} ended in state {st.get('state')}")
        # where an owner process's start goes, seen from here: about 240 ms of a cold create's 576 ms shim start
        # were neither the network nor the owner's own start_total (2025.1 soak, RUNLOG 2026-11-07 13:26)
        st["timings"] = {**(st.get("timings") or {}),
                         "spawn_ms": round((t_spawned - t0) * 1000, 1),
                         "socket_ready_ms": round((t_ready - t_spawned) * 1000, 1),
                         "status_wait_ms": round((time.perf_counter() - t_ready) * 1000, 1)}
        with self._lock:
            self.clients[sandbox_id] = client
            if proc is not None:
                self.procs[sandbox_id] = proc
        return st

    # -- saved for the host's maintenance (decision D20) ------------------------------------------------------------
    SAVED = "saved.json"                     # the owner process's saved state (Shim.save), in the sandbox's directory

    def is_saved(self, sandbox_id: str) -> bool:
        return (self.workdir(sandbox_id) / self.SAVED).exists()

    def saved(self) -> list[str]:
        """Sandboxes saved here for a maintenance and not restored yet (one look at the directory)."""
        out = []
        for p in self.dir.iterdir():
            if not p.name.startswith(".") and (p / self.SAVED).exists():
                out.append(p.name)
        return sorted(out)

    def forget(self, sandbox_id: str) -> None:
        """A saved sandbox's owner process ends: its client goes (a new process gets a new one at the restore)."""
        with self._lock:
            c = self.clients.pop(sandbox_id, None)
            self.procs.pop(sandbox_id, None)
        if c is not None:
            c.close()

    def restore(self, sandbox_id: str, cfg: dict[str, Any], deadline_s: float = 120.0) -> dict[str, Any]:
        """A new owner process for a saved sandbox (Shim.restore_saved) with config `cfg` (`restore: true`, its
        snapshot_dir its suspended/): written, started through the vmm, and its status once it answers (its
        `restored` says how the restore went). Raises when it does not come up."""
        cfg = {**cfg, "restore": True}
        (self.dir / f"{sandbox_id}.shim.json").write_text(json.dumps(cfg, indent=2))
        if CONF.agent.shim_mode == "inline":
            shim = Shim(sandbox_id, pathlib.Path(cfg["workdir"]), base.load_snapshot(pathlib.Path(cfg["snapshot_dir"])),
                        self.engines[cfg["engine"]], rules=cfg.get("rules"), netns=cfg.get("netns"),
                        tap=cfg.get("tap"), egress_port=cfg.get("egress_port"),
                        idle_pause_s=int(cfg.get("idle_pause_s") or 0), guest_events=cfg.get("guest_events"),
                        egress_deny=cfg.get("egress_deny"), egress_own=cfg.get("egress_own"),
                        egress_host_allow=cfg.get("egress_host_allow"),
                        wake_on_traffic=bool(cfg.get("wake_on_traffic")))
            shim.restore_saved()
            with self._lock:
                self.clients[sandbox_id] = InlineShimClient(shim)
            return shim.status()
        proc = None
        if CONF.agent.shim_launcher == "vmm":
            from sandredu.vmm.server import VMMClient
            VMMClient(CONF.agent.vmm_socket).call("spawn", sandbox_id=sandbox_id,
                                                  config=str(self.dir / f"{sandbox_id}.shim.json"))
        else:
            py = CONF.agent.shim_python or sys.executable
            with open(self.dir / f"{sandbox_id}.shim.log", "ab") as log:
                proc = subprocess.Popen([py, "-m", "sandredu.cmd.shim", "--config",
                                         str(self.dir / f"{sandbox_id}.shim.json")],
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                        close_fds=True)
        client = ShimClient(cfg["control_socket"])
        try:
            client.wait_ready(deadline_s=deadline_s)
            st = client.call("status")
        except Exception:
            client.close()
            raise
        with self._lock:
            self.clients[sandbox_id] = client
            if proc is not None:
                self.procs[sandbox_id] = proc
        return st

    def client(self, sandbox_id: str):
        with self._lock:
            c = self.clients.get(sandbox_id)
        if c is None:
            if self.is_saved(sandbox_id):
                # before the socket: an owner process killed after its save but before it removed its socket left a
                # file nobody listens on (a vmm stopped right after the save)
                raise ShimError("saved", f"sandbox {sandbox_id} is saved for its host's maintenance and comes "
                                         "back when it is restored; try again in a few minutes")
            sock = self.workdir(sandbox_id) / "shim.sock"
            if not sock.exists():
                raise ShimError("gone", f"no owner process for sandbox {sandbox_id}")
            c = ShimClient(str(sock))   # re-attach after an agent restart
            with self._lock:
                self.clients[sandbox_id] = c
        return c

    @staticmethod
    def _kill_leftover_vmms(sandbox_id: str) -> bool:
        """False when it could not look (the vmm did not answer)."""
        from sandredu.vmm.server import VMMClient, kill_leftovers

        try:
            if CONF.agent.shim_mode == "process" and CONF.agent.shim_launcher == "vmm":
                killed = VMMClient(CONF.agent.vmm_socket).call("kill_vmms", sandbox_id=sandbox_id)["killed"]
            else:
                killed = kill_leftovers(sandbox_id)        # the VMMs are in this process's own namespace
            if killed:
                LOG.warning("killed VMM processes %s left by the dead owner process of %s", killed, sandbox_id)
        except Exception:  # noqa: BLE001
            LOG.exception("could not look for VMMs left by %s", sandbox_id)
            return False
        return True

    def destroy(self, sandbox_id: str, reason: str = "api") -> Optional[dict[str, Any]]:
        """The owner process's answer (with the sandbox's last `usage`, decision D14), or None when it was gone.
        Raises ShimError, after doing all else, when a VMM the owner process may have left could not be looked
        for (the vmm did not answer): the agent then records the cleanup as failed and runs it again (eighth review:
        the failure was only logged, and such a VMM ran on)."""
        import shutil

        vmms_unchecked = False
        answer: Optional[dict[str, Any]] = None
        wd = self.workdir(sandbox_id)
        try:
            r = self.client(sandbox_id).call("destroy", reason=reason)
            answer = r if isinstance(r, dict) else None
        except (ShimError, OSError):
            # the owner process is already gone (vmm restart, crash, host reboot): stop the VMM it may have left
            # running (its own session, issue #3), then clean what it left
            vmms_unchecked = not self._kill_leftover_vmms(sandbox_id)
        # the event log goes where a normal destroy archives it (Shim.destroy), also when the owner process could not
        # move it: Shim.destroy ignores that failure, and the directory is removed next (review of 038ba87)
        from sandredu.shim import eventlog

        log = wd / "events.jsonl"
        if log.exists() or eventlog.parts_dir(log).is_dir():
            try:
                dest = None
                if not log.exists():
                    # its parts without the log (a sandbox with no end, P39): a move a stop cut short after the log, or
                    # a stop between a day's close and its new file. Beside the log already archived, else into the
                    # archive with an empty log (review of a70adbf, finding 4: they went with the directory)
                    found = eventlog.find_archive(self.dir, sandbox_id)
                    dest = found if found is not None and found.name.endswith(eventlog.FULL_SUFFIX) else None
                eventlog.move_log(log, dest or eventlog.archive_path(self.dir, sandbox_id))
            except OSError:
                LOG.exception("could not keep the event log of %s", sandbox_id)
        # a sandbox of [agent] long_retention_projects: its archived log to the long retention's own root (the owner
        # process reads no configuration, so the agent moves it). Before the directory goes: a cleanup that stops
        # here runs again at the agent's next start, and the agent's sweep then finds what is left
        if CONF.agent.long_retention_projects:
            try:
                from sandredu.shim import eventlog
                eventlog.keep_long(self.dir, sandbox_id, CONF.agent.long_retention_projects)
            except Exception:  # noqa: BLE001 - the destroy goes on
                LOG.exception("could not move the event log of %s to the long retention", sandbox_id)
        # also after a destroy the owner process carried out: it archived its event log but leaves its control
        # socket here, and with the jailer the engine removes the jail, not this directory. A second cleanup of each
        # sandbox removed it until eca403c; then every report warned "does not answer" for each sandbox deleted in
        # the last hour (VM, 2025.1: 554 such directories 5 minutes into a soak, RUNLOG 2026-11-07 20:51)
        shutil.rmtree(wd, ignore_errors=True)
        try:
            st = wd.stat()
        except OSError:
            pass
        else:
            # not removable (a read-only filesystem, an immutable flag, a security module): remembered as it is now,
            # so the agent does not take it for a directory made again after this cleanup (issue #18) and clean it
            # up at every report (review of issue #18's fix)
            self.stuck[sandbox_id] = (st.st_ino, st.st_ctime_ns)
            LOG.warning("could not remove %s after destroying its sandbox; it stays until removed by hand", wd)
        with self._lock:
            c = self.clients.pop(sandbox_id, None)
            p = self.procs.pop(sandbox_id, None)
        if c is not None:
            c.close()
        if p is not None:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        # the archived event log (<id>.events.jsonl) stays for [agent] events_retention_hours, and a non-empty owner
        # process log (a crash, a traceback) until prune removes leftovers after an hour
        try:
            (self.dir / f"{sandbox_id}.shim.json").unlink()
        except FileNotFoundError:
            pass
        # a wake request its owner process left (docs/wake-on-traffic.md; Shim.destroy removes its own), and the delete
        # request of one that ended its VM itself (Shim._end_itself): this is that delete
        (self.dir / ".wake" / sandbox_id).unlink(missing_ok=True)
        (self.dir / ".ended" / sandbox_id).unlink(missing_ok=True)
        log = self.dir / f"{sandbox_id}.shim.log"
        try:
            if log.stat().st_size == 0:
                log.unlink()
        except FileNotFoundError:
            pass
        if vmms_unchecked:
            raise ShimError("vmm", f"could not look for VMMs left by {sandbox_id}: the vmm did not answer")
        return answer

    def prune(self, events_retention_s: float, leftover_age_s: float = 3600.0) -> dict[str, int]:
        """Delete archived event logs older than the retention, and configs/logs of sandboxes that no longer have a
        working directory (left by crashes), once they are older than leftover_age_s."""
        import time as _time

        from sandredu.shim import eventlog

        now = _time.time()
        removed = {"events": eventlog.prune_archives(self.dir, events_retention_s, now), "leftovers": 0}
        for p in self.dir.iterdir():
            name = p.name
            try:
                age = now - p.stat().st_mtime
            except FileNotFoundError:
                continue
            if name.endswith(".events.jsonl") and age > events_retention_s:
                p.unlink(missing_ok=True)
                removed["events"] += 1
            elif name.endswith((".shim.json", ".shim.log")) and age > leftover_age_s:
                sid = name.split(".", 1)[0]
                if not (self.dir / sid).is_dir():
                    p.unlink(missing_ok=True)
                    removed["leftovers"] += 1
        return removed

    def live(self, check: bool = False, among: Optional[list[str]] = None) -> list[str]:
        """Sandboxes with a control socket; with check=True only those whose owner process answers. `among`: check
        only these (a list from an earlier call) instead of scanning the directory again.

        A socket file outlives its process (vmm restart, crash), so liveness is "accepts a connection".
        """
        import socket as _socket
        from sandredu.common import uds

        out = []
        for p in (self.dir / sid for sid in among) if among is not None else self.dir.iterdir():
            sock = p / "shim.sock"
            if not (p.is_dir() and sock.exists()):
                continue
            if check:
                s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                s.settimeout(1.0)
                try:
                    uds.connect(s, str(sock))
                except (ConnectionRefusedError, FileNotFoundError):
                    continue          # nobody listens: the owner process is gone
                except OSError:
                    pass              # a listener that is busy (full backlog, slow accept) is alive (RUNLOG 08:11)
                finally:
                    s.close()
            out.append(p.name)
        return out

    def dead(self) -> list[str]:
        """Sandboxes whose control socket exists but nobody listens on it, on two checks in a row (one check that
        failed under load destroyed a running sandbox during an exec; measured 08:11). One scan of the directory
        (it ran on every report and scanned it twice, plus once per suspect)."""
        with_socket = self.live()
        alive = set(self.live(check=True, among=with_socket))
        suspects = getattr(self, "_suspects", {})
        out = []
        for sid in with_socket:
            if sid in alive or self.is_saved(sid):
                # saved for a maintenance: its process ended on purpose (decision D20)
                suspects.pop(sid, None)
                continue
            suspects[sid] = suspects.get(sid, 0) + 1
            if suspects[sid] >= 2:
                out.append(sid)
                suspects.pop(sid, None)
        present = set(with_socket)
        for sid in [x for x in suspects if x not in present]:
            suspects.pop(sid, None)
        self._suspects = suspects
        return out

    def reap(self) -> list[str]:
        """Sandboxes whose shim process exited on its own."""
        gone = []
        with self._lock:
            for sid, p in list(self.procs.items()):
                if p.poll() is not None:
                    gone.append(sid)
                    self.procs.pop(sid, None)
                    c = self.clients.pop(sid, None)
                    if c is not None:
                        c.close()
        return gone

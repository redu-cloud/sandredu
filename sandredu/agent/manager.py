"""sandredu-agent: one per host. Keeps templates, snapshots and the warm set; routes calls to owner processes.

Called by sandredu-api for claim, exec, files, events and actions (the hot path: over the signed HTTP data path,
sandredu/agent/datapath.py, or RPC on topic `sandredu-agent`, server = [DEFAULT] host) and by sandredu-conductor
over RPC (fill_warm, build_sandbox, destroy, prune_templates).
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import secrets
import shutil
import pathlib
import threading
import time
from collections.abc import Callable
from typing import Any, Optional

import oslo_messaging as messaging
from oslo_log import log as logging

from sandredu.common import context as sctx
from sandredu.common import exception, glance, rpc
from sandredu.conf import CONF
from sandredu.engines import base, load_engine
from sandredu.agent import moves
from sandredu.agent.shims import ShimSupervisor
from sandredu.agent.templates import TemplateStore
from sandredu.agent.volumes import mount_paths_meet
from sandredu.shim.client import ShimError

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
LOG = logging.getLogger(__name__)


def _wall_ms() -> float:
    """This host's wall clock in Unix ms: the lease channel's clock window is checked by it (tests move it)."""
    return time.time() * 1000.0


def _unknown_op(e: BaseException, op: str) -> bool:
    """Whether an owner process refused `op` as one it does not know: one from before that op. Its dispatch raises
    ValueError("unknown op 'x'"), which reaches the agent as that ValueError (inline) or as ShimError `internal` with
    that text (over its socket)."""
    text = f"unknown op {op!r}"
    if isinstance(e, ValueError):
        return str(e) == text
    return isinstance(e, ShimError) and e.code == "internal" and str(e.message).endswith(text)


class _DaemonWorkers:
    """Run callables on at most `size` daemon threads. An executor's threads are joined when the process exits, so a
    cleanup stuck in ovs-vsctl kept a stopping agent alive past its drain (eighth review: 3 s against 0.1 s)."""

    def __init__(self, size: int, name: str):
        self._size, self._name = size, name
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._threads = 0
        self._pending = 0
        self._stopped = False

    def submit(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if self._stopped:
                raise RuntimeError("stopped")
            self._pending += 1
            self._q.put(fn)                     # a worker that exists takes it
            start = self._threads < min(self._size, self._pending)
            if start:
                self._threads += 1
                name = f"{self._name}-{self._threads}"
        if not start:
            return
        try:
            threading.Thread(target=self._run, daemon=True, name=name).start()
        except BaseException:  # noqa: BLE001 - out of threads: the work still runs, here
            with self._lock:
                self._threads -= 1
                alone = self._threads == 0
                stranded = []
                while alone:                    # no worker exists or is starting: what waits would wait forever
                    try:
                        item = self._q.get_nowait()
                    except queue.Empty:
                        break
                    if item is not None:
                        stranded.append(item)
            # run on the caller's thread: dropped, it stayed counted and drain waited its whole timeout, or it was
            # lost to its submitter (tenth and eleventh reviews)
            for item in stranded:
                try:
                    item()
                except Exception:  # noqa: BLE001
                    LOG.exception("background work failed")
                finally:
                    with self._lock:
                        self._pending -= 1
                        if self._pending <= 0:
                            self._idle.notify_all()

    def _run(self) -> None:
        while True:
            fn = self._q.get()
            if fn is None:
                return
            try:
                fn()
            except Exception:  # noqa: BLE001
                LOG.exception("background work failed")
            finally:
                with self._lock:
                    self._pending -= 1
                    if self._pending <= 0:
                        self._idle.notify_all()

    def wait(self, timeout: float) -> bool:
        """True when nothing is queued or running."""
        with self._lock:
            return self._idle.wait_for(lambda: self._pending <= 0, timeout)

    def stop(self) -> None:
        """Take no more work and drop what waits; work that runs ends on its own."""
        with self._lock:
            self._stopped = True
        while True:
            try:
                fn = self._q.get_nowait()
            except queue.Empty:
                return
            if fn is not None:
                with self._lock:
                    self._pending -= 1


def engine_options(name: str) -> dict[str, Any]:
    if name == "firecracker":
        c = CONF.firecracker
        return {"firecracker_bin": c.firecracker_bin, "jailer_bin": c.jailer_bin, "use_jailer": c.use_jailer,
                "jailer_uid": c.jailer_uid, "jailer_gid": c.jailer_gid, "chroot_base": c.chroot_base,
                "log_level": c.log_level, "cgroup_limits": c.cgroup_limits, "volume_slots": c.volume_slots,
                "memory_overhead_mb": c.memory_overhead_mb}
    if name == "cloud-hypervisor":
        c = CONF.cloud_hypervisor
        fc = CONF.firecracker
        return {"ch_bin": c.ch_bin, "memory_restore_mode": c.memory_restore_mode, "landlock": c.landlock,
                "cgroup_limits": c.cgroup_limits, "memory_overhead_mb": c.memory_overhead_mb,
                "run_as_uid": fc.jailer_uid if c.unprivileged else None,
                "run_as_gid": fc.jailer_gid if c.unprivileged else None}
    if name == "qemu":
        c = CONF.qemu
        fc = CONF.firecracker
        return {"qemu_bin": c.qemu_bin, "accel": c.accel, "machine": c.machine, "boot_timeout": c.boot_timeout,
                "tcg_tb_size_mb": c.tcg_tb_size_mb, "seccomp": c.seccomp, "cgroup_limits": c.cgroup_limits,
                "memory_overhead_mb": c.memory_overhead_mb,
                "run_as_uid": fc.jailer_uid if c.unprivileged else None,
                "run_as_gid": fc.jailer_gid if c.unprivileged else None}
    return {}


def _glance_downloader():
    def download(image_id: str, dest: pathlib.Path) -> None:
        # checks the HTTP status and Glance's hash of the image; a mismatch leaves no file behind
        r = glance.download(image_id, dest)
        LOG.info("downloaded image %s: %s bytes, %s", image_id, r["bytes"],
                 f"{r['hash_algo']} verified" if r["verified"] else "Glance has no hash for it")
    return download


_Destroyed = exception.SandboxDestroyed      # crosses RPC as itself (sandredu.common.exception is allowed)



class AgentManager:
    target = messaging.Target(version="1.0")
    # the cap on all sandboxes together ([agent] sandboxes_cpu_share, decision D24) as sandredu-vmm last answered it:
    # "max 100000" for none, None while it is not known (no vmm, a vmm from before it, a failed call); and the last
    # problem with it that was logged, so that one that lasts is logged once
    _sandboxes_cpu_max: Optional[str] = None
    _cpu_cap_problem: Optional[str] = None

    def __init__(self, host: Optional[str] = None, placement=None, network=None, conductor=None,
                 engines: Optional[dict[str, base.Engine]] = None):
        self.host = host or CONF.host
        state = pathlib.Path(CONF.state_path)
        self.engines: dict[str, base.Engine] = engines or {n: load_engine(n, **engine_options(n))
                                                           for n in CONF.agent.engines}
        self.templates = TemplateStore(str(state), glance_download=_glance_downloader())
        self.shims = ShimSupervisor(state / "sandboxes", self.engines,
                                    {n: engine_options(n) for n in self.engines})
        from sandredu.agent.volumes import Volumes

        self.volumes = Volumes(self.host, state)        # Cinder volumes (docs/volumes.md); nothing until one comes
        self._open_state_to_vm_group(state)
        self.placement = placement
        self.network = network
        self.conductor = conductor
        self._execs: dict[str, int] = {}                # sandbox id -> execs running
        self._execs_lock = threading.Lock()
        # streams (terminals, docs/terminal.md): open on this host's data path, and the token nonces used here
        from sandredu.common.wstoken import UsedNonces
        self._streams_open = 0
        self._streams_by_project: dict[str, int] = {}
        self._streams_lock = threading.Lock()
        self._stream_nonces = UsedNonces(slack_s=float(CONF.data_path.max_skew_s))
        self.netinfo: dict[str, Any] = {}          # sandbox id -> NetHandle
        self.allocations: dict[str, dict[str, Any]] = {}   # sandbox id -> allocation body, for healing
        # sandbox id -> when its cleanup began (monotonic), kept for CLEANED_KEEP_S: the vmm reports every owner
        # process once more after it exited, also those this agent destroyed itself (every API delete), and a second
        # cleanup cost a Neutron port lookup, OVS and netns commands (measured in the 2025.1 soak: 1947 second
        # cleanups for 1951 sandboxes, RUNLOG 2026-11-07 13:06)
        self._cleanups: dict[str, float] = {}
        self._cleanups_lock = threading.Lock()
        # one cleanup at a time per sandbox: a second destroy waits for the running one (two at once both looked
        # the port up); starts in progress, and destroys that came while one ran (second review of 2026-11-07: the
        # first destroy of a slow fill found nothing to stop, and later destroys returned early for an hour while
        # the VM it then started ran)
        self._cleanup_running: dict[str, threading.Event] = {}
        # cleanups that raised: id -> (first failure, last failure), monotonic. A start of the id is refused as after a
        # finished one; the next destroy runs it again, and the report loop does once a minute for an hour (sixth and
        # seventh reviews: a failed one left nothing behind, and nothing tried it again)
        self._cleanup_failed: dict[str, tuple[float, float]] = {}
        # the report loop's cleanups: at most 4 at a time, each id queued once (a vmm restart ends every owner at once)
        self._cleanup_pool = _DaemonWorkers(4, "cleanup")
        self._cleanup_queued: set[str] = set()
        # starting, or attaching or detaching a volume (_volume_op): a destroy meanwhile waits for its end
        self._starting: set[str] = set()
        self._destroy_requested: set[str] = set()
        self._cleanup_after_start: set[str] = set()     # cleanups asked for during a start: it runs them at its end
        self._volume_locks: dict[str, threading.Lock] = {}   # one volume attach or detach at a time per sandbox
        self._volume_running: dict[str, Optional[str]] = {}  # sandbox id -> the volume its operation is for
        self._stop = threading.Event()
        self._pruned_at = 0.0
        # [agent] long_retention_projects: one run at a time, off the report loop (a summary reads a whole log); the
        # days of the short archive its sweep has read whole (eventlog.route_long: <day> -> that directory's mtime);
        # its last thread (tests join it)
        self._long_retention_running = threading.Lock()
        self._long_routed: dict[str, int] = {}
        self._long_retention_thread: Optional[threading.Thread] = None
        self._rp_at = 0.0
        # sandbox.usage notifications (decision D14, item 3): when the last periodic ones went, and each sandbox's
        # last totals, for the period's figures
        self._usage_at = time.monotonic()
        self._usage_last: dict[str, dict[str, Any]] = {}
        self._usage_lock = threading.Lock()
        # one run of emit_usage at a time, off the report loop: a stuck owner process holds each call up to its
        # client's timeout (120 s), and the report is the host's heartbeat
        self._usage_running = threading.Lock()
        self._usage_thread: Optional[threading.Thread] = None
        # [agent] idle_suspend_s: one scan at a time, and when each sandbox handed to the conductor may be asked again
        self._idle_suspend_running = threading.Lock()
        self._idle_suspend_next: dict[str, float] = {}
        # the sandboxes left paused because the host's disk was short, logged once each
        self._idle_suspend_short: set[str] = set()
        # [agent] wake_suspended_on_traffic: when each sandbox handed to the conductor for a wake may be handed again
        self._traffic_wake_next: dict[str, float] = {}
        # sandboxes whose owner process ended its VM itself: when each may be handed to the conductor again, and the
        # tokens of the rate those hand-offs are held to (ENDED_RATE, ENDED_BURST)
        self._ended_next: dict[str, float] = {}
        self._ended_tokens = float(self.ENDED_BURST)
        self._ended_at = time.monotonic()
        self._traffic_wake_tokens = float(self.TRAFFIC_WAKE_BURST)
        self._traffic_wake_at = time.monotonic()
        # the final usage of each sandbox goes out from a sender thread of its own, never inside the cleanup: the
        # notifier retries until the broker answers, which held deletes and the agent's RPC threads (review of
        # 8ce49a0); and once it went out, no periodic one follows for that sandbox (the ids, for two hours)
        self._notify_q: queue.SimpleQueue = queue.SimpleQueue()
        self._notify_cv = threading.Condition()
        self._notify_pending = 0
        self._notify_thread: Optional[threading.Thread] = None
        self._usage_finals: dict[str, float] = {}
        self._fills: set[threading.Thread] = set()
        self._fills_lock = threading.Lock()
        self.rp: dict[str, str] = {}
        # saved for the host's maintenance (decision D20): one save or restore at a time; while any is saved here (or a
        # save runs) no new sandbox starts here; when each failed restore may be tried again
        self._save_lock = threading.Lock()
        self._started_at = time.time()
        self._maintenance = bool(self._saved_for_maintenance())
        self._saving = False                            # a save runs (under _cleanups_lock with _maintenance)
        self._claiming: set[str] = set()                # claims under way: a save waits for them, as for starts
        self._restore_next: dict[str, tuple[float, int]] = {}
        # moves between hosts (decision D26): this host's offers of saved sandboxes, and one move per sandbox at a time
        self.moves = moves.MoveOffers()
        self._move_locks: dict[str, threading.Lock] = {}
        self._move_locks_lock = threading.Lock()
        self._restore_thread: Optional[threading.Thread] = None

    # -- helpers --------------------------------------------------------------------------------------------
    def fingerprints(self) -> dict[str, str]:
        return {n: e.host_fingerprint() for n, e in self.engines.items()}

    def _start(self, ctx, sandbox: dict[str, Any], template: dict[str, Any], warm: bool,
               then: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None) -> dict[str, Any]:
        """Start the sandbox's VM with its id marked as starting: a destroy meanwhile is deferred to the start's end
        (stopping a start half way left its VM to start after). `then(result)` runs inside that window too: a cold
        build's claim, which a destroy that came just after the VM start ran beside, and the deleted row came back as
        running (sixth review of 2026-11-07). A deferred destroy is carried out also when the start fails: the start
        took it over from its caller, and a cold build whose conductor stopped waiting has nobody else to do it."""
        sid = sandbox["id"]
        with self._cleanups_lock:
            # under the lock a save sets the maintenance under: a start is either refused or waited for by the save
            self._not_in_maintenance()
            if sid in self._cleanups or sid in self._cleanup_running or sid in self._cleanup_failed:
                raise _Destroyed(id=sid, when="before")
            self._starting.add(sid)
        r: dict[str, Any] = {}
        failed: Optional[BaseException] = None
        try:
            r = self._start_vm(ctx, sandbox, template, warm)
            if then is not None:
                r = then(r)
        except BaseException as e:  # noqa: BLE001 - raised again below, after the bookkeeping
            failed = e
        with self._cleanups_lock:
            self._starting.discard(sid)
            requested = sid in self._destroy_requested
            self._destroy_requested.discard(sid)
            gone = sid in self._cleanup_after_start
            self._cleanup_after_start.discard(sid)
        if requested:
            try:
                self._cleanup(sid, "destroyed while it started")
            except Exception:  # noqa: BLE001 - recorded as failed; the next destroy tries again
                LOG.exception("cleanup of %s after its start failed", sid)
            raise _Destroyed(id=sid, when="while") from failed
        if gone:
            # not as _Destroyed: a warm fill reports a failure to the conductor, but not a destroy (fill_warm)
            try:
                self._cleanup(sid, "owner process gone while it started")
            except Exception:  # noqa: BLE001 - recorded as failed: the report loop tries it again
                LOG.exception("cleanup of %s after its start failed", sid)
            if failed is None:
                failed = exception.SandreduException(f"the owner process of sandbox {sid} went while it started")
        if failed is not None:
            raise failed
        return r

    def _start_vm(self, ctx, sandbox: dict[str, Any], template: dict[str, Any], warm: bool) -> dict[str, Any]:
        engine = self.engines.get(sandbox["engine"])
        if engine is None:
            # a plan made from this host's engines before they changed: the conductor reads them from the agent's
            # last report (measured: warm fills for firecracker reached a restarted qemu-only agent and failed with
            # a bare KeyError, RUNLOG 2026-11-12)
            # this host's name on a later line: a cold build's fault and answer carry the first line, to members too
            # (P30)
            raise exception.NoValidHost(reason=f"engine {sandbox['engine']} is not enabled on the host this sandbox "
                                               "was placed on",
                                        details=f"host {self.host} runs {', '.join(sorted(self.engines)) or 'none'}")
        network = bool(CONF.agent.network_enabled and sandbox.get("network_id") and self.network is not None)
        t0 = time.perf_counter()
        user_snap = (sandbox.get("decision") or {}).get("snapshot_id")
        if user_snap:
            # a sandbox made from a user snapshot (decision D14): its memory and disks, not the template's
            snap = self._user_snapshot(engine, user_snap, sandbox)
        else:
            snap = self.templates.snapshot(engine, template, sandbox["vcpus"], sandbox["memory_mb"], network,
                                           tap_setup=self.network.template_netns if network else None)
        t_snap = time.perf_counter()
        netns = tap = mtu = None
        net_timings: dict[str, Any] = {}
        if network:
            # a warm VM for a project's own network ([seam] warm_on_networks) has no owner yet: its port is made in the
            # project it was built for (warm_project_id), with the groups its decision names, as a cold create's is
            h = self.network.prepare(sandbox["id"], sandbox["network_id"],
                                     sandbox.get("project_id") or sandbox.get("warm_project_id") or None,
                                     request=(sandbox.get("decision") or {}).get("network"))
            self.netinfo[sandbox["id"]] = h
            netns, tap, mtu, net_timings = h.netns, h.tap, h.mtu, h.timings
        if warm and sandbox.get("warm_project_id"):
            # what it was built for, kept beside it: its handle lives in this agent's memory only, and after a restart
            # a claim without one must still be refused (_hand_over; security review of 2 Dec 2026, finding 2). Gone
            # with its work directory when it is destroyed
            wd = self.shims.workdir(sandbox["id"])
            wd.mkdir(parents=True, exist_ok=True)
            (wd / self.PREPLUGGED_MARK).write_text(json.dumps(
                {"project_id": sandbox["warm_project_id"], "network_id": sandbox["network_id"]}))
        prefault = None
        if user_snap:
            pass                     # its pages are the snapshot's own: no template warm-up to touch them
        elif CONF.agent.prefault and template.get("warmup") and (warm or CONF.agent.prefault_cold):
            # on a cold create the caller waits for it (about 100 ms measured, issue #15)
            prefault = list(template["warmup"][-1])
        if warm and CONF.agent.prefault_memory_mb and not user_snap:
            # write and free that much guest memory once, so the first commands after a claim find their pages
            # already backed on the host instead of faulting them in (warm fills only: it takes about 13 ms per
            # MiB in the nested test VM, RUNLOG 2026-11-07 08:31)
            touch = (f"head -c {int(CONF.agent.prefault_memory_mb)}M /dev/zero > /dev/shm/.sandredu-prefault; "
                     "rm -f /dev/shm/.sandredu-prefault")
            prefault = ["/bin/sh", "-c", touch + ('; exec "$@"' if prefault else ""), "sh", *(prefault or [])]
        proxied = bool(netns and CONF.agent.egress_proxy)
        # a cold create's bandwidth cap (docs/net-rate.md), set before its VM runs; a warm VM gets its owner's at the
        # claim. A row without the key (a warm fill, or a conductor from before caps) passes none: the owner process
        # keeps the cap the snapshot carries (none in a template's)
        decision = sandbox.get("decision") or {}
        rate = base.net_rate_mbit(decision.get("net_rate_mbit"), "decision.net_rate_mbit")
        st = self.shims.start(sandbox["id"], sandbox["engine"], snap, warm=warm, netns=netns, tap=tap, guest_mtu=mtu,
                              prefault_argv=prefault, rules=(sandbox.get("metadata") or {}).get("rules"),
                              egress_port=(CONF.agent.egress_port if proxied else None),
                              idle_pause_s=int((sandbox.get("metadata") or {}).get("idle_pause_s",
                                                                                    CONF.agent.idle_pause_s)),
                              pause_warm=self._pause_warm(template),
                              # the platform's deny list, never over the subnet of the sandbox's own port
                              egress_deny=[c.strip() for c in CONF.agent.egress_deny_cidrs or [] if c.strip()]
                              if proxied else None,
                              # the host's own address and port pairs it may reach all the same
                              egress_host_allow=[c.strip() for c in CONF.agent.egress_host_allow or [] if c.strip()]
                              if proxied else None,
                              egress_own=[c for c in [getattr(self.netinfo.get(sandbox["id"]), "cidr", None)] if c]
                              if proxied else None,
                              **({"net_rate_mbit": rate} if "net_rate_mbit" in decision else {}),
                              **self._direct_bind_kw(sandbox["id"], warm=warm, network=network))
        if rate is not None and st.get("net_rate_mbit") != rate:
            # an owner process from before caps (an old sandredu_vmm) ignores the cap: its sandbox must not run
            # without it. The failed start's cleanup ends the VM (the conductor's destroy of a failed build)
            raise exception.SandreduException(
                f"the owner process of sandbox {sandbox['id']} did not set its bandwidth cap of {rate} Mbit/s (it "
                f"reports {st.get('net_rate_mbit', 'no cap support')!r}): this host's sandredu_vmm is older than "
                "net_rate_mbit")
        out = {"state": st.get("state"), "snapshot": snap.id,
               "net_rate_mbit": st.get("net_rate_mbit"),
               # the range its VM is built with (docs/elastic.md; None without one): the sandbox's own
               "elastic": base.public_range(snap.meta.get("elastic")),
               "timings": {"snapshot_ready_ms": round((t_snap - t0) * 1000, 1),
                           "shim_start_ms": round((time.perf_counter() - t_snap) * 1000, 1),
                           "network": net_timings, "shim": st.get("timings")}}
        if network:
            h = self.netinfo[sandbox["id"]]
            out.update({"port_id": h.port_id, "ip_address": h.ip})
        return out

    # -- RPC: conductor -> agent ----------------------------------------------------------------------------
    def fill_warm(self, ctx, sandbox: dict[str, Any], template: dict[str, Any]) -> None:
        """Cast. Build one warm VM, then report back to the conductor."""
        def work():
            try:
                r = self._start(ctx, sandbox, template, warm=True)
                if self.conductor:
                    self.conductor.warm_ready(ctx, sandbox["id"], r)
            except _Destroyed as e:
                # deleted while it was filled (the reconciler, a trim): not a build failure, nothing to report
                LOG.info("warm fill %s ended: %s", sandbox["id"], e)
            except Exception as e:  # noqa: BLE001
                LOG.exception("warm fill %s failed", sandbox["id"])
                try:
                    self._cleanup(sandbox["id"])
                except Exception:  # noqa: BLE001 - recorded as failed: the report loop tries it again
                    LOG.exception("cleanup of the failed warm fill %s failed", sandbox["id"])
                # reported in any case: unreported, its row stayed building for build_timeout with its allocation,
                # and the planner counted it (ninth review)
                if self.conductor:
                    self.conductor.warm_failed(ctx, sandbox["id"], f"{type(e).__name__}: {e}")
        self._spawn(work, f"fill-{sandbox['id'][:8]}")

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        """A background thread that drain() waits for (warm fills, the report loop's cleanups)."""
        t = threading.Thread(target=target, daemon=True, name=name)
        with self._fills_lock:
            # finished ones go: the set kept every fill's Thread until shutdown, about 2.2 KB each (review of
            # 2026-11-07; at the soak's rate about 150 MB a day, inferred). Started under the lock, so a thread
            # another one adds meanwhile is never taken for a finished one.
            self._fills = {f for f in self._fills if f.is_alive()}
            self._fills.add(t)
            t.start()

    def drain(self, timeout: float = 10.0) -> None:
        """Wait for warm fills and background port work (renames, deletes) in flight (tests, shutdown)."""
        deadline = time.monotonic() + timeout
        with self._fills_lock:
            fills = list(self._fills)
        for t in fills:
            t.join(max(0.0, deadline - time.monotonic()))
        with self._fills_lock:
            self._fills = {t for t in self._fills if t.is_alive()}
        self._cleanup_pool.wait(max(0.0, deadline - time.monotonic()))
        work = getattr(self.network, "work", None)
        while work is not None and work.pending() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.flush_notifications(max(0.0, deadline - time.monotonic()))     # the final usages queued meanwhile

    def build_sandbox(self, ctx, sandbox: dict[str, Any], template: dict[str, Any], owner: dict[str, Any],
                      env: Optional[dict[str, str]] = None) -> dict[str, Any]:
        """Call. Cold path: restore and claim in one go (no warm VM fitted)."""
        def claim(r: dict[str, Any]) -> dict[str, Any]:
            r["claim"] = self._claim_then_volumes(sandbox, owner, env, r)
            return r
        r = self._start(ctx, sandbox, template, warm=False, then=claim)
        self._ready_after(sandbox["id"])
        return r

    def _claim_then_volumes(self, sandbox: dict[str, Any], owner: dict[str, Any], env, r: dict[str, Any]) -> Any:
        """A cold create's claim, then the volumes it asked for (`decision.volumes`, checked by the API as the
        owner): each attached in Cinder for this host, connected, put in the VM's next slot and mounted. A failure
        raises, and the start's cleanup lets go of what was attached (records in the state directory)."""
        # a user snapshot's VM carries its parent's SSH (its sshd, keys and host keys): reset at the claim (docs/ssh.md)
        from_snapshot = bool((sandbox.get("decision") or {}).get("snapshot_id"))
        claimed = self.shims.client(sandbox["id"]).call("claim", owner=owner, env=env,
                                                        disk_gb=sandbox.get("disk_gb"),
                                                        **({"user_snapshot": True} if from_snapshot else {}))
        vols = (sandbox.get("decision") or {}).get("volumes")
        if vols:
            r["volumes"] = self._attach_volumes(sandbox["id"], vols)
        return claimed

    def _attach_volumes(self, sandbox_id: str, vols: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [self._attach_one(sandbox_id, v, slot) for slot, v in enumerate(vols)]

    def _attach_one(self, sandbox_id: str, v: dict[str, Any], slot: int) -> dict[str, Any]:
        """One volume into one slot of the sandbox's VM: Cinder's attachment and the host's connection (recorded
        first), the owner process's mount, Cinder's os-complete. A failure lets go of this volume before it is
        raised, so a running sandbox keeps nothing half attached, but only once the owner process has it out of the
        VM: the host never disconnects a device a slot may still point at, or that the guest may still have mounted
        (review of 959dca9). What cannot be let go of stays recorded, for a detach or the sandbox's delete."""
        rec = self.volumes.attach(sandbox_id, v["id"], extra={"slot": slot, "mount_path": v["mount_path"]})
        shim = self._shim(sandbox_id)
        try:
            got = shim.call("volume_attach", slot=slot, device_path=rec["path"], mount_path=v["mount_path"],
                            volume_id=v["id"], format_blank=bool(v.get("format", True)),
                            attachment_id=rec["attachment_id"])
        except ShimError as e:
            if e.code == "gone":
                self._out_then_let_go(sandbox_id, rec, "the owner process went during its attach")
            else:
                # the owner process answered: its failed attach took the volume out of the slot again
                self._let_go(sandbox_id, rec, "its mount failed")
            raise
        except Exception:
            # no answer (the call timed out, the connection broke): the owner process may still be attaching it
            self._out_then_let_go(sandbox_id, rec, "its attach gave no answer")
            raise
        try:
            self.volumes.complete(sandbox_id, rec)
        except Exception:
            # as Nova when attachment_complete fails: out of the guest, then let go
            self._out_then_let_go(sandbox_id, rec, "Cinder did not complete it")
            raise
        return {"volume_id": v["id"], "mount_path": v["mount_path"], "slot": slot,
                "guest_device": got.get("guest_device"), "formatted": got.get("formatted"),
                "attachment_id": rec["attachment_id"], "ms": got.get("ms")}

    def _out_then_let_go(self, sandbox_id: str, rec: dict[str, Any], why: str) -> None:
        """A forced detach in the owner process first (it waits for an attach of it still running there, and
        cancels one not begun), then the host lets go. When the owner process does not confirm the volume is out
        of the VM, nothing is let go of and the record stays."""
        try:
            self._shim(sandbox_id).call("volume_detach", volume_id=rec["volume_id"], slot=rec.get("slot"),
                                        force=True, cancel=rec["attachment_id"])
        except Exception as e:  # noqa: BLE001 - the attach's error is the one raised
            LOG.warning("sandbox %s: volume %s stays attached after %s: the owner process did not take it out (%s); "
                        "a detach or the sandbox's delete lets go of it", sandbox_id, rec.get("volume_id"), why, e)
            return
        self._let_go(sandbox_id, rec, why)

    def _let_go(self, sandbox_id: str, rec: dict[str, Any], why: str) -> None:
        try:
            self.volumes.release_one(sandbox_id, rec)
        except Exception as e:  # noqa: BLE001 - the attach's error is the one raised; the record stays
            LOG.warning("sandbox %s: letting go of volume %s after %s failed (a detach or the sandbox's delete "
                        "tries again): %s", sandbox_id, rec.get("volume_id"), why, e)

    # -- volumes of a running sandbox (docs/volumes.md) -------------------------------------------------------
    VOLUME_OP_WAIT_S = 30.0

    @contextlib.contextmanager
    def _volume_op(self, sandbox_id: str, what: str, volume_id: Optional[str]):
        """One attach or detach at a time per sandbox, marked as a start is: a destroy meanwhile (a delete, the
        report loop's cleanup of a gone owner process) waits for its end and then runs, so it never lets go of
        the volumes while this one attaches another or half detached one. As in _start, a destroy deferred so is
        carried out also when the operation fails."""
        with self._cleanups_lock:
            lock = self._volume_locks.setdefault(sandbox_id, threading.Lock())
        if not lock.acquire(timeout=self.VOLUME_OP_WAIT_S):
            raise exception.Conflict(reason=f"another volume attach, detach or resize of sandbox {sandbox_id} has "
                                            f"not ended in {self.VOLUME_OP_WAIT_S:.0f} s")
        try:
            with self._cleanups_lock:
                if sandbox_id in self._cleanups or sandbox_id in self._cleanup_running or \
                        sandbox_id in self._cleanup_failed:
                    raise _Destroyed(f"Conflict: sandbox {sandbox_id} was destroyed before the volume {what}",
                                     id=sandbox_id, when="before")
                if sandbox_id in self._starting:
                    raise exception.Conflict(reason=f"sandbox {sandbox_id} is starting")
                self._starting.add(sandbox_id)
                self._volume_running[sandbox_id] = volume_id
            failed: Optional[BaseException] = None
            try:
                yield
            except BaseException as e:  # noqa: BLE001 - raised again below, after the bookkeeping
                failed = e
            with self._cleanups_lock:
                self._starting.discard(sandbox_id)
                self._volume_running.pop(sandbox_id, None)
                requested = sandbox_id in self._destroy_requested
                self._destroy_requested.discard(sandbox_id)
                gone = sandbox_id in self._cleanup_after_start
                self._cleanup_after_start.discard(sandbox_id)
            if requested or gone:
                try:
                    self._cleanup(sandbox_id, f"destroyed during a volume {what}" if requested
                                  else f"owner process gone during a volume {what}")
                except Exception:  # noqa: BLE001 - recorded as failed: the next destroy or the report loop retries
                    LOG.exception("cleanup of %s after a volume %s failed", sandbox_id, what)
                if requested:
                    raise _Destroyed(f"Conflict: sandbox {sandbox_id} was destroyed during the volume {what}",
                                     id=sandbox_id, when="while") from failed
                if failed is None:
                    failed = exception.SandreduException(f"the owner process of sandbox {sandbox_id} went during the "
                                                         f"volume {what}")
            if failed is not None:
                raise failed
        finally:
            lock.release()

    def volume_attach(self, ctx, sandbox_id: str, volume_id: str, mount_path: str,
                      format: bool = True) -> dict[str, Any]:  # noqa: A002 - the API's field name
        """Call. A volume into a running sandbox (checked by the API as its owner): the first free slot of its VM,
        then as at create. A paused VM (paused by its owner) is refused before Cinder is asked; one paused for
        idleness is woken."""
        with self._volume_op(sandbox_id, "attach", volume_id):
            recs = self.volumes.records(sandbox_id)
            for r in recs:
                if r.get("volume_id") == volume_id:
                    raise exception.Conflict(reason=f"volume {volume_id} is attached to sandbox {sandbox_id} already")
                if r.get("mount_path") and mount_paths_meet(r["mount_path"], mount_path):
                    raise exception.Conflict(reason=f"sandbox {sandbox_id} has volume {r.get('volume_id')} at "
                                                    f"{r['mount_path']}, which {mount_path} is or is in or holds")
            have = self._shim(sandbox_id).call("volume_slots")
            if not have.get("can_attach", True):
                raise exception.Conflict(reason=f"sandbox {sandbox_id} is {have.get('state')}: resume it to attach "
                                                "or detach volumes")
            used = set(have.get("used") or []) | {r["slot"] for r in recs if isinstance(r.get("slot"), int)}
            free = [i for i in range(int(have.get("slots") or 0)) if i not in used]
            if not free:
                raise exception.Conflict(reason=f"sandbox {sandbox_id} has no free volume slot (its VM has "
                                                f"{int(have.get('slots') or 0)})")
            return self._attach_one(sandbox_id, {"id": volume_id, "mount_path": mount_path, "format": bool(format)},
                                    free[0])

    def resize(self, ctx, sandbox_id: str, vcpus: int, memory_mb: int) -> dict[str, Any]:
        """Call. A running sandbox to another size within its template's elastic range (docs/elastic.md), by its
        owner process; one at a time with the sandbox's volume attaches and detaches, and a destroy meanwhile waits
        for its end, as for those."""
        with self._volume_op(sandbox_id, "resize", None):
            return self._shim(sandbox_id).call("resize", vcpus=int(vcpus), memory_mb=int(memory_mb))

    def volume_detach(self, ctx, sandbox_id: str, volume_id: str, force: bool = False) -> dict[str, Any]:
        """Call. A volume out of a running sandbox: the guest syncs and unmounts it (in use: 409 with what holds
        it, unless force, which kills that first), the slot goes back to its placeholder, the host disconnects
        and Cinder deletes the attachment. Each step is skipped when done already, so a detach that failed half
        way is finished by the next one."""
        with self._volume_op(sandbox_id, "detach", volume_id):
            rec = next((r for r in self.volumes.records(sandbox_id) if r.get("volume_id") == volume_id), None)
            if rec is None:
                raise exception.NotFound(f"volume {volume_id} is not attached to sandbox {sandbox_id}")
            # cancel: an attach of it still waiting in the owner process (its call timed out) must never run after
            # the host let go (review of 3c40f7e)
            out = self._shim(sandbox_id).call("volume_detach", volume_id=volume_id, slot=rec.get("slot"),
                                              force=bool(force), cancel=rec.get("attachment_id"))
            self.volumes.release_one(sandbox_id, rec)
            return {**out, "volume_id": volume_id, "attachment_id": rec.get("attachment_id")}

    def volume_list(self, ctx, sandbox_id: str, volume_id: Optional[str] = None) -> dict[str, Any]:
        """Call. The sandbox's volumes as this host's records have them (the API asks after a failed attach or
        detach, to know what is still attached). `busy` when an attach or detach of `volume_id` runs now: its
        record may change yet (first review of 959dca9: read in the middle, an attach not recorded yet looked like
        none). Only that volume's: one of another volume running says nothing about this one (review of 3c40f7e:
        refusals of an untouched volume were taken for unknown outcomes)."""
        with self._cleanups_lock:
            running = self._volume_running.get(sandbox_id)
        return {"volumes": [self.volumes.public(r) for r in self.volumes.records(sandbox_id)],
                "busy": running is not None and (volume_id is None or running == volume_id)}

    def destroy(self, ctx, sandbox_id: str, reason: str = "api") -> dict[str, Any]:
        wait_s = self._destroy_wait_s()
        deadline = time.monotonic() + wait_s
        while True:
            # decided under one hold of the lock that _start takes too: a start that slipped in between two checks
            # was cleaned half way and then went on (third review of 2026-11-07)
            with self._cleanups_lock:
                if sandbox_id in self._starting:
                    # the start (or volume attach or detach) in progress cleans up when it ends: stopping a start
                    # half way left its VM to start after
                    self._destroy_requested.add(sandbox_id)
                    LOG.info("sandbox %s is starting or changing its volumes; destroying it when that ends (%s)",
                             sandbox_id, reason)
                    return {"destroyed": sandbox_id, "deferred": True}
                if self._nothing_left_locked(sandbox_id):
                    # destroyed by this agent already and nothing of it runs (ids are never reused). Another cleanup
                    # (an orphan report racing the delete, a reconcile of a delete in flight) would look the port up
                    # by device_id, where it could find the port on its way back to the pool (RUNLOG 2026-11-07 13:26)
                    LOG.debug("sandbox %s already destroyed here (%s)", sandbox_id, reason)
                    return {"destroyed": sandbox_id}
                mine, done = self._claim_cleanup_locked(sandbox_id)
            if mine:
                final = self._run_cleanup(sandbox_id, reason, done)    # raises when it fails: the caller sees it
                # with the final usage reading: the conductor writes it before it records the delete (migration 0014)
                return {"destroyed": sandbox_id, **({"usage": final} if final else {})}
            # another thread's cleanup runs: wait for it and look again, since it may fail (then this destroy runs
            # it itself). Returning at once said "destroyed" for a cleanup that then failed (sixth review)
            if not done.wait(max(0.0, deadline - time.monotonic())):
                raise exception.SandreduException(f"the cleanup of {sandbox_id} another thread runs has not ended "
                                                  f"in {wait_s:.0f} s")

    CLEANED_KEEP_S = 3600.0
    DESTROY_WAIT_S = 120.0
    CLEANUP_RETRY_S = 60.0

    def _destroy_wait_s(self) -> float:
        """How long a destroy waits for a cleanup another thread runs: less than its caller waits for the answer
        ([api] rpc_timeout, 60 s), since past that nobody reads it and the waiting threads fill the agent's RPC pool
        (seventh review: 120 s against 60)."""
        return min(self.DESTROY_WAIT_S, max(5.0, float(CONF.api.rpc_timeout) - 10.0))

    def _claim_cleanup_locked(self, sandbox_id: str) -> tuple[bool, threading.Event]:
        """With _cleanups_lock held: (True, event) when the caller is to run the cleanup, (False, event) when
        another one runs already (set when it ends)."""
        running = self._cleanup_running.get(sandbox_id)
        if running is not None:
            return False, running
        done = self._cleanup_running[sandbox_id] = threading.Event()
        return True, done

    def _cleanup(self, sandbox_id: str, reason: str = "cleanup", wait: bool = True) -> None:
        """One cleanup at a time per sandbox, and none after one that finished while nothing of the sandbox runs (a
        failed warm fill whose start had cleaned up a deferred destroy cleaned up again). `wait=False`: do not wait
        for a cleanup another thread runs (third review)."""
        with self._cleanups_lock:
            if sandbox_id in self._starting:
                # the report loop's, for an owner process gone during a start: the start runs it when it ends, and
                # fails. Run beside the start, it let go of the volumes attached so far while the start attached
                # more, which nothing let go of then (review of the volume commits)
                self._cleanup_after_start.add(sandbox_id)
                return
            if self._nothing_left_locked(sandbox_id):
                return
            mine, done = self._claim_cleanup_locked(sandbox_id)
        if mine:
            self._run_cleanup(sandbox_id, reason, done)
        elif wait:
            done.wait(120)

    def _run_cleanup(self, sandbox_id: str, reason: str, done: threading.Event) -> Optional[dict[str, Any]]:
        """The cleanup; returns the sandbox's final usage reading when its owner process gave one."""
        t0 = time.perf_counter()
        ok = False
        final: Optional[dict[str, Any]] = None
        try:
            owner_error: Optional[Exception] = None
            has_volumes = bool(self.volumes.records(sandbox_id))
            if has_volumes:
                # the guest syncs and unmounts while the VM still runs, so the data is on the volume (best effort:
                # an owner process that is gone has nothing to unmount)
                try:
                    self._shim(sandbox_id).call("volume_release_all")
                except Exception as e:  # noqa: BLE001
                    LOG.warning("sandbox %s: unmounting its volumes in the guest failed: %s", sandbox_id, e)
            try:
                final = self._final_usage(sandbox_id, self.shims.destroy(sandbox_id, reason=reason))
            except Exception as e:  # noqa: BLE001 - the network part still runs; this one is raised after it
                owner_error = e
            volume_error: Optional[Exception] = None
            if has_volumes:
                # the VM is gone: the host disconnects, Cinder deletes the attachments. A failure is raised after the
                # network part, like the owner process's, and the cleanup runs again (review of the volume commits:
                # raised here, it left the port, OVS port and namespace behind)
                try:
                    self.volumes.release(sandbox_id)
                except Exception as e:  # noqa: BLE001
                    volume_error = e
            t_shim = time.perf_counter()
            h = self.netinfo.get(sandbox_id)                # dropped only when done: a retry needs the port id
            if self.network is not None and self._in_move(sandbox_id):
                # moving to or from another host (decision D26): its port is the other host's to keep, so only the
                # namespace and OVS interface here go, without a word to Neutron
                self.network.unplug_local(sandbox_id, h.ovs_port if h else None)
            elif self.network is not None:
                self.network.cleanup(sandbox_id, h.port_id if h else None,
                                     recycle_network=h.network_id if h and h.recyclable else None,
                                     ovs_port=h.ovs_port if h else None, port=getattr(h, "port", None),
                                     **({"user_port": True} if getattr(h, "user_port", False) else {}))
            t_net = time.perf_counter()
            self.netinfo.pop(sandbox_id, None)
            if h is not None:
                self._ready_released(h)
            if owner_error is not None:
                raise owner_error
            if volume_error is not None:
                raise volume_error
            self.allocations.pop(sandbox_id, None)
            # a move's markers and record go with it: one left behind would keep a later sandbox of that id (one that
            # moves back here) from its port's cleanup and its restores (review of the moves, finding 5)
            for kind in (self.MOVE_OUT, self.MOVE_IN, self.MOVED_IN, self.MOVED_OUT):
                self._move_marker(sandbox_id, kind).unlink(missing_ok=True)
            with self._cleanups_lock:            # recorded as done only when done: a failed one is tried again
                self._cleanups[sandbox_id] = time.monotonic()
                self._cleanup_failed.pop(sandbox_id, None)
                # an attach or detach waiting for it finds the cleanup recorded and stops
                self._volume_locks.pop(sandbox_id, None)
            ok = True
        finally:
            with self._cleanups_lock:
                self._cleanup_running.pop(sandbox_id, None)
                if not ok:
                    now = time.monotonic()
                    first = self._cleanup_failed.get(sandbox_id, (now, now))[0]
                    self._cleanup_failed[sandbox_id] = (first, now)
            done.set()
        LOG.info("sandbox %s destroyed (%s) in %.1f ms: owner process and VM %.1f, network %.1f", sandbox_id,
                 reason, (t_net - t0) * 1000, (t_shim - t0) * 1000, (t_net - t_shim) * 1000)
        return final

    def _cleanup_in_background(self, sandbox_id: str, reason: str) -> None:
        """For the report loop: a cleanup may wait on Neutron (the port of an owner process from before an agent
        restart is looked up by device_id), and a report that waited with it made the host look down (sixth
        review). Four run at a time; a failed one is tried again by the report loop (_retry_failed_cleanups)."""
        with self._cleanups_lock:
            if sandbox_id in self._cleanup_running or sandbox_id in self._cleanup_queued:
                return
            self._cleanup_queued.add(sandbox_id)

        def run() -> None:
            with self._cleanups_lock:
                self._cleanup_queued.discard(sandbox_id)
            try:
                self._cleanup(sandbox_id, reason=reason, wait=False)
            except Exception:  # noqa: BLE001
                LOG.exception("cleanup of %s (%s) failed", sandbox_id, reason)
        try:
            self._cleanup_pool.submit(run)
        except RuntimeError:                            # stopping: the pool takes no more work
            with self._cleanups_lock:
                self._cleanup_queued.discard(sandbox_id)

    def _sweep_moves_in_background(self, sandbox_id: str) -> None:
        """For the report loop, which must not wait on Neutron: the sweep of the networks the VM's moves failed on
        (_sweep_moves) in the cleanup pool."""
        def run() -> None:
            try:
                self._sweep_moves(sandbox_id)
            except Exception as e:  # noqa: BLE001 - the records stay: the next due report tries again
                LOG.warning("sandbox %s: sweeping the networks its failed moves were onto failed: %s", sandbox_id, e)
        try:
            self._cleanup_pool.submit(run)
        except RuntimeError:                            # stopping: the pool takes no more work
            pass

    def _sweep_moves(self, sandbox_id: str) -> None:
        """The networks a move of the VM failed or was refused on, swept by its id again (NetworkManager.sweep_moves,
        security review of 5704c9e, Low 4): for a port Neutron committed after the sweep the move made, or one a VM
        deleted without a sweep left. A VM that lives on (given back to the warm set, then perhaps claimed or moved
        again) is held as a start meanwhile, so that no move makes a port there while the sweep runs, and the port it
        has now is kept; one that is starting or being cleaned up is left to the next due report; one cleaned up has
        neither."""
        with self._cleanups_lock:
            busy = (sandbox_id in self._starting or sandbox_id in self._cleanup_running
                    or sandbox_id in self._cleanup_queued)
            gone = sandbox_id in self._cleanups or sandbox_id in self._cleanup_failed
        if busy:
            return
        if gone or sandbox_id not in self.netinfo:
            self.network.sweep_moves(sandbox_id)
            return

        def sweep() -> dict[str, Any]:
            h = self.netinfo.get(sandbox_id)
            return {"swept": self.network.sweep_moves(sandbox_id, keep=h.port_id if h else None)}
        self._as_start(sandbox_id, "sweep", sweep)

    def _retry_failed_cleanups(self) -> None:
        """Cleanups that raised, again once a minute for an hour after the first failure: the vmm did not answer when
        a dead owner process's VMMs were to be stopped, or Neutron when the port of a sandbox from before an agent
        restart was to be found or deleted (failed deletes of known ports are the network's own retries,
        NetworkManager.retry_failed_deletes). The vmm reports an exit once, and a gone owner process is no longer
        listed, so nothing else tried them again (seventh and eighth reviews)."""
        now = time.monotonic()
        with self._cleanups_lock:
            due = [s for s, (first, last) in self._cleanup_failed.items()
                   if now - last >= self.CLEANUP_RETRY_S and now - first < self.CLEANED_KEEP_S
                   and s not in self._cleanup_running and s not in self._starting]
        for sid in due:
            LOG.info("trying the failed cleanup of %s again", sid)
            self._cleanup_in_background(sid, "a failed cleanup tried again")

    def _cleaning_up(self, sandbox_id: str) -> bool:
        with self._cleanups_lock:
            return sandbox_id in self._cleanup_running

    def _cleaned_already(self, sandbox_id: str) -> bool:
        """True when this agent has cleaned up the sandbox within CLEANED_KEEP_S, or is cleaning it up now."""
        with self._cleanups_lock:
            return sandbox_id in self._cleanups or sandbox_id in self._cleanup_running

    def _nothing_left(self, sandbox_id: str) -> bool:
        """Cleaned up here (a cleanup that ended without error), not starting, no owner process of it known to this
        agent, and no directory of it on the host."""
        with self._cleanups_lock:
            return self._nothing_left_locked(sandbox_id)

    def _nothing_left_locked(self, sandbox_id: str) -> bool:
        if sandbox_id in self._starting or sandbox_id in self._cleanup_running:
            return False                                 # a cleanup that runs may still fail (sixth review)
        if sandbox_id not in self._cleanups:
            return False
        if sandbox_id in self.shims.clients:             # a dict lookup: no lock of the supervisor's is taken
            return False
        try:
            st = self.shims.workdir(sandbox_id).stat()   # one stat, no lock of the supervisor's
        except OSError:
            return True                                  # gone, as every cleanup leaves it (038ba87)
        # a directory that exists again was made after the cleanup: by an owner process that started after the agent
        # gave up waiting for it, with a VM every destroy then left running for an hour (issue #18). Unless it is the
        # one the cleanup could not remove, unchanged (ShimSupervisor.stuck): that one was cleaned again at every
        # report (review of the fix)
        return self.shims.stuck.get(sandbox_id) == (st.st_ino, st.st_ctime_ns)

    def _prune_cleanups(self) -> None:
        """Forget cleanups older than CLEANED_KEEP_S (every report, whatever launches the owner processes)."""
        now = time.monotonic()
        with self._cleanups_lock:
            for sid in [s for s, t in self._cleanups.items() if now - t > self.CLEANED_KEEP_S]:
                del self._cleanups[sid]
                self.shims.stuck.pop(sid, None)
            for sid in [s for s, (first, _last) in self._cleanup_failed.items() if now - first > self.CLEANED_KEEP_S]:
                del self._cleanup_failed[sid]

    def prune_templates(self, ctx, active_ids: list[str], active_images: Optional[list[str]] = None) -> dict[str, int]:
        """Conductor -> agent (cast): drop local files of deleted templates and stale snapshots."""
        in_use = set()
        for cfgfile in self.shims.dir.glob("*.shim.json"):
            try:
                cfg = json.loads(cfgfile.read_text())
            except (OSError, ValueError):
                continue
            if (self.shims.dir / cfg.get("sandbox_id", "")).is_dir():
                in_use.add(str(cfg.get("snapshot_dir")))
        removed = self.templates.prune(set(active_ids), in_use, set(self.fingerprints().values()),
                                       min_age_s=CONF.agent.template_gc_min_age_s,
                                       active_images=set(active_images) if active_images is not None else None,
                                       unused_s=CONF.agent.snapshot_unused_hours * 3600 or None)
        if any(removed.values()):
            LOG.info("pruned local template files: %s", removed)
        return removed

    # -- RPC: api -> agent (hot path) -----------------------------------------------------------------------
    def _shim(self, sandbox_id: str):
        return self.shims.client(sandbox_id)

    def claim(self, ctx, sandbox_id: str, owner: dict[str, Any], env: Optional[dict[str, str]] = None,
              request_id: Optional[str] = None, rules: Optional[list] = None,
              idle_pause_s: Optional[int] = None, disk_gb: Optional[int] = None,
              net: Optional[dict[str, Any]] = None, net_rate_mbit: Optional[int] = None,
              preplugged: Optional[dict[str, Any]] = None, direct: Optional[dict[str, Any]] = None,
              first_exec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """`direct`: the API asks for the sandbox's direct command endpoint (docs/direct.md), with its own exec limits
        (`max_output_bytes`, `default_timeout_ms`, `max_timeout_ms`): only for a caller that may run commands, on a
        network that is the project's own. The agent makes the token, for a VM whose namespace has the port's rule.

        `net`: the VM was moved onto a network of its owner's by attach_network before this claim
        (docs/warm-networks.md, section 5a): {"network_id", "cidr" (its port's subnet, which the deny list spares),
        "mtu" (only when it differs from the sandbox network's)}, for the owner process (Shim.claim).

        `preplugged`: the API claimed a warm VM already on a network of its owner's ([seam] warm_on_networks,
        docs/warm-networks.md section 11): {"network_id", "groups" (the security group ids the create named, or None
        for none)}. Checked here against the VM's network handle before its owner process hears of the claim
        (_hand_over), so a VM on a project's network goes only to that project, on that network, with those groups.

        `net_rate_mbit`: the owner's bandwidth cap (docs/net-rate.md), set on the VM before it resumes. A claim whose
        answer does not say the VM has it fails (an owner process from before caps ignores it): the API then deletes
        the VM."""
        t0 = time.perf_counter()
        rate = base.net_rate_mbit(net_rate_mbit)
        self._hand_over(sandbox_id, owner, net, preplugged)
        direct = self._direct_for(sandbox_id, direct)
        # the first command inside the owner process's claim (redu's speed plan of 4 Dec 2026, S3 M2): one call to it
        # fewer. It holds one of the sandbox's exec counts ([agent] max_execs_per_sandbox) around that call, as this
        # agent's exec holds one around its own; with none free now, it runs after the claim as before (and answers
        # busy there). The project's exec slot is the API's, taken before this call (security review of 4 Dec 2026,
        # finding F1)
        inside, counted = None, False
        if first_exec is not None:
            counted = self._exec_count_take(sandbox_id)
            if counted:
                inside = {k: first_exec.get(k) for k in ("argv", "env", "cwd", "stdin_b64", "timeout_ms")}
        with self._cleanups_lock:
            # refused during a maintenance, or waited for by a save that begins while it runs: a claim the save did not
            # see would run on unsaved (review of 1fdd3a0, finding 5)
            try:
                self._not_in_maintenance()
            except BaseException:
                if counted:
                    self._exec_count_give(sandbox_id)
                raise
            self._claiming.add(sandbox_id)
        t_call = time.perf_counter()
        try:
            claimed = self._shim(sandbox_id).call("claim", owner=owner, env=env, request_id=request_id, rules=rules,
                                                  idle_pause_s=idle_pause_s, disk_gb=disk_gb,
                                                  **({"net": net} if net else {}),
                                                  **({"net_rate_mbit": rate} if rate is not None else {}),
                                                  **({"direct": direct} if direct else {}),
                                                  **({"first_exec": inside} if inside is not None else {}))
        finally:
            with self._cleanups_lock:
                self._claiming.discard(sandbox_id)
            if counted:
                self._exec_count_give(sandbox_id)
        t_back = time.perf_counter()
        if rate is not None and (not isinstance(claimed, dict) or claimed.get("net_rate_mbit") != rate):
            got = claimed.get("net_rate_mbit", "no cap support") if isinstance(claimed, dict) else None
            raise exception.SandreduException(
                f"the owner process of sandbox {sandbox_id} did not set its bandwidth cap of {rate} Mbit/s (it "
                f"reports {got!r}): this host's sandredu_vmm is older than net_rate_mbit")
        if net and "mtu" in net and not (isinstance(claimed, dict) and "net" in claimed):
            # an owner process from before moves ignores `net` (its dispatch reads named keys); attach_network moves
            # only a VM whose owner process says it takes it, so this is one that changed since
            LOG.warning("sandbox %s: its owner process did not write the MTU %s of network %s into the guest (an "
                        "owner process older than moves at the claim); the MSS clamp still covers TCP", sandbox_id,
                        net.get("mtu"), net.get("network_id"))
        # once this call's answer is written when it came through the data path (redu's speed plan of 4 Dec 2026, S3
        # M4): the address's announcement (still well before a peer's first packet, which comes through the API and
        # redu after the answer) and the next create's ready port are not this create's to wait for
        from sandredu.agent.datapath import after_answer
        after_answer(lambda: self._announce_claimed(sandbox_id))
        after_answer(lambda: self._ready_after(sandbox_id))
        out = self._direct_answer(sandbox_id, claimed, direct)
        timings = out.get("timings") if isinstance(out, dict) else None
        if isinstance(timings, dict):
            # this agent's own steps around the owner process's call, and that call as seen from here (3 Dec 2026:
            # about 3 to 4 ms of a claim were in no timer; the API logs these in the create's timings)
            timings["agent_before_owner_ms"] = round((t_call - t0) * 1000, 3)
            timings["agent_owner_call_ms"] = round((t_back - t_call) * 1000, 3)
            timings["agent_after_owner_ms"] = round((time.perf_counter() - t_back) * 1000, 3)
        if first_exec is not None and isinstance(out, dict) and not (inside is not None and "exec" in out):
            # the create's first command (common/firstexec.py), now that the VM is the owner's, when the owner process
            # did not run it in its claim (one from before this release ignores first_exec; or no exec count was
            # free): as this agent's exec runs one, its result or its error in the claim's answer
            t_x = time.perf_counter()
            out = {**out, "exec": self._first_exec(ctx, sandbox_id, first_exec, request_id)}
            if isinstance(timings, dict):
                timings["first_exec_ms"] = round((time.perf_counter() - t_x) * 1000, 3)
        return out

    def _first_exec(self, ctx, sandbox_id: str, req: dict[str, Any], request_id: Optional[str]) -> dict[str, Any]:
        """A create's first command, run right after its claim (common/firstexec.py): this agent's exec, with its limits.
        Never raises: the claim has handed the VM over, and a command that could not run is the answer's to say."""
        from sandredu.common import firstexec

        try:
            return self.exec(ctx, sandbox_id, argv=list(req["argv"]), env=req.get("env"), cwd=req.get("cwd"),
                             stdin_b64=req.get("stdin_b64"), timeout_ms=req.get("timeout_ms"), request_id=request_id)
        except Exception as e:  # noqa: BLE001
            LOG.info("sandbox %s: its first command did not run (%s)", sandbox_id, type(e).__name__)
            return firstexec.error(e)

    def _announce_claimed(self, sandbox_id: str) -> None:
        """A claimed VM on a network of its owner's says its address again (network.announce, in a thread of its own):
        peers that learned another MAC for that address since its namespace was made send to the right one at once."""
        h = self.netinfo.get(sandbox_id)
        if h is None or not getattr(h, "ovs_port", None) or not getattr(h, "ip", None) or not getattr(h, "mac", None):
            return
        if getattr(h, "network_id", None) in (None, CONF.neutron.sandbox_network_id or None):
            return
        try:
            from sandredu.agent.network import announce
            announce(h.netns, h.ovs_port, h.ip, h.mac)
        except Exception:  # noqa: BLE001 - an announcement is never a claim's failure
            LOG.debug("sandbox %s: its address was not announced", sandbox_id, exc_info=True)

    def _direct_for(self, sandbox_id: str, asked: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """[agent] direct_port (docs/direct.md): what the owner process needs for the sandbox's direct command
        endpoint, a new token among it, when the API asked for one (`asked`: its exec limits) and the VM's namespace
        was made with that port's rule (its network handle says so: never on the cloud's sandbox network, never a
        namespace made before the setting). None otherwise."""
        port = self._direct_port()
        h = self.netinfo.get(sandbox_id)
        if not isinstance(asked, dict) or not port or h is None or getattr(h, "direct_port", 0) != port \
                or not getattr(h, "ip", None):
            return None
        if getattr(h, "network_id", None) in (None, CONF.neutron.sandbox_network_id or None):
            return None
        limit = lambda k, d: int(asked.get(k) or d)  # noqa: E731 - the API's own limits, as its exec has them
        # the token's operations besides exec (docs/direct-pause-resume.md, section 6): pause and resume as the API
        # asked, known names only; the owner process keeps and confirms them
        ops = [o for o in ("pause", "resume") if o in asked["ops"]] if isinstance(asked.get("ops"), list) else []
        return {"port": port, "token": secrets.token_urlsafe(32), "address": h.ip,
                "max_output_bytes": limit("max_output_bytes", CONF.api.max_output_bytes),
                "default_timeout_ms": limit("default_timeout_ms", CONF.api.default_exec_timeout_ms),
                "max_timeout_ms": limit("max_timeout_ms", CONF.api.max_exec_timeout_ms),
                **({"ops": ops} if ops else {})}

    def _direct_bind_kw(self, sandbox_id: str, warm: bool, network: bool) -> dict[str, Any]:
        """A warm VM's owner process binds its direct endpoint's socket ahead, not listening (direct.Prebound; redu's
        speed plan of 4 Dec 2026, S3 M1): {"direct_bind": {"port", "address"}} for a warm VM whose namespace has the
        port's rule on a network of an owner's, as _direct_for requires of a claim's VM; {} otherwise (cold creates,
        the cloud's sandbox network, a namespace made before the setting, the setting off). Nothing listens until a
        claim that asks for the endpoint, which still brings its own token and limits (_direct_for)."""
        if not (warm and network):
            return {}
        port = self._direct_port()
        h = self.netinfo.get(sandbox_id)
        if not port or h is None or getattr(h, "direct_port", 0) != port or not getattr(h, "ip", None):
            return {}
        if getattr(h, "network_id", None) in (None, CONF.neutron.sandbox_network_id or None):
            return {}
        return {"direct_bind": {"port": port, "address": h.ip}}

    @staticmethod
    def _direct_port() -> int:
        """[agent] direct_port, or 0 when it is unset or would take the egress proxy's port."""
        port = int(CONF.agent.direct_port or 0)
        return 0 if port == CONF.agent.egress_port else port

    def _direct_sweep(self) -> int:
        """At the agent's start: every running owner process whose endpoint's port is not the setting's (off, or
        changed) stops it now, its connections with it (docs/direct.md, "Switching it off"). Returns how many."""
        want, stopped = self._direct_port(), 0
        for sid in sorted(set(self.shims.live())):
            try:
                st = self._shim(sid).call("status") or {}
                have = int(st.get("direct_port") or 0)
                if have and have != want:
                    if (self._shim(sid).call("direct_stop", reason="setting") or {}).get("stopped"):
                        stopped += 1
            except Exception:  # noqa: BLE001 - one owner process that does not answer stops no other
                continue
        if stopped:
            LOG.info("stopped %d direct command endpoints the setting no longer names", stopped)
        return stopped

    def _direct_answer(self, sandbox_id: str, claimed: Any, direct: Optional[dict[str, Any]]) -> Any:
        """The claim's answer with `direct` as the API hands it on ({"address", "token"}, docs/direct.md), only when
        the owner process says it started the endpoint on that port (one from before this release ignores `direct`
        and says nothing); without it otherwise. Never logged."""
        if not isinstance(claimed, dict):
            return claimed
        got = claimed.get("direct")
        out = {k: v for k, v in claimed.items() if k != "direct"}
        h = self.netinfo.get(sandbox_id)
        if direct and isinstance(got, dict) and got.get("port") == direct["port"] and getattr(h, "ip", None):
            # its operations: exec, and those of pause and resume asked for that the owner process confirmed (one
            # from before them confirms none: an exec-only token; docs/direct-pause-resume.md, 6.4)
            confirmed = got.get("ops") if isinstance(got.get("ops"), list) else []
            asked = direct.get("ops") or []
            out["direct"] = {"address": f"{h.ip}:{direct['port']}", "token": direct["token"],
                             "ops": ["exec"] + [o for o in ("pause", "resume") if o in asked and o in confirmed]}
        return out

    # -- direct pause and resume: the lease channel's host hop and the revoke (docs/direct-pause-resume.md, 7.1 to 7.6) --
    LEASE_OWNERS_AT_ONCE = 8       # owner processes called at once (S3)
    LEASE_OWNER_S = 1.0            # one owner process's call at most: then its items answer unreachable

    def _lease_pool(self):
        import concurrent.futures

        pool = getattr(self, "_lease_threads", None)
        if pool is None:
            pool = self._lease_threads = concurrent.futures.ThreadPoolExecutor(
                max_workers=self.LEASE_OWNERS_AT_ONCE, thread_name_prefix="direct-lease")
        return pool

    def direct_leases(self, ctx, epoch: Any = None, sent_at_ms: Any = None, items: Any = None) -> dict[str, Any]:
        """Call (data path or RPC), from the API: the front service's lease items for sandboxes of this host (7.1, step
        3). The message is checked again here: its shape (directlease; an item this agent does not understand is
        `invalid` and never sent on) and the clock window by this host's clock (else every item `stale`, nothing sent
        on). Then one `direct_lease` call per owner process with all of its items in the order sent, over the kept
        connections, at most LEASE_OWNERS_AT_ONCE at once, each bounded at LEASE_OWNER_S. Answers each item in the
        order sent: the owner process's answer (7.8), or `gone` (no live owner process of it here), `unreachable` (no
        answer in time), `unsupported` (an owner process from before this release)."""
        from sandredu.common import directlease

        items = items if isinstance(items, list) else []
        results: list[Optional[dict[str, Any]]] = [None] * len(items)

        def mark(i: int, result: str) -> None:
            it = items[i] if isinstance(items[i], dict) else {}
            results[i] = {"sandbox_id": it.get("sandbox_id"), "seq": it.get("seq"), "result": result}

        if directlease.message_error({"epoch": epoch, "sent_at_ms": sent_at_ms, "items": items}) is not None:
            for i in range(len(items)):
                mark(i, "invalid")
            return {"items": results}
        if not directlease.clock_ok(sent_at_ms, _wall_ms()):
            for i in range(len(items)):
                mark(i, "stale")
            return {"items": results}
        groups: dict[str, list[int]] = {}
        for i, it in enumerate(items):
            if directlease.item_error(it) is not None:
                mark(i, "invalid")
            else:
                groups.setdefault(it["sandbox_id"], []).append(i)

        def one(sid: str, idx: list[int]) -> None:
            try:
                owner = self._shim(sid)
            except ShimError:                       # none here, or saved for a maintenance (it comes back without one)
                for i in idx:
                    mark(i, "gone")
                return
            try:
                got = owner.call("direct_lease", bound_s=self.LEASE_OWNER_S, epoch=epoch, sent_at_ms=sent_at_ms,
                                 items=[items[i] for i in idx])
                answers = got.get("items") if isinstance(got, dict) else None
                if not isinstance(answers, list) or len(answers) != len(idx):
                    raise ValueError("the owner process's answer does not match its items")
            except Exception as e:  # noqa: BLE001 - each owner process's answer is its items' own
                if _unknown_op(e, "direct_lease"):
                    result = "unsupported"
                elif isinstance(e, (ConnectionRefusedError, FileNotFoundError)) or \
                        (isinstance(e, ShimError) and e.code in ("gone", "saved")):
                    result = "gone"
                else:
                    result = "unreachable"
                for i in idx:
                    mark(i, result)
                return
            for i, a in zip(idx, answers):
                results[i] = a if isinstance(a, dict) else {"sandbox_id": sid, "seq": items[i].get("seq"),
                                                            "result": "unreachable"}

        pool = self._lease_pool()
        for f in [pool.submit(one, sid, idx) for sid, idx in groups.items()]:
            f.result()
        return {"items": results}

    def _direct_revoke(self, sandbox_id: str, reason: str) -> dict[str, Any]:
        """The action direct_revoke (7.6): the owner process's revoke, answered at once (its flag, then its endpoint
        stopped); an owner process from before this release (a sandbox with no end keeps its owner process across
        releases) does not know it, so its direct_stop stops the endpoint after waiting for that process's own lock. A
        sandbox with no owner process here, or saved for a maintenance (restored, it has no endpoint), has no token to
        revoke: answered so."""
        try:
            owner = self._shim(sandbox_id)
        except ShimError as e:
            if e.code in ("gone", "saved"):
                return {"revoked": True, "stopped": False, e.code: True}
            raise
        try:
            return owner.call("direct_revoke", reason=reason)
        except (ConnectionRefusedError, FileNotFoundError):
            return {"revoked": True, "stopped": False, "gone": True}
        except Exception as e:  # noqa: BLE001
            if not _unknown_op(e, "direct_revoke"):
                raise
        r = owner.call("direct_stop", reason="revoked") or {}
        LOG.info("sandbox %s: its owner process is from before revocation; its direct endpoint stopped instead",
                 sandbox_id)
        return {"revoked": True, "stopped": bool(r.get("stopped")), "owner": "before"}

    def _hand_over(self, sandbox_id: str, owner: dict[str, Any], net: Optional[dict[str, Any]],
                   preplugged: Optional[dict[str, Any]]) -> None:
        """Whether this claim may have this VM, from its network handle alone (no call to Neutron or to its owner
        process; docs/warm-networks.md section 11): a VM on a project's network (its handle names the project) goes
        only to a claim of that project, and only to one that asked for it as such (`preplugged`, with that network
        and those groups) or moved it there (`net`, after attach_network); a claim that asked for a VM on a project's
        network gets no other. Refused with Conflict before anything is changed: the API then deletes the VM and the
        create takes the cold path. An API from before these VMs claims only with neither, so it never gets one."""
        from sandredu.agent.network import sorted_groups

        h = self.netinfo.get(sandbox_id)
        project = getattr(h, "project_id", None)
        if h is None and self._marked_preplugged(sandbox_id):
            # built on a project's network before this agent's last start: nothing here can check it any more
            raise exception.Conflict(reason="this warm VM cannot be handed to this claim",
                                     details=f"sandbox {sandbox_id}: it was built on a network of a project and this "
                                             "agent no longer holds its network handle")
        if not project and preplugged is None:
            return
        why = ""
        if project and owner.get("project_id") != project:
            why = "it is on a network of another project"
        elif preplugged is not None and not project:
            why = "it is not on a network of a project"
        elif preplugged is not None and (getattr(h, "network_id", None) != preplugged.get("network_id")
                                         or getattr(h, "groups_asked", None)
                                         != sorted_groups(preplugged.get("groups"))):
            why = "its network or its security groups are not the ones the create asked for"
        elif preplugged is None and not net:
            why = "it is on a network of a project, and the claim did not ask for a VM there"
        if why:
            # fixed words first; the sandbox and why only in details, for the log (as _move's refusals)
            raise exception.Conflict(reason="this warm VM cannot be handed to this claim",
                                     details=f"sandbox {sandbox_id}: {why}")

    # beside a warm VM built on a project's network ([seam] warm_on_networks): {"project_id", "network_id"}
    PREPLUGGED_MARK = "preplugged.json"

    def _marked_preplugged(self, sandbox_id: str) -> bool:
        """Whether the VM was built on a project's network (the mark _start_vm leaves in its work directory). An agent
        without an owner process supervisor has no warm VMs to mark."""
        shims = getattr(self, "shims", None)
        return shims is not None and (shims.workdir(sandbox_id) / self.PREPLUGGED_MARK).exists()

    def _runs_on(self, project_id: str, network_id: str) -> bool:
        """Whether a sandbox of `project_id` has its port on `network_id` here: one this agent holds a network handle
        for, whether it runs, is paused or is suspended (a suspended sandbox keeps its namespace, port and owner
        process; only its VM ends), or is being started there. Ready ports live only while one does ([agent]
        ready_ports, docs/warm-networks.md section 9), so a ready port keeps its network from being deleted no longer
        than that sandbox's own port does."""
        return any(getattr(h, "project_id", None) == project_id and getattr(h, "network_id", None) == network_id
                   for h in list(self.netinfo.values()))

    def _ready_after(self, sandbox_id: str) -> None:
        """A create was answered here: when its port is on a network of the owner's, a port is kept ready for the
        next create there, made in the background ([agent] ready_ports; NetworkManager.ready_after decides, and does
        nothing with the option off)."""
        offer = getattr(self.network, "ready_after", None)
        h = self.netinfo.get(sandbox_id)
        if offer is None or h is None:
            return
        try:
            offer(h, self._runs_on)
        except Exception:  # noqa: BLE001 - the create is answered; only the next one goes without a ready port
            LOG.exception("sandbox %s: keeping a port ready after its create failed", sandbox_id)

    def _ready_released(self, h: Any) -> None:
        """A sandbox's handle went at its cleanup: the ready port of its project and network goes when no sandbox of
        that project is left on that network here ([agent] ready_ports, NetworkManager.ready_released)."""
        release = getattr(self.network, "ready_released", None)
        if release is None:
            return
        try:
            release(h, self._runs_on)
        except Exception:  # noqa: BLE001 - the next agent start deletes a ready port left behind
            LOG.exception("letting the ready port of project %s on network %s go failed",
                          getattr(h, "project_id", None), getattr(h, "network_id", None))

    def _can_attach(self) -> bool:
        """Whether this host moves warm VMs onto networks of their owners before their claims: networking on and a
        sandbox network, so that warm VMs have a namespace to move. Reported in the capacity; the API sends such moves
        only to hosts that report it."""
        return bool(CONF.agent.network_enabled and self.network is not None and CONF.neutron.sandbox_network_id)

    def attach_network(self, ctx, sandbox_id: str, network: dict[str, Any]) -> dict[str, Any]:
        """Call ([api] warm_network_attach, docs/warm-networks.md sections 5 and 5a): move a claimed warm VM's
        namespace onto a port of its owner's network, apart from its claim and under the API's own bound ([api]
        warm_network_attach_timeout_s), so that Neutron's port create and OVN's install never count against the
        claim's [api] warm_claim_timeout_s. `network`: {"network_id", "project_id" (the owner's), "request" (the
        groups' ids or the owner's own port, checked by the API as the owner)}. Returns the new port's network, id,
        address, subnet and MTU, whether the MTU changed, and the move's timings; the claim then carries `net` built
        from them.

        Marked as a start is: a destroy meanwhile (a delete, the report loop's cleanup) waits for its end and then runs,
        so it never reads the network handle in the middle of a switch (_start and _volume_op do the same). The VM goes
        back to the warm set only on AttachRefused, which NetworkManager.attach raises only with nothing on the host
        changed; a destroy that came meanwhile is carried out, and then the error is another one, so the API deletes
        the VM instead. A VM without a network handle, or whose owner process does not take `net` at its claim, is
        refused with Conflict (deleted, not given back: the next such create would take it again)."""
        return self._as_start(sandbox_id, "move", lambda: self._move(sandbox_id, network))

    def _as_start(self, sid: str, what: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Run `fn` with the sandbox marked as starting, then carry out a destroy or a cleanup that came meanwhile."""
        with self._cleanups_lock:
            if sid in self._cleanups or sid in self._cleanup_running or sid in self._cleanup_failed:
                raise _Destroyed(id=sid, when="before")
            if sid in self._starting:
                raise exception.Conflict(reason=f"sandbox {sid} is starting")
            self._starting.add(sid)
        out: dict[str, Any] = {}
        failed: Optional[BaseException] = None
        try:
            out = fn()
        except BaseException as e:  # noqa: BLE001 - raised again below, after the bookkeeping
            failed = e
        with self._cleanups_lock:
            self._starting.discard(sid)
            requested = sid in self._destroy_requested
            self._destroy_requested.discard(sid)
            gone = sid in self._cleanup_after_start
            self._cleanup_after_start.discard(sid)
        if requested or gone:
            try:
                self._cleanup(sid, f"destroyed during its {what}" if requested
                              else f"owner process gone during its {what}")
            except Exception:  # noqa: BLE001 - recorded as failed: the next destroy or the report loop retries
                LOG.exception("cleanup of %s after its %s failed", sid, what)
            if requested:
                raise _Destroyed(f"Conflict: sandbox {sid} was destroyed during its {what}", id=sid,
                                 when="while") from failed
            if failed is None or isinstance(failed, exception.AttachRefused):
                # its VM is gone now: never given back to the warm set
                failed = exception.SandreduException(f"the owner process of sandbox {sid} went during its {what}")
        if failed is not None:
            raise failed
        return out

    def _move(self, sid: str, network: dict[str, Any]) -> dict[str, Any]:
        old = self.netinfo.get(sid)
        again_ms = None
        if old is None and self.network is not None:
            t_again = time.perf_counter()
            old = self._handle_again(sid)
            again_ms = round((time.perf_counter() - t_again) * 1000, 3)
        if old is None or self.network is None:
            # A warm VM filled before this agent's last start (its handle was in memory only) that could not be
            # confirmed as a sandbox network one (_handle_again). Not AttachRefused: given back, it would be taken by
            # the next such create again; deleted, it is replaced by one that has it
            raise exception.Conflict(reason=f"warm VM {sid} has no network handle on this host to move")
        if getattr(old, "project_id", None):
            # already on a project's network ([seam] warm_on_networks), where that project's machines may have reached
            # it: only a claim of that project takes it, never a move onto another network (security review of 2 Dec
            # 2026, finding 2). Its first line names no sandbox, as below
            raise exception.Conflict(reason="only a warm VM on the sandbox network is moved",
                                     details=f"sandbox {sid} is on network {old.network_id} of project "
                                             f"{old.project_id}")
        st = self._shim(sid).call("status") or {}
        if st.get("state") != "warm" or st.get("owner"):
            # one owner, once, held here too and not only by the API's compare-and-set: the owner process takes a
            # claim in state running as well (a cold start's), so a VM it holds as anything but a warm VM without an
            # owner is never moved (security review of 5704c9e). Its first line names no sandbox: on a create on the
            # owner's own port it is the answer, and this VM may be another claim's, so its id and state go in details,
            # for the log only (security review of 16150ef)
            raise exception.Conflict(reason="only a warm VM without an owner is moved",
                                     details=f"sandbox {sid} is {st.get('state') or 'in an unknown state'}"
                                             f"{', with an owner' if st.get('owner') else ''}")
        if not st.get("net_at_move"):
            # its owner process would neither take the deny list's exception for the new subnet at the move nor `net`
            # at the claim, and keep the exception on the sandbox network's subnet (security review of
            # 5e125f5..5c7f3c8, finding 1)
            raise exception.Conflict(reason=f"the owner process of warm VM {sid} is from before moves onto other "
                                            "networks")
        new = self.network.attach(sid, old, network["network_id"], network.get("project_id") or None,
                                  network.get("request"))
        self.netinfo[sid] = new         # a cleanup from here on frees the new port; attach let the old one go
        try:
            # the deny list's exception follows the port now, not at the claim: should the API stop before it, or the
            # claim fail and the delete not reach this agent, the VM would wait on the owner's network with the
            # sandbox network's exception until the reconciler (security review of 5704c9e, Low 2)
            self._shim(sid).call("set_egress_own", cidrs=[new.cidr] if new.cidr else [])
        except Exception as e:  # noqa: BLE001 - as MoveFailed: the API deletes the VM, its cleanup frees the port
            raise exception.MoveFailed(
                reason="its egress could not be set up for the network",
                details=f"sandbox {sid}: its owner process did not take the subnet of its new port: "
                        f"{type(e).__name__}: {e}") from e
        if again_ms is not None:
            new.timings = {**(new.timings or {}), "handle_again_ms": again_ms}
        return {"network_id": new.network_id, "port_id": new.port_id, "ip_address": new.ip, "cidr": new.cidr,
                "mtu": new.mtu, "mtu_changed": new.mtu != old.mtu, "timings": new.timings}

    def _handle_again(self, sid: str) -> Any:
        """A warm VM's network handle made again (NetworkManager.handle_again), for a VM filled before this agent's
        last start, so that its move need not refuse it and send the create cold (redu's speed plan of 4 Dec 2026,
        S6): only for one on the cloud's sandbox network, as Neutron confirms. A VM built on a project's network (its
        preplugged mark) keeps the refusal: nothing here can check what it was built for (security review of 2 Dec
        2026, finding 2). Kept as the VM's handle once made. None when it cannot be made."""
        if self._marked_preplugged(sid):
            return None
        try:
            h = self.network.handle_again(sid)
        except Exception:  # noqa: BLE001 - OVS or Neutron did not answer: refused as before
            LOG.warning("sandbox %s: its network handle could not be made again", sid, exc_info=True)
            return None
        if h is not None:
            self.netinfo[sid] = h
            LOG.info("sandbox %s: its network handle was made again from port %s on the sandbox network", sid,
                     h.port_id)
        return h

    def exec(self, ctx, sandbox_id: str, argv: list[str], env=None, cwd=None, stdin_b64=None, timeout_ms=None,
             request_id=None) -> dict[str, Any]:
        # Over RPC each exec holds a thread of the agent's pool until it ends, and every sandbox on this host shares
        # that pool: one sandbox's long commands could stall claims and destroys for all (security review, finding
        # 6). At most [agent] max_execs_per_sandbox at once per sandbox.
        limit = CONF.agent.max_execs_per_sandbox
        if not self._exec_count_take(sandbox_id):
            raise exception.TooManyRequests(
                reason=f"{self._execs.get(sandbox_id, 0)} execs are running in sandbox {sandbox_id} ([agent] "
                       f"max_execs_per_sandbox = {limit})")
        try:
            return self._shim(sandbox_id).call("exec", argv=argv, env=env, cwd=cwd, stdin_b64=stdin_b64,
                                               timeout_ms=timeout_ms, request_id=request_id)
        finally:
            self._exec_count_give(sandbox_id)

    def _exec_count_take(self, sandbox_id: str) -> bool:
        """One of the sandbox's [agent] max_execs_per_sandbox counts, when one is free now."""
        limit = CONF.agent.max_execs_per_sandbox
        with self._execs_lock:
            n = self._execs.get(sandbox_id, 0)
            if limit and n >= limit:
                return False
            self._execs[sandbox_id] = n + 1
            return True

    def _exec_count_give(self, sandbox_id: str) -> None:
        with self._execs_lock:
            left = self._execs.get(sandbox_id, 1) - 1
            if left > 0:
                self._execs[sandbox_id] = left
            else:
                self._execs.pop(sandbox_id, None)

    STREAM_KINDS = ("terminal", "ssh")

    def stream_open(self, ctx, kind: str, sandbox_id: str, nonce: str, expires: int, **args: Any) -> tuple[Any, Any]:
        """A stream for the data path to carry (docs/terminal.md): the owner process's connection with the stream
        running in it, and its answer. Refused for a token nonce this agent saw before (a token opens one session),
        over [agent] max_streams, and as the owner process refuses it. The caller calls stream_closed() once it ends."""
        if kind not in self.STREAM_KINDS:
            raise exception.Invalid(reason=f"unknown stream kind {kind!r}")
        if not isinstance(nonce, str) or len(nonce) != 32 or not isinstance(expires, int):
            raise exception.Invalid(reason="a stream needs its token's nonce and expiry")
        if expires < time.time() - CONF.data_path.max_skew_s:
            raise exception.Forbidden(reason="the session's token has expired")
        project = str(getattr(ctx, "project_id", None) or "")
        if not self._stream_nonces.use(nonce, expires, group=project):
            raise exception.Forbidden(reason="the session's token was used already")
        limit, per_project = CONF.agent.max_streams, CONF.agent.max_streams_per_project
        with self._streams_lock:
            if limit <= 0 or self._streams_open >= limit:
                raise exception.TooManyRequests(reason=f"{self._streams_open} streams are open on this host "
                                                       f"([agent] max_streams = {limit})")
            if per_project and self._streams_by_project.get(project, 0) >= per_project:
                raise exception.TooManyRequests(reason=f"{per_project} streams of this project are open on this host "
                                                       "([agent] max_streams_per_project)")
            self._streams_open += 1
            self._streams_by_project[project] = self._streams_by_project.get(project, 0) + 1
        try:
            return self._shim(sandbox_id).open_stream(kind=kind, limit=CONF.agent.max_streams_per_sandbox, **args)
        except BaseException:
            self.stream_closed(project)
            raise

    def stream_closed(self, project: str = "") -> None:
        with self._streams_lock:
            self._streams_open = max(0, self._streams_open - 1)
            left = self._streams_by_project.get(project, 0) - 1
            if left > 0:
                self._streams_by_project[project] = left
            else:
                self._streams_by_project.pop(project, None)

    def exec_start(self, ctx, sandbox_id: str, argv: list[str], env=None, cwd=None, stdin_b64=None, timeout_ms=None,
                   request_id=None) -> dict[str, Any]:
        """A background command (P17): the owner process starts it and answers at once; it caps how many run at once
        per sandbox at [agent] max_execs_per_sandbox, as this agent does for execs that wait."""
        return self._shim(sandbox_id).call("exec_start", argv=argv, env=env, cwd=cwd, stdin_b64=stdin_b64,
                                           timeout_ms=timeout_ms, request_id=request_id,
                                           limit=CONF.agent.max_execs_per_sandbox)

    def exec_get(self, ctx, sandbox_id: str, exec_id: str, stdout_offset: int = 0, stderr_offset: int = 0,
                 wait_ms: int = 0, max_bytes: Optional[int] = None) -> dict[str, Any]:
        return self._shim(sandbox_id).call("exec_get", exec_id=exec_id, stdout_offset=stdout_offset,
                                           stderr_offset=stderr_offset, wait_ms=wait_ms, max_bytes=max_bytes)

    def exec_list(self, ctx, sandbox_id: str) -> dict[str, Any]:
        return self._shim(sandbox_id).call("exec_list")

    def exec_kill(self, ctx, sandbox_id: str, exec_id: str, signal: str = "KILL") -> dict[str, Any]:
        return self._shim(sandbox_id).call("exec_kill", exec_id=exec_id, signal=signal)

    def write_file(self, ctx, sandbox_id: str, path: str, data_b64: str, mode: Optional[int] = None) -> dict:
        return self._shim(sandbox_id).call("write_file", path=path, data_b64=data_b64, mode=mode)

    def write_file_part(self, ctx, sandbox_id: str, path: str, data_b64: str, offset: int) -> dict:
        """A part of a larger file, in place at `offset` (decision D27). A new method, not an argument of
        write_file: an older agent or owner process refuses a method or op it does not know, where it would have
        ignored an offset and replaced the whole file with the part."""
        return self._shim(sandbox_id).call("write_file_part", path=path, data_b64=data_b64, offset=int(offset))

    def read_file(self, ctx, sandbox_id: str, path: str, max_bytes: Optional[int] = None,
                  offset: Optional[int] = None) -> dict:
        return self._shim(sandbox_id).call("read_file", path=path, max_bytes=max_bytes, offset=offset or None)

    def action(self, ctx, sandbox_id: str, action: str, **kw) -> dict[str, Any]:
        """pause, resume (also of a suspended sandbox: it wakes from its files), suspend (decision D14, item 4: its
        memory and disks to the host's disk, its VM ended), status (the owner process's view, read only), egress_rules
        (its egress rules replaced: rules, request_id, by; Shim.set_egress_rules), net_bytes (the bytes through its NIC,
        read only: Shim.net_bytes)."""
        if action not in ("pause", "resume", "suspend", "status", "egress_rules", "secrets", "ssh_keys", "idle_pause",
                          "end_sessions", "net_bytes", "direct_revoke", "direct_gap_close"):
            raise ValueError(action)
        if action == "direct_revoke":
            return self._direct_revoke(sandbox_id, kw.get("reason") or "api")
        t0 = time.perf_counter()
        owner = self._shim(sandbox_id)
        t_call = time.perf_counter()
        out = owner.call(action, **kw)
        t_back = time.perf_counter()
        timings = out.get("timings") if isinstance(out, dict) and action in ("pause", "resume") else None
        if isinstance(timings, dict):
            # this agent's own steps around the owner process's pause or resume, as a claim's (redu's speed plan of 4
            # Dec 2026, its timers); the data path adds agent_request_ms
            timings["agent_before_owner_ms"] = round((t_call - t0) * 1000, 3)
            timings["agent_owner_call_ms"] = round((t_back - t_call) * 1000, 3)
            timings["agent_after_owner_ms"] = round((time.perf_counter() - t_back) * 1000, 3)
        return out

    # -- user snapshots (decision D14: snapshots and fork) ----------------------------------------------------
    @staticmethod
    def _user_snapshot_dir(snapshot_id: str) -> pathlib.Path:
        """<state_path>/user-snapshots/<id>: apart from the template snapshots, which the template store prunes."""
        if not isinstance(snapshot_id, str) or not _UUID_RE.fullmatch(snapshot_id):
            raise exception.Invalid(reason="a snapshot id is a UUID")
        return pathlib.Path(CONF.state_path) / "user-snapshots" / snapshot_id

    def snapshot_sandbox(self, ctx, sandbox_id: str, snapshot_id: str) -> dict[str, Any]:
        """Call. The sandbox's memory and disks as user snapshot `snapshot_id` on this host (the VM pauses for it,
        and goes on after). What a failure left is removed."""
        d = self._user_snapshot_dir(snapshot_id)
        if d.exists():
            raise exception.Conflict(reason=f"snapshot {snapshot_id} is already on this host")
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            return self._shim(sandbox_id).call("snapshot", directory=str(d), snapshot_id=snapshot_id)
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise

    # A snapshot directory younger than this is not reported as one of the host's (user_snapshots_for_report): it may
    # be one a snapshot is writing, whose row the conductor may not see yet
    SNAPSHOT_REPORT_AFTER_S = 900

    def user_snapshots_for_report(self) -> list[str]:
        """The user snapshots on this host's disk that have been there a while (their directory unchanged for
        SNAPSHOT_REPORT_AFTER_S): the conductor removes those with no row (report_host), what a snapshot whose answer
        came too late, or whose API worker stopped, left here (review of d3b45e6, finding 3)."""
        d = pathlib.Path(CONF.state_path) / "user-snapshots"
        out: list[str] = []
        try:
            entries = list(os.scandir(d))
        except FileNotFoundError:
            return out
        cutoff = time.time() - self.SNAPSHOT_REPORT_AFTER_S
        for e in entries:
            try:
                if _UUID_RE.fullmatch(e.name) and e.is_dir(follow_symlinks=False) and \
                        e.stat(follow_symlinks=False).st_mtime < cutoff:
                    out.append(e.name)
            except OSError:
                continue
        return sorted(out)

    def delete_snapshot(self, ctx, snapshot_id: str) -> dict[str, Any]:
        """Call or cast. The snapshot's files on this host (sandboxes made from it keep theirs: copies and links)."""
        d = self._user_snapshot_dir(snapshot_id)
        existed = d.exists()
        shutil.rmtree(d, ignore_errors=True)
        if d.exists():
            raise exception.SandreduException(f"the files of snapshot {snapshot_id} could not all be removed")
        return {"deleted": snapshot_id, "existed": existed}

    def _user_snapshot(self, engine: base.Engine, snapshot_id: str, sandbox: dict[str, Any]) -> base.Snapshot:
        """A user snapshot to start a sandbox from, checked: on this host, of this engine, taken on this CPU (a memory
        snapshot restores only there), at the sandbox's size."""
        d = self._user_snapshot_dir(snapshot_id)
        if not (d / "snapshot.json").exists():
            raise exception.SnapshotNotFound(id=snapshot_id)
        snap = base.load_snapshot(d)
        if snap.engine != engine.name:
            raise exception.Invalid(reason=f"snapshot {snapshot_id} is of engine {snap.engine}, not {engine.name}")
        if snap.host_fingerprint != engine.host_fingerprint():
            raise exception.Invalid(reason=f"snapshot {snapshot_id} was taken on another CPU model; it restores only "
                                           "on hosts like the one it was taken on")
        if (int(sandbox["vcpus"]), int(sandbox["memory_mb"])) != (int(snap.vcpus), int(snap.memory_mb)):
            raise exception.Invalid(reason=f"snapshot {snapshot_id} is of {snap.vcpus} vCPUs and {snap.memory_mb} "
                                           f"MiB; a sandbox made from it has that size")
        return snap

    def events(self, ctx, sandbox_id: str, since_seq: int = 0, limit: int = 1000, kinds: Optional[list] = None,
               with_direct: bool = False) -> Any:
        """The sandbox's event log from `since_seq`: its owner process's, else (saved, destroyed) its file. `kinds`:
        only records of those kinds ("x.*" a prefix; eventlog.read_kinds). `with_direct` (an API of this release asks
        it, docs/direct-pause-resume.md section 9): the answer is {"events", "direct" (the direct calls' counters, read
        before the records; null without a live owner process: a destroyed sandbox's final ones are in vm.destroyed),
        "scanned_to" (with kinds: where to go on from)}; without it the list, as before."""
        from sandredu.shim import eventlog

        kinds = [str(k) for k in kinds] if isinstance(kinds, list) and kinds else None
        direct, scanned = None, None
        try:
            r = self._shim(sandbox_id).call("events", since_seq=since_seq, limit=limit, kinds=kinds)
            evs, direct = r["events"], r.get("direct")
            if kinds and "scanned_to" not in r:
                # an owner process from before kinds sent its page whole: filtered here
                scanned = evs[-1]["seq"] if evs else since_seq
                evs = [e for e in evs if eventlog.kind_matches(e.get("kind"), kinds)]
            else:
                scanned = r.get("scanned_to")
        except (ShimError, OSError) as e:
            evs, scanned = self._events_from_file(sandbox_id, since_seq, limit, kinds, e)
        if not with_direct:
            return evs
        return {"events": evs, "direct": direct, **({"scanned_to": scanned} if kinds else {})}

    def _events_from_file(self, sandbox_id: str, since_seq: int, limit: int, kinds: Optional[list[str]],
                          e: BaseException) -> tuple[list[dict[str, Any]], Optional[int]]:
        """events, when no owner process answers: (records, scanned_to)."""
        from sandredu.shim import eventlog

        def read(path) -> tuple[list[dict[str, Any]], Optional[int]]:
            if not kinds:
                return eventlog.read_log(path, since_seq, limit), None
            return eventlog.read_kinds(lambda s, n: eventlog.read_log(path, s, n), since_seq, limit, kinds)

        if isinstance(e, ShimError) and e.code == "saved":
            # saved for the host's maintenance: its live log is where it was, and nobody writes it now
            return read(self.shims.workdir(sandbox_id) / "events.jsonl")
        # destroyed sandbox: read the archived log. OSError too: a socket nobody listens on (an owner process
        # that died, a directory left behind) refuses the connection, which is no ShimError (review of 038ba87).
        # The archive may be the long retention's, in full or its summary (eventlog.summarise)
        for _ in range(3):
            p = eventlog.find_archive(pathlib.Path(CONF.state_path) / "sandboxes", sandbox_id)
            if p is None:
                break
            try:
                # from where its index says since_seq's records begin (a summary has none: it is small)
                return read(p)
            except FileNotFoundError:
                continue        # moved to the long retention, or replaced by its summary, since it was found
        raise e

    def status(self, ctx) -> dict[str, Any]:
        return {"host": self.host, "engines": list(self.engines), "fingerprints": self.fingerprints(),
                "sandboxes": self.shims.live(), "snapshots": self.templates.list_snapshots(), "rp": self.rp}

    # -- the live log of sandboxes with no end (decision D21's default, P39) -------------------------------------------
    def mark_no_end(self, ctx, sandbox_ids: list[str]) -> dict[str, int]:
        """Cast from the conductor, once an hour: these sandboxes of this host have no end, so each owner process closes
        its live log at each UTC day and ages the parts by [agent] no_end_log_full_days and no_end_log_days
        (Shim.set_live_log). An owner process from before parts refuses (unknown op): its log stays whole. A saved one
        is told at the run after its restore. Returns how many were told (tests, logs)."""
        told = refused = 0
        for sid in sandbox_ids or []:
            if not isinstance(sid, str) or self.shims.is_saved(sid):
                continue
            try:
                self._shim(sid).call("live_log", full_days=CONF.agent.no_end_log_full_days,
                                     keep_days=CONF.agent.no_end_log_days)
                told += 1
            except Exception as e:  # noqa: BLE001 - not here, gone, or from before parts: its log stays as it is
                refused += 1
                LOG.debug("sandbox %s: its live log stays whole (%s)", sid, e)
        return {"told": told, "refused": refused}

    # -- saved for the host's maintenance, restored after (decision D20, 1 Dec 2026) -------
    SAVE_WORKERS = 4                   # owner processes writing their sandboxes at once (the disk is the limit)
    SAVE_STARTS_WAIT_S = 60.0          # how long a save waits for starts under way (a cold build's 60 s create bound)
    AGENT_SAVE = "saved-agent.json"    # in the sandbox's directory: the vmm it was saved under, and its network
    RESTORE_RETRY_S = 30.0             # the first wait before a failed restore is tried again (doubling, at most 600 s)

    def _not_in_maintenance(self) -> None:
        if getattr(self, "_maintenance", False):
            raise exception.SandreduException("this host's sandboxes are saved for its maintenance: no sandbox starts "
                                              "here until they are restored")

    @staticmethod
    def _boot_id() -> Optional[str]:
        from sandredu.vmm.server import boot_id
        return boot_id()

    def _vmm_identity(self) -> Optional[dict[str, Any]]:
        """Which process owns the owner processes now: the vmm's pid, start time and the host's boot id (its ping; a
        pid alone repeats in a container's own pid namespace), or with owner processes of the agent's own (the
        `local` launcher, inline) the agent's. None when the vmm does not answer."""
        if CONF.agent.shim_mode != "process" or CONF.agent.shim_launcher != "vmm":
            return {"agent_pid": os.getpid(), "agent_started_at": self._started_at, "boot_id": self._boot_id()}
        from sandredu.vmm.server import VMMClient
        try:
            r = VMMClient(CONF.agent.vmm_socket).call("ping")
        except Exception:  # noqa: BLE001
            return None
        return {"pid": r.get("pid"), "started_at": r.get("started_at"), "boot_id": r.get("boot_id")}

    def _agent_save(self, sandbox_id: str) -> Optional[dict[str, Any]]:
        try:
            return json.loads((self.shims.workdir(sandbox_id) / self.AGENT_SAVE).read_text())
        except (OSError, ValueError):
            return None

    def save_sandboxes(self, ctx, wait_s: float = 30.0) -> dict[str, Any]:
        """Every claimed sandbox of this host written to its disk by its owner process (Shim.save), before the host's
        sandredu_vmm is recreated (an image upgrade) or the host is rebooted on purpose (decision D20). From the start
        no new sandbox starts here (claims, cold builds and warm fills are refused), and starts and claims under way
        are waited for, until the saved ones are restored (restore_sandboxes, also at the agent's next start). The vmm
        each was saved under, and the host's boot, are kept beside it, so that an agent that starts again before the
        vmm is recreated does not restore them under it; with no answer from the vmm nothing is saved. Answers those
        saved, those not saved and why (they end with the maintenance, as before), and the warm VMs (the pool's: they
        end and are made again). Safe to repeat: saved ones answer saved."""
        with self._save_lock:
            t0 = time.monotonic()
            vmm = self._vmm_identity()
            if vmm is None:
                # a restore could not tell that vmm from the next one, and would run under the old one, which the
                # maintenance then ends unsaved (review of 1fdd3a0, finding 1)
                raise exception.SandreduException("sandredu-vmm does not answer: nothing was saved; try again once it "
                                                  "answers")
            boot = self._boot_id()
            with self._cleanups_lock:
                self._maintenance = self._saving = True
            try:
                return self._save_all(t0, vmm, boot, wait_s)
            finally:
                with self._cleanups_lock:
                    self._saving = False
                    # new sandboxes stay refused while saved ones wait for their maintenance
                    self._maintenance = bool(self._saved_for_maintenance())

    def _save_all(self, t0: float, vmm: dict[str, Any], boot: Optional[str], wait_s: float) -> dict[str, Any]:
        # starts and claims under way (a cold build, a warm fill or a claim begun before the host was disabled) end
        # first: one that ended after the look below would run on unsaved (new ones are refused from now)
        while time.monotonic() - t0 < self.SAVE_STARTS_WAIT_S:
            with self._cleanups_lock:
                if not self._starting and not self._claiming:
                    break
            time.sleep(0.1)
        out: dict[str, Any] = {"host": self.host, "saved": [], "not_saved": [], "warm": 0}
        results: list[tuple[str, str, Any]] = []
        # the sockets that answer (process mode, also after an agent restart), the clients held (inline mode has no
        # socket), and those saved by an earlier run (a repeat answers them saved)
        with self.shims._lock:
            held = list(self.shims.clients)
        ids = sorted(set(self.shims.live(check=True)) | set(held) | set(self.shims.saved()))
        lock = threading.Lock()

        def one(sid: str) -> None:
            try:
                r = self._save_one(sid, wait_s, vmm, boot)
            except Exception as e:  # noqa: BLE001 - reported, never lost from the answer (a full disk: finding 4)
                r = ("not_saved", sid, f"{type(e).__name__}: {e}".split("\n", 1)[0][:300])
            with lock:
                results.append(r)

        threads = []
        for sid in ids:
            while len([t for t in threads if t.is_alive()]) >= self.SAVE_WORKERS:
                time.sleep(0.05)
            t = threading.Thread(target=one, args=(sid,), daemon=True, name=f"save-{sid[:8]}")
            t.start()
            threads.append(t)
        for t in threads:
            t.join()
        for what, sid, detail in sorted(results, key=lambda r: r[1]):
            if what == "saved":
                out["saved"].append(sid)
            elif what == "warm":
                out["warm"] += 1
            elif what == "not_saved":
                out["not_saved"].append({"id": sid, "reason": detail})
        out["took_s"] = round(time.monotonic() - t0, 1)
        LOG.warning("maintenance: %d sandboxes saved, %d not saved (%s), %d warm VMs left to end, in %.1f s",
                    len(out["saved"]), len(out["not_saved"]),
                    "; ".join(f"{x['id']}: {x['reason']}" for x in out["not_saved"]) or "none", out["warm"],
                    out["took_s"])
        return out

    def _write_agent_save(self, sid: str, vmm: dict[str, Any], boot: Optional[str],
                          net: Optional[dict[str, Any]]) -> None:
        """What the agent keeps of a save beside the sandbox: the vmm it was saved under and the host's boot (a restore
        runs only once either changed), and its network for a replug. Renamed into place whole."""
        path = self.shims.workdir(sid) / self.AGENT_SAVE
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps({"vmm": vmm, "boot_id": boot, "net": net, "at": time.time(), "host": self.host}))
        os.replace(tmp, path)

    def _save_one(self, sid: str, wait_s: float, vmm: dict[str, Any],
                  boot: Optional[str], reason: str = "maintenance") -> tuple[str, str, Any]:
        rec = self.shims.workdir(sid) / self.AGENT_SAVE
        if self.shims.is_saved(sid):
            if not rec.exists():
                # saved by an earlier run whose record went: under this vmm, which would have restored it had it changed
                self._write_agent_save(sid, vmm, boot, None)
            return ("saved", sid, None)
        try:
            net = self.network.facts(sid, self.netinfo.get(sid)) if self.network is not None else None
        except Exception as e:  # noqa: BLE001 - saved all the same: after a vmm restart its network is still there
            LOG.warning("sandbox %s: its network could not be read before its save (%s): it is restored after a vmm "
                        "restart, not after a reboot", sid, e)
            net = None
        self._write_agent_save(sid, vmm, boot, net)            # first: a save without it would never be restored
        try:
            # always asked, never judged from a status read first: a warm VM's owner process answers so itself, after
            # a claim that holds it now (finding 5)
            r = self._shim(sid).call("save", reason=reason, wait_s=wait_s)
        except Exception as e:  # noqa: BLE001
            if self.shims.is_saved(sid):
                # it saved, and the answer was lost (the call's own timeout): saved, its record kept (finding 1)
                self.shims.forget(sid)
                LOG.warning("sandbox %s: saved, though its save's answer did not come (%s)", sid, type(e).__name__)
                return ("saved", sid, None)
            rec.unlink(missing_ok=True)
            code = getattr(e, "code", None)
            text = str(e)
            if code == "internal" and "unknown op" in text:
                try:
                    state = (self._shim(sid).call("status") or {}).get("state")
                except Exception:  # noqa: BLE001
                    state = None
                if state in ("new", "warm"):
                    return ("warm", sid, None)
                why = ("its owner process is from before save and restore (it started under an older sandredu_vmm): "
                       "it ends with the maintenance unless it is deleted first")
            else:
                why = text.split("\n", 1)[0][:300]
            return ("not_saved", sid, why)
        if (r or {}).get("state") in ("new", "warm"):
            rec.unlink(missing_ok=True)
            return ("warm", sid, None)
        self.shims.forget(sid)
        LOG.info("sandbox %s saved for the host's maintenance: %s", sid, r)
        return ("saved", sid, r)

    def restore_sandboxes(self, ctx, force: bool = False, due_only: bool = False) -> dict[str, Any]:
        """The sandboxes saved here (save_sandboxes), each taken over by a new owner process (Shim.restore_saved) once
        its maintenance happened: the vmm it was saved under is gone (recreated by an image change), or the host booted
        again. A sandbox whose record does not say so waits. `force`: restored all the same (the maintenance did not
        happen). After a reboot each one's network is made again first, on its own Neutron port. `due_only` (the report
        loop): only those whose last failed restore has waited its time. Answers those restored (with how: running
        again, paused, still suspended, or left suspended when its VM could not come back), those whose restore failed
        (kept on disk; the report loop tries again, waiting longer each time), and those that wait for their
        maintenance. New sandboxes are refused on the host only while some wait (one that cannot be restored never
        holds the host: finding 3)."""
        with self._save_lock:
            vmm = self._vmm_identity()
            if vmm is None:
                raise exception.SandreduException("sandredu-vmm does not answer: nothing can be restored yet")
            boot = self._boot_id()
            now = time.monotonic()
            out: dict[str, Any] = {"host": self.host, "restored": [], "failed": [], "waiting": []}
            for sid in self.shims.saved():
                if due_only and not force and self._restore_next.get(sid, (0.0, 0))[0] > now:
                    continue
                what, detail = self._restore_one(sid, vmm, boot, force)
                if what == "restored":
                    out["restored"].append({"id": sid, **detail})
                elif what == "waiting":
                    out["waiting"].append(sid)
                elif what == "moving":
                    out.setdefault("moving", []).append(sid)
                else:
                    out["failed"].append({"id": sid, "reason": detail})
            with self._cleanups_lock:
                self._maintenance = self._saving or bool(out["waiting"])
            if out["restored"] or out["failed"]:
                LOG.warning("maintenance: %d sandboxes restored, %d failed (%s), %d wait for their maintenance",
                            len(out["restored"]), len(out["failed"]),
                            "; ".join(f"{x['id']}: {x['reason']}" for x in out["failed"]) or "none",
                            len(out["waiting"]))
            return out

    def _restore_one(self, sid: str, vmm: dict[str, Any], boot: Optional[str], force: bool,
                     move_ok: bool = False) -> tuple[str, Any]:
        if self._in_move(sid) and not move_ok:
            # saved for a move (decision D26): only the move restores it, here (its abort) or on its new host; never a
            # host restore, forced or not, which would make a second copy (review of the moves, finding 8)
            return ("moving", None)
        rec = self._agent_save(sid) or {}
        # only once its maintenance happened: another vmm, or another boot of the host. A record that says neither (none
        # at all, a vmm or boot not known) waits: a restore under the vmm it was saved under ends again, unsaved, when
        # that vmm is recreated (finding 1)
        changed = (rec.get("vmm") is not None and rec["vmm"] != vmm) or \
            (rec.get("boot_id") is not None and boot is not None and rec["boot_id"] != boot)
        if not force and not changed:
            return ("waiting", None)
        wd = self.shims.workdir(sid)
        try:
            old = json.loads((self.shims.dir / f"{sid}.shim.json").read_text())
        except (OSError, ValueError) as e:
            return ("failed", f"its owner process's configuration could not be read ({type(e).__name__})")
        try:
            if self.network is not None and old.get("netns") and not self.network.netns_exists(sid):
                if not rec.get("net"):
                    raise exception.SandreduException("its namespace is gone (a reboot) and its network was not read "
                                                      "at the save")
                self.netinfo[sid] = self.network.replug(sid, rec["net"])
            proxied = bool(old.get("egress_port"))
            base_dir = pathlib.Path(old.get("snapshot_dir") or "")
            cfg = {**old,
                   # the snapshot it was started from, while it is there (later suspends and snapshots link its root
                   # filesystem; finding 8); else its suspend snapshot, which the restore reads either way
                   "snapshot_dir": str(base_dir if (base_dir / "snapshot.json").exists() else wd / "suspended"),
                   "warm": False, "prefault_argv": None,
                   "engine_options": self.shims.engine_options.get(old.get("engine"), old.get("engine_options") or {}),
                   "guest_events": {"max_bytes": CONF.agent.events_guest_max_mb * 1024 * 1024,
                                    "rate": CONF.agent.events_guest_rate},
                   "wake_on_traffic": bool(CONF.agent.wake_suspended_on_traffic)}
            if proxied:
                # the platform's lists as this release has them
                cfg["egress_deny"] = [c.strip() for c in CONF.agent.egress_deny_cidrs or [] if c.strip()]
                cfg["egress_host_allow"] = [c.strip() for c in CONF.agent.egress_host_allow or [] if c.strip()]
                cfg["egress_port"] = CONF.agent.egress_port
            st = self.shims.restore(sid, cfg)
        except Exception as e:  # noqa: BLE001 - kept on disk; the report loop tries again
            n = self._restore_next.get(sid, (0.0, 0))[1] + 1
            self._restore_next[sid] = (time.monotonic() + min(600.0, self.RESTORE_RETRY_S * 2 ** (n - 1)), n)
            return ("failed", f"{type(e).__name__}: {e}".split("\n", 1)[0][:300])
        self._restore_next.pop(sid, None)
        (wd / self.AGENT_SAVE).unlink(missing_ok=True)
        restored = (st or {}).get("restored") or {}
        LOG.info("sandbox %s restored after the host's maintenance: %s, %s", sid, (st or {}).get("state"), restored)
        return ("restored", {"state": (st or {}).get("state"), **{k: restored[k] for k in ("from", "woke", "error",
                                                                                            "gap_s") if k in restored}})

    def _restore_when_due(self) -> None:
        """From the start and the report loop: the saved sandboxes restored, off the caller's thread, once their vmm
        changed (a failed one again after its wait). One run at a time."""
        if self._restore_thread is not None and self._restore_thread.is_alive():
            return
        saved = self._saved_for_maintenance()
        if not saved:
            with self._cleanups_lock:
                self._maintenance = self._saving
            return
        now = time.monotonic()
        if all(self._restore_next.get(sid, (0.0, 0))[0] > now for sid in saved):
            return

        def run() -> None:
            try:
                r = self.restore_sandboxes(sctx.get_admin_context(), due_only=True)
                if r["waiting"]:
                    LOG.debug("maintenance: %d saved sandboxes wait for this host's vmm to be recreated (or a restore "
                              "with force)", len(r["waiting"]))
            except Exception:  # noqa: BLE001
                LOG.exception("restoring the saved sandboxes failed; the report loop tries again")

        self._restore_thread = threading.Thread(target=run, daemon=True, name="restore-saved")
        self._restore_thread.start()

    # -- moves between hosts (decision D26, docs/host-moves.md) ----------------------------------------------
    MOVE_OUT = ".move-out"     # beside the sandbox's directory on its old host, from its offer to its release or abort
    MOVE_IN = ".move-in"       # beside it on its new host, from its take until it runs there
    MOVED_IN = ".moved-in"     # beside it on its new host once it runs there, until the conductor settles the move
    MOVED_OUT = ".moved-out"   # beside where it was on its old host for MOVE_SETTLE_S after the release (its port is the
                               # new host's: a cleanup here that raced the release, or an orphan report, leaves it alone)
    MOVE_PULL_TIMEOUT_S = 120.0
    # what the new host takes of the old host's owner process configuration; its own paths, engine options, egress
    # lists and the rest of what a restore sets here are its own (_restore_one; review of the moves, finding 6)
    MOVE_CFG_KEYS = frozenset({"sandbox_id", "engine", "rules", "netns", "tap", "egress_port", "idle_pause_s",
                               "guest_mtu", "egress_own", "net_rate_mbit", "extra", "pause_warm"})
    MOVE_SETTLE_S = 3600.0     # a moved-in record older than this is settled by the report loop (no rollback is due)
    MOVE_IN_STALE_S = 7200.0   # an in-marker older than this outlived any take (the conductor's MOVE_STALE_S)

    def _move_marker(self, sandbox_id: str, kind: str) -> pathlib.Path:
        return self.shims.dir / f"{sandbox_id}{kind}"

    def _in_move(self, sandbox_id: str) -> bool:
        """A move of the sandbox is under way to or from this host, or it moved away from here within MOVE_SETTLE_S: its
        port is not this host's to release, recycle or delete, and only the move restores it."""
        return any(self._move_marker(sandbox_id, k).exists() for k in (self.MOVE_OUT, self.MOVE_IN, self.MOVED_OUT))

    def _saved_for_maintenance(self) -> list[str]:
        """Sandboxes saved here for a maintenance, not for a move: only those keep the host in maintenance (a move's
        saved copy is the move's to restore or remove; review of the moves, finding 4)."""
        return [sid for sid in self.shims.saved() if not self._in_move(sid)]

    @contextlib.contextmanager
    def _move_lock(self, sandbox_id: str):
        with self._move_locks_lock:
            lock = self._move_locks.setdefault(sandbox_id, threading.Lock())
        with lock:
            yield

    def move_offer(self, ctx, sandbox_id: str, move_id: str, token_hash: str, wait_s: float = 30.0) -> dict[str, Any]:
        """The old host of a move (decision D26): the sandbox saved by its owner process (Shim.save, reason `move`), and
        its directory offered to the new host under the move's one-time token (moves.MoveOffers). Its network stays
        plugged here until the release, so an abort restores it here as it was. Refused, with nothing changed, when
        this host's data path has no TLS (decision D28) or the save is refused (a volume, a change under way)."""
        if not (CONF.data_path.cert_file and CONF.data_path.key_file):
            raise exception.Invalid(reason="this host's data path has no TLS: a move goes over TLS only (decision D28)")
        with self._move_lock(sandbox_id):
            for kind in (self.MOVE_IN, self.MOVED_IN):
                # leaving here: what an earlier move into this host left of this sandbox is stale (finding 5)
                self._move_marker(sandbox_id, kind).unlink(missing_ok=True)
            vmm, boot = self._vmm_identity(), self._boot_id()
            if vmm is None:
                raise exception.SandreduException("this host's vmm does not answer: the sandbox cannot be saved for its "
                                                  "move")
            marker = self._move_marker(sandbox_id, self.MOVE_OUT)
            # written before the save: an agent that restarts after it never restores the sandbox here by itself
            marker.write_text(json.dumps({"move_id": move_id, "at": time.time()}))
            try:
                t0 = time.perf_counter()
                status, _sid, r = self._save_one(sandbox_id, wait_s, vmm, boot, reason="move")
                if status != "saved":
                    raise exception.Conflict(reason=f"the sandbox could not be saved for its move: {r or status}")
                save_ms = round((time.perf_counter() - t0) * 1000, 1)
                cfg = json.loads((self.shims.dir / f"{sandbox_id}.shim.json").read_text())
                manifest = moves.build_manifest(self.shims.workdir(sandbox_id), extra={"shim": cfg})
            except Exception:
                if not self.shims.is_saved(sandbox_id):
                    marker.unlink(missing_ok=True)     # not saved: it runs here as before
                raise
            self.moves.offer(move_id, sandbox_id, token_hash, self.shims.workdir(sandbox_id), manifest)
            return {"from": (r or {}).get("from"), "files": len(manifest["files"]), "bytes": manifest["bytes"],
                    "save_ms": save_ms}

    def move_take(self, ctx, sandbox_id: str, move_id: str, source_url: str) -> dict[str, Any]:
        """The new host of a move (decision D26): the sandbox's directory pulled from its old host over TLS, the old
        host's certificate checked against [data_path] ca_file (moves.pull, decision D28); its Neutron port bound to
        this host and its network plugged as after a reboot; a new owner process restoring it, as after a
        maintenance. When any step fails nothing of it stays here and its port is left to the conductor, which binds
        it back to the old host with the abort."""
        self._not_in_maintenance()
        with self._move_lock(sandbox_id):
            wd = self.shims.workdir(sandbox_id)
            cfg_path = self.shims.dir / f"{sandbox_id}.shim.json"
            if wd.exists() or cfg_path.exists():
                raise exception.Conflict(reason=f"sandbox {sandbox_id} already has files on its new host")
            from sandredu.agent.datapath import agent_keys

            own_key, accepted = agent_keys(self.host)
            keys = [k for k in [own_key, *accepted] if k]
            if not keys:
                raise exception.Invalid(reason="this host has no data path key to show the old host it is the new one")
            # arriving here: what an earlier move out of this host left of this sandbox is stale (finding 5), and so is
            # this host's record of having cleaned it up (a rollback's discard, an earlier release), which would refuse
            # its resizes and volume changes for an hour (second review, B)
            for kind in (self.MOVE_OUT, self.MOVED_IN, self.MOVED_OUT):
                self._move_marker(sandbox_id, kind).unlink(missing_ok=True)
            with self._cleanups_lock:
                self._cleanups.pop(sandbox_id, None)
                self._cleanup_failed.pop(sandbox_id, None)
            marker = self._move_marker(sandbox_id, self.MOVE_IN)
            marker.write_text(json.dumps({"move_id": move_id, "at": time.time()}))
            staging = self.shims.dir / f".move-{move_id}"
            try:
                # the token only this host can make (its own key): none crossed RPC (review of the moves, finding 7).
                # During a key rotation the conductor may still derive the one before: each key this host holds is
                # tried, the old host refusing the others before anything is written (second review, C)
                got = None
                for i, key in enumerate(dict.fromkeys(keys)):
                    try:
                        got = moves.pull(source_url, move_id, moves.move_token(key, move_id, sandbox_id), staging,
                                         CONF.data_path.ca_file, timeout=self.MOVE_PULL_TIMEOUT_S)
                        break
                    except moves.TokenRefused:
                        if i == len(dict.fromkeys(keys)) - 1:
                            raise
                cfg = (got["manifest"].get("extra") or {}).get("shim")
                if not isinstance(cfg, dict):
                    raise moves.MoveFailed("the old host sent no configuration of the sandbox's owner process")
                # this host's own paths, never the old host's: its directory and socket here, and the suspend it
                # carried as its snapshot (the old host's template snapshot may be another build here, or none)
                cfg = {k: v for k, v in cfg.items() if k in self.MOVE_CFG_KEYS}
                if cfg.get("engine") not in self.engines:
                    raise moves.MoveFailed(f"this host has no engine {cfg.get('engine')!r} for the sandbox")
                cfg = {**cfg, "workdir": str(wd), "control_socket": str(wd / "shim.sock"),
                       "snapshot_dir": str(wd / "suspended")}
                if cfg.get("netns") and self.network is not None:
                    cfg["netns"] = self.network.names(sandbox_id)[0]     # this host's names, never the old host's
                    cfg["tap"] = "tap0"
                os.replace(staging, wd)
                tmp = cfg_path.with_name(f".{cfg_path.name}.{move_id}.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(json.dumps(cfg, indent=2))
                os.replace(tmp, cfg_path)         # replaces whatever is at that name, a link included, never through it
                net = (self._agent_save(sandbox_id) or {}).get("net") or {}
                if self.network is not None and cfg.get("netns"):
                    if not net.get("port_id"):
                        raise moves.MoveFailed("the old host read no network of the sandbox at its save")
                    self.network.bind_here(sandbox_id, net["port_id"])
                t0 = time.perf_counter()
                status, detail = self._restore_one(sandbox_id, self._vmm_identity(), self._boot_id(), force=True,
                                                   move_ok=True)
                if status != "restored":
                    raise moves.MoveFailed(f"the sandbox did not start again on its new host: {detail}")
            except Exception:
                self._move_discard_locked(sandbox_id, staging)
                raise
            # running here: a delete from now on cleans its port up as any other's. The record lets the conductor still
            # roll this move back when its answer does not reach it (move_discard), until it settles the move
            self._move_marker(sandbox_id, self.MOVED_IN).write_text(json.dumps({"move_id": move_id,
                                                                                "at": time.time()}))
            marker.unlink(missing_ok=True)
            return {**(detail or {}), "files": got["files"], "bytes": got["bytes"], "pull_ms": got["took_ms"],
                    "restore_ms": round((time.perf_counter() - t0) * 1000, 1)}

    def _moved_in(self, sandbox_id: str) -> Optional[str]:
        try:
            return json.loads(self._move_marker(sandbox_id, self.MOVED_IN).read_text()).get("move_id")
        except (OSError, ValueError):
            return None

    def move_settle(self, ctx, sandbox_id: str, move_id: str) -> dict[str, Any]:
        """The new host, once the row names it: the move can no longer be rolled back here (the record goes)."""
        with self._move_lock(sandbox_id):
            try:
                in_marker = json.loads(self._move_marker(sandbox_id, self.MOVE_IN).read_text()).get("move_id")
            except (OSError, ValueError):
                in_marker = None
            if in_marker == move_id:
                # a take whose agent stopped after the restore leaves its in-marker; the move is settled here now, so it
                # goes too, or the sandbox would stay "in a move" on this host (second review, E)
                self._move_marker(sandbox_id, self.MOVE_IN).unlink(missing_ok=True)
            if self._moved_in(sandbox_id) != move_id:
                return {"settled": in_marker == move_id}
            self._move_marker(sandbox_id, self.MOVED_IN).unlink(missing_ok=True)
            return {"settled": True}

    def _settle_old_moves(self) -> None:
        """From the report loop: moved-in records older than MOVE_SETTLE_S go (the conductor's calls of a move end
        well before; one that stopped during a move leaves the rest to its reconcile, which asks this host)."""
        now = time.time()
        for kind in (self.MOVED_IN, self.MOVED_OUT):
            for p in self.shims.dir.glob(f"*{kind}"):
                try:
                    if now - float(json.loads(p.read_text()).get("at") or 0) > self.MOVE_SETTLE_S:
                        p.unlink(missing_ok=True)
                except (OSError, ValueError):
                    continue
        for p in self.shims.dir.glob(f"*{self.MOVE_IN}"):
            sid = p.name[:-len(self.MOVE_IN)]
            with self._move_locks_lock:
                lock = self._move_locks.setdefault(sid, threading.Lock())
            if not lock.acquire(blocking=False):
                continue                             # a take or a discard runs now: it owns the marker
            try:
                rec = json.loads(p.read_text())
                if rec.get("discard"):
                    # a discard its agent's stop cut short: finished now, never the port (third review, E)
                    staging = pathlib.Path(rec.get("staging") or self.shims.dir / ".move-none")
                    if staging.parent != self.shims.dir or not staging.name.startswith(".move-"):
                        staging = self.shims.dir / ".move-none"          # only ever a staging folder of its own
                    self._move_discard_locked(sid, staging)
                elif (now - float(rec.get("at") or 0) > self.MOVE_IN_STALE_S and self.shims.workdir(sid).exists()
                        and not self.shims.is_saved(sid)):
                    # a take that finished here (its owner process runs it) and whose settle never came (E)
                    p.unlink(missing_ok=True)
            except (OSError, ValueError):
                continue
            finally:
                lock.release()

    def move_discard(self, ctx, sandbox_id: str, move_id: str) -> dict[str, Any]:
        """The new host, when the conductor rolls a move back (a take that failed, or one that ran here but whose answer
        did not reach the conductor): what the take left of the sandbox here goes, its owner process included, and
        never its port, which the old host binds back. Only for this move (its marker or record); safe to repeat."""
        with self._move_lock(sandbox_id):
            if not (self._move_marker(sandbox_id, self.MOVE_IN).exists() or self._moved_in(sandbox_id) == move_id):
                return {"discarded": False}
            if self.shims.is_saved(sandbox_id) and (self._agent_save(sandbox_id) or {}).get("host") == self.host:
                # saved by this host itself (its maintenance, after the take finished here): the sandbox lives here,
                # whatever record of the move is left (third review, A's leftovers)
                return {"discarded": False}
            self._move_discard_locked(sandbox_id, self.shims.dir / f".move-{move_id}")
            return {"discarded": True}

    def _move_discard_locked(self, sandbox_id: str, staging: pathlib.Path) -> None:
        # the marker first: the destroy below must leave the port alone
        self._move_marker(sandbox_id, self.MOVE_IN).write_text(json.dumps({"discard": True, "at": time.time(),
                                                                            "staging": str(staging)}))
        handle = self.netinfo.get(sandbox_id)
        port_id = ((self._agent_save(sandbox_id) or {}).get("net") or {}).get("port_id") or \
            (getattr(handle, "port_id", None) if handle is not None else None)
        # whether or not an owner process runs it here (a restore that started, or not): its stop answers None for none
        try:
            self.shims.destroy(sandbox_id, reason="move rolled back")
        except Exception:  # noqa: BLE001 - its files go below either way
            LOG.exception("sandbox %s: its owner process here could not be stopped after a move failed", sandbox_id)
        else:
            from sandredu.shim import eventlog

            # the destroy archived the log of a sandbox that goes on on its old host: that copy goes too
            arch = eventlog.find_archive(self.shims.dir, sandbox_id)
            if arch is not None:
                arch = pathlib.Path(arch)
                shutil.rmtree(eventlog.parts_dir(arch), ignore_errors=True)
                pathlib.Path(f"{arch}{eventlog.INDEX_SUFFIX}").unlink(missing_ok=True)
                arch.unlink(missing_ok=True)
        h = self.netinfo.pop(sandbox_id, None)
        if self.network is not None:
            self.network.unplug_local(sandbox_id, h.ovs_port if h else None)
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(self.shims.workdir(sandbox_id), ignore_errors=True)
        (self.shims.dir / f"{sandbox_id}.shim.json").unlink(missing_ok=True)
        self.shims.forget(sandbox_id)
        self._restore_next.pop(sandbox_id, None)
        if self.network is not None and port_id:
            # bound here by the take: unbound again before the old host binds it back, so this host's garbage
            # collection never takes it for one of its own (review of the moves, finding 2)
            try:
                self.network.unbind_if_here(port_id)
            except Exception:  # noqa: BLE001 - the old host's abort binds it to itself all the same
                LOG.warning("sandbox %s: its port %s could not be unbound here after a move failed", sandbox_id,
                            port_id, exc_info=True)
        with self._cleanups_lock:
            # nothing of it is left here: the owner process's exit, or an orphan report of it, finds it cleaned and
            # never runs a full cleanup, which would delete or release the port the old host holds (finding 2)
            self._cleanups[sandbox_id] = time.monotonic()
        # before the in-marker goes: a cleanup that claimed it earlier finds one or the other, never neither, and leaves
        # the port alone (third review, 2: the release's race, on this side). A take here clears it
        self._move_marker(sandbox_id, self.MOVED_OUT).write_text(json.dumps({"discarded": True, "at": time.time()}))
        self._move_marker(sandbox_id, self.MOVED_IN).unlink(missing_ok=True)
        self._move_marker(sandbox_id, self.MOVE_IN).unlink(missing_ok=True)

    def move_release(self, ctx, sandbox_id: str, move_id: str) -> dict[str, Any]:
        """The old host, once the new one runs the sandbox and its row names the new host: the offer dropped, its
        namespace and OVS interface here removed without a word to Neutron (the port is the new host's), its directory
        and owner process configuration removed. Safe to repeat."""
        with self._move_lock(sandbox_id):
            self.moves.drop(move_id=move_id, sandbox_id=sandbox_id)
            if not self._move_marker(sandbox_id, self.MOVE_OUT).exists():
                return {"released": False}
            h = self.netinfo.pop(sandbox_id, None)
            net = (self._agent_save(sandbox_id) or {}).get("net") or {}
            if self.network is not None:
                self.network.unplug_local(sandbox_id, (h.ovs_port if h else None) or net.get("ovs_port"))
            if h is not None:
                self._ready_released(h)
            shutil.rmtree(self.shims.workdir(sandbox_id), ignore_errors=True)
            (self.shims.dir / f"{sandbox_id}.shim.json").unlink(missing_ok=True)
            log = self.shims.dir / f"{sandbox_id}.shim.log"
            with contextlib.suppress(FileNotFoundError):
                if log.stat().st_size == 0:
                    log.unlink()            # as a destroy does: a log with something in it stays for the leftover sweep
            self.shims.forget(sandbox_id)
            with self._cleanups_lock:
                # recorded as cleaned: a destroy asked later (an orphan report of the move) finds nothing to do here
                self._cleanups[sandbox_id] = time.monotonic()
            # before the out-marker goes: a cleanup of it that began before this release (an orphan report built
            # earlier) finds one or the other, never neither, and leaves the port alone (second review, the release race)
            self._move_marker(sandbox_id, self.MOVED_OUT).write_text(json.dumps({"move_id": move_id,
                                                                                 "at": time.time()}))
            self._move_marker(sandbox_id, self.MOVE_OUT).unlink(missing_ok=True)
            return {"released": True}

    def move_abort(self, ctx, sandbox_id: str, move_id: str) -> dict[str, Any]:
        """The old host, when the move did not complete: the offer dropped, the port bound here again (the new host may
        have bound it), and the sandbox restored here from the files its save left (as a restore with force). A
        sandbox the offer never saved runs here still: only the marker goes."""
        with self._move_lock(sandbox_id):
            self.moves.drop(move_id=move_id, sandbox_id=sandbox_id)
            marker = self._move_marker(sandbox_id, self.MOVE_OUT)
            if not self.shims.is_saved(sandbox_id):
                marker.unlink(missing_ok=True)
                return {"restored": "not_saved"}
            net = (self._agent_save(sandbox_id) or {}).get("net") or {}
            if self.network is not None and net.get("port_id"):
                self.network.bind_here(sandbox_id, net["port_id"])
            marker.unlink(missing_ok=True)
            status, detail = self._restore_one(sandbox_id, self._vmm_identity(), self._boot_id(), force=True,
                                               move_ok=True)
            return {"restored": status, **(detail if isinstance(detail, dict) else {"error": detail})}

    # -- periodic ------------------------------------------------------------------------------------------
    @staticmethod
    def _open_state_to_vm_group(state: pathlib.Path) -> None:
        """An unprivileged VMM (Cloud Hypervisor with `unprivileged`) works in <state>/sandboxes/<id> as the VM uid:
        give the VM group traverse rights on the way there (0750 root:<vm gid>), nobody else."""
        if not (CONF.cloud_hypervisor.unprivileged or CONF.qemu.unprivileged) or os.geteuid() != 0:
            return
        gid = CONF.firecracker.jailer_gid
        for d in (state, state / "sandboxes"):
            try:
                os.chown(d, 0, gid)
                os.chmod(d, 0o750)
            except OSError:
                LOG.exception("could not open %s to the VM group %s", d, gid)

    @staticmethod
    def _pause_warm(template: dict[str, Any]) -> bool:
        """[agent] keep_warm_running: which warm VMs stay running until claimed."""
        mode = CONF.agent.keep_warm_running
        return not (mode == "all" or (mode == "public" and template.get("visibility") == "public"))

    @staticmethod
    def partition() -> tuple[int, int]:
        """vCPUs and MiB for sandboxes in the partition and dedicated capacity modes (0, 0 in shared mode).

        Placement refuses an inventory total below 1, so a partition without its slice was a provider that never
        appeared (issue #1); now it is a clear error, and dedicated mode takes the host's size by default."""
        mode = CONF.placement.capacity_mode
        if mode == "shared":
            return 0, 0
        vcpus, memory_mb = CONF.placement.partition_vcpus, CONF.placement.partition_memory_mb
        if mode == "dedicated":
            vcpus = vcpus or (os.cpu_count() or 0)
            if not memory_mb:
                with open("/proc/meminfo") as f:
                    total_kb = next(int(line.split()[1]) for line in f if line.startswith("MemTotal:"))
                memory_mb = max(0, total_kb // 1024 - CONF.placement.reserved_host_memory_mb)
        if vcpus < 1 or memory_mb < 1:
            raise ValueError(f"[placement] capacity_mode = {mode} needs partition_vcpus and partition_memory_mb "
                             f"above 0 (have {vcpus}, {memory_mb})")
        return vcpus, memory_mb

    @staticmethod
    def data_url() -> Optional[str]:
        if not CONF.agent.data_path_port:
            return None
        scheme = "https" if CONF.data_path.cert_file else "http"
        return (CONF.agent.data_path_url
                or f"{scheme}://{CONF.agent.data_path_bind}:{CONF.agent.data_path_port}")

    # -- sandbox.usage notifications (decision D14, item 3) ----------------------------------------------------
    def _usage_payload(self, sandbox_id: str, u: dict[str, Any], final: bool) -> Optional[dict[str, Any]]:
        """Totals since the claim, and the period since this sandbox's last notification (the claim for the first;
        after an agent restart, the claim again: the totals stay right, the period then covers more)."""
        with self._usage_lock:
            now = time.monotonic()
            if final:
                self._usage_finals[sandbox_id] = now
                for k in [k for k, t in self._usage_finals.items() if now - t > 7200]:
                    del self._usage_finals[k]
            elif sandbox_id in self._usage_finals or u.get("state") == "destroyed":
                # its final one went out (a run that read it before the delete), or its VM is gone and its final
                # one comes with the agent's destroy: nothing more for it (review of 8ce49a0)
                return None
            last = self._usage_last.get(sandbox_id)
            if final:
                self._usage_last.pop(sandbox_id, None)
            else:
                self._usage_last[sandbox_id] = u

        def delta(k: str) -> Optional[float]:
            now, before = u.get(k), (last or {}).get(k, 0.0)
            if now is None or before is None:
                return None
            return round(max(0.0, now - before), 3)

        return {"sandbox_id": sandbox_id, "final": final, **{k: u.get(k) for k in (
                    "project_id", "user_id", "since", "at", "state", "cpu_seconds", "paused_seconds",
                    "suspended_seconds", "wall_seconds")},
                "period": {"start": (last or {}).get("at") or u.get("since"), "end": u.get("at"),
                           "cpu_seconds": delta("cpu_seconds"), "paused_seconds": delta("paused_seconds"),
                           "suspended_seconds": delta("suspended_seconds"), "wall_seconds": delta("wall_seconds")}}

    def emit_usage(self, ctx=None) -> int:
        """One sandbox.usage notification for each claimed sandbox on this host (a warm VM has no owner and none).
        Returns how many were sent."""
        ctx = ctx or sctx.get_admin_context()
        sent = 0
        readings: list[dict[str, Any]] = []
        # the sockets on disk (process mode, also after an agent restart) and the clients held (inline mode has no
        # socket)
        with self.shims._lock:
            held = list(self.shims.clients)
        for sid in sorted(set(self.shims.live()) | set(held)):
            try:
                u = self._shim(sid).call("usage")
            except Exception as e:  # noqa: BLE001 - an owner process gone or busy: its next one, or its final one
                LOG.debug("sandbox %s: no usage this time: %s", sid, e)
                continue
            if not u:
                continue
            payload = self._usage_payload(sid, u, final=False)
            if payload is None:
                continue
            rpc.notify(ctx, "usage", payload)
            readings.append(self._usage_reading(payload))
            sent += 1
        self._record_usage(ctx, readings)
        return sent

    # readings in one cast to the conductor: about 300 bytes each, so a full host (200 sandboxes) fits in one
    USAGE_CAST_MAX = 500
    _RECORD = "record_usage"          # a queue item of the sender thread: a final reading for the conductor

    @staticmethod
    def _usage_reading(payload: dict[str, Any]) -> dict[str, Any]:
        """The totals of a sandbox.usage payload, as the conductor keeps them in the database (migration 0014)."""
        return {k: payload.get(k) for k in ("sandbox_id", "project_id", "user_id", "since", "at", "final",
                                            "cpu_seconds", "paused_seconds", "suspended_seconds", "wall_seconds")}

    def _record_usage(self, ctx, readings: list[dict[str, Any]]) -> None:
        """Usage totals to the conductor, which keeps them for GET /v1/usage (decision D14, item 3), in casts signed
        with this host's key like its reports: the conductor takes a host's readings only for sandboxes it places on
        that host. Best effort: totals are cumulative, so a lost cast is made good by the next one."""
        if self.conductor is None or not readings:
            return
        for i in range(0, len(readings), self.USAGE_CAST_MAX):
            try:
                self.conductor.record_usage(ctx, self._signed_report(
                    {"name": self.host, "usage": readings[i:i + self.USAGE_CAST_MAX]}))
            except Exception:  # noqa: BLE001
                LOG.exception("sending %d usage readings to the conductor failed; the next tick sends their totals",
                              len(readings[i:i + self.USAGE_CAST_MAX]))

    def _emit_usage_in_background(self, ctx) -> None:
        """emit_usage on a thread of its own, one run at a time (a run still going, held by a stuck owner process,
        makes this one skip; the next interval tries again)."""
        if not self._usage_running.acquire(blocking=False):
            LOG.warning("the last sandbox usage run has not ended; skipping this one")
            return

        def run() -> None:
            try:
                self.emit_usage(ctx)
            except Exception:  # noqa: BLE001
                LOG.exception("sandbox usage notifications failed")
            finally:
                self._usage_running.release()

        self._usage_thread = threading.Thread(target=run, daemon=True, name="agent-usage")
        self._usage_thread.start()

    def _final_usage(self, sandbox_id: str, answer: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """The last sandbox.usage of a sandbox, final=true, from its owner process's destroy answer (best effort: an
        owner process that was gone has nothing to say, and its earlier ones stand). The same totals go to the
        conductor for the database, from the sender thread too, and are returned for the destroy's answer."""
        u = (answer or {}).get("usage") if isinstance(answer, dict) else None
        if not u:
            with self._usage_lock:
                self._usage_last.pop(sandbox_id, None)
            return None
        payload = self._usage_payload(sandbox_id, u, final=True)
        if payload is None:                                    # pragma: no cover - a final one is always made
            return None
        self._send_later("usage", payload)
        reading = self._usage_reading(payload)
        if self.conductor is not None:
            self._send_later(self._RECORD, reading)
        return reading

    def _send_later(self, event_type: str, payload: Optional[dict[str, Any]]) -> None:
        """A notification sent from the agent's sender thread, in order, off the caller's path."""
        if payload is None:
            return
        with self._notify_cv:
            self._notify_pending += 1
            if self._notify_thread is None or not self._notify_thread.is_alive():
                self._notify_thread = threading.Thread(target=self._send_loop, daemon=True, name="agent-notify")
                self._notify_thread.start()
        self._notify_q.put((event_type, payload))

    def _send_loop(self) -> None:
        while True:
            event_type, payload = self._notify_q.get()
            try:
                if event_type == self._RECORD:
                    # signed as it is sent, not as it was queued: a broker down for a while would make it stale
                    self._record_usage(sctx.get_admin_context(), [payload])
                    continue
                rpc.notify(sctx.get_admin_context(), event_type, payload)
            except Exception:  # noqa: BLE001
                LOG.exception("sandbox %s: its %s notification failed", payload.get("sandbox_id"), event_type)
            finally:
                with self._notify_cv:
                    self._notify_pending -= 1
                    self._notify_cv.notify_all()

    def flush_notifications(self, timeout: float = 5.0) -> bool:
        """Wait until the sender thread has sent what was queued (tests, a graceful stop). False on timeout."""
        with self._notify_cv:
            return self._notify_cv.wait_for(lambda: self._notify_pending == 0, timeout)

    # after the conductor was asked to suspend a sandbox (and did not, or could not: a volume, a command running), this
    # many seconds before it is asked again ([agent] idle_suspend_s)
    IDLE_SUSPEND_RETRY_S = 300.0

    def idle_suspends(self, ctx) -> list[str]:
        """The claimed sandboxes of this host paused for [agent] idle_suspend_s or longer (their owner process's
        `paused_s`), each handed to the conductor, which suspends it to disk as the action suspend does
        (ConductorManager.idle_suspend: the row's take, the owner process, the unbook, the status). A sandbox asked
        about is not asked again for IDLE_SUSPEND_RETRY_S. Returns the sandboxes asked about.

        Only while the host's state filesystem keeps max(10 %, 2 GiB) free after the sandbox's memory is written
        (shim.core.idle_suspend_disk_short), counting what the sandboxes asked about before it in the same run will
        write: otherwise it stays paused, is checked again at the next run, and is logged once (again only after a
        run that found room for it)."""
        from sandredu.shim.core import idle_suspend_disk_short

        limit = CONF.agent.idle_suspend_s
        if not limit or self.conductor is None:
            return []
        now = time.monotonic()
        # the sockets on disk (process mode, also after an agent restart) and the clients held (inline mode has none),
        # as emit_usage reads them
        with self.shims._lock:
            held = list(self.shims.clients)
        live = set(self.shims.live()) | set(held)
        self._idle_suspend_next = {s: t for s, t in self._idle_suspend_next.items() if s in live and t > now}
        self._idle_suspend_short &= live
        asked = []
        reserved = 0                       # what the suspends asked for in this run will write
        for sid in sorted(live - set(self._idle_suspend_next)):
            try:
                st = self._shim(sid).call("status") or {}
            except Exception:  # noqa: BLE001 - one owner process that does not answer stops no other
                continue
            if st.get("state") != "paused" or (st.get("paused_s") or 0) < limit:
                continue
            mem = st.get("memory_mb")
            need = int(mem) * 1024 * 1024 if isinstance(mem, (int, float)) and mem > 0 else None
            wd = self.shims.workdir(sid)
            short = ("its owner process does not say how much memory it would write" if need is None else
                     idle_suspend_disk_short(wd if wd.is_dir() else self.shims.dir, need, reserved))
            if short:
                if sid not in self._idle_suspend_short:
                    self._idle_suspend_short.add(sid)
                    LOG.warning("sandbox %s stays paused, not suspended to disk after %s s paused: %s (logged once "
                                "while it lasts)", sid, st.get("paused_s"), short)
                continue
            self._idle_suspend_short.discard(sid)
            reserved += need
            self._idle_suspend_next[sid] = now + self.IDLE_SUSPEND_RETRY_S
            try:
                # signed as a report is: the conductor suspends only a sandbox of the host that asks
                self.conductor.idle_suspend(ctx, self._signed_report({"name": self.host, "sandbox_id": sid,
                                                                      "paused_s": st.get("paused_s")}))
            except Exception:  # noqa: BLE001
                LOG.warning("sandbox %s: asking the conductor to suspend it after %s s paused failed", sid,
                            st.get("paused_s"), exc_info=True)
                continue
            asked.append(sid)
        return asked

    # [agent] wake_suspended_on_traffic (docs/wake-on-traffic.md): how often the agent looks for the wake requests of
    # suspended sandboxes' owner processes, and how long before it hands the same sandbox to the conductor again
    TRAFFIC_WAKE_SCAN_S = 0.25
    TRAFFIC_WAKE_RETRY_S = 10.0
    # wakes for inbound traffic handed to the conductor from this host: at most this many a second, in bursts of
    # TRAFFIC_WAKE_BURST (anyone who can reach public ports can ask; each wake books, restores and costs the control
    # plane a few calls; security review of 0c97781, finding 6). The rest wait in .wake for the next look
    TRAFFIC_WAKE_RATE = 2.0
    TRAFFIC_WAKE_BURST = 10

    def traffic_wakes(self, ctx) -> list[str]:
        """The wake requests of this host's suspended sandboxes whose owner process got inbound traffic
        (<sandboxes dir>/.wake/<id>, written by Shim._on_traffic), each cast to the conductor, signed as reports are, at
        most once every TRAFFIC_WAKE_RETRY_S, oldest first, at most TRAFFIC_WAKE_RATE a second
        (ConductorManager.traffic_wake: it checks with the owner process again before it wakes anything). A request
        whose sandbox has no owner process here, or whose owner process no longer waits for a wake (a command woke it,
        a request left behind), is removed. Returns the sandboxes asked about."""
        if self.conductor is None:
            return []
        wake_dir = self.shims.dir / ".wake"
        found = []
        try:
            for e in os.scandir(wake_dir):
                try:
                    found.append((e.stat().st_mtime, e.name))
                except OSError:
                    continue
        except OSError:
            return []                      # none asked yet (the first request makes the directory)
        names = [n for _, n in sorted(found)]
        now = time.monotonic()
        self._traffic_wake_tokens = min(float(self.TRAFFIC_WAKE_BURST), self._traffic_wake_tokens +
                                        (now - self._traffic_wake_at) * self.TRAFFIC_WAKE_RATE)
        self._traffic_wake_at = now
        with self.shims._lock:
            held = set(self.shims.clients)
        # a request being written (.<id>.tmp), or a name that is nothing of sandredu's, is left alone
        seen = {n for n in names if _UUID_RE.fullmatch(n)}
        asked = []
        for sid in names:
            if sid not in seen:
                continue
            if sid not in held and not (self.shims.workdir(sid) / "shim.sock").exists():
                (wake_dir / sid).unlink(missing_ok=True)                  # its owner process is gone
                continue
            if self._traffic_wake_next.get(sid, 0.0) > now:
                continue
            if self._traffic_wake_tokens < 1.0:
                break                      # the rest at a later look
            try:
                st = self._shim(sid).call("status") or {}
            except Exception:  # noqa: BLE001 - asked again at the next look
                continue
            if st.get("state") != "suspended" or not st.get("wake_requested"):
                # a request its owner process no longer waits on (one written as a wake let go of the TAP): removed,
                # never handed on again and again (security review of 0c97781, finding 4a)
                (wake_dir / sid).unlink(missing_ok=True)
                continue
            self._traffic_wake_tokens -= 1.0
            self._traffic_wake_next[sid] = now + self.TRAFFIC_WAKE_RETRY_S
            try:
                # its kind signed with it: an idle suspend's request names the same fields
                self.conductor.traffic_wake(ctx, self._signed_report({"name": self.host, "sandbox_id": sid,
                                                                      "kind": "traffic_wake"}))
            except Exception:  # noqa: BLE001
                LOG.warning("sandbox %s: asking the conductor to wake it for inbound traffic failed", sid,
                            exc_info=True)
                continue
            asked.append(sid)
        self._traffic_wake_next = {s: t for s, t in self._traffic_wake_next.items() if s in seen}
        return asked

    # a sandbox whose owner process ended its VM itself is handed to the conductor again this often until its delete
    ENDED_RETRY_S = 30.0
    # such hand-offs from this host: at most this many a second, in bursts of ENDED_BURST. Each costs the conductor a
    # status call and a whole delete on this agent (its owner process, Neutron, Placement), and one rule can end many
    # sandboxes at once; the agent's RPC pool serves its sandboxes' calls too (review of 8d6b16a). The rest wait in
    # .ended for a later report
    ENDED_RATE = 2.0
    ENDED_BURST = 10
    # a request an owner process began to write and never finished (.<id>.tmp) is removed once this old
    ENDED_TMP_MAX_AGE_S = 3600.0

    def ended_sandboxes(self, ctx) -> list[str]:
        """The sandboxes of this host whose owner process ended its VM itself (a rule's kill, the egress proxy's:
        <sandboxes dir>/.ended/<id>, written by Shim._end_itself), each cast to the conductor, signed as reports are,
        at most once every ENDED_RETRY_S until the delete it asks for comes (ShimSupervisor.destroy removes the
        request), and at most ENDED_RATE a second in bursts of ENDED_BURST: the least recently asked first (one never
        asked before any asked again), then the oldest, so requests the conductor never resolves cannot hold every newer
        one back (review of e0181a5, finding 1). ConductorManager.sandbox_ended deletes the sandbox as the API's delete
        does, once the owner process says destroyed. Removed without asking, whatever the tokens left: a request whose
        sandbox this agent cleaned up already (its delete came: a directory the cleanup could not remove would otherwise
        be asked about every ENDED_RETRY_S for good, review of 8d6b16a), one whose owner process is gone (a dead owner
        process is cleaned up anyway), and one left half written for ENDED_TMP_MAX_AGE_S. Returns the sandboxes asked
        about."""
        if self.conductor is None:
            return []
        ended_dir = self.shims.dir / ".ended"
        found: list[tuple[float, str]] = []
        try:
            for e in os.scandir(ended_dir):
                try:
                    found.append((e.stat().st_mtime, e.name))
                except OSError:
                    continue
        except OSError:
            return []                      # none asked yet (the first request makes the directory)
        now = time.monotonic()
        self._ended_tokens = min(float(self.ENDED_BURST),
                                 self._ended_tokens + (now - self._ended_at) * self.ENDED_RATE)
        self._ended_at = now
        with self.shims._lock:
            held = set(self.shims.clients)
        stale_before = time.time() - self.ENDED_TMP_MAX_AGE_S
        # every request looked at first, without tokens: the leftovers removed and every one present kept in `seen`,
        # so a request past a break below keeps its retry time (review of e0181a5, finding 2)
        seen = set()
        due: list[tuple[float, float, str]] = []
        for mtime, name in found:
            if name.startswith(".") and name.endswith(".tmp"):
                if mtime < stale_before and _UUID_RE.fullmatch(name[1:-4]):
                    (ended_dir / name).unlink(missing_ok=True)            # its writer died before the rename
                continue                   # one being written: left alone
            if not _UUID_RE.fullmatch(name):
                continue                   # nothing of sandredu's
            sid = name
            seen.add(sid)
            if self._nothing_left(sid):
                (ended_dir / sid).unlink(missing_ok=True)                 # deleted already
                continue
            if sid not in held and not (self.shims.workdir(sid) / "shim.sock").exists():
                (ended_dir / sid).unlink(missing_ok=True)                 # its owner process is gone
                continue
            last = self._ended_next.get(sid, 0.0)
            if last > now:
                continue
            due.append((last, mtime, sid))
        asked = []
        for _last, _mtime, sid in sorted(due):    # never asked (0.0) first, then the least recently asked, the oldest
            if self._ended_tokens < 1.0:
                break                      # the rest at a later report
            self._ended_tokens -= 1.0
            self._ended_next[sid] = now + self.ENDED_RETRY_S
            try:
                self.conductor.sandbox_ended(ctx, self._signed_report({"name": self.host, "sandbox_id": sid,
                                                                       "kind": "sandbox_ended"}))
            except Exception:  # noqa: BLE001 - asked again after ENDED_RETRY_S
                LOG.warning("sandbox %s: asking the conductor to delete it (its VM ended) failed", sid, exc_info=True)
                continue
            asked.append(sid)
        self._ended_next = {s: t for s, t in self._ended_next.items() if s in seen}
        return asked

    def _traffic_wake_loop(self) -> None:
        ctx = sctx.get_admin_context()
        while not self._stop.wait(self.TRAFFIC_WAKE_SCAN_S):
            try:
                self.traffic_wakes(ctx)
            except Exception:  # noqa: BLE001
                LOG.exception("looking for wake requests of suspended sandboxes failed")

    def _idle_suspends_in_background(self, ctx) -> None:
        """idle_suspends on a thread of its own, one run at a time (the conductor's suspend calls back into this
        agent, and a run held by a slow owner process must not hold the report)."""
        if not self._idle_suspend_running.acquire(blocking=False):
            return

        def run() -> None:
            try:
                self.idle_suspends(ctx)
            except Exception:  # noqa: BLE001
                LOG.exception("the idle suspend run failed")
            finally:
                self._idle_suspend_running.release()

        threading.Thread(target=run, daemon=True, name="agent-idle-suspend").start()

    def _long_retention_in_background(self) -> None:
        """The long event retention ([agent] long_retention_projects), every 600 s with the prune: the short
        archive's past days swept for logs of listed projects the destroy did not move (eventlog.route_long: a
        sandbox its own rule ended, logs from before this release or before their project was listed), then logs past
        long_retention_full_days replaced by their summaries and days past long_retention_days deleted
        (eventlog.retain_long). In a daemon thread: a summary reads its whole log, the report is the host's heartbeat,
        and the agent's shutdown (drain) does not wait for it. Runs while logs are kept even with the list emptied, so
        what was kept still goes on schedule; with neither, nothing at all."""
        from sandredu.shim import eventlog

        projects = list(CONF.agent.long_retention_projects or [])
        try:
            if not projects and not (self.shims.dir / eventlog.LONG_ARCHIVE_DIR).is_dir():
                return
        except OSError:
            LOG.exception("could not look for the long event retention's archive")
            return
        if not self._long_retention_running.acquire(blocking=False):
            return

        def unread(path: pathlib.Path, e: Exception) -> None:
            LOG.error("could not read the event log %s to see whether it is a listed project's (tried again in "
                      "600 s): %s", path, e)

        def failed(path: pathlib.Path, e: Exception) -> None:
            LOG.error("could not summarise the event log %s (kept in full, tried again in 600 s): %s", path, e)

        def run() -> None:
            try:
                if projects:
                    moved = eventlog.route_long(self.shims.dir, projects, seen=self._long_routed, on_error=unread)
                    if moved:
                        LOG.info("moved %d event logs of %s to the long retention", moved, ",".join(projects))
                out = eventlog.retain_long(self.shims.dir, CONF.agent.long_retention_full_days * eventlog.DAY_S,
                                           CONF.agent.long_retention_days * eventlog.DAY_S, on_error=failed)
                if any(out.values()):
                    LOG.info("long event retention: %s", out)
            except Exception:  # noqa: BLE001 - tried again at the next prune
                LOG.exception("the long event retention run failed")
            finally:
                self._long_retention_running.release()

        try:
            t = threading.Thread(target=run, daemon=True, name="agent-event-retention")
            self._long_retention_thread = t
            t.start()
        except Exception:  # noqa: BLE001 - no thread to be had now: the report goes on, the next prune tries again
            self._long_retention_running.release()
            LOG.exception("could not start the long event retention run")

    @staticmethod
    def sandboxes_cpus() -> float:
        """The CPUs all sandboxes on this host may use together: [agent] sandboxes_cpu_share of its CPU threads
        (os.cpu_count()); 0 for no cap (decision D24)."""
        share = float(CONF.agent.sandboxes_cpu_share or 0)
        return round(share * (os.cpu_count() or 1), 3) if share > 0 else 0.0

    def _send_cpu_cap(self, vmm) -> None:
        """Tell sandredu-vmm the cap on all sandboxes together, at every report, as the standby size: set on the vmm's
        command line or in a configuration of its own, a change would make Kolla restart the vmm, which ends every
        sandbox on the host. Its answer, the cap in effect, goes into the report's capacity. Never raises: a vmm from
        before the cap answers "unknown op" during a rollout, logged once (a warning only when a cap is asked), and
        any other problem is logged once until it changes or a call succeeds."""
        cpus = self.sandboxes_cpus()
        try:
            got = vmm.call("cpu_cap", cpus=cpus)
        except Exception as e:  # noqa: BLE001 - the report goes on; the next one asks again
            self._sandboxes_cpu_max = None
            old = isinstance(e, RuntimeError) and "unknown op" in str(e)
            problem = ("sandredu-vmm on this host is older than the sandboxes' CPU cap ([agent] sandboxes_cpu_share): "
                       "it is not set until the vmm runs this release" if old else f"vmm cpu_cap: {e}")
            if problem != self._cpu_cap_problem:
                self._cpu_cap_problem = problem
                (LOG.debug if old and not cpus else LOG.warning)("%s", problem)
            return
        cap = got.get("cpu_max") if isinstance(got, dict) else None
        cap = cap if isinstance(cap, str) else None
        if cap != self._sandboxes_cpu_max or self._cpu_cap_problem is not None:
            LOG.info("the sandboxes' CPU cap on %s: %s (asked for %s)", self.host, cap,
                     f"{cpus} CPUs" if cpus else "none")
        self._cpu_cap_problem = None
        self._sandboxes_cpu_max = cap

    def report(self) -> None:
        ctx = sctx.get_admin_context()
        if CONF.agent.usage_interval_s and time.monotonic() - self._usage_at >= CONF.agent.usage_interval_s:
            self._usage_at = time.monotonic()
            self._emit_usage_in_background(ctx)
        if CONF.agent.idle_suspend_s:
            self._idle_suspends_in_background(ctx)
        pool = self.network.pool if self.network is not None else None
        net = CONF.neutron.sandbox_network_id
        if pool is not None and net and pool.count(net) < pool.size:
            pool.fill_async(net)
        if time.monotonic() - self._pruned_at > 600:
            self._pruned_at = time.monotonic()
            self._long_retention_in_background()
            if CONF.agent.events_retention_hours:
                try:
                    removed = self.shims.prune(CONF.agent.events_retention_hours * 3600)
                    if any(removed.values()):
                        LOG.info("pruned old sandbox files: %s", removed)
                except Exception:  # noqa: BLE001
                    LOG.exception("pruning old sandbox files failed")
            # orphan jails and cgroups, whatever the event retention (events_retention_hours = 0 stopped this too)
            self._gc_engines(set(self.shims.live()))
        if self.placement is not None and (not self.rp or
                                           time.monotonic() - self._rp_at > CONF.placement.heal_interval):
            from sandredu.placement import client as pclient
            try:
                vcpus, memory_mb = self.partition()
                self._rp_at = time.monotonic()
                first = not self.rp
                self.rp = pclient.report_host(self.placement, self.host, CONF.placement.capacity_mode,
                                              list(self.engines), self.fingerprints(), CONF.agent.disk_gb,
                                              CONF.agent.max_sandboxes, partition_vcpus=vcpus,
                                              partition_memory_mb=memory_mb)
                if first:
                    LOG.info("placement providers for %s: %s", self.host, self.rp)
            except Exception:  # noqa: BLE001
                LOG.exception("placement report failed; will retry")
        self._prune_cleanups()
        self._retry_failed_cleanups()
        if self.network is not None:
            try:
                self.network.retry_failed_deletes()
            except Exception:  # noqa: BLE001
                LOG.exception("retrying failed port deletes failed")
            try:
                for sid in self.network.moves_due():
                    self._sweep_moves_in_background(sid)
            except Exception:  # noqa: BLE001
                LOG.exception("sweeping the networks of failed moves failed")
        try:
            # an error here skipped the report, and the host looked down after a few (sixth review)
            for sid in self.shims.reap():
                LOG.warning("owner process of %s exited", sid)
            for sid in self.shims.dead():
                if self._nothing_left(sid):
                    continue        # a directory its cleanup could not remove, warned about once by the destroy
                LOG.warning("owner process of %s does not answer (vmm restart or crash); cleaning up", sid)
                self._cleanup_in_background(sid, "owner process gone")
        except Exception:  # noqa: BLE001
            LOG.exception("checking owner processes failed")
        try:
            # sandboxes a rule or the egress proxy ended: deleted, not kept booked until they expire
            self.ended_sandboxes(ctx)
        except Exception:  # noqa: BLE001
            LOG.exception("asking for the deletes of sandboxes that ended themselves failed")
        if CONF.agent.shim_mode == "process" and CONF.agent.shim_launcher == "vmm":
            try:
                from sandredu.vmm.server import VMMClient
                vmm = VMMClient(CONF.agent.vmm_socket)
                shims = vmm.call("list")["shims"]
                try:
                    # set here, not on the vmm's command line: a changed command makes Kolla restart the vmm, which
                    # ends every sandbox on the host (ninth review). The vmm keeps it until it restarts. After the
                    # list, so a vmm that does not answer costs one timeout, not two (tenth review).
                    vmm.call("standby", size=CONF.agent.vmm_standby)
                except RuntimeError as e:
                    (LOG.debug if "unknown op" in str(e) else LOG.warning)("vmm standby: %s", e)  # an older vmm: debug
                except Exception as e:  # noqa: BLE001
                    LOG.warning("vmm standby: %s", e)
                self._send_cpu_cap(vmm)
                for sh in shims:
                    if sh["alive"]:
                        continue
                    if self.shims.is_saved(sh["sandbox_id"]):
                        continue            # saved for the host's maintenance: it ended on purpose (decision D20)
                    if self._move_marker(sh["sandbox_id"], self.MOVE_IN).exists():
                        # a take or a discard of it runs here (decision D26): the exit is an older owner process's (a
                        # rolled-back move's), and the take or discard owns what is here (third review, 4)
                        continue
                    if self._nothing_left(sh["sandbox_id"]) or self._cleaning_up(sh["sandbox_id"]):
                        # it exited because this agent destroyed it, or is destroying it now
                        LOG.debug("owner process of %s exited after its destroy", sh["sandbox_id"])
                        continue
                    LOG.warning("owner process of %s exited (rc %s)", sh["sandbox_id"], sh["returncode"])
                    self._cleanup_in_background(sh["sandbox_id"], "owner process exited")
            except Exception:  # noqa: BLE001
                LOG.exception("vmm list failed")
        if self._maintenance:
            self._restore_when_due()
        self._settle_old_moves()
        if self.conductor is not None:
            from sandredu.shim.core import disk_totals

            self.conductor.report_host(ctx, self._signed_report({
                "name": self.host, "engines": list(self.engines), "fingerprints": self.fingerprints(),
                "compute_rp_uuid": self.rp.get("root"), "sandredu_rp_uuid": self.rp.get("child"),
                "capacity": {"disk_gb": CONF.agent.disk_gb, "slots": CONF.agent.max_sandboxes,
                             "mode": CONF.placement.capacity_mode,
                             # Cinder volumes a sandbox of each engine can have here: the API checks creates by it
                             "volume_slots": {n: e.capabilities().volumes for n, e in self.engines.items()},
                             # the state filesystem, where sandboxes' disks and suspends are written, as the idle
                             # suspend's check reads it (GET /v1/hosts shows it as state_disk)
                             "state_disk": disk_totals(self.shims.dir),
                             # moves warm VMs onto networks of their owners at their claims (docs/warm-networks.md)
                             "network_attach": self._can_attach(),
                             # builds warm VMs already on projects' networks and hands one only to a claim of its
                             # project that asks for it ([seam] warm_on_networks, docs/warm-networks.md section 11)
                             "warm_on_networks": bool(CONF.agent.network_enabled and self.network is not None),
                             # moves between hosts (decision D26), over TLS only (decision D28): sends one with a TLS
                             # listener, takes one with a CA to check the other host's certificate. Not reported by an
                             # agent from before, which is never picked
                             "moves": {"offer": bool(CONF.data_path.cert_file and CONF.data_path.key_file),
                                       "take": bool(CONF.data_path.ca_file)},
                             # serves direct command endpoints on this port (docs/direct.md); 0: none. The API asks
                             # for one only on a host that reports a port, so an agent from before is never asked
                             "direct_port": self._direct_port(),
                             # direct pause and resume (docs/direct-pause-resume.md): the operations its owner
                             # processes serve at those endpoints, and that this agent hands leases and revokes on. The
                             # API asks for them, and sends leases, only to a host that reports them
                             "direct_ops": ["pause", "resume"] if self._direct_port() else [],
                             # runs a create's first command inside its claim (first_exec, common/firstexec.py): the
                             # API passes it only to an agent that reports it, and runs it apart for any other
                             "claim_exec": True,
                             # saved for the host's maintenance and not restored yet (decision D20; GET /v1/hosts)
                             "saved_sandboxes": len(self.shims.saved()), "maintenance": bool(self._maintenance),
                             # the cap on all sandboxes together in effect ([agent] sandboxes_cpu_share, decision
                             # D24): the VMs' parent cgroup's cpu.max, "max 100000" for none; null while not known
                             "sandboxes_cpu_max": self._sandboxes_cpu_max},
                "snapshots": self.templates.list_snapshots(), "data_url": self.data_url(),
                "user_snapshots": self.user_snapshots_for_report(),
                "live": self._live_for_report()}))

    def _live_for_report(self) -> list[str]:
        """Sandboxes with an owner process, and those being started: a report built while a start ran made the
        conductor mark the new sandbox gone (error) when the report reached it after the sandbox went live (second
        review of 2026-11-07)."""
        with self._cleanups_lock:
            # taken before the scan: a start that ends during the scan is then in one list or the other (third
            # review of 2026-11-07; read after the scan, it was in neither)
            starting = set(self._starting)
        # and those saved for the host's maintenance (decision D20): live, only not running now; the conductor would
        # mark them error after two reports without them
        return sorted(set(self.shims.live(check=True)) | starting | set(self.shims.saved()))

    def _signed_report(self, report: dict[str, Any]) -> dict[str, Any]:
        """The report in the JSON form it travels in, signed with this host's key: the conductor takes a host's
        `live` list and `data_url` only from that host (issue #11). Unsigned when no key is configured."""
        from sandredu.agent.datapath import agent_keys
        from sandredu.common.datapath import report_signature

        report = json.loads(json.dumps(report, default=str))
        own, _ = agent_keys(self.host)
        if own:
            report["signed_at"] = time.time()
            report["sig"] = report_signature(own, report)
        return report

    def startup(self) -> None:
        """Before serving: forget owner processes that died (container restart, crash) and clean what they left."""
        if CONF.agent.shim_mode == "process" and CONF.agent.shim_launcher == "vmm" and \
                not os.path.exists(CONF.agent.vmm_socket):
            # the vmm takes --socket on its command line and reads no configuration (issue #7): a moved state_path
            # changes [agent] vmm_socket but not the vmm's socket
            LOG.error("[agent] vmm_socket %s does not exist: is sandredu-vmm running, and is its --socket the same "
                      "path? (after moving state_path, set both)", CONF.agent.vmm_socket)
        saved = set(self.shims.saved())             # those of a move too: kept from every collection below
        self._maintenance = bool(self._saved_for_maintenance())
        # saved for a maintenance (decision D20): live for every collection below, their files and network kept for
        # the restore
        live = set(saved)
        for sid in self.shims.live():
            if sid in saved:
                continue
            try:
                self.shims.client(sid).call("status")
                live.add(sid)
            except (ShimError, OSError):
                try:
                    self.shims.destroy(sid, reason="owner process gone at agent start")
                except ShimError as e:
                    # the vmm did not answer: recorded, so the report loop tries again (ninth review: nothing did)
                    LOG.warning("cleaning up after %s at agent start: %s", sid, e)
                    with self._cleanups_lock:
                        now = time.monotonic()
                        self._cleanup_failed[sid] = (now, now)
        if self.network is not None:
            LOG.info("startup garbage collection: %s", self.network.garbage_collect(live))
            if self.network.pool is not None:
                try:
                    LOG.info("port pool: %s", self.network.pool.adopt(self.network.ports_in_use()))
                except Exception:  # noqa: BLE001
                    LOG.exception("port pool adoption failed")
            try:
                pruned = self.network.prune_parked()
                if pruned:
                    LOG.info("parked interfaces removed at start: %d", pruned)
            except Exception:  # noqa: BLE001
                LOG.exception("pruning parked interfaces failed")
        self._gc_engines(live)
        try:
            n = self.volumes.garbage_collect(live)
            if n:
                LOG.info("startup: released %d volumes of sandboxes that are gone", n)
        except Exception:  # noqa: BLE001
            LOG.exception("volume garbage collection failed")
        # what it could not let go of yet (Cinder or Keystone not up after a reboot, a disconnect that failed) is a
        # failed cleanup, which the report loop tries again (fourth review of the volume commits: it waited for the
        # next agent start, the volume held in Cinder meanwhile)
        left = [sid for sid in self.volumes.sandbox_ids() if sid not in live]
        if left:
            with self._cleanups_lock:
                now = time.monotonic()
                for sid in left:
                    self._cleanup_failed.setdefault(sid, (now, now))
        LOG.info("startup: %d live sandboxes re-attached, %d saved for a maintenance", len(live) - len(saved),
                 len(saved))
        if saved:
            self._restore_when_due()

    def _gc_engines(self, live: set[str]) -> None:
        for name, eng in self.engines.items():
            try:
                n = eng.garbage_collect(live)
                if n:
                    LOG.info("engine %s: removed %d leftovers of gone VMs", name, n)
            except Exception:  # noqa: BLE001
                LOG.exception("engine %s garbage collection failed", name)

    def run_periodic(self) -> None:
        def loop():
            while not self._stop.is_set():
                try:
                    self.report()
                except Exception:  # noqa: BLE001
                    LOG.exception("agent report failed")
                self._stop.wait(CONF.agent.report_interval)
        threading.Thread(target=loop, daemon=True, name="agent-report").start()
        # endpoints of owner processes that outlived the agent, stopped when the setting no longer names their port
        threading.Thread(target=self._direct_sweep, daemon=True, name="agent-direct-sweep").start()
        # whatever [agent] wake_suspended_on_traffic says now: an owner process started while it was on still asks
        threading.Thread(target=self._traffic_wake_loop, daemon=True, name="agent-traffic-wake").start()

    def stop(self) -> None:
        self._stop.set()
        # queued cleanups are dropped (the next start's garbage collection finds what they would have done); running
        # ones end on their own, on daemon threads that do not hold the process's exit
        self._cleanup_pool.stop()

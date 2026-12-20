"""Client side of the agent API (used by sandredu-api and sandredu-conductor).

Control calls go over oslo.messaging RPC. With `[api] data_path = direct`, the calls on a sandbox's critical path
(claim, exec, files, actions, events) go over the agent's signed HTTP data path instead (P14), falling back to RPC
when the agent advertises no data path or cannot be connected to.

A call that would go over RPC to a host whose agent stopped reporting ([conductor] host_down_after_s) fails fast
with AgentUnavailable (503) instead of waiting for the RPC timeout, once a short status call confirms that the agent
does not answer. "Stopped reporting" only means no conductor accepted a report: a backlog in the conductors, a
report dropped for clock skew or an agent stuck in its report loop look the same while the agent serves calls
(review of 2026-11-07), and those calls must go on. The data path is still tried first, so a RabbitMQ outage
(reports fail, the agents run) does not stop calls that can go direct.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from sandredu.common import reqtimer, rpc
from sandredu.conf import CONF

LOG = logging.getLogger(__name__)

PROBE_TIMEOUT_S = 5          # the status call that confirms an agent is gone
PROBE_TTL_S = 15.0           # how long its answer is reused for that host
_probes: dict[str, tuple[float, bool]] = {}
_probes_lock = threading.Lock()
_probe_locks: dict[str, threading.Lock] = {}    # one probe per host at a time; the others wait for its answer


class AgentAPI:
    def __init__(self, timeout: Optional[int] = None):
        self.timeout = timeout
        self._dp = None

    def _c(self, host: str, timeout: Optional[float] = None, retry: Optional[int] = None):
        return rpc.get_client(rpc.AGENT_TOPIC, server=host, timeout=timeout or self.timeout, retry=retry)

    # A claim whose host's data path refuses the connection waits this long for RPC, not the full RPC timeout: a host
    # that just died answers neither, and the create waited 60 s before it went cold (review for issue #14). The
    # claim's own [api] warm_claim_timeout_s bounds it further when it is shorter.
    CLAIM_RPC_FALLBACK_S = 10
    # a sandbox read's live byte count (net_bytes): a file read in the owner process; a read waits no longer for it
    NET_BYTES_RPC_S = 3

    def _call(self, ctx, host: str, method: str, timeout: Optional[float] = None,
              fallback_timeout: Optional[float] = None, **kw: Any) -> Any:
        # this request's time in calls to agents, by method (reqtimer.py)
        with reqtimer.phase("agent", method):
            return self._call_untimed(ctx, host, method, timeout=timeout, fallback_timeout=fallback_timeout, **kw)

    def _call_untimed(self, ctx, host: str, method: str, timeout: Optional[float] = None,
                      fallback_timeout: Optional[float] = None, **kw: Any) -> Any:
        if CONF.api.data_path == "direct" and CONF.data_path.secret:
            from sandredu.agent import datapath_client as dpc
            from sandredu.common import context as sctx

            url = dpc.agent_url(sctx.get_admin_context(), host)
            if url:
                if self._dp is None:
                    self._dp = dpc.DataPathClient(CONF.data_path.secret, CONF.data_path.connect_timeout,
                                                  ca_file=CONF.data_path.ca_file or None)
                from sandredu.common.datapath import derive_host_key
                try:
                    # signed with that host's own key: agents hold only theirs (issue #11)
                    return self._dp.call(url, method, ctx, kw,
                                         timeout=float(timeout or self.timeout or CONF.api.rpc_timeout),
                                         secret=derive_host_key(CONF.data_path.secret, host))
                except dpc.ConnectFailed as e:
                    self._check_up(host, f"its data path refused the connection: {e}")
                    LOG.warning("data path of %s unreachable (%s); using RPC", host, e)
                    return self._c(host, timeout=fallback_timeout or timeout).call(ctx, method, **kw)
        self._check_up(host)
        return self._c(host, timeout=timeout).call(ctx, method, **kw)

    def _check_up(self, host: str, why: str = "") -> None:
        """AgentUnavailable when the host's agent has not reported within [conductor] host_down_after_s and does
        not answer a status call within PROBE_TIMEOUT_S: an RPC call to it would only wait for its timeout (60 s by
        default) and then answer 504."""
        from sandredu.common import context as sctx
        from sandredu.common import exception, hoststate

        age = hoststate.down_for(sctx.get_admin_context(), host)
        if age is None or self._answers(host, age):
            return
        # the host's name and its data path's address on a later line: the answer and a fault carry the first line
        # only, to members too (P30)
        raise exception.AgentUnavailable(
            reason=f"its host has not reported for {age:.0f} s and its agent does not answer",
            details=f"host {host}, [conductor] host_down_after_s {CONF.conductor.host_down_after_s}"
                    + (f"; {why}" if why else ""))

    def _answers(self, host: str, age: float) -> bool:
        """Does the host's agent answer a status call within PROBE_TIMEOUT_S? Asked at most once per PROBE_TTL_S
        per host and process."""
        from sandredu.common import context as sctx

        with _probes_lock:
            hit = _probes.get(host)
            lock = _probe_locks.setdefault(host, threading.Lock())
        if hit is not None and time.monotonic() - hit[0] < PROBE_TTL_S:
            return hit[1]
        with lock:
            with _probes_lock:                       # answered while this call waited for the lock
                hit = _probes.get(host)
            if hit is not None and time.monotonic() - hit[0] < PROBE_TTL_S:
                return hit[1]
            try:
                # retry=0: with the broker down the send fails at once instead of retrying until it is back
                # (second review of 2026-11-07); the timeout bounds only the wait for the reply
                self._c(host, timeout=PROBE_TIMEOUT_S, retry=0).call(sctx.get_admin_context(), "status")
                ok = True
            except Exception:  # noqa: BLE001 - a timeout, RabbitMQ down: the agent cannot be reached either way
                ok = False
            with _probes_lock:
                _probes[host] = (time.monotonic(), ok)
        if ok:
            LOG.warning("host %s has not reported for %.0f s, but its agent answers: its reports are not getting "
                        "through (conductors, clock, the agent's report loop)", host, age)
        return ok

    def prune_templates(self, ctx, host: str, active_ids: list[str], active_images: Optional[list[str]] = None) -> None:
        self._c(host).cast(ctx, "prune_templates", active_ids=active_ids, active_images=active_images)

    def fill_warm(self, ctx, host: str, sandbox: dict[str, Any], template: dict[str, Any]) -> None:
        self._c(host).cast(ctx, "fill_warm", sandbox=sandbox, template=template)

    def build_sandbox(self, ctx, host: str, sandbox: dict, template: dict, owner: dict, env=None,
                      timeout: float = 300) -> dict:
        return self._c(host, timeout=timeout).call(ctx, "build_sandbox", sandbox=sandbox, template=template,
                                                    owner=owner, env=env)

    def claim(self, ctx, host: str, sandbox_id: str, owner: dict, env=None, request_id=None, rules=None,
              idle_pause_s=None, disk_gb=None, net=None, net_rate_mbit=None, preplugged=None, direct=None,
              first_exec=None) -> dict:
        kw: dict[str, Any] = {"sandbox_id": sandbox_id, "owner": owner, "env": env, "request_id": request_id,
                              "rules": rules}
        if idle_pause_s is not None:      # older agents do not take these
            kw["idle_pause_s"] = idle_pause_s
        if disk_gb is not None:
            kw["disk_gb"] = disk_gb
        if net is not None:               # after attach_network, only to agents that report network_attach
            kw["net"] = net
        if net_rate_mbit is not None:     # an older agent refuses the claim (unknown argument): never uncapped
            kw["net_rate_mbit"] = net_rate_mbit
        if preplugged is not None:        # a VM already on the owner's network ([seam] warm_on_networks): only to
            kw["preplugged"] = preplugged  # agents that report warm_on_networks, which check it (_hand_over)
        if direct is not None:            # only to agents that report a direct_port (docs/direct.md)
            kw["direct"] = direct
        # a warm claim takes milliseconds; a stuck one waited [api] rpc_timeout (60 s) before the create went cold
        timeout = CONF.api.warm_claim_timeout_s
        fallback = min(self.CLAIM_RPC_FALLBACK_S, timeout)
        if first_exec is not None:        # only to agents that report claim_exec (common/firstexec.py)
            kw["first_exec"] = first_exec
            # the command runs inside the claim, bounded by its own timeout_ms in the owner process: the claim waits
            # what an exec of it waits (exec, below), so a command never turns a claim that handed the VM over into one
            # that timed out, and the agent's wait for the owner process (ShimClient.wait_s) nests inside it as for an
            # exec (release review of 5 Dec 2026, M1)
            more = self.exec_wait_s(int(first_exec.get("timeout_ms") or CONF.api.default_exec_timeout_ms))
            timeout, fallback = timeout + more, fallback + more
        return self._call(ctx, host, "claim", timeout=timeout, fallback_timeout=fallback, **kw)

    def attach_network(self, ctx, host: str, sandbox_id: str, network: dict) -> dict:
        """A claimed warm VM moved onto a port of its owner's network before its claim (docs/warm-networks.md, section
        5a), under its own bound, [api] warm_network_attach_timeout_s: Neutron's port create and OVN's install (up to
        30 s) never count against the claim's [api] warm_claim_timeout_s. Only to agents that report network_attach."""
        timeout = CONF.api.warm_network_attach_timeout_s
        return self._call(ctx, host, "attach_network", timeout=timeout, fallback_timeout=timeout,
                          sandbox_id=sandbox_id, network=network)

    @staticmethod
    def exec_wait_s(timeout_ms: int) -> int:
        """How long the API waits for an exec of `timeout_ms`: its deadline (the guest kills the command then) plus a
        margin. A claim that carries a create's first command waits this much more (claim)."""
        return int(timeout_ms / 1000) + 30

    def exec(self, ctx, host: str, sandbox_id: str, **kw: Any) -> dict:
        timeout = None
        if kw.get("timeout_ms"):
            timeout = self.exec_wait_s(kw["timeout_ms"])
        return self._call(ctx, host, "exec", timeout=timeout, sandbox_id=sandbox_id, **kw)

    def exec_start(self, ctx, host: str, sandbox_id: str, **kw: Any) -> dict:
        return self._call(ctx, host, "exec_start", sandbox_id=sandbox_id, **kw)

    def exec_get(self, ctx, host: str, sandbox_id: str, exec_id: str, **kw: Any) -> dict:
        # a long poll waits up to wait_ms in the owner process
        timeout = int((kw.get("wait_ms") or 0) / 1000) + 30
        return self._call(ctx, host, "exec_get", timeout=timeout, sandbox_id=sandbox_id, exec_id=exec_id, **kw)

    def exec_list(self, ctx, host: str, sandbox_id: str) -> dict:
        return self._call(ctx, host, "exec_list", sandbox_id=sandbox_id)

    def exec_kill(self, ctx, host: str, sandbox_id: str, exec_id: str, signal: str = "KILL") -> dict:
        return self._call(ctx, host, "exec_kill", sandbox_id=sandbox_id, exec_id=exec_id, signal=signal)

    def write_file(self, ctx, host: str, sandbox_id: str, path: str, data_b64: str, mode=None) -> dict:
        return self._call(ctx, host, "write_file", sandbox_id=sandbox_id, path=path, data_b64=data_b64, mode=mode)

    def write_file_part(self, ctx, host: str, sandbox_id: str, path: str, data_b64: str, offset: int) -> dict:
        # an agent older than writes in parts answers "no method" (data path) or NoSuchMethod (RPC): the API says 501
        return self._call(ctx, host, "write_file_part", sandbox_id=sandbox_id, path=path, data_b64=data_b64,
                          offset=int(offset))

    def read_file(self, ctx, host: str, sandbox_id: str, path: str, max_bytes=None, offset=None) -> dict:
        kw: dict[str, Any] = {"sandbox_id": sandbox_id, "path": path, "max_bytes": max_bytes}
        if offset:                       # agents older than ranged reads do not take it
            kw["offset"] = offset
        return self._call(ctx, host, "read_file", **kw)

    def action(self, ctx, host: str, sandbox_id: str, action: str, reason: Optional[str] = None, **more: Any) -> dict:
        # a suspend writes the VM's memory as a snapshot does, and a resume may wait for one under way to end
        # (decision D14, item 4): those wait as long as a snapshot's call, longer than the agent waits. `reason`: what
        # woke a suspended sandbox (its event log says it), sent only when given (agents before it take **kw); `more`:
        # the action's own fields (egress_rules: rules, request_id, by)
        timeout = max(CONF.api.create_timeout, self.SNAPSHOT_RPC_S) if action in ("suspend", "resume") else None
        fallback = None
        if action == "net_bytes":
            timeout = fallback = self.NET_BYTES_RPC_S
        kw = {"reason": reason} if reason else {}
        return self._call(ctx, host, "action", timeout=timeout, fallback_timeout=fallback, sandbox_id=sandbox_id,
                          action=action, **kw, **more)

    def events(self, ctx, host: str, sandbox_id: str, since_seq: int = 0, limit: int = 1000,
               kinds: Optional[list] = None, with_direct: bool = False) -> Any:
        """`kinds` and `with_direct` (docs/direct-pause-resume.md, section 9): only to agents that report direct_ops,
        which then answer {"events", "direct", "scanned_to"}; others take neither and answer the list."""
        kw: dict[str, Any] = {}
        if with_direct:
            kw["with_direct"] = True
        if kinds:
            kw["kinds"] = list(kinds)
        return self._call(ctx, host, "events", sandbox_id=sandbox_id, since_seq=since_seq, limit=limit, **kw)

    # The lease channel's API to agent hop (docs/direct-pause-resume.md, 7.1): the agent bounds each owner process at
    # 1 s and calls at most 8 at once, so a host's call ends well within this
    DIRECT_LEASES_S = 10

    def direct_leases(self, ctx, host: str, epoch: int, sent_at_ms: int, items: list) -> dict:
        """Lease items for sandboxes of `host`, only to an agent that reports direct_ops: data path first (signed with
        that host's key, with its nonce and clock check), RPC when it cannot be reached."""
        return self._call(ctx, host, "direct_leases", timeout=self.DIRECT_LEASES_S,
                          fallback_timeout=self.DIRECT_LEASES_S, epoch=epoch, sent_at_ms=sent_at_ms, items=items)

    # Volumes of a running sandbox (docs/volumes.md): control calls over RPC only, given as long as a create (the
    # attach connects the host to the volume and may format it in the guest)
    def volume_attach(self, ctx, host: str, sandbox_id: str, volume_id: str, mount_path: str,
                      format: bool = True) -> dict:  # noqa: A002 - the API's field name
        self._check_up(host)
        return self._c(host, timeout=CONF.api.create_timeout).call(ctx, "volume_attach", sandbox_id=sandbox_id,
                                                                    volume_id=volume_id, mount_path=mount_path,
                                                                    format=format)

    def volume_detach(self, ctx, host: str, sandbox_id: str, volume_id: str, force: bool = False) -> dict:
        self._check_up(host)
        return self._c(host, timeout=CONF.api.create_timeout).call(ctx, "volume_detach", sandbox_id=sandbox_id,
                                                                    volume_id=volume_id, force=force)

    def resize(self, ctx, host: str, sandbox_id: str, vcpus: int, memory_mb: int) -> dict:
        """Elastic sandboxes (docs/elastic.md): the guest plugs or gives back memory, given as long as a create."""
        self._check_up(host)
        return self._c(host, timeout=CONF.api.create_timeout).call(ctx, "resize", sandbox_id=sandbox_id, vcpus=vcpus,
                                                                    memory_mb=memory_mb)

    def volume_list(self, ctx, host: str, sandbox_id: str, volume_id: Optional[str] = None) -> dict:
        return self._c(host, timeout=10).call(ctx, "volume_list", sandbox_id=sandbox_id, volume_id=volume_id)

    # A snapshot's call waits longer than the agent waits for its owner process (shim/client.py SNAPSHOT_WAIT_S), so
    # the API never gives up on a snapshot the agent still takes and leaves its files there (review of d3b45e6, finding
    # 3: the call waited a create's 60 s, the agent 120 s)
    SNAPSHOT_RPC_S = 600

    def snapshot_sandbox(self, ctx, host: str, sandbox_id: str, snapshot_id: str) -> dict:
        """User snapshots (decision D14): the sandbox's memory and disks written on its host; the VM pauses while its
        memory is written and its scratch disk copied."""
        self._check_up(host)
        return self._c(host, timeout=max(CONF.api.create_timeout, self.SNAPSHOT_RPC_S)).call(
            ctx, "snapshot_sandbox", sandbox_id=sandbox_id, snapshot_id=snapshot_id)

    def delete_snapshot(self, ctx, host: str, snapshot_id: str) -> dict:
        self._check_up(host)
        return self._c(host, timeout=60).call(ctx, "delete_snapshot", snapshot_id=snapshot_id)

    def delete_snapshot_async(self, ctx, host: str, snapshot_id: str) -> None:
        """The files of a snapshot whose row is gone, removed when the agent gets to it (a failed snapshot, an orphan a
        host reported): a cast, so a host that is down holds up nothing."""
        self._c(host).cast(ctx, "delete_snapshot", snapshot_id=snapshot_id)

    def destroy(self, ctx, host: str, sandbox_id: str, reason: str = "api") -> dict:
        # a host that stopped reporting destroys the VM itself when it reports again (ConductorManager.report_host)
        self._check_up(host)
        return self._c(host).call(ctx, "destroy", sandbox_id=sandbox_id, reason=reason)

    def status(self, ctx, host: str) -> dict:
        return self._c(host, timeout=10).call(ctx, "status")

    def mark_no_end(self, ctx, host: str, sandbox_ids: list[str]) -> None:
        """The host's sandboxes with no end, whose live logs go into day parts (P39). A cast: an agent from before
        drops it with an error in its log, and its sandboxes' logs stay whole."""
        self._c(host).cast(ctx, "mark_no_end", sandbox_ids=sandbox_ids)

    # A host's maintenance (decision D20): its sandboxes saved before, restored after; as long as it takes
    def save_sandboxes(self, ctx, host: str, wait_s: float = 30.0, timeout: float = 3600) -> dict:
        self._check_up(host)
        return self._c(host, timeout=timeout).call(ctx, "save_sandboxes", wait_s=wait_s)

    # moves between hosts (decision D26): the conductor calls them over RPC only, never over the data path
    MOVE_OFFER_RPC_S = 600       # a save writes the VM's memory, as a suspend does (SNAPSHOT_RPC_S)
    MOVE_TAKE_RPC_S = 3000       # the pull of the memory and disks, then a restore (moves.OFFER_TTL_S as long)
    MOVE_RPC_S = 600             # an abort restores the sandbox on its old host

    def move_offer(self, ctx, host: str, sandbox_id: str, move_id: str, token_hash: str,
                   wait_s: float = 30.0) -> dict:
        # the token's hash only: no secret crosses RPC (review of the moves, finding 7)
        return self._c(host, timeout=self.MOVE_OFFER_RPC_S).call(ctx, "move_offer", sandbox_id=sandbox_id,
                                                                 move_id=move_id, token_hash=token_hash, wait_s=wait_s)

    def move_take(self, ctx, host: str, sandbox_id: str, move_id: str, source_url: str) -> dict:
        # the new host makes the token from its own key
        return self._c(host, timeout=self.MOVE_TAKE_RPC_S).call(ctx, "move_take", sandbox_id=sandbox_id,
                                                                move_id=move_id, source_url=source_url)

    def move_discard(self, ctx, host: str, sandbox_id: str, move_id: str) -> dict:
        return self._c(host, timeout=self.MOVE_RPC_S).call(ctx, "move_discard", sandbox_id=sandbox_id, move_id=move_id)

    def move_settle(self, ctx, host: str, sandbox_id: str, move_id: str) -> dict:
        return self._c(host, timeout=60).call(ctx, "move_settle", sandbox_id=sandbox_id, move_id=move_id)

    def move_release(self, ctx, host: str, sandbox_id: str, move_id: str) -> dict:
        return self._c(host, timeout=self.MOVE_RPC_S).call(ctx, "move_release", sandbox_id=sandbox_id, move_id=move_id)

    def move_abort(self, ctx, host: str, sandbox_id: str, move_id: str) -> dict:
        return self._c(host, timeout=self.MOVE_RPC_S).call(ctx, "move_abort", sandbox_id=sandbox_id, move_id=move_id)

    def restore_sandboxes(self, ctx, host: str, force: bool = False, timeout: float = 3600) -> dict:
        self._check_up(host)
        return self._c(host, timeout=timeout).call(ctx, "restore_sandboxes", force=force)

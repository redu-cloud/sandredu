"""sandredu-conductor: everything OFF the critical path, plus the cold path when no warm VM fits.

- warm planning: ask the seam for warm targets, compare with what exists, create or trim warm VMs;
- cold create: seam size -> Placement candidates -> seam ranking -> allocation -> agent builds and claims;
- delete, expiry, reconciliation; post-claim bookkeeping (Placement project, notifications, seam feedback).
"""

from __future__ import annotations

import collections
import datetime
import hmac
import os
import re
import threading
import time
import uuid
from typing import Any, Optional

import oslo_messaging as messaging
from oslo_log import log as logging

from sandredu import seam as seam_mod
from sandredu.agent.rpcapi import AgentAPI
from sandredu.common import context as sctx
from sandredu.common import exception, faults, hoststate, rpc
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.engines import base as engines_base
from sandredu.placement import client as pclient
from sandredu.scheduler.scheduler import Scheduler, host_is_up
from sandredu.seam import base as seam_base

LOG = logging.getLogger(__name__)

# a user snapshot's id, as the API makes them (a UUID): what a host may report as one of its snapshot directories
_SNAP_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


class ConductorManager:
    target = messaging.Target(version="1.0")

    def __init__(self, host: Optional[str] = None, placement: Optional[pclient.PlacementClient] = None,
                 agent: Optional[AgentAPI] = None, service_project_id: Optional[str] = None,
                 service_user_id: Optional[str] = None):
        self.host = host or CONF.host
        self.placement = placement or pclient.PlacementClient()
        self.agent = agent or AgentAPI()
        self.seam = seam_mod.load()
        self.scheduler = Scheduler(self.placement, self.seam)
        self._service_project_id = service_project_id
        self._service_user_id = service_user_id
        self._stop = threading.Event()
        # (host, template_id, vcpus, memory_mb) -> (consecutive failed warm builds, monotonic time of the next try)
        self._warm_backoff: dict[tuple[str, str, int, int], tuple[int, float]] = {}
        # the same for warm VMs on projects' networks ([seam] warm_on_networks), by db.net_warm_key (seven parts); kept
        # apart so the hosts' published pauses and older conductors only ever see four-part keys
        self._net_backoff: dict[tuple, tuple[int, float]] = {}
        self._warm_backoff_lock = threading.Lock()
        self._report_at: dict[str, float] = {}           # host -> signed_at of the last report taken
        self._unplaceable_logged: dict[tuple[str, str], float] = {}   # (template, host) -> monotonic time logged
        self._rowless_seen: dict[str, float] = {}     # consumer -> when the heal pass first saw it without a row
        self._plan_kick = threading.Event()              # set when claims or deletes changed what the warm plan sees
        self._leading_plan = False                       # this process held the plan_warm lease at its last pass
        self._kick_lock = threading.Lock()
        self._kick_sent_at = -1e9                        # monotonic time of the last fanout kick
        self._kick_timer: Optional[threading.Timer] = None
        self._report_lock = threading.Lock()
        # host -> sandboxes the last report from it did not list though their rows say they run (see report_host)
        self._missing: dict[str, set[str]] = {}
        self._missing_lock = threading.Lock()
        self._builds = None                              # template builds (docs/oci-templates.md), made on first use

    # -- template builds from container images (docs/oci-templates.md) ------------------------------------
    def builds(self):
        if self._builds is None:
            from sandredu.templates.service import BuildRunner
            self._builds = BuildRunner(self.host)
        return self._builds

    def build_template(self, ctx, build_id: str, auth: Optional[dict[str, str]] = None) -> None:
        """A build the API recorded (cast): run in a thread of its own here, at most [template_builds]
        max_concurrent at once. The registry credentials live only in this call."""
        self.builds().start(build_id, auth)

    # -- identity of sandredu's own service user (owner of warm VMs) -------------------------------------
    def service_ids(self) -> tuple[str, str]:
        if self._service_project_id is None:
            sess = self.placement.adapter.session
            auth = self.placement.adapter.auth
            self._service_project_id = sess.get_project_id(auth=auth) or "sandredu"
            self._service_user_id = sess.get_user_id(auth=auth) or "sandredu"
        return self._service_project_id, self._service_user_id or "sandredu"

    def view(self, ctx) -> seam_base.CloudView:
        # each template as the seam sees it: at least the cloud's smallest sandbox ([seam] min_memory_mb), so its warm
        # targets and the creates counted as its own size are at that size (warm VMs are built for it)
        return seam_base.CloudView(hosts=db.host_list(ctx),
                                   templates=[seam_base.effective_template(t) for t in db.template_list(ctx)],
                                   warm=db.warm_counts(ctx))

    def recent_creates(self, ctx, templates: list[dict[str, Any]]) -> tuple[dict[str, int], dict[str, int]]:
        """(warm claims, cold creates) per template over the last [seam] warm_window_s, from the database, so
        that every conductor's creates count and a restart forgets none (each conductor used to count only
        what it handled, while only the lease holder plans: review of P21). Only creates a warm VM could
        have served: the template's size on the default sandbox network (another size or network always
        goes cold, and counted, it grew sets with VMs nobody could claim). With [api] warm_network_attach on,
        creates on other networks count too: a warm VM can serve them now (docs/warm-networks.md)."""
        by_id = {t["id"]: t for t in templates}
        default_net = CONF.neutron.sandbox_network_id or None
        any_network = bool(CONF.api.warm_network_attach)
        claims: dict[str, int] = {}
        misses: dict[str, int] = {}
        since = _now() - datetime.timedelta(seconds=CONF.seam.warm_window_s)
        for r in db.creates_since(ctx, since):
            t = by_id.get(r["template_id"])
            if t is None or (r["vcpus"], r["memory_mb"]) != (t.get("vcpus"), t.get("memory_mb")) \
                    or (not any_network and (r["network_id"] or None) != default_net):
                continue
            if r.get("preplugged"):
                continue            # served by a set on the project's network ([seam] warm_on_networks), not these

            into = claims if r["path"] == "warm" else misses if r["path"] == "cold" else None
            if into is not None:
                into[t["id"]] = into.get(t["id"], 0) + 1
        return claims, misses

    def _allocate(self, ctx, sandbox_id: str, size: seam_base.SizeDecision, request: seam_base.SandboxRequest,
                  view: seam_base.CloudView, project_id: str, user_id: str, exclude: Optional[set[str]] = None,
                  exclude_why: str = "") -> tuple[str, dict[str, Any]]:
        errors = []
        for cand in self.scheduler.select(request, size, view, exclude=exclude, exclude_why=exclude_why):
            try:
                self.placement.put_allocations(sandbox_id, cand.allocation_request["allocations"], project_id, user_id)
                return cand.host, cand.allocation_request["allocations"]
            except pclient.PlacementUnavailable:
                # the write may have been applied after the timeout: take it back if it was, and stop, since the
                # next candidate goes to the same Placement (the heal pass removes it if this fails too)
                try:
                    self.placement.delete_allocations(sandbox_id)
                except pclient.PlacementError:
                    pass
                raise
            except pclient.PlacementError as e:
                errors.append(f"{cand.host}: {e}")
        if not errors:
            raise exception.NoValidHost(reason="no candidates")
        # each host and what Placement answered on a later line, which members do not read (P30)
        raise exception.NoValidHost(reason=f"Placement refused the allocation on each of the {len(errors)} host(s) "
                                           "it offered", details="; ".join(errors))

    # -- RPC endpoints --------------------------------------------------------------------------------------
    def create_sandbox(self, ctx, request: dict[str, Any]) -> dict[str, Any]:
        """Cold path: no warm VM matched. Synchronous; returns the running sandbox."""
        t0 = time.perf_counter()
        template = db.template_get(ctx, request["template_id"])
        req = seam_base.SandboxRequest(project_id=request["project_id"], user_id=request["user_id"],
                                       template=template, vcpus=request.get("vcpus"),
                                       memory_mb=request.get("memory_mb"), disk_gb=request.get("disk_gb"),
                                       network_id=request.get("network_id"), timeout_s=request.get("timeout_s"),
                                       signals=request.get("signals") or {}, metadata=request.get("metadata") or {})
        view = self.view(ctx)
        size = seam_base.SizeDecision(**request["size"]) if request.get("size") else \
            seam_base.at_least(self.seam.size(req, view))
        sid = request.get("id") or str(uuid.uuid4())
        try:
            rate = engines_base.net_rate_mbit(request.get("net_rate_mbit"))
        except ValueError as e:
            raise exception.Invalid(reason=str(e))
        alloc_project = req.project_id if CONF.placement.allocation_project == "owner" else self.service_ids()[0]
        # a host with fewer volume slots for the engine than the create asks volumes cannot take it: the API checked
        # only that some host can (review of the volume commits: placed there, it failed after Cinder's attachment)
        n_volumes = len(request.get("volumes") or [])
        short = {h["name"] for h in view.hosts if hoststate.volume_slots(h, size.engine) < n_volumes}
        why = f"fewer than {n_volumes} volume slot(s) for {size.engine}"
        if request.get("snapshot_host"):
            # a sandbox made from a snapshot starts where the snapshot's files are (decision D14); the reason names
            # no host (members read it, P30)
            short = {h["name"] for h in view.hosts if h["name"] != request["snapshot_host"]}
            why = "not the host the snapshot is on"
        host, allocs = self._allocate(ctx, sid, size, req, view, alloc_project, req.user_id, exclude=short,
                                      exclude_why=why)
        # the API sends the lifetime it decided; 0 is no end (decision D20: expires_at null, never ended by the
        # reconcile), and only a request without one (an older API's, or a direct caller's) gets the default
        timeout_s = req.timeout_s if req.timeout_s is not None else CONF.conductor.default_timeout_s
        sb = db.sandbox_create(ctx, {
            "id": sid, "name": request.get("name"), "project_id": req.project_id, "user_id": req.user_id,
            "template_id": template["id"], "engine": size.engine, "host": host, "vcpus": size.vcpus,
            "memory_mb": size.memory_mb, "disk_gb": size.disk_gb, "status": "building",
            "network_id": req.network_id or (CONF.neutron.sandbox_network_id or None), "timeout_s": timeout_s,
            "expires_at": None if timeout_s == 0 else _now() + datetime.timedelta(seconds=timeout_s),
            "metadata": req.metadata,
            "decision": {"size": size.__dict__, "host": host, "path": "cold",
                         # security_groups or the owner's own port, checked by the API as the owner; the agent reads
                         # it from the row (sandredu/agent/network.py, prepare)
                         **({"network": request["network"]} if request.get("network") else {}),
                         # Cinder volumes to attach after the claim (docs/volumes.md), checked by the API as the owner
                         **({"volumes": request["volumes"]} if request.get("volumes") else {}),
                         # the user snapshot it starts from (decision D14): the agent restores it, not the template's
                         **({"snapshot_id": request["snapshot_id"]} if request.get("snapshot_id") else {}),
                         # its bandwidth cap (docs/net-rate.md), checked by the API: the agent sets it before the VM
                         # runs. Also None when asked (a sandbox from a snapshot: its snapshot's cap removed)
                         **({"net_rate_mbit": rate} if "net_rate_mbit" in request else {})},
            "claimed_at": _now()})
        # the API waits [api] create_timeout; a build that outlives it would leave a running sandbox behind an
        # error answer, so the build gets only the time the caller still waits
        deadline = request.get("deadline_unix")
        build_timeout = max(5.0, deadline - time.time()) if deadline else 300
        try:
            r = self.agent.build_sandbox(ctx, host, sb, template, owner={"project_id": req.project_id,
                                                                          "user_id": req.user_id},
                                         env=request.get("env"), timeout=build_timeout)
            if rate is not None and (r or {}).get("net_rate_mbit") != rate:
                # an agent from before caps builds without the cap and does not say: never a sandbox without it
                raise exception.SandreduException(
                    f"the agent on the host of sandbox {sid} did not set its bandwidth cap of {rate} Mbit/s (it "
                    f"reports {(r or {}).get('net_rate_mbit', 'no cap support')!r}): that host's sandredu_agent is "
                    "older than net_rate_mbit")
        except Exception as e:
            try:
                # only a row still being built: one deleted meanwhile stays deleted (it came back as error and was
                # deleted again when it expired, with a second delete.end; third review of 2026-11-07). The fault: a
                # line for whoever sees the sandbox, then the error's whole text with the agent's traceback, which
                # the API shows admins only (P28; the whole text went to members until 2026-11-14)
                db.sandbox_update(ctx, sid, {"status": "error", "fault": faults.for_error(e)},
                                  expected_status=["building"])
            except exception.Conflict:
                LOG.info("sandbox %s was deleted while it was built: %s", sid, e)

            def _destroy():
                try:
                    self.agent.destroy(ctx, host, sid, reason="build failed or timed out")
                except Exception:  # noqa: BLE001 - the agent may be the reason the build failed
                    LOG.warning("could not ask %s to destroy the failed build of %s", host, sid)
            # off the error path: with the agent down, the call would wait its full RPC timeout. Started before the
            # Placement delete, whose failure skipped it: the VM, claimed by then, ran on unbooked (seventh review)
            threading.Thread(target=_destroy, daemon=True, name=f"destroy-{sid[:8]}").start()
            try:
                self.placement.delete_allocations(sid)
            except pclient.PlacementError:
                LOG.exception("placement delete of the failed build %s failed; the row's expiry removes it", sid)
            raise
        timings = {"conductor_total_ms": round((time.perf_counter() - t0) * 1000, 1), "agent": r.get("timings"),
                   "claim": r.get("claim")}
        try:
            # only a row still being built: a delete that came as the build ended brought the deleted row back as
            # running, with a create.end after its delete.end (sixth review of 2026-11-07). That delete destroys the
            # VM (its destroy waits for the claim to end) and removes the allocation.
            values = {"status": "running", "port_id": r.get("port_id"), "ip_address": r.get("ip_address"),
                      "timings": timings}
            if "elastic" in r:
                # the range its VM was built with (docs/elastic.md: per sandbox, from the size it was created at, or
                # its snapshot's), which its view shows and its resizes are checked against
                values["decision"] = {**(sb.get("decision") or {}), "elastic": r["elastic"]}
            if r.get("volumes"):
                # its own column (migration 0008): attaches and detaches on the running sandbox change it later
                values["volumes"] = [{"volume_id": v.get("volume_id"), "mount_path": v.get("mount_path"),
                                      "guest_device": v.get("guest_device"), "formatted": v.get("formatted"),
                                      "status": "attached"} for v in r["volumes"]]
            sb = db.sandbox_update(ctx, sid, values, expected_status=["building"])
        except exception.Conflict:
            LOG.info("sandbox %s was deleted as its build ended", sid)
            raise exception.SandboxDestroyed(id=sid, when="as")
        rpc.notify(ctx, "create.end", {"sandbox_id": sid, "path": "cold", **_billing(sb)})
        self.seam.observe({"event": "create", "path": "cold", "sandbox": sb, "timings": timings})
        try:
            # a cold create is what makes its project live on its network for the warm sets (network_demand): plan
            # now, not at the next pass, so the next create there finds a warm VM (redu's speed plan of 4 Dec 2026,
            # S6: run 26's second create went cold too, about 1.2 s). Rate-limited as the claims' and deletes' kicks
            self._kick_all(ctx)
        except Exception:  # noqa: BLE001 - a kick is never the create's failure: the next pass plans anyway
            LOG.debug("the warm planning was not woken after the cold create of %s", sid, exc_info=True)
        return sb

    # a post-claim taken this long ago and not finished: its conductor stopped. Long, since a notification may wait
    # for RabbitMQ (the notifier retries until the broker is back), and a take-over while it waits sends a second
    # create.end when the broker returns (seventh review)
    POST_CLAIM_STALE_S = 900.0

    def post_claim(self, ctx, sandbox_id: str, stale_before: Optional[datetime.datetime] = None) -> None:
        """Cast after a warm claim: move the Placement allocation to the owner, notify, tell the seam. Once: the
        reconciler runs it for claims whose cast has not come within a minute, and a cast that comes after that
        sent a second create.end (second review of 2026-11-07). The run is taken with a compare-and-set on
        `post_claim_at` (migration 0006): a mark read first and written after the work let two runs at the same
        moment both send create.end. The `decision` mark, written last, says it finished. A run that raises before
        create.end is out gives its take back (oslo.messaging logs most notification errors itself and returns, so
        those do not); a take older than `stale_before` (the reconciler's call) is taken over, since its conductor
        stopped before it finished."""
        sb = db.sandbox_get(ctx, sandbox_id)
        if (sb.get("decision") or {}).get("post_claim_at"):
            return                                  # finished (also by a conductor from before 0006)
        taken = sb.get("post_claim_at")
        if taken is not None and (stale_before is None or taken >= stale_before):
            return                                  # another conductor runs it
        taken_at = db.sandbox_take_post_claim(ctx, sandbox_id, stale_before=stale_before)
        if taken_at is None:
            return                                  # another conductor took it meanwhile
        try:
            if CONF.placement.allocation_project == "owner":
                try:
                    cur = self.placement.get_allocations(sandbox_id)
                    if cur.get("allocations"):
                        self.placement.put_allocations(sandbox_id, cur["allocations"], sb["project_id"],
                                                       sb["user_id"], must_exist=True)
                except pclient.PlacementError:
                    LOG.exception("moving allocation of %s to its owner failed", sandbox_id)
            rpc.notify(ctx, "create.end", {"sandbox_id": sandbox_id, "path": "warm", **_billing(sb)})
        except BaseException:
            try:
                db.sandbox_release_post_claim(ctx, sandbox_id, taken_at)   # only this take, not a take-over since
            except Exception:  # noqa: BLE001
                LOG.exception("could not give back the post-claim of %s; it is not tried again", sandbox_id)
            raise
        try:
            self.seam.observe({"event": "create", "path": "warm", "sandbox": sb})
        except Exception:  # noqa: BLE001 - create.end went out: running this again would send a second one
            LOG.exception("the seam's observe of the claim of %s failed", sandbox_id)
        # the decision's mark too, for conductors from before migration 0006 (a rolling upgrade): they read only it
        try:
            db.sandbox_update(ctx, sandbox_id, {"decision": {**(sb.get("decision") or {}),
                                                              "post_claim_at": _now().isoformat()}})
        except exception.NotFound:
            pass
        self._kick_all(ctx)                                 # a warm VM was used: refill it now

    def grow_disk_allocation(self, ctx, sandbox_id: str, disk_gb: int) -> dict[str, Any]:
        """A warm claim that asks for more disk than the warm VM has: book the larger disk in Placement before the
        agent grows it, then record it on the row. NoValidHost when the host's provider has no room; nothing changes
        then. Without this a member could grow a warm VM's disk past what Placement and the database knew (security
        review, finding 2: 2 TiB granted on a 100 GB host, recorded as 4 GB)."""
        sb = db.sandbox_get(ctx, sandbox_id)
        if disk_gb <= (sb.get("disk_gb") or 0):
            return sb
        try:
            cur = self.placement.get_allocations(sandbox_id)
        except pclient.PlacementUnavailable:
            raise                     # Placement down is a 503, not "does not fit" (third review of 2026-11-07)
        except pclient.PlacementError as e:
            raise exception.NoValidHost(reason=f"cannot read the allocation of {sandbox_id}: {e}")
        allocs = {rp: dict(a.get("resources") or {}) for rp, a in (cur.get("allocations") or {}).items()}
        before = {rp: dict(res) for rp, res in allocs.items()}
        held = [rp for rp, res in allocs.items() if pclient.RC_DISK in res]
        if not held:
            raise exception.NoValidHost(reason=f"sandbox {sandbox_id} holds no disk allocation to grow")
        for rp in held:
            allocs[rp][pclient.RC_DISK] = disk_gb
        svc_project, svc_user = self.service_ids()
        project, user = cur.get("project_id") or svc_project, cur.get("user_id") or svc_user
        try:
            if not self.placement.put_allocations(sandbox_id, allocs, project, user, must_exist=True):
                raise exception.NoValidHost(reason=f"sandbox {sandbox_id} lost its allocation meanwhile")
        except pclient.PlacementUnavailable as e:
            # the write may have landed after the timeout, or may still, and the warm VM goes back to the warm set:
            # take it back (sixth to eighth reviews). With Placement still down that fails too, and a larger booking
            # stays until the VM is deleted: more booked than used, nothing overbooked.
            sent = getattr(e, "sent_generation", None)
            if sent is not None:                       # None: the timeout came before the write was sent
                self._take_back_growth(ctx, sb, sent, before, allocs, disk_gb)
            raise
        except pclient.PlacementError as e:
            # the API takes the cold path on this error and only logs it; the host on a later line all the same, as
            # in every NoValidHost (P30)
            raise exception.NoValidHost(reason=f"{disk_gb} GB of disk does not fit on the sandbox's host",
                                        details=f"host {sb.get('host')}: {e}")
        return db.sandbox_update(ctx, sandbox_id, {"disk_gb": disk_gb})

    def resize_allocation(self, ctx, sandbox_id: str, vcpus: int, memory_mb: int) -> dict[str, Any]:
        """Book a running sandbox's vCPUs and memory at this size in Placement (elastic sandboxes, docs/elastic.md),
        on the providers that hold them now (Nova's compute node in shared mode, its vCPUs only while [placement]
        book_vcpus is on; sandredu's own otherwise), the rest of its allocation as it is. The API books the larger
        size before the VM grows and the size reached after it shrinks, and the row keeps the size. Conflict (409)
        when the host's provider has no room: nothing changes then.
        Placement down (or a write that timed out) raises as it is: a booking larger than the row may stay until the
        next resize writes the allocation again (more booked than used, nothing overbooked)."""
        try:
            cur = self.placement.get_allocations(sandbox_id)
        except pclient.PlacementUnavailable:
            raise
        except pclient.PlacementError as e:
            raise exception.NoValidHost(reason=f"cannot read the allocation of {sandbox_id}: {e}")
        # in the shape [placement] book_vcpus asks (decision D24): in shared mode no VCPU beside the memory on Nova's
        # compute node while it is off, VCPU booked again while it is on, so a booking from before a change of it
        # comes along; a vCPU resize with it off then writes no VCPU
        book = pclient.books_vcpus()
        allocs = pclient.vcpus_shaped({rp: dict(a.get("resources") or {})
                                       for rp, a in (cur.get("allocations") or {}).items()}, vcpus, book)
        held = set()
        for res in allocs.values():
            for rc, value in (("VCPU", vcpus), (pclient.RC_VCPU, vcpus), ("MEMORY_MB", memory_mb),
                              (pclient.RC_MEM, memory_mb)):
                if rc in res:
                    res[rc] = int(value)
                    held.add("vcpus" if "VCPU" in rc else "memory")
            if "MEMORY_MB" in res and not book:
                held.add("vcpus")                       # shared mode with book_vcpus off: none to book
        if held != {"vcpus", "memory"}:
            raise exception.NoValidHost(reason=f"sandbox {sandbox_id} holds no vCPU and memory allocation to resize")
        svc_project, svc_user = self.service_ids()
        project, user = cur.get("project_id") or svc_project, cur.get("user_id") or svc_user
        sb = db.sandbox_get(ctx, sandbox_id)
        try:
            if not self.placement.put_allocations(sandbox_id, allocs, project, user, must_exist=True):
                raise exception.NoValidHost(reason=f"sandbox {sandbox_id} lost its allocation meanwhile")
        except pclient.PlacementUnavailable:
            raise
        except pclient.PlacementError as e:
            # a 409, not NoValidHost's 503: trying again does not help while the host stays this full. The host and
            # Placement's answer on a later line, which the sandbox's owner does not read (P30)
            raise exception.Conflict(reason=f"{vcpus} vCPUs and {memory_mb} MiB do not fit on the host sandbox "
                                            f"{sandbox_id} runs on", details=f"host {sb.get('host')}: {e}")
        return {"vcpus": int(vcpus), "memory_mb": int(memory_mb)}

    # -- suspend to disk (decision D14, item 4) -------------------------------------------------------------------
    def suspend_allocation(self, ctx, sandbox_id: str, taken_at: Optional[str] = None) -> dict[str, Any]:
        """A suspended sandbox's vCPUs and memory no longer booked in Placement: its VM is gone, so its host may give
        them to another sandbox (or, in shared mode, to Nova). It keeps its disk and its slot: its files and its owner
        process stay on the host. Written from the row's size on the host's providers, as _heal_allocations writes
        one. `taken_at`: the take of the suspend (or the failed wake) asking; nothing is written once the row's take is
        another's, so an unbook that comes late never lands over a later wake's booking (review of 8b02acf, finding
        F2). Raises as Placement answers; the API logs that, and the sandbox stays booked in full (more booked than
        used) until it wakes."""
        sb = db.sandbox_get(ctx, sandbox_id)
        if taken_at is not None:
            held = sb.get("resizing_at")
            if isinstance(held, str):
                held = datetime.datetime.fromisoformat(held)
            if held is None or held.replace(microsecond=0) != datetime.datetime.fromisoformat(taken_at).replace(
                    microsecond=0, tzinfo=None):
                raise exception.Conflict(reason=f"sandbox {sandbox_id} is being changed by another request now; its "
                                                "booking stays as it is")
        return self._write_vm_booking(ctx, sb, with_vm=False)

    # a take older than this belongs to an API worker or conductor that stopped during its call (the API's
    # RESIZE_STALE_S: a suspend's longest call, SNAPSHOT_RPC_S, and the calls after it)
    TAKE_STALE_S = 900.0

    def idle_suspend(self, ctx, request: dict[str, Any]) -> str:
        """Cast from an agent ([agent] idle_suspend_s): a sandbox of its host its owner process says has been paused
        that long, suspended to disk as the API's suspend does it (API._suspend): under the row's take (one change of
        its size or memory at a time), the owner process's suspend with `if_paused_s` (only while it is still paused
        that long: one resumed since the agent looked is refused and goes on), its vCPUs and memory unbooked under the
        take, the status `suspended`. The request is signed by its host as reports are, and names a sandbox of that
        host. Refusals (a volume, a command running, resumed meanwhile) change nothing; the agent asks again later.
        Returns what happened (tests, logs)."""
        if not isinstance(request, dict) or not self._signed_by_its_host(request, "idle suspend"):
            return "dropped"
        if request.get("kind") not in (None, "idle_suspend"):
            return "dropped"                       # signed for something else (traffic_wake names the same fields)
        host, sid = request.get("name"), request.get("sandbox_id")
        try:
            floor = max(float(request.get("paused_s") or 0), float(CONF.agent.idle_suspend_s or 0))
        except (TypeError, ValueError):
            return "dropped"
        if not isinstance(sid, str) or floor <= 0:
            return "dropped"
        try:
            sb = db.sandbox_get(ctx, sid)
        except exception.NotFound:
            return "gone"
        decision = sb.get("decision") or {}
        if sb.get("host") != host or sb["status"] not in ("running", "paused") or \
                (decision.get("path") == "warm" and not decision.get("post_claim_at")):
            return "skipped"
        from sandredu import engines as engines_mod

        if not engines_mod.can_suspend(sb["engine"]):
            return "skipped"
        taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(seconds=self.TAKE_STALE_S),
                                       statuses=("running", "paused"))
        if taken is None:
            return "busy"
        suspended = False
        try:
            try:
                r = self.agent.action(ctx, host, sid, "suspend", reason="idle", if_paused_s=floor)
            except Exception as e:  # noqa: BLE001
                name, message = faults.remote_parts(e)
                code = getattr(e, "code", None) or (getattr(e, "kwargs", None) or {}).get("code")
                if name == "ShimError" and code in ("invalid_state", "suspended"):
                    LOG.info("sandbox %s stays paused, not suspended: %s", sid, message.split("\n", 1)[0])
                    return "refused"
                # no answer, or an error inside the owner process: what it says the sandbox is now settles it
                try:
                    state = (self.agent.action(ctx, host, sid, "status") or {}).get("state")
                except Exception:  # noqa: BLE001
                    state = None
                if state != "suspended":
                    LOG.warning("sandbox %s: its idle suspend failed (%s: %s); it is %s", sid, name,
                                message.split("\n", 1)[0], state or "not known")
                    return "failed"
                r = {"state": "suspended", "settled": True}
            suspended = (r or {}).get("state") == "suspended"
            if suspended:
                try:
                    self.suspend_allocation(ctx, sid, taken_at=taken.isoformat())
                except Exception:  # noqa: BLE001 - more booked than used until it wakes, never less
                    LOG.warning("sandbox %s: suspended after %.0f s paused, but its vCPUs and memory could not be "
                                "unbooked; they stay booked until it wakes", sid, floor, exc_info=True)
        finally:
            if suspended:
                if not db.sandbox_finish_transition(ctx, sid, taken, "suspended", ("running", "paused")):
                    LOG.warning("sandbox %s: suspended, but its row was taken over or is no longer live", sid)
            else:
                db.sandbox_finish_transition(ctx, sid, taken, None, ())
        LOG.info("sandbox %s suspended after %.0f s paused (%s bytes on disk)", sid, floor, (r or {}).get("bytes"))
        return "suspended" if suspended else "not suspended"

    # an error that says the agent's answer never came (the call may still run), not that the call ran and failed:
    # API._no_answer's list
    NO_ANSWER = frozenset({"MessagingTimeout", "TimeoutError", "timeout", "OSError", "ConnectionError",
                           "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError", "ConnectFailed"})

    def sandbox_ended(self, ctx, request: dict[str, Any]) -> str:
        """Cast from an agent (AgentManager.ended_sandboxes): a sandbox of its host whose own owner process ended its
        VM (a rule's kill, the egress proxy's). Deleted as the API's delete does (delete_sandbox: the agent's destroy
        with its last usage, its event log archived, its Placement allocation and port released, delete.end), but only
        when its owner process says destroyed. Before, it stayed running in the database, booked, until it expired.
        Signed by its host as reports are. Returns what happened (tests, logs)."""
        if not isinstance(request, dict) or not self._signed_by_its_host(request, "ended sandbox"):
            return "dropped"
        if request.get("kind") != "sandbox_ended":
            return "dropped"                    # signed for something else (a wake names the same fields)
        host, sid = request.get("name"), request.get("sandbox_id")
        if not isinstance(sid, str):
            return "dropped"
        try:
            sb = db.sandbox_get(ctx, sid)
        except exception.NotFound:
            return "gone"
        if sb.get("host") != host or sb["status"] not in ("running", "paused", "suspended", "error"):
            return "skipped"                    # another host's, or being deleted, built or claimed now
        try:
            st = self.agent.action(ctx, host, sid, "status") or {}
        except Exception:  # noqa: BLE001 - the agent asks again while the request is there
            LOG.warning("sandbox %s: its owner process could not be asked before deleting it as ended", sid,
                        exc_info=True)
            return "failed"
        if st.get("state") != "destroyed":
            return "skipped"
        try:
            self.delete_sandbox(ctx, sid)
        except (exception.Conflict, exception.SandboxNotFound):
            return "skipped"                    # deleted or changed meanwhile
        LOG.info("sandbox %s: its owner process ended its VM (a rule or the egress proxy); deleted", sid)
        return "deleted"

    def traffic_wake(self, ctx, request: dict[str, Any]) -> str:
        """Cast from an agent ([agent] wake_suspended_on_traffic, docs/wake-on-traffic.md): a suspended sandbox of its
        host whose owner process got inbound traffic (it holds the sandbox's TAP once idle pause put it to sleep),
        woken as the API's wake does (API._wake): only when the owner process says it is suspended and asked; under the
        row's take, its vCPUs and memory booked on its host again (no room: it stays suspended, and its owner process
        lets the traffic go after a while), the owner process's resume with reason `inbound traffic`, the status
        `running`. An answer that never came is settled by asking the owner process: running counts as woken; still
        suspended gives the booking back; not known keeps it (more booked than used, never less). Signed by its host as
        reports are. Returns what happened (tests, logs)."""
        if not isinstance(request, dict) or not self._signed_by_its_host(request, "traffic wake"):
            return "dropped"
        if request.get("kind") != "traffic_wake":
            # signed for something else (an idle suspend names the same fields): never taken for a wake (security
            # review of 0c97781, hardening)
            return "dropped"
        host, sid = request.get("name"), request.get("sandbox_id")
        if not isinstance(sid, str):
            return "dropped"
        try:
            sb = db.sandbox_get(ctx, sid)
        except exception.NotFound:
            return "gone"
        from sandredu import engines as engines_mod

        if sb.get("host") != host or sb["status"] not in db.LIVE_STATUSES or \
                not engines_mod.can_suspend(sb["engine"]):
            return "skipped"
        try:
            st = self.agent.action(ctx, host, sid, "status") or {}
        except Exception:  # noqa: BLE001 - the agent asks again while its owner process waits
            LOG.warning("sandbox %s: its owner process could not be asked before a wake for inbound traffic", sid,
                        exc_info=True)
            return "failed"
        if st.get("state") != "suspended" or not st.get("wake_requested"):
            return "skipped"
        # any live status: the owner process says suspended, and the row may lag behind it (API._wake)
        taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(seconds=self.TAKE_STALE_S),
                                       statuses=db.LIVE_STATUSES)
        if taken is None:
            # a wake or another change under way: a wake serves what the owner process holds; the agent asks again
            # while its request is there
            return "busy"
        t0 = time.perf_counter()
        woke = False
        try:
            try:
                self.resume_allocation(ctx, sid)
            except exception.Conflict as e:
                LOG.warning("sandbox %s stays suspended although inbound traffic came for it: %s", sid, e)
                return "no_room"
            except Exception:  # noqa: BLE001 - Placement down: it stays suspended
                LOG.warning("sandbox %s: its vCPUs and memory could not be booked for a wake on inbound traffic", sid,
                            exc_info=True)
                return "failed"
            try:
                # only while the traffic still waits in the owner process, checked under its lock: the status read
                # above may be stale by now (security review of 0c97781, finding 5)
                self.agent.action(ctx, host, sid, "resume", reason="inbound traffic", if_wake_requested=True)
            except Exception as e:  # noqa: BLE001
                try:
                    state = (self.agent.action(ctx, host, sid, "status") or {}).get("state")
                except Exception:  # noqa: BLE001
                    state = None
                if state not in ("running", "paused"):
                    # given back only when the owner process itself answered the wake (it ran and failed under its
                    # lock): with no answer the wake may still run (API._wake)
                    no_answer = isinstance(e, (messaging.MessagingTimeout, TimeoutError, ConnectionError)) or \
                        faults.remote_parts(e)[0] in self.NO_ANSWER
                    if state == "suspended" and not no_answer:
                        try:
                            self.suspend_allocation(ctx, sid, taken_at=taken.isoformat())
                        except Exception:  # noqa: BLE001 - more booked than used until it wakes, never less
                            LOG.warning("sandbox %s: its wake failed, and its vCPUs and memory could not be unbooked",
                                        sid, exc_info=True)
                    code = getattr(e, "code", None) or (getattr(e, "kwargs", None) or {}).get("code")
                    if state == "suspended" and faults.remote_parts(e)[0] == "ShimError" and code == "invalid_state":
                        LOG.info("sandbox %s: no wake for inbound traffic waits any more; it stays suspended", sid)
                        return "skipped"
                    LOG.warning("sandbox %s: its wake for inbound traffic failed (%s); it is %s", sid,
                                faults.summary(e), state or "not known")
                    return "failed"
                LOG.warning("sandbox %s: its wake for inbound traffic answered %s, and it is %s", sid,
                            type(e).__name__, state)
            woke = True
        finally:
            if woke:
                if not db.sandbox_finish_transition(ctx, sid, taken, "running", db.LIVE_STATUSES):
                    LOG.warning("sandbox %s: woken for inbound traffic, but its row was taken over or is no longer "
                                "live", sid)
            else:
                db.sandbox_finish_transition(ctx, sid, taken, None, ())
        LOG.info("sandbox %s woken for inbound traffic in %.0f ms", sid, (time.perf_counter() - t0) * 1000)
        return "woken"

    def resume_allocation(self, ctx, sandbox_id: str) -> dict[str, Any]:
        """A suspended sandbox's vCPUs and memory booked again before it wakes, on its host (its files are there):
        Conflict (409) when the host has no room for them now, nothing changed then; Placement down raises as it is
        (503). Writing a booking it already holds changes nothing, so a wake asked again after a lost answer is safe."""
        sb = db.sandbox_get(ctx, sandbox_id)
        try:
            return self._write_vm_booking(ctx, sb, with_vm=True)
        except pclient.PlacementUnavailable:
            raise
        except pclient.PlacementError as e:
            # a 409, as a resize that does not fit: trying again helps only once the host has room. The host and
            # Placement's answer on a later line, which the owner does not read (P30)
            raise exception.Conflict(reason=f"the host of sandbox {sandbox_id} has no room for its {sb['vcpus']} "
                                            f"vCPUs and {sb['memory_mb']} MiB right now: resume it again later",
                                     details=f"host {sb.get('host')}: {e}")

    def _write_vm_booking(self, ctx, sb: dict[str, Any], with_vm: bool) -> dict[str, Any]:
        h = next((x for x in db.host_list(ctx) if x["name"] == sb.get("host")), None)
        if h is None or not h.get("sandredu_rp_uuid") or not h.get("compute_rp_uuid"):
            raise exception.NoValidHost(reason=f"sandbox {sb['id']}: its host has no Placement providers recorded")
        allocs = pclient.allocations_for(sb["vcpus"], sb["memory_mb"], sb["disk_gb"], pclient.host_mode(h),
                                         h["compute_rp_uuid"], h["sandredu_rp_uuid"])
        if not with_vm:
            allocs = pclient.without_vm(allocs)
        try:
            cur = self.placement.get_allocations(sb["id"])
        except pclient.PlacementUnavailable:
            raise
        except pclient.PlacementError as e:
            raise exception.NoValidHost(reason=f"cannot read the allocation of {sb['id']}: {e}")
        svc_project, svc_user = self.service_ids()
        project, user = cur.get("project_id") or svc_project, cur.get("user_id") or svc_user
        # must_exist: a sandbox deleted meanwhile (its delete removed its allocation) is never booked again
        if not self.placement.put_allocations(sb["id"], allocs, project, user, must_exist=True):
            raise exception.Conflict(reason=f"sandbox {sb['id']} holds no booking on its host right now (it is being "
                                            "deleted, or its booking is being repaired): try again in a minute")
        return {"sandbox_id": sb["id"], "vm_booked": with_vm}

    def _take_back_growth(self, ctx, sb: dict[str, Any], sent_generation: int, before: dict[str, dict[str, int]],
                          allocs: dict[str, dict[str, int]], disk_gb: int) -> None:
        """Undo a disk growth whose Placement write timed out, while this claim still holds the VM: by the time
        Placement answers, the API may have given the VM back after its own call timed out, and another claim taken
        and grown it (eighth review)."""
        sandbox_id = sb["id"]

        def still_this_claim() -> bool:
            try:
                row = db.sandbox_get(ctx, sandbox_id)
            except exception.NotFound:
                return False
            return row.get("status") == sb.get("status") and row.get("claimed_at") == sb.get("claimed_at")

        if not still_this_claim():
            LOG.info("sandbox %s: taken by another claim since; its allocation is left as it is", sandbox_id)
            return
        try:
            # asked again right before each write: Placement's reads may take long enough for the API to give the VM
            # back and another claim to take it (ninth review)
            if not self.placement.take_back_allocations(sandbox_id, sent_generation, before, allocs,
                                                        still_ours=still_this_claim):
                LOG.info("sandbox %s: its allocation or its claim changed since the growth; left as it is",
                         sandbox_id)
        except pclient.PlacementError as e:
            LOG.warning("sandbox %s: could not take back a growth whose write timed out (%s); it may book %s GB of "
                        "disk until it is deleted", sandbox_id, e, disk_gb)

    def delete_sandbox(self, ctx, sandbox_id: str, expired_before: Optional[datetime.datetime] = None,
                       only_warm: bool = False, only_unclaimed: bool = False) -> dict[str, Any]:
        # While the row is deleting, deleted_at holds when the delete began: reconcile() finishes deletes that a
        # conductor stopped in the middle of. When it is deleted, deleted_at holds when the delete finished.
        # expired_before: the reconciler's delete of an expired sandbox takes the row only while it is still expired
        # then, so an extend that landed after the reconciler read the row wins (Conflict here, the sandbox lives).
        # only_warm: a removal from the warm pool (_delete_warm) takes the row only while it is still warm, in the same
        # compare-and-set a claim makes (db.sandbox_claim_warm: warm to claiming), so a claim that landed after the
        # warm VM was listed wins and its sandbox is never touched (Conflict here; release review of 2026-11-21: the
        # planner's trims took claiming and running rows too, and deleted the customer's sandbox)
        # only_unclaimed: a warm VM ready or still being built, never one a claim took (warm to claiming), for a set on a
        # project's network nobody wants any more ([seam] warm_on_networks), whose build in flight would otherwise
        # hold that network until it ends (security review of 2 Dec 2026, finding 5)
        sb = db.sandbox_update(ctx, sandbox_id, {"status": "deleting", "deleted_at": _now()},
                               expected_status=["warm"] if only_warm else ["warm", "building"] if only_unclaimed else
                               ["running", "paused", "suspended", "error", "warm", "building", "claiming"],
                               expires_before=expired_before)
        return self._finish_delete(ctx, sb)

    def _delete_warm(self, ctx, sandbox_id: str, building: bool = False) -> bool:
        """A warm VM out of the pool (a trim, a replacement, one gone from its host): deleted only while still warm
        (delete_sandbox with only_warm), or, with `building`, also while it is still being built (only_unclaimed: its
        agent ends the build, then destroys it). False, with nothing changed, when it no longer is (a customer claimed
        it since it was listed) or is gone."""
        try:
            self.delete_sandbox(ctx, sandbox_id, only_warm=not building, only_unclaimed=building)
        except (exception.Conflict, exception.SandboxNotFound) as e:
            LOG.info("warm VM %s left out of the pool's removal: %s", sandbox_id, str(e).split("\n", 1)[0])
            return False
        return True

    def _finish_delete(self, ctx, sb: dict[str, Any]) -> dict[str, Any]:
        sandbox_id = sb["id"]
        t0 = time.perf_counter()
        # Its floating IP first, while the sandbox still holds its port: on an owner's own port (port_id at create) a
        # kept one detached after the port's release would answer the owner's next sandbox on that port (review of
        # a88dd73). The id is forgotten only when it is still the one handled (sandbox_clear_floating_ip): one an API
        # request wrote meanwhile stays for the reconciler.
        handled = sb.get("floating_ip_id")
        if handled and self._delete_floating_ip(sb):
            db.sandbox_clear_floating_ip(ctx, sandbox_id, handled)
        if sb.get("host"):
            try:
                self._record_final_usage(ctx, sb["host"], self.agent.destroy(ctx, sb["host"], sandbox_id))
            except exception.AgentUnavailable as e:
                LOG.warning("sandbox %s: not waiting for its agent (%s); the host destroys it when it reports again",
                            sandbox_id, e)
            except Exception:  # noqa: BLE001
                LOG.exception("agent destroy of %s failed; the host's next report destroys it", sandbox_id)
        t_agent = time.perf_counter()
        try:
            self.placement.delete_allocations(sandbox_id)
        except pclient.PlacementError:
            LOG.exception("placement delete of %s failed; reconcile removes the allocation", sandbox_id)
        t_placement = time.perf_counter()
        try:
            sb = db.sandbox_update(ctx, sandbox_id, {"status": "deleted", "deleted_at": _now()},
                                   expected_status=["deleting"])
        except exception.Conflict:                       # another conductor finished it: it sent delete.end
            return db.sandbox_get(ctx, sandbox_id, include_deleted=True)
        t_db = time.perf_counter()
        LOG.info("sandbox %s deleted in %.1f ms (agent destroy %.1f, placement %.1f, database %.1f)", sandbox_id,
                 (t_db - t0) * 1000, (t_agent - t0) * 1000, (t_placement - t_agent) * 1000,
                 (t_db - t_placement) * 1000)
        rpc.notify(ctx, "delete.end", {"sandbox_id": sandbox_id, **_billing(sb)})
        self.seam.observe({"event": "delete", "sandbox": sb})
        if sb.get("project_id"):                            # capacity freed: a warm target may fit again
            self._kick_all(ctx)
        return sb

    @staticmethod
    def _signed_by_its_host(msg: dict[str, Any], what: str) -> bool:
        """Is this message (a report, a usage batch) signed by the host it names, within the clock skew allowed? True
        without a [data_path] secret, when nothing can be checked."""
        from sandredu.common.datapath import HOST_RE, derive_host_key, report_signature

        name = msg.get("name")
        if not isinstance(name, str) or not HOST_RE.fullmatch(name):
            LOG.warning("%s naming %r dropped: not a host name", what, name)
            return False
        masters = [m for m in (CONF.data_path.secret, *CONF.data_path.previous_secrets) if m]
        if not masters:
            return True
        sig, at = msg.get("sig"), msg.get("signed_at")
        if not isinstance(sig, str) or not isinstance(at, (int, float)):
            LOG.warning("unsigned %s from %s dropped (agents sign reports since issue #11)", what, name)
            return False
        if abs(time.time() - at) > 2 * CONF.data_path.max_skew_s:
            LOG.warning("%s from %s dropped: signed %.0f s from now", what, name, at - time.time())
            return False
        if not any(hmac.compare_digest(sig, report_signature(derive_host_key(m, name), msg)) for m in masters):
            LOG.warning("%s from %s dropped: bad signature", what, name)
            return False
        return True

    # -- usage for billing by busy time (decision D14, item 3; migration 0014) ---------------------------------
    USAGE_BATCH_MAX = 1000
    USAGE_FINAL_GRACE_S = 3600.0      # a deleted sandbox's final reading comes in this long, or its last one is final

    def record_usage(self, ctx, usage: dict[str, Any]) -> dict[str, int]:
        """Cast from an agent: its sandboxes' usage totals, signed like its reports ({"name", "usage": [readings],
        "signed_at", "sig"}; a reading with "final": true is its owner process's last one). Written to the database
        (db.usage_record), where GET /v1/usage and GET /v1/sandboxes/{id}/usage read them. A replay is harmless:
        totals only grow, so an old reading changes nothing. Returns counts by outcome (tests, logs)."""
        out: dict[str, int] = {}
        if not isinstance(usage, dict) or not self._signed_by_its_host(usage, "usage"):
            return out
        readings = usage.get("usage")
        if not isinstance(readings, list):
            return out
        for entry in readings[:self.USAGE_BATCH_MAX]:
            if not isinstance(entry, dict):
                continue
            try:
                r = db.usage_record(ctx, usage["name"], entry, final=entry.get("final") is True)
            except Exception:  # noqa: BLE001 - one bad reading never loses the others; the next tick has its totals
                LOG.exception("recording the usage of %s from %s failed", entry.get("sandbox_id"), usage["name"])
                r = "failed"
            if r.startswith("ignored") and r != "ignored: final":
                LOG.warning("usage of %s from %s %s", entry.get("sandbox_id"), usage["name"], r)
            out[r] = out.get(r, 0) + 1
        return out

    def _record_final_usage(self, ctx, host: str, answer: Any) -> None:
        """The final usage an agent's destroy answered with (its owner process's last reading), written before the
        delete is recorded: GET /v1/sandboxes/{id}/usage then says final as soon as the delete is done. Best effort:
        the agent also casts it, and the reconciler freezes the row when neither came."""
        u = answer.get("usage") if isinstance(answer, dict) else None
        if not isinstance(u, dict):
            return
        try:
            db.usage_record(ctx, host, u, final=True)
        except Exception:  # noqa: BLE001 - the delete goes on
            LOG.exception("recording the final usage of %s failed; the agent's cast or the reconciler does",
                          u.get("sandbox_id"))

    def _report_ok(self, host: dict[str, Any]) -> bool:
        """Is this report from the host it names? With [data_path] secret set, each agent signs its reports with its
        own key (derived from the secret for its name), so a compromised host cannot report as another one: mark that
        host's sandboxes gone with its `live` list, or point the API at itself with its `data_url` (issue #11). Stale
        reports and replays of older ones are dropped too. Without a secret nothing can be checked."""
        if not self._signed_by_its_host(host, "report"):
            return False
        masters = [m for m in (CONF.data_path.secret, *CONF.data_path.previous_secrets) if m]
        if not masters:
            return True
        name, at = host["name"], host["signed_at"]
        with self._report_lock:
            if at <= self._report_at.get(name, 0.0):
                LOG.warning("report from %s dropped: not newer than the last one", name)
                return False
            self._report_at[name] = at
        return True

    def report_host(self, ctx, host: dict[str, Any]) -> None:
        if not self._report_ok(host):
            return
        built_at = host.get("signed_at")            # when the agent built the report (its clock), if signed
        host = {k: v for k, v in host.items() if k not in ("sig", "signed_at")}
        name = host.pop("name")
        live = host.pop("live", None)
        on_disk = host.pop("user_snapshots", None)
        db.host_upsert(ctx, name, host)
        if on_disk:
            try:
                self._remove_orphan_snapshots(ctx, name, on_disk)
            except Exception:  # noqa: BLE001 - the rest of the report (vanished sandboxes, orphan VMs) still runs
                LOG.exception("checking the snapshots %s reported failed; the next report retries", name)
        if live is None:
            return
        # sandboxes the DB places on this host but its agent no longer runs (agent restart, crash, OOM)
        live = set(live)
        # the agent's clock, kept within what a checked report may differ from ours: an agent clock ahead turned the
        # guard below off, and without a secret here nothing bounded it (sixth review of 2026-11-07)
        now = _now()
        built = min(max(self._report_time(built_at), now - datetime.timedelta(seconds=2 * CONF.data_path.max_skew_s)),
                    now)
        with self._missing_lock:
            missing_before = self._missing.get(name, set())
        missing_now: set[str] = set()
        for sb in db.sandbox_list(ctx, host=name, statuses=["warm", "running", "paused", "suspended"],
                                  include_warm=True):
            if sb["id"] not in live:
                if self._too_new_for(sb, built):
                    # made shortly before the report was built: the agent may not have begun its start yet, and
                    # the report reached us after it went live (third review of 2026-11-07)
                    continue
                if sb["id"] not in missing_before:
                    # missing from one report: its start may have begun after the report was built (an RPC queue
                    # that held the start longer than VANISH_GRACE_S, a report that reached us late). Gone when the
                    # next report from the host misses it too (sixth review)
                    missing_now.add(sb["id"])
                    continue
                LOG.warning("sandbox %s (%s) is gone from %s; cleaning up", sb["id"], sb["status"], name)
                try:
                    if sb["status"] == "warm":
                        # claimed since the list: left to the claim (its owner process is gone, so the claim fails
                        # and says so), and a later report finds it as a sandbox
                        self._delete_warm(ctx, sb["id"])
                    else:
                        db.sandbox_update(ctx, sb["id"], {"status": "error",
                                                          "fault": "owner process gone on the host"})
                        self.placement.delete_allocations(sb["id"])
                except Exception:  # noqa: BLE001
                    LOG.exception("cleanup of vanished sandbox %s failed", sb["id"])
        with self._missing_lock:
            self._missing[name] = missing_now
        # and the reverse: sandboxes the host runs that the database has deleted or never had (a delete while the
        # agent was down marks the row deleted but cannot stop the VM; a database restored from a backup). The host
        # is told to destroy them when it reports again (issue #2). Rows still building or claiming count as known.
        known = {sb["id"] for sb in db.sandbox_list(
            ctx, host=name, statuses=["building", "claiming", "warm", "running", "paused", "suspended", "error",
                                      "deleting"],
            include_warm=True)}
        # a sandbox moving between hosts (decision D26) is known on both: its old host reports its saved copy until the
        # release, its new one its restored VM before the row names it
        known |= {sb["id"] for sb in db.sandbox_list(ctx, statuses=["moving"])
                  if name in (sb.get("host"), ((sb.get("decision") or {}).get("move") or {}).get("to"))}
        # an agent clock far behind kept the VMs of deleted rows running that long (seventh review); ahead it only
        # finds orphans sooner, which destroys what the database deleted anyway
        orphan_built_at = (max(float(built_at), time.time() - 2 * CONF.data_path.max_skew_s)
                           if isinstance(built_at, (int, float)) and not isinstance(built_at, bool) else None)
        for sid in sorted(live - known):
            if self._just_deleted(ctx, sid, orphan_built_at):
                # the report was built before this delete finished: the sandbox is gone by now (15 such false
                # orphans in 25 minutes of the 2025.1 soak, RUNLOG 2026-11-07 13:06); a real one is in the next
                # report built after its delete
                continue
            LOG.warning("sandbox %s runs on %s but is deleted or unknown in the database; destroying it", sid, name)
            try:
                self._record_final_usage(ctx, name, self.agent.destroy(ctx, name, sid,
                                                                       reason="orphan: not live in the database"))
            except Exception:  # noqa: BLE001
                LOG.exception("destroying orphan %s on %s failed; next report retries", sid, name)

    # -- moves between hosts (decision D26, docs/host-moves.md) --------------------------------------------------
    # a move's take older than this belongs to a conductor that stopped during it: longer than any move's calls (an
    # offer, a take of up to MOVE_TAKE_RPC_S, the rest), so the reconcile never settles one still under way
    MOVE_STALE_S = 7200.0
    # a take another change left behind (an API worker that stopped) is taken over after this, as the API's changes do
    # (RESIZE_STALE_S); a moving row's own take is never taken over: no change takes a moving row
    MOVE_TAKE_OVER_S = 900.0

    def _move_targets(self, ctx, sb: dict[str, Any], host: Optional[str]) -> list[dict[str, Any]]:
        """The hosts a sandbox may move to, best first: enabled and up, not its own, with its engine and the same CPU
        fingerprint as its own (a memory snapshot restores only there), reporting that they take moves (a CA to check
        the old host's certificate, decision D28). `host`: only that one, checked the same way."""
        hosts = {h["name"]: h for h in db.host_list(ctx)}
        src = hosts.get(sb["host"]) or {}
        fp = (src.get("fingerprints") or {}).get(sb["engine"])
        if not ((src.get("capacity") or {}).get("moves") or {}).get("offer"):
            raise exception.Conflict(reason="the sandbox's host cannot send a sandbox to another host: its data path has "
                                            "no TLS, or its agent is from before moves (decision D28)")
        out = []
        for name, h in hosts.items():
            if name == sb["host"] or (host is not None and name != host):
                continue
            moves_cap = (h.get("capacity") or {}).get("moves") or {}
            if (h.get("disabled") or not host_is_up(h) or sb["engine"] not in (h.get("engines") or [])
                    or not fp or (h.get("fingerprints") or {}).get(sb["engine"]) != fp or not moves_cap.get("take")):
                continue
            out.append(h)
        if not out:
            raise exception.NoValidHost(
                reason="no other host can take the sandbox: an enabled host with its engine, the same CPU and a CA to "
                       "check its host's data path certificate is needed",
                details=f"from {sb['host']}" + (f", asked for {host}" if host else ""))
        return sorted(out, key=lambda h: h["name"])

    def _booking_on(self, sb: dict[str, Any], h: dict[str, Any], with_vm: bool) -> dict[str, dict[str, Any]]:
        allocs = pclient.allocations_for(sb["vcpus"], sb["memory_mb"], sb["disk_gb"], pclient.host_mode(h),
                                         h["compute_rp_uuid"], h["sandredu_rp_uuid"])
        return allocs if with_vm else pclient.without_vm(allocs)

    def move_sandbox(self, ctx, sandbox_id: str, host: Optional[str] = None) -> dict[str, Any]:
        """A sandbox moved to another host (decision D26): booked there next to its own booking (one consumer, both
        hosts' providers, so the reconcile's heal leaves it alone), saved by its old host and offered under a one-time
        token, pulled over TLS by its new host (decision D28), which binds its port, plugs it and restores it; then the
        row names the new host, the old booking goes and the old host releases its copy. Under the row's take (one
        change of a sandbox at a time) with status `moving` meanwhile. Any failure before the restore on the new host
        rolls it back: the new host discards what it took, the old host binds the port back and restores the sandbox
        there, and the booking is the old host's again."""
        sb = db.sandbox_get(ctx, sandbox_id)
        if sb["status"] not in db.LIVE_STATUSES or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sandbox_id} is {sb['status']}: only a running, paused or "
                                            "suspended sandbox can move")
        from sandredu import engines as engines_mod

        if not engines_mod.can_suspend(sb["engine"]):
            raise exception.Conflict(reason=f"sandboxes of engine {sb['engine']} cannot move: a move writes the sandbox "
                                            "to disk as a suspend does")
        if sb.get("volumes"):
            raise exception.Conflict(reason=f"sandbox {sandbox_id} has a volume attached: detach it before the move")
        decision = dict(sb.get("decision") or {})
        if decision.get("path") == "warm" and not decision.get("post_claim_at"):
            raise exception.Conflict(reason=f"sandbox {sandbox_id} is still being handed over from the warm pool: move "
                                            "it in a moment")
        if not CONF.data_path.secret:
            # the new host's token is made from its key, which the conductor derives from the secret: nothing that
            # crosses RPC lets another reader fetch the files (review of the moves, finding 7)
            raise exception.Conflict(reason="a move needs [data_path] secret on the conductor (decision D28)")
        src = sb["host"]
        targets = self._move_targets(ctx, sb, host)
        src_url = (next((h for h in db.host_list(ctx) if h["name"] == src), None) or {}).get("data_url") or ""
        if not src_url.startswith("https://"):
            raise exception.Conflict(reason="the sandbox's host has no TLS data path: a move goes over TLS only "
                                            "(decision D28)")
        taken = db.sandbox_take_resize(ctx, sandbox_id, stale_before=_now() - datetime.timedelta(
            seconds=self.MOVE_TAKE_OVER_S), statuses=db.LIVE_STATUSES)
        if taken is None:
            raise exception.Conflict(reason=f"sandbox {sandbox_id} is being resized, suspended, resumed or moved, or is "
                                            "no longer live: try again in a moment")
        move_id = str(uuid.uuid4())
        try:
            before = self.placement.get_allocations(sandbox_id)
        except pclient.PlacementError:
            db.sandbox_finish_transition(ctx, sandbox_id, taken, None, ())
            raise
        own = {rp: a["resources"] if "resources" in a else a for rp, a in (before.get("allocations") or {}).items()}
        svc_project, svc_user = self.service_ids()
        owner = (before.get("project_id") or svc_project, before.get("user_id") or svc_user)
        with_vm = sb["status"] != "suspended"
        dst = None
        for h in targets:
            # booked there first, beside its booking here: nothing is copied without room for it
            try:
                if self.placement.put_allocations(sandbox_id, {**own, **self._booking_on(sb, h, with_vm)}, *owner,
                                                  must_exist=True):
                    dst = h
                    break
                break                              # its booking went (a delete): nothing to move
            except pclient.PlacementUnavailable:
                db.sandbox_finish_transition(ctx, sandbox_id, taken, None, ())
                raise
            except pclient.PlacementError as e:
                LOG.info("sandbox %s: %s has no room for it (%s)", sandbox_id, h["name"], e)
        if dst is None:
            db.sandbox_finish_transition(ctx, sandbox_id, taken, None, ())
            raise exception.NoValidHost(reason="no host that can take the sandbox has room for it now",
                                        details=", ".join(h["name"] for h in targets))
        move = {"id": move_id, "from": src, "to": dst["name"], "started_at": _now().isoformat(), "status": sb["status"]}
        if not db.sandbox_move_begin(ctx, sandbox_id, taken, {**decision, "move": move}):
            self._move_unbook(sandbox_id, own, owner)
            db.sandbox_finish_transition(ctx, sandbox_id, taken, None, ())
            raise exception.Conflict(reason=f"sandbox {sandbox_id} changed while its move began: try again")
        t0 = time.perf_counter()
        from sandredu.agent import moves as moves_mod
        from sandredu.common.datapath import derive_host_key

        token = moves_mod.move_token(derive_host_key(CONF.data_path.secret, dst["name"]), move_id, sandbox_id)
        offered = took = None
        try:
            # the old host gets the token's hash only; the new host makes the token itself, from its own key
            offered = self.agent.move_offer(ctx, src, sandbox_id, move_id, moves_mod.token_hash(token))
            took = self.agent.move_take(ctx, dst["name"], sandbox_id, move_id, src_url)
        except Exception as e:
            why = str(e).split("\n", 1)[0][:300]
            LOG.warning("sandbox %s: its move from %s to %s failed (%s); rolling it back", sandbox_id, src,
                        dst["name"], why)
            if self._move_roll_back(ctx, sb, decision, move, taken, own, owner):
                raise exception.Conflict(reason=f"the move failed and was rolled back: the sandbox is on its host as "
                                                f"before ({why})") from e
            raise exception.Conflict(reason=f"the move failed and could not be rolled back yet: the sandbox stays "
                                            f"moving until the reconcile settles it ({why})") from e
        state = took.get("state") or sb["status"]
        moved = db.sandbox_move_end(ctx, sandbox_id, taken, {"host": dst["name"], "status": state,
                                                             "decision": decision})
        if not moved:
            # its take is no longer this move's (it cannot be taken while moving, so this is not expected): both hosts'
            # copies and bookings stay as they are for an operator, never one released under the other (review of the
            # moves, finding 1)
            LOG.error("sandbox %s: restored on %s, but its row is no longer this move's; both copies are kept",
                      sandbox_id, dst["name"])
            raise exception.Conflict(reason="the sandbox was restored on its new host, but its row changed meanwhile: "
                                            "both hosts keep it until an operator settles it")
        try:
            self.agent.move_settle(ctx, dst["name"], sandbox_id, move_id)
        except Exception:  # noqa: BLE001 - its record goes after MOVE_SETTLE_S on its own
            LOG.warning("sandbox %s: %s could not settle its move now", sandbox_id, dst["name"], exc_info=True)
        try:
            # only the new host's booking from here, with the VM's vCPUs and memory unless it is suspended there
            self.placement.put_allocations(sandbox_id, self._booking_on(sb, dst, state != "suspended"), *owner)
        except pclient.PlacementError:
            LOG.exception("sandbox %s: its booking on %s could not be given back after its move; the reconcile's heal "
                          "takes it back", sandbox_id, src)
        try:
            self.agent.move_release(ctx, src, sandbox_id, move_id)
        except Exception:  # noqa: BLE001 - the old host's copy goes with the orphan check, its port untouched
            LOG.exception("sandbox %s: %s could not release its copy after the move", sandbox_id, src)
        took_ms = round((time.perf_counter() - t0) * 1000, 1)
        LOG.info("sandbox %s moved from %s to %s in %.1f ms (%s bytes)", sandbox_id, src, dst["name"], took_ms,
                 took.get("bytes"))
        return {"sandbox_id": sandbox_id, "from": src, "to": dst["name"], "state": state, "took_ms": took_ms,
                "save_ms": (offered or {}).get("save_ms"), "pull_ms": took.get("pull_ms"),
                "restore_ms": took.get("restore_ms"), "bytes": took.get("bytes")}

    def _resolve_moves(self, ctx) -> int:
        """Moves a conductor left half way (it stopped during one, or a rollback could not finish), once older than
        MOVE_STALE_S: the new host is asked. It runs the sandbox: the move is finished (the row names it, the booking is
        its alone, it settles, the old host releases its copy). It holds nothing: what it holds of the move goes, the old
        host binds the port back and restores the sandbox, and the booking is the old host's again. A host that does not
        answer leaves the move for the next pass."""
        settled = 0
        hosts = {h["name"]: h for h in db.host_list(ctx)}
        for sb in db.sandbox_list(ctx, statuses=["moving"]):
            sid = sb["id"]
            decision = dict(sb.get("decision") or {})
            move = decision.pop("move", None) or {}
            taken = sb.get("resizing_at")
            try:
                started = datetime.datetime.fromisoformat(move["started_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if taken is None or _now() - started < datetime.timedelta(seconds=self.MOVE_STALE_S):
                continue
            src, dst = hosts.get(move.get("from")), hosts.get(move.get("to"))
            if dst is None:
                # whether its new host still runs it cannot be asked: never rolled back on a guess, which could make
                # two copies (third review, 3)
                LOG.error("sandbox %s: its move's new host %s is gone from the hosts' list; an operator settles it",
                          sid, move.get("to"))
                continue
            there = None
            saved_there = False
            if dst is not None:
                try:
                    there = (self.agent.action(ctx, dst["name"], sid, "status") or {}).get("state")
                except Exception as e:  # noqa: BLE001
                    name, _ = faults.remote_parts(e)
                    code = getattr(e, "code", None) or (getattr(e, "kwargs", None) or {}).get("code")
                    if not (name == "ShimError" and code in ("gone", "not_found", "saved")):
                        LOG.warning("sandbox %s: its move's new host %s does not answer (%s); asked again later", sid,
                                    dst["name"], name)
                        continue
                    there, saved_there = None, code == "saved"
            try:
                cur = self.placement.get_allocations(sid)
                svc_project, svc_user = self.service_ids()
                owner = (cur.get("project_id") or svc_project, cur.get("user_id") or svc_user)
                if there in ("running", "paused", "suspended"):
                    if db.sandbox_move_end(ctx, sid, taken, {"host": dst["name"], "status": there, "decision": decision}):
                        # settled before the booking write, which can fail and end this pass (third review, E)
                        try:
                            self.agent.move_settle(ctx, dst["name"], sid, move["id"])
                        except Exception:  # noqa: BLE001 - its report loop settles it after MOVE_IN_STALE_S
                            LOG.warning("sandbox %s: %s could not settle its move now", sid, dst["name"])
                        self.placement.put_allocations(sid, self._booking_on(sb, dst, there != "suspended"), *owner)
                        if src is not None:
                            self.agent.move_release(ctx, src["name"], sid, move["id"])
                        LOG.warning("sandbox %s: its move to %s, left half way, is finished", sid, dst["name"])
                        settled += 1
                    continue
                if src is None:
                    # checked before any discard: the new host's copy may be the only one left (third review, 1)
                    LOG.error("sandbox %s: its move left half way, and its old host is gone from the hosts' list; an "
                              "operator settles it", sid)
                    continue
                if saved_there:
                    # saved there: a take cut short (the move's own copy, which its discard removes), or a take that
                    # finished and was then saved for that host's maintenance (the sandbox lives there, and is restored
                    # there after it). Rolled back only in the first case (second review, A)
                    if not (self.agent.move_discard(ctx, dst["name"], sid, move["id"]) or {}).get("discarded"):
                        LOG.warning("sandbox %s: saved on %s, its move's new host, for that host's maintenance; its move "
                                    "is finished once it runs there again", sid, dst["name"])
                        continue
                else:
                    self.agent.move_discard(ctx, dst["name"], sid, move["id"])
                r = self.agent.move_abort(ctx, src["name"], sid, move["id"])
                if r.get("restored") not in ("restored", "not_saved"):
                    LOG.error("sandbox %s: its move left half way, and %s could not restore it: %s", sid, src["name"], r)
                    continue
                state = r.get("state") or move.get("status") or "suspended"
                if db.sandbox_move_end(ctx, sid, taken, {"status": state, "decision": decision}):
                    self.placement.put_allocations(sid, self._booking_on(sb, src, state != "suspended"), *owner)
                    LOG.warning("sandbox %s: its move to %s, left half way, is rolled back", sid, move.get("to"))
                    settled += 1
            except Exception:  # noqa: BLE001 - this sandbox again at the next pass; the others go on
                LOG.exception("sandbox %s: settling its move left half way failed", sid)
        return settled

    def _take_held(self, row: dict[str, Any]) -> bool:
        """A change holds the row now: a take younger than TAKE_STALE_S (an older one belongs to a worker that stopped,
        and is taken over by the next change)."""
        taken = row.get("resizing_at")
        if taken is None:
            return False
        if isinstance(taken, str):
            taken = datetime.datetime.fromisoformat(taken)
        return taken.replace(tzinfo=None) > _now().replace(tzinfo=None) - datetime.timedelta(seconds=self.TAKE_STALE_S)

    def _move_unbook(self, sandbox_id: str, own: dict[str, Any], owner: tuple[str, str]) -> None:
        try:
            self.placement.put_allocations(sandbox_id, own, *owner)
        except pclient.PlacementError:
            LOG.exception("sandbox %s: its booking on the new host could not be taken back; the reconcile's heal does",
                          sandbox_id)

    def _move_roll_back(self, ctx, sb: dict[str, Any], decision: dict[str, Any], move: dict[str, Any],
                        taken: datetime.datetime, own: dict[str, Any], owner: tuple[str, str]) -> bool:
        """A move that failed before its restore on the new host: the new host discards what it took (never the port);
        then the old host binds the port back and restores the sandbox from its own files. When the new host cannot
        say it holds nothing, the old host does not restore it (two copies would run): the row stays `moving` for the
        reconcile (resolve_moves) or an operator."""
        sid = sb["id"]
        try:
            self.agent.move_discard(ctx, move["to"], sid, move["id"])
        except Exception:  # noqa: BLE001
            LOG.exception("sandbox %s: its new host %s could not discard what it took; the move stays for the "
                          "reconcile", sid, move["to"])
            return False
        # always asked, offered or not: an offer whose answer did not come may have saved it all the same
        try:
            r = self.agent.move_abort(ctx, move["from"], sid, move["id"])
        except Exception:  # noqa: BLE001
            LOG.exception("sandbox %s: %s could not restore it after its move failed; the move stays for the "
                          "reconcile", sid, move["from"])
            return False
        if r.get("restored") not in ("restored", "not_saved"):
            LOG.error("sandbox %s: restoring it on %s after its move failed: %s; the move stays for the reconcile", sid,
                      move["from"], r)
            return False
        state = r.get("state") or sb["status"]
        self._move_unbook(sid, own, owner)
        return db.sandbox_move_end(ctx, sid, taken, {"status": state, "decision": decision})

    # a row left claiming whose agent cannot be asked is asked again by later reconciles for this long, then deleted
    # as before decision P40 (c)
    CLAIM_ASK_S = 3600.0

    def _claim_held(self, ctx, sb: dict[str, Any]) -> Optional[bool]:
        """Whether the owner process of a row left claiming holds its VM for the row's project, its claim having reached
        it (decision P40 (c)): True, False, or None when its agent could not be asked (or it is saved for its host's
        maintenance). A VM a warm create moved onto its owner's network is never marked so: that create writes before
        its answer, and its new port and address cannot be made again from what the agent reports."""
        if not sb.get("host") or not sb.get("project_id") or (sb.get("decision") or {}).get("network_attach"):
            return False
        try:
            st = self.agent.action(ctx, sb["host"], sb["id"], "status") or {}
        except Exception as e:  # noqa: BLE001
            name, _ = faults.remote_parts(e)
            kwargs = getattr(e, "kwargs", None)
            code = getattr(e, "code", None) or (kwargs.get("code") if isinstance(kwargs, dict) else None)
            if name == "ShimError" and code in ("gone", "not_found"):
                return False                       # no owner process on its host: nobody holds it
            LOG.info("sandbox %s: its agent on %s was not asked about its claim (%s)", sb["id"], sb["host"], name)
            return None
        owner = st.get("owner") if isinstance(st, dict) else None
        return isinstance(owner, dict) and owner.get("project_id") == sb["project_id"]

    ORPHAN_GRACE_S = 60.0
    ORPHAN_SKEW_S = 2.0
    VANISH_GRACE_S = 30.0         # a row this much older than the report: its start had begun when it was built

    @staticmethod
    def _report_time(built_at: Any) -> datetime.datetime:
        """When the report was built (the agent's clock, signed), or now for an unsigned one (naive UTC)."""
        if isinstance(built_at, (int, float)) and not isinstance(built_at, bool):
            return datetime.datetime.fromtimestamp(built_at, datetime.timezone.utc).replace(tzinfo=None)
        return _now()

    @classmethod
    def _too_new_for(cls, sb: dict[str, Any], built: datetime.datetime) -> bool:
        created = sb.get("created_at")
        if created is None:
            return False
        if isinstance(created, str):
            created = datetime.datetime.fromisoformat(created)
        return created > built - datetime.timedelta(seconds=cls.VANISH_GRACE_S)

    @classmethod
    def _just_deleted(cls, ctx, sandbox_id: str, built_at: Any = None) -> bool:
        """The sandbox's row says deleted, and the report naming it may have been built before that: deleted after
        `built_at` (the agent's clock, less ORPHAN_SKEW_S) when the report is signed, else less than ORPHAN_GRACE_S
        ago. Counting from when the conductor got the report kept a missed delete's VM up to a minute after its host
        was back, and called a report processed late an orphan list (review of 2026-11-07)."""
        try:
            row = db.sandbox_get(ctx, sandbox_id, include_deleted=True)
        except exception.NotFound:
            return False
        done = row.get("deleted_at")
        if row.get("status") != "deleted" or done is None:
            return False
        if isinstance(done, str):
            done = datetime.datetime.fromisoformat(done)
        if isinstance(built_at, (int, float)) and not isinstance(built_at, bool):
            built = datetime.datetime.fromtimestamp(built_at, datetime.timezone.utc).replace(tzinfo=None)
            return done > built - datetime.timedelta(seconds=cls.ORPHAN_SKEW_S)
        return (_now() - done).total_seconds() < cls.ORPHAN_GRACE_S

    def warm_ready(self, ctx, sandbox_id: str, result: dict[str, Any]) -> None:
        try:
            db.sandbox_update(ctx, sandbox_id, {"status": "warm", "timings": result.get("timings"),
                                                "port_id": result.get("port_id"),
                                                "ip_address": result.get("ip_address")},
                              expected_status=["building"])
        except exception.Conflict:
            LOG.info("warm VM %s finished after it was taken or deleted", sandbox_id)
        key = self._warm_key(ctx, sandbox_id)
        if key is not None:
            self._note_warm_outcome(ctx, key, failed=False)

    def warm_failed(self, ctx, sandbox_id: str, error: str) -> None:
        LOG.warning("warm VM %s failed: %s", sandbox_id, error)
        key = self._warm_key(ctx, sandbox_id)
        try:
            # only a row still being built, or warm (its warm_ready went out but the agent's cast then failed, and
            # the agent tried to destroy the VM before it sent this; a cleanup that failed is retried there, and the
            # orphan sweep destroys a VM a report still lists): a delete since rewrote nothing of it, sent its own
            # delete.end, and is no build failure to pause the target for (tenth to twelfth reviews)
            db.sandbox_update(ctx, sandbox_id, {"status": "error", "fault": error[:2000]},
                              expected_status=["building", "warm"])
        except (exception.Conflict, exception.NotFound):
            LOG.info("warm VM %s failed after it was deleted or taken; nothing to do", sandbox_id)
            return
        self.placement.delete_allocations(sandbox_id)
        try:
            db.sandbox_update(ctx, sandbox_id, {"status": "deleted", "deleted_at": _now()}, expected_status=["error"])
        except (exception.Conflict, exception.NotFound):
            pass                                        # a delete or the reconciler finished it meanwhile
        if key is None:
            return
        self._note_warm_outcome(ctx, key, failed=True)

    def _pause_key(self, key: tuple) -> tuple[dict[tuple, tuple[int, float]], tuple]:
        """The pauses a key's builds are under, and the key they are kept by: a set on a project's network has a
        seven-part key ([seam] warm_on_networks), paused as a whole, whatever the host (its failures are mostly the
        project's: its port quota, a full subnet, a group gone; and its VMs move between hosts: security review of
        2 Dec 2026, finding 6); the sandbox network's sets four, per host."""
        if len(key) == 7:
            return self._net_backoff, tuple(key[1:])
        return self._warm_backoff, key

    def _apply_warm_outcome(self, key: tuple, failed: bool) -> None:
        pauses, pkey = self._pause_key(key)
        if not failed:
            with self._warm_backoff_lock:
                if pauses.pop(pkey, None) is not None:
                    LOG.info("warm VMs of template %s (%s vCPU, %s MiB) on %s build again", key[1], key[2], key[3],
                             key[0])
            return
        # A build that fails fails again on the next pass (a broken template, a host problem): without a pause the
        # planner rebuilt two VMs every pass (measured: 256 failures in 5 minutes with warm_plan_interval = 2).
        with self._warm_backoff_lock:
            n = pauses.get(pkey, (0, 0.0))[0] + 1
            wait = min(CONF.conductor.warm_plan_interval * 2 ** (n - 1), CONF.conductor.warm_retry_max_s)
            pauses[pkey] = (n, time.monotonic() + wait)
        LOG.warning("warm VMs of template %s (%s vCPU, %s MiB) on %s: %d failed builds in a row, next try in %ds",
                    key[1], key[2], key[3], key[0], n, wait)

    def _note_warm_outcome(self, ctx, key: tuple[str, str, int, int], failed: bool) -> None:
        """A warm build's result reaches one conductor (agents cast it to the topic), but the pause it starts or ends
        lives in the planning conductor's memory: with three conductors the planner saw about a third of the
        failures, and after a failover its leftover pauses ended only when a success happened to reach it (review
        for issue #14, 2026-11-12). Apply it here, and send it to the plan_warm lease holder when that is another
        conductor."""
        self._apply_warm_outcome(key, failed)
        if self._leading_plan or rpc.TRANSPORT is None:
            return
        try:
            holder = db.lease_holder(ctx, "plan_warm")
            if not holder or holder == self.lease_holder:
                return
            from sandredu.conductor.rpcapi import ConductorAPI
            if len(key) == 7:
                # a set on a project's network: a method of its own, which a conductor from before does not have (it
                # logs the unknown method), so its pauses, whose four-part keys it publishes, never get this key
                ConductorAPI().net_warm_outcome(ctx, holder.rsplit(":", 1)[0], list(key), failed)
            else:
                ConductorAPI().warm_outcome(ctx, holder.rsplit(":", 1)[0], list(key), failed)
        except Exception:  # noqa: BLE001 - the planner then pauses or resumes at its own next result, as before
            LOG.debug("sending a warm build's outcome to the planning conductor failed", exc_info=True)

    def warm_outcome(self, ctx, key: list, failed: bool) -> None:
        """RPC from another conductor: a warm build's result that reached it (see _note_warm_outcome)."""
        if len(key) != 4:
            return                          # a set on a project's network comes through net_warm_outcome
        self._apply_warm_outcome(tuple(key), failed)

    def net_warm_outcome(self, ctx, key: list, failed: bool) -> None:
        """RPC from another conductor: the result of a warm build for a set on a project's network ([seam]
        warm_on_networks; the seven parts of db.net_warm_key)."""
        if len(key) != 7:
            return
        self._apply_warm_outcome(tuple(key), failed)

    def _warm_may_build(self, key: tuple) -> bool:
        """False while a failing target's pause runs; when it is over, re-arm the pause for the probe being built."""
        now = time.monotonic()
        pauses, pkey = self._pause_key(key)
        with self._warm_backoff_lock:
            if pkey not in pauses:
                return True
            n, next_try = pauses[pkey]
            if next_try > now:
                return False
            wait = min(CONF.conductor.warm_plan_interval * 2 ** (n - 1), CONF.conductor.warm_retry_max_s)
            pauses[pkey] = (n, now + wait)
            return True

    @staticmethod
    def _warm_key(ctx, sandbox_id: str) -> Optional[tuple]:
        try:
            sb = db.sandbox_get(ctx, sandbox_id, include_deleted=True)
        except exception.NotFound:
            return None
        if sb.get("warm_project_id"):
            return db.net_warm_key(sb)          # a VM of a set on a project's network: its own pauses
        return (sb["host"], sb["template_id"], sb["vcpus"], sb["memory_mb"])

    def warm_backoff(self) -> dict[tuple[str, str, int, int], dict[str, float]]:
        """Targets whose warm builds are paused after failures: failures in a row and seconds until the next try."""
        now = time.monotonic()
        with self._warm_backoff_lock:
            return {k: {"failures": n, "retry_in_s": max(0.0, round(t - now, 1))}
                    for k, (n, t) in self._warm_backoff.items()}

    # -- periodic: warm planning ----------------------------------------------------------------------------
    @staticmethod
    def _image_generation(t: dict[str, Any]) -> Optional[str]:
        """The generation of the template's images (sandredu-manage template set-image), or None for images never
        replaced."""
        return (t.get("extra") or {}).get("image_generation") if isinstance(t.get("extra"), dict) else None

    @staticmethod
    def _warm_range(t: dict[str, Any], vcpus: int, memory_mb: int) -> Optional[dict[str, int]]:
        """The elastic range a warm VM of this template and size is built for now (docs/elastic.md), or None."""
        from sandredu.engines import base as engines_base

        try:
            return engines_base.elastic_range(t.get("extra") if isinstance(t.get("extra"), dict) else None,
                                              vcpus, memory_mb)
        except (TypeError, ValueError):
            return None

    def _warm_generations(self, ctx, templates: dict[str, dict[str, Any]]) -> tuple[dict, dict]:
        """The warm VMs (ready or being built) whose recorded range differs from what their template gives at their
        size now (`sandredu-manage template set-elastic` changed it): {key: [rows]}; and how many ready ones per key
        are not (fresh). A row from before the range was recorded counts as built without one."""
        stale: dict[tuple, list[dict[str, Any]]] = {}
        fresh_ready: dict[tuple, int] = {}
        for s in db.sandbox_list(ctx, statuses=["warm", "building"], include_warm=True):
            t = templates.get(s.get("template_id"))
            # a VM on a project's network is planned by _plan_network_warm, which replaces its stale ones itself
            if s.get("project_id") is not None or t is None or s.get("warm_project_id"):
                continue
            key = (s["host"], s["template_id"], s["vcpus"], s["memory_mb"])
            built = (s.get("decision") or {}).get("elastic")
            # or built from other images (sandredu-manage template set-image): replaced the same way
            if built != self._warm_range(t, s["vcpus"], s["memory_mb"]) or \
                    (s.get("decision") or {}).get("image_generation") != self._image_generation(t):
                stale.setdefault(key, []).append(s)
            elif s["status"] == "warm":
                fresh_ready[key] = fresh_ready.get(key, 0) + 1
        return stale, fresh_ready

    def plan_warm(self, ctx=None) -> dict[str, int]:
        ctx = ctx or sctx.get_admin_context()
        view = self.view(ctx)
        if CONF.seam.warm_max_per_template > 0 or CONF.seam.driver != "default":
            # demand for warm sets sized from it (P21) and for a remote seam; one indexed query per plan
            view.recent_claims, view.recent_misses = self.recent_creates(ctx, view.templates)
            view.ready = db.warm_counts(ctx, statuses=("warm",))
        disabled = {h["name"] for h in view.hosts if h.get("disabled")}
        # a host whose agent stopped reporting gets no new warm VMs; unlike a disabled host it keeps the ones it has
        # (removing their rows would orphan their processes when the agent comes back)
        down = {h["name"] for h in view.hosts if not host_is_up(h)}
        net_rows: list[dict[str, Any]] = []
        if CONF.seam.warm_on_networks:
            # warm VMs already on projects' networks (docs/warm-networks.md section 11): the seam needs the demand
            # and these sets' counts; with the option off they are removed with the others nobody asked for (below)
            since = _now() - datetime.timedelta(seconds=CONF.seam.warm_window_s)
            view.network_demand = db.network_demand(
                ctx, since, CONF.neutron.sandbox_network_id or None,
                sizes={t["id"]: (t.get("vcpus"), t.get("memory_mb")) for t in view.templates})
            net_rows = db.warm_network_rows(ctx)
            view.network_warm = dict(collections.Counter(db.net_warm_key(r) for r in net_rows))
        # whatever the seam plugin answers, a disabled host gets no warm VMs (and loses the ones it has, below)
        targets = [t for t in seam_base.targets_at_least(self.seam.warm_targets(view))
                   if t.host not in disabled and t.host not in down]
        # the sets on projects' networks are planned apart (_plan_network_warm), with their own key and pauses
        net_targets = [t for t in targets if t.network_id] if CONF.seam.warm_on_networks else []
        targets = [t for t in targets if not t.network_id]
        # pauses of targets that are gone (template deleted, host disabled or down) end with them (measured: a deleted
        # template's pause stayed in the hosts API, RUNLOG 09:39)
        live_keys = {(t.host, t.template_id, t.vcpus, t.memory_mb) for t in targets}
        with self._warm_backoff_lock:
            for k in [k for k in self._warm_backoff if k not in live_keys]:
                del self._warm_backoff[k]
        project_id, user_id = self.service_ids()
        made = trimmed = 0
        templates = {t["id"]: t for t in view.templates}
        stale, fresh_ready = self._warm_generations(ctx, templates)
        for tgt in targets:
            key = (tgt.host, tgt.template_id, tgt.vcpus, tgt.memory_mb)
            # warm VMs built for another elastic range than their template has now are not counted: their
            # replacements are built beside them, and they go below once those are ready
            have = view.warm.get(key, 0) - len(stale.get(key, ()))
            t = templates.get(tgt.template_id)
            if t is None:
                continue
            missing = tgt.count - have
            if missing > 0 and not self._warm_may_build(key):
                missing = 0
            elif missing > 0 and key in self._warm_backoff:
                missing = 1                    # a single probe after failures; its result ends or extends the pause
            no_room = False
            for _ in range(max(0, missing)):
                sid = str(uuid.uuid4())
                size = seam_base.SizeDecision(vcpus=tgt.vcpus, memory_mb=tgt.memory_mb, disk_gb=t["disk_gb"],
                                              engine=t["engine"])
                req = seam_base.SandboxRequest(project_id=project_id, user_id=user_id, template=t)
                # warm VMs are placed on the host the seam named; Placement still has to agree
                host_view = seam_base.CloudView(hosts=[h for h in view.hosts if h["name"] == tgt.host],
                                                templates=view.templates, warm=view.warm)
                try:
                    host, _ = self._allocate(ctx, sid, size, req, host_view, project_id, user_id)
                except exception.NoValidHost as e:
                    # a full host stays full for a while: one line per target every 5 minutes, not every pass
                    # (132 lines in an hour during a burst test on 2026-11-07)
                    # (its own name: `key` is the target's, which the replacement of stale warm VMs below uses)
                    log_key, now_m = (t["id"], tgt.host), time.monotonic()
                    if now_m - self._unplaceable_logged.get(log_key, -1e9) >= 300:
                        self._unplaceable_logged[log_key] = now_m
                        LOG.info("warm target %s on %s not placeable: %s (again at most every 5 minutes)",
                                 t["name"], tgt.host, e)
                    else:
                        LOG.debug("warm target %s on %s not placeable: %s", t["name"], tgt.host, e)
                    no_room = True
                    break
                sb = db.sandbox_create(ctx, {
                    "id": sid, "template_id": t["id"], "engine": t["engine"], "host": host, "vcpus": tgt.vcpus,
                    "memory_mb": tgt.memory_mb, "disk_gb": t["disk_gb"], "status": "building",
                    "network_id": CONF.neutron.sandbox_network_id or None,
                    # the range its VM is built for, which the next plans compare with the template's (stale)
                    "decision": {"warm": True, "reason": tgt.reason,
                                 "elastic": self._warm_range(t, tgt.vcpus, tgt.memory_mb),
                                 "image_generation": self._image_generation(t)}})
                self.agent.fill_warm(ctx, host, sb, t)
                made += 1
            old = [s for s in stale.get(key, ()) if s["status"] == "warm"]
            if old:
                # at most `count` ready ones: a stale one goes once a fresh one is ready to take its place, and one
                # each plan when the host has no room to build a fresh one beside it (it would stay stale for good)
                drop = max(0, fresh_ready.get(key, 0) + len(old) - tgt.count)
                if no_room:
                    drop = max(drop, 1)
                for s in old[:drop]:
                    LOG.info("warm VM %s of template %s on %s was built for another elastic range or from other "
                             "images: replaced",
                             s["id"], t["name"], tgt.host)
                    if self._delete_warm(ctx, s["id"]):        # never one a customer claimed since the list
                        trimmed += 1
            if have > tgt.count:
                extra = [s for s in db.sandbox_list(ctx, statuses=["warm"], host=tgt.host, include_warm=True)
                         if s["template_id"] == tgt.template_id and not s.get("warm_project_id")][: have - tgt.count]
                for s in extra:
                    if self._delete_warm(ctx, s["id"]):
                        trimmed += 1
        # warm VMs nobody asked for any more (template deleted or disabled, host gone from the targets)
        wanted = {(t.host, t.template_id, t.vcpus, t.memory_mb) for t in targets}
        for s in db.sandbox_list(ctx, statuses=["warm"], include_warm=True):
            if s["host"] in down:
                continue
            if s.get("warm_project_id"):
                # on a project's network: planned below while [seam] warm_on_networks is on, removed once it is off
                if not CONF.seam.warm_on_networks and s["project_id"] is None and self._delete_warm(ctx, s["id"]):
                    trimmed += 1
                continue
            if s["project_id"] is None and (s["host"], s["template_id"], s["vcpus"], s["memory_mb"]) not in wanted:
                if self._delete_warm(ctx, s["id"]):
                    trimmed += 1
        n_made = n_trimmed = 0
        if CONF.seam.warm_on_networks:
            n_made, n_trimmed = self._plan_network_warm(ctx, view, net_targets, net_rows, templates, down, disabled)
        self._publish_warm_backoff(ctx, view.hosts)
        return {"created": made + n_made, "trimmed": trimmed + n_trimmed}

    def _plan_network_warm(self, ctx, view: seam_base.CloudView, targets: list[seam_base.WarmTarget],
                           rows: list[dict[str, Any]], templates: dict[str, dict[str, Any]], down: set[str],
                           disabled: set[str]) -> tuple[int, int]:
        """[seam] warm_on_networks (docs/warm-networks.md section 11): warm VMs already plugged into projects' own
        networks, planned apart from the sandbox network's sets, with their own key (db.net_warm_key), counts and
        pauses. Whatever the seam answered: only on hosts that are enabled, up and report warm_on_networks, never on the
        sandbox network, at most [seam] warm_per_network per set and [seam] warm_network_max_per_host per host. Trims
        first, so a host never holds more than its targets: VMs of sets nobody wants any more (the project's last
        sandbox there ended, no create there in [seam] warm_window_s, the option off, a host that cannot hold them),
        VMs above their set's count, and VMs built from other images or for another range than their template gives
        now (rebuilt, not kept until a fresh one is ready: a create meanwhile takes the move or the cold path). Then
        builds what is missing as the sandbox network's sets are built, with the network, the project and the groups
        on the row: the agent makes the port in that project with those groups (AgentManager._start_vm). Returns (made,
        trimmed). A host that stopped reporting keeps its VMs and their rows (its agent comes back to them), so its
        project's network stays held by them until it reports again or is disabled."""
        made = trimmed = 0
        sandbox_net = CONF.neutron.sandbox_network_id or None
        per_set = max(0, int(CONF.seam.warm_per_network or 0))
        per_host = max(0, int(CONF.seam.warm_network_max_per_host or 0))
        per_project = max(0, int(CONF.seam.warm_network_max_per_project or 0))
        capable = {h["name"] for h in view.hosts if seam_base.preplug_capable(h)}
        wanted: dict[tuple, int] = {}
        meta: dict[tuple, seam_base.WarmTarget] = {}
        for t in sorted(targets, key=lambda t: (t.host, t.project_id or "", t.network_id or "")):
            tpl = templates.get(t.template_id)
            if t.host in disabled or t.host in down or t.host not in capable or not t.project_id \
                    or not t.network_id or t.network_id == sandbox_net or t.count <= 0 or tpl is None:
                continue
            if (t.vcpus, t.memory_mb) != (tpl.get("vcpus"), tpl.get("memory_mb")):
                continue                    # only the template's own size: never billed, never in a quota
            key = (t.host, t.template_id, t.vcpus, t.memory_mb, t.project_id, t.network_id,
                   db.groups_key(None if t.groups is None else list(t.groups)))
            set_left = per_set - sum(n for k, n in wanted.items() if k[1:] == key[1:])
            host_left = per_host - sum(n for k, n in wanted.items() if k[0] == key[0])
            project_left = per_project - sum(n for k, n in wanted.items() if k[4] == key[4])
            n = min(t.count, set_left, host_left, project_left)
            if n > 0:
                wanted[key] = wanted.get(key, 0) + n
                meta[key] = t
        with self._warm_backoff_lock:
            sets = {k[1:] for k in wanted}
            for k in [k for k in self._net_backoff if k not in sets]:
                del self._net_backoff[k]
        by_key: dict[tuple, list[dict[str, Any]]] = {}
        for r in rows:
            by_key.setdefault(db.net_warm_key(r), []).append(r)
        for key, rs in by_key.items():
            if key[0] in down:
                continue
            t = templates.get(key[1])
            fresh = [r for r in rs if t is not None
                     and (r.get("decision") or {}).get("elastic") == self._warm_range(t, r["vcpus"], r["memory_mb"])
                     and (r.get("decision") or {}).get("image_generation") == self._image_generation(t)]
            drop = [r for r in rs if r not in fresh and r["status"] == "warm"]
            gone = [r for r in rs if not wanted.get(key) and r["status"] == "building"]
            extra = len(fresh) - wanted.get(key, 0)
            if extra > 0:
                # ready ones; one being built goes at a later pass, once it is ready, unless its set is not wanted at
                # all: then now, so a build in flight does not hold the project's network until it ends (finding 5)
                drop += [r for r in fresh if r["status"] == "warm"][:extra]
            for r in drop + gone:
                # never one a customer claimed since the list
                if self._delete_warm(ctx, r["id"], building=r["status"] == "building"):
                    trimmed += 1
                    LOG.info("warm VM %s on network %s of project %s left its set (%s)", r["id"], key[5], key[4],
                             "stale" if r not in fresh else "not wanted")
            by_key[key] = [r for r in fresh if r not in drop and r not in gone]
        project_id, user_id = self.service_ids()
        for key, count in sorted(wanted.items()):
            missing = count - len(by_key.get(key, ()))
            t = templates.get(key[1])
            if missing <= 0 or t is None or not self._warm_may_build(key):
                continue
            with self._warm_backoff_lock:
                if key[1:] in self._net_backoff:
                    missing = 1                # a single probe after failures; its result ends or extends the pause
            tgt = meta[key]
            groups = None if tgt.groups is None else list(tgt.groups)
            for _ in range(missing):
                sid = str(uuid.uuid4())
                size = seam_base.SizeDecision(vcpus=key[2], memory_mb=key[3], disk_gb=t["disk_gb"], engine=t["engine"])
                req = seam_base.SandboxRequest(project_id=project_id, user_id=user_id, template=t)
                host_view = seam_base.CloudView(hosts=[h for h in view.hosts if h["name"] == key[0]],
                                                templates=view.templates, warm=view.warm)
                try:
                    host, _ = self._allocate(ctx, sid, size, req, host_view, project_id, user_id)
                except exception.NoValidHost as e:
                    log_key, now_m = (t["id"], key[0]), time.monotonic()
                    if now_m - self._unplaceable_logged.get(log_key, -1e9) >= 300:
                        self._unplaceable_logged[log_key] = now_m
                        LOG.info("warm target %s on network %s on %s not placeable: %s (again at most every 5 "
                                 "minutes)", t["name"], key[5], key[0], e)
                    break
                sb = db.sandbox_create(ctx, {
                    "id": sid, "template_id": t["id"], "engine": t["engine"], "host": host, "vcpus": key[2],
                    "memory_mb": key[3], "disk_gb": t["disk_gb"], "status": "building",
                    "network_id": key[5], "warm_project_id": key[4], "warm_groups": key[6],
                    "decision": {"warm": True, "reason": tgt.reason,
                                 "elastic": self._warm_range(t, key[2], key[3]),
                                 "image_generation": self._image_generation(t),
                                 # kept through a claim (db.BUILT_KEYS): which network, project and groups it was
                                 # built for
                                 "preplugged": {"network_id": key[5], "project_id": key[4], "groups": groups},
                                 # the port's groups, as a cold create's decision names them (the agent reads it:
                                 # NetworkManager.prepare); none: the project's default group
                                 **({"network": {"security_groups": groups}} if groups is not None else {})}})
                self.agent.fill_warm(ctx, host, sb, t)
                made += 1
        return made, trimmed

    def _publish_warm_backoff(self, ctx, hosts: list[dict[str, Any]]) -> None:
        """Write the paused warm targets into each host's row (hosts.warm_backoff), so the hosts API and
        GET /v1/metrics show them; the pause itself lives in the planning conductor's memory (issue #7). A row is
        written only when it differs from what the database holds (not from what this process last wrote: a new
        conductor must also clear what its predecessor left, measured RUNLOG 09:41)."""
        now_m, now_w = time.monotonic(), time.time()
        with self._warm_backoff_lock:
            items = list(self._warm_backoff.items())
        per: dict[str, dict[str, Any]] = {h["name"]: {} for h in hosts}
        for key, (n, next_try) in items:
            if len(key) != 4:
                continue                        # never in this map; a set on a project's network is not published
            host, tid, vcpus, mem = key
            at = datetime.datetime.fromtimestamp(round(now_w + next_try - now_m), datetime.timezone.utc)
            per.setdefault(host, {})[f"{tid}:{vcpus}c{mem}m"] = {"failures": n,
                                                                 "retry_at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}
        stored = {h["name"]: h.get("warm_backoff") or {} for h in hosts}
        for host, state in per.items():
            if stored.get(host, {}) == state:
                continue
            try:
                db.host_update(ctx, host, {"warm_backoff": state or None})
            except exception.NotFound:
                pass
            except Exception:  # noqa: BLE001
                LOG.exception("recording the warm-build pauses of %s failed", host)

    @staticmethod
    def _delete_floating_ip(sb: dict[str, Any]) -> bool:
        """The floating IP sandredu made for the sandbox (decision D14), as the service: deleted, or, when it was asked
        with keep_on_delete, detached and left in its owner's project (the owner releases it once nothing forwards to
        it: a deleted address goes back to the pool, and a name still forwarding there would serve the next project
        that draws it; review of b574558). True when sandredu holds nothing more of it; False when the call failed,
        and the id stays on the row for the reconciler."""
        fip = sb.get("floating_ip_id")
        if not fip:
            return True
        keep = bool(sb.get("floating_ip_keep"))
        try:
            from sandredu.agent.network import Neutron
            if keep:
                Neutron().disassociate_floatingip(fip)
            else:
                Neutron().delete_floatingip(fip)
            return True
        except Exception:  # noqa: BLE001 - the sandbox's delete goes on; its floating IP is tried again
            LOG.exception("sandbox %s: %s its floating IP %s failed; the reconciler tries again", sb["id"],
                          "detaching" if keep else "deleting", fip)
            return False

    def _remove_orphan_snapshots(self, ctx, host: str, on_disk: list[str]) -> None:
        """User snapshots a host holds that have no row the API still uses (decision D14): the files of a snapshot
        whose answer came after the API gave up on it, or of one whose row was deleted while its host was down. The
        host reports only directories that have not changed for a while (the agent's SNAPSHOT_REPORT_AFTER_S), so a
        snapshot still being written is not among them. Removed by a delete sent to the host (review of d3b45e6,
        finding 3)."""
        known = {s["id"] for s in db.snapshot_list(ctx, host=host,
                                                  statuses=["creating", "available", "deleting", "error"])}
        for snap_id in sorted(set(on_disk) - known):
            if not isinstance(snap_id, str) or not _SNAP_ID.fullmatch(snap_id):
                continue
            LOG.warning("snapshot %s is on %s with no row; removing its files", snap_id, host)
            try:
                self.agent.delete_snapshot_async(ctx, host, snap_id)
            except Exception:  # noqa: BLE001
                LOG.exception("removing orphan snapshot %s on %s failed; the next report retries", snap_id, host)

    # A snapshot row left in creating or deleting this long by an API worker that stopped during its call (a snapshot's
    # call waits at most agent/rpcapi.py SNAPSHOT_RPC_S, a delete's 60 s)
    SNAPSHOT_STALE_S = 900

    def _reconcile_snapshots(self, ctx) -> int:
        """Snapshot rows an API worker left in the middle (a restart during the call): one in creating is deleted and
        its files removed (its answer will never come); one in deleting is deleted again. Before this they stayed so
        for good, a DELETE answered 409, and the project's limit counted them (review of d3b45e6, finding 3)."""
        fixed = 0
        before = _now() - datetime.timedelta(seconds=self.SNAPSHOT_STALE_S)
        for s in db.snapshot_stale(ctx, ["creating", "deleting"], before):
            LOG.warning("snapshot %s has been %s since %s; %s", s["id"], s["status"],
                        s.get("updated_at") or s.get("created_at"), "deleting it" if s["status"] == "creating"
                        else "finishing its delete")
            try:
                if s["status"] == "deleting":
                    self.agent.delete_snapshot(ctx, s["host"], s["id"])
                else:
                    self.agent.delete_snapshot_async(ctx, s["host"], s["id"])
                db.snapshot_update(ctx, s["id"], {"status": "deleted", "deleted_at": _now(),
                                                  **({"fault": "interrupted while it was taken"}
                                                     if s["status"] == "creating" else {})},
                                   expected_status=[s["status"]])
                fixed += 1
            except Exception:  # noqa: BLE001 - the next reconcile tries again
                LOG.exception("finishing snapshot %s failed", s["id"])
        return fixed

    NO_END_MARK_S = 3600.0          # how often each host is told its sandboxes with no end (P39)

    def _mark_no_end(self, ctx) -> int:
        """Each host told which of its sandboxes have no end, so their live logs go into day parts and age (P39). Once
        an hour from the reconcile; casts, so a host that is down holds up nothing (it is told at the next run).
        Returns how many sandboxes were named."""
        by_host: dict[str, list[str]] = {}
        for sb in db.sandbox_list(ctx, statuses=["running", "paused", "suspended"]):
            if sb.get("expires_at") is None and sb.get("host"):
                by_host.setdefault(sb["host"], []).append(sb["id"])
        for host, ids in sorted(by_host.items()):
            try:
                self.agent.mark_no_end(ctx, host, sorted(ids))
            except Exception:  # noqa: BLE001
                LOG.warning("could not tell %s its sandboxes with no end; the next run tries again", host,
                            exc_info=True)
        return sum(len(v) for v in by_host.values())

    def reconcile(self, ctx=None) -> dict[str, int]:
        ctx = ctx or sctx.get_admin_context()
        expired = stuck = finished = 0
        if time.monotonic() - getattr(self, "_no_end_marked_at", -self.NO_END_MARK_S) >= self.NO_END_MARK_S:
            self._no_end_marked_at = time.monotonic()
            try:
                self._mark_no_end(ctx)
            except Exception:  # noqa: BLE001 - the rest of the reconcile still runs
                LOG.exception("naming the sandboxes with no end to their hosts failed")
        # error rows too: one whose owner process died kept its Placement allocation until someone deleted it (a
        # sandbox left by a failed create on 2026-11-07 stayed in error past its lifetime). Only sandboxes that have an
        # end: one with no end (expires_at null, decision D20) lives until it is deleted
        for sb in db.sandbox_list(ctx, statuses=["running", "paused", "suspended", "error"]):
            now = _now()
            if sb.get("expires_at") is not None and sb["expires_at"] < now:
                try:
                    self.delete_sandbox(ctx, sb["id"], expired_before=now)
                    expired += 1
                except exception.Conflict:
                    pass                                   # the owner deleted it, or extended it, meanwhile
                except Exception:  # noqa: BLE001
                    LOG.exception("deleting expired sandbox %s failed", sb["id"])
        # floating IPs whose delete failed with their sandbox's (decision D14): an address left would stay booked
        # to the owner, and stay pointed at by whatever name they gave it
        for sb in db.sandbox_floating_leftovers(ctx):
            if self._delete_floating_ip(sb):
                try:
                    db.sandbox_clear_floating_ip(ctx, sb["id"], sb["floating_ip_id"])
                except Exception:  # noqa: BLE001
                    LOG.exception("sandbox %s: could not record its floating IP as handled", sb["id"])
        # Deletes a conductor stopped in the middle of (a restart, a crash): the row stayed in deleting and kept its
        # Placement allocation (measured: four warm VMs kept 2 GiB of the host's memory booked after a redeploy).
        # Rows from before deleted_at marked the start have none and count as stale.
        stale = _now() - datetime.timedelta(seconds=CONF.conductor.delete_timeout)
        for sb in db.sandbox_list(ctx, statuses=["deleting"], include_warm=True):
            if sb.get("deleted_at") is None or sb["deleted_at"] < stale:
                LOG.warning("sandbox %s has been deleting since %s; finishing the delete", sb["id"],
                            sb.get("deleted_at") or "an unknown time")
                try:
                    self._finish_delete(ctx, sb)
                    finished += 1
                except Exception:  # noqa: BLE001
                    LOG.exception("finishing the delete of %s failed", sb["id"])
        # warm claims whose post_claim cast never arrived (the API process died right after answering), and those
        # whose conductor took the post-claim and stopped before it finished
        late = _now() - datetime.timedelta(seconds=60)
        stale = _now() - datetime.timedelta(seconds=self.POST_CLAIM_STALE_S)
        for sb in db.sandbox_list(ctx, statuses=["running", "paused", "suspended"]):
            d = sb.get("decision") or {}
            if d.get("path") != "warm" or d.get("post_claim_at") or not sb.get("claimed_at") \
                    or sb["claimed_at"] >= late:
                continue
            taken = sb.get("post_claim_at")
            if taken is not None and taken >= stale:
                continue                                 # a conductor is on it
            LOG.warning("sandbox %s: no post_claim since its claim at %s%s; doing it now", sb["id"],
                        sb["claimed_at"], f" (taken at {taken}, not finished)" if taken else "")
            try:
                self.post_claim(ctx, sb["id"], stale_before=stale)
            except Exception:  # noqa: BLE001
                LOG.exception("late post_claim of %s failed", sb["id"])
        limit = _now() - datetime.timedelta(seconds=CONF.conductor.build_timeout)
        # A warm claim lives only as long as its API request: a larger disk booked in Placement (up to 60 s), the
        # agent's claim (up to rpc_timeout), retries, and the API's own create_timeout; past all of that plus a
        # minute, a row still `claiming` was left by a request that failed after the agent claimed the VM (a
        # deadlock on the last update did that on 2025.1, and the VM ran for 10 minutes before this cleaned it up;
        # RUNLOG 2026-11-07 11:08). 240 s by default (review of 2026-11-07: 120 s left no margin for the grow).
        claim_limit = _now() - datetime.timedelta(seconds=CONF.api.create_timeout + CONF.api.rpc_timeout + 120)
        for sb in db.sandbox_list(ctx, statuses=["building", "claiming"], include_warm=True):
            started = sb.get("claimed_at") or sb.get("created_at")
            if started and started < (claim_limit if sb["status"] == "claiming" else limit):
                if sb["status"] == "claiming":
                    # Since decision P40 (c) (3 Dec 2026) a warm create answers before its running write lands: a row
                    # left claiming may be a sandbox its owner was told is running, whose write never landed (its API
                    # process died in those milliseconds). Its agent is asked first.
                    held = self._claim_held(ctx, sb)
                    if held:
                        try:
                            db.sandbox_update(ctx, sb["id"], {"status": "running"}, expected_status=["claiming"],
                                              return_row=False)
                            LOG.warning("sandbox %s: claimed at %s and held by its owner process, but its running "
                                        "write never landed; marked running", sb["id"], started)
                        except exception.Conflict:
                            pass                     # it changed meanwhile (deleted, or written at last)
                        except Exception:  # noqa: BLE001
                            LOG.exception("marking sandbox %s running failed; the next reconcile retries", sb["id"])
                        continue
                    if held is None and started >= claim_limit - datetime.timedelta(seconds=self.CLAIM_ASK_S):
                        continue                     # its agent could not be asked: asked again by the next reconcile
                LOG.warning("sandbox %s stuck in %s since %s; deleting", sb["id"], sb["status"], started)
                try:
                    self.delete_sandbox(ctx, sb["id"])
                    stuck += 1
                except Exception:  # noqa: BLE001
                    LOG.exception("cleanup of stuck sandbox %s failed", sb["id"])
        try:
            # usage of sandboxes deleted an hour ago whose final reading never came (their host was down at the
            # delete): the last reading taken is what they used
            usage_frozen = db.usage_freeze(ctx, _now() - datetime.timedelta(seconds=self.USAGE_FINAL_GRACE_S))
            if usage_frozen:
                LOG.info("froze the usage of %d deleted sandboxes that sent no final reading", usage_frozen)
        except Exception:  # noqa: BLE001
            LOG.exception("freezing the usage of deleted sandboxes failed; the next reconcile retries")
            usage_frozen = 0
        healed = self._heal_allocations(ctx)
        try:
            snapshots_fixed = self._reconcile_snapshots(ctx)
        except Exception:  # noqa: BLE001 - the rest of the reconcile still runs (measured: new code before its
            # schema, 2026-11-18, "Unknown column 'snapshots.fork'", stopped the template prune of that pass)
            LOG.exception("finishing interrupted snapshots failed; the next reconcile retries")
            snapshots_fixed = 0
        live = [t for t in db.template_list(ctx) if t.get("status") != "deleted"]   # delete is soft
        active = [t["id"] for t in live]
        images = sorted({t[k] for t in live for k in ("rootfs_image_id", "kernel_image_id") if t.get(k)})
        for h in db.host_list(ctx):
            try:
                self.agent.prune_templates(ctx, h["name"], active, images)
            except Exception:  # noqa: BLE001
                LOG.exception("asking %s to prune template files failed", h["name"])
        try:
            moves_settled = self._resolve_moves(ctx)
        except Exception:  # noqa: BLE001 - the next reconcile asks again
            LOG.exception("settling moves left half way failed; the next reconcile retries")
            moves_settled = 0
        return {"expired": expired, "stuck": stuck, "deletes_finished": finished, "snapshots_fixed": snapshots_fixed,
                "usage_frozen": usage_frozen, "moves_settled": moves_settled, **healed}

    def _heal_allocations(self, ctx) -> dict[str, int]:
        """Placement and the database agree on what each host holds (issue #1). `nova-manage placement audit
        --delete` (or an operator) can remove a live sandbox's allocation, after which its capacity could be booked
        twice; a create that failed half way can leave one behind. One call per host: what sandredu's provider
        holds, compared with the sandboxes the database places there. In shared mode also the shape [placement]
        book_vcpus asks (_heal_vcpu_shape)."""
        out = {"allocations_restored": 0, "allocations_removed": 0, "allocations_reshaped": 0}
        svc_project, svc_user = self.service_ids()
        seen_now: set[str] = set()
        for h in db.host_list(ctx):
            mode = pclient.host_mode(h)                 # the host's own (issue #21)
            child, root = h.get("sandredu_rp_uuid"), h.get("compute_rp_uuid")
            if not child or not root:
                continue
            try:
                held = self.placement.provider_allocations(child)
            except pclient.PlacementError:
                LOG.exception("reading the allocations of %s failed", h["name"])
                continue
            rows = {sb["id"]: sb for sb in db.sandbox_list(
                ctx, host=h["name"], statuses=["building", "claiming", "warm", "running", "paused", "suspended",
                                               "deleting"],
                include_warm=True)}
            for sid, sb in rows.items():
                if sid in held or sb["status"] not in ("warm", "running", "paused", "suspended"):
                    continue
                cur = db.sandbox_get(ctx, sid, include_deleted=True)     # it may have been deleted meanwhile
                if cur["status"] not in ("warm", "running", "paused", "suspended"):
                    continue
                owner = (cur["project_id"] or svc_project, cur["user_id"] or svc_user)
                if CONF.placement.allocation_project == "service" or cur["project_id"] is None:
                    owner = (svc_project, svc_user)
                LOG.warning("sandbox %s on %s had no allocation in Placement; restoring it", sid, h["name"])
                try:
                    allocs = pclient.allocations_for(cur["vcpus"], cur["memory_mb"], cur["disk_gb"], mode, root, child)
                    if cur["status"] == "suspended":
                        allocs = pclient.without_vm(allocs)        # its VM is gone (decision D14, item 4)
                    self.placement.put_allocations(sid, allocs, *owner)
                    out["allocations_restored"] += 1
                    # deleted while this was restored: the delete removed nothing, so take the allocation back (not
                    # for a warm VM being claimed meanwhile: it needs the allocation; second review of 2026-11-07)
                    if db.sandbox_get(ctx, sid, include_deleted=True)["status"] in ("deleting", "deleted", "error"):
                        self.placement.delete_allocations(sid)
                except pclient.PlacementError:
                    LOG.exception("restoring the allocation of %s failed", sid)
            for consumer in held:
                if consumer in rows:
                    continue
                try:
                    row = db.sandbox_get(ctx, consumer, include_deleted=True)
                except exception.NotFound:
                    # a create allocates a moment before it writes its row, so a consumer without one is left
                    # alone until it has had none for ROWLESS_GRACE_S: a write that a timeout hid, or a database
                    # restored from a backup, left such allocations forever (second review of 2026-11-07)
                    first = self._rowless_seen.setdefault(consumer, time.monotonic())
                    seen_now.add(consumer)
                    if time.monotonic() - first < self.ROWLESS_GRACE_S:
                        continue
                    LOG.warning("allocation of %s on %s has had no sandbox row for %.0f s; removing it", consumer,
                                h["name"], time.monotonic() - first)
                    try:
                        self.placement.delete_allocations(consumer)
                        out["allocations_removed"] += 1
                        self._rowless_seen.pop(consumer, None)
                    except pclient.PlacementError:
                        LOG.exception("removing the allocation of %s failed", consumer)
                    continue
                if row["status"] in ("running", "paused", "suspended") and row.get("host") \
                        and row["host"] != h["name"] and not self._take_held(row):
                    # booked here as well as on its own host: what a move or its rollback left when a booking write
                    # failed (decision D26; review of the moves, finding 3). Written again on its own host alone
                    LOG.warning("sandbox %s on %s is booked on %s too; its booking is written again on its own host",
                                consumer, row["host"], h["name"])
                    try:
                        self._write_vm_booking(ctx, row, with_vm=row["status"] != "suspended")
                        out["allocations_reshaped"] += 1
                    except Exception:  # noqa: BLE001 - the next pass tries again
                        LOG.exception("rewriting the booking of %s failed", consumer)
                    continue
                if row["status"] not in ("deleted", "error"):
                    continue
                try:
                    # the sandbox's own delete may have removed the allocation since the list above was read: ask
                    # again before calling it a leak. (The two such warnings of the 2025.1 soak were real leaks:
                    # post_claim wrote the allocation again after the delete, RUNLOG 2026-11-07 13:49.)
                    if not (self.placement.get_allocations(consumer).get("allocations") or {}):
                        continue
                except pclient.PlacementError:
                    pass
                LOG.warning("allocation of %s on %s belongs to a %s sandbox; removing it", consumer, h["name"],
                            row["status"])
                try:
                    self.placement.delete_allocations(consumer)
                    out["allocations_removed"] += 1
                except pclient.PlacementError:
                    LOG.exception("removing the allocation of %s failed", consumer)
            if mode == "shared":
                out["allocations_reshaped"] += self._heal_vcpu_shape(h, root, rows, held)
        for consumer in [c for c in self._rowless_seen if c not in seen_now]:
            del self._rowless_seen[consumer]              # got a row, or went away
        return out

    ROWLESS_GRACE_S = 300.0

    def _heal_vcpu_shape(self, h: dict[str, Any], root: str, rows: dict[str, dict[str, Any]],
                         held: dict[str, dict[str, int]]) -> int:
        """Shared mode: the allocations of a host's sandboxes with a VM (warm, running, paused) in the shape
        [placement] book_vcpus asks (decision D24): no VCPU beside their MEMORY_MB on Nova's compute node while it is
        off, VCPU booked again (the row's vCPUs) while it is on; memory, disk and the slot as they are. Allocations
        made before the option changed, or by a conductor that has it otherwise (a rollout), take this shape here,
        within a reconcile, and then stay in it: every booking this conductor writes has it. One read of the compute
        node's allocations for the host, and a change only where the shape differs, written at the consumer
        generation it read (change_allocations): a resize, a claim's move or a delete meanwhile is never written
        over. Sandboxes being built or claimed wait for the next pass. Returns how many allocations it changed."""
        sids = [sid for sid, sb in rows.items() if sid in held and sb["status"] in ("warm", "running", "paused")]
        if not sids:
            return 0
        book = pclient.books_vcpus()
        try:
            on_root = self.placement.provider_allocations(root)
        except pclient.PlacementError:
            LOG.exception("reading the allocations of %s's compute node failed", h["name"])
            return 0
        changed, failed = 0, []
        for sid in sids:
            res = on_root.get(sid) or {}
            drop = not book and "VCPU" in res
            add = book and "VCPU" not in res and "MEMORY_MB" in res
            if not (drop or add):
                continue                    # in the shape already (or nothing of its VM on the compute node)
            try:
                if self.placement.change_allocations(
                        sid, lambda have, v=rows[sid]["vcpus"]: pclient.vcpus_shaped(have, v, book)):
                    changed += 1
            except pclient.PlacementError as e:
                failed.append(f"{sid}: {e}")
        if changed:
            LOG.info("%d sandbox allocations on %s %s VCPU, as [placement] book_vcpus = %s asks", changed, h["name"],
                     "booked again with" if book else "rewritten without", str(book).lower())
        if failed:
            # one line a host and pass: with book_vcpus back on, a compute node Nova's VMs filled meanwhile refuses
            # every sandbox's VCPU until it has room (they stay booked without it, as before)
            LOG.warning("%d sandbox allocations on %s are not in the shape [placement] book_vcpus = %s asks; the "
                        "next reconcile tries again: %s", len(failed), h["name"], str(book).lower(),
                        "; ".join(failed[:3]))
        return changed

    @property
    def lease_holder(self) -> str:
        """This conductor's name in the leases table."""
        return f"{self.host}:{os.getpid()}"

    def run_if_leader(self, fn, interval: float) -> bool:
        """Run one pass of a periodic task if this conductor holds its lease. When several conductors run (one per
        controller in Kolla), each of them planned warm VMs and reconciled at once: overfilled warm sets and
        duplicate notifications (issue #2). The lease outlives three missed passes, then another conductor takes
        over."""
        if not db.lease_acquire(sctx.get_admin_context(), fn.__name__, self.lease_holder, ttl_s=3 * interval + 5):
            return False
        fn()
        return True

    def kick_warm_plan(self, ctx=None) -> None:
        """RPC, fanout: a claim used a warm VM or a delete freed capacity, so plan the warm sets now rather than at
        the next periodic pass. Only the lease holder plans; passes stay [conductor] warm_plan_min_gap_s apart."""
        self._plan_kick.set()

    KICK_FANOUT_GAP_S = 1.0

    def _kick_all(self, ctx) -> None:
        """Wake the warm planning of this conductor and, when another one holds the planning lease, that one by
        fanout: at most one fanout per KICK_FANOUT_GAP_S, and a kick that comes inside the gap is sent when it
        ends, so the last one always arrives. Every claim and every delete sent a fanout before, even from the lease
        holder itself: about 2.5 a second in the 2025.1 soak, kept by RabbitMQ in the stream fanout queue (RUNLOG
        2026-11-07 14:08)."""
        self._plan_kick.set()
        if self._leading_plan or rpc.TRANSPORT is None:
            return
        with self._kick_lock:
            wait = self._kick_sent_at + self.KICK_FANOUT_GAP_S - time.monotonic()
            if wait > 0:
                if self._kick_timer is None:
                    self._kick_timer = threading.Timer(wait, self._send_kick, args=(ctx, True))
                    self._kick_timer.daemon = True
                    self._kick_timer.start()
                return
            self._kick_sent_at = time.monotonic()
        self._send_kick(ctx)

    def _send_kick(self, ctx, trailing: bool = False) -> None:
        if trailing:
            with self._kick_lock:
                self._kick_timer = None
                self._kick_sent_at = time.monotonic()
        try:
            from sandredu.conductor.rpcapi import ConductorAPI
            ConductorAPI().kick_warm_plan(ctx)
        except Exception:  # noqa: BLE001
            LOG.debug("fanout kick of the warm plan failed; the others plan at their next pass", exc_info=True)

    def _plan_loop(self) -> None:
        """Warm planning: every [conductor] warm_plan_interval, or sooner when kicked. With only the periodic pass, a
        burst of claims left the warm set empty until the next pass (measured on the 2025.1 deploy with the default
        10 s: a one-at-a-time 100-run took 8 minutes, against 2 with a 2 s interval, RUNLOG 10:40)."""
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._leading_plan = self.run_if_leader(self.plan_warm, CONF.conductor.warm_plan_interval)
            except Exception:  # noqa: BLE001
                LOG.exception("plan_warm failed")
            self._plan_kick.wait(CONF.conductor.warm_plan_interval)
            self._plan_kick.clear()
            rest = CONF.conductor.warm_plan_min_gap_s - (time.monotonic() - started)
            if rest > 0:
                self._stop.wait(rest)

    def run_periodic(self) -> None:
        def loop(fn, interval):
            while not self._stop.is_set():
                try:
                    self.run_if_leader(fn, interval)
                except Exception:  # noqa: BLE001
                    LOG.exception("%s failed", fn.__name__)
                self._stop.wait(interval)
        threading.Thread(target=self._plan_loop, daemon=True, name="plan-warm").start()
        threading.Thread(target=loop, args=(self.reconcile, CONF.conductor.reconcile_interval), daemon=True,
                         name="reconcile").start()
        threading.Thread(target=loop, args=(self.purge_deleted, self.PURGE_INTERVAL_S), daemon=True,
                         name="purge").start()

    PURGE_INTERVAL_S = 3600.0
    PURGE_MAX_BATCHES = 100           # at most 100000 rows a pass; a backlog goes over several passes

    def purge_deleted(self, ctx=None) -> dict[str, int]:
        """Remove rows of sandboxes deleted more than [conductor] purge_deleted_after_days ago (the 2025.1 soak
        deleted about 5700 sandboxes an hour, and the rows stayed until an operator purged them). Rows of [agent]
        long_retention_projects are cleared then instead, and removed after long_retention_days (db.purge): GET
        /v1/sandboxes/{id}/events finds their event logs' host through them."""
        self.purge_usage(ctx)
        days = CONF.conductor.purge_deleted_after_days
        if not days:
            return {}
        now = _now()
        before = now - datetime.timedelta(days=days)
        out = db.purge(ctx or sctx.get_admin_context(), before, max_batches=self.PURGE_MAX_BATCHES,
                       **db.long_retention_keep(now))
        if out.get("sandboxes") or out.get("templates") or out.get("scrubbed"):
            LOG.info("purged rows deleted before %s: %s", before.isoformat(timespec="seconds"), out)
        return out

    def purge_usage(self, ctx=None) -> int:
        """Remove final usage rows last written more than [conductor] purge_usage_after_days ago (0: never), in batches
        as purge_deleted does. Kept apart from the sandbox rows' purge: billing reads them after the sandbox is gone."""
        days = CONF.conductor.purge_usage_after_days
        if not days:
            return 0
        before = _now() - datetime.timedelta(days=days)
        n = 0
        try:
            for _ in range(self.PURGE_MAX_BATCHES):
                k = db.usage_purge(ctx or sctx.get_admin_context(), before)
                n += k
                if k < db.PURGE_BATCH:
                    break
        except Exception:  # noqa: BLE001 - the sandbox rows' purge still runs
            LOG.exception("purging old usage rows failed; the next pass retries")
        if n:
            LOG.info("purged %d final usage rows written before %s", n, before.isoformat(timespec="seconds"))
        return n

    def stop(self) -> None:
        self._stop.set()
        self._plan_kick.set()                               # wake the planner so it sees the stop
        # give the leases up: another conductor plans and reconciles at its next pass, not after they expire, which
        # left no warm refills for up to 35 s whenever a conductor restarted (review for issue #14, 2026-11-12). A
        # pass already running here may overlap that conductor's first one, as after an expiry.
        try:
            n = db.lease_release(sctx.get_admin_context(), self.lease_holder)
            if n:
                LOG.info("released %d leases on stop", n)
        except Exception:  # noqa: BLE001 - stopping goes on; the leases then expire as before
            LOG.warning("releasing the leases on stop failed; they expire", exc_info=True)


def _billing(sb: dict[str, Any]) -> dict[str, Any]:
    return {k: sb.get(k) for k in ("project_id", "user_id", "template_id", "engine", "host", "vcpus", "memory_mb",
                                   "disk_gb", "claimed_at", "deleted_at")}

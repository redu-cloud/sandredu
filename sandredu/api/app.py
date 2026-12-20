"""sandredu REST API (WebOb + Routes; the same small-stack approach as Placement).

Hot path (P1): POST /v1/sandboxes claims a warm VM in the database (compare-and-set), then asks the host's agent
to hand it over: one signed HTTP call on the direct data path (P14), oslo.messaging RPC as the fallback. Exec,
files, actions and events take the same way to the agent, which talks to the owner process. Everything else
(Placement project move, notifications, seam feedback) is a cast to the conductor, sent beside the answer.
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import copy
import datetime
import json
import re
import shlex
import random
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable, Optional

import oslo_messaging as messaging
from oslo_db import exception as db_exc
import routes
import webob
import webob.dec
import webob.exc
from oslo_log import log as logging

from sandredu import engines as engines_mod
from sandredu.engines import base as engines_base
from sandredu import seam as seam_mod
from sandredu.agent.rpcapi import AgentAPI
from sandredu.agent.volumes import mount_paths_meet, normal_mount_path
from sandredu.common import context as sctx
from sandredu.common import (directlease, exception, faults, firstexec, glance, hoststate, later, policy, quota,
                             reqtimer, rpc)
from sandredu.conductor.rpcapi import ConductorAPI
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.seam import base as seam_base

LOG = logging.getLogger(__name__)
API_VERSION_MIN = "1.0"
API_VERSION_MAX = "1.0"
SERVICE_TYPE = "sandbox"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _json(status: int, body: Any, extra_headers: Optional[dict[str, str]] = None) -> webob.Response:
    r = webob.Response(status=status, content_type="application/json", charset="utf-8")
    r.body = json.dumps(body, default=str).encode()
    r.headers["OpenStack-API-Version"] = f"{SERVICE_TYPE} {API_VERSION_MAX}"
    r.headers["Vary"] = "OpenStack-API-Version"
    for k, v in (extra_headers or {}).items():
        r.headers[k] = v
    return r


def _error(status: int, title: str, detail: str, code: Optional[str] = None) -> webob.Response:
    err = {"status": status, "title": title, "detail": detail}
    if code:
        err["code"] = code
    return _json(status, {"errors": [err]})


def sandbox_view(sb: dict[str, Any], timings: Optional[dict[str, Any]] = None, ctx=None,
                 admin: Optional[bool] = None) -> dict[str, Any]:
    """A sandbox as the API returns it. `host` and `fault_details` go to admins only: the context_is_admin rule,
    asked here unless the caller passes its answer as `admin` (a list asks once for all its sandboxes: one check
    took 65.8 us on this PC, RUNLOG 2026-11-14). Without a context, nobody is an admin."""
    out = {k: sb.get(k) for k in ("id", "name", "status", "project_id", "user_id", "template_id", "engine", "host",
                                  "vcpus", "memory_mb", "disk_gb", "network_id", "port_id", "ip_address",
                                  "timeout_s", "expires_at", "created_at", "claimed_at", "metadata", "fault",
                                  "floating_ip_id", "floating_ip_address", "floating_ip_keep")}
    if admin is None:
        admin = ctx is not None and policy.is_admin(ctx)
    # the internal name of the host it runs on, for admins only as Nova shows a server's host (its members get a
    # hash of it, hostId; nothing here, P29). Every reader of the sandbox got it until 2026-11-14
    if not admin:
        del out["host"]
    # one line for whoever sees the sandbox; the error's whole text, with the agent's traceback, only for admins as
    # Nova shows a fault's details (P28, sandredu/common/faults.py). Members read that traceback here until 2026-11-14
    out["fault"], details = faults.split(out["fault"])
    if details and admin:
        out["fault_details"] = details
    # Cinder volumes (docs/volumes.md): attached at create, and since
    out["volumes"] = _volumes_view(sb)
    # the sizes a resize may ask (docs/elastic.md, docs/redu.md): the range its VM was built with, from the size it
    # was created at; null for a sandbox that cannot be resized (or one from before the range was recorded)
    out["resize"] = engines_base.range_view((sb.get("decision") or {}).get("elastic"))
    # secrets bound to hosts (docs/secrets.md): their names and hosts, never a value
    out["secrets"] = list((sb.get("decision") or {}).get("secrets") or [])
    # its bandwidth cap (docs/net-rate.md), Mbit/s each way on its NIC, as its owner process set it; null: none
    out["net_rate_mbit"] = (sb.get("decision") or {}).get("net_rate_mbit")
    # the bytes through its NIC, read live from its owner process by GET /v1/sandboxes/{id} only (sandbox_show);
    # null elsewhere
    out["traffic"] = None
    # SSH (docs/ssh.md): key fingerprints and the server's host keys; the keys themselves at GET .../ssh_keys
    ssh = (sb.get("decision") or {}).get("ssh") or {}
    out["ssh"] = {"server": ssh.get("server") or "stopped",
                  "keys": [k.get("fingerprint") for k in ssh.get("keys") or []],
                  "host_keys": [h.get("fingerprint") for h in ssh.get("host_keys") or []]}
    if timings is not None:
        out["timings"] = timings
    return out


def _fip_view(sb: dict[str, Any], network_id: Optional[str] = None) -> dict[str, Any]:
    return {"id": sb.get("floating_ip_id"), "address": sb.get("floating_ip_address"), "port_id": sb.get("port_id"),
            "keep_on_delete": bool(sb.get("floating_ip_keep")),
            **({"floating_network_id": network_id} if network_id else {})}


def snapshot_view(s: dict[str, Any], ctx=None, admin: Optional[bool] = None) -> dict[str, Any]:
    """A snapshot as the API returns it (decision D14). `host` for admins only, as a sandbox's."""
    out = {k: s.get(k) for k in ("id", "name", "status", "project_id", "user_id", "sandbox_id", "template_id",
                                 "engine", "host", "vcpus", "memory_mb", "disk_gb", "size_bytes", "created_at", "fault")}
    if admin is None:
        admin = ctx is not None and policy.is_admin(ctx)
    if not admin:
        del out["host"]
    out["fault"], details = faults.split(out["fault"])
    if details and admin:
        out["fault_details"] = details
    return out


def _volumes_view(sb: dict[str, Any]) -> list[dict[str, Any]]:
    """The sandbox's volumes: its `volumes` column (migration 0008), or for a row from before it the create's
    volumes in `decision`. `status`: attaching, attached, detaching, or error (with `fault`: a detach lets go of
    what is left, or the sandbox's delete does)."""
    vols = sb.get("volumes")
    if vols is None:
        vols = [{**v, "status": "attached"} for v in ((sb.get("decision") or {}).get("volumes_attached") or [])]
    out = []
    for v in vols:
        one = {k: v.get(k) for k in ("volume_id", "mount_path", "guest_device", "formatted")}
        one["status"] = v.get("status") or "attached"
        if v.get("fault"):
            one["fault"] = v["fault"]
        out.append(one)
    return out


# the guest kernel command line of a template that gives none (the Rust guest agent is PID 1)
DEFAULT_BOOT_ARGS = "console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet"


def _check_network(ctx, network_id: Optional[str]) -> None:
    """A create may name a Neutron network other than the cloud's sandbox network. The agent creates the port with
    the service user, which may use any network, so only the caller's own networks and shared ones are allowed
    (admins: any). Unknown and hidden networks look the same (404), as in Neutron.

    Neutron is asked with the caller's token: it reports `shared` relative to the project that asks, so asking as
    the service user made a network shared (RBAC) only with sandredu's service project look shared to every member
    (security review, finding 12). Without a token (noauth) the service user's view is all there is."""
    if not network_id or network_id == (CONF.neutron.sandbox_network_id or None):
        return
    if policy.is_admin(ctx):
        return
    net = _caller_check(ctx, "network", network_id, f"/v2.0/networks/{network_id}", "network")
    if not net or not (net.get("shared") or net.get("project_id") == ctx.project_id):
        raise exception.NotFound(f"network {network_id} not found")


def _direct_view(d: Any, asked: Optional[dict] = None) -> Optional[dict[str, Any]]:
    """The agent's `direct` of a claim ({"address": "IP:PORT", "token", "ops"}, docs/direct.md) when it is well formed.
    Its `ops`: exec, and those of pause and resume this API asked for (`asked`, _direct_wanted's) that the agent handed
    on, which it does only as the owner process confirmed them (docs/direct-pause-resume.md, 6.4): an agent or an owner
    process from before them gives an exec-only token."""
    if not isinstance(d, dict):
        return None
    address, token = d.get("address"), d.get("token")
    if not (isinstance(address, str) and isinstance(token, str) and len(token) >= 32 and address.count(":") == 1):
        return None
    got = d.get("ops") if isinstance(d.get("ops"), list) else []
    want = (asked or {}).get("ops") or []
    return {"address": address, "token": token,
            "ops": ["exec"] + [o for o in directlease.OPS if o in want and o in got]}


def _direct_ops(v: Any) -> list[str]:
    """A create's `direct_ops` (docs/direct-pause-resume.md, section 6): the operations besides exec it asks its direct
    endpoint's token to carry, pause and resume, either or both; 400 for anything else."""
    if v is None:
        return []
    if not isinstance(v, list) or not all(o in directlease.OPS for o in v) or len(set(v)) != len(v):
        raise exception.Invalid(reason="direct_ops must be a list of pause and resume, each at most once")
    return list(v)


def _wall_ms() -> float:
    """This API's wall clock in Unix ms: the lease channel's clock window is checked by it (tests move it)."""
    return time.time() * 1000.0


def _direct_wanted(ctx, host: str, network_id: Optional[str], net_request: Optional[dict],
                   ops: Optional[list[str]] = None) -> Optional[dict]:
    """Whether a create that asked for it (`"direct": true` in its body) asks its agent for the sandbox's direct
    command endpoint (docs/direct.md), and with which of this API's exec limits: only on a host whose agent reports a
    direct_port (an agent from before is never asked), for
    a caller that may run commands, on a network that is the caller's project's own, neither shared nor external, and
    not on a port the caller brought (security review of 2 Dec 2026, findings 1 and 3: on another party's network the
    sandbox's address may later be someone else's). None: no endpoint."""
    if not network_id or network_id == (CONF.neutron.sandbox_network_id or None) or (net_request or {}).get("port"):
        return None
    capacity = (hoststate.get(ctx, host) or {}).get("capacity") or {}
    if not capacity.get("direct_port"):
        return None
    if not _may(ctx, "sandredu:sandbox:exec", ctx.project_id):
        return None
    net = _caller_check(ctx, "network", network_id, f"/v2.0/networks/{network_id}", "network")
    if not net or net.get("project_id") != ctx.project_id or net.get("shared") or net.get("router:external"):
        return None
    out: dict[str, Any] = {"max_output_bytes": CONF.api.max_output_bytes,
                           "default_timeout_ms": CONF.api.default_exec_timeout_ms,
                           "max_timeout_ms": CONF.api.max_exec_timeout_ms}
    # pause and resume as well (docs/direct-pause-resume.md, section 6): asked for (`ops`), with [api] direct_state_ops
    # on, those the host's agent reports, for a caller that may pause and resume through this API (the rule its pause
    # and resume use)
    want = [o for o in ops or [] if o in (capacity.get("direct_ops") or [])]
    if want and CONF.api.direct_state_ops and _may(ctx, "sandredu:sandbox:action", ctx.project_id):
        out["ops"] = want
    return out


def _may(ctx, rule: str, project_id: str) -> bool:
    """policy.authorize as a question: whether `ctx` passes `rule` on `project_id`."""
    try:
        policy.authorize(ctx, rule, {"project_id": project_id})
    except exception.Forbidden:
        return False
    return True


# (project, admin, kind, id) -> (monotonic time, what Neutron answered the caller): [api] caller_check_cache_s
_CALLER_CHECKS: dict[tuple[str, str, str], tuple[float, Any]] = {}
_CALLER_CHECKS_LOCK = threading.Lock()
_CALLER_CHECKS_MAX = 10000
# An answer older than the cache's time but younger than this is still given, while one background request asks
# Neutron again (3 Dec 2026: a cold check cost 285 to 405 ms of a create, once a minute in each of the six API
# processes); one Neutron no longer finds is dropped there, so the next create is refused as before.
CALLER_CHECK_STALE_MAX_S = 3600.0
_CALLER_REFRESHING: set = set()


def _caller_check(ctx, kind: str, rid: str, path: str, key: str) -> Any:
    """_neutron_as_caller for a create's checks of its network and of its security groups by id, with what Neutron
    answered kept per (project, kind, id) for [api] caller_check_cache_s (0: asked every time): a create on a network
    of the caller's asked Neutron once for the network and once per group, about a round trip each, also when a warm
    VM already on that network serves it ([seam] warm_on_networks, docs/warm-networks.md section 11). Only answers
    that found something are kept; Neutron's view is per project (its networks, groups and what is shared with it), so
    the key is the caller's project. What it costs: a network or group the project could use, and that was deleted,
    unshared or made unusable since, still passes these checks in this API process for up to that long (the port
    create on the agent then fails for one that is gone); keystonemiddleware keeps a token valid for its cache time
    the same way. An admin's answers are kept apart, under the admin flag in the key: Neutron shows an admin every
    project's groups, and kept for the admin's project alone they would let a member of it name a group it cannot see
    (security review of 2 Dec 2026, finding 3). Never kept at all (that fix's first form), every create of an admin's
    on a network of its own asked Neutron once per group: 285 to 405 ms of the seam check, measured on a live cloud on
    2 Dec 2026 22:22 UTC (an operator's own project, where its user has the admin role)."""
    ttl = float(CONF.api.caller_check_cache_s or 0)
    if ttl <= 0 or not ctx.project_id:
        return _neutron_as_caller(ctx, path, key)
    ck = (ctx.project_id, bool(policy.is_admin(ctx)), kind, rid)
    now = time.monotonic()
    hit = _CALLER_CHECKS.get(ck)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    if hit is not None and now - hit[0] < CALLER_CHECK_STALE_MAX_S:
        _refresh_caller_check(ctx, ck, path, key)
        return hit[1]
    found = _caller_asked(ctx, ck)
    if found is _NOT_ASKED:
        found = _neutron_as_caller(ctx, path, key)
    if found:
        with _CALLER_CHECKS_LOCK:
            if len(_CALLER_CHECKS) >= _CALLER_CHECKS_MAX:
                _CALLER_CHECKS.clear()
            _CALLER_CHECKS[ck] = (now, found)
    return found


# A create's caller questions asked together at the top of its checks (redu's speed plan of 4 Dec 2026, S4; analyses
# E1 and K1): a cold create asked Neutron for its group, then for its network, one after the other (run 26: the group
# 35 to 93 ms in `seam`, the network 46 to 87 ms in the claim). Each check still reads its own answer where it read it
# before, in the same order, so the same refusal comes first. A question's refusal or failure is only ever the
# answer of the request that asked it (another request of the same key asks for itself), and never kept; a found
# answer is kept as _caller_check keeps one. A question still waiting for a thread is taken back by the check that
# needs it, which asks at once as before: never slower for the pool.
# key -> (the question's future, id() of the request context that asked it); only while it is in flight
_CALLER_ASKED: dict[tuple, tuple[Any, int]] = {}
_CALLER_POOL: Optional[Any] = None
_CALLER_POOL_LOCK = threading.Lock()
CALLER_POOL_THREADS = 8
_NOT_ASKED = object()


def _caller_pool() -> Any:
    global _CALLER_POOL
    if _CALLER_POOL is None:
        with _CALLER_POOL_LOCK:
            if _CALLER_POOL is None:
                import concurrent.futures

                _CALLER_POOL = concurrent.futures.ThreadPoolExecutor(CALLER_POOL_THREADS,
                                                                     thread_name_prefix="caller-check")
    return _CALLER_POOL


def _caller_ask_soon(ctx, kind: str, rid: str, path: str, key: str) -> None:
    """Start the question _caller_check would ask for this key, with the caller's token, when its kept answer cannot be
    used (none, or older than CALLER_CHECK_STALE_MAX_S) and nobody is asking it already. Only where answers are kept
    ([api] caller_check_cache_s)."""
    if float(CONF.api.caller_check_cache_s or 0) <= 0 or not ctx.project_id:
        return
    ck = (ctx.project_id, bool(policy.is_admin(ctx)), kind, rid)
    hit = _CALLER_CHECKS.get(ck)
    if hit is not None and time.monotonic() - hit[0] < CALLER_CHECK_STALE_MAX_S:
        return
    with _CALLER_CHECKS_LOCK:
        if ck in _CALLER_ASKED:
            return
        try:
            fut = _caller_pool().submit(_neutron_as_caller, ctx, path, key)
        except Exception:  # noqa: BLE001 - no pool (a process stopping): each check asks for itself, as before
            return
        _CALLER_ASKED[ck] = (fut, id(ctx))
    fut.add_done_callback(lambda f: _caller_answered(ck, f))


def _caller_answered(ck: tuple, fut: Any) -> None:
    """A question asked soon has its answer: a found one is kept as _caller_check keeps one, a refusal or a failure
    never; it is no longer in flight."""
    try:
        found = None if fut.cancelled() or fut.exception() is not None else fut.result()
    except Exception:  # noqa: BLE001
        found = None
    with _CALLER_CHECKS_LOCK:
        if found:
            if len(_CALLER_CHECKS) >= _CALLER_CHECKS_MAX:
                _CALLER_CHECKS.clear()
            _CALLER_CHECKS[ck] = (time.monotonic(), found)
        if _CALLER_ASKED.get(ck, (None, 0))[0] is fut:
            del _CALLER_ASKED[ck]


def _caller_asked(ctx, ck: tuple) -> Any:
    """The answer of a question already asked for this key (_caller_ask_soon) that this request may use: a found
    answer, or this request's own refusal or failure (what asking itself would have given it). _NOT_ASKED otherwise,
    and for a question still waiting for a thread: the request that asked it takes it back, another leaves it, and
    either asks at once."""
    with _CALLER_CHECKS_LOCK:
        asked = _CALLER_ASKED.get(ck)
    if asked is None:
        return _NOT_ASKED
    fut, who = asked
    mine = who == id(ctx)
    if mine:
        if fut.cancel():
            return _NOT_ASKED
    elif not (fut.running() or fut.done()):
        return _NOT_ASKED
    try:
        with reqtimer.phase("caller"):  # the wait for a question asked early (_neutron_as_caller times its own)
            found = fut.result()
    except Exception:
        if mine:
            raise
        return _NOT_ASKED
    if not found and not mine:
        return _NOT_ASKED
    return found


def _caller_ask_early(ctx, body: dict[str, Any]) -> None:
    """A create's caller questions started together at the top of its checks: each security group it names by id
    (_network_request), and its network when _check_network (a member) or _direct_wanted (the body asks for the direct
    endpoint) will read it. Only for a network named by id that is not the cloud's sandbox network, and without a port
    of the caller's (which asks neither)."""
    network_id = body.get("network_id")
    if not isinstance(network_id, str) or not _UUID.match(network_id) or \
            network_id == (CONF.neutron.sandbox_network_id or None) or body.get("port_id") is not None:
        return
    groups = body.get("security_groups")
    if isinstance(groups, list):
        for g in groups:
            if isinstance(g, str) and _UUID.match(g):
                _caller_ask_soon(ctx, "security_group", g, f"/v2.0/security-groups/{g}", "security_group")
    if not policy.is_admin(ctx) or body.get("direct") is True:
        _caller_ask_soon(ctx, "network", network_id, f"/v2.0/networks/{network_id}", "network")


def _refresh_caller_check(ctx, ck: tuple, path: str, key: str) -> None:
    """One background request to Neutron for a stale answer (CALLER_CHECK_STALE_MAX_S), with the caller's token, at
    most one per key at a time: a found answer renews the entry, a "not found" removes it (the next create asks again
    and is refused), a failure leaves it as it was (_caller_renew)."""
    with _CALLER_CHECKS_LOCK:
        if ck in _CALLER_REFRESHING:
            return
        _CALLER_REFRESHING.add(ck)

    def run() -> None:
        _caller_renew(ctx, ck, path, key)

    def unmark() -> None:          # no thread: the entry ages out and the next create asks Neutron itself
        with _CALLER_CHECKS_LOCK:
            _CALLER_REFRESHING.discard(ck)

    # started once this request's answer is written (common/later.py), not while it runs
    later.soon(lambda: threading.Thread(target=run, daemon=True, name="caller-check-refresh").start(), unmark)


def _caller_renew(ctx, ck: tuple, path: str, key: str) -> None:
    """One question to Neutron for a kept answer, with the caller's token, for a key marked as being refreshed
    (_CALLER_REFRESHING): a found answer renews the entry, a "not found" removes it (the next create asks again and is
    refused), a failure leaves it as it was; then the mark goes."""
    try:
        found = _neutron_as_caller(ctx, path, key)
        with _CALLER_CHECKS_LOCK:
            if found:
                _CALLER_CHECKS[ck] = (time.monotonic(), found)
            else:
                _CALLER_CHECKS.pop(ck, None)
    except Exception:  # noqa: BLE001 - the entry stays; the next stale use tries again
        LOG.debug("refreshing a kept network check failed", exc_info=True)
    finally:
        with _CALLER_CHECKS_LOCK:
            _CALLER_REFRESHING.discard(ck)


# A project's known checks renewed while it is active (redu's speed plan of 4 Dec 2026, S5; analysis E3). An answer
# older than CALLER_CHECK_STALE_MAX_S is never served, so a create after a quiet hour asked Neutron on its path, about
# 85 to 180 ms in run 26, although the project's other requests (file writes, commands, pauses) kept reaching the same
# process. Now, after the answer of any request of a project is written, the kept answers of that project and admin
# flag that are no longer fresh are asked again with that request's own token, at most once every
# CALLER_AHEAD_EVERY_S per project and admin flag in each process, on the pool of _caller_ask_soon. Nothing older
# than today's limit is served, a refusal removes the entry, and no token is kept: each question holds the request's
# context only until it is answered (no timer, no stored context).
CALLER_AHEAD_EVERY_S = 60.0
_CALLER_AHEAD: dict[tuple[str, bool], float] = {}     # (project, admin) -> when its known checks were last looked at
# kind -> (Neutron's path for its id, the key of the answer): as _check_network, _direct_wanted and _network_request ask
_CALLER_PATHS = {"network": ("/v2.0/networks/{}", "network"),
                 "security_group": ("/v2.0/security-groups/{}", "security_group")}


def _caller_refresh_ahead(ctx) -> int:
    """After a request's answer was written: its project's kept answers, under its admin flag, older than [api]
    caller_check_cache_s, asked again with its token (_caller_renew), unless they were looked at less than
    CALLER_AHEAD_EVERY_S ago in this process or one of them is being asked already. Returns how many were asked."""
    ttl = float(CONF.api.caller_check_cache_s or 0)
    if ttl <= 0 or not ctx.project_id or not ctx.auth_token:
        return 0
    admin = bool(policy.is_admin(ctx))
    pk = (ctx.project_id, admin)
    now = time.monotonic()
    due = []
    with _CALLER_CHECKS_LOCK:
        last = _CALLER_AHEAD.get(pk)
        if last is not None and now - last < CALLER_AHEAD_EVERY_S:
            return 0
        if len(_CALLER_AHEAD) >= _CALLER_CHECKS_MAX:
            _CALLER_AHEAD.clear()
        _CALLER_AHEAD[pk] = now
        for ck, (t, _) in _CALLER_CHECKS.items():
            if ck[:2] == pk and ck[2] in _CALLER_PATHS and now - t >= ttl and ck not in _CALLER_REFRESHING \
                    and ck not in _CALLER_ASKED:
                _CALLER_REFRESHING.add(ck)
                due.append(ck)
    for ck in due:
        fmt, key = _CALLER_PATHS[ck[2]]
        try:
            _caller_pool().submit(_caller_renew, ctx, ck, fmt.format(ck[3]), key)
        except Exception:  # noqa: BLE001 - no pool (a process stopping): the entry ages out as before
            with _CALLER_CHECKS_LOCK:
                _CALLER_REFRESHING.discard(ck)
    return len(due)


# A new API process's checks kept ahead at its start (7 Dec 2026). A speed test right after a release (7 Dec 2026 00:33 UTC) had a few
# starts of 75 to 92 ms in its first two minutes against 29 at the median, each a new API process's first create, each
# with 49.5 to 66.3 ms of `other` against 5.1 at the median (measured: redu's timing lines). A process's first create of a
# project on a network asks Neutron with the caller's token on the create's path (46 to 87 ms in run 26) and keeps the
# answer only in its own memory, so every new process asks again. Now, at its start (API.warm_up), it asks Neutron as
# the service user for the networks its projects' live sandboxes are on and the security groups they were made with by
# id, and keeps an answer only for what that same project owns (an owner always sees its own network and groups): kept
# as old as [api] caller_check_cache_s, so its first use serves it at once and asks Neutron again with the caller's
# token once the answer is written (_refresh_caller_check), which puts the caller's own view in its place or removes
# it. Nothing shared through RBAC is kept ahead; the service user's `shared` (relative to its own project) can only
# take a direct endpoint away (_direct_wanted); an answer asked as the caller meanwhile is never replaced.
CALLER_WARM_PAIRS = 200        # at most this many (project, network) pairs, the most recently claimed first


def _neutron_as_service(path: str, key: str) -> Any:
    """`key` of Neutron's answer to GET `path` asked as the service user (the caller checks' kept adapter), or None
    when Neutron says no. Only for _caller_checks_warm, outside any request."""
    svc, _ = _caller_neutron()
    r = svc.get(path, raise_exc=False)
    return r.json().get(key) if r.status_code == 200 else None


def _caller_checks_warm(ctx) -> int:
    """_caller_check's answers kept ahead for the projects' live sandboxes' networks and groups (the note above), with
    `ctx` an admin context for the database read only. Where answers are not kept ([api] caller_check_cache_s 0)
    nothing runs. Each network or group is asked once; a failure keeps nothing for it and never raises. Returns how
    many answers were kept."""
    ttl = float(CONF.api.caller_check_cache_s or 0)
    if ttl <= 0:
        return 0
    pairs = db.live_network_checks(ctx, CONF.neutron.sandbox_network_id or None, CALLER_WARM_PAIRS)
    seen: dict[tuple[str, str], Any] = {}         # (kind, id) -> the service user's view, asked once
    kept = 0
    for p in pairs:
        pid = p["project_id"]
        asks = [("network", p["network_id"])] + [("security_group", g) for g in p["groups"] if _UUID.match(g)]
        for kind, rid in asks:
            if (kind, rid) not in seen:
                fmt, key = _CALLER_PATHS[kind]
                try:
                    seen[(kind, rid)] = _neutron_as_service(fmt.format(rid), key)
                except Exception:  # noqa: BLE001 - nothing kept for it: the first create asks as before
                    seen[(kind, rid)] = None
                    LOG.debug("warm-up: Neutron could not be asked for %s %s", kind, rid, exc_info=True)
            found = seen[(kind, rid)]
            if not isinstance(found, dict) or found.get("project_id") != pid:
                continue                           # missing, or not this project's own: asked on its first create
            at = time.monotonic() - ttl            # as old as the cache's time: its first use asks again as the caller
            with _CALLER_CHECKS_LOCK:
                for admin in (False, True):
                    ck = (pid, admin, kind, rid)
                    if ck in _CALLER_CHECKS or len(_CALLER_CHECKS) >= _CALLER_CHECKS_MAX:
                        continue
                    _CALLER_CHECKS[ck] = (at, found)
                    kept += 1
    return kept


_ThenClose = later.ThenClose


def _then_close(resp: Any, then: Callable[[], Any]) -> bool:
    """`resp`'s body, held in memory, made to run `then` once written (later.ThenClose), its Content-Length kept.
    False for a streamed body (it would hold the request's context as long as it streams) or no webob answer."""
    if not isinstance(resp, webob.Response) or not isinstance(resp.app_iter, list):
        return False
    length = resp.content_length
    resp.app_iter = later.ThenClose(resp.app_iter, then)
    resp.content_length = length
    return True


def _refresh_ahead_wanted(ctx) -> bool:
    return float(CONF.api.caller_check_cache_s or 0) > 0 and bool(getattr(ctx, "project_id", None)) and \
        bool(getattr(ctx, "auth_token", None))


def _with_refresh_ahead(resp: Any, ctx) -> Any:
    """`resp`, whose body, once written, runs _caller_refresh_ahead for `ctx` (S5): only where answers are kept, for a
    request with a project and a token, and a body held in memory (a streamed one would hold the request's context as
    long as it streams). Its Content-Length is kept."""
    if _refresh_ahead_wanted(ctx):
        _then_close(resp, lambda: _caller_refresh_ahead(ctx))
    return resp


def _with_later(resp: Any, ctx, jobs: list) -> Any:
    """`resp` with the work its request kept for later (common/later.py) and S5's refresh ahead run once its body is
    written; a streamed body (or none) has that work run now, and no refresh ahead, as before."""
    if ctx is not None and _refresh_ahead_wanted(ctx) and isinstance(resp, webob.Response) and \
            isinstance(resp.app_iter, list):
        jobs = [*jobs, (lambda: _caller_refresh_ahead(ctx), None)]
    if not jobs:
        return resp
    if not _then_close(resp, lambda: later.run(jobs)):
        later.run(jobs)
    return resp


# The service's Neutron adapter of the caller checks, one per process, and Neutron's endpoint once read from the
# catalog. Made on every check before 3 Dec 2026, each cold check (a process's first create of a project on a network,
# or its first after CALLER_CHECK_STALE_MAX_S) first asked Keystone for a new service token: on a live cloud, 5 of 41
# creates took 367 to 817 ms on 3 Dec 2026 17:03 UTC, each with its group check (checks_ms 320 to 402) and its direct
# check (in agent_claim_ms, 324 to 431 beside an agent call of 5 to 10 ms), and py-spy on a host put that time
# under keystoneauth1 get_auth_ref (measured: redu's log of the engine's create timings, RUNLOG 2026-12-03). Kept, a
# cold check is the one GET with the caller's token; keystoneauth renews the service token itself when it is needed.
_CALLER_NEUTRON: Optional[Any] = None
_CALLER_NEUTRON_URL: Optional[str] = None
_CALLER_NEUTRON_LOCK = threading.Lock()


def _caller_neutron() -> tuple[Any, Optional[str]]:
    """The kept adapter, and Neutron's endpoint once known (None before the first check that needs it)."""
    global _CALLER_NEUTRON
    if _CALLER_NEUTRON is None:
        with _CALLER_NEUTRON_LOCK:
            if _CALLER_NEUTRON is None:
                from sandredu.agent.network import Neutron

                _CALLER_NEUTRON = Neutron().adapter
    return _CALLER_NEUTRON, _CALLER_NEUTRON_URL


# the parts of an owner process's pause or resume, and the host agent's time on it, as the request timing names them
# (common/reqtimer.py: Server-Timing and the slow log; redu logs each as engine_<name>)
_OWNER_PARTS = (("total_ms", "owner"), ("pause_ms", "pause"), ("unpause_ms", "unpause"), ("clock_ms", "clock"),
                ("agent_request_ms", "hostagent"))


def _owner_parts(r: Any) -> None:
    """A pause's or a resume's `timings` from its host (Shim.pause, Shim.resume, AgentManager.action, the data path)
    into this request's timing, inside its `agent` phase (redu's speed plan of 4 Dec 2026, its timers)."""
    t = r.get("timings") if isinstance(r, dict) else None
    if not isinstance(t, dict):
        return
    for key, name in _OWNER_PARTS:
        v = t.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            reqtimer.add(name, v / 1000)


def _caller_neutron_ready() -> None:
    """The caller checks' adapter made, and Neutron's endpoint read from the catalog with the service user, at a
    process's start (API.warm_up), so that its first check is one GET with the caller's token instead of a service
    token, a catalog read and the GET (redu's speed plan of 4 Dec 2026, S4; analysis E2: run 25's first create in each
    new process spent 293 to 363 ms in `seam`, against 35 to 93 in run 26). Nothing is asked of Neutron here."""
    global _CALLER_NEUTRON_URL
    svc, base = _caller_neutron()
    if base is None:
        _CALLER_NEUTRON_URL = svc.get_endpoint().rstrip("/")


def _neutron_as_caller(ctx, path: str, key: str) -> Any:
    """`key` of Neutron's answer to GET `path` asked with the caller's token (what the caller may see), or None when
    Neutron says no. Without a token (noauth) the service user's view is all there is. The service's adapter and
    Neutron's endpoint are kept per process (_caller_neutron)."""
    global _CALLER_NEUTRON_URL
    svc, base = _caller_neutron()
    with reqtimer.phase("caller"):      # a request's own wait on Neutron (7 Dec 2026); nothing outside a request
        if ctx.auth_token:
            if base is None:
                base = _CALLER_NEUTRON_URL = svc.get_endpoint().rstrip("/")
            r = svc.session.get(base + path, headers={"X-Auth-Token": ctx.auth_token}, authenticated=False,
                                raise_exc=False)
        else:
            r = svc.get(path, raise_exc=False)
    return r.json().get(key) if r.status_code == 200 else None


_UUID = re.compile(r"^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$", re.I)


def _neutron_write_as_caller(ctx, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, Any]:
    """A Neutron write asked with the caller's token (decision D14: the floating IP of a sandbox on a network of the
    caller's is the caller's, in the caller's project and quota). (status, the answer's JSON or None)."""
    global _CALLER_NEUTRON_URL
    if not ctx.auth_token:
        raise exception.Forbidden(reason="a floating IP is made with the caller's token, and this request has none")
    svc, base = _caller_neutron()       # kept per process, as the caller checks' (3 Dec 2026)
    if base is None:
        base = _CALLER_NEUTRON_URL = svc.get_endpoint().rstrip("/")
    r = svc.session.request(base + path, method, json=body, headers={"X-Auth-Token": ctx.auth_token}, authenticated=False,
                            raise_exc=False)
    try:
        data = r.json() if r.content else None
    except ValueError:
        data = None
    return r.status_code, data


def _neutron_type(data: Any) -> str:
    """Neutron's error class name (NeutronError.type, such as OverQuota), or ''."""
    try:
        t = (data or {}).get("NeutronError", {}).get("type")
    except AttributeError:
        return ""
    return t if isinstance(t, str) else ""


def _neutron_error(data: Any) -> str:
    """Neutron's own message, one line (NeutronError.message), for a refusal the caller can act on."""
    try:
        msg = str((data or {}).get("NeutronError", {}).get("message") or "")
    except AttributeError:
        msg = ""
    return msg.splitlines()[0][:300] if msg else "no reason given"


def _network_request(ctx, body: dict[str, Any], network_id: Optional[str]) -> tuple[Optional[str], Optional[dict]]:
    """`security_groups` and `port_id` of a create, checked as the caller: Neutron answers with the caller's token,
    so a group or port the caller could not use itself looks missing (404). Returns the network the sandbox goes on
    and what the agent is to do there: ports sandredu makes with these groups' ids, or the caller's own port.

    Both are for networks of the caller's (network_id): on the cloud's shared sandbox network every port is
    sandredu's, with the cloud's egress-only group ([neutron] security_groups), so that sandboxes of different
    projects cannot reach each other."""
    groups, port_id = body.get("security_groups"), body.get("port_id")
    default_net = CONF.neutron.sandbox_network_id or None
    if port_id is not None:
        if groups is not None:
            raise exception.Invalid(reason="give security_groups or port_id, not both: a port carries its own "
                                           "groups (openstack port set --security-group)")
        if not isinstance(port_id, str) or not port_id:
            raise exception.Invalid(reason="port_id must be a Neutron port's id")
        port = _neutron_as_caller(ctx, f"/v2.0/ports/{urllib.parse.quote(port_id)}", "port")
        if not port or (port.get("project_id") != ctx.project_id and not policy.is_admin(ctx)):
            raise exception.NotFound(f"port {port_id} not found")
        if port.get("device_id") or port.get("device_owner"):
            # as Nova refuses a port that a server or a router already has
            raise exception.Conflict(reason=f"port {port_id} is in use (device_owner {port.get('device_owner') or '-'}"
                                            f", device_id {port.get('device_id') or '-'})")
        if network_id and network_id != port.get("network_id"):
            raise exception.Invalid(reason=f"port {port_id} is on network {port.get('network_id')}, not on "
                                           f"network_id {network_id}")
        if port.get("network_id") == default_net:
            raise exception.Invalid(reason="a port of the cloud's sandbox network cannot be given: its ports are "
                                           "sandredu's own")
        if not any(":" not in f.get("ip_address", ":") for f in port.get("fixed_ips") or []):
            raise exception.Invalid(reason=f"port {port_id} has no IPv4 address: a sandbox's traffic leaves "
                                           "through its port's IPv4 address")
        return port.get("network_id"), {"port": {"id": port_id}}
    if groups is not None:
        if not isinstance(groups, list) or not all(isinstance(g, str) and g for g in groups):
            raise exception.Invalid(reason="security_groups must be a list of security group names or ids")
        if not network_id or network_id == default_net:
            raise exception.Invalid(reason="security_groups apply to sandboxes on a network of yours (network_id); "
                                           "on the cloud's sandbox network every sandbox gets its egress-only group")
        ids = []
        for g in groups:
            if _UUID.match(g):
                sg = _caller_check(ctx, "security_group", g, f"/v2.0/security-groups/{g}", "security_group")
                found = [sg] if sg else []
            else:
                q = urllib.parse.urlencode({"name": g, "project_id": ctx.project_id})
                found = _neutron_as_caller(ctx, f"/v2.0/security-groups?{q}", "security_groups") or []
            if not found:
                raise exception.NotFound(f"security group {g} not found")
            if len(found) > 1:
                raise exception.Conflict(reason=f"{len(found)} security groups are named {g}: give its id")
            ids.append(found[0]["id"])
        return network_id, {"security_groups": ids}
    return network_id, None


# where a volume may not be mounted in the guest: the system's own directories
_SYSTEM_DIRS = ("/proc", "/sys", "/dev", "/run", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/var",
                "/tmp")


def _volumes_request(ctx, body: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
    """`volumes` of a create: Cinder volumes to attach and mount (docs/volumes.md), each checked as the caller (a
    volume the caller could not see in Cinder is 404), available, and not encrypted."""
    vols = body.get("volumes")
    if vols is None:
        return None
    if not isinstance(vols, list) or not vols:
        raise exception.Invalid(reason="volumes must be a non-empty list of objects")
    out: list[dict[str, Any]] = []
    for v in vols:
        if not isinstance(v, dict) or not isinstance(v.get("id"), str) or not v["id"]:
            raise exception.Invalid(reason="each volume needs its Cinder volume's id ('id')")
        mp = v.get("mount_path")
        if mp is not None:
            if not isinstance(mp, str) or len(mp) > 255 or "\\" in mp or \
                    any(ord(c) < 32 or ord(c) == 127 for c in mp):
                # the guest finds a volume's mounts in /proc/self/mounts, which escapes these (a detach unmounts them)
                raise exception.Invalid(reason="mount_path must be a string of at most 255 characters, without "
                                               "control characters or backslashes")
            norm = normal_mount_path(mp) if mp.startswith("/") and ".." not in mp.split("/") else ""
            # checked as the guest's kernel resolves it: `//proc` and `/./proc` are /proc (review of 959dca9)
            if not norm or norm == "/" or any(norm == d or norm.startswith(d + "/") for d in _SYSTEM_DIRS):
                raise exception.Invalid(reason=f"mount_path {mp!r} must be an absolute path outside the system's "
                                               f"own directories ({', '.join(_SYSTEM_DIRS)})")
            mp = norm
        fmt = v.get("format", True)
        if not isinstance(fmt, bool):
            raise exception.Invalid(reason="a volume's format must be true or false")
        vol = _cinder_volume_as_caller(ctx, v["id"])
        if not vol:
            raise exception.NotFound(f"volume {v['id']} not found")
        # the id as Cinder spells it: Cinder finds a volume by its id in capitals too (measured, RUNLOG 2026-11-12),
        # and takes a second attachment of a volume for the same instance (cinder 29.1.1
        # cinder/volume/api.py:2413-2475, _attachment_reserve), so one volume under two spellings was mounted twice
        vid = vol.get("id") or v["id"]
        mp = mp or f"/mnt/volumes/{vid}"
        if any(o["id"] == vid for o in out) or any(mount_paths_meet(o["mount_path"], mp) for o in out):
            raise exception.Invalid(reason="each volume and each mount_path may come once, and no mount_path may "
                                           "be inside another")
        if vol.get("status") != "available":
            raise exception.Conflict(reason=f"volume {vid} is {vol.get('status')}: only an available volume "
                                            "can be attached")
        if vol.get("encrypted"):
            raise exception.Invalid(reason=f"volume {vid} is encrypted: sandboxes cannot attach encrypted "
                                           "volumes yet")
        if vol.get("multiattach"):
            # Cinder lets a multiattach volume be attached again while in use: two sandboxes (or a server) would
            # mount one filesystem read-write at once
            raise exception.Invalid(reason=f"volume {vid} is multiattach: sandboxes cannot attach multiattach "
                                           "volumes (one filesystem would be mounted read-write twice)")
        out.append({"id": vid, "mount_path": mp, "format": fmt, "size_gb": vol.get("size")})
    return out


# Cinder's service adapter of _cinder_volume_as_caller and its /v3 root, kept per process as the caller checks' Neutron
# adapter is (_caller_neutron, 3 Dec 2026): made per call, each read first asked Keystone for a new service token.
_CALLER_CINDER: Optional[Any] = None
_CALLER_CINDER_ROOT: Optional[str] = None
_CALLER_CINDER_LOCK = threading.Lock()


def _caller_cinder() -> tuple[Any, str]:
    """The kept Cinder adapter and its /v3 root (read from the catalog once)."""
    global _CALLER_CINDER, _CALLER_CINDER_ROOT
    if _CALLER_CINDER is None or _CALLER_CINDER_ROOT is None:
        with _CALLER_CINDER_LOCK:
            if _CALLER_CINDER is None:
                from sandredu.agent.volumes import Cinder

                _CALLER_CINDER = Cinder().adapter
            if _CALLER_CINDER_ROOT is None:
                _CALLER_CINDER_ROOT = _CALLER_CINDER.get_endpoint().rstrip("/").rsplit("/v3", 1)[0] + "/v3"
    return _CALLER_CINDER, _CALLER_CINDER_ROOT


def _cinder_volume_as_caller(ctx, volume_id: str) -> Optional[dict[str, Any]]:
    """The volume as the caller sees it in Cinder (microversion 3.67: URLs without a project), or None."""
    svc, root = _caller_cinder()
    url = f"{root}/volumes/{urllib.parse.quote(volume_id)}"
    headers = {"OpenStack-API-Version": "volume 3.67"}
    if ctx.auth_token:
        headers["X-Auth-Token"] = ctx.auth_token
        r = svc.session.get(url, headers=headers, authenticated=False, raise_exc=False)
    else:
        r = svc.session.get(url, headers=headers, auth=svc.auth, raise_exc=False)
    return r.json().get("volume") if r.status_code == 200 else None


def _utf8_whole(data: bytes) -> bytes:
    """`data` without a UTF-8 character cut at its end: output read in parts would otherwise decode a split
    character as two replacement marks. The cut bytes come with the next part."""
    for i in range(1, min(4, len(data)) + 1):
        c = data[-i]
        if c & 0xC0 == 0x80:          # a continuation byte: look further back for the lead byte
            continue
        need = 2 if c & 0xE0 == 0xC0 else 3 if c & 0xF0 == 0xE0 else 4 if c & 0xF8 == 0xF0 else 1
        return data if need <= i else data[:-i]
    return data


def _exec_view(r: dict[str, Any]) -> dict[str, Any]:
    """A background command as the API shows it: its state and, when asked for, output as text from
    `<stream>_offset` to `<stream>_next` (bytes), `<stream>_lost` bytes dropped before it, `<stream>_more` when more
    waits."""
    out = {k: r.get(k) for k in ("id", "status", "cmdline", "pid", "exit_code", "signal", "error", "started_at",
                                 "ended_at", "duration_ms", "kill_sent", "stdout_bytes", "stderr_bytes")}
    for kind in ("stdout", "stderr"):
        if f"{kind}_b64" not in r:
            continue
        data = base64.b64decode(r[f"{kind}_b64"])
        if r.get("status") == "running" or r.get(f"{kind}_more"):
            data = _utf8_whole(data)
        out[kind] = data.decode("utf-8", "replace")
        out[f"{kind}_offset"] = r.get(f"{kind}_offset", 0)
        out[f"{kind}_next"] = out[f"{kind}_offset"] + len(data)
        out[f"{kind}_lost"] = r.get(f"{kind}_lost", 0)
        out[f"{kind}_more"] = bool(r.get(f"{kind}_more")) or out[f"{kind}_next"] < r.get(f"{kind}_bytes", 0)
    return out


def _idle_pause(metadata: Optional[dict[str, Any]]) -> Optional[int]:
    """metadata.idle_pause_s: seconds without activity before a running sandbox is paused (0 = never)."""
    v = (metadata or {}).get("idle_pause_s")
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 86400:
        raise exception.Invalid(reason="metadata.idle_pause_s must be an integer from 0 to 86400")
    return v


def _net_rate(body: dict[str, Any]) -> Optional[int]:
    """`net_rate_mbit`: the sandbox's bandwidth cap (docs/net-rate.md), whole Mbit/s each way (1 to 10000), or null or
    absent for none."""
    try:
        return engines_base.net_rate_mbit(body.get("net_rate_mbit"))
    except ValueError as e:
        raise exception.Invalid(reason=str(e))


def _utc_iso(t: Optional[datetime.datetime]) -> Optional[str]:
    """A naive UTC time from the database as ISO 8601 with milliseconds and Z, as the owner process writes them."""
    if t is None:
        return None
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


USAGE_FIELDS = ("cpu_seconds", "paused_seconds", "suspended_seconds", "wall_seconds")


def usage_view(u: Optional[dict[str, Any]], sb: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A sandbox's usage as GET /v1/sandboxes/{id}/usage and GET /v1/usage answer it: the totals since its claim as
    the database last got them (`at` says when its owner process read them), and its size as its row holds it now
    (`vcpus`, `memory_mb`: a resize changes them; after the row's purge, the size at the last reading). Before its
    first reading, zeros read at the claim. `final` once the sandbox is deleted and its totals frozen."""
    out: dict[str, Any] = {"sandbox_id": u["sandbox_id"] if u is not None else sb["id"]}
    if u is not None:
        out.update(project_id=u["project_id"], user_id=u.get("user_id"), since=_utc_iso(u.get("since")),
                   at=_utc_iso(u.get("at")), final=bool(u.get("final")), vcpus=u.get("vcpus"),
                   memory_mb=u.get("memory_mb"), **{k: round(float(u.get(k) or 0.0), 3) for k in USAGE_FIELDS})
    else:
        claim = (sb or {}).get("claimed_at") or (sb or {}).get("created_at")
        out.update(project_id=sb["project_id"], user_id=sb.get("user_id"), since=_utc_iso(claim),
                   at=_utc_iso(claim), final=sb.get("status") == "deleted", vcpus=sb.get("vcpus"),
                   memory_mb=sb.get("memory_mb"), **{k: 0.0 for k in USAGE_FIELDS})
    if sb is not None and sb.get("status") != "deleted":
        out.update(vcpus=sb.get("vcpus"), memory_mb=sb.get("memory_mb"))
    return {k: out.get(k) for k in ("sandbox_id", "project_id", "user_id", "since", "at", "final", "vcpus",
                                     "memory_mb", *USAGE_FIELDS)}


def template_view(t: dict[str, Any]) -> dict[str, Any]:
    out = {k: t.get(k) for k in ("id", "name", "project_id", "visibility", "engine", "rootfs_image_id",
                                 "kernel_image_id", "boot_args", "warmup", "vcpus", "memory_mb", "disk_gb",
                                 "status", "created_at")}
    # its elastic limits (docs/elastic.md), as the API checks them: max_vcpus, min_memory_mb, max_memory_mb, or null
    # (redu's ROADMAP S1). A create may ask any size inside them; each sandbox's own range, which a resize is checked
    # against, is in the sandbox's view (`resize`)
    try:
        extra = t.get("extra") if isinstance(t.get("extra"), dict) else None
        engines_base.elastic_range(extra, int(t.get("vcpus") or 1), int(t.get("memory_mb") or 512))
        out["elastic"] = engines_base.elastic_setting(extra)
    except (TypeError, ValueError):
        out["elastic"] = None
    return out


def _ssh_view(sb: dict[str, Any]) -> dict[str, Any]:
    """A sandbox's SSH (docs/ssh.md): its authorized keys (public), the server's state and its host keys, with the
    known_hosts lines a client pins them by: the sandbox's id as the host name (as the engine's path reaches it, or
    `ssh -o HostKeyAlias=<id>`), and its public address when it has one (review of 792338a, finding 8)."""
    ssh = (sb.get("decision") or {}).get("ssh") or {}
    keys = [{k: x.get(k) for k in ("type", "fingerprint", "comment", "key")} for x in ssh.get("keys") or []]
    host = [{k: x.get(k) for k in ("type", "fingerprint", "key")} for x in ssh.get("host_keys") or []]
    address = sb.get("floating_ip_address")
    names = ",".join(str(n) for n in (sb.get("id"), address) if n)
    return {"keys": keys, "server": ssh.get("server") or "stopped", "host_keys": host,
            "known_hosts": [f"{names} {h['key']}" for h in host if h.get("key")],
            "address": address, "port": 22}


def template_build_view(b: dict[str, Any], admin: bool = False, log: bool = True) -> dict[str, Any]:
    """A template build (docs/oci-templates.md) as its project reads it; admins also read which conductor runs it."""
    out = {k: b.get(k) for k in ("id", "project_id", "user_id", "name", "image", "status", "digest", "template_id",
                                 "rootfs_image_id", "error", "sizes", "params")}
    out["cancel_requested"] = bool(b.get("cancel"))
    for k in ("created_at", "started_at", "finished_at"):
        out[k] = _utc_iso(b.get(k))
    if log:
        out["log"] = b.get("log") or ""
    if admin:
        out["conductor"] = b.get("conductor")
    return out


def check_elastic(engine: str, extra: Optional[dict[str, Any]], vcpus: int, memory_mb: int) -> Optional[dict]:
    """A template's `extra.elastic` checked for a template of this engine and size (docs/elastic.md): the setting
    (each sandbox's range comes from it and the size the sandbox is created at), or None when it sets none;
    exception.Invalid saying why for one that is wrong, that its own size does not fit or that the engine cannot
    hold. A template's create and `sandredu-manage template set-elastic` check the same way."""
    try:
        engines_base.elastic_range(extra, vcpus, memory_mb)
        el = engines_base.elastic_setting(extra)
    except ValueError as e:
        raise exception.Invalid(reason=str(e))
    if el is not None and not engines_mod.can_resize(engine):
        # the engine's kind, not this process's default instance of it (which has no jailer: a Firecracker host's
        # own engine says in its capabilities whether it can, and builds without the range when it cannot)
        raise exception.Invalid(reason=f"engine {engine} cannot resize a running VM: no elastic range")
    caps = engines_mod.capabilities_of(engine)
    if el is not None and caps is not None:
        if el["max_vcpus"] > caps.max_vcpus or el["max_memory_mb"] > caps.max_memory_mb:
            raise exception.Invalid(reason=f"extra.elastic goes beyond what engine {engine} allows "
                                           f"({caps.max_vcpus} vCPUs, {caps.max_memory_mb} MiB)")
    return el


def _remote_error(e: Exception) -> webob.Response:
    """Map exceptions coming back over RPC (agent/shim/conductor) or the data path to HTTP.

    oslo.messaging rebuilds an allowed remote exception as a subclass named `<Name>_Remote` whose message ends with
    the remote traceback (measured through the AMQP driver; the fake driver used in unit tests hands back the
    original exception). Clients get the class name without the suffix and the first line of the message only.
    """
    return _error(*_error_parts(e))


def _error_parts(e: Exception, log: bool = True) -> tuple[int, str, str, Optional[str]]:
    """(status, title, detail, code) of _remote_error: also what a volume's `fault` may say, never more (review of
    959dca9: the fault showed an internal URL that the answer hid)."""
    name, message = faults.remote_parts(e)
    msg = message.split("\n", 1)[0].strip()
    if isinstance(e, messaging.MessagingTimeout):
        return 504, "Gateway Timeout", faults.TIMEOUT_TEXT, None
    if name == "ShimError":
        code = getattr(e, "code", None) or (getattr(e, "kwargs", {}) or {}).get("code")
        if code is None and "denied" in str(msg).lower():
            code = "denied"
        status = {"denied": 403, "invalid_state": 409, "suspended": 409, "gone": 404, "not_found": 404, "busy": 429,
                  "in_use": 409, "no_egress_proxy": 409, "guest": 502,
                  # saved for its host's maintenance (decision D20): back in a few minutes
                  "saved": 503}.get(code or "", 500)
        return status, "Sandbox error", str(msg), code
    if isinstance(e, exception.SandreduException):
        more = message.strip().split("\n")[1:]
        if log and more:
            # the lines after the first are for operators (host names: P30). The answer carries the first line
            # only, to admins too, as `fault` does (P28): a client that calls as admin and shows `detail` to its own
            # users shows no host. Logged as one line, so that the request id's prefix (oslo.log puts it on the
            # first line only) stands before the host
            (LOG.warning if e.code >= 500 else LOG.info)(
                "answered %s %s: %s", e.code, name, " | ".join([msg] + [m.strip() for m in more if m.strip()]))
        # an error the API raised itself may name a code for clients to act on (`error_code`, the action egress_rules)
        return e.code, name, msg, (getattr(e, "kwargs", None) or {}).get("error_code")
    if name in faults.DEPENDENCY_DOWN:
        # Placement, Neutron, Glance, Keystone or the database did not answer: a 503 the client may retry, without
        # the internal URL the message names (it answered 500 with that URL before)
        if log:
            LOG.warning("a service sandredu depends on did not answer: %s: %s", name, msg)
        return 503, "Service Unavailable", faults.DEPENDENCY_DOWN_TEXT, None
    if log:
        LOG.exception("unexpected error")
    # as Nova does: the class only; the message can name internal hosts, paths or SQL. The log has all of it, found
    # by the request id the response carries
    return 500, "Internal Server Error", (f"unexpected {name}; report it with the request id "
                                          "(x-openstack-request-id) of this response"), None


def _int(value: Any, name: str, minimum: Optional[int] = None, maximum: Optional[int] = None) -> Optional[int]:
    """An optional integer field from a body or query string: 400 instead of a 500 on bad input."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise exception.Invalid(reason=f"{name} must be an integer")
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise exception.Invalid(reason=f"{name} must be an integer")
    if (minimum is not None and v < minimum) or (maximum is not None and v > maximum):
        if maximum is None:
            raise exception.Invalid(reason=f"{name} must be at least {minimum}")
        if minimum is None:
            raise exception.Invalid(reason=f"{name} must be at most {maximum}")
        raise exception.Invalid(reason=f"{name} must be between {minimum} and {maximum}")
    return v


def max_lifetime_s() -> Optional[int]:
    """The longest a sandbox lives, in seconds: [api] max_lifetime_days (365 by default, 30 until 30 Nov 2026), or None
    when it is 0, no cap (decision D20). The largest timeout_s at create, and the end no extend goes past, counted from
    when the sandbox began (its claim or its create)."""
    days = CONF.api.max_lifetime_days
    return days * 86400 if days else None


# What a create's or an extend's timeout_s may be on a cloud without a lifetime cap ([api] max_lifetime_days = 0,
# decision D20): NO_END, no end at all (its expires_at null; the reconciler never ends it), or 1 to TIMEOUT_S_MAX, the
# largest a 32-bit timeout_s column holds (sandredu/db/models.py). With a cap, 1 to the cap, as before.
NO_END = 0
TIMEOUT_S_MAX = 2 ** 31 - 1


def _lifetime(value: Any) -> Optional[int]:
    """A create's or an extend's timeout_s: None when absent (the create's default), NO_END where there is no cap, else
    whole seconds within the cap. 400 otherwise, naming what may be asked: an API from before D20 answers 400 to
    timeout_s 0 too, so a caller asking for no end never gets a sandbox with an end without being told."""
    if isinstance(value, float) and not value.is_integer():
        # int() would cut 0.5 to 0, which is no end (review of 1fdd3a0, finding 9)
        raise exception.Invalid(reason="timeout_s must be a whole number of seconds")
    v = _int(value, "timeout_s")
    if v is None:
        return None
    cap = max_lifetime_s()
    if cap is None:
        if not NO_END <= v <= TIMEOUT_S_MAX:
            raise exception.Invalid(reason=f"timeout_s must be between 1 and {TIMEOUT_S_MAX}, or 0 for no end")
    elif not 1 <= v <= cap:
        raise exception.Invalid(reason=f"timeout_s must be between 1 and {cap}")
    return v


def _ends(timeout_s: int) -> Optional[datetime.datetime]:
    """A sandbox's expires_at for a lifetime of `timeout_s` from now: None for NO_END."""
    return None if timeout_s == NO_END else _now() + datetime.timedelta(seconds=timeout_s)


# A file travels to the guest base64-encoded in one 16 MiB frame (guest/src/proto.rs MAX_FRAME); a request body
# also carries exec stdin the same way. [oslo_middleware] max_request_body_size gets sandredu's default from this.
MAX_FILE_BYTES = 12 * 1024 * 1024 - 64 * 1024
MAX_REQUEST_BODY = 16 * 1024 * 1024
MAX_ENV_BYTES = 64 * 1024
# The guest agent reads at most MAX_FRAME / 2 bytes per answer (guest/src/main.rs, Op::ReadFile)
FILE_READ_BYTES = 8 * 1024 * 1024
_RANGE = re.compile(r"bytes=([0-9]{1,15})-([0-9]{0,15})")


def _byte_range(value: Optional[str]) -> Optional[tuple[int, Optional[int]]]:
    """`Range: bytes=start-end` or `bytes=start-` as (start, end or None); None without the header. Other forms
    (several ranges, a suffix such as bytes=-500) answer 400: say where to start."""
    if value is None:
        return None
    m = _RANGE.fullmatch(value.strip())
    if not m:
        raise exception.Invalid(reason="Range must be bytes=start-end or bytes=start- (one range)")
    start, end = int(m.group(1)), (int(m.group(2)) if m.group(2) else None)
    if end is not None and end < start:
        raise exception.Invalid(reason="Range end is before its start")
    return start, end


def _env(value: Any, name: str = "env") -> Optional[dict[str, str]]:
    """env for a create or an exec: names and values are strings. Checked before anything is claimed: a number as a
    value failed inside the guest during the claim, which cost a warm VM of a shared pool and a cold build that
    failed again (security review, finding 7)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise exception.Invalid(reason=f"{name} must be an object of strings")
    total = 0
    for k, v in value.items():
        if not k or "=" in k or "\0" in k:
            raise exception.Invalid(reason=f"{name}: {k!r} is not a valid variable name")
        if not isinstance(v, str) or "\0" in v:
            raise exception.Invalid(reason=f"{name}: the value of {k} must be a string")
        total += len(k) + len(v) + 2
    if total > MAX_ENV_BYTES:
        raise exception.Invalid(reason=f"{name} is larger than {MAX_ENV_BYTES // 1024} KiB")
    return value


FIRST_EXEC_FIELDS = frozenset({"argv", "command", "env", "cwd", "stdin", "timeout_ms"})


def _first_exec_request(value: Any) -> Optional[dict[str, Any]]:
    """A create's first command (`"exec"` in its body; common/firstexec.py): the fields POST /v1/sandboxes/{id}/exec
    takes, checked as that route checks them, as the agent's exec takes them (argv, env, cwd, stdin_b64, timeout_ms).
    It always waits for its command (no `wait`). None when the body has none. Checked before anything is claimed."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise exception.Invalid(reason="'exec' must be an object")
    unknown = sorted(set(value) - FIRST_EXEC_FIELDS)
    if unknown:
        raise exception.Invalid(reason=f"'exec' takes {', '.join(sorted(FIRST_EXEC_FIELDS))}; not {', '.join(unknown)}")
    if value.get("argv") is not None:
        if not isinstance(value["argv"], list) or not value["argv"]:
            raise exception.Invalid(reason="'exec.argv' must be a non-empty list of strings")
        argv = [str(a) for a in value["argv"]]
    elif value.get("command"):
        argv = ["/bin/sh", "-c", str(value["command"])]
    else:
        raise exception.Invalid(reason="'exec.argv' (list) or 'exec.command' (string) is required")
    stdin = value.get("stdin")
    if stdin is not None and not isinstance(stdin, str):
        raise exception.Invalid(reason="exec.stdin must be a string")
    if value.get("cwd") is not None and not isinstance(value.get("cwd"), str):
        raise exception.Invalid(reason="exec.cwd must be a string")
    env = _env(value.get("env"), "exec.env")
    timeout_ms = (_int(value.get("timeout_ms"), "exec.timeout_ms", 1, CONF.api.max_exec_timeout_ms)
                  or CONF.api.default_exec_timeout_ms)
    return {"argv": argv, "env": env, "cwd": value.get("cwd"),
            "stdin_b64": base64.b64encode(stdin.encode()).decode() if isinstance(stdin, str) else None,
            "timeout_ms": timeout_ms}


def _exec_result(r: dict[str, Any]) -> dict[str, Any]:
    """An agent exec's answer as POST /v1/sandboxes/{id}/exec gives it, its timings apart: the output decoded and cut
    to [api] max_output_bytes."""
    out_all = base64.b64decode(r.get("stdout_b64", ""))
    err_all = base64.b64decode(r.get("stderr_b64", ""))
    out, err = out_all[: CONF.api.max_output_bytes], err_all[: CONF.api.max_output_bytes]
    return {"exit_code": r.get("exit_code"), "signal": r.get("signal"),
            "stdout": out.decode("utf-8", "replace"), "stderr": err.decode("utf-8", "replace"),
            "stdout_truncated": len(out_all) > len(out), "stderr_truncated": len(err_all) > len(err),
            "duration_ms": round((r.get("duration_us") or 0) / 1000, 3)}


def _rules(metadata: Optional[dict[str, Any]]) -> Optional[list]:
    """metadata.rules, checked before anything is claimed (a bad list used to cost a warm VM and a 500)."""
    rules = (metadata or {}).get("rules")
    if rules is None:
        return None
    from sandredu.shim.rules import RuleSet

    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise exception.Invalid(reason="metadata.rules must be a list of objects")
    try:
        RuleSet(rules)
    except (TypeError, ValueError, re.error) as e:
        raise exception.Invalid(reason=f"metadata.rules: {e}")
    return rules


WHERE_CACHE_SIZE = 20000


class _BoundedCache:
    """A dict that keeps at most `limit` entries, dropping the oldest. The API's sandbox-to-host cache was filled on
    every create and emptied only by a delete through the same API process: with several uWSGI processes, and for
    sandboxes that expired, entries stayed for good (about 4900 an hour at the 2025.1 soak's rate, inferred)."""

    def __init__(self, limit: int):
        self.limit = limit
        self._d: dict = {}
        self._lock = threading.Lock()

    def get(self, key, default=None):
        with self._lock:
            return self._d.get(key, default)

    def __getitem__(self, key):
        with self._lock:
            return self._d[key]

    def __setitem__(self, key, value) -> None:
        with self._lock:
            self._d.pop(key, None)
            self._d[key] = value
            while len(self._d) > self.limit:
                del self._d[next(iter(self._d))]

    def pop(self, key, default=None):
        with self._lock:
            return self._d.pop(key, default)

    def __len__(self) -> int:
        with self._lock:
            return len(self._d)


# The errors that say a call's answer never came, so the callee may still be running it: an RPC or data path timeout,
# a cut connection, the agent's own wait on the owner process running out (it crosses RPC by its class name)
NO_ANSWER = frozenset({"MessagingTimeout", "TimeoutError", "timeout", "OSError", "ConnectionError",
                       "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError", "ConnectFailed"})


def _no_answer(e: BaseException) -> bool:
    """Whether `e` says the answer never came (NO_ANSWER), rather than that the call ran and failed."""
    if isinstance(e, (messaging.MessagingTimeout, TimeoutError, ConnectionError)):
        return True
    return faults.remote_parts(e)[0] in NO_ANSWER


# the size at the end of a part's past_end message (shim/core.py PastEnd): "... past the end of the file (N bytes)"
_PAST_END_SIZE = re.compile(r"\((\d+) bytes\)$")


def _predates_parts(e: BaseException) -> bool:
    """A write of a part refused by an agent or owner process from before writes in parts (decision D27): the data
    path's "no method", oslo.messaging's NoSuchMethod, or an owner process's "unknown op". Each refused the call
    before writing anything."""
    name, message = faults.remote_parts(e)
    text = f"{name} {message} {e}"
    return "write_file_part" in text and any(
        s in text for s in ("no method", "NoSuchMethod", "does not support RPC method", "unknown op"))


def _shim_code(e: BaseException) -> Optional[str]:
    """The owner process's error code of a failed call (shim/server.py), over RPC or the data path; None for any
    other error."""
    if faults.remote_parts(e)[0] != "ShimError":
        return None
    return getattr(e, "code", None) or (getattr(e, "kwargs", {}) or {}).get("code")


def _for_port_create(e: BaseException) -> BaseException:
    """What a create on the owner's own port answers when its warm VM's move, or the claim after it, failed and the VM
    was deleted (docs/warm-networks.md, section 5): the error itself when its first line is sandredu's own words (its
    exceptions keep what operators need in details; a rule's denial, a state, the guest's words), else MoveFailed with
    the error's text in details, for the log only: an owner process's internal error names a Python class and its
    message, which can name the host's paths (security review of 5704c9e, Low 1). Errors that are not sandredu's own
    are answered without their text anyway (_error_parts)."""
    if faults.remote_parts(e)[0] == "ShimError" and (_shim_code(e) or "internal") == "internal":
        return exception.MoveFailed(reason="its owner process failed; try again",
                                    details=f"ShimError: {faults.remote_parts(e)[1]}")
    return e


def _attach_refused(e: BaseException) -> bool:
    """Whether a warm claim's move onto the owner's network failed with nothing on the VM's host changed (the agent's
    AttachRefused, over RPC or the data path): the VM may then go back to the warm set (docs/warm-networks.md)."""
    return isinstance(e, exception.AttachRefused) or faults.remote_parts(e)[0] == "AttachRefused"


def _resize_left_vm_as_it_was(e: BaseException) -> bool:
    """Whether a failed resize call left the VM as it was: the owner process refused or failed before it changed
    anything (its InvalidState, GuestError, Busy, a missing exec), or the agent refused before calling it (one
    operation at a time, the host down). Anything else (a timeout, an internal error) may have changed it."""
    name = getattr(e, "exc_type", None) or type(e).__name__
    if name.endswith("_Remote"):
        name = name[: -len("_Remote")]
    if name == "ShimError":
        code = getattr(e, "code", None) or (getattr(e, "kwargs", {}) or {}).get("code")
        return code in ("invalid_state", "guest", "busy", "not_found")
    return name in ("Conflict", "AgentUnavailable")


class API:
    def __init__(self, conductor: Optional[ConductorAPI] = None, agent: Optional[AgentAPI] = None):
        self.conductor = conductor or ConductorAPI()
        self.agent = agent or AgentAPI()
        self._where = _BoundedCache(WHERE_CACHE_SIZE)  # sandbox id -> (host, project_id); hot-path cache
        # work the caller does not wait for (casts), done beside the answer instead of before it
        self._bg = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="after-answer")
        # a warm create's running write (decision P40 (c)) on threads of its own: never queued behind the casts and
        # the synchronous deletes of failed claims the pool above runs (security review of 4 Dec 2026, finding D23-1:
        # two such deletes, up to the RPC timeout each, held every running write of the process meanwhile)
        self._running_bg = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="running-write")
        self._bg_pending: set[concurrent.futures.Future] = set()
        self._execs: dict[str, int] = {}                # project id -> execs running in this process
        self._execs_lock = threading.Lock()
        self._execs_freed = threading.Condition(self._execs_lock)
        self._exec_waiters: dict[str, int] = {}         # project id -> execs waiting for a slot in this process
        self._tpl_cache: dict[tuple[str, str], tuple[float, dict]] = {}   # (name|id, project) -> (expiry, row)
        self._tpl_lock = threading.Lock()
        self._tpl_refreshing: set[tuple[str, str]] = set()
        self._tpl_flights: dict[tuple[str, str], threading.Lock] = {}
        m = routes.Mapper()
        r = m.connect
        r("/", action="versions", conditions={"method": ["GET"]})
        r("/v1", action="version_v1", conditions={"method": ["GET"]})
        r("/v1/sandboxes", action="sandbox_create", conditions={"method": ["POST"]})
        r("/v1/sandboxes", action="sandbox_list", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}", action="sandbox_show", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}", action="sandbox_delete", conditions={"method": ["DELETE"]})
        r("/v1/sandboxes/{sid}/exec", action="sandbox_exec", conditions={"method": ["POST"]})
        r("/v1/sandboxes/{sid}/execs", action="exec_list", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}/execs/{xid}", action="exec_show", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}/execs/{xid}", action="exec_kill", conditions={"method": ["DELETE"]})
        r("/v1/sandboxes/{sid}/files", action="file_get", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}/files", action="file_put", conditions={"method": ["PUT"]})
        r("/v1/sandboxes/{sid}/files", action="file_patch", conditions={"method": ["PATCH"]})
        r("/v1/sandboxes/{sid}/terminal", action="sandbox_terminal", conditions={"method": ["POST"]})
        r("/v1/sandboxes/{sid}/ssh", action="sandbox_ssh", conditions={"method": ["POST"]})
        r("/v1/sandboxes/{sid}/ssh_keys", action="ssh_keys_show", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}/ssh_keys", action="ssh_keys_set", conditions={"method": ["PUT"]})
        r("/v1/sandboxes/{sid}/ssh_keys", action="ssh_keys_delete", conditions={"method": ["DELETE"]})
        r("/v1/sandboxes/{sid}/action", action="sandbox_action", conditions={"method": ["POST"]})
        r("/v1/sandboxes/{sid}/volumes", action="volume_list", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}/volumes", action="volume_attach", conditions={"method": ["POST"]})
        r("/v1/sandboxes/{sid}/volumes/{vid}", action="volume_detach", conditions={"method": ["DELETE"]})
        r("/v1/sandboxes/{sid}/events", action="sandbox_events", conditions={"method": ["GET"]})
        r("/v1/sandboxes/{sid}/snapshots", action="snapshot_create", conditions={"method": ["POST"]})
        r("/v1/sandboxes/{sid}/floating_ip", action="floating_ip_create", conditions={"method": ["POST"]})
        r("/v1/sandboxes/{sid}/floating_ip", action="floating_ip_delete", conditions={"method": ["DELETE"]})
        r("/v1/sandboxes/{sid}/usage", action="usage_show", conditions={"method": ["GET"]})
        r("/v1/usage", action="usage_list", conditions={"method": ["GET"]})
        r("/v1/snapshots", action="snapshot_list", conditions={"method": ["GET"]})
        r("/v1/snapshots/{snap_id}", action="snapshot_show", conditions={"method": ["GET"]})
        r("/v1/snapshots/{snap_id}", action="snapshot_delete", conditions={"method": ["DELETE"]})
        r("/v1/templates", action="template_create", conditions={"method": ["POST"]})
        r("/v1/templates", action="template_list", conditions={"method": ["GET"]})
        # before /v1/templates/{tid}, which would take "builds" for a template's name
        r("/v1/templates/builds", action="template_build_create", conditions={"method": ["POST"]})
        r("/v1/templates/builds", action="template_build_list", conditions={"method": ["GET"]})
        r("/v1/templates/builds/{bid}", action="template_build_show", conditions={"method": ["GET"]})
        r("/v1/templates/builds/{bid}", action="template_build_delete", conditions={"method": ["DELETE"]})
        r("/v1/templates/{tid}", action="template_show", conditions={"method": ["GET"]})
        r("/v1/templates/{tid}", action="template_delete", conditions={"method": ["DELETE"]})
        r("/v1/hosts", action="host_list", conditions={"method": ["GET"]})
        r("/v1/metrics", action="metrics", conditions={"method": ["GET"]})
        r("/v1/hosts/{name}", action="host_update", conditions={"method": ["PATCH"]})
        r("/v1/hosts/{name}/action", action="host_action", conditions={"method": ["POST"]})
        # the front service's leases of direct pause and resume (docs/direct-pause-resume.md, section 7)
        r("/v1/direct/leases", action="direct_leases", conditions={"method": ["POST"]})
        self.mapper = m

    @webob.dec.wsgify
    def __call__(self, req: webob.Request) -> webob.Response:
        match = self.mapper.match(environ=req.environ)
        if match is None:
            allowed = [m for m in ("GET", "POST", "PUT", "PATCH", "DELETE")
                       if self.mapper.match(environ={**req.environ, "REQUEST_METHOD": m}) is not None]
            if allowed:
                resp = _error(405, "Method Not Allowed", f"{req.method} is not allowed on {req.path}")
                resp.headers["Allow"] = ", ".join(allowed)
                return resp
            return _error(404, "Not Found", f"no route for {req.method} {req.path}")
        action = match.pop("action")
        reqtimer.app_start(action)
        handler: Callable = getattr(self, action)
        ctx = None
        # what the request starts for later (cache refreshes, casts, the running write) runs once its answer is
        # written (common/later.py; redu's speed plan of 4 Dec 2026, S3 E7)
        later.begin()
        try:
            try:
                ctx = self._context(req)
                try:
                    resp = handler(req, ctx, **match)
                except Exception as e:  # noqa: BLE001
                    if not self._moved_since(ctx, e, match.get("sid")):
                        raise
                    # the sandbox moved to another host since this process kept its host (decision D26): the old host
                    # had no owner process for it, so nothing ran; once more, with its row read again
                    resp = handler(req, ctx, **match)
            except webob.exc.HTTPException as e:
                resp = _error(e.code, e.title, e.explanation or e.detail or "")
            except Exception as e:  # noqa: BLE001
                # sandredu exceptions too: one rebuilt by oslo.messaging is a subclass named `<Name>_Remote` with the
                # remote traceback in its message (a cold create's NoValidHost answered 503 "NoValidHost_Remote" with
                # the conductor's traceback, measured on 2026.2 and 2025.1 on 2026-11-07)
                resp = _remote_error(e)
        except BaseException:
            later.run(later.end())                # no answer to wait for: the kept work now
            raise
        # with the project's kept network checks asked again once this answer is written (S5)
        return _with_later(resp, ctx, later.end())

    # -- helpers --------------------------------------------------------------------------------------------
    def _moved_since(self, ctx, e: BaseException, sid: Optional[str]) -> bool:
        """A call that found no owner process on the host this process kept for the sandbox (`gone`), while its row
        names another host, or says it is moving: it moved since (decision D26). The kept host goes, so the call can be
        made again; False for anything else."""
        if not sid or _shim_code(e) != "gone":
            return False
        hit = self._where.get(sid)
        if hit is None:
            return False
        try:
            sb = db.sandbox_get(sctx.get_admin_context(), sid)
        except Exception:  # noqa: BLE001 - deleted, or the database did not answer: the first answer stands
            return False
        if sb.get("status") == "moving" or (sb.get("status") in db.LIVE_STATUSES and sb.get("host") != hit[0]):
            self._where.pop(sid, None)
            return True
        return False

    def _context(self, req: webob.Request) -> sctx.RequestContext:
        ctx = sctx.RequestContext.from_environ(req.environ)
        if CONF.api.auth_strategy == "noauth":
            ctx.project_id = ctx.project_id or req.headers.get("X-Project-Id", "noauth-project")
            ctx.user_id = ctx.user_id or req.headers.get("X-User-Id", "noauth-user")
            if not ctx.roles:
                ctx.roles = [r.strip() for r in req.headers.get("X-Roles", "admin,member,reader").split(",")]
        return ctx

    @staticmethod
    def _body(req: webob.Request) -> dict[str, Any]:
        if not req.body:
            return {}
        try:
            body = json.loads(req.body)
        except ValueError:
            raise exception.Invalid(reason="body is not JSON")
        if not isinstance(body, dict):
            raise exception.Invalid(reason="body must be a JSON object")
        return body

    def _sandbox(self, ctx, sid: str, rule: str, include_deleted: bool = False, hot: bool = False) -> dict[str, Any]:
        # hot: a pause's or a resume's read, on a connection taken without a ping when used a moment ago (R3)
        sb = db.sandbox_get_hot(ctx, sid) if hot else db.sandbox_get(ctx, sid, include_deleted=include_deleted)
        # another project's sandbox is "not found" (no existence leak), as Nova does for servers
        if sb["project_id"] != ctx.project_id and not policy.is_admin(ctx):
            raise exception.SandboxNotFound(id=sid)
        policy.authorize(ctx, rule, {"project_id": sb["project_id"]})
        return sb

    def _where_is(self, ctx, sid: str, rule: str, seen: Optional[dict[str, Any]] = None,
                  hot: bool = False) -> tuple[str, str]:
        """The sandbox's host and project, kept per process; read from its row on a miss (then `seen` gets the row's
        status, and `hot` reads it as sandbox_get_hot does)."""
        hit = self._where.get(sid)
        if hit is not None:
            host, project = hit
            if project != ctx.project_id and not policy.is_admin(ctx):
                raise exception.SandboxNotFound(id=sid)
            policy.authorize(ctx, rule, {"project_id": project})
            return hit
        sb = self._sandbox(ctx, sid, rule, hot=hot)
        if seen is not None:
            seen["status"] = sb["status"]
        if sb["status"] == "claiming" and sb.get("host"):
            sb = self._claimed_soon(ctx, sid, sb)
        if sb["status"] == "moving":
            # to another host now (decision D26): try again once the move ends
            raise exception.SandboxMoving(id=sid, error_code="moving")
        if sb["status"] not in db.LIVE_STATUSES or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}")
        self._where[sid] = (sb["host"], sb["project_id"])
        return self._where[sid]

    CLAIMING_WAIT_S = 0.5        # a warm create's running write, made beside its answer: milliseconds (P40 (c))
    CLAIMING_RECENT_S = 30.0

    def _claimed_soon(self, ctx, sid: str, sb: dict[str, Any]) -> dict[str, Any]:
        """A call for a sandbox whose warm create has answered while its running write is still being made (decision
        P40 (c), 3 Dec 2026) waits for that write, at most CLAIMING_WAIT_S, instead of being refused as not running.
        Only for a claim of the last CLAIMING_RECENT_S: an older claiming row is a claim that failed or a write that
        never landed, for the conductor's reconcile. Returns the row as last read."""
        claimed = sb.get("claimed_at")
        if not isinstance(claimed, datetime.datetime) or \
                (db._now() - claimed).total_seconds() > self.CLAIMING_RECENT_S:
            return sb
        end = time.monotonic() + self.CLAIMING_WAIT_S
        while sb["status"] == "claiming" and time.monotonic() < end:
            time.sleep(0.004)
            sb = db.sandbox_get(ctx, sid)
        return sb

    def _template(self, ctx, ref: str) -> dict[str, Any]:
        """Template lookup with a short per-process cache: templates change rarely and the create path is hot.

        Fresh entry: used. Expired entry: used while one background thread reloads it. Missing or very old: loaded
        on the request, once per key at a time. Measured need: on expiry, 10 concurrent creates each queried the
        database and the lookup took 74 to 104 ms instead of about 2 (RUNLOG 03:46).
        """
        key = (ref, ctx.project_id or "")
        ttl = CONF.api.template_cache_s
        hit = self._tpl_cache.get(key)
        now = time.monotonic()
        if hit is not None and hit[0] > now:
            return hit[1]
        if hit is not None and ttl and now - hit[0] < 10 * ttl:
            with self._tpl_lock:
                start = key not in self._tpl_refreshing
                self._tpl_refreshing.add(key)
            if start:
                def unmark(k=key) -> None:    # no thread: the next lookup starts one
                    with self._tpl_lock:
                        self._tpl_refreshing.discard(k)
                # started once this request's answer is written (common/later.py), not while it runs
                later.soon(lambda k=key: threading.Thread(target=self._template_reload, args=(k,), daemon=True,
                                                          name="template-refresh").start(), unmark)
            return hit[1]
        with self._tpl_lock:
            flight = self._tpl_flights.setdefault(key, threading.Lock())
        with flight:
            hit = self._tpl_cache.get(key)
            if hit is not None and hit[0] > time.monotonic():
                return hit[1]
            return self._template_load(key)

    def _template_load(self, key: tuple[str, str]) -> dict[str, Any]:
        ref, project_id = key
        t = db.template_get(sctx.get_admin_context(), ref, project_id=project_id or None)
        self._tpl_cache[key] = (time.monotonic() + CONF.api.template_cache_s, t)
        return t

    def warm_up(self) -> None:
        """At process start, in one background thread (build_app): the public templates cached for the projects active
        in the last quota.WARM_UP_DAYS days (at most quota.WARM_UP_PROJECTS, the most recent first), a create's reads
        run once (their statements compiled), then those projects' limits fetched (quota.prefetch). Measured 2 Dec
        2026 on a live cloud right after the API processes restarted: the first creates of a project in a new process
        spent 130 to 240 ms fetching its limits and up to 66 ms on a first template lookup; once warm, 2 to 7 ms of
        checks. Only where limits come from Keystone (unified_limits): elsewhere (noop, tests) nothing of that runs.
        Before all that, where the caller checks' answers are kept ([api] caller_check_cache_s), those of the live
        sandboxes' networks and groups are kept ahead (_caller_checks_warm, 7 Dec 2026), whatever the limits."""
        limits = CONF.quota.driver == "unified_limits"
        if not limits and float(CONF.api.caller_check_cache_s or 0) <= 0:
            return

        def run():
            time.sleep(random.uniform(0, 2))     # a node's API processes start together: their reads spread out
            self._warm_up_now(limits=limits)

        threading.Thread(target=run, name="api-warm-up", daemon=True).start()

    def _warm_up_now(self, limits: bool = True) -> None:
        """warm_up's work, in the calling thread: the caller checks kept ahead first, then (`limits`) the rest."""
        try:
            _caller_neutron_ready()
        except Exception:  # noqa: BLE001 - the first caller check reads it then, as before
            LOG.warning("warm-up: Neutron's endpoint for the caller checks could not be read", exc_info=True)
        ctx = sctx.get_admin_context()
        if float(CONF.api.caller_check_cache_s or 0) > 0:
            try:
                LOG.info("warm-up: %d network and group checks kept ahead", _caller_checks_warm(ctx))
            except Exception:  # noqa: BLE001 - a warm-up never stops a process
                LOG.warning("warm-up: the live sandboxes' checks could not be kept ahead", exc_info=True)
        if not limits:
            return
        try:
            pids = db.recent_projects(ctx, quota.WARM_UP_DAYS, quota.WARM_UP_PROJECTS)
        except Exception:  # noqa: BLE001 - a warm-up never stops a process
            LOG.warning("warm-up: the recent projects could not be read", exc_info=True)
            return
        for read in (lambda: db.host_list(ctx), lambda: db.project_usage(ctx, pids[0] if pids else "warm-up"),
                     lambda: db.sandbox_get(ctx, "warm-up")):
            try:
                read()
            except Exception:  # noqa: BLE001 - sandbox_get answers NotFound; the statement is compiled
                pass
        names: list[str] = []
        try:
            names = [t["name"] for t in db.template_list(ctx)
                     if t.get("visibility") == "public" and t.get("status") == "active"]
        except Exception:  # noqa: BLE001
            LOG.warning("warm-up: the templates could not be read", exc_info=True)
        cached = 0
        for pid in pids:
            for name in names:
                try:
                    self._template_load((name, pid))
                    cached += 1
                except Exception:  # noqa: BLE001
                    pass
        n = quota.prefetch(pids)
        LOG.info("warm-up: %d recent projects, %d template lookups cached, limits of %d fetched", len(pids), cached,
                 n)

    def _template_reload(self, key: tuple[str, str]) -> None:
        try:
            self._template_load(key)
        except exception.NotFound:
            self._tpl_cache.pop(key, None)      # deleted or hidden now: the next create looks it up again
        except Exception:  # noqa: BLE001
            LOG.warning("template cache refresh of %s failed", key[0], exc_info=True)
        finally:
            with self._tpl_lock:
                self._tpl_refreshing.discard(key)

    # -- versions -------------------------------------------------------------------------------------------
    def versions(self, req, ctx):
        return _json(200, {"versions": [self._v1(req)]})

    def version_v1(self, req, ctx):
        return _json(200, {"version": self._v1(req)})

    @staticmethod
    def _v1(req):
        return {"id": "v1", "status": "CURRENT", "min_version": API_VERSION_MIN, "max_version": API_VERSION_MAX,
                "links": [{"rel": "self", "href": req.host_url + "/v1"}]}

    # -- sandboxes ------------------------------------------------------------------------------------------
    def sandbox_create(self, req, ctx):
        return self._create(ctx, self._body(req))

    def _create(self, ctx, body: dict[str, Any], snapshot: Optional[dict[str, Any]] = None):
        """A create, from a template or (decision D14) from a snapshot: `body["snapshot"]`, or `snapshot` given by a
        fork. A sandbox made from a snapshot has the snapshot's template, engine and size, takes the cold path on the
        host the snapshot is on, and starts from its memory and disks."""
        t0 = time.perf_counter()
        policy.authorize(ctx, "sandredu:sandbox:create")
        snap = snapshot
        if snap is None and body.get("snapshot") is not None:
            if not isinstance(body["snapshot"], str):
                raise exception.Invalid(reason="snapshot must be a snapshot's id")
            snap = self._snapshot(ctx, body["snapshot"], "sandredu:snapshot:get")
        if snap is not None:
            if snap["status"] != "available":
                raise exception.Conflict(reason=f"snapshot {snap['id']} is {snap['status']}")
            for k in ("vcpus", "memory_mb", "disk_gb"):
                if body.get(k) is not None and _int(body.get(k), k) != snap[k]:
                    raise exception.Invalid(reason=f"a sandbox made from snapshot {snap['id']} has the snapshot's "
                                                   f"size: {k} {snap[k]}")
            if body.get("volumes"):
                raise exception.Invalid(reason="a sandbox made from a snapshot gets its volumes after its create "
                                               "(POST /v1/sandboxes/{id}/volumes), not with it")
            if body.get("template") not in (None, snap["template_id"]):
                raise exception.Invalid(reason=f"a sandbox made from snapshot {snap['id']} has its template; leave "
                                               "out template")
            body = {**body, "template": snap["template_id"], "vcpus": snap["vcpus"], "memory_mb": snap["memory_mb"],
                    "disk_gb": snap["disk_gb"]}
        if not body.get("template"):
            raise exception.Invalid(reason="'template' (name or id), or 'snapshot', is required")
        t_policy = time.perf_counter()
        template = self._template(ctx, body["template"])
        t_template = time.perf_counter()
        if template.get("status") != "active":
            raise exception.Conflict(reason=f"template {template['name']} is {template.get('status')}")
        if body.get("metadata") is not None and not isinstance(body.get("metadata"), dict):
            raise exception.Invalid(reason="metadata must be an object")
        _env(body.get("env"))
        direct_ops = _direct_ops(body.get("direct_ops"))      # checked before anything is claimed
        secrets = self._secrets_body(body.get("secrets"), body.get("env")) if body.get("secrets") else None
        if secrets:
            policy.authorize(ctx, "sandredu:sandbox:secrets", {"project_id": ctx.project_id})
        # a first command (common/firstexec.py): checked as POST /v1/sandboxes/{id}/exec checks one, for a caller that
        # may run commands in its project. A fork never has one: its child body takes only the fields fork names
        first = _first_exec_request(body.get("exec"))
        if first is not None:
            policy.authorize(ctx, "sandredu:sandbox:exec", {"project_id": ctx.project_id})
        first_result: Optional[dict[str, Any]] = None       # its result or error, once it ran or will never run
        first_in_claim = False
        # the seam sees the template at least the cloud's smallest sandbox ([seam] min_memory_mb); a snapshot's
        # sandbox keeps the snapshot's size (its memory is in the snapshot)
        seen = template if snap is not None else seam_base.effective_template(template)
        sreq = seam_base.SandboxRequest(project_id=ctx.project_id, user_id=ctx.user_id, template=seen,
                                        vcpus=_int(body.get("vcpus"), "vcpus", 1, 64),
                                        memory_mb=_int(body.get("memory_mb"), "memory_mb", 128, 262144),
                                        disk_gb=_int(body.get("disk_gb"), "disk_gb", 1, 2048),
                                        network_id=body.get("network_id"),
                                        timeout_s=_lifetime(body.get("timeout_s")),
                                        signals=body.get("signals") or {},
                                        metadata=body.get("metadata") or {})
        _rules(sreq.metadata)
        idle_pause_s = _idle_pause(sreq.metadata)     # validated before anything is claimed
        rate = _net_rate(body)                        # likewise
        _caller_ask_early(ctx, body)                  # its network questions at once; read below in today's order
        sreq.network_id, net_request = _network_request(ctx, body, sreq.network_id)
        if not (net_request or {}).get("port"):
            # a port of the caller's is enough: its network may be one the caller only reaches through that port
            _check_network(ctx, sreq.network_id)
        vol_request = _volumes_request(ctx, body)
        if vol_request:
            self._check_volume_slots(ctx, template, len(vol_request))
        seam = seam_mod.load()
        size = seam.size(sreq, seam_base.CloudView(hosts=[], templates=[seen], warm={}))
        if snap is None:
            size = seam_base.at_least(size)    # whatever the request or the driver said (23 Nov 2026)
        try:                                    # an elastic template's sandboxes start inside its limits
            el_create = engines_base.elastic_range(template.get("extra"), size.vcpus, size.memory_mb)
        except ValueError as e:
            raise exception.Invalid(reason=f"template {template['name']} is elastic, and {size.vcpus} vCPUs and "
                                           f"{size.memory_mb} MiB do not fit its range: {e}")
        if snap is not None and (size.engine, size.vcpus, size.memory_mb) != (snap["engine"], snap["vcpus"],
                                                                              snap["memory_mb"]):
            raise exception.Conflict(reason=f"snapshot {snap['id']} is of engine {snap['engine']} at {snap['vcpus']} "
                                            f"vCPUs and {snap['memory_mb']} MiB, and this create would be "
                                            f"{size.engine} at {size.vcpus} and {size.memory_mb}")
        if rate is not None and not engines_mod.can_limit_net(size.engine):
            raise exception.Invalid(reason=f"net_rate_mbit: sandboxes of engine {size.engine} cannot have a bandwidth "
                                           "cap")
        t_seam = time.perf_counter()
        # The quota: where a warm claim is tried, its own transaction counts the project's usage and checks it before
        # it takes a VM (quota.claim_check; one database transaction less per create, 2 Dec 2026); a create that tries
        # none has it counted on its own below, before anything is built. Limits are read here, never inside a
        # transaction. None: nothing to check here, or oslo.limit counts (enforce, as before).
        qcheck = quota.claim_check(ctx, ctx.project_id, size.vcpus, size.memory_mb, size.disk_gb)
        room = quota.enforce(ctx, ctx.project_id, size.vcpus, size.memory_mb, size.disk_gb) if qcheck is None \
            else None
        t_quota = time.perf_counter()
        # the operator's default, too, never past the cap; the cold path's conductor gets this value. NO_END (0): no
        # end, where the cloud has no cap (decision D20): its row's expires_at is null
        cap = max_lifetime_s()
        timeout_s = sreq.timeout_s if sreq.timeout_s is not None else \
            (min(CONF.conductor.default_timeout_s, cap) if cap is not None else CONF.conductor.default_timeout_s)
        default_net = CONF.neutron.sandbox_network_id or None
        # [api] warm_network_attach: a create on a network of the owner's takes a warm VM too, which its agent moves
        # onto a port of that network at the claim (docs/warm-networks.md, section 5)
        attach = bool(CONF.api.warm_network_attach and sreq.network_id and sreq.network_id != default_net)
        # a warm VM of this size was built for this range (the conductor's warm plan); its claim's answer says which
        # it has
        decision: dict[str, Any] = {"size": size.__dict__, "path": "warm", "elastic": el_create}
        if attach:
            # the network request as a cold create's decision keeps it (forks read it), checked as the caller above
            decision.update({"network_attach": True, **({"network": net_request} if net_request else {})})
        owner = {"project_id": ctx.project_id, "user_id": ctx.user_id, "name": body.get("name"),
                 "timeout_s": timeout_s, "expires_at": _ends(timeout_s),
                 "metadata": sreq.metadata, "decision": decision}
        # [seam] warm_on_networks (docs/warm-networks.md section 11): a warm VM already on this network of the caller's
        # project, with the groups this create names, is tried first: no move and no port. Not for the owner's own port,
        # volumes or a snapshot. Its claim tells the agent what it asked for, and the agent checks it (_hand_over)
        preplug: Optional[dict[str, Any]] = None
        if CONF.seam.warm_on_networks and sreq.network_id and sreq.network_id != default_net and snap is None \
                and not vol_request and not (net_request or {}).get("port"):
            preplug = {"network_id": sreq.network_id, "groups": (net_request or {}).get("security_groups")}
        t_checks = time.perf_counter()
        sb = None
        # with volumes, the cold path: a VM restored from the current snapshot, with its volume slots
        # why a create took the cold path, in its timings (with "path"): a pool miss, a failed claim or a request
        # no warm VM can serve; a create on a network of the owner's with [api] warm_network_attach tries the warm
        # path too (docs/warm-networks.md)
        cold_reason = ("snapshot" if snap is not None else "volumes" if vol_request else
                       "network" if sreq.network_id and sreq.network_id != default_net and not attach else
                       "no_warm_vm")
        preplugged = False
        if preplug is not None:
            # only on hosts whose agents report warm_on_networks (they check the claim); none when the hosts cannot be
            # read
            pp_hosts = hoststate.preplug_hosts(ctx)
            if pp_hosts:
                pp_decision = {"size": size.__dict__, "path": "warm", "elastic": el_create, "preplugged": True,
                               **({"network": net_request} if net_request else {})}
                sb = db.sandbox_claim_warm(ctx, template["id"], size.vcpus, size.memory_mb,
                                           {**owner, "decision": pp_decision}, hosts=pp_hosts, preplugged=preplug,
                                           usage_check=qcheck)
                preplugged = sb is not None
        if sb is None and cold_reason == "no_warm_vm":
            # only on hosts that count as up and are not disabled: a host that stopped reporting kept its warm VMs
            # claimable, and a disabled one until the warm planning trimmed them. None: the hosts could not be read
            # (no filter); none left: no warm claim. A move only on hosts whose agent reports it can (never None)
            claimable = hoststate.attach_hosts(ctx) if attach else hoststate.up_hosts(ctx)
            if claimable != []:
                sb = db.sandbox_claim_warm(ctx, template["id"], size.vcpus, size.memory_mb, owner,
                                           hosts=claimable or None,
                                           usage_check=qcheck if qcheck is not None and not qcheck.ran else None)
            else:
                # no host up, or (a move) none whose agent reports network_attach
                cold_reason = "no_attach_host" if attach else "no_host_up"
        t_apart = 0.0
        if qcheck is not None:
            if not qcheck.ran:
                # no warm claim was tried (a snapshot, volumes, a network of the owner's without a move, no host up):
                # the project's usage counted on its own, before the conductor builds anything
                t_apart = time.perf_counter()
                qcheck.run_apart()
                t_apart = time.perf_counter() - t_apart
            room = qcheck.room
        t_claim_db = time.perf_counter()
        grown = False
        direct: Optional[dict[str, str]] = None     # the direct command endpoint (docs/direct.md), for the answer only
        timings: dict[str, Any] = {"checks_ms": round((t_checks - t0 + t_apart) * 1000, 2),
                                   "checks_detail_ms": {"policy": round((t_policy - t0) * 1000, 2),
                                                        "template": round((t_template - t_policy) * 1000, 2),
                                                        "seam": round((t_seam - t_template) * 1000, 2),
                                                        "quota": round((t_quota - t_seam + t_apart) * 1000, 2)},
                                   "warm_db_claim_ms": round((t_claim_db - t_checks - t_apart) * 1000, 2)}
        if qcheck is not None and qcheck.ran and not t_apart:
            # the usage count is in warm_db_claim_ms, inside the claim's transaction; "quota" is the limits' lookup
            timings["quota_in_claim"] = True
        if preplug is not None:
            # looked for; true below only once such a VM's claim answered (one given back or whose claim failed
            # served nothing)
            timings["preplugged"] = False
        if sb is not None and (size.disk_gb or 0) > (sb.get("disk_gb") or 0):
            # More disk than the warm VM has: Placement books it before the agent grows the disk. If it does not fit
            # on that host, the VM goes back to the warm set and the cold path looks at every host.
            try:
                sb = self.conductor.grow_disk_allocation(ctx, sb["id"], size.disk_gb)
                grown = True
            except exception.NoValidHost as e:
                LOG.info("warm VM %s: %s; taking the cold path", sb["id"], e)
                db.sandbox_unclaim(ctx, sb["id"])
                sb = None
                cold_reason = "disk_does_not_fit"
            except Exception:
                db.sandbox_unclaim(ctx, sb["id"])
                raise
            timings["disk_allocation_ms"] = round((time.perf_counter() - t_claim_db) * 1000, 2)
        failed_delete: Any = None      # the failed warm VM's delete, when a cold create may wait for its room
        failed_id: Optional[str] = None
        moved: Optional[dict[str, Any]] = None     # the port a move gave the VM (attach_network's answer)
        claim_net: Optional[dict[str, Any]] = None
        t_claim0 = t_claim_db

        def drop_failed(e: Exception, what: str) -> None:
            """A warm VM whose move or claim failed: error, then the conductor's delete off the create's path,
            whatever ended it: an agent that is gone or not answering would hold the delete too, and a synchronous
            delete waited up to 120 s (the conductor's delete timeout) before the cold build. A failing delete does
            not end the create: the reconciler removes the row then."""
            nonlocal failed_delete, failed_id
            if isinstance(e, (exception.AgentUnavailable, messaging.MessagingTimeout)):
                # its host stopped reporting, or the call outlived its bound: no traceback
                LOG.warning("%s of warm VM %s failed: %s; deleting it and taking the cold path", what, sb["id"], e)
            else:
                LOG.exception("%s of warm VM %s failed; deleting it and taking the cold path", what, sb["id"])
            db.sandbox_update(ctx, sb["id"], {"status": "error"})
            pending = self._after_answer(self.conductor.delete_sandbox, ctx, sb["id"], now=True)
            if not isinstance(e, (exception.AgentUnavailable, messaging.MessagingTimeout)):
                # its agent answers: on a full host the cold path may need the room this VM held (second review), so
                # a cold create that finds no host waits for this delete and tries once more
                failed_delete = pending if pending is not None else True
                failed_id = sb["id"]

        if sb is not None and attach and not preplugged:
            # The move first, a call of its own (docs/warm-networks.md, section 5a): Neutron's port create and OVN's
            # install under [api] warm_network_attach_timeout_s, never under the claim's warm_claim_timeout_s, which a
            # slow move would pass while its agent went on and handed the guest over (with the owner's env) to a
            # sandbox the API had deleted
            t_attach = time.perf_counter()
            try:
                moved = self.agent.attach_network(ctx, sb["host"], sb["id"], network={
                    "network_id": sreq.network_id, "project_id": ctx.project_id, "request": net_request})
                if not (moved or {}).get("port_id"):
                    raise exception.SandreduException(f"the agent's move of warm VM {sb['id']} did not say which "
                                                      "port it moved onto")
            except Exception as e:
                timings["network_attach_ms"] = round((time.perf_counter() - t_attach) * 1000, 2)
                refused = _attach_refused(e)
                cold_reason = "network_attach_refused" if refused else "network_attach_failed"
                moved = None
                if refused and not grown:
                    # nothing on its host was changed (the port Neutron refused or failed, or its interface, is gone
                    # again, and nothing of the owner's names the VM): back to the warm set, as when a larger disk
                    # does not fit
                    LOG.info("warm VM %s could not be moved onto network %s: %s; giving it back and taking the cold "
                             "path", sb["id"], sreq.network_id, e)
                    db.sandbox_unclaim(ctx, sb["id"])
                    sb = None
                else:
                    # a refused move whose claim grew the disk booking too (deleted, so that no warm VM waits with a
                    # larger disk booked than its template's), or one with no answer in time (deleted: its cleanup
                    # frees both ports, after the move if its agent is still at it)
                    timings["network_attach_failed"] = {"ms": timings["network_attach_ms"],
                                                        "error": type(e).__name__.removesuffix("_Remote")}
                    drop_failed(e, f"the move onto network {sreq.network_id}")
                    if not refused and (net_request or {}).get("port"):
                        # The owner's own port may still be bound to that VM, whose cleanup releases it off the
                        # delete's path (or after a move still running): a cold create binding it now could have it
                        # released under the new sandbox. Answered as it failed; a create once the VM is gone binds
                        # it (docs/warm-networks.md, section 5)
                        answer = _for_port_create(e)
                        if answer is e:
                            raise
                        raise answer from e
                    sb = None
            else:
                timings["network_attach_ms"] = round((time.perf_counter() - t_attach) * 1000, 2)
                timings["network"] = moved.get("timings")
                # for the owner process: the deny list's exception follows the port's subnet, and a different MTU is
                # written into the guest
                claim_net = {"network_id": moved.get("network_id"), "cidr": moved.get("cidr"),
                             **({"mtu": moved.get("mtu")} if moved.get("mtu_changed") else {})}
                t_claim0 = time.perf_counter()
        if sb is not None:
            try:
                try:
                    want_direct = (_direct_wanted(ctx, sb["host"], sreq.network_id, net_request, ops=direct_ops)
                                   if body.get("direct") is True else None)
                except Exception:  # noqa: BLE001 - no endpoint is the safe answer; the claim and the create go on
                    LOG.debug("sandbox %s: no direct endpoint asked (%s)", sb["id"], "check failed", exc_info=True)
                    want_direct = None
                # the first command inside the claim (common/firstexec.py): only where nothing that follows the claim
                # can come before it or undo the sandbox (secrets are set after the claim; a quota recheck may delete
                # the sandbox), and only to an agent that reports claim_exec. Else it runs once, before the answer
                first_in_claim = (first is not None and not secrets and not quota.will_recheck(room) and
                                  bool(((hoststate.get(ctx, sb["host"]) or {}).get("capacity") or {})
                                       .get("claim_exec")))
                # ⛔ a first command inside the claim holds this worker thread as an exec does, so it takes the
                # project's exec slot as one does (security review of 4 Dec 2026, finding F1: without it one
                # project's creates with long commands could hold every thread of the process). Only a slot free now:
                # with none, the command runs apart after the claim, through _exec_slot like any exec (it waits, then
                # answers busy), and the create itself never fails for it
                slot = first_in_claim and self._take_exec_slot_now(ctx.project_id)
                first_in_claim = bool(slot)
                try:
                    r = self.agent.claim(ctx, sb["host"], sb["id"], owner={"project_id": ctx.project_id,
                                                                            "user_id": ctx.user_id},
                                         env=body.get("env"), request_id=ctx.request_id,
                                         rules=(sreq.metadata or {}).get("rules"),
                                         idle_pause_s=idle_pause_s, disk_gb=size.disk_gb,
                                         **({"net": claim_net} if claim_net else {}),
                                         **({"preplugged": preplug} if preplugged else {}),
                                         **({"net_rate_mbit": rate} if rate is not None else {}),
                                         **({"direct": want_direct} if want_direct else {}),
                                         **({"first_exec": first} if first_in_claim else {}))
                finally:
                    if slot:
                        self._give_exec_slot(ctx.project_id)
                if rate is not None and (r or {}).get("net_rate_mbit") != rate:
                    # the agent checks the owner process's answer; this checks the agent's (docs/net-rate.md)
                    raise exception.SandreduException(f"the claim of warm VM {sb['id']} did not report its bandwidth "
                                                      f"cap of {rate} Mbit/s")
            except Exception as e:
                # the claim's time and what ended it, in the answer's timings: a create that went cold after a failed
                # claim is told apart from a pool miss
                timings["warm_claim_failed"] = {"ms": round((time.perf_counter() - t_claim0) * 1000, 2),
                                                "error": type(e).__name__.removesuffix("_Remote")}
                cold_reason = "warm_claim_failed"
                if first_in_claim:
                    # it may have run in that VM before the claim failed: never run a second time elsewhere
                    first_result = firstexec.OUTCOME_UNKNOWN
                drop_failed(e, "claim")
                if moved is not None and (net_request or {}).get("port"):
                    # the owner's own port is bound to that VM now: as for a failed move above
                    answer = _for_port_create(e)
                    if answer is e:
                        raise
                    raise answer from e
                sb = None
            else:
                t_agent = time.perf_counter()
                timings["agent_claim_ms"] = round((t_agent - t_claim0) * 1000, 2)
                timings["shim"] = r.get("timings")
                direct = _direct_view(r.get("direct"), want_direct) if want_direct else None
                values: dict[str, Any] = {"status": "running", "timings": timings}
                if "elastic" in r and r["elastic"] != el_create:
                    # its VM was built for another range (one built before set-elastic changed the template's, not
                    # replaced yet, or on a host that cannot hold one): the range it has is the sandbox's
                    values["decision"] = {**(sb.get("decision") or {}), "elastic": r["elastic"]}
                if rate is not None:
                    # the cap its VM has now, as its owner process answered (docs/net-rate.md): reads show it, forks
                    # keep it
                    values["decision"] = {**(values.get("decision") or sb.get("decision") or {}),
                                          "net_rate_mbit": rate}
                if moved is not None:
                    # the owner's port and address now, as a cold create's row has them (floating IPs use them)
                    values.update({"network_id": moved.get("network_id"), "port_id": moved.get("port_id"),
                                   "ip_address": moved.get("ip_address")})
                if first_in_claim:
                    # the first command ran right after the hand-over: its result or its error, in the claim's answer
                    first_result = r.get("exec") if isinstance(r.get("exec"), dict) else \
                        {"error": {"code": "internal", "message": "the first command's result did not come back"}}
                timings["path"] = "warm"
                if preplugged:
                    timings["preplugged"] = True
                if secrets or moved is not None:
                    # before the answer, as before decision P40 (c): secrets are set below and add to the row's
                    # decision (a write after them would drop them), and a moved VM's new port and address are in this
                    # write (a write that never landed could not be made again from what its agent reports)
                    db.sandbox_set_running(ctx, sb["id"], values)
                    t_db = time.perf_counter()
                    # The conductor's post_claim (allocation to the owner, notification, seam) is a cast: nothing the
                    # caller waits for. Publishing it took 4.9 ms of the 26 ms create (measured, 30 runs at 06:23), so
                    # it is sent right after the answer; if this process dies first, the conductor's reconcile does it.
                    self._after_answer(self.conductor.post_claim, ctx, sb["id"])
                    timings["db_running_ms"] = round((t_db - t_agent) * 1000, 2)
                else:
                    # decision P40 (c) (3 Dec 2026): the running write and the
                    # post_claim beside the answer, not before it (about 4 ms of a warm create). The row says claiming
                    # for those milliseconds: a call for the sandbox meanwhile waits for it (_where_is), and a write
                    # that never lands is the conductor's reconcile's (it asks the agent, then marks it running)
                    values = {**values, "timings": copy.deepcopy(timings)}
                    self._after_answer(self._finish_warm_create, ctx, sb["id"], values, pool=self._running_bg)
                    timings["running_after_answer"] = True
                sb = {**sb, **values}     # the row as written, or as it is being written, not re-read
        if sb is None:
            request = {"template_id": template["id"], "project_id": ctx.project_id, "user_id": ctx.user_id,
                       "name": body.get("name"), "vcpus": body.get("vcpus"), "memory_mb": body.get("memory_mb"),
                       "disk_gb": body.get("disk_gb"), "network_id": sreq.network_id, "timeout_s": timeout_s,
                       "metadata": sreq.metadata, "signals": sreq.signals, "env": body.get("env"),
                       "size": size.__dict__, "network": net_request, "volumes": vol_request,
                       # the conductor stops the build when this API process stops waiting (2 s for the answer)
                       "deadline_unix": time.time() + CONF.api.create_timeout - 2,
                       # its bandwidth cap (docs/net-rate.md): an older conductor would not pass it on, so the row it
                       # answers is checked below. From a snapshot also None: only then is the snapshot's cap removed
                       # (a row without the key keeps it)
                       **({"net_rate_mbit": rate} if rate is not None or snap is not None else {}),
                       # a sandbox made from a snapshot starts on the snapshot's host, from its files (decision D14)
                       **({"snapshot_id": snap["id"], "snapshot_host": snap["host"]} if snap is not None else {})}
            timings["cold_reason"] = cold_reason
            try:
                sb = self.conductor.create_sandbox(ctx, request, timeout=CONF.api.create_timeout)
            except exception.NoValidHost:
                if failed_delete is None:
                    raise
                # the failed warm VM's room, freed by its delete (the synchronous delete gave it before the cold
                # build): once that delete is done, one more try within the create's deadline
                left = request["deadline_unix"] - time.time()
                if isinstance(failed_delete, concurrent.futures.Future):    # not one already run
                    if failed_delete.cancel():
                        # still queued: the background's 2 workers are shared with every post_claim and with the
                        # deletes of timed out claims, which wait on their agent; waited for there, it started after
                        # the deadline (review of 24633c6). Run here, as the synchronous delete did.
                        try:
                            self.conductor.delete_sandbox(ctx, failed_id)
                        except Exception:  # noqa: BLE001
                            LOG.warning("deleting the failed warm VM %s failed; the reconciler removes it",
                                        failed_id, exc_info=True)
                    else:
                        concurrent.futures.wait([failed_delete], timeout=max(0.0, left))
                        if not failed_delete.done():
                            raise
                    left = request["deadline_unix"] - time.time()
                if left < 1:
                    raise
                LOG.info("no host for a cold create after a failed warm claim; trying again after its delete")
                timings["cold_retried_after_delete"] = True
                sb = self.conductor.create_sandbox(ctx, request, timeout=int(left) + 2)
            timings["path"] = "cold"
            timings["conductor"] = sb.get("timings")
            if rate is not None and (sb.get("decision") or {}).get("net_rate_mbit") != rate:
                # a conductor from before caps built it without the cap (its agent was never asked): never answered as
                # capped. Deleted, and the create fails
                LOG.warning("sandbox %s: built without its bandwidth cap of %s Mbit/s (a conductor older than "
                            "net_rate_mbit); deleting it", sb["id"], rate)
                try:
                    self.conductor.delete_sandbox(ctx, sb["id"])
                except Exception:  # noqa: BLE001 - the reconciler removes it
                    LOG.warning("deleting sandbox %s, built without its cap, failed", sb["id"], exc_info=True)
                raise exception.SandreduException("the sandbox could not be built with its bandwidth cap "
                                                  "(net_rate_mbit): the service is being upgraded; retry later")
            if timeout_s == NO_END and sb.get("expires_at") is not None:
                # a conductor from before D20 read timeout_s 0 as "the default" and gave the row an end: taken away
                # here, under the row's own status, before anyone is told it has one
                LOG.info("sandbox %s: no end was asked and the conductor gave it one (a conductor older than D20); "
                         "removing it", sb["id"])
                sb = db.sandbox_update(ctx, sb["id"], {"expires_at": None, "timeout_s": NO_END},
                                       expected_status=list(db.LIVE_STATUSES))
        t_recheck = time.perf_counter()
        try:
            quota.recheck(ctx, ctx.project_id, headroom=room)
            timings["quota_recheck_ms"] = round((time.perf_counter() - t_recheck) * 1000, 2)
        except exception.QuotaExceeded:
            # a concurrent create took the room this one counted on: undo ours, answer as the check would have
            LOG.info("sandbox %s: over quota after a concurrent create; deleting it", sb["id"])
            self.conductor.delete_sandbox(ctx, sb["id"])
            raise
        if secrets:
            # secrets bound to hosts (docs/secrets.md), set before the answer: no command of the caller's runs first.
            # A sandbox they cannot be set in is deleted, and the create answers why
            t_sec = time.perf_counter()
            try:
                r = self.agent.action(ctx, sb["host"], sb["id"], "secrets", secrets=secrets,
                                      request_id=ctx.request_id)
            except Exception as e:
                LOG.info("sandbox %s: its secrets could not be set (%s); deleting it", sb["id"], type(e).__name__)
                try:
                    self.conductor.delete_sandbox(ctx, sb["id"])
                except Exception:  # noqa: BLE001
                    LOG.warning("deleting sandbox %s after its secrets failed did not work; the reconciler removes it",
                                sb["id"], exc_info=True)
                raise self._secrets_failed(e) from e
            decision = {**(db.sandbox_get(ctx, sb["id"]).get("decision") or {}), "secrets": r.get("secrets") or []}
            db.sandbox_update(ctx, sb["id"], {"decision": decision}, return_row=False)
            sb = {**sb, "decision": decision}
            timings["secrets_ms"] = round((time.perf_counter() - t_sec) * 1000, 2)
        if first is not None and first_result is None:
            # not run inside a claim: once now, after everything that could come before it or undo the sandbox
            t_first = time.perf_counter()
            first_result = self._first_exec_apart(ctx, sb, first)
            timings["first_exec_ms"] = round((time.perf_counter() - t_first) * 1000, 2)
        timings["api_total_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        timings["api_phases"] = reqtimer.snapshot()
        self._where[sb["id"]] = (sb["host"], sb["project_id"])
        view = sandbox_view(sb, timings, ctx)
        if direct and _may(ctx, "sandredu:sandbox:exec", sb["project_id"]):
            # the sandbox's direct command endpoint and its token (docs/direct.md): in this answer only, to a caller that
            # may run commands; never stored, never logged, never in a later read
            view["direct"] = direct
        out: dict[str, Any] = {"sandbox": view}
        if first is not None:
            out["exec"] = first_result if firstexec.is_error(first_result) else _exec_result(first_result or {})
        return _json(201, out)

    def _first_exec_apart(self, ctx, sb: dict[str, Any], first: dict[str, Any]) -> dict[str, Any]:
        """A create's first command run through the agent's exec, as POST /v1/sandboxes/{id}/exec runs one (its
        project's exec slot here, the sandbox's on the agent): for a create whose claim did not carry it. Its result,
        or its error (common/firstexec.py); never raises, the sandbox being made."""
        try:
            with self._exec_slot(ctx.project_id):
                return self.agent.exec(ctx, sb["host"], sb["id"], argv=first["argv"], env=first["env"],
                                       cwd=first["cwd"], stdin_b64=first["stdin_b64"],
                                       timeout_ms=first["timeout_ms"], request_id=ctx.request_id)
        except Exception as e:  # noqa: BLE001
            LOG.info("sandbox %s: its first command did not run (%s)", sb["id"], type(e).__name__)
            return firstexec.error(e)

    def _finish_warm_create(self, ctx, sid: str, values: dict[str, Any]) -> None:
        """A warm create's running write, then the conductor's post_claim, beside its answer (decision P40 (c)). A row
        no longer claiming (deleted meanwhile) is left as it is. A write that fails otherwise leaves it claiming: the
        conductor's reconcile asks the sandbox's agent whether its owner holds the VM, then marks it running (or
        deletes it when nobody does)."""
        try:
            db.sandbox_set_running(ctx, sid, values)
        except exception.Conflict:
            LOG.info("sandbox %s: no longer claiming at its running write; left as it is", sid)
            return
        # the cast on the shared after-answer pool, after the write: a cast that blocks (the message bus away) never
        # holds a running-write thread
        self._after_answer(self.conductor.post_claim, ctx, sid)

    @staticmethod
    def _secrets_body(value: Any, env: Optional[dict[str, str]]) -> list[dict[str, Any]]:
        """`secrets` of a create or of the action: checked as the owner process checks them (docs/secrets.md), their
        names apart from the env's. Errors never name a value."""
        from sandredu.shim import secrets as sec

        try:
            clean = sec.validate(value)
        except sec.SecretError as e:
            raise exception.Invalid(reason=f"secrets: {e}")
        clash = [x["name"] for x in clean if x["name"] in (env or {})]
        if clash:
            raise exception.Invalid(reason=f"secrets: {clash[0]} is also in env; a secret's name is its own env "
                                           "variable")
        return clean

    @staticmethod
    def _secrets_failed(e: Exception) -> Exception:
        code = _shim_code(e)
        if code == "no_egress_proxy":
            return exception.Conflict(reason="secrets need the sandbox's egress proxy, and this sandbox's connections "
                                             "pass none (no network, or its host runs without one)",
                                      error_code="no_egress_proxy")
        name, message = faults.remote_parts(e)
        if "unknown op 'secrets'" in f"{message} {e}" or (name == "ValueError" and
                                                         message.strip().split("\n")[0] == "secrets"):
            return exception.Conflict(reason="the sandbox's host cannot set secrets yet", error_code="unsupported")
        return exception.Conflict(reason="the sandbox's secrets could not be set", error_code="secrets_failed")

    @contextlib.contextmanager
    def _exec_slot(self, project_id: str):
        """An exec holds this worker thread until it ends (timeout_ms up to max_exec_timeout_ms): one project's long
        commands could hold every thread of the process (security review, finding 6). At most
        [api] max_execs_per_project at once per project in this process. One more waits up to
        [api] exec_slot_wait_ms for a slot, so a burst of short commands queues for a moment instead of failing
        (10 creates and execs at once from one project got 429 on 2026-11-07, RUNLOG 11:50); then 429. A waiter
        holds a thread too, so at most half the cap waits per project: one project's long commands and waiters
        together still leave threads to the others (found by review, 2026-11-07)."""
        limit = CONF.api.max_execs_per_project
        deadline = time.monotonic() + CONF.api.exec_slot_wait_ms / 1000

        def too_many():
            return exception.TooManyRequests(
                reason=f"{self._execs.get(project_id, 0)} execs of this project are running in this API process "
                       f"([api] max_execs_per_project = {limit}); retry when one ends")

        with self._execs_freed:
            if limit and self._execs.get(project_id, 0) >= limit:
                if self._exec_waiters.get(project_id, 0) >= max(1, limit // 2):
                    raise too_many()
                self._exec_waiters[project_id] = self._exec_waiters.get(project_id, 0) + 1
                try:
                    waited_from = time.perf_counter()
                    try:
                        while self._execs.get(project_id, 0) >= limit:
                            left = deadline - time.monotonic()
                            if left <= 0:
                                raise too_many()
                            self._execs_freed.wait(left)
                    finally:
                        reqtimer.add("slot", time.perf_counter() - waited_from, count=1)
                finally:
                    n = self._exec_waiters.get(project_id, 1) - 1
                    if n > 0:
                        self._exec_waiters[project_id] = n
                    else:
                        self._exec_waiters.pop(project_id, None)
            self._execs[project_id] = self._execs.get(project_id, 0) + 1
        try:
            yield
        finally:
            self._give_exec_slot(project_id)

    def _take_exec_slot_now(self, project_id: str) -> bool:
        """One of the project's exec slots in this process if one is free now, without waiting (a create's first
        command inside its claim). The caller gives it back with _give_exec_slot. False when every slot is taken."""
        limit = CONF.api.max_execs_per_project
        with self._execs_freed:
            if limit and self._execs.get(project_id, 0) >= limit:
                return False
            self._execs[project_id] = self._execs.get(project_id, 0) + 1
            return True

    def _give_exec_slot(self, project_id: str) -> None:
        with self._execs_freed:
            left = self._execs.get(project_id, 1) - 1
            if left > 0:
                self._execs[project_id] = left
            else:
                self._execs.pop(project_id, None)
            self._execs_freed.notify_all()

    def _after_answer(self, fn, *args, pool: Optional[concurrent.futures.ThreadPoolExecutor] = None,
                      now: bool = False) -> Optional[concurrent.futures.Future]:
        """`fn(*args)` on `pool` (the after-answer pool by default), submitted once this request's answer is written
        (common/later.py: no thread of the pool woken while the request runs or its body is written), or at once with
        `now` (the request may wait for it: the returned Future) and outside a request. None when kept for later."""
        def run():
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                LOG.exception("%s after the answer failed", getattr(fn, "__name__", fn))

        def submit() -> concurrent.futures.Future:
            f = (pool or self._bg).submit(run)
            self._bg_pending.add(f)
            f.add_done_callback(self._bg_pending.discard)
            return f

        if now or not later.active():
            return submit()
        later.soon(submit)
        return None

    def drain(self, timeout: float = 10.0) -> None:
        """Wait for work started after answers (tests, shutdown)."""
        concurrent.futures.wait(list(self._bg_pending), timeout=timeout)

    def sandbox_list(self, req, ctx):
        all_projects = req.params.get("all_projects") in ("1", "true", "True")
        if all_projects:
            policy.authorize(ctx, "sandredu:sandbox:list:all_projects")
        else:
            policy.authorize(ctx, "sandredu:sandbox:list")
        rows = db.sandbox_list(ctx, project_id=None if all_projects else ctx.project_id)
        rows = [r for r in rows if r.get("project_id")]   # warm VMs being built belong to no project yet
        rows, links = self._list_filters(req, ctx, rows)
        admin = policy.is_admin(ctx)                     # once, not for each sandbox
        out: dict[str, Any] = {"sandboxes": [sandbox_view(s, ctx=ctx, admin=admin) for s in rows]}
        if links:
            out["sandboxes_links"] = links
        return _json(200, out)

    def _check_volume_slots(self, ctx, template: dict[str, Any], n: int) -> None:
        """At most as many volumes as some host running the template's engine has slots for (they report it): what
        this cloud allows. The conductor places the sandbox only on a host with enough slots."""
        engine = template.get("engine", "firecracker")
        slots = max([hoststate.volume_slots(h, engine) for h in db.host_list(ctx)
                     if engine in (h.get("engines") or [])] or [0])
        if n > slots:
            raise exception.Invalid(reason=f"a sandbox of engine {engine} can have {slots} volume(s) on this cloud"
                                           + (" ([firecracker] volume_slots is 0: volumes are off, or the engine "
                                              "cannot attach volumes yet)" if not slots else ""))

    def _list_filters(self, req, ctx, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict]]:
        """Filters as OpenStack lists take them: `status` (repeatable), `name`, `template` (name or id),
        `metadata=KEY=VALUE` or `metadata=KEY` (repeatable, all must hold), then `limit` and `marker` (the last id of
        the previous page) over the rows oldest first. A full page links to the next one (`sandboxes_links`)."""
        statuses = {v for s in req.params.getall("status") for v in s.split(",") if v}
        if statuses:
            rows = [r for r in rows if r.get("status") in statuses]
        if req.params.get("name"):
            rows = [r for r in rows if r.get("name") == req.params["name"]]
        if req.params.get("template"):
            try:
                tid = self._template(ctx, req.params["template"])["id"]
            except exception.NotFound:
                return [], []
            rows = [r for r in rows if r.get("template_id") == tid]
        for m in req.params.getall("metadata"):
            key, eq, value = m.partition("=")
            if not key:
                raise exception.Invalid(reason="metadata filters are KEY=VALUE or KEY")
            rows = [r for r in rows if key in (r.get("metadata") or {})
                    and (not eq or str((r.get("metadata") or {})[key]) == value)]
        marker = req.params.get("marker")
        if marker:
            ids = [r["id"] for r in rows]
            if marker not in ids:
                raise exception.Invalid(reason=f"marker {marker} is not a sandbox of this list")
            rows = rows[ids.index(marker) + 1:]
        limit = _int(req.params.get("limit"), "limit", 1, 1000)
        links: list[dict] = []
        if limit is not None and len(rows) > limit:
            rows = rows[:limit]
            q = [(k, v) for k, v in req.params.items() if k != "marker"] + [("marker", rows[-1]["id"])]
            links = [{"rel": "next", "href": f"{req.path_url}?{urllib.parse.urlencode(q)}"}]
        return rows, links

    def sandbox_show(self, req, ctx, sid):
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:get")
        out = sandbox_view(sb, ctx=ctx)
        out["traffic"] = self._net_bytes(ctx, sb)
        return _json(200, {"sandbox": out})

    TRAFFIC_STATUSES = ("running", "paused", "suspended")

    def _net_bytes(self, ctx, sb: dict[str, Any]) -> Optional[dict[str, int]]:
        """`traffic` of a sandbox's read (docs/net-rate.md, "A live byte count"): the bytes through its NIC from the
        guest's side, `sent_bytes` and `received_bytes`, read now from its owner process (its tap0's counters). Null for
        a sandbox not running, paused or suspended, and when its host does not answer in a few seconds (an agent or
        owner process from before this release, a host down): the read itself never fails for it."""
        if sb.get("status") not in self.TRAFFIC_STATUSES or not sb.get("host"):
            return None
        try:
            got = (self.agent.action(ctx, sb["host"], sb["id"], "net_bytes") or {}).get("traffic")
        except Exception as e:  # noqa: BLE001 - see above
            LOG.debug("sandbox %s: no byte count from its host: %s", sb["id"], type(e).__name__)
            return None
        if not isinstance(got, dict):
            return None
        out = {k: got.get(k) for k in ("sent_bytes", "received_bytes")}
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in out.values()):
            return None
        return out

    def sandbox_delete(self, req, ctx, sid):
        self._sandbox(ctx, sid, "sandredu:sandbox:delete")
        self._where.pop(sid, None)
        self.conductor.delete_sandbox(ctx, sid)
        return webob.Response(status=204)

    def sandbox_exec(self, req, ctx, sid):
        t0 = time.perf_counter()
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:exec")
        body = self._body(req)
        if body.get("argv") is not None:
            if not isinstance(body["argv"], list) or not body["argv"]:
                raise exception.Invalid(reason="'argv' must be a non-empty list of strings")
            argv = [str(a) for a in body["argv"]]
        elif body.get("command"):
            argv = ["/bin/sh", "-c", str(body["command"])]
        else:
            raise exception.Invalid(reason="'argv' (list) or 'command' (string) is required")
        stdin = body.get("stdin")
        if stdin is not None and not isinstance(stdin, str):
            raise exception.Invalid(reason="stdin must be a string")
        if body.get("cwd") is not None and not isinstance(body.get("cwd"), str):
            raise exception.Invalid(reason="cwd must be a string")
        _env(body.get("env"))
        wait = body.get("wait", True)
        if not isinstance(wait, bool):
            raise exception.Invalid(reason="wait must be true or false")
        if not wait:
            # a background command (P17): 202 at once; without timeout_ms it runs until it ends or is killed
            timeout_ms = _int(body.get("timeout_ms"), "timeout_ms", 1, CONF.api.max_exec_timeout_ms)
            with self._exec_slot(ctx.project_id):
                r = self._waking(ctx, sid, host, "exec", lambda: self.agent.exec_start(
                    ctx, host, sid, argv=argv, env=body.get("env"), cwd=body.get("cwd"),
                    stdin_b64=(base64.b64encode(stdin.encode()).decode() if isinstance(stdin, str) else None),
                    timeout_ms=timeout_ms, request_id=ctx.request_id))
            return _json(202, {"exec": _exec_view(r)})
        timeout_ms = (_int(body.get("timeout_ms"), "timeout_ms", 1, CONF.api.max_exec_timeout_ms)
                      or CONF.api.default_exec_timeout_ms)
        with self._exec_slot(ctx.project_id):
            # a suspended sandbox wakes for it (decision D14, item 4)
            r = self._waking(ctx, sid, host, "exec", lambda: self.agent.exec(
                ctx, host, sid, argv=argv, env=body.get("env"), cwd=body.get("cwd"),
                stdin_b64=base64.b64encode(stdin.encode()).decode() if isinstance(stdin, str) else None,
                timeout_ms=timeout_ms, request_id=ctx.request_id))
        return _json(200, {**_exec_result(r),
                           "timings": {"api_total_ms": round((time.perf_counter() - t0) * 1000, 2),
                                       "shim_round_trip_ms": r.get("host_round_trip_ms"),
                                       "api_phases": reqtimer.snapshot()}})

    def exec_list(self, req, ctx, sid):
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:exec")
        return _json(200, {"execs": [_exec_view(x) for x in self.agent.exec_list(ctx, host, sid)["execs"]]})

    def exec_show(self, req, ctx, sid, xid):
        """A background command and its output after `stdout_offset` and `stderr_offset` (bytes, from the
        command's first byte; give the `*_next` of the last answer). `wait_ms` (at most 20000) waits for output past
        them or the end: a client streams the output this way."""
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:exec")
        offsets = {k: _int(req.params.get(k), k, 0) or 0 for k in ("stdout_offset", "stderr_offset")}
        wait_ms = _int(req.params.get("wait_ms"), "wait_ms", 0, 20000) or 0
        call = lambda: self.agent.exec_get(ctx, host, sid, xid, wait_ms=wait_ms,  # noqa: E731
                                           max_bytes=CONF.api.max_output_bytes, **offsets)
        if wait_ms:
            with self._exec_slot(ctx.project_id):        # a long poll holds a worker as an exec does
                r = call()
        else:
            r = call()
        return _json(200, {"exec": _exec_view(r)})

    def exec_kill(self, req, ctx, sid, xid):
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:exec")
        signal = (req.params.get("signal") or "KILL").upper().removeprefix("SIG")
        from sandredu.shim.core import BG_SIGNALS

        if signal not in BG_SIGNALS:
            raise exception.Invalid(reason=f"signal must be one of {', '.join(BG_SIGNALS)}")
        return _json(202, {"exec": _exec_view(self.agent.exec_kill(ctx, host, sid, xid, signal=signal))})

    def file_get(self, req, ctx, sid):
        """A file, or with `Range: bytes=a-b` (or `a-`) a part of it (206 with Content-Range). One answer carries
        at most FILE_READ_BYTES: a plain GET of a longer file answers 413 instead of a body cut without notice
        (issue #12), and a client reads such a file in parts."""
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:files")
        path = req.params.get("path")
        if not path:
            raise exception.Invalid(reason="query parameter 'path' is required")
        rng = _byte_range(req.headers.get("Range"))
        start = rng[0] if rng else 0
        want = FILE_READ_BYTES if rng is None or rng[1] is None else min(rng[1] - start + 1, FILE_READ_BYTES)
        try:
            r = self._waking(ctx, sid, host, "read_file", lambda: self.agent.read_file(
                ctx, host, sid, path, max_bytes=want, offset=start or None))
        except Exception as e:  # noqa: BLE001
            if start and "unexpected keyword argument 'offset'" in str(e):
                # an agent from before ranged reads (a rolling upgrade): say so rather than answer 500
                raise exception.NotImplementedYet(reason="this sandbox's host cannot read a file in parts yet")
            raise
        data = base64.b64decode(r.get("data_b64", ""))
        more, size = r.get("more"), r.get("size")
        if start and r.get("offset") is None:
            # an owner process or guest agent from before ranged reads ignores the offset
            raise exception.NotImplementedYet(reason="this sandbox cannot read a file in parts; its template or host "
                                                     "predates ranged reads")
        if rng is None:
            if more or (more is None and len(data) >= FILE_READ_BYTES):
                total = f"{size} bytes" if size is not None else f"more than {FILE_READ_BYTES} bytes"
                raise webob.exc.HTTPRequestEntityTooLarge(
                    explanation=f"{path} is {total}; one answer carries at most {FILE_READ_BYTES} bytes: read it "
                                "in parts with a Range header (bytes=start-end)")
            resp = webob.Response(status=200, content_type="application/octet-stream")
            resp.body = data
        elif not data:
            resp = webob.Response(status=416, content_type="application/octet-stream")
            resp.headers["Content-Range"] = f"bytes */{size if size is not None else start}"
        else:
            end = start + len(data) - 1
            if more is False:
                total = str(end + 1)                     # the read reached the end of the file
            elif more:
                # the size from the guest's stat can be 0 or stale (/proc, a growing file): never below what follows
                total = str(size) if size is not None and size > end + 1 else "*"
            else:
                # an owner process or guest agent from before ranged reads does not say whether more follows: a
                # full part may not be the end, so the client asks again and gets 501 (found by review, 2026-11-07)
                total = "*" if len(data) >= want else str(end + 1)
            resp = webob.Response(status=206, content_type="application/octet-stream")
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            resp.body = data
        resp.headers["Accept-Ranges"] = "bytes"
        return resp

    def file_put(self, req, ctx, sid):
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:files")
        path = req.params.get("path")
        if not path:
            raise exception.Invalid(reason="query parameter 'path' is required")
        mode = req.params.get("mode")
        try:
            mode_i = int(mode, 8) if mode else None
        except ValueError:
            raise exception.Invalid(reason="mode must be octal, for example 0644")
        data = req.body
        if len(data) > MAX_FILE_BYTES:
            raise webob.exc.HTTPRequestEntityTooLarge(
                explanation=f"a file can be at most {MAX_FILE_BYTES} bytes ({len(data)} given)")
        r = self._waking(ctx, sid, host, "write_file", lambda: self.agent.write_file(
            ctx, host, sid, path, base64.b64encode(data).decode(), mode=mode_i))
        return _json(200, {"path": path, "bytes": r.get("bytes")})

    def file_patch(self, req, ctx, sid):
        """A part of a larger file, written at `offset` into an existing file in place (decision D27): it never
        creates or truncates the file and never leaves a hole. A file longer than MAX_FILE_BYTES goes in parts: the
        first with PUT (which creates or replaces it, with its mode), the others with PATCH at their offsets. A
        method of its own, not an `offset` on PUT: an API from before ignores a query parameter it does not know,
        so a PUT with an offset would have replaced the whole file with the part; it answers PATCH with 405.
        An offset past the end answers 416 with `Content-Range: bytes */<size>`, as a read past the end does."""
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:files")
        path = req.params.get("path")
        if not path:
            raise exception.Invalid(reason="query parameter 'path' is required")
        offset = _int(req.params.get("offset"), "offset", 0)
        if offset is None:
            raise exception.Invalid(reason="query parameter 'offset' is required: where the part goes, in bytes "
                                           "from the start of the file")
        data = req.body
        if len(data) > MAX_FILE_BYTES:
            raise webob.exc.HTTPRequestEntityTooLarge(
                explanation=f"a part can be at most {MAX_FILE_BYTES} bytes ({len(data)} given)")
        try:
            r = self._waking(ctx, sid, host, "write_file_part", lambda: self.agent.write_file_part(
                ctx, host, sid, path, base64.b64encode(data).decode(), offset))
        except Exception as e:  # noqa: BLE001
            code = _shim_code(e)
            if code == "past_end":
                detail = faults.remote_parts(e)[1].split("\n", 1)[0].strip()
                size = _PAST_END_SIZE.search(detail)
                resp = _error(416, "Range Not Satisfiable", detail, "past_end")
                if size:
                    resp.headers["Content-Range"] = f"bytes */{size.group(1)}"
                return resp
            if code == "unsupported":
                raise exception.NotImplementedYet(
                    reason="this sandbox cannot take a file in parts: its template's guest agent predates writes "
                           "at an offset; build the template again with a current guest agent") from e
            if code in (None, "internal") and _predates_parts(e):
                # an agent or owner process from before writes in parts (a rolling upgrade): it wrote nothing. Only
                # errors with no owner process code, or `internal` (an old owner process's "unknown op"): a guest
                # error that names the file in its text stays a guest error, whatever the file is called
                raise exception.NotImplementedYet(
                    reason="this sandbox's host cannot take a file in parts yet") from e
            raise
        return _json(200, {"path": path, "bytes": r.get("bytes"), "offset": offset, "size": r.get("size")})

    TERMINAL_ARGV_MAX = 256
    TERMINAL_CWD_MAX = 4096
    _TERM_RE = re.compile(r"[A-Za-z0-9._+-]{1,64}")

    def sandbox_terminal(self, req, ctx, sid):
        """A terminal of the sandbox (docs/terminal.md): a one-time token for sandredu-wsproxy, which carries the session
        to the agent on the sandbox's host. Authorised and scoped as every sandbox route (another project's sandbox is
        404, one that is not live 409); a suspended sandbox wakes first, as for a command."""
        host, project = self._where_is(ctx, sid, "sandredu:sandbox:terminal")
        body = self._body(req)
        cmd = body.get("command")
        if cmd is None:
            argv: list[str] = []
        elif isinstance(cmd, str):
            try:
                argv = shlex.split(cmd)
            except ValueError as e:
                raise exception.Invalid(reason=f"command: {e}")
        elif isinstance(cmd, list) and all(isinstance(a, str) for a in cmd):
            argv = list(cmd)
        else:
            raise exception.Invalid(reason="command must be a string or a list of strings")
        if len(argv) > self.TERMINAL_ARGV_MAX or any("\0" in a for a in argv):
            raise exception.Invalid(reason=f"command: at most {self.TERMINAL_ARGV_MAX} words, without NUL")
        cols = _int(body.get("cols"), "cols", 1, 1000) or 80
        rows = _int(body.get("rows"), "rows", 1, 1000) or 24
        env = _env(body.get("env")) or {}
        cwd = body.get("cwd")
        if cwd is not None and (not isinstance(cwd, str) or not cwd or len(cwd) > self.TERMINAL_CWD_MAX
                                or "\0" in cwd):
            raise exception.Invalid(reason="cwd must be a path")
        term = body.get("term")
        if term is not None and (not isinstance(term, str) or not self._TERM_RE.fullmatch(term)):
            raise exception.Invalid(reason="term must be a terminal type such as xterm-256color")
        idle = self._stream_idle(body)
        out = self._stream_token(ctx, sid, host, project, "terminal", idle,
                                 {"argv": argv, "env": env, "cwd": cwd, "cols": cols, "rows": rows, "term": term})
        return _json(201, {"terminal": out})

    def sandbox_ssh(self, req, ctx, sid):
        """SSH to the sandbox through the engine (docs/ssh.md): a one-time token for sandredu-wsproxy, whose websocket
        carries a TCP connection to the sandbox's own sshd (port 22). Its keys are set with PUT .../ssh_keys."""
        host, project = self._where_is(ctx, sid, "sandredu:sandbox:ssh")
        body = self._body(req)
        idle = self._stream_idle(body)
        out = self._stream_token(ctx, sid, host, project, "ssh", idle, {})
        return _json(201, {"ssh": out})

    @staticmethod
    def _stream_idle(body: dict[str, Any]) -> int:
        top = CONF.terminal.max_idle_timeout_s
        return _int(body.get("idle_timeout_s"), "idle_timeout_s", 60, top) or min(CONF.terminal.idle_timeout_s, top)

    def _stream_token(self, ctx, sid: str, host: str, project: str, kind: str, idle: int,
                      params: dict[str, Any]) -> dict[str, Any]:
        """A one-time token for a stream of `kind` (terminal, ssh) of a sandbox the caller was authorised for: the
        agent's stream request signed here with the host's key and sealed in it with the token key, so the proxy
        holds no key an agent accepts (security review of the terminals, finding 3)."""
        from sandredu.agent import datapath_client as dpc
        from sandredu.common import context as sctx
        from sandredu.common import wstoken
        from sandredu.common.datapath import derive_host_key, sign

        what = "terminals" if kind == "terminal" else "SSH through the engine"
        base = (CONF.wsproxy.base_url or "").rstrip("/")
        if not base:
            raise exception.NotImplementedYet(reason=f"this cloud offers no {what} ([wsproxy] base_url is not set)")
        if not (CONF.api.data_path == "direct" and CONF.data_path.secret):
            raise exception.NotImplementedYet(reason=f"{what} need the agents' data path ([api] data_path direct)")
        url = dpc.agent_url(sctx.get_admin_context(), host)
        if not url:
            raise exception.AgentUnavailable(reason=f"the sandbox's host offers no data path for {what}",
                                             details=f"host {host}")
        if not url.startswith("https://") and not CONF.wsproxy.allow_plain_agents:
            # a stream's bytes after the upgrade carry no signature: on plain HTTP anyone on the path could read and
            # type into it (security review of the terminals, finding 2)
            raise exception.NotImplementedYet(reason=f"{what} need TLS on the agents' data path on this cloud",
                                              details=f"host {host} advertises {url}")
        if self._shim_state(ctx, host, sid) == "suspended":
            self._wake(ctx, sid, host, kind)                  # as a command wakes it (decision D14, item 4)
        session = str(uuid.uuid4())
        nonce = uuid.uuid4().hex
        # the agent checks the signature's time against [data_path] max_skew_s: the token lives within it
        ttl = max(10, min(CONF.wsproxy.token_ttl_s, CONF.data_path.max_skew_s - 15))
        # minted_at: the owner process refuses a session handed out before its sandbox's sessions were ended
        # (end_sessions; the review of the review's fixes, finding 5)
        args = {"sandbox_id": sid, "nonce": nonce, "expires": int(time.time()) + ttl, "session_id": session,
                "idle_timeout_s": idle, "user_id": ctx.user_id, "request_id": ctx.request_id,
                "minted_at": time.time(), **params}
        stream_body = json.dumps({"context": {"request_id": ctx.request_id, "user_id": ctx.user_id,
                                              "project_id": project}, "args": args}, separators=(",", ":"))
        auth = sign(derive_host_key(CONF.data_path.secret, host), "POST", f"/v1/stream/{kind}", stream_body.encode())
        claims = {"k": kind, "sid": sid, "prj": project, "usr": ctx.user_id, "sess": session, "url": url,
                  "idle": idle, "body": stream_body, "auth": auth}
        try:
            token, sealed = wstoken.mint(wstoken.token_key(CONF.data_path.secret), claims, ttl, nonce=nonce)
        except ValueError:
            raise exception.Invalid(reason="the terminal's command, env and cwd are too large together")
        expires = datetime.datetime.fromtimestamp(sealed["exp"], datetime.timezone.utc)
        LOG.info("%s %s of sandbox %s handed out to user %s", kind, session, sid, ctx.user_id)
        return {"id": session, "url": f"{base}/v1/sandboxes/{sid}/{kind}", "token": token,
                "protocol": f"sandredu.{kind}.v1", "expires_at": _utc_iso(expires), "idle_timeout_s": idle}

    # -- SSH keys (docs/ssh.md) -------------------------------------------------------------------------------
    def ssh_keys_show(self, req, ctx, sid):
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:get")
        return _json(200, {"ssh": _ssh_view(sb)})

    def ssh_keys_set(self, req, ctx, sid):
        """The sandbox's authorized SSH keys replaced (docs/ssh.md): 1 to 32 keys (DELETE revokes them all), written
        by its guest agent, its sshd started with sandredu's configuration. Taken under the row as the egress rules
        are. A suspended sandbox wakes for it."""
        body = self._body(req)
        return self._ssh_keys(ctx, sid, body.get("keys"))

    def ssh_keys_delete(self, req, ctx, sid):
        self._ssh_keys(ctx, sid, [], revoke=True)
        return webob.Response(status=204)

    def _ssh_keys(self, ctx, sid: str, keys: Any, revoke: bool = False):
        from sandredu.shim import sshkeys

        sb = self._sandbox(ctx, sid, "sandredu:sandbox:ssh")
        try:
            parsed = sshkeys.parse(keys)
        except sshkeys.KeyError_ as e:
            raise exception.Invalid(reason=f"keys: {e}")
        if not parsed and not revoke:
            # the contract is 1 to 32 keys; an empty list revoked them all (review of 792338a, R5)
            raise exception.Invalid(reason=f"keys: give 1 to {sshkeys.MAX_KEYS} public keys (DELETE revokes them all)")

        def fail(e: Exception) -> Exception:
            if _shim_code(e) == "unsupported":
                return exception.Conflict(reason="this sandbox's template has no SSH server (openssh-server)",
                                          error_code="unsupported")
            name, message = faults.remote_parts(e)
            if "unknown op 'ssh_keys'" in f"{message} {e}" or (name == "ValueError" and
                                                               message.strip().split("\n")[0] == "ssh_keys"):
                return exception.Conflict(reason="the sandbox's host cannot set SSH keys yet", error_code="unsupported")
            return e

        def fields(r: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
            ssh = {"keys": r.get("keys") or [], "host_keys": r.get("host_keys") or [], "server": r.get("server")}
            return {"decision": {**(cur.get("decision") or {}), "ssh": ssh}}

        self._live_change(ctx, sid, sb, "ssh_keys", lambda host: self.agent.action(
            ctx, host, sid, "ssh_keys", keys=[f"{k['key']} {k['comment']}".rstrip() for k in parsed],
            request_id=ctx.request_id, user_id=ctx.user_id), fields, fail)
        LOG.info("sandbox %s: SSH keys replaced (%d)", sid, len(parsed))
        return _json(200, {"ssh": _ssh_view(db.sandbox_get(ctx, sid))})

    def _live_change(self, ctx, sid: str, sb: dict[str, Any], why: str, call: Callable[[str], Any],
                     fields: Callable[[Any, dict[str, Any]], dict[str, Any]],
                     fail: Callable[[Exception], Exception] = lambda e: e) -> Any:
        """A change of a live sandbox in its owner process (`call(host)`), then in its row (`fields(answer, row)`),
        under the row's take: one change of a sandbox at a time across API workers. A suspended sandbox is woken
        first, outside the take: a wake takes the row itself, so under this request's take it waited WAKE_WAIT_S and
        answered 409 (review of 792338a, finding 5). An owner process that answers suspended is woken the same way
        and asked once more, whatever the row says: the row lags behind it after a suspend whose API worker stopped
        before it wrote the row (check of 85a4663, T2). Other failures of the call go through `fail`."""
        for attempt in range(2):
            if attempt:
                sb = db.sandbox_get(ctx, sid)
            if sb["status"] not in db.LIVE_STATUSES or not sb.get("host"):
                raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}", error_code="invalid_state")
            host = sb["host"]
            if sb["status"] == "suspended" or attempt:
                self._wake(ctx, sid, host, why)
            taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(
                seconds=self.RESIZE_STALE_S), statuses=db.LIVE_STATUSES)
            if taken is None:
                raise exception.Conflict(reason=f"another change of sandbox {sid} is under way: try again in a moment",
                                         error_code="in_progress")
            written = False
            try:
                try:
                    r = call(host)
                except Exception as e:
                    if _shim_code(e) == "suspended" and not attempt:
                        continue                # the take is given back below, then the wake runs outside it
                    mapped = fail(e)
                    if mapped is e:
                        raise
                    raise mapped from e
                written = db.sandbox_finish_resize(ctx, sid, taken, fields(r, db.sandbox_get(ctx, sid)))
                return r
            finally:
                if not written:
                    db.sandbox_finish_resize(ctx, sid, taken)
        raise exception.Conflict(reason=f"sandbox {sid} was suspended again while it woke: try again in a moment",
                                 error_code="in_progress")

    def sandbox_action(self, req, ctx, sid):
        body = self._body(req)
        action = body.get("action") or next(iter(body), None)
        if action == "direct_revoke":           # the front service's revoke of its direct token (served switch or not)
            return self._direct_revoke(ctx, sid, body)
        if action == "direct_gap_close":        # an operator's close of a gap in its direct call records
            return self._direct_gap_close(ctx, sid, body)
        if action == "resize":                  # a rule of its own: it books capacity and quota as a create does
            return self._resize(ctx, sid, body)
        if action == "extend":                  # the database only: no host to ask
            return self._extend(ctx, sid, body)
        if action == "fork":                    # a snapshot taken and used at once (decision D14)
            return self._fork(ctx, sid, body)
        if action == "suspend":                 # its memory and disks to its host's disk (decision D14, item 4)
            return self._suspend(ctx, sid)
        if action == "move":                    # to another host (decision D26), admins only
            return self._move(ctx, sid, body)
        if action == "egress_rules":            # its egress rules replaced while it runs (20 Nov 2026)
            return self._egress_rules(ctx, sid, body)
        if action == "secrets":                 # secrets bound to hosts replaced (docs/secrets.md)
            return self._secrets(ctx, sid, body)
        if action == "idle_pause":              # metadata.idle_pause_s changed while it lives
            return self._idle_pause_action(ctx, sid, body)
        if action == "end_sessions":            # its terminals and SSH through the engine ended now
            return self._end_sessions(ctx, sid, body)
        # A pause's and a resume's database work (redu's speed plan of 4 Dec 2026, R1 to R3): no read of the row before a
        # resume (a suspended owner process answers Suspended, which goes to the booked wake as before), the row read
        # only on a miss of _where_is and after a resume refused as invalid_state (a row left suspended while the VM
        # runs: a wake whose row write was lost), no read back after the status write, and each on a connection taken
        # without a ping when used a moment ago
        seen: dict[str, Any] = {}
        host, _ = self._where_is(ctx, sid, "sandredu:sandbox:action", seen=seen, hot=True)
        if action not in ("pause", "resume"):
            raise exception.Invalid(reason="action must be pause, resume, suspend, resize, extend, fork, "
                                           "egress_rules, secrets, idle_pause or end_sessions")
        if action == "resume" and seen.get("status") == "suspended":
            # the row was read just now (a miss): as before, the booked wake without asking the owner process first
            return _json(200, {"action": action, "result": self._wake(ctx, sid, host, "api")})
        try:
            r = self.agent.action(ctx, host, sid, action)
        except Exception as e:
            # the owner process is suspended while its row says otherwise (a suspend whose API worker stopped before
            # it wrote the row): it wakes only through the booked wake, never here
            if action == "resume" and _shim_code(e) == "suspended":
                return _json(200, {"action": action, "result": self._wake(ctx, sid, host, "api")})
            # its row says suspended while its VM runs (a wake whose answers were lost): the booked wake settles it,
            # as the read before every resume did
            if action == "resume" and _shim_code(e) == "invalid_state" and \
                    db.sandbox_get_hot(ctx, sid)["status"] == "suspended":
                return _json(200, {"action": action, "result": self._wake(ctx, sid, host, "api")})
            raise
        _owner_parts(r)
        try:
            db.sandbox_set_status(ctx, sid, "paused" if action == "pause" else "running")
        except exception.Conflict:
            if db.sandbox_get(ctx, sid)["status"] != "moving":
                raise
            # its move began meanwhile (decision D26): the move carries the state it reaches, and its row stays moving
            raise exception.SandboxMoving(id=sid, error_code="moving")
        return _json(200, {"action": action, "result": r})

    def _extend(self, ctx, sid: str, body: dict[str, Any]):
        """Keep a sandbox longer (2026-11-18): it ends
        `timeout_s` seconds from now, never sooner than it already would, and never more than [api] max_lifetime_days
        (max_lifetime_s(), 365 days by default) after it began (its claim, or its create). Where that is 0 (no cap,
        decision D20), `timeout_s` 0 takes its end away, and a sandbox with no end keeps it: its extend changes nothing
        and answers `expires_at` null. It never shortens a
        sandbox's life, so repeating it is safe: as a keep-alive it moves the end to `timeout_s` from each call, and a
        retry after a lost answer moves it only by the seconds between the two. A running or paused sandbox only; an
        expired one the reconciler has not taken yet can still be kept (its delete takes only a row that is still
        expired)."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:action")
        cap = max_lifetime_s()
        timeout_s = _lifetime(body.get("timeout_s"))
        if timeout_s is None:
            raise exception.Invalid(reason="extend needs timeout_s: how many seconds from now the sandbox should live, "
                                           + (f"1 to {cap}" if cap is not None else
                                              f"1 to {TIMEOUT_S_MAX}, or 0 for no end"))
        if sb["status"] not in db.LIVE_STATUSES:
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}: only a running, paused or suspended "
                                            "sandbox can be extended")
        began = sb.get("claimed_at") or sb.get("created_at") or _now()
        if timeout_s == NO_END:
            # no end (decision D20; _lifetime allows it only where there is no cap): its end taken away
            until, capped = None, False
        else:
            asked = _now() + datetime.timedelta(seconds=timeout_s)
            limit = began + datetime.timedelta(seconds=cap) if cap is not None else None
            capped = limit is not None and asked > limit
            until = min(asked, limit) if limit is not None else asked
        # a sandbox with no end keeps it (the database's statement never gives one an end): an extend of it changes
        # nothing, whatever it asks
        row, before = db.sandbox_extend(ctx, sid, until, began)
        LOG.info("sandbox %s extended: it ends at %s (it ended at %s)", sid, row.get("expires_at") or "no end",
                 before or "no end")
        return _json(200, {"action": "extend", "sandbox": sandbox_view(row, ctx=ctx),
                           "result": {"expires_at": row.get("expires_at"), "timeout_s": row.get("timeout_s"),
                                      "from": before, "capped": capped and row.get("expires_at") is not None}})

    # -- egress rules of a running or paused sandbox (20 Nov 2026) ----------------------
    EGRESS_RULES_STATUSES = ("running", "paused")

    def _egress_rules(self, ctx, sid: str, body: dict[str, Any]):
        """The sandbox's egress rules (source `net`, kind `egress.connect`) replaced by `rules` while it runs or is
        paused, without waking, pausing or resuming it; an empty list removes them. Its other rules stay. Checked as a
        create checks metadata.rules, and every rule must be an egress rule, before anything changes (400). Its owner
        process first (Shim.set_egress_rules: the event log's `api egress.rules` record, the swap under its egress
        proxy's decision lock, its open connections decided again), then the row's metadata.rules (the whole list the
        owner process answered), which a fork copies and every read shows. Taken under the row as a resize, a suspend
        and a wake are (sandbox_take_resize), so that two changes through two API workers never leave the owner process
        on one list and the row on the other. 409 with a code: `invalid_state` (not running or paused),
        `no_egress_proxy` (its connections pass no proxy: no network, or its host runs without one), `in_progress`
        (another change of it under way), `unsupported` (its owner process or host agent is from before this action).
        An answer that never came (504) may have changed the owner process and not the row: the same list sent again
        settles both."""
        from sandredu.shim import rules as rules_mod

        sb = self._sandbox(ctx, sid, "sandredu:sandbox:action")
        policy.authorize(ctx, "sandredu:sandbox:egress_rules", {"project_id": sb["project_id"]})
        if body.get("rules") is None:
            raise exception.Invalid(reason="egress_rules needs `rules`: the list that replaces the sandbox's egress "
                                           "rules (an empty list removes them)")
        try:
            rules = rules_mod.check_egress_rules(body["rules"])
        except (TypeError, ValueError, re.error) as e:
            raise exception.Invalid(reason=f"rules: {e}")
        if sb["status"] not in self.EGRESS_RULES_STATUSES or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}: only a running or paused sandbox's "
                                            "egress rules can be changed", error_code="invalid_state")
        taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(seconds=self.RESIZE_STALE_S),
                                       statuses=self.EGRESS_RULES_STATUSES)
        if taken is None:
            raise exception.Conflict(reason=f"another change of sandbox {sid} (its egress rules, its size, a suspend or "
                                            "a wake) is under way, or it is no longer running or paused: try again in "
                                            "a moment", error_code="in_progress")
        written = False
        try:
            sb = db.sandbox_get(ctx, sid)          # under the take: no other change of its rules now
            try:
                r = self.agent.action(ctx, sb["host"], sid, "egress_rules", rules=rules, request_id=ctx.request_id,
                                      by={"user_id": ctx.user_id, "project_id": ctx.project_id})
            except Exception as e:
                name, message = faults.remote_parts(e)
                if "unknown op 'egress_rules'" in f"{message} {e}" or \
                        (name == "ValueError" and message.strip().split("\n")[0] == "egress_rules"):
                    # its owner process (or its host's agent) is from before this action: nothing changed
                    raise exception.Conflict(reason=f"sandbox {sid} started before its host could change a sandbox's "
                                                    "egress rules: a sandbox created from now on can",
                                             error_code="unsupported") from e
                raise
            whole = r.pop("rules", None)
            if isinstance(whole, list):
                written = db.sandbox_finish_resize(ctx, sid, taken,
                                                   {"metadata_": {**(sb.get("metadata") or {}), "rules": whole}})
                if not written:
                    # only a take older than RESIZE_STALE_S is taken over, and this call waited far less
                    LOG.warning("sandbox %s: its egress rules changed in its owner process, but its row was taken over "
                                "meanwhile and still names the rules before", sid)
        finally:
            if not written:
                db.sandbox_finish_resize(ctx, sid, taken)
        LOG.info("sandbox %s: egress rules replaced (%s rules, event %s, open connections closed: %s)", sid,
                 r.get("count"), r.get("seq"), (r.get("connections") or {}).get("closed"))
        return _json(200, {"action": "egress_rules", "sandbox": sandbox_view(db.sandbox_get(ctx, sid), ctx=ctx),
                           "result": r})

    def _end_sessions(self, ctx, sid: str, body: dict[str, Any]):
        """The sandbox's terminal and SSH sessions through the engine ended now (redu's review of 892a71a, item 2: an
        engine terminal is a root shell, and only its idle timeout or the sandbox's end ended it): all of them, those
        of `kind` (terminal or ssh), or the one `session_id` (the `id` its terminal or ssh answer gave). Wakes nothing:
        a paused or suspended sandbox stays so (a suspended one has none). 200 {"ended": n}; 409 `unsupported` for an
        owner process from before it."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:action")
        if sb["status"] not in db.LIVE_STATUSES or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}", error_code="invalid_state")
        kind, session_id = body.get("kind"), body.get("session_id")
        if kind is not None and kind not in ("terminal", "ssh"):
            raise exception.Invalid(reason="kind: terminal or ssh (or leave it out for both)")
        if session_id is not None and (not isinstance(session_id, str) or not _UUID.match(session_id)):
            raise exception.Invalid(reason="session_id: the id a terminal or ssh answer gave")
        try:
            r = self.agent.action(ctx, sb["host"], sid, "end_sessions", kind=kind, session_id=session_id,
                                  request_id=ctx.request_id, user_id=ctx.user_id)
        except Exception as e:
            name, message = faults.remote_parts(e)
            if "unknown op 'end_sessions'" in f"{message} {e}" or (name == "ValueError" and
                                                                   message.strip().split("\n")[0] == "end_sessions"):
                raise exception.Conflict(reason=f"sandbox {sid} started before its host could end its sessions on "
                                                "demand: delete it to end them", error_code="unsupported") from e
            raise
        LOG.info("sandbox %s: %s sessions ended by request %s", sid, (r or {}).get("ended"), ctx.request_id)
        return _json(200, {"action": "end_sessions", "result": {"ended": int((r or {}).get("ended") or 0)}})

    def _idle_pause_action(self, ctx, sid: str, body: dict[str, Any]):
        """The sandbox's idle pause (metadata.idle_pause_s, 0 to 86400, 0 = never) changed while it lives: in its owner
        process first (counted from now; turned off, an idle-paused VM runs again), then in its row, which reads, forks
        and redu's lifecycle show. Running, paused or suspended sandboxes; a suspended one is not woken (the value
        applies once it runs). Taken under the row as the egress rules are. 409 `unsupported` for an owner process from
        before this action."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:action")
        if "idle_pause_s" not in body:
            raise exception.Invalid(reason="idle_pause needs `idle_pause_s`: seconds from 0 to 86400 (0 = never)")
        v = _idle_pause({"idle_pause_s": body["idle_pause_s"]})
        if v is None:
            raise exception.Invalid(reason="idle_pause_s must be an integer from 0 to 86400")
        if sb["status"] not in db.LIVE_STATUSES or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}", error_code="invalid_state")
        taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(seconds=self.RESIZE_STALE_S),
                                       statuses=db.LIVE_STATUSES)
        if taken is None:
            raise exception.Conflict(reason=f"another change of sandbox {sid} is under way: try again in a moment",
                                     error_code="in_progress")
        written = False
        try:
            try:
                r = self.agent.action(ctx, sb["host"], sid, "idle_pause", idle_pause_s=v, request_id=ctx.request_id)
            except Exception as e:
                name, message = faults.remote_parts(e)
                if "unknown op 'idle_pause'" in f"{message} {e}" or (name == "ValueError" and
                                                                     message.strip().split("\n")[0] == "idle_pause"):
                    raise exception.Conflict(reason=f"sandbox {sid} started before its host could change an idle "
                                                    "pause: a sandbox created from now on can",
                                             error_code="unsupported") from e
                raise
            cur = db.sandbox_get(ctx, sid)
            written = db.sandbox_finish_resize(ctx, sid, taken, {
                "metadata_": {**(cur.get("metadata") or {}), "idle_pause_s": v}})
        finally:
            if not written:
                db.sandbox_finish_resize(ctx, sid, taken)
        LOG.info("sandbox %s: idle pause %s s (was %s)", sid, v, r.get("previous"))
        return _json(200, {"action": "idle_pause", "sandbox": sandbox_view(db.sandbox_get(ctx, sid), ctx=ctx),
                           "result": {"idle_pause_s": v, "previous": r.get("previous")}})

    def _secrets(self, ctx, sid: str, body: dict[str, Any]):
        """The sandbox's secrets replaced (docs/secrets.md; an empty list removes them): in its owner process, then
        their names and hosts in its row. Taken under the row as the egress rules are. A suspended sandbox wakes for
        it, as for a command."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:action")
        policy.authorize(ctx, "sandredu:sandbox:secrets", {"project_id": sb["project_id"]})
        if body.get("secrets") is None:
            raise exception.Invalid(reason="the action secrets needs `secrets`: the list that replaces the sandbox's "
                                           "secrets (an empty list removes them)")
        secrets = self._secrets_body(body["secrets"], None)
        self._live_change(ctx, sid, sb, "secrets", lambda host: self.agent.action(
            ctx, host, sid, "secrets", secrets=secrets, request_id=ctx.request_id),
            lambda r, cur: {"decision": {**(cur.get("decision") or {}), "secrets": r.get("secrets") or []}},
            self._secrets_failed)
        LOG.info("sandbox %s: secrets replaced (%d)", sid, len(secrets))
        return _json(200, {"action": "secrets", "sandbox": sandbox_view(db.sandbox_get(ctx, sid), ctx=ctx)})

    # -- suspend to disk (decision D14, item 4) -------------------------------------------------------------------
    # How long a call that found its sandbox suspended waits for a suspend or a wake under way to end (their take)
    WAKE_WAIT_S = 120.0

    def _move(self, ctx, sid: str, body: dict[str, Any]):
        """The sandbox moved to another host (decision D26, docs/host-moves.md): saved on its host, its files carried
        over TLS (decision D28), its port bound and plugged there and the sandbox restored, as running, paused or
        suspended as it was. Admins only (sandredu:sandbox:move). `host` names the new host; without it the conductor
        picks one with the same engine and CPU and room for it. Answers when the move ended, with the hosts and how long
        the sandbox was held (save, pull, restore)."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:action")
        policy.authorize(ctx, "sandredu:sandbox:move", {"project_id": sb["project_id"]})
        if set(body) - {"action", "host"}:
            raise exception.Invalid(reason="move takes host only")
        host = body.get("host")
        if host is not None and (not isinstance(host, str) or not host.strip()):
            raise exception.Invalid(reason="host must be a host's name")
        self._where.pop(sid, None)
        r = self.conductor.move_sandbox(ctx, sid, host=host)
        self._where.pop(sid, None)
        return _json(200, {"action": "move", "result": r})

    def _suspend(self, ctx, sid: str):
        """A running or paused sandbox's memory and disks written to its host's disk, and its VM ended: suspended, it
        holds no memory, and its vCPUs and memory are no longer booked on its host, which may give them to another
        sandbox. It keeps its id, network (and floating IP), files, rules, event log and lifetime (it ends at its
        expires_at as any other), and wakes on a resume or on its next command (an exec, a file), on the same host,
        once its vCPUs and memory are booked there again (_wake). Taken under the row as a resize is (one change of a
        sandbox's size or memory at a time), and the booking given back before the take is: a wake books after it.
        Refused (409) as a snapshot is: a volume attached, a background command or a command running. An answer that
        never came is settled by asking the owner process what the sandbox is now."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:action")
        # a rule of its own as well: an operator turns suspend off ("!") while conductors from before it still run,
        # which destroy a suspended sandbox as an orphan (review of 8b02acf, finding R1)
        policy.authorize(ctx, "sandredu:sandbox:suspend", {"project_id": sb["project_id"]})
        if sb["status"] not in db.LIVE_STATUSES or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}: only a running or paused sandbox can be "
                                            "suspended")
        if not engines_mod.can_suspend(sb["engine"]):
            raise exception.Conflict(reason=f"sandboxes of engine {sb['engine']} cannot be suspended yet")
        decision = sb.get("decision") or {}
        if decision.get("path") == "warm" and not decision.get("post_claim_at"):
            # the claim's move of the allocation to the owner writes back what it read, over the change made here
            raise exception.Conflict(reason=f"sandbox {sid} is still being handed over from the warm pool; suspend it "
                                            "in a moment")
        taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(seconds=self.RESIZE_STALE_S),
                                       statuses=db.LIVE_STATUSES)
        if taken is None:
            raise exception.Conflict(reason=f"sandbox {sid} is being resized, suspended or resumed, or is no longer "
                                            "running or paused: try again in a moment")
        suspended = False
        try:
            if db.sandbox_get(ctx, sid)["status"] == "suspended":
                # the row says suspended; a wake whose answers were lost may have woken it all the same (review of
                # 8b02acf, finding F5): the owner process says, and a sandbox it runs is suspended below
                if self._shim_state(ctx, sb["host"], sid) in (None, "suspended"):
                    return _json(200, {"action": "suspend", "result": {"state": "suspended", "already": True}})
            try:
                r = self.agent.action(ctx, sb["host"], sid, "suspend")
            except Exception as e:
                if (_shim_code(e) == "internal" and "unknown op 'suspend'" in str(e)) or \
                        (faults.remote_parts(e)[0] == "ValueError" and "suspend" in faults.remote_parts(e)[1]):
                    # its owner process (or its host's agent) is from before suspend: nothing changed (review of
                    # 8b02acf, finding R3)
                    raise exception.Conflict(reason=f"sandbox {sid} started before its host could suspend sandboxes: "
                                                    "a sandbox created from now on can be suspended") from e
                # refused before anything changed (its state, a volume, a command running): as it was. Otherwise (no
                # answer, an error inside the owner process) the owner process says what the sandbox is now
                if _shim_code(e) == "invalid_state" or self._shim_state(ctx, sb["host"], sid) != "suspended":
                    raise
                LOG.warning("sandbox %s: its suspend answered %s, and it is suspended", sid, type(e).__name__)
                r = {"state": "suspended", "settled": True}
            suspended = True
            self._unbook_vm(ctx, sid, taken)
        finally:
            if suspended:
                if not db.sandbox_finish_transition(ctx, sid, taken, "suspended", db.LIVE_STATUSES):
                    LOG.warning("sandbox %s: suspended, but its row was taken over or is no longer live", sid)
            else:
                db.sandbox_finish_transition(ctx, sid, taken, None, ())
        LOG.info("sandbox %s suspended in %s ms (%s bytes on disk)", sid, r.get("took_ms"), r.get("bytes"))
        return _json(200, {"action": "suspend", "result": r})

    def _wake(self, ctx, sid: str, host: str, why: str) -> dict[str, Any]:
        """A suspended sandbox running again on its host: its vCPUs and memory booked there first (409 when the host
        has no room for them now, and it stays suspended), then its owner process restores its VM from its files.
        Taken under the row as a suspend is. A call that finds a suspend or another wake under way waits for it, up to
        WAKE_WAIT_S. An owner process that is running already (woken by another call meanwhile) answers that, and
        counts as woken; a wake whose answer never came is settled by asking it: running counts as woken; still
        suspended gives the booking back; not known keeps it (more booked than used, never less)."""
        deadline = time.monotonic() + self.WAKE_WAIT_S
        while True:
            # any live status: the wake runs because the row or the owner process said suspended, and the row may lag
            # behind the owner process (a suspend whose API worker stopped before it wrote it)
            taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(
                seconds=self.RESIZE_STALE_S), statuses=db.LIVE_STATUSES)
            if taken is not None:
                break
            sb = db.sandbox_get(ctx, sid)
            if sb["status"] not in db.LIVE_STATUSES:
                raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}")
            if time.monotonic() >= deadline:
                raise exception.Conflict(reason=f"sandbox {sid} is being suspended or resumed: try again in a moment")
            time.sleep(0.2)
        t0 = time.perf_counter()
        woke = False
        try:
            self.conductor.resume_allocation(ctx, sid)
            try:
                r = self.agent.action(ctx, host, sid, "resume", reason=why)
            except Exception as e:
                state = self._shim_state(ctx, host, sid)
                if state not in ("running", "paused"):
                    # given back only when the owner process itself answered the wake (it ran and failed under its
                    # lock): with no answer the wake may still run, or still wait at the agent, and a booking given
                    # back would leave its VM unbooked (review of 8b02acf, finding F1)
                    if state == "suspended" and not _no_answer(e):
                        self._unbook_vm(ctx, sid, taken)
                    raise
                LOG.warning("sandbox %s: its wake answered %s, and it is %s", sid, type(e).__name__, state)
                r = {"state": state, "settled": True}
            woke = True
        finally:
            if woke:
                if not db.sandbox_finish_transition(ctx, sid, taken, "running", db.LIVE_STATUSES):
                    LOG.warning("sandbox %s: woken, but its row was taken over or is no longer live", sid)
            else:
                db.sandbox_finish_transition(ctx, sid, taken, None, ())
        LOG.info("sandbox %s woken (%s) in %.0f ms", sid, why, (time.perf_counter() - t0) * 1000)
        return r

    def _waking(self, ctx, sid: str, host: str, why: str, call: Callable[[], Any]) -> Any:
        """A call that needs the VM, asked once more after the sandbox woke when it found it suspended (decision D14,
        item 4: a suspended sandbox wakes on its next command)."""
        try:
            return call()
        except Exception as e:
            if _shim_code(e) != "suspended":
                raise
        with reqtimer.phase("wake", why):
            self._wake(ctx, sid, host, why)
        return call()

    def _unbook_vm(self, ctx, sid: str, taken: datetime.datetime) -> None:
        """The sandbox's vCPUs and memory unbooked, fenced by this request's take: the conductor writes nothing once the
        row's take is another's (review of 8b02acf, finding F2)."""
        try:
            self.conductor.suspend_allocation(ctx, sid, taken_at=taken.isoformat())
        except Exception:  # noqa: BLE001 - more booked than used until it wakes, never less
            LOG.warning("sandbox %s: suspended, but its vCPUs and memory could not be unbooked; they stay booked "
                        "until it wakes", sid, exc_info=True)

    def _shim_state(self, ctx, host: str, sid: str) -> Optional[str]:
        """What the owner process says the sandbox is now; None when it cannot be asked."""
        try:
            return (self.agent.action(ctx, host, sid, "status") or {}).get("state")
        except Exception:  # noqa: BLE001
            LOG.warning("sandbox %s: its owner process could not be asked for its state", sid, exc_info=True)
            return None

    # -- a floating IP for a sandbox on a network of the owner's (decision D14, public reach) ----------------------
    def floating_ip_create(self, req, ctx, sid):
        """A floating IP on the sandbox's port, made with the caller's token (in the caller's project and quota), from
        `floating_network_id` or [neutron] floating_network_id. Only for a sandbox on a network of the caller's: on the
        cloud's sandbox network the port is sandredu's, and its group lets nothing in. Asking again answers the one
        it has (200), so a retry is safe. It goes with the sandbox (the conductor deletes it, as the service), or,
        with `keep_on_delete`, is detached then and left in the caller's project for the caller to release: a caller
        that gives the address names keeps it until nothing forwards to it (review of b574558).

        The floating IPs sandredu makes carry the description `sandredu sandbox <id>`: one already on the sandbox's
        port with it (a create whose answer was lost, or one made at the same moment) is recorded and answered, never
        made twice; one without it is the caller's own, and refused."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:floating_ip")
        if sb["status"] not in db.LIVE_STATUSES:
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}")
        if sb.get("floating_ip_id"):
            return _json(200, {"floating_ip": _fip_view(sb)})
        default_net = CONF.neutron.sandbox_network_id or None
        if not sb.get("port_id") or not sb.get("network_id") or sb["network_id"] == default_net:
            raise exception.Conflict(reason=f"sandbox {sid} is on the cloud's sandbox network, whose ports are not "
                                            "yours: create it on a network of yours (network_id, with security groups "
                                            "that let your port's traffic in) to give it a floating IP")
        body = self._body(req)
        net = body.get("floating_network_id") or CONF.neutron.floating_network_id or None
        if not net or not isinstance(net, str) or not _UUID.match(net):
            raise exception.Invalid(reason="floating_network_id: the external network's id (no default is set)")
        keep = body.get("keep_on_delete", False)
        if not isinstance(keep, bool):
            raise exception.Invalid(reason="keep_on_delete must be true or false")
        description = f"sandredu sandbox {sid}"

        def already_made() -> Optional[dict[str, Any]]:
            """The floating IP on the sandbox's port, read as the caller: ours (by its description), or a refusal."""
            st, data = _neutron_write_as_caller(
                ctx, "GET", f"/v2.0/floatingips?port_id={urllib.parse.quote(sb['port_id'])}")
            if st != 200 or not isinstance(data, dict):
                return None
            for f in data.get("floatingips") or []:
                if f.get("description") == description:
                    return f
                raise exception.Conflict(reason=f"the sandbox's port already has a floating IP that sandredu did not "
                                                f"make ({f.get('floating_ip_address')}): use that one, or remove it")
            return None

        def record(fip: dict[str, Any], status: int, made_here: bool):
            """Record it (compare-and-set: never over another id, never lowering keep), or, when that fails, decide by
            what the row records now (review of a88dd73): one another request recorded meanwhile is answered, never
            deleted; one nobody recorded is not left booked to a caller who never got it: this request deletes the
            one it made itself, and when that fails, or it only found it, its id goes on the row for the reconciler."""
            try:
                recorded = db.sandbox_record_floating_ip(ctx, sid, fip["id"], fip.get("floating_ip_address"), keep)
            except Exception:  # noqa: BLE001 - decided below from the row as it is now
                LOG.exception("sandbox %s: recording floating IP %s failed", sid, fip["id"])
                recorded = False
            if recorded:
                row = db.sandbox_get(ctx, sid)
                LOG.info("sandbox %s: floating IP %s (%s)%s", sid, fip["id"], fip.get("floating_ip_address"),
                         ", kept when the sandbox goes" if row.get("floating_ip_keep") else "")
                return _json(status, {"floating_ip": _fip_view(row, net)})
            try:
                now = db.sandbox_get(ctx, sid, include_deleted=True)
            except Exception:  # noqa: BLE001
                now = None
            if now and now.get("floating_ip_id") == fip["id"]:
                if now["status"] in db.LIVE_STATUSES:
                    return _json(200, {"floating_ip": _fip_view(now, net)})     # another request recorded it
                raise exception.Conflict(reason=f"sandbox {sid} is {now['status']}")
            deleted = False
            if made_here:
                try:
                    st_del, _ = _neutron_write_as_caller(ctx, "DELETE", f"/v2.0/floatingips/{fip['id']}")
                    deleted = st_del in (204, 404)
                except Exception:  # noqa: BLE001 - as a failed delete: the reconciler deletes it
                    deleted = False
            if not deleted:
                try:
                    db.sandbox_floating_leftover(ctx, sid, fip["id"])
                except Exception:  # noqa: BLE001
                    LOG.exception("sandbox %s: floating IP %s could not be deleted or recorded", sid, fip["id"])
            raise exception.Conflict(reason=f"sandbox {sid} is {now['status'] if now else 'gone'}: no floating IP "
                                            "is kept for it")

        found = already_made()
        if found:
            return record(found, 200, made_here=False)
        try:
            st, data = _neutron_write_as_caller(ctx, "POST", "/v2.0/floatingips", {"floatingip": {
                "floating_network_id": net, "port_id": sb["port_id"], "description": description}})
        except Exception as e:  # noqa: BLE001 - no answer: it may have been made
            found = already_made()
            if found:
                return record(found, 201, made_here=False)
            raise exception.SandreduException(f"Neutron did not answer the floating IP's create: {e}")
        if st == 413 or _neutron_type(data) == "OverQuota" or (st == 403 and "quota" in _neutron_error(data).lower()):
            # Neutron answers a full quota with 409 OverQuota (review of b574558: it read as a conflict). One made at
            # the same moment by another request can be what filled it: that one is answered (review of a88dd73)
            found = already_made()
            if found:
                return record(found, 200, made_here=False)
            raise exception.QuotaExceeded(reason=f"Neutron: {_neutron_error(data)}")
        if st == 404 and _neutron_type(data) == "ExternalGatewayForFloatingIPNotFound":
            # Neutron answers "the external network is not reachable from the port's subnet" (no router) as not found
            raise exception.Conflict(reason=f"Neutron refused the floating IP: {_neutron_error(data)}")
        if st == 404:
            raise exception.Invalid(reason=f"no external network {net} you can use, or the sandbox's port is gone")
        if st in (400, 409):
            found = already_made() if st == 409 else None       # one made at the same moment
            if found:
                return record(found, 200, made_here=False)
            raise exception.Conflict(reason=f"Neutron refused the floating IP: {_neutron_error(data)}")
        if st >= 500:
            # an answer lost after Neutron committed (a worker that dropped a request it had done): looked up, as no
            # answer at all is (review of a88dd73)
            found = already_made()
            if found:
                return record(found, 201, made_here=False)
        if st != 201 or not isinstance(data, dict) or not data.get("floatingip"):
            raise exception.SandreduException(f"Neutron answered {st} to the floating IP's create")
        return record(data["floatingip"], 201, made_here=True)

    def floating_ip_delete(self, req, ctx, sid):
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:floating_ip")
        if not sb.get("floating_ip_id"):
            raise exception.NotFound(message=f"sandbox {sid} has no floating IP sandredu made")
        st, data = _neutron_write_as_caller(ctx, "DELETE", f"/v2.0/floatingips/{sb['floating_ip_id']}")
        if st not in (204, 404):
            raise exception.SandreduException(f"Neutron answered {st} to the floating IP's delete: "
                                              f"{_neutron_error(data)}")
        db.sandbox_update(ctx, sid, {"floating_ip_id": None, "floating_ip_address": None})
        return webob.Response(status=204)

    # -- user snapshots and fork (decision D14) -----------------------------------------------------------------
    def _snapshot(self, ctx, snap_id: str, rule: str) -> dict[str, Any]:
        if not _UUID.match(snap_id or ""):
            raise exception.SnapshotNotFound(id=snap_id)
        s = db.snapshot_get(ctx, snap_id)
        # another project's snapshot is "not found" (no existence leak), as for sandboxes
        if s["project_id"] != ctx.project_id and not policy.is_admin(ctx):
            raise exception.SnapshotNotFound(id=snap_id)
        policy.authorize(ctx, rule, {"project_id": s["project_id"]})
        return s

    def _take_snapshot(self, ctx, sid: str, name: Optional[str], counted: bool, rule: str) -> dict[str, Any]:
        """A snapshot of a running or paused sandbox, on its host: the row first (creating), then the agent writes it
        (the VM pauses while its memory is written and its scratch disk copied, and goes on), then the row available
        with what it takes on disk and the size the VM had (which a resize under way could have made differ from the
        sandbox's row: a snapshot restores at the VM's size). A failure, and an answer the row cannot take, leave no
        row a member sees, and the files are removed: by the agent when its call failed there, and else by a delete
        sent to it (the conductor removes what a host still holds with no row: report_host).

        The limit is checked again once the row is written, counting it, so that requests at the same moment cannot
        all pass a count taken before any of them wrote (review of d3b45e6, finding 7)."""
        sb = self._sandbox(ctx, sid, rule)
        if sb["status"] == "suspended":
            raise exception.Conflict(reason=f"sandbox {sid} is suspended: resume it to take a snapshot of it or fork it")
        if sb["status"] not in ("running", "paused") or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}: only a running or paused sandbox can be "
                                            "snapshotted")
        if not engines_mod.can_snapshot(sb["engine"]):
            raise exception.Conflict(reason=f"sandboxes of engine {sb['engine']} cannot be snapshotted yet")
        limit = CONF.api.max_snapshots_per_project
        over = exception.QuotaExceeded(reason=f"the project holds {limit} snapshots, its most: delete one first")
        if counted and db.snapshot_count(ctx, sb["project_id"]) >= limit:
            raise over
        snap_id = str(uuid.uuid4())
        db.snapshot_create(ctx, {"id": snap_id, "name": name, "project_id": sb["project_id"], "user_id": ctx.user_id,
                                 "sandbox_id": sid, "template_id": sb["template_id"], "engine": sb["engine"],
                                 "host": sb["host"], "vcpus": sb["vcpus"], "memory_mb": sb["memory_mb"],
                                 "disk_gb": sb["disk_gb"], "status": "creating", "fork": not counted})
        if counted and db.snapshot_count(ctx, sb["project_id"]) > limit:
            db.snapshot_update(ctx, snap_id, {"status": "deleted", "deleted_at": _now(), "fault": "over the limit"},
                               expected_status=["creating"])
            raise over
        try:
            r = self.agent.snapshot_sandbox(ctx, sb["host"], sid, snap_id)
        except Exception as e:
            self._forget_snapshot(ctx, snap_id, sb["host"], e)
            raise
        LOG.info("snapshot %s of sandbox %s taken in %s ms (%s bytes)", snap_id, sid, r.get("took_ms"), r.get("bytes"))
        values: dict[str, Any] = {"status": "available", "size_bytes": r.get("bytes"),
                                  "host_fingerprint": r.get("host_fingerprint")}
        for k in ("vcpus", "memory_mb"):
            if isinstance(r.get(k), int) and not isinstance(r.get(k), bool) and r[k] > 0:
                values[k] = r[k]
        try:
            return db.snapshot_update(ctx, snap_id, values, expected_status=["creating"])
        except Exception as e:
            self._forget_snapshot(ctx, snap_id, sb["host"], e)
            raise

    def _forget_snapshot(self, ctx, snap_id: str, host: str, e: Exception) -> None:
        """A snapshot that failed, or that its row could not take: the row deleted, and a delete of its files sent to
        its host (a cast: the agent may still be writing them when the API's wait ran out; whatever it leaves, the
        conductor removes when the host reports it with no row). Never raises: the caller raises the failure."""
        try:
            db.snapshot_update(ctx, snap_id, {"status": "deleted", "deleted_at": _now(), "fault": faults.for_error(e)})
        except Exception:  # noqa: BLE001
            LOG.exception("snapshot %s: its row could not be marked deleted", snap_id)
        try:
            self.agent.delete_snapshot_async(ctx, host, snap_id)
        except Exception:  # noqa: BLE001
            LOG.exception("snapshot %s: the delete of its files could not be sent to %s", snap_id, host)

    def _delete_snapshot(self, ctx, s: dict[str, Any]) -> None:
        if s["status"] == "creating":
            raise exception.Conflict(reason=f"snapshot {s['id']} is still being taken")
        db.snapshot_update(ctx, s["id"], {"status": "deleting"}, expected_status=["available", "error"])
        try:
            self.agent.delete_snapshot(ctx, s["host"], s["id"])
        except Exception as e:
            db.snapshot_update(ctx, s["id"], {"status": "error", "fault": faults.for_error(e)},
                               expected_status=["deleting"])
            raise
        db.snapshot_update(ctx, s["id"], {"status": "deleted", "deleted_at": _now()}, expected_status=["deleting"])

    def snapshot_create(self, req, ctx, sid):
        body = self._body(req)
        name = body.get("name")
        if name is not None and (not isinstance(name, str) or not 1 <= len(name) <= 255):
            raise exception.Invalid(reason="name must be a string of 1 to 255 characters")
        s = self._take_snapshot(ctx, sid, name, counted=True, rule="sandredu:snapshot:create")
        return _json(201, {"snapshot": snapshot_view(s, ctx=ctx)})

    def snapshot_list(self, req, ctx):
        all_projects = req.params.get("all_projects") in ("1", "true", "True") and policy.is_admin(ctx)
        policy.authorize(ctx, "sandredu:snapshot:get", {"project_id": ctx.project_id})
        rows = db.snapshot_list(ctx, project_id=None if all_projects else ctx.project_id,
                                statuses=["creating", "available", "deleting", "error"])
        admin = policy.is_admin(ctx)
        return _json(200, {"snapshots": [snapshot_view(s, admin=admin) for s in rows]})

    def snapshot_show(self, req, ctx, snap_id):
        return _json(200, {"snapshot": snapshot_view(self._snapshot(ctx, snap_id, "sandredu:snapshot:get"), ctx=ctx)})

    def snapshot_delete(self, req, ctx, snap_id):
        self._delete_snapshot(ctx, self._snapshot(ctx, snap_id, "sandredu:snapshot:delete"))
        return webob.Response(status=204)

    def _fork(self, ctx, sid: str, body: dict[str, Any]):
        """A new sandbox from this one as it is now (decision D14): a snapshot taken, a sandbox started from it on the
        same host, the snapshot deleted. The new sandbox has the parent's template, engine, size and network (on a
        network of the owner's, its security groups too), the parent's rules, idle pause and bandwidth cap (unless the
        body names `net_rate_mbit`, null for none), and its own name and lifetime (`name`, `timeout_s`, `env` and
        `metadata` from the body). It does not copy the parent's other
        metadata (a caller's tags would mark it as the parent). The parent goes on, paused while its memory is
        written. A parent on a port of its own cannot be forked: a port serves one sandbox."""
        parent = self._sandbox(ctx, sid, "sandredu:sandbox:fork")
        net = (parent.get("decision") or {}).get("network") or {}
        if net.get("port"):
            raise exception.Conflict(reason=f"sandbox {sid} runs on a port of its own, which serves one sandbox: it "
                                            "cannot be forked")
        meta = dict(body.get("metadata") or {}) if isinstance(body.get("metadata"), dict) else {}
        for k in ("rules", "idle_pause_s"):
            if k in (parent.get("metadata") or {}) and k not in meta:
                meta[k] = parent["metadata"][k]
        # the parent's bandwidth cap (docs/net-rate.md), unless the body names one (null: none), as its rules and idle
        # pause: a fork of a capped sandbox is never uncapped by leaving the field out. Checked before the snapshot
        rate = _net_rate(body) if "net_rate_mbit" in body else (parent.get("decision") or {}).get("net_rate_mbit")
        t0 = time.perf_counter()
        snap = self._take_snapshot(ctx, sid, f"fork of {sid}", counted=False, rule="sandredu:sandbox:fork")
        t_snap = time.perf_counter()
        child = {"snapshot": snap["id"], "metadata": meta, "net_rate_mbit": rate,
                 **{k: body[k] for k in ("name", "timeout_s", "env", "signals") if body.get(k) is not None}}
        default_net = CONF.neutron.sandbox_network_id or None
        if parent.get("network_id") and parent["network_id"] != default_net:
            child["network_id"] = parent["network_id"]
            if net.get("security_groups"):
                child["security_groups"] = net["security_groups"]
        try:
            resp = self._create(ctx, child, snapshot=snap)
        finally:
            try:
                self._delete_snapshot(ctx, db.snapshot_get(ctx, snap["id"]))
            except Exception:  # noqa: BLE001 - the fork's answer stands; the snapshot shows in the list as error
                LOG.exception("fork of %s: its snapshot %s could not be deleted", sid, snap["id"])
        made = json.loads(resp.body)["sandbox"]
        return _json(201, {"action": "fork", "sandbox": made,
                           "result": {"parent": sid, "snapshot_ms": round((t_snap - t0) * 1000, 1),
                                      "total_ms": round((time.perf_counter() - t0) * 1000, 1)}})

    # -- elastic sandboxes (docs/elastic.md) ----------------------------------------------------------------------
    # A resize taken longer ago than this belongs to an API worker that stopped during its call: another may take it
    # over (the agent runs one resize, attach or detach at a time per sandbox, so it waits for what still runs)
    # The take is shared with suspend and wake (decision D14, item 4), so it outlives a suspend's longest call (the
    # agent's SNAPSHOT_RPC_S, 600 s, plus the calls after it): taken over sooner, a wake booked while that suspend's
    # unbook still came (review of 8b02acf, finding F2)
    RESIZE_STALE_S = 900.0

    def _resize(self, ctx, sid: str, body: dict[str, Any]):
        """A running sandbox to another size within its template's elastic range, on its host. Taken under the row
        (one resize at a time per sandbox across API workers), the size read under the take; quota for what it grows
        by; the larger size booked in Placement and written to the row before the VM grows, then quota checked again
        with it (two growths at once could overrun a limit), and the size the VM has after it booked and written. A
        failure that left the VM as it was gives the booking back; one whose outcome is not known (a timeout, an
        error inside the owner process) keeps the larger size, more booked than used, until the next resize. A size
        other than asked: 502 naming what the VM has (review of e30ca54)."""
        t0 = time.perf_counter()
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:resize")
        if sb["status"] in ("paused", "suspended"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}: resume it to resize it")
        if sb["status"] != "running" or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} is {sb['status']}")
        if not engines_mod.can_resize(sb["engine"]):
            raise exception.Conflict(reason=f"sandboxes of engine {sb['engine']} cannot be resized")
        decision = sb.get("decision") or {}
        if "elastic" in decision:
            # its own range (docs/elastic.md): the one its VM was built with, from the size it was created at
            el = decision["elastic"]
            if el is None:
                raise exception.Conflict(reason=f"sandbox {sid} is not elastic: its VM was built without a range (its "
                                                "template had none, or its host cannot hold one: docs/elastic.md)")
        else:
            # a sandbox from before its range was recorded: its template's range at the template's own size, as then
            tpl = db.template_get(ctx, sb["template_id"])
            try:
                el = engines_base.elastic_range(tpl.get("extra"), int(tpl.get("vcpus") or 1),
                                                int(tpl.get("memory_mb") or 512))
            except ValueError:
                el = None
            if el is None:
                raise exception.Conflict(reason=f"sandbox {sid}'s template {tpl.get('name')} is not elastic (its extra "
                                                "sets no elastic range: docs/elastic.md)")
        if decision.get("path") == "warm" and not decision.get("post_claim_at"):
            # the claim's move of the allocation to the owner writes back what it read, over a booking made
            # meanwhile (review of e30ca54)
            raise exception.Conflict(reason=f"sandbox {sid} is still being handed over from the warm pool; resize it "
                                            "in a moment")
        vcpus = _int(body.get("vcpus"), "vcpus", 1, 64)
        memory_mb = _int(body.get("memory_mb"), "memory_mb", 128, 262144)
        if vcpus is None and memory_mb is None:
            raise exception.Invalid(reason="resize needs vcpus, memory_mb or both")
        floor = seam_base.min_memory_mb()
        if memory_mb is not None and memory_mb < floor and memory_mb < int(sb["memory_mb"]):
            # the cloud's smallest sandbox ([seam] min_memory_mb): never shrunk below it; one below it may grow
            raise exception.Invalid(reason=f"the smallest sandbox on this cloud has {floor} MiB: sandbox {sid} cannot "
                                           f"shrink to {memory_mb} MiB")
        taken = db.sandbox_take_resize(ctx, sid, stale_before=_now() - datetime.timedelta(seconds=self.RESIZE_STALE_S))
        if taken is None:
            raise exception.Conflict(reason=f"another resize of sandbox {sid} runs, or it is no longer running")
        final: Optional[tuple[int, int]] = None
        cur: Optional[tuple[int, int]] = None
        try:
            sb = db.sandbox_get(ctx, sid)          # under the take: no other resize changes it now
            cur = (int(sb["vcpus"]), int(sb["memory_mb"]))
            want = (cur[0] if vcpus is None else vcpus, cur[1] if memory_mb is None else memory_mb)
            if not want[0] <= el["max_vcpus"] or not el["min_memory_mb"] <= want[1] <= el["max_memory_mb"] or \
                    (want[1] - el["min_memory_mb"]) % engines_base.MEM_BLOCK_MIB:
                raise exception.Invalid(reason=f"{want[0]} vCPUs and {want[1]} MiB are outside sandbox {sid}'s "
                                               f"range: 1 to {el['max_vcpus']} vCPUs, {el['min_memory_mb']} to "
                                               f"{el['max_memory_mb']} MiB in {engines_base.MEM_BLOCK_MIB} MiB steps")
            quota.enforce_growth(ctx, sb["project_id"], want[0] - cur[0], want[1] - cur[1])
            book = (max(want[0], cur[0]), max(want[1], cur[1]))
            if book != cur:
                self.conductor.resize_allocation(ctx, sid, *book)
                final = book                       # counted at the larger size from here (quota counts rows)
                try:
                    db.sandbox_update(ctx, sid, {"vcpus": book[0], "memory_mb": book[1]})
                    quota.recheck_growth(ctx, sb["project_id"], [k for k, d in (
                        ("sandbox_vcpus", want[0] - cur[0]), ("sandbox_memory_mb", want[1] - cur[1])) if d > 0])
                except Exception:
                    # over quota, or anything else before the VM was asked (second review: Keystone not answering
                    # the recheck kept the larger size): the booking and the row back
                    self._rebook(ctx, sid, cur)
                    final = cur
                    raise
            try:
                r = self.agent.resize(ctx, sb["host"], sid, *want)
            except Exception as e:
                if book != cur and _resize_left_vm_as_it_was(e):
                    self._rebook(ctx, sid, cur)
                    final = cur
                raise
            reached = (int(r["vcpus"]), int(r["memory_mb"]))
            if reached != book:
                self._rebook(ctx, sid, reached)
            final = reached
        finally:
            if not db.sandbox_finish_resize(ctx, sid, taken, {"vcpus": final[0], "memory_mb": final[1]}
                                            if final else None):
                LOG.warning("sandbox %s: its resize was taken over by another API worker meanwhile", sid)
            if final is not None and cur is not None and final != cur:
                # the size the row now holds, which quota counts (decision D14, item 3: a resize sent no notification,
                # so billing by size missed every change after the create)
                try:
                    rpc.notify(ctx, "resize.end", {"sandbox_id": sid, "project_id": sb.get("project_id"),
                                                   "user_id": sb.get("user_id"), "vcpus": final[0],
                                                   "memory_mb": final[1], "from": {"vcpus": cur[0], "memory_mb": cur[1]},
                                                   "at": _now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"})
                except Exception:  # noqa: BLE001 - the resize itself stands
                    LOG.exception("sandbox %s: its resize.end notification failed", sid)
        if reached != want or r.get("error"):
            raise exception.ResizeIncomplete(reason=f"sandbox {sid} has {reached[0]} vCPUs and {reached[1]} MiB, not "
                                                    f"{want[0]} and {want[1]}" +
                                                    (f": {r['error']}" if r.get("error") else ""))
        sb = db.sandbox_get(ctx, sid)
        return _json(200, {"action": "resize", "sandbox": sandbox_view(sb, ctx=ctx),
                           "result": {**r, "total_ms": round((time.perf_counter() - t0) * 1000, 1)}})

    def _rebook(self, ctx, sid: str, size: tuple[int, int]) -> None:
        try:
            self.conductor.resize_allocation(ctx, sid, *size)
        except Exception:  # noqa: BLE001 - the resize's own answer comes first
            LOG.warning("sandbox %s: its booking could not be set to %s vCPUs and %s MiB; it stays larger until its "
                        "next resize", sid, *size)

    # -- volumes of a running sandbox (docs/volumes.md) -------------------------------------------------------
    # An `attaching` or `detaching` entry older than this belongs to an API process that stopped during its call, or
    # whose last write failed: a detach may take it over (review of 959dca9: nothing else ever cleared one). The
    # agent runs one attach or detach at a time per sandbox, so the detach then waits for or follows what still runs.
    VOLUME_STALE_S = 600.0

    def volume_list(self, req, ctx, sid):
        return _json(200, {"volumes": _volumes_view(self._sandbox(ctx, sid, "sandredu:sandbox:get"))})

    @staticmethod
    def _volume_change_allowed(sb: dict[str, Any], what: str) -> None:
        if sb["status"] in ("paused", "suspended"):
            raise exception.Conflict(reason=f"sandbox {sb['id']} is {sb['status']}: resume it to {what} volumes")
        if sb["status"] != "running" or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sb['id']} is {sb['status']}")

    def _volume_stale(self, entry: dict[str, Any]) -> bool:
        since = entry.get("since")
        return not isinstance(since, (int, float)) or time.time() - since > self.VOLUME_STALE_S

    def volume_attach(self, req, ctx, sid):
        """Attach a Cinder volume to a running sandbox and mount it in the guest (checked as at create, as the
        caller). Recorded as attaching under the sandbox row's lock first, so another worker's attach or detach of
        it, a second one at the same path or in or around it, or one more than the host's slots answers 409 before
        Cinder is asked."""
        t0 = time.perf_counter()
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:volumes")
        self._volume_change_allowed(sb, "attach")
        body = self._body(req)
        slots = hoststate.volume_slots(db.host_get(ctx, sb["host"]), sb["engine"])
        if not slots:
            # the host's name on a later line, which only the log gets (P30)
            raise exception.Invalid(reason=f"sandboxes of engine {sb['engine']} cannot have volumes on the host this "
                                           "sandbox runs on: volumes are off there, or the engine cannot attach "
                                           "volumes yet",
                                    details=f"host {sb['host']}: [{sb['engine']}] volume_slots is 0")
        v = _volumes_request(ctx, {"volumes": [body]})[0]
        vid, mp = v["id"], v["mount_path"]

        def reserve(row: dict[str, Any]) -> list[dict[str, Any]]:
            self._volume_change_allowed(row, "attach")
            vols = list(row.get("volumes") or [])
            for o in vols:
                if str(o.get("volume_id", "")).lower() == vid.lower():
                    raise exception.Conflict(reason=f"volume {vid} is {o.get('status') or 'attached'} in sandbox "
                                                    f"{sid} already")
                if o.get("mount_path") and mount_paths_meet(o["mount_path"], mp):
                    raise exception.Conflict(reason=f"sandbox {sid} has volume {o.get('volume_id')} at "
                                                    f"{o['mount_path']}, and {mp} is it, in it or around it")
            if len(vols) >= slots:
                raise exception.Conflict(reason=f"sandbox {sid} has {len(vols)} volume(s), as many as its host has "
                                                f"volume slots ({slots}): detach one first")
            return vols + [{"volume_id": vid, "mount_path": mp, "status": "attaching", "guest_device": None,
                            "formatted": None, "since": time.time()}]
        db.sandbox_volumes_change(ctx, sid, reserve)
        try:
            r = self.agent.volume_attach(ctx, sb["host"], sid, volume_id=vid, mount_path=mp, format=v["format"])
        except Exception as e:
            self._volume_failed(ctx, sb, vid, e, "attach", None)
            raise
        done = {"volume_id": vid, "mount_path": mp, "status": "attached", "guest_device": r.get("guest_device"),
                "formatted": r.get("formatted")}
        db.sandbox_volumes_change(ctx, sid, lambda row: [done if o.get("volume_id") == vid else o
                                                          for o in (row.get("volumes") or [])])
        view = _volumes_view({"volumes": [done]})[0]
        return _json(200, {"volume": view, "timings": {"api_total_ms": round((time.perf_counter() - t0) * 1000, 2),
                                                       "owner_process_ms": r.get("ms")}})

    def volume_detach(self, req, ctx, sid, vid):
        """Detach a volume from a running sandbox: the guest unmounts it (409 when it is in use there, naming what
        holds it; `force=true` kills that first), then the host lets go and Cinder deletes the attachment. Also
        lets go of a volume whose attach or detach failed half way (status error), and takes over an entry left
        attaching or detaching for VOLUME_STALE_S."""
        sb = self._sandbox(ctx, sid, "sandredu:sandbox:volumes")
        self._volume_change_allowed(sb, "detach")
        force = req.params.get("force") in ("1", "true", "True")
        found: dict[str, Any] = {}

        def mark(row: dict[str, Any]) -> list[dict[str, Any]]:
            self._volume_change_allowed(row, "detach")
            vols = list(row.get("volumes") or [])
            # as Cinder finds a volume: by its id in any case
            hit = next((o for o in vols if str(o.get("volume_id", "")).lower() == vid.lower()), None)
            if hit is None:
                raise exception.NotFound(f"volume {vid} is not attached to sandbox {sid}")
            if hit.get("status") in ("attaching", "detaching") and not self._volume_stale(hit):
                raise exception.Conflict(reason=f"volume {hit['volume_id']} is {hit['status']}; try again when "
                                                "that has ended")
            found.clear()
            found.update(hit)
            return [{**o, "status": "detaching", "since": time.time()} if o is hit else o for o in vols]
        db.sandbox_volumes_change(ctx, sid, mark)
        volume_id = found["volume_id"]
        try:
            self.agent.volume_detach(ctx, sb["host"], sid, volume_id=volume_id, force=force)
        except Exception as e:
            if isinstance(e, exception.NotFound) or type(e).__name__ == "NotFound_Remote":
                # the host has no record of it: let go of before (a detach whose answer was lost), so it is detached
                self._volume_drop(ctx, sid, volume_id)
                return webob.Response(status=204)
            self._volume_failed(ctx, sb, volume_id, e, "detach", found)
            raise
        self._volume_drop(ctx, sid, volume_id)
        return webob.Response(status=204)

    @staticmethod
    def _volume_drop(ctx, sid: str, volume_id: str) -> None:
        db.sandbox_volumes_change(ctx, sid, lambda row: [o for o in (row.get("volumes") or [])
                                                          if o.get("volume_id") != volume_id])

    def _volume_failed(self, ctx, sb: dict[str, Any], volume_id: str, error: Exception, op: str,
                       prev: Optional[dict[str, Any]]) -> None:
        """After a failed attach or detach, from what the agent says it holds once its operation ended: nothing of
        the volume (its entry goes); a detach refused before it began (in use in the guest, the VM paused or busy
        meanwhile: the entry as it was before, status and fault); anything else `error` with the fault, which a
        detach lets go of. When the agent cannot say (the call timed out, its operation still runs), the entry is
        `error`, never dropped: the agent may still attach the volume (review of 959dca9). The fault says what the
        answer said, nothing more. Never raises: the caller raises the error."""
        sid = sb["id"]
        _status, _title, detail, code = _error_parts(error, log=False)
        try:
            busy, held = True, {volume_id}
            if not isinstance(error, messaging.MessagingTimeout):
                try:
                    listed = self.agent.volume_list(ctx, sb["host"], sid, volume_id=volume_id)
                    held = {o["volume_id"] for o in listed["volumes"]}
                    busy = bool(listed.get("busy"))
                except Exception:  # noqa: BLE001 - the agent cannot say: what is known stays
                    pass
            if not busy and volume_id not in held:
                self._volume_drop(ctx, sid, volume_id)
                return
            refused = not busy and (code in ("in_use", "invalid_state") or (
                isinstance(error, exception.Conflict) and not isinstance(error, exception.SandboxDestroyed)))
            if op == "detach" and refused and prev is not None:
                new = {k: v for k, v in prev.items() if k != "since"}
                if prev.get("status") in ("attaching", "detaching"):     # a stale one taken over: error now
                    new.update(status="error", fault=detail[:500])
            else:
                fault = detail[:400] + ("; the volume may be attached or still attaching: a detach lets go of it"
                                        if busy else "")
                new = {"status": "error", "fault": fault}

            def put(row: dict[str, Any]) -> list[dict[str, Any]]:
                return [{**{k: v for k, v in o.items() if k != "since"}, **new} if o.get("volume_id") == volume_id
                        else o for o in (row.get("volumes") or [])]
            db.sandbox_volumes_change(ctx, sid, put)
        except Exception:  # noqa: BLE001
            LOG.exception("sandbox %s: recording the failed volume %s of %s failed", sid, op, volume_id)

    _KIND = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*(\.\*)?$")
    KINDS_MAX = 20

    def sandbox_events(self, req, ctx, sid):
        """GET /v1/sandboxes/{id}/events?since=&limit=[&kinds=a.b,c.*]: its event log, with the direct calls' counters
        (`direct`, docs/direct-pause-resume.md section 9: read before the records, so every n at or below
        direct_n_taken has its record in them) from an agent of this release. `kinds`: only those kinds ("x.*" a
        prefix), with `scanned_to`, where the next read goes on from (a read looks at a bounded number of records)."""
        from sandredu.shim import eventlog

        sb = self._sandbox(ctx, sid, "sandredu:sandbox:events", include_deleted=True)
        since = _int(req.params.get("since"), "since", 0) or 0
        limit = min(_int(req.params.get("limit"), "limit", 1) or 1000, 10000)
        kinds = None
        if req.params.get("kinds"):
            kinds = [k.strip() for k in req.params["kinds"].split(",") if k.strip()]
            if not kinds or len(kinds) > self.KINDS_MAX or not all(self._KIND.match(k) for k in kinds):
                raise exception.Invalid(reason=f"kinds is a comma separated list of at most {self.KINDS_MAX} event "
                                               "kinds, each a name or a prefix ending in .*")
        capacity = ((hoststate.get(ctx, sb["host"]) or {}).get("capacity") or {}) if sb.get("host") else {}
        if "direct_ops" in capacity:
            got = self.agent.events(ctx, sb["host"], sid, since_seq=since, limit=limit, kinds=kinds, with_direct=True)
            ev, direct, scanned = got["events"], got.get("direct"), got.get("scanned_to")
        else:
            # an agent from before: the list; a page filtered here
            ev, direct, scanned = self.agent.events(ctx, sb["host"], sid, since_seq=since, limit=limit), None, None
            if kinds:
                scanned = ev[-1]["seq"] if ev else since
                ev = [e for e in ev if eventlog.kind_matches(e.get("kind"), kinds)]
        out: dict[str, Any] = {"events": ev}
        if direct is not None:
            out["direct"] = direct
        if kinds:
            out["scanned_to"] = scanned if scanned is not None else since
        return _json(200, out)

    # -- direct pause and resume: the front service's routes (docs/direct-pause-resume.md, sections 7 and 9) ------------
    LEASE_HOSTS_AT_ONCE = 8

    def _lease_host(self, ctx, sid: str) -> Optional[str]:
        """The host of a live sandbox of any project (the lease channel's: the front service holds no project of
        them), from this process's cache, else its row; None when it is not known, not live or has no host."""
        hit = self._where.get(sid)
        if hit is not None:
            return hit[0]
        try:
            sb = db.sandbox_get(ctx, sid)
        except exception.SandboxNotFound:
            return None
        if sb["status"] not in db.LIVE_STATUSES or not sb.get("host"):
            return None
        self._where[sid] = (sb["host"], sb["project_id"])
        return sb["host"]

    def direct_leases(self, req, ctx):
        """POST /v1/direct/leases (7.1 to 7.3): the front service's lease items, sent on to each sandbox's host, one
        call per host, at most LEASE_HOSTS_AT_ONCE at once. Policy sandredu:direct:lease (the front service's own role,
        never admin); refused while [api] direct_state_ops is off (403 direct_state_off), so every lease lapses within
        7 s. Checked here: the message's shape (an unknown field: 400; at most MAX_ITEMS items and MAX_BYTES), sent_at_ms
        within the clock window by this API's clock (else every item `stale`, and nothing is sent on), each item's
        shape (else `invalid`), its sandbox one this API knows, live and with a host (else `gone`) whose agent reports
        direct_ops (else `unsupported`). Keeps nothing. Answers each item's result in the order sent: the owner
        process's (7.8), or that of the hop that answered (`unreachable`: the host's agent did not)."""
        policy.authorize(ctx, "sandredu:direct:lease", {"project_id": ctx.project_id})
        if not CONF.api.direct_state_ops:
            raise exception.Forbidden(reason="direct pause and resume are off on this cloud",
                                      error_code="direct_state_off")
        if len(req.body or b"") > directlease.MAX_BYTES:
            return _error(413, "Content Too Large", f"a lease message is at most {directlease.MAX_BYTES} bytes")
        body = self._body(req)
        why = directlease.message_error(body)
        if why is not None:
            raise exception.Invalid(reason=why)
        epoch, sent, items = body["epoch"], body["sent_at_ms"], body["items"]
        results: list[Optional[dict[str, Any]]] = [None] * len(items)

        def mark(i: int, result: str) -> None:
            it = items[i] if isinstance(items[i], dict) else {}
            results[i] = {"sandbox_id": it.get("sandbox_id"), "seq": it.get("seq"), "result": result}

        if not directlease.clock_ok(sent, _wall_ms()):
            for i in range(len(items)):
                mark(i, "stale")
            return _json(200, {"epoch": epoch, "stale": True, "items": results})
        by_host: dict[str, list[int]] = {}
        for i, it in enumerate(items):
            if directlease.item_error(it) is not None:
                mark(i, "invalid")
                continue
            host = self._lease_host(ctx, it["sandbox_id"])
            if host is None:
                mark(i, "gone")
                continue
            reported = ((hoststate.get(ctx, host) or {}).get("capacity") or {}).get("direct_ops") or []
            if not any(o in reported for o in directlease.OPS):
                mark(i, "unsupported")
                continue
            by_host.setdefault(host, []).append(i)

        def send(host: str, idx: list[int]) -> None:
            try:
                got = self.agent.direct_leases(ctx, host, epoch, sent, [items[i] for i in idx])
                answers = got.get("items") if isinstance(got, dict) else None
                if not isinstance(answers, list) or len(answers) != len(idx):
                    raise ValueError("the agent's answer does not match its items")
            except Exception as e:  # noqa: BLE001 - that host's items are unreachable; the others go on
                LOG.info("lease items for host %s not delivered: %s", host, type(e).__name__)
                for i in idx:
                    mark(i, "unreachable")
                return
            for i, a in zip(idx, answers):
                if isinstance(a, dict):
                    results[i] = a
                else:
                    mark(i, "unreachable")

        if by_host:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(self.LEASE_HOSTS_AT_ONCE, len(by_host)),
                                                       thread_name_prefix="direct-leases") as pool:
                for f in [pool.submit(send, h, idx) for h, idx in by_host.items()]:
                    f.result()
        return _json(200, {"epoch": epoch, "items": results})

    def _direct_sandbox(self, ctx, sid: str, rule: str) -> dict[str, Any]:
        """The sandbox a front service's direct action names, of any project, deleted ones too. The caller's role is
        checked first, on its own project, so a caller without it learns nothing of other projects' sandboxes."""
        policy.authorize(ctx, rule, {"project_id": ctx.project_id})
        return db.sandbox_get(ctx, sid, include_deleted=True)

    def _direct_revoke(self, ctx, sid: str, body: dict[str, Any]):
        """The action direct_revoke (7.6): the sandbox's direct token refused from now on, for every operation, at its
        owner process (an owner process from before this release: its endpoint stopped). Policy
        sandredu:sandbox:direct_revoke; served whatever [api] direct_state_ops says, so a rollback of direct pause and
        resume never reopens finding 4 of the 2 Dec 2026 review. Idempotent. A sandbox deleted, or with no owner
        process, answers `gone` (it has no token left)."""
        sb = self._direct_sandbox(ctx, sid, "sandredu:sandbox:direct_revoke")
        reason = body.get("reason", "api")
        if not (isinstance(reason, str) and 0 < len(reason) <= 64):
            raise exception.Invalid(reason="reason is a short text, at most 64 characters")
        gone = {"revoked": True, "stopped": False, "gone": True}
        if sb["status"] == "deleted" or not sb.get("host"):
            return _json(200, {"action": "direct_revoke", "result": gone})
        try:
            r = self.agent.action(ctx, sb["host"], sid, "direct_revoke", reason=reason)
        except Exception as e:
            if _shim_code(e) in ("gone", "saved"):
                return _json(200, {"action": "direct_revoke", "result": gone})
            raise
        LOG.info("sandbox %s: its direct token revoked (%s)", sid, reason)
        return _json(200, {"action": "direct_revoke", "result": r})

    def _direct_gap_close(self, ctx, sid: str, body: dict[str, Any]):
        """The action direct_gap_close (section 9): an operator's close of numbers of a sandbox's direct calls whose
        records no read can find (a damaged log), written in its event log as direct.gap_closed; the front service's
        reader moves on from it. Policy sandredu:sandbox:direct_gap_close. Only numbers already taken (409 otherwise),
        and only while its owner process lives (409 otherwise: the close is then the front service's own record)."""
        sb = self._direct_sandbox(ctx, sid, "sandredu:sandbox:direct_gap_close")
        from_n, to_n, reason = body.get("from_n"), body.get("to_n"), body.get("reason")
        if not (all(isinstance(v, int) and not isinstance(v, bool) for v in (from_n, to_n)) and 1 <= from_n <= to_n):
            raise exception.Invalid(reason="from_n and to_n are whole numbers, 1 <= from_n <= to_n")
        if not (isinstance(reason, str) and 0 < len(reason.strip()) <= 500):
            raise exception.Invalid(reason="reason says why the gap is closed, at most 500 characters")
        if sb["status"] == "deleted" or not sb.get("host"):
            raise exception.Conflict(reason=f"sandbox {sid} has no owner process: close the gap in your own records")
        r = self.agent.action(ctx, sb["host"], sid, "direct_gap_close", from_n=from_n, to_n=to_n,
                              reason=reason.strip(), by=ctx.user_id)
        LOG.info("sandbox %s: direct calls %d to %d closed as a gap by %s", sid, from_n, to_n, ctx.user_id)
        return _json(200, {"action": "direct_gap_close", "result": r})

    # -- usage for billing by busy time (decision D14, item 3) ----------------------------------------------
    def usage_show(self, req, ctx, sid):
        """GET /v1/sandboxes/{id}/usage: one sandbox's totals since its claim, a deleted one's too (its usage row
        outlives the sandbox row's purge). Another project's sandbox, and one never claimed, is not found."""
        u = db.usage_get(ctx, sid)
        try:
            sb: Optional[dict[str, Any]] = db.sandbox_get(ctx, sid, include_deleted=True)
        except exception.SandboxNotFound:
            sb = None
        project = (u or {}).get("project_id") or (sb or {}).get("project_id")
        if not project or (project != ctx.project_id and not policy.is_admin(ctx)):
            raise exception.SandboxNotFound(id=sid)
        policy.authorize(ctx, "sandredu:usage:get", {"project_id": project})
        if u is None and sb is None:                       # pragma: no cover - project came from one of them
            raise exception.SandboxNotFound(id=sid)
        return _json(200, {"usage": usage_view(u, sb)})

    def usage_list(self, req, ctx):
        """GET /v1/usage?since=<ISO 8601>: the totals of every sandbox of the caller's project (an admin may name
        another with project_id) that is not final, or whose totals were read or written at or after `since`, sorted
        by sandbox id. Without `since`, those that are not final."""
        project = req.params.get("project_id") or ctx.project_id
        if project != ctx.project_id:
            policy.authorize(ctx, "sandredu:usage:list:project_id", {"project_id": project})
        policy.authorize(ctx, "sandredu:usage:get", {"project_id": project})
        since = None
        if req.params.get("since"):
            since = db.usage_time(req.params["since"])
            if since is None:
                raise exception.Invalid(reason="since must be an ISO 8601 time, for example 2026-11-19T10:00:00Z")
        rows = {u["sandbox_id"]: u for u in db.usage_list(ctx, project, since)}
        live = {sb["id"]: sb for sb in db.sandbox_list(ctx, project_id=project)}   # neither deleted nor warm
        # live sandboxes with no usage row yet (claimed since the last tick) are there with zeros read at their claim;
        # one left out above has a final row (its owner process ended, its row is not deleted yet), read before since
        missing = [sid for sid in live if sid not in rows]
        added = set(missing) - db.usage_existing(ctx, missing)
        out = [usage_view(rows.get(sid), live.get(sid)) for sid in sorted(set(rows) | added)]
        return _json(200, {"usage": out})

    # -- templates ------------------------------------------------------------------------------------------
    def template_create(self, req, ctx):
        policy.authorize(ctx, "sandredu:template:create")
        body = self._body(req)
        for k in ("name",):
            if not body.get(k):
                raise exception.Invalid(reason=f"'{k}' is required")
        if body.get("visibility", "private") not in ("public", "private"):
            raise exception.Invalid(reason="visibility must be public or private")
        if body.get("visibility") == "public" or body.get("local_path"):
            policy.authorize(ctx, "sandredu:template:publicize")
        if not (body.get("local_path") or body.get("rootfs_image_id")):
            raise exception.Invalid(reason="'rootfs_image_id' (Glance) or 'local_path' (admin) is required")
        if body.get("rootfs_image_id") and not body.get("kernel_image_id") and not body.get("local_path"):
            raise exception.Invalid(reason="'kernel_image_id' is required with 'rootfs_image_id'")
        if body.get("rootfs_image_id") or body.get("kernel_image_id"):
            # the agent fetches images as the service user, which reads every image: only images the caller's
            # project could use itself (public, community, its own, shared and accepted)
            glance.check_template_images(ctx, {"rootfs": body.get("rootfs_image_id"),
                                              "kernel": body.get("kernel_image_id")})
        for k, lo, hi in (("vcpus", 1, 64), ("memory_mb", 128, 262144), ("disk_gb", 1, 2048)):
            _int(body.get(k), k, lo, hi)
        engine = body.get("engine", "firecracker")
        offered = {e for h in db.host_list(ctx) for e in (h.get("engines") or [])}
        if offered and engine not in offered:
            raise exception.Invalid(reason=f"no host offers engine {engine!r} (hosts offer {sorted(offered)})")
        caps = engines_mod.capabilities_of(engine)
        if caps is not None:
            for k, cap in (("vcpus", caps.max_vcpus), ("memory_mb", caps.max_memory_mb)):
                if int(body.get(k) or 0) > cap:
                    raise exception.Invalid(reason=f"{k} {body.get(k)} is more than engine {engine} allows ({cap})")
        extra = body.get("extra")
        if extra is not None and not isinstance(extra, dict):
            raise exception.Invalid(reason="extra must be an object")
        if extra is not None and "source" in extra:
            # what a template build records (the image, its build, the root filesystem's size the project's cap
            # counts): never given by hand (redu's review of 892a71a, item 1)
            raise exception.Invalid(reason="extra.source is set by template builds only")
        if extra is not None and "image_generation" in extra:
            # what sandredu-manage template set-image records, which the hosts' snapshot keys and the warm plans
            # compare: never given by hand
            raise exception.Invalid(reason="extra.image_generation is set by sandredu-manage template set-image only")
        vcpus_t = int(body.get("vcpus", CONF.seam.default_vcpus))
        memory_t = int(body.get("memory_mb", CONF.seam.default_memory_mb))
        check_elastic(engine, extra, vcpus_t, memory_t)
        warm = _int((extra or {}).get("warm"), "extra.warm", 0, 1000)
        if warm is not None and warm > CONF.seam.warm_per_template and not policy.is_admin(ctx):
            # warm VMs belong to sandredu's service project, outside the caller's quota: members may lower the
            # count for their template, only admins may raise it
            raise exception.Forbidden(f"only admins may keep more than {CONF.seam.warm_per_template} warm VMs per "
                                      "template and host")
        warmup = body.get("warmup")
        if isinstance(warmup, str):
            warmup = [shlex.split(warmup)]
        try:
            t = db.template_create(ctx, {
                "name": body["name"], "project_id": ctx.project_id, "visibility": body.get("visibility", "private"),
                "engine": body.get("engine", "firecracker"), "rootfs_image_id": body.get("rootfs_image_id"),
                "kernel_image_id": body.get("kernel_image_id"), "local_path": body.get("local_path"),
                "boot_args": body.get("boot_args") or DEFAULT_BOOT_ARGS,
                "warmup": warmup, "vcpus": int(body.get("vcpus", CONF.seam.default_vcpus)),
                "memory_mb": int(body.get("memory_mb", CONF.seam.default_memory_mb)),
                "disk_gb": int(body.get("disk_gb", CONF.seam.default_disk_gb)), "status": "active",
                "extra": body.get("extra")})
        except db_exc.DBDuplicateEntry:
            raise exception.Conflict(reason=f"a template named {body['name']} already exists")
        return _json(201, {"template": template_view(t)})

    def template_list(self, req, ctx):
        policy.authorize(ctx, "sandredu:template:get")
        # admins: every project's templates with ?all_projects=1, as for sandboxes
        every = policy.is_admin(ctx) and req.params.get("all_projects", "").lower() in ("1", "true", "yes")
        rows = db.template_list(ctx, project_id=None if every else ctx.project_id)
        return _json(200, {"templates": [template_view(t) for t in rows if t.get("status") != "deleted"]})

    def _template_scope(self, ctx) -> Optional[str]:
        """Project a template lookup by id or name is limited to: none for admins (any template by id)."""
        return None if policy.is_admin(ctx) else ctx.project_id

    def template_show(self, req, ctx, tid):
        policy.authorize(ctx, "sandredu:template:get")
        t = db.template_get(ctx, tid, project_id=self._template_scope(ctx))
        if t.get("status") == "deleted":
            raise exception.TemplateNotFound(id=tid)
        return _json(200, {"template": template_view(t)})

    def template_delete(self, req, ctx, tid):
        t = db.template_get(ctx, tid, project_id=self._template_scope(ctx))
        if t.get("status") == "deleted":
            raise exception.TemplateNotFound(id=tid)
        policy.authorize(ctx, "sandredu:template:delete", {"project_id": t["project_id"]})
        # soft delete (warm VMs and host files go with the next warm plan and cleanup); the name is freed for reuse
        db.template_update(ctx, t["id"], {"status": "deleted", "name": f"{t['name']}.deleted.{t['id'][:8]}"})
        self._tpl_cache.clear()
        if ((t.get("extra") or {}).get("source") or {}).get("build") and t.get("rootfs_image_id"):
            # a template built from an image (docs/oci-templates.md): its root filesystem is sandredu's upload, gone
            # with it, so a project's built templates are bounded in Glance too. Agents keep their copy until their
            # next prune, as for any deleted template.
            self._after_answer(glance.delete, t["rootfs_image_id"])
        return webob.Response(status=204)

    # -- templates from container images (docs/oci-templates.md) ---------------------------------------------
    def template_build_create(self, req, ctx):
        """A build of a private template of the caller's project from a container image: recorded and cast to a
        conductor, answered 202 at once. One build per project at a time."""
        from sandredu.templates import oci
        from sandredu.templates import service as tservice

        policy.authorize(ctx, "sandredu:template:build")
        if not CONF.template_builds.enabled:
            raise exception.NotImplementedYet(reason="this cloud does not build templates from container images "
                                                     "([template_builds] enabled)")
        body = self._body(req)
        name = body.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 200 or name != name.strip() or \
                any(ord(ch) < 32 for ch in name):
            raise exception.Invalid(reason="'name' is required: the template's name, at most 200 characters")
        try:
            ref = oci.parse_reference(body.get("image"))
        except oci.BuildError as e:
            raise exception.Invalid(reason=e.reason)
        if not tservice.registry_allowed(ref):
            raise exception.Invalid(reason=f"registry {ref.registry} is not one this cloud builds from")
        params = {}
        for k, lo, hi in (("vcpus", 1, 64), ("memory_mb", 128, 262144), ("disk_gb", 1, 2048)):
            v = _int(body.get(k), k, lo, hi)
            if v is not None:
                params[k] = v
        caps = engines_mod.capabilities_of(CONF.template_builds.engine)
        if caps is not None:
            for k, cap in (("vcpus", caps.max_vcpus), ("memory_mb", caps.max_memory_mb)):
                if int(params.get(k) or 0) > cap:
                    raise exception.Invalid(reason=f"{k} {params[k]} is more than engine "
                                                   f"{CONF.template_builds.engine} allows ({cap})")
        auth = body.get("registry_auth")
        if auth is not None:
            if not isinstance(auth, dict) or set(auth) - {"username", "password"} or \
                    not all(isinstance(auth.get(k), str) and 0 < len(auth[k]) <= 4096 for k in ("username",
                                                                                               "password")):
                raise exception.Invalid(reason="registry_auth must be {\"username\": ..., \"password\": ...}")
        try:
            t = db.template_get(ctx, name, project_id=ctx.project_id)
            if t["project_id"] == ctx.project_id and t["name"] == name and t.get("status") != "deleted":
                raise exception.Conflict(reason=f"a template named {name} already exists")
        except exception.NotFound:
            pass
        if CONF.template_builds.kernel_image_id:
            # the kernel the template gets must be one the project could use itself (as template create checks)
            glance.check_template_images(ctx, {"kernel": CONF.template_builds.kernel_image_id})
        self._check_built_room(ctx)
        b = db.template_build_create(ctx, {"project_id": ctx.project_id, "user_id": ctx.user_id, "name": name,
                                           "image": str(body.get("image")), "status": "queued", "params": params})
        # the credentials cross RabbitMQ sealed for the conductors (review of 0998aab, hardening 16)
        self.conductor.build_template(ctx, b["id"], auth=tservice.seal_auth(auth) if auth else None)
        LOG.info("template build %s of %s for project %s recorded", b["id"], ref, ctx.project_id)
        return _json(202, {"build": template_build_view(b, admin=policy.is_admin(ctx))})

    @staticmethod
    def _check_built_room(ctx) -> None:
        """Built root filesystems are uploaded by sandredu's service user, so Glance's quotas do not see them (review of
        0998aab, finding 4): a project has at most [template_builds] max_templates_per_project active built templates
        and max_gb_per_project of their root filesystems."""
        # each template at its own recorded size (redu's review of 892a71a, item 1); the builder checks again when it
        # registers the template, with its size (tservice.built_room_short)
        from sandredu.templates import service as tservice

        short = tservice.built_room_short(ctx, ctx.project_id)
        if short:
            raise exception.QuotaExceeded(short)

    def _template_build(self, ctx, bid: str) -> dict[str, Any]:
        return db.template_build_get(ctx, bid, project_id=None if policy.is_admin(ctx) else ctx.project_id)

    def template_build_list(self, req, ctx):
        policy.authorize(ctx, "sandredu:template:get")
        every = policy.is_admin(ctx) and req.params.get("all_projects", "").lower() in ("1", "true", "yes")
        rows = db.template_build_list(ctx, project_id=None if every else ctx.project_id)
        return _json(200, {"builds": [template_build_view(b, admin=policy.is_admin(ctx), log=False) for b in rows]})

    def template_build_show(self, req, ctx, bid):
        policy.authorize(ctx, "sandredu:template:get")
        return _json(200, {"build": template_build_view(self._template_build(ctx, bid), admin=policy.is_admin(ctx))})

    def template_build_delete(self, req, ctx, bid):
        """A queued or running build is cancelled (202; it stops at its next step and cleans up); a finished one is
        forgotten (204; its template stays)."""
        b = self._template_build(ctx, bid)
        policy.authorize(ctx, "sandredu:template:build", {"project_id": b["project_id"]})
        if b["status"] == "queued":
            db.template_build_update(ctx, bid, {"status": "failed", "cancel": True, "error": "the build was cancelled",
                                                "finished_at": _now().replace(tzinfo=None)},
                                     log="cancelled before it started\n", only_if=("queued",))
        if b["status"] in db.BUILD_ACTIVE:
            db.template_build_update(ctx, bid, {"cancel": True})
            return _json(202, {"build": template_build_view(self._template_build(ctx, bid),
                                                            admin=policy.is_admin(ctx))})
        db.template_build_delete(ctx, bid)
        return webob.Response(status=204)

    # -- hosts ----------------------------------------------------------------------------------------------
    def metrics(self, req, ctx):
        """Prometheus text format, computed from the database, so every API process answers the same."""
        policy.authorize(ctx, "sandredu:metrics:get")
        from sandredu.scheduler.scheduler import host_is_up

        def esc(v: Any) -> str:
            return str(v).replace("\\", "\\\\").replace('"', '\\"')

        lines = ["# HELP sandredu_sandboxes Sandboxes by status and engine (warm VMs included).",
                 "# TYPE sandredu_sandboxes gauge"]
        for (status, engine), n in sorted(db.status_counts(ctx).items()):
            lines.append(f'sandredu_sandboxes{{status="{esc(status)}",engine="{esc(engine)}"}} {n}')
        lines += ["# HELP sandredu_warm_vms Ready warm VMs by host and template.", "# TYPE sandredu_warm_vms gauge"]
        for (host, tid, vcpus, mem), n in sorted(db.warm_counts(ctx, statuses=("warm",)).items()):
            lines.append(f'sandredu_warm_vms{{host="{esc(host)}",template="{esc(tid)}",vcpus="{vcpus}",'
                         f'memory_mb="{mem}"}} {n}')
        # warm VMs already on projects' networks ([seam] warm_on_networks), apart from the sets above; by host only, so
        # no project or network names a series
        on_nets: dict[str, int] = {}
        for r in db.warm_network_rows(ctx, statuses=("warm",)):
            on_nets[r["host"]] = on_nets.get(r["host"], 0) + 1
        lines += ["# HELP sandredu_warm_vms_on_networks Ready warm VMs already on projects' own networks, by host.",
                  "# TYPE sandredu_warm_vms_on_networks gauge"]
        lines += [f'sandredu_warm_vms_on_networks{{host="{esc(h)}"}} {n}' for h, n in sorted(on_nets.items())]
        lines += ["# HELP sandredu_host_up 1 when the host's agent reported within [conductor] host_down_after_s.",
                  "# TYPE sandredu_host_up gauge",
                  "# HELP sandredu_host_disabled 1 when the host is disabled (drained).",
                  "# TYPE sandredu_host_disabled gauge"]
        for h in db.host_list(ctx):
            name = esc(h["name"])
            lines.append(f'sandredu_host_up{{host="{name}"}} {1 if host_is_up(h) else 0}')
            lines.append(f'sandredu_host_disabled{{host="{name}"}} {1 if h.get("disabled") else 0}')
        lines += ["# HELP sandredu_warm_build_failures Failed warm builds in a row for a host, template and size whose "
                  "builds are paused (the conductor retries at retry_at, hosts API).",
                  "# TYPE sandredu_warm_build_failures gauge"]
        for h in db.host_list(ctx):
            for key, st in sorted((h.get("warm_backoff") or {}).items()):
                tid, _, size = key.rpartition(":")
                lines.append(f'sandredu_warm_build_failures{{host="{esc(h["name"])}",template="{esc(tid)}",'
                             f'size="{esc(size)}"}} {int(st.get("failures", 0))}')
        n_templates = sum(1 for t in db.template_list(ctx) if t.get("status") != "deleted")
        lines += ["# HELP sandredu_templates Templates that are not deleted.", "# TYPE sandredu_templates gauge",
                  f"sandredu_templates {n_templates}"]
        resp = webob.Response(status=200, body=("\n".join(lines) + "\n").encode())
        resp.content_type = "text/plain"
        resp.charset = "utf-8"
        return resp

    def host_list(self, req, ctx):
        policy.authorize(ctx, "sandredu:host:list")
        hosts = db.host_list(ctx)
        warm = db.warm_counts(ctx, statuses=("warm",))
        building = db.warm_counts(ctx, statuses=("building",))
        running: dict[str, int] = {}
        for sb in db.sandbox_list(ctx, statuses=["running", "paused", "suspended", "claiming"]):
            running[sb["host"]] = running.get(sb["host"], 0) + 1
        # warm VMs already on projects' networks ([seam] warm_on_networks), which `warm` leaves out: ready and building
        on_nets: dict[str, dict[str, int]] = {}
        for r in db.warm_network_rows(ctx):
            per = on_nets.setdefault(r["host"], {"ready": 0, "building": 0})
            per["ready" if r["status"] == "warm" else "building"] += 1
        for h in hosts:
            h["warm"] = {f"{t}:{c}c{m}m": n for (hh, t, c, m), n in warm.items() if hh == h["name"]}
            h["warm_building"] = {f"{t}:{c}c{m}m": n for (hh, t, c, m), n in building.items() if hh == h["name"]}
            h["warm_on_networks"] = on_nets.get(h["name"], {"ready": 0, "building": 0})
            h["sandboxes"] = running.get(h["name"], 0)   # a drained host shows 0 here
            # its state filesystem as its last report read it (total, used and free bytes), for alerts before it fills;
            # null from an agent before 2026-11-21. Kept in the report's capacity: no new column
            cap = h.get("capacity")
            if isinstance(cap, dict):
                cap = dict(cap)
                h["state_disk"] = cap.pop("state_disk", None)
                # sandboxes saved for the host's maintenance and not restored yet, and whether its agent refuses new
                # ones meanwhile (decision D20); null from an agent before it
                h["saved_sandboxes"] = cap.pop("saved_sandboxes", None)
                h["maintenance"] = cap.pop("maintenance", None)
                h["capacity"] = cap
            else:
                h["state_disk"] = h["saved_sandboxes"] = h["maintenance"] = None
        return _json(200, {"hosts": hosts})

    def host_update(self, req, ctx, name):
        """PATCH {"disabled": true|false}. Disabling drains a host: no new placements or warm VMs, its warm VMs are
        trimmed by the conductor's next warm plan, running sandboxes stay until they end (docs/kolla.md, Q11)."""
        policy.authorize(ctx, "sandredu:host:update")
        body = self._body(req)
        if set(body) - {"disabled"} or not isinstance(body.get("disabled"), bool):
            raise exception.Invalid(reason="body must be {\"disabled\": true|false}")
        h = db.host_update(ctx, name, {"disabled": body["disabled"]})
        hoststate.forget_up()            # this worker's warm claims see it at once, the others within 5 s
        LOG.info("host %s %s by %s", name, "disabled" if body["disabled"] else "enabled", ctx.user_id)
        try:
            # the warm planning trims a disabled host's warm VMs (and fills an enabled one) now, not at its next
            # interval: until then a create could still claim a warm VM there (the claim query stays index-only)
            self.conductor.kick_warm_plan(ctx)
        except Exception:  # noqa: BLE001
            LOG.warning("could not wake the warm planning after updating host %s", name, exc_info=True)
        return _json(200, {"host": h})


    # the longest a host action waits for its agent: a save writes the memory of every sandbox on the host
    HOST_ACTION_TIMEOUT_S = 3600

    def host_action(self, req, ctx, name):
        """POST {"action": "save", "wait_s": 30} or {"action": "restore", "force": false} (admin, decision D20: "Save and
        restore"). `save`: before the host's sandredu_vmm is recreated or the host is rebooted on purpose, every
        sandbox on it is written to the host's disk by its owner process, and no new one starts there until they are
        restored; the host must be disabled first (a sandbox placed there meanwhile would not be saved). `wait_s` (0
        to 600, 30 by default): how long commands and file calls already running may take to end. `restore`: after
        the maintenance (also done by the agent at its start, and by its report loop, once the host's vmm was
        recreated or the host rebooted); `force` restores under the same vmm (the maintenance did not happen). Both
        answer what each sandbox came to, and are safe to repeat."""
        policy.authorize(ctx, "sandredu:host:update")
        body = self._body(req)
        action = body.get("action")
        if action == "save":
            if set(body) - {"action", "wait_s"}:
                raise exception.Invalid(reason="save takes wait_s only")
            wait_s = _int(body.get("wait_s"), "wait_s", 0, 600)
            host = next((h for h in db.host_list(ctx) if h["name"] == name), None)
            if host is None:
                raise exception.NotFound(f"no host {name}")
            if not host.get("disabled"):
                raise exception.Conflict(reason=f"host {name} is enabled: disable it first (PATCH /v1/hosts/{name} "
                                                "{\"disabled\": true}), so that no sandbox lands there during its save")
            r = self.agent.save_sandboxes(ctx, name, wait_s=30 if wait_s is None else wait_s,
                                          timeout=self.HOST_ACTION_TIMEOUT_S)
        elif action == "restore":
            if set(body) - {"action", "force"} or not isinstance(body.get("force", False), bool):
                raise exception.Invalid(reason="restore takes force (true or false) only")
            r = self.agent.restore_sandboxes(ctx, name, force=bool(body.get("force")),
                                             timeout=self.HOST_ACTION_TIMEOUT_S)
        else:
            raise exception.Invalid(reason="action must be save or restore")
        LOG.warning("host %s: %s by %s: %s", name, action, ctx.user_id,
                    {k: (len(v) if isinstance(v, list) else v) for k, v in (r or {}).items()})
        return _json(200, {"action": action, "result": r})


def build_app(conductor=None, agent=None):
    """The WSGI pipeline: request id -> proxy headers -> body size limit -> health check -> keystone auth (unless
    noauth) -> API."""
    from oslo_middleware import healthcheck, http_proxy_to_wsgi, request_id, sizelimit

    api = API(conductor=conductor, agent=agent)

    def entered(environ, start_response):
        # the API's own entry: `pre`'s keystonemiddleware part ends here and its dispatch part begins (reqtimer)
        reqtimer.mark("api")
        return api(environ, start_response)
    app = entered
    if CONF.api.auth_strategy == "keystone":
        from keystonemiddleware import auth_token

        authed = auth_token.AuthProtocol(entered, {"oslo_config_config": CONF})

        def app(environ, start_response):
            # version discovery ("/", "/v1") answers without a token, as other OpenStack APIs do; it is also the
            # health check Kolla runs against the API
            if environ.get("REQUEST_METHOD") == "GET" and environ.get("PATH_INFO", "/").rstrip("/") in ("", "/v1"):
                return entered(environ, start_response)
            reqtimer.mark("auth")          # keystonemiddleware takes it from here (reqtimer's `auth` part)
            return authed(environ, start_response)
    # GET /healthcheck without a token, as other OpenStack APIs answer it. oslo.middleware's Healthcheck is an app
    # that services mount at /healthcheck with paste's urlmap; this is that mapping. [healthcheck] options apply,
    # for example backends = disable_by_file and disable_by_file_path, to take an API process out of a load balancer.
    hc = healthcheck.Healthcheck(None, {"oslo_config_config": CONF})
    api_app = app

    def app(environ, start_response):
        if environ.get("PATH_INFO", "").rstrip("/") == "/healthcheck":
            return hc(environ, start_response)
        return api_app(environ, start_response)
    app = sizelimit.RequestBodySizeLimiter(app, {"oslo_config_config": CONF})
    # oslo.middleware's default (112 KiB) is too small for file uploads; a body nobody reads is still refused before
    # it reaches the API (security review, finding 10). Operators set [oslo_middleware] max_request_body_size. The
    # middleware has registered the option by now (its module-level list is named differently across releases).
    CONF.set_default("max_request_body_size", MAX_REQUEST_BODY, group="oslo_middleware")
    app = http_proxy_to_wsgi.HTTPProxyToWSGI(app, {"oslo_config_config": CONF})
    app = request_id.RequestId(app)
    # outermost: every phase of a request, from the first middleware to its answer (reqtimer.py, 2 Dec 2026)
    reqtimer.install_db_hooks()
    app = reqtimer.middleware(app)
    quota.warm_up()
    api.warm_up()
    return app

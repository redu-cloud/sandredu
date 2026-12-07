"""Quotas through Keystone unified limits (oslo.limit), counted from sandredu's own database.

Resource names (registered limits on the `sandbox` service in Keystone): sandboxes, sandbox_vcpus,
sandbox_memory_mb, sandbox_disk_gb (scratch disk, added 2026-11-07: a claim could grow it without any check). [quota] driver switches enforcement: noop (the default) or unified_limits.

Cost on the create path. A new oslo.limit Enforcer per request costs Keystone calls for the enforcement model,
the endpoint and every limit (measured about 85 ms per create in the VM). Even one reused Enforcer with
cache=True still asks Keystone once per resource on every call when the project has no project limit, because
oslo.limit caches only limits that exist (code: oslo.limit@stable/2026.2:oslo_limit/limit.py:591-618; measured
about 40 ms per create). So this module keeps one Enforcer per process (cache off inside it) and caches each
project's effective limits (project limit, else registered default) itself:
- younger than `limits_cache_s`: used as is;
- older, however old: used as is while one background thread fetches fresh limits (no Keystone call on the request);
- never fetched in this process: fetched on the request.
Usage is always counted live from the database. A changed limit takes effect within about `limits_cache_s` of the next
request on every API process (that request itself still sees the old one). `limits_cache_s = 0` asks Keystone on every
create.
Until 2 Dec 2026 limits older than 10 x `limits_cache_s` were fetched on the request: on production each API process
(2 per controller) then paid 280 to 400 ms of Keystone calls on its first create after 10 quiet minutes, against 4 ms
from the cache (measured: redu's sandbox worker logs of 2 Dec 00:04 UTC, `checks_detail_ms.quota` 404.53, 282.92 and
3.91 on three creates 5 s apart). A lowered limit is the only thing a stale one can miss, for one create per process;
redu also refuses creates of accounts it no longer admits before they reach this API.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from oslo_config import cfg

from sandredu.common import exception, later
from sandredu.conf import CONF
from sandredu.db import api as db

LOG = logging.getLogger(__name__)

quota_opts = [
    cfg.StrOpt("driver", default="noop",
               choices=[("noop", "no quota checks"),
                        ("unified_limits", "oslo.limit against Keystone registered and project limits")],
               help="How sandbox creates are checked against quotas."),
    cfg.BoolOpt("recheck", default=True,
                help="Count the project's usage again after a create and undo the create when it is over a limit "
                     "(two creates that pass the check at the same moment can overrun it together), as Nova's "
                     "[quota] recheck_quota does. Costs one usage count, 2.4 ms per create measured in the test "
                     "cloud, so it runs only near the limit (recheck_headroom)."),
    cfg.IntOpt("recheck_headroom", default=10, min=0,
               help="Recheck only when, at the check, fewer than this many more creates of the same size would "
                    "still fit. More concurrent creates than this for one project can overrun its limit by the "
                    "difference. 0: always recheck."),
    cfg.IntOpt("limits_cache_s", default=60, min=0,
               help="Seconds an API process uses a project's cached limits before refreshing them in the "
                    "background. 0 asks Keystone on every create. Usage is always counted live."),
]
CONF.register_opts(quota_opts, group="quota")

RESOURCES = ("sandboxes", "sandbox_vcpus", "sandbox_memory_mb", "sandbox_disk_gb")
ENFORCER_MAX_AGE_S = 3600    # the enforcement model and endpoint are looked up again after this
_MAX_CACHED_PROJECTS = 10000

_lock = threading.Lock()
_ENFORCER = None
_ENFORCER_AT = 0.0
_LIMITS: dict[str, tuple[float, dict[str, int]]] = {}
_REFRESHING: set[str] = set()
_FETCH_LOCKS: dict[str, threading.Lock] = {}   # one synchronous fetch per project at a time (single flight)


def _usage_callback(project_id, resource_names):
    from sandredu.common import context

    usage = db.project_usage(context.get_admin_context(), project_id)
    return {r: usage.get(r, 0) for r in resource_names}


def _resolve_endpoint_id() -> str:
    """The Keystone endpoint id of this service ([oslo_limit] endpoint_service_type, _region_name, _interface), from
    the catalog of oslo.limit's own credentials."""
    from keystoneauth1 import loading as ks_loading

    c = CONF.oslo_limit
    auth = ks_loading.load_auth_from_conf_options(CONF, "oslo_limit")
    sess = ks_loading.load_session_from_conf_options(CONF, "oslo_limit", auth=auth)
    interface = (c.endpoint_interface or "public").replace("URL", "")
    found = auth.get_access(sess).service_catalog.get_endpoints(
        service_type=c.endpoint_service_type or "sandbox", interface=interface,
        region_name=c.endpoint_region_name)
    for eps in found.values():
        for ep in eps:
            if ep.get("id"):
                return ep["id"]
    raise ValueError(f"no {interface} endpoint of service type {c.endpoint_service_type} in region "
                     f"{c.endpoint_region_name} in the catalog")


def _new_enforcer():
    from oslo_limit import limit

    try:
        return limit.Enforcer(_usage_callback, cache=False)
    except TypeError as e:
        # oslo.limit 2.6.x (OpenStack 2025.1) finds the endpoint by service type with len() on what openstacksdk 4
        # returns, a generator ("object of type 'generator' has no len()", measured 2026-11-07 on the 2025.1
        # deploy); its lookup by endpoint_id works. Without an endpoint_id configured, find it here and retry.
        if "generator" not in str(e) or CONF.oslo_limit.endpoint_id:
            raise
        endpoint_id = _resolve_endpoint_id()
        LOG.info("oslo.limit: using endpoint %s found in the catalog ([oslo_limit] endpoint_id)", endpoint_id)
        CONF.set_override("endpoint_id", endpoint_id, group="oslo_limit")
        return limit.Enforcer(_usage_callback, cache=False)


_ENFORCER_REBUILDING = False
_BUILD_LOCK = threading.Lock()
ENFORCER_RETRY_S = 60.0      # after a failed rebuild, the old enforcer is used this long before the next try


def _enforcer():
    """The enforcer, built once per process (the warm-up builds it at start). Once it is ENFORCER_MAX_AGE_S old it is
    rebuilt in one background thread while requests go on using it (2 Dec 2026: rebuilt on the request, holding _lock,
    it cost the first create of each API process every hour 224 to 232 ms, measured on production at 16:23 UTC, the
    p90 of 30 creates' quota check 124 ms); only a process with none yet builds it on the request, once."""
    global _ENFORCER, _ENFORCER_REBUILDING
    with _lock:
        enf, at = _ENFORCER, _ENFORCER_AT
        start = enf is not None and time.monotonic() - at > ENFORCER_MAX_AGE_S and not _ENFORCER_REBUILDING
        if start:
            _ENFORCER_REBUILDING = True
    if enf is not None:
        if start:
            # once this request's answer is written (common/later.py), not while it runs
            later.soon(lambda: threading.Thread(target=_rebuild_enforcer, name="quota-enforcer", daemon=True).start(),
                       _rebuild_not_started)
        return enf
    with _BUILD_LOCK:                    # never held with _lock across Keystone round trips
        if _ENFORCER is None:
            built = _new_enforcer()
            with _lock:
                _set_enforcer(built, time.monotonic())
        return _ENFORCER


def _set_enforcer(enf, at: float) -> None:
    global _ENFORCER, _ENFORCER_AT
    _ENFORCER, _ENFORCER_AT = enf, at


def _rebuild_enforcer() -> None:
    global _ENFORCER_REBUILDING
    try:
        built = _new_enforcer()
        with _lock:
            _set_enforcer(built, time.monotonic())
    except Exception:
        LOG.warning("quota: rebuilding the enforcer failed; the one in use stays, tried again in %d s",
                    ENFORCER_RETRY_S, exc_info=True)
        with _lock:
            if _ENFORCER is not None:
                _set_enforcer(_ENFORCER, time.monotonic() - ENFORCER_MAX_AGE_S + ENFORCER_RETRY_S)
    finally:
        with _lock:
            _ENFORCER_REBUILDING = False


def _fetch(project_id: str) -> dict[str, int]:
    limits = dict(_enforcer().get_project_limits(project_id, RESOURCES))
    with _lock:
        if len(_LIMITS) >= _MAX_CACHED_PROJECTS and project_id not in _LIMITS:
            _LIMITS.clear()
        _LIMITS[project_id] = (time.monotonic(), limits)
    return limits


def _refresh(project_id: str) -> None:
    try:
        _fetch(project_id)
    except Exception:
        LOG.warning("quota: refreshing the limits of project %s failed; using cached values", project_id,
                    exc_info=True)
    finally:
        with _lock:
            _REFRESHING.discard(project_id)


def _project_limits(project_id: str) -> dict[str, int]:
    ttl = CONF.quota.limits_cache_s
    hit = _LIMITS.get(project_id)
    age = time.monotonic() - hit[0] if hit is not None else None
    if hit is None or ttl == 0:
        if ttl == 0:
            return _fetch(project_id)
        with _lock:
            flight = _FETCH_LOCKS.setdefault(project_id, threading.Lock())
        with flight:
            # a concurrent request may have fetched while this one waited (a burst on a cold cache: measured 10
            # creates at once fetching the same limits, checks 644 ms median, RUNLOG 03:30)
            hit = _LIMITS.get(project_id)
            if hit is not None and time.monotonic() - hit[0] <= ttl:
                return hit[1]
            return _fetch(project_id)
    if age > ttl:
        with _lock:
            start = project_id not in _REFRESHING
            _REFRESHING.add(project_id)
        if start:
            # once this request's answer is written (common/later.py), not while it runs
            later.soon(lambda: threading.Thread(target=_refresh, args=(project_id,), name="quota-refresh",
                                                daemon=True).start(), lambda: _refresh_not_started(project_id))
    return hit[1]


def _rebuild_not_started() -> None:
    """No thread for the enforcer's rebuild: the next request starts one."""
    global _ENFORCER_REBUILDING
    with _lock:
        _ENFORCER_REBUILDING = False


def _refresh_not_started(project_id: str) -> None:
    """No thread for a project's limits: the next request starts one."""
    with _lock:
        _REFRESHING.discard(project_id)


def warm_up() -> None:
    """Build the enforcer (Keystone session, token, model, endpoint) in the background at process start, so the
    first create does not pay for it (measured up to 485 ms on a worker's first create)."""
    if CONF.quota.driver != "unified_limits":
        return

    def run():
        try:
            _enforcer()
        except Exception:
            LOG.warning("quota: enforcer warm-up failed; the first create will retry", exc_info=True)

    threading.Thread(target=run, name="quota-warm-up", daemon=True).start()


# A new API process caches the limits of the projects active in the last WARM_UP_DAYS days, at most WARM_UP_PROJECTS,
# the most recent first (API.warm_up, 2 Dec 2026): 9 projects on production that day.
WARM_UP_DAYS = 7
WARM_UP_PROJECTS = 20


def prefetch(project_ids: list[str]) -> int:
    """Fetch these projects' limits into this process's cache, one at a time, each under its project's fetch lock (a
    create of that project meanwhile waits for it instead of fetching too); a project cached already is skipped.
    Returns how many were fetched. For the API's warm-up at process start: measured 2 Dec 2026 on production right
    after the API processes restarted (a reconfigure, 14:1x UTC), 12 of 24 creates in bursts of 8 (the first of the
    project in each process, and those waiting for it) spent 130 to 240 ms in this fetch."""
    if CONF.quota.driver != "unified_limits" or not CONF.quota.limits_cache_s:
        return 0
    n = 0
    for project_id in project_ids[:WARM_UP_PROJECTS]:
        with _lock:
            flight = _FETCH_LOCKS.setdefault(project_id, threading.Lock())
        with flight:
            if project_id in _LIMITS:
                continue
            try:
                _fetch(project_id)
                n += 1
            except Exception:
                LOG.warning("quota: prefetching the limits of project %s failed; its first create fetches them",
                            project_id, exc_info=True)
    return n


def reset_cache() -> None:
    global _ENFORCER, _ENFORCER_REBUILDING
    with _lock:
        _ENFORCER = None
        _ENFORCER_REBUILDING = False
        _LIMITS.clear()
        _REFRESHING.clear()
        _FETCH_LOCKS.clear()


def recheck(ctx, project_id: str, headroom: Optional[int] = None) -> None:
    """After a create: is the project still within its limits, counting what it now has? Two creates that both
    passed enforce() at the same moment can overrun a limit together; the API rechecks after the claim and undoes
    its own create when over, as Nova does with [quota] recheck_quota (issue #6)."""
    if not will_recheck(headroom):
        return
    _check(ctx, project_id, {"sandboxes": 0, "sandbox_vcpus": 0, "sandbox_memory_mb": 0, "sandbox_disk_gb": 0})


def will_recheck(headroom: Optional[int] = None) -> bool:
    """Whether recheck() with this headroom counts again (and may undo the create): off with [quota] recheck, and not
    for a create far from every limit at its check (concurrent creates cannot reach it). A create's first command runs
    inside its claim only when no recheck follows (common/firstexec.py), so that it never runs in a sandbox the
    recheck then deletes."""
    if not CONF.quota.recheck or CONF.quota.driver != "unified_limits":
        return False            # nothing is counted again (_check checks only unified limits)
    return not (headroom is not None and CONF.quota.recheck_headroom and headroom >= CONF.quota.recheck_headroom)


def enforce(ctx, project_id: str, vcpus: int, memory_mb: int, disk_gb: int = 0) -> Optional[int]:
    """Refuse a create over a limit. Returns how many more creates of this size would still fit after it (None:
    unlimited or not counted), which recheck() uses to skip itself far from the limits."""
    return _check(ctx, project_id, {"sandboxes": 1, "sandbox_vcpus": vcpus, "sandbox_memory_mb": memory_mb,
                                    "sandbox_disk_gb": disk_gb or 0})


def enforce_growth(ctx, project_id: str, vcpus: int, memory_mb: int) -> None:
    """Refuse a resize (docs/elastic.md) that would take a project over its vCPU or memory limit: only what it grows
    by counts, and no sandbox more."""
    deltas = {k: v for k, v in (("sandbox_vcpus", vcpus), ("sandbox_memory_mb", memory_mb)) if v > 0}
    if deltas:
        _check(ctx, project_id, deltas)


def recheck_growth(ctx, project_id: str, grown: list[str]) -> None:
    """After a resize wrote its larger size to the row: is the project still within its limits for what grew
    (`grown`: sandbox_vcpus, sandbox_memory_mb), counting it? Two resizes (or a resize and a create) that both passed
    their checks at the same moment can overrun a limit together (review of e30ca54); the API undoes its own growth
    when over. Only what grew (second review: a project over its memory limit was refused a vCPU growth). Off with
    [quota] recheck."""
    if CONF.quota.recheck and grown:
        _check(ctx, project_id, {k: 0 for k in grown})


class ClaimCheck:
    """A create's quota check, run by its warm claim's transaction on the usage that transaction counts
    (db.sandbox_claim_warm's usage_check): the same comparison as enforce(), with the limits read before the claim, so no
    Keystone call is ever made with a database transaction open. `ran` says whether a claim ran it; `room` is what
    enforce() returns (recheck() takes it). A create that tried no warm claim calls run_apart() before it builds
    anything."""

    def __init__(self, project_id: str, limits: dict[str, int], deltas: dict[str, int]):
        self.project_id = project_id
        self.limits = limits
        self.deltas = deltas
        self.ran = False
        self.room: Optional[int] = None

    def __call__(self, usage: dict[str, int]) -> None:
        self.ran = True
        self.room = _compare(self.project_id, self.limits, usage, self.deltas)

    def run_apart(self) -> Optional[int]:
        """The check with the usage counted on its own (db.project_usage), for a create that took no warm claim."""
        self(_usage_callback(self.project_id, sorted(self.deltas)))
        return self.room


def claim_check(ctx, project_id: str, vcpus: int, memory_mb: int, disk_gb: int = 0) -> Optional[ClaimCheck]:
    """A create's quota check for its warm claim to run (ClaimCheck), with the project's limits fetched now (cached as
    enforce() caches them). None where this module checks nothing (driver noop) or where oslo.limit must count itself
    (an enforcement model other than flat, which also checks the parent project): then call enforce() as before."""
    if CONF.quota.driver != "unified_limits":
        return None
    if getattr(_enforcer().model, "name", None) != "flat":
        return None
    deltas = {"sandboxes": 1, "sandbox_vcpus": vcpus, "sandbox_memory_mb": memory_mb, "sandbox_disk_gb": disk_gb or 0}
    return ClaimCheck(project_id, _project_limits(project_id), deltas)


def _check(ctx, project_id: str, deltas: dict[str, int]) -> Optional[int]:
    if CONF.quota.driver != "unified_limits":
        return None
    from oslo_limit import exception as limit_exc

    enforcer = _enforcer()
    if getattr(enforcer.model, "name", None) != "flat":
        # strict-two-level also checks the parent project: left to oslo.limit, uncached.
        try:
            enforcer.enforce(project_id, deltas)
        except limit_exc.ProjectOverLimit as e:
            raise exception.QuotaExceeded(reason=str(e))
        return 0                # no usage seen here: always recheck

    return _compare(project_id, _project_limits(project_id), _usage_callback(project_id, sorted(deltas)), deltas)


def _compare(project_id: str, limits: dict[str, int], usage: dict[str, int], deltas: dict[str, int]) -> Optional[int]:
    """QuotaExceeded when usage plus deltas passes a limit (as oslo.limit says it); else how many more creates of these
    deltas would still fit after this one (None: no limit counted)."""
    from oslo_limit import exception as limit_exc

    over = []
    room: Optional[int] = None
    for name in sorted(deltas):
        limit = int(limits.get(name, 0))  # no registered limit counts as 0, as in oslo.limit
        if limit < 0:  # -1 is unlimited in Keystone unified limits
            continue
        if int(usage[name]) + deltas[name] > limit:
            over.append(limit_exc.OverLimitInfo(name, limit, int(usage[name]), deltas[name]))
        elif deltas[name] > 0:
            left = (limit - int(usage[name]) - deltas[name]) // deltas[name]
            room = left if room is None else min(room, left)
    if over:
        raise exception.QuotaExceeded(reason=str(limit_exc.ProjectOverLimit(project_id, over)))
    return room

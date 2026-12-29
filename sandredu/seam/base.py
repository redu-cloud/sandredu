"""The decision seam (decision D4 and proposal P6 in docs/decisions.md).

Every decision about SIZE, PLACEMENT and WARM machines goes through one object implementing `DecisionSeam`.
Nothing else in sandredu chooses a size, a host or a warm set. The open-source default (`default`) is plain rules
from config. redu's closed model is an out-of-tree plugin registered in the `sandredu.seam` stevedore namespace;
it sees the same inputs and returns the same outputs, and `observe()` gives it every outcome to learn from.

Capacity truth stays in Placement: the seam ranks the candidates Placement returns, it cannot invent capacity.
"""

from __future__ import annotations

import abc
import dataclasses
from typing import Any, Optional


@dataclasses.dataclass
class SandboxRequest:
    project_id: str
    user_id: str
    template: dict[str, Any]
    vcpus: Optional[int] = None          # what the caller asked for, if anything
    memory_mb: Optional[int] = None
    disk_gb: Optional[int] = None
    network_id: Optional[str] = None
    timeout_s: Optional[int] = None          # seconds; 0: no end (decision D20); None: the default
    signals: dict[str, Any] = dataclasses.field(default_factory=dict)   # free-form hints from the caller
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class SizeDecision:
    vcpus: int
    memory_mb: int
    disk_gb: int
    engine: str
    reason: str = ""


@dataclasses.dataclass
class HostCandidate:
    host: str
    allocation_request: dict[str, Any]     # from Placement GET /allocation_candidates
    summary: dict[str, Any]                # provider summaries of the host's tree (free capacity)
    warm: int = 0                          # warm VMs of this shape on the host


@dataclasses.dataclass
class PlaceDecision:
    hosts: list[str]                       # in order of preference; the first that claims wins
    reason: str = ""
    # the order goes by the CPU a sandbox gets on each host ([seam] place_by_cpu), so creates of the same moment may change it
    # among themselves; False: it is taken as it is
    by_cpu: bool = False


@dataclasses.dataclass
class WarmTarget:
    host: str
    template_id: str
    vcpus: int
    memory_mb: int
    count: int
    reason: str = ""
    # A set already plugged into a project's own network ([seam] warm_on_networks, docs/warm-networks.md section 11):
    # that network, the project its VMs are built for (their ports are in it) and the security group ids their ports
    # carry, sorted (None: the project's default group). All three None on the sandbox network's sets.
    network_id: Optional[str] = None
    project_id: Optional[str] = None
    groups: Optional[tuple[str, ...]] = None


@dataclasses.dataclass
class CloudView:
    """What the conductor knows when it asks the seam."""

    hosts: list[dict[str, Any]]
    templates: list[dict[str, Any]]
    warm: dict[tuple[str, str, int, int], int]     # (host, template_id, vcpus, memory_mb) -> warm count
    # template_id -> warm claims, and cold creates, of the template's own size on the default network over the last
    # [seam] warm_window_s: filled for warm planning only, with [seam] warm_max_per_template set or another seam
    # driver (empty otherwise and in the views of creates)
    recent_claims: dict[str, int] = dataclasses.field(default_factory=dict)
    recent_misses: dict[str, int] = dataclasses.field(default_factory=dict)
    # (host, template_id, vcpus, memory_mb) -> warm VMs ready (`warm` counts those being built too); filled with
    # the counts above
    ready: Optional[dict[tuple[str, str, int, int], int]] = None
    # [seam] warm_on_networks, filled for warm planning only with it on: db.network_demand (per project and network
    # with a live sandbox there, its most recent create there in the window), and the warm VMs on projects' networks,
    # ready and being built, by db.net_warm_key (host, template_id, vcpus, memory_mb, project, network, groups key)
    network_demand: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    network_warm: dict[tuple, int] = dataclasses.field(default_factory=dict)
    # with [seam] place_by_cpu: host -> (vCPUs of the sandboxes running there, of those among them started a moment ago);
    # db.host_vcpus. None: not by CPU (a host that is up and enabled does not say what its CPUs do)
    load: Optional[dict[str, tuple[int, int]]] = None
    # creates from a snapshot only: the hosts that copy its whole disk for each sandbox, since their disks share no blocks
    # (capacity.shared_disks): seconds of their disk instead of milliseconds
    whole_copy: frozenset[str] = frozenset()
    # creates from a template only: the hosts that have it ready to start from at this size (hoststate.has_template). On
    # another one the first start boots its guest, after the image was downloaded if need be: seconds, once per host
    template_on: frozenset[str] = frozenset()
    # warm planning only: (host, template_id, vcpus, memory_mb) of warm VMs that found no room there a moment ago
    no_room: frozenset[tuple[str, str, int, int]] = frozenset()


def min_memory_mb() -> int:
    """The cloud's smallest sandbox in MiB ([seam] min_memory_mb; 0, none). Applied around every seam driver."""
    from sandredu.conf import CONF

    return int(CONF.seam.min_memory_mb or 0)


def effective_template(template: dict[str, Any]) -> dict[str, Any]:
    """A template as the seam sees it: its own size, but never under the cloud's smallest sandbox, so that its
    default size, its warm targets and the creates counted as its own size are all at least that (the template's row
    keeps its own size)."""
    floor = min_memory_mb()
    if floor and int(template.get("memory_mb") or 0) < floor:
        return {**template, "memory_mb": floor}
    return template


def at_least(size: SizeDecision) -> SizeDecision:
    """A size decision raised to the cloud's smallest sandbox, whatever the request or the driver said."""
    floor = min_memory_mb()
    if floor and size.memory_mb < floor:
        why = f"raised to the smallest sandbox, {floor} MiB"
        return dataclasses.replace(size, memory_mb=floor, reason=f"{size.reason}; {why}" if size.reason else why)
    return size


def targets_at_least(targets: list[WarmTarget]) -> list[WarmTarget]:
    """Warm targets raised to the cloud's smallest sandbox (a driver that named a smaller size): two targets that
    become one shape on one host are summed."""
    floor = min_memory_mb()
    if not floor:
        return targets
    out: dict[tuple, WarmTarget] = {}
    for t in targets:
        if t.memory_mb < floor:
            t = dataclasses.replace(t, memory_mb=floor)
        # a set on a project's network is its own set, never summed with the sandbox network's of that shape
        key = (t.host, t.template_id, t.vcpus, t.memory_mb, t.network_id, t.project_id, t.groups)
        out[key] = dataclasses.replace(out[key], count=out[key].count + t.count) if key in out else t
    return list(out.values())


def preplug_capable(host: dict[str, Any]) -> bool:
    """Whether a host's agent builds warm VMs on projects' networks and hands one only to a claim of its project that
    asks for it ([seam] warm_on_networks): it reports `warm_on_networks` in its capacity."""
    return (host.get("capacity") or {}).get("warm_on_networks") is True


def network_targets(view: CloudView) -> list[WarmTarget]:
    """[seam] warm_on_networks (docs/warm-networks.md, section 11): warm VMs already plugged into a project's own
    network, rules from config whatever the seam driver. For each entry of view.network_demand (a project with a live
    sandbox on a network that is not the sandbox network, and a create there within [seam] warm_window_s): the
    template, size and groups made there most often, [seam] warm_per_network VMs in all, on hosts that are enabled, up, hold
    the template's engine and report `warm_on_networks`, never more than [seam] warm_network_max_per_host such VMs on a
    host nor [seam] warm_network_max_per_project for one project, and only at the template's own size (the seam's view
    of it): such VMs are never billed and never count against the project's quota (security review of 2 Dec 2026,
    finding 1). A set's VMs stay on the hosts they are on (no rebuild to spread them); the rest go one per host, to the
    hosts with fewest of this set, then fewest in all, then the least busy one, and last to one that lacks the CPU for
    such a sandbox (a claim leaves its VM there: hoststate.ByCpu). Busier sets choose first."""
    from sandredu.common import hostcpu
    from sandredu.common.hoststate import host_is_up
    from sandredu.conf import CONF
    from sandredu.db.api import groups_key

    per_set = int(CONF.seam.warm_per_network or 0)
    per_host = int(CONF.seam.warm_network_max_per_host or 0)
    per_project = int(CONF.seam.warm_network_max_per_project or 0)
    if not CONF.seam.warm_on_networks or per_set <= 0 or per_host <= 0 or per_project <= 0 \
            or not view.network_demand:
        return []
    projects: dict[str, int] = {}                  # VMs of the targets given out so far, per project
    templates = {t["id"]: t for t in view.templates}
    hosts = [h for h in view.hosts if not h.get("disabled") and host_is_up(h) and preplug_capable(h)]
    load = {h["name"]: 0 for h in hosts}           # VMs of the targets given out so far, per host
    out: list[WarmTarget] = []
    for d in sorted(view.network_demand, key=lambda d: (-int(d.get("creates") or 0), str(d.get("project_id")),
                                                        str(d.get("network_id")))):
        t = templates.get(d.get("template_id"))
        if t is None or t.get("status") != "active" or not d.get("project_id") or not d.get("network_id"):
            continue
        if (int(d["vcpus"]), int(d["memory_mb"])) != (int(t.get("vcpus") or 0), int(t.get("memory_mb") or 0)):
            continue                                # only the template's own size (finding 1 above)
        room = per_project - projects.get(d["project_id"], 0)
        if room <= 0:
            continue
        engine = t.get("engine", "firecracker")
        mine = [h["name"] for h in hosts if engine in (h.get("engines") or [])]
        if not mine:
            continue
        cpu = {}                                    # whether such a sandbox lacks CPU there, and how busy the host then is
        for h in hosts:
            got = hostcpu.after(h, view.load.get(h["name"], (0, 0)), int(d["vcpus"])) if view.load is not None else None
            cpu[h["name"]] = (got[0] >= hostcpu.LACKS, round(got[1], 2)) if got else (False, 0.0)
        raw = d.get("groups")
        groups = None if raw is None else tuple(sorted(str(g) for g in raw))
        gk = groups_key(None if raw is None else list(raw))
        shape = (d["template_id"], int(d["vcpus"]), int(d["memory_mb"]), d["project_id"], d["network_id"], gk)
        here = {k[0]: n for k, n in view.network_warm.items() if tuple(k[1:]) == shape and n > 0}
        counts: dict[str, int] = {}
        want = min(per_set, room)
        for host, n in sorted(here.items(), key=lambda kv: (-kv[1], kv[0])):
            if host not in load:
                continue
            k = min(n, want - sum(counts.values()), per_host - load[host])
            if k > 0:
                counts[host] = k
                load[host] += k
        while sum(counts.values()) < want:
            free = [h for h in mine if load[h] < per_host]
            if not free:
                break
            h = min(free, key=lambda h: (cpu[h][0], counts.get(h, 0), load[h], cpu[h][1], h))
            counts[h] = counts.get(h, 0) + 1
            load[h] += 1
        projects[d["project_id"]] = projects.get(d["project_id"], 0) + sum(counts.values())
        reason = (f"network {d['network_id']} of project {d['project_id']}: {int(d.get('creates') or 0)} creates "
                  f"there in {CONF.seam.warm_window_s} s")
        for h, n in sorted(counts.items()):
            out.append(WarmTarget(host=h, template_id=d["template_id"], vcpus=int(d["vcpus"]),
                                  memory_mb=int(d["memory_mb"]), count=n, reason=reason,
                                  network_id=d["network_id"], project_id=d["project_id"], groups=groups))
    return out


class DecisionSeam(abc.ABC):
    """The one place size, placement and warm-set decisions are made."""

    @abc.abstractmethod
    def size(self, request: SandboxRequest, view: CloudView) -> SizeDecision:
        """Resources and engine for this request."""

    @abc.abstractmethod
    def place(self, request: SandboxRequest, size: SizeDecision, candidates: list[HostCandidate],
              view: CloudView) -> PlaceDecision:
        """Order the hosts Placement says can fit `size`."""

    @abc.abstractmethod
    def warm_targets(self, view: CloudView) -> list[WarmTarget]:
        """How many restored, paused VMs to keep, of which shape, on which host."""

    def observe(self, event: dict[str, Any]) -> None:
        """Outcome feedback (claims, warm hits and misses, durations, deletes). Default: ignore."""
        return None

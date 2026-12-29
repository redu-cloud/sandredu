"""The open-source default seam: plain rules from config, no prediction."""

from __future__ import annotations

from typing import Any

from sandredu.common import hostcpu
from sandredu.conf import CONF
from sandredu.seam import base


class DefaultSeam(base.DecisionSeam):
    def size(self, request: base.SandboxRequest, view: base.CloudView) -> base.SizeDecision:
        t = request.template
        vcpus = request.vcpus or t.get("vcpus") or CONF.seam.default_vcpus
        mem = request.memory_mb or t.get("memory_mb") or CONF.seam.default_memory_mb
        disk = request.disk_gb or t.get("disk_gb") or CONF.seam.default_disk_gb
        how = "requested" if request.vcpus or request.memory_mb else "template default"
        return base.SizeDecision(vcpus=vcpus, memory_mb=mem, disk_gb=disk, engine=t.get("engine", "firecracker"),
                                 reason=how)

    def place(self, request, size, candidates, view) -> base.PlaceDecision:
        # With [seam] place_by_cpu, by the CPU it gets on each host (hostcpu.rank), then the most free memory. Without it, one
        # that holds a warm VM of this shape (its template is ready there), then the most free memory.
        def free_mem(c: base.HostCandidate) -> int:
            best = 0
            for s in c.summary.values():
                r = s.get("resources", {}).get("MEMORY_MB") or s.get("resources", {}).get("CUSTOM_SANDREDU_MEMORY_MB")
                if r:
                    best = max(best, r["capacity"] - r["used"])
            return best

        how: dict[str, Any] = {}
        if CONF.seam.place_by_cpu and view is not None and view.load is not None:
            hosts = {h["name"]: h for h in view.hosts}
            how = {c.host: hostcpu.rank(hosts.get(c.host) or {}, view.load.get(c.host, (0, 0)), size.vcpus,
                                        c.host in view.whole_copy, c.host in view.template_on) for c in candidates}
        by_cpu = bool(how) and None not in how.values()      # one that does not say (an older agent): none is judged by it
        ordered = sorted(candidates, key=lambda c: (how[c.host] if by_cpu else -min(c.warm, 1), -free_mem(c), c.host))
        return base.PlaceDecision(hosts=[c.host for c in ordered],
                                  reason="where it gets its CPU, then most free memory" if by_cpu else
                                  "warm first, then most free memory", by_cpu=by_cpu)

    def warm_targets(self, view: base.CloudView) -> list[base.WarmTarget]:
        out = []
        hosts = [h for h in view.hosts if not h.get("disabled")]
        cap = CONF.seam.warm_max_per_template
        for t in view.templates:
            engine = t.get("engine", "firecracker")
            if t.get("status") != "active":
                continue
            mine = [h for h in hosts if engine in (h.get("engines") or [])]
            fixed = int((t.get("extra") or {}).get("warm", CONF.seam.warm_per_template))
            shares, reason, demand = {}, "warm_per_template", 0
            if cap > fixed and mine:
                shares, reason, demand = self._from_demand(view, t, mine, fixed, cap)
            for h in mine:
                n = shares.get(h["name"], fixed)
                if demand:
                    key = (h["name"], t["id"], t["vcpus"], t["memory_mb"])
                    have = view.warm.get(key, 0)
                    target = n
                    if target < have <= min(target + 1, cap):
                        n = have             # a dead band: a load near a step would build and trim a VM by turns
                    # at most two more than are ready: builds in flight count in `have` (each is an agent thread)
                    ready = view.ready.get(key, 0) if view.ready is not None else have
                    n = max(fixed, min(n, max(have, ready + 2) if n > have else n))
                out.append(base.WarmTarget(host=h["name"], template_id=t["id"], vcpus=t["vcpus"],
                                           memory_mb=t["memory_mb"], count=n, reason=reason))
        # warm VMs already on projects' own networks ([seam] warm_on_networks; none with it off)
        return out + base.network_targets(view)

    @staticmethod
    def _from_demand(view: base.CloudView, t: dict, mine: list[dict], fixed: int,
                     cap: int) -> tuple[dict[str, int], str, int]:
        """P21: (count per up host by name, reason, demand). The template's load over the hosts that hold it (its creates per second over the window, warm claims
        and cold creates of its own size and network alike, so the size does not swing with its own effect on the
        misses, times the refill time), the fewest warm VMs in all whose Erlang loss stays within the cold share asked
        for (a claim takes a warm VM on any of them), shared out per host: where it does not come out even, one more on the
        hosts a sandbox of it should go to (_best_first). Hosts that are down take none: their share would go to waste."""
        from sandredu.common.hoststate import host_is_up

        up = [h for h in mine if host_is_up(h)] or mine
        demand = view.recent_claims.get(t["id"], 0) + view.recent_misses.get(t["id"], 0)
        load = demand / CONF.seam.warm_window_s * CONF.seam.warm_refill_s
        total = warm_for(load, CONF.seam.warm_cold_share, cap * len(up))
        # shared out exactly: rounded up on every host, one create put a warm VM on each of ten hosts where the pooled
        # need was one (second look at the review of P21)
        each, extra = divmod(total, len(up))
        shares = {h["name"]: max(fixed, min(cap, each + (i < extra)))
                  for i, h in enumerate(DefaultSeam._best_first(view, t, up))}
        if all(v <= fixed for v in shares.values()):
            return {}, "warm_per_template", demand
        return shares, (f"demand: {demand} creates in {CONF.seam.warm_window_s} s, load {load:.2f} over {len(up)} "
                        f"hosts, at most {CONF.seam.warm_cold_share:.0%} cold"), demand

    @staticmethod
    def _best_first(view: base.CloudView, t: dict, hosts: list[dict]) -> list[dict]:
        """Where the next warm VM of a set that grows with demand goes, ordered as place() orders them: a create takes the
        warm VM there is, so that VM's host is its host. (By name, as before, eight sandboxes made one after the other all
        ran on the first one.) A host that has such a VM keeps it while there is a core each, so that a set does not wander,
        and one where a VM found no room a moment ago comes last. By name while a host does not say what its CPUs do."""
        how = {h["name"]: hostcpu.rank(h, view.load.get(h["name"], (0, 0)), t["vcpus"]) if view.load is not None else None
               for h in hosts}
        by_cpu = None not in how.values()

        def key(h: dict) -> tuple:
            vm = (h["name"], t["id"], t["vcpus"], t["memory_mb"])
            lacks, _, crowded, _, busy = how[h["name"]] if by_cpu else (0.0, False, 0.0, False, 0.0)
            return vm in view.no_room, lacks, crowded, -view.warm.get(vm, 0), busy, h["name"]
        return sorted(hosts, key=key)


def erlang_b(servers: int, load: float) -> float:
    """Erlang's loss formula: the share of arrivals that find all `servers` busy at offered `load` (arrivals per
    second times the holding time). Here: the share of creates that find no warm VM when `servers` warm VMs each take
    the refill time to come back after a claim."""
    b = 1.0
    for k in range(1, servers + 1):
        b = load * b / (k + load * b)
    return b


def warm_for(load: float, cold_share: float, cap: int) -> int:
    """The fewest warm VMs (at most `cap`) whose Erlang loss at `load` is within `cold_share`; none for no load
    (Erlang's B(0, 0) is 1, which asked a VM of a template set to --warm 0 that nothing creates: review of P21)."""
    if load <= 0:
        return 0
    n = 0
    while n < cap and erlang_b(n, load) > cold_share:
        n += 1
    return n


"""The open-source default seam: plain rules from config, no prediction."""

from __future__ import annotations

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
        # Prefer hosts holding a warm VM of this shape (a claim is a resume), then the most free memory.
        def free_mem(c: base.HostCandidate) -> int:
            best = 0
            for s in c.summary.values():
                r = s.get("resources", {}).get("MEMORY_MB") or s.get("resources", {}).get("CUSTOM_SANDREDU_MEMORY_MB")
                if r:
                    best = max(best, r["capacity"] - r["used"])
            return best

        ordered = sorted(candidates, key=lambda c: (-min(c.warm, 1), -free_mem(c), c.host))
        return base.PlaceDecision(hosts=[c.host for c in ordered], reason="warm first, then most free memory")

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
        for (a claim takes a warm VM on any of them), shared out per host. Hosts that are down take none: their share
        would go to waste."""
        from sandredu.common.hoststate import host_is_up

        up = [h for h in mine if host_is_up(h)] or mine
        demand = view.recent_claims.get(t["id"], 0) + view.recent_misses.get(t["id"], 0)
        load = demand / CONF.seam.warm_window_s * CONF.seam.warm_refill_s
        total = warm_for(load, CONF.seam.warm_cold_share, cap * len(up))
        # shared out exactly, the first hosts in name order one more: rounded up on every host, one create put a
        # warm VM on each of ten hosts where the pooled need was one (second look at the review of P21)
        each, extra = divmod(total, len(up))
        shares = {h["name"]: max(fixed, min(cap, each + (i < extra)))
                  for i, h in enumerate(sorted(up, key=lambda h: h["name"]))}
        if all(v <= fixed for v in shares.values()):
            return {}, "warm_per_template", demand
        return shares, (f"demand: {demand} creates in {CONF.seam.warm_window_s} s, load {load:.2f} over {len(up)} "
                        f"hosts, at most {CONF.seam.warm_cold_share:.0%} cold"), demand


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


"""Host selection: Placement says who CAN fit the sandbox, the seam says who SHOULD get it."""

from __future__ import annotations

from typing import Any, Optional

from sandredu.common import exception
from sandredu.common.hoststate import host_is_up  # noqa: F401  (also imported from here by the API and conductor)
from sandredu.placement import client as pclient
from sandredu.seam import base as seam_base


class Scheduler:
    def __init__(self, placement: pclient.PlacementClient, seam: seam_base.DecisionSeam):
        self.placement = placement
        self.seam = seam
        self._mode_traits = False           # the capacity mode traits exist in Placement

    def candidates(self, size: seam_base.SizeDecision, hosts: list[dict[str, Any]],
                   warm: dict[tuple[str, str, int, int], int], template_id: str) -> list[seam_base.HostCandidate]:
        # one query per capacity mode the usable hosts report, each mapped only to hosts of that mode: a request for
        # Nova's VCPU and MEMORY_MB never offered a host in dedicated mode, and one in partition mode matched it with
        # the wrong classes (issue #21). A cloud with one mode, the usual case, makes one query.
        by_mode: dict[str, dict[str, dict[str, Any]]] = {}
        for h in hosts:
            if h.get("sandredu_rp_uuid") and not h.get("disabled") and host_is_up(h):
                by_mode.setdefault(pclient.host_mode(h), {})[h["sandredu_rp_uuid"]] = h
        mixed = len(by_mode) > 1
        if mixed and not self._mode_traits:
            # each query then forbids the other modes' traits, and Placement answers 400 to a trait it does not know
            # (code: placement@f4a89d38:placement/objects/research_context.py:111-113); an agent makes its own only
            self.placement.ensure_traits([pclient.mode_trait(m) for m in pclient.MODES])
            self._mode_traits = True
        out: dict[str, seam_base.HostCandidate] = {}
        for mode, child_to_host in sorted(by_mode.items()):
            others = tuple(m for m in pclient.MODES if m != mode) if mixed else ()
            # a question about one host (warm planning asks so) stays in its tree, whatever Placement's limit. Named
            # by the child's UUID as this process computes it: any provider names its tree (placement@f4a89d38:
            # placement/lib.py:72-73), and the root the agent reported can be stale (a child is never moved to a new
            # parent) or not a UUID at all (second look at the review of issue #21's fix)
            only = next(iter(child_to_host.values())) if len(child_to_host) == 1 else None
            res = self.placement.allocation_candidates_grouped(pclient.request_groups(
                size.vcpus, size.memory_mb, size.disk_gb, mode, size.engine, others),
                in_tree=pclient.child_rp_uuid(only["name"]) if only else None)
            # map each allocation request to a host through the sandredu child provider it uses
            for ar in res.get("allocation_requests", []):
                host = None
                for rp_uuid in ar["allocations"]:
                    if rp_uuid in child_to_host:
                        host = child_to_host[rp_uuid]["name"]
                if host is None or host in out:
                    continue
                tree = {rp: res["provider_summaries"].get(rp, {}) for rp in ar["allocations"]}
                out[host] = seam_base.HostCandidate(host=host, allocation_request=ar, summary=tree,
                                                    warm=warm.get((host, template_id, size.vcpus, size.memory_mb), 0))
        return list(out.values())

    def select(self, request: seam_base.SandboxRequest, size: seam_base.SizeDecision, view: seam_base.CloudView,
               exclude: Optional[set[str]] = None, exclude_why: str = "",
               record: Any = None) -> list[seam_base.HostCandidate]:
        """The hosts Placement offers, the one the seam likes best in front. `record` (conductor/bycpu.py): it brings `view` up
        to date once Placement has answered, and is told whether the seam's order goes by the hosts' CPU."""
        offered = self.candidates(size, view.hosts, view.warm, request.template["id"])
        cands = [c for c in offered if not exclude or c.host not in exclude]
        # host names only on a later line: the caller's answer and a failed build's fault carry the first line, to
        # members too; operators find the rest in the logs (P30; Nova's NoValidHost keeps hosts out of its reason,
        # nova@stable/2026.2:nova/scheduler/manager.py:564-572)
        if not cands:
            if offered:
                raise exception.NoValidHost(reason=f"Placement offered for {size} only hosts this create cannot use"
                                                   + (f" ({exclude_why})" if exclude_why else ""),
                                            details=f"offered: {', '.join(sorted(c.host for c in offered))}")
            raise exception.NoValidHost(reason=f"Placement returned no host for {size}")
        if record is not None and len(cands) > 1:
            record.look()
        decision = self.seam.place(request, size, cands, view)
        if record is not None:
            record.by_cpu = decision.by_cpu
        by_host = {c.host: c for c in cands}
        ordered = [by_host[h] for h in decision.hosts if h in by_host]
        if not ordered:
            # the seam's reason too: a remote seam's words may name hosts
            raise exception.NoValidHost(reason="the decision seam chose none of the hosts Placement offered",
                                        details=f"offered: {', '.join(sorted(by_host))}; the seam chose "
                                                f"{decision.hosts}: {decision.reason}")
        return ordered

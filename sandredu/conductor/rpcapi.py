"""Client side of the conductor RPC API."""

from __future__ import annotations

from typing import Any, Optional

from sandredu.common import reqtimer, rpc


class _Timed:
    """An RPC client whose calls count in this request's conductor time, by method (reqtimer.py); casts and
    prepare() as the client's own."""

    def __init__(self, client):
        self._client = client

    def call(self, ctx, method: str, **kw: Any) -> Any:
        with reqtimer.phase("conductor", method):
            return self._client.call(ctx, method, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class ConductorAPI:
    def _c(self, timeout=None):
        return _Timed(rpc.get_client(rpc.CONDUCTOR_TOPIC, timeout=timeout))

    def create_sandbox(self, ctx, request: dict[str, Any], timeout: int = 300) -> dict[str, Any]:
        return self._c(timeout).call(ctx, "create_sandbox", request=request)

    def post_claim(self, ctx, sandbox_id: str) -> None:
        self._c().cast(ctx, "post_claim", sandbox_id=sandbox_id)

    def kick_warm_plan(self, ctx) -> None:
        # every conductor: only the warm planning lease holder acts on it
        self._c().prepare(fanout=True).cast(ctx, "kick_warm_plan")

    def grow_disk_allocation(self, ctx, sandbox_id: str, disk_gb: int) -> dict[str, Any]:
        return self._c(60).call(ctx, "grow_disk_allocation", sandbox_id=sandbox_id, disk_gb=disk_gb)

    def resize_allocation(self, ctx, sandbox_id: str, vcpus: int, memory_mb: int) -> dict[str, Any]:
        return self._c(60).call(ctx, "resize_allocation", sandbox_id=sandbox_id, vcpus=vcpus, memory_mb=memory_mb)

    def suspend_allocation(self, ctx, sandbox_id: str, taken_at: Optional[str] = None) -> dict[str, Any]:
        """Decision D14, item 4: a suspended sandbox's vCPUs and memory no longer booked (fenced by the take)."""
        return self._c(60).call(ctx, "suspend_allocation", sandbox_id=sandbox_id, taken_at=taken_at)

    # a move between hosts (decision D26): an offer (600 s), a take (3000 s) and the rest
    MOVE_RPC_S = 4200

    def move_sandbox(self, ctx, sandbox_id: str, host: Optional[str] = None) -> dict[str, Any]:
        """Decision D26: the sandbox moved to another host (or to `host`), as ConductorManager.move_sandbox does it."""
        return self._c(self.MOVE_RPC_S).call(ctx, "move_sandbox", sandbox_id=sandbox_id, host=host)

    def resume_allocation(self, ctx, sandbox_id: str) -> dict[str, Any]:
        """Decision D14, item 4: a suspended sandbox's vCPUs and memory booked again before it wakes."""
        return self._c(60).call(ctx, "resume_allocation", sandbox_id=sandbox_id)

    def delete_sandbox(self, ctx, sandbox_id: str) -> dict[str, Any]:
        return self._c(120).call(ctx, "delete_sandbox", sandbox_id=sandbox_id)

    def report_host(self, ctx, host: dict[str, Any]) -> None:
        self._c().cast(ctx, "report_host", host=host)

    def record_usage(self, ctx, usage: dict[str, Any]) -> None:
        """An agent's usage totals for the database (decision D14, item 3), signed like its reports. A conductor from
        before it drops the cast with an error in its log; the totals are then in the next one's database."""
        self._c().cast(ctx, "record_usage", usage=usage)

    def idle_suspend(self, ctx, request: dict[str, Any]) -> None:
        """An agent's sandbox paused for [agent] idle_suspend_s: suspend it (signed {"name", "sandbox_id",
        "paused_s"}). A conductor from before it drops the cast with an error in its log; the agent asks again later."""
        self._c().cast(ctx, "idle_suspend", request=request)

    def traffic_wake(self, ctx, request: dict[str, Any]) -> None:
        """A suspended sandbox of an agent's host got inbound traffic: wake it (signed {"name", "sandbox_id"};
        docs/wake-on-traffic.md). A conductor from before it drops the cast with an error in its log; the sandbox stays
        suspended and its owner process lets the traffic go after a while."""
        self._c().cast(ctx, "traffic_wake", request=request)

    def sandbox_ended(self, ctx, request: dict[str, Any]) -> None:
        """A sandbox of an agent's host whose own owner process ended its VM (a rule's kill, the egress proxy's):
        delete it (signed {"name", "sandbox_id", "kind"}). A conductor from before it drops the cast with an error in its
        log; the agent asks again while the sandbox is there, and it is deleted when it expires, as before."""
        self._c().cast(ctx, "sandbox_ended", request=request)

    def build_template(self, ctx, build_id: str, auth: Optional[dict[str, str]] = None) -> None:
        """A template build (docs/oci-templates.md) to one conductor; the registry credentials travel only here."""
        self._c().cast(ctx, "build_template", build_id=build_id, auth=auth)

    def warm_ready(self, ctx, sandbox_id: str, result: dict[str, Any]) -> None:
        self._c().cast(ctx, "warm_ready", sandbox_id=sandbox_id, result=result)

    def warm_failed(self, ctx, sandbox_id: str, error: str) -> None:
        self._c().cast(ctx, "warm_failed", sandbox_id=sandbox_id, error=error)

    def warm_outcome(self, ctx, server: str, key: list, failed: bool) -> None:
        # to the conductor that plans warm VMs, from the one a warm build's result reached
        self._c().prepare(server=server).cast(ctx, "warm_outcome", key=key, failed=failed)

    def net_warm_outcome(self, ctx, server: str, key: list, failed: bool) -> None:
        # the same for a set on a project's network ([seam] warm_on_networks): a method a conductor from before lacks
        self._c().prepare(server=server).cast(ctx, "net_warm_outcome", key=key, failed=failed)

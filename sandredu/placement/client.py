"""Placement client (keystoneauth). Microversions: 1.39 candidates, 1.38 allocations with consumer_type.

Design and the Nova interactions it avoids are in docs/placement.md.
"""

from __future__ import annotations

import time
import urllib.parse
import uuid
from collections.abc import Callable
from typing import Any, Optional

from keystoneauth1 import loading as ks_loading

from sandredu.conf import CONF

NS = uuid.UUID("5a0d4e7c-3b5e-4a59-9a3e-7c1c0de5a4d1")   # sandredu's namespace for deterministic RP UUIDs
CONSUMER_TYPE = "SANDBOX"
RC_DISK = "CUSTOM_SANDREDU_DISK_GB"
RC_SLOT = "CUSTOM_SANDREDU_SLOT"
RC_VCPU = "CUSTOM_SANDREDU_VCPU"
RC_MEM = "CUSTOM_SANDREDU_MEMORY_MB"
TRAIT_HOST = "CUSTOM_SANDREDU_HOST"
MODES = ("shared", "partition", "dedicated")      # [placement] capacity_mode


def engine_trait(engine: str) -> str:
    return "CUSTOM_SANDREDU_ENGINE_" + engine.upper().replace("-", "_")


def fingerprint_trait(fp: str) -> str:
    return "CUSTOM_SANDREDU_FP_" + "".join(c if c.isalnum() else "_" for c in fp.upper())[:200]


def mode_trait(mode: str) -> str:
    """On a host's sandredu provider: its capacity mode, so that a query in one mode can leave out the others."""
    return "CUSTOM_SANDREDU_MODE_" + mode.upper()


def host_mode(host: dict[str, Any]) -> str:
    """A host's [placement] capacity_mode as its agent reports it; this process's own for agents that do not say
    (or say something that is not a mode: a report is the agent's, review of issue #21's fix). The conductor used its
    own for every host, so a host in another mode was never offered and its allocations were healed in the wrong
    resource classes (issue #21)."""
    cap = host.get("capacity")
    mode = cap.get("mode") if isinstance(cap, dict) else None
    return mode if isinstance(mode, str) and mode in MODES else CONF.placement.capacity_mode


def child_rp_uuid(host: str) -> str:
    return str(uuid.uuid5(NS, f"{host}:sandredu"))


def dedicated_root_uuid(host: str) -> str:
    """The root provider sandredu makes for a host in dedicated mode (`sandredu:<host>`)."""
    return str(uuid.uuid5(NS, f"{host}:root"))


class PlacementError(Exception):
    pass


class PlacementUnavailable(PlacementError):
    """Placement could not be reached or did not answer in time ([placement] timeout). A write that timed out may
    still have been applied."""


class PlacementClient:
    def __init__(self, adapter=None):
        self._adapter = adapter

    @property
    def adapter(self):
        if self._adapter is None:
            auth = ks_loading.load_auth_from_conf_options(CONF, "placement")
            sess = ks_loading.load_session_from_conf_options(CONF, "placement", auth=auth)
            self._adapter = ks_loading.load_adapter_from_conf_options(
                CONF, "placement", session=sess, auth=auth, service_type="placement")
        return self._adapter

    def _call(self, method: str, url: str, version: str = "1.39", json: Any = None, ok=(200, 201, 204)):
        resp = self._raw(method, url, version=version, json=json)
        if resp.status_code not in ok:
            raise PlacementError(f"{method} {url}: {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content and resp.status_code != 204 else None

    def _raw(self, method: str, url: str, version: str = "1.39", json: Any = None):
        """Every request to Placement. keystoneauth's connection errors (a timeout since [placement] timeout has a
        default) become PlacementUnavailable, which callers already handle as a PlacementError (second review of
        2026-11-07: a timeout ended a create instead of moving on)."""
        from keystoneauth1 import exceptions as ks_exc

        headers = {"OpenStack-API-Version": f"placement {version}", "Accept": "application/json"}
        try:
            return self.adapter.request(url, method, json=json, headers=headers, raise_exc=False)
        except (ks_exc.ConnectionError, ks_exc.EndpointNotFound, ks_exc.DiscoveryFailure) as e:
            raise PlacementUnavailable(f"{method} {url}: {type(e).__name__}: {e}") from e

    # -- providers ------------------------------------------------------------------------------------------
    def provider_by_name(self, name: str) -> Optional[dict[str, Any]]:
        rps = self._call("GET", f"/resource_providers?name={name}")["resource_providers"]
        return rps[0] if rps else None

    def provider(self, rp_uuid: str) -> Optional[dict[str, Any]]:
        r = self._raw("GET", f"/resource_providers/{rp_uuid}")
        return r.json() if r.status_code == 200 else None

    def ensure_provider(self, name: str, rp_uuid: str, parent_uuid: Optional[str] = None) -> dict[str, Any]:
        existing = self.provider(rp_uuid)
        if existing:
            return existing
        body = {"name": name, "uuid": rp_uuid}
        if parent_uuid:
            body["parent_provider_uuid"] = parent_uuid
        r = self._raw("POST", "/resource_providers", json=body)
        if r.status_code not in (200, 201, 409):
            raise PlacementError(f"create provider {name}: {r.status_code} {r.text[:300]}")
        return self.provider(rp_uuid) or {}

    def delete_provider(self, rp_uuid: str) -> None:
        r = self._raw("DELETE", f"/resource_providers/{rp_uuid}")
        if r.status_code not in (204, 404):
            raise PlacementError(f"delete provider {rp_uuid}: {r.status_code} {r.text[:300]}")

    def ensure_resource_classes(self, names: list[str]) -> None:
        for n in names:
            self._call("PUT", f"/resource_classes/{n}", ok=(201, 204))

    def ensure_traits(self, names: list[str]) -> None:
        for n in names:
            if n.startswith("CUSTOM_"):
                self._call("PUT", f"/traits/{n}", ok=(201, 204))

    def set_inventory(self, rp_uuid: str, inventories: dict[str, dict[str, Any]], retries: int = 5) -> None:
        for _ in range(retries):
            gen = self.provider(rp_uuid)["generation"]
            r = self._raw("PUT", f"/resource_providers/{rp_uuid}/inventories",
                          json={"resource_provider_generation": gen, "inventories": inventories})
            if r.status_code == 200:
                return
            if r.status_code != 409:
                raise PlacementError(f"set inventory {rp_uuid}: {r.status_code} {r.text[:300]}")
            time.sleep(0.05)
        raise PlacementError(f"set inventory {rp_uuid}: generation conflicts")

    def set_traits(self, rp_uuid: str, traits: list[str], retries: int = 5) -> None:
        self.ensure_traits(traits)
        for _ in range(retries):
            gen = self.provider(rp_uuid)["generation"]
            r = self._raw("PUT", f"/resource_providers/{rp_uuid}/traits",
                          json={"resource_provider_generation": gen, "traits": sorted(set(traits))})
            if r.status_code == 200:
                return
            if r.status_code != 409:
                raise PlacementError(f"set traits {rp_uuid}: {r.status_code} {r.text[:300]}")
            time.sleep(0.05)
        raise PlacementError(f"set traits {rp_uuid}: generation conflicts")

    def providers_in_tree(self, root_uuid: str) -> list[dict[str, Any]]:
        return self._call("GET", f"/resource_providers?in_tree={root_uuid}")["resource_providers"]

    # -- scheduling -----------------------------------------------------------------------------------------
    def allocation_candidates(self, resources: dict[str, int], required: list[str], limit: int = 50) -> dict[str, Any]:
        res = ",".join(f"{k}:{v}" for k, v in sorted(resources.items()) if v)
        url = f"/allocation_candidates?resources={res}&limit={limit}"
        if required:
            url += "&required=" + ",".join(required)
        return self._call("GET", url)

    def allocation_candidates_grouped(self, groups: list[tuple[str, dict[str, int], list[str]]],
                                      limit: int = 50, in_tree: Optional[str] = None) -> dict[str, Any]:
        """GET /allocation_candidates with request groups: (suffix, resources, required traits, `!` for forbidden
        ones) each; the suffix "" is the unnumbered group, whose resources may come from any providers of a tree,
        while a numbered group's all come from one provider (Placement 1.25 on; this client speaks 1.39).
        `in_tree`: group 1 only from that provider's tree (1.31 on), for a question about one host: Placement cuts
        its answer at `limit` in a fixed order, and with more trees than that a host could be left out of every
        answer (review of issue #21's fix)."""
        def q(value: str) -> str:            # names come from templates and hosts: never a parameter of their own
            return urllib.parse.quote(value, safe=",:!")
        parts = []
        for suffix, resources, required in groups:
            res = ",".join(f"{k}:{v}" for k, v in sorted(resources.items()) if v)
            if res:
                parts.append(f"resources{suffix}={q(res)}")
            if required:
                parts.append(f"required{suffix}=" + q(",".join(required)))
        if in_tree:
            parts.append(f"in_tree1={q(in_tree)}")
        if sum(1 for suffix, _r, _t in groups if suffix) > 1:
            parts.append("group_policy=none")
        return self._call("GET", "/allocation_candidates?" + "&".join(parts) + f"&limit={int(limit)}")

    # -- allocations ----------------------------------------------------------------------------------------
    def get_allocations(self, consumer: str) -> dict[str, Any]:
        return self._call("GET", f"/allocations/{consumer}", version="1.38")

    def put_allocations(self, consumer: str, allocations: dict[str, dict[str, Any]], project_id: str, user_id: str,
                        retries: int = 12, must_exist: bool = False) -> bool:
        """Write the consumer's allocations (all providers at once). False, and nothing written, when `must_exist`
        and the consumer has no allocations any more: a change to an existing allocation (moving a claimed warm VM's
        to its owner) must not bring back one that a delete removed meanwhile. That happened in the 2025.1 soak: the
        allocation of a sandbox deleted right after its create was written again and held its room until the
        reconciler removed it (RUNLOG 2026-11-07 13:49).

        Retries `placement.concurrent_update` (provider or consumer generation moved under us), with jittered
        backoff: under bursts many allocations hit the same two providers at once (measured: 5 quick retries were
        not enough for 10 concurrent creates).
        """
        import random
        for attempt in range(retries):
            cur = self.get_allocations(consumer)
            if must_exist and not cur.get("allocations"):
                return False
            body = {"allocations": {rp: {"resources": a["resources"] if "resources" in a else a}
                                    for rp, a in allocations.items()},
                    "project_id": project_id, "user_id": user_id,
                    "consumer_generation": cur.get("consumer_generation"),
                    "consumer_type": CONSUMER_TYPE}
            try:
                r = self._raw("PUT", f"/allocations/{consumer}", version="1.38", json=body)
            except PlacementUnavailable as e:
                # the write may have landed, or may still: take_back_allocations needs the generation it was sent at
                e.sent_generation = cur.get("consumer_generation")  # type: ignore[attr-defined]
                raise
            if r.status_code == 204:
                return True
            if r.status_code == 409 and "concurrent" in r.text.lower():
                time.sleep(min(0.5, 0.01 * (2 ** attempt)) * random.uniform(0.5, 1.5))
                continue
            raise PlacementError(f"allocate {consumer}: {r.status_code} {r.text[:500]}")
        raise PlacementError(f"allocate {consumer}: conflicts")

    def take_back_allocations(self, consumer: str, sent_generation: int, before: dict[str, dict[str, int]],
                              after: dict[str, dict[str, int]], retries: int = 12,
                              still_ours: Optional[Callable[[], bool]] = None) -> bool:
        """Undo a write of `after` (resources per provider) that was sent at consumer generation `sent_generation`
        and timed out, unless someone changed the allocations since. Read as still `before` at that generation, the
        write has not landed and may yet: `before` is written at it, so a late write fails on the generation. Read
        as `after` at the next generation, it landed and nothing changed since: `before` is written back. Anything
        else is someone else's write since: left alone, False. Generation conflicts are retried with a fresh read;
        PlacementError when they do not stop (eighth review: a compare of resources alone undid another claim's
        growth to the same size, and let a late write land). `still_ours`, asked right before each write, says the
        caller still owns what it takes back (ninth review: one check before several slow round trips left a window
        for another claim)."""
        import random
        for attempt in range(retries):
            cur = self.get_allocations(consumer)
            have = {rp: dict(a.get("resources") or {}) for rp, a in (cur.get("allocations") or {}).items()}
            gen = cur.get("consumer_generation")
            if not have or gen is None:
                return False                                     # deleted meanwhile: nothing to take back
            if not ((gen == sent_generation and have == before) or (gen == sent_generation + 1 and have == after)):
                return False
            if still_ours is not None and not still_ours():
                return False
            body = {"allocations": {rp: {"resources": r} for rp, r in before.items()},
                    "project_id": cur.get("project_id"), "user_id": cur.get("user_id"),
                    "consumer_generation": gen, "consumer_type": CONSUMER_TYPE}
            r = self._raw("PUT", f"/allocations/{consumer}", version="1.38", json=body)
            if r.status_code == 204:
                return True
            if r.status_code == 409 and "concurrent" in r.text.lower():
                time.sleep(min(0.5, 0.01 * (2 ** attempt)) * random.uniform(0.5, 1.5))
                continue
            raise PlacementError(f"take back {consumer}: {r.status_code} {r.text[:500]}")
        raise PlacementError(f"take back {consumer}: conflicts did not stop")

    def change_allocations(self, consumer: str,
                           change: Callable[[dict[str, dict[str, int]]], dict[str, dict[str, int]]],
                           retries: int = 12) -> bool:
        """Rewrite the consumer's allocations as `change` makes them from what they are (resources per provider),
        under its project and user as they are, at the consumer generation they were read at. A write that meets a
        newer generation (a resize, a claim's move or a delete since the read) reads them again and asks `change`
        again: unlike put_allocations, which writes what its caller computed before, it never writes over a change
        made meanwhile, and never brings back allocations a delete removed. False, with nothing written, when the
        consumer has none or `change` leaves them as they are (or empty: never a delete); PlacementError when the
        write is refused (no room) or the conflicts do not stop."""
        import random
        for attempt in range(retries):
            cur = self.get_allocations(consumer)
            have = {rp: dict(a.get("resources") or {}) for rp, a in (cur.get("allocations") or {}).items()}
            if not have:
                return False
            new = change({rp: dict(res) for rp, res in have.items()})
            if not new or new == have:
                return False
            body = {"allocations": {rp: {"resources": res} for rp, res in new.items()},
                    "project_id": cur.get("project_id"), "user_id": cur.get("user_id"),
                    "consumer_generation": cur.get("consumer_generation"), "consumer_type": CONSUMER_TYPE}
            r = self._raw("PUT", f"/allocations/{consumer}", version="1.38", json=body)
            if r.status_code == 204:
                return True
            if r.status_code == 409 and "concurrent" in r.text.lower():
                time.sleep(min(0.5, 0.01 * (2 ** attempt)) * random.uniform(0.5, 1.5))
                continue
            raise PlacementError(f"change the allocations of {consumer}: {r.status_code} {r.text[:500]}")
        raise PlacementError(f"change the allocations of {consumer}: conflicts did not stop")

    def provider_allocations(self, rp_uuid: str) -> dict[str, dict[str, int]]:
        """consumer -> resources it holds on this provider (one call for a whole host)."""
        r = self._call("GET", f"/resource_providers/{rp_uuid}/allocations", version="1.38")
        return {c: a.get("resources", {}) for c, a in (r.get("allocations") or {}).items()}

    def delete_allocations(self, consumer: str) -> None:
        r = self._raw("DELETE", f"/allocations/{consumer}")
        if r.status_code not in (204, 404):
            raise PlacementError(f"delete allocations {consumer}: {r.status_code} {r.text[:300]}")

    def usages(self, project_id: str) -> dict[str, Any]:
        return self._call("GET", f"/usages?project_id={project_id}&consumer_type={CONSUMER_TYPE}", version="1.38")


def books_vcpus(book_vcpus: Optional[bool] = None) -> bool:
    """Whether a shared-mode sandbox books VCPU on Nova's compute node: `book_vcpus` when given, else [placement]
    book_vcpus (decision D24: off, sandboxes leave the node's vCPUs to Nova's VMs)."""
    return CONF.placement.book_vcpus if book_vcpus is None else bool(book_vcpus)


def allocations_for(vcpus: int, memory_mb: int, disk_gb: int, mode: str, root_uuid: str,
                    child_uuid: str, book_vcpus: Optional[bool] = None) -> dict[str, dict[str, int]]:
    """The allocation a sandbox of this size holds on a host's providers: CPU (unless books_vcpus says no) and memory
    on Nova's compute node provider in shared mode (on sandredu's own provider otherwise), disk and the slot on
    sandredu's provider."""
    res = resources_for(vcpus, memory_mb, disk_gb, mode, book_vcpus)
    if mode == "shared":
        return {root_uuid: {rc: res[rc] for rc in ("VCPU", "MEMORY_MB") if rc in res},
                child_uuid: {RC_DISK: res[RC_DISK], RC_SLOT: res[RC_SLOT]}}
    return {child_uuid: res}


def vcpus_shaped(allocations: dict[str, dict[str, int]], vcpus: int,
                 book_vcpus: Optional[bool] = None) -> dict[str, dict[str, int]]:
    """A sandbox's allocation in the shape books_vcpus asks, everything else as it is: with it off, no VCPU on any
    provider; with it on, VCPU = `vcpus` beside MEMORY_MB on the provider that holds the memory (Nova's compute node)
    when no provider holds VCPU, the VCPU it holds kept as it is otherwise. A partition or dedicated allocation
    (sandredu's own classes) and a suspended sandbox's (no memory booked) come back the same. For allocations made
    before [placement] book_vcpus changed, which the conductor's reconcile and a resize bring to the new shape."""
    out = {rp: dict(res) for rp, res in allocations.items()}
    if not books_vcpus(book_vcpus):
        for res in out.values():
            res.pop("VCPU", None)
    elif not any("VCPU" in res for res in out.values()):
        holder = next((res for res in out.values() if "MEMORY_MB" in res), None)
        if holder is not None:
            holder["VCPU"] = int(vcpus)
    return {rp: res for rp, res in out.items() if res}


VM_CLASSES = ("VCPU", "MEMORY_MB", RC_VCPU, RC_MEM)


def without_vm(allocations: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    """A suspended sandbox's allocation (decision D14, item 4): its disk and its slot, never vCPUs or memory, which its
    VM held and gave back with it. A provider left with nothing is left out (in shared mode, Nova's compute node)."""
    out: dict[str, dict[str, int]] = {}
    for rp, res in allocations.items():
        kept = {rc: n for rc, n in res.items() if rc not in VM_CLASSES}
        if kept:
            out[rp] = kept
    return out


def resources_for(vcpus: int, memory_mb: int, disk_gb: int, mode: str,
                  book_vcpus: Optional[bool] = None) -> dict[str, int]:
    """What a sandbox of this size books: in shared mode Nova's VCPU (only while books_vcpus says so) and MEMORY_MB,
    in the other modes sandredu's own classes; its disk and one slot in every mode."""
    if mode == "shared":
        cpu = {"VCPU": vcpus} if books_vcpus(book_vcpus) else {}
        return {**cpu, "MEMORY_MB": memory_mb, RC_DISK: disk_gb, RC_SLOT: 1}
    return {RC_VCPU: vcpus, RC_MEM: memory_mb, RC_DISK: disk_gb, RC_SLOT: 1}


def request_groups(vcpus: int, memory_mb: int, disk_gb: int, mode: str, engine: str,
                   other_modes: tuple[str, ...] = (),
                   book_vcpus: Optional[bool] = None) -> list[tuple[str, dict[str, int], list[str]]]:
    """The allocation candidates request for a sandbox: sandredu's own classes and the engine trait in group "1",
    so that one sandredu provider gives them all; in shared mode CPU (unless books_vcpus says no) and memory in the
    unnumbered group, from Nova's compute node. In one unnumbered group, a compute node with two sandredu providers
    gave disk from one and the slot from the other, and the sandbox was booked on a host it did not run on (RUNLOG
    2026-11-08 00:05).
    `other_modes`: their traits forbidden in group 1, where hosts use several modes: a partition host also answers
    the shared request, and the dedicated and partition requests are the same, so other modes' hosts could fill
    Placement's answer before it reached its limit (review of issue #21's fix). Agents from before mode traits match
    every request, as they did."""
    res = resources_for(vcpus, memory_mb, disk_gb, mode, book_vcpus)
    own = {k: v for k, v in res.items() if k.startswith("CUSTOM_SANDREDU_")}
    groups = [("1", own, [engine_trait(engine)] + ["!" + mode_trait(m) for m in other_modes])]
    shared = {k: v for k, v in res.items() if k not in own}
    if shared:
        groups.insert(0, ("", shared, []))
    return groups


def report_host(client: PlacementClient, host: str, mode: str, engines: list[str], fingerprints: dict[str, str],
                disk_gb: int, slots: int, partition_vcpus: int = 0, partition_memory_mb: int = 0) -> dict[str, str]:
    """Create/refresh sandredu's provider for this host (agent side). Returns {'root': uuid, 'child': uuid}."""
    if mode == "dedicated":
        root_uuid = dedicated_root_uuid(host)
        client.ensure_provider(f"sandredu:{host}", root_uuid)
    else:
        name = CONF.placement.compute_node_name or host
        root = client.provider_by_name(name)
        if root is None:
            raise PlacementError(f"no compute node provider named {name}; is nova-compute running on {host}?")
        root_uuid = root["uuid"]
    child = child_rp_uuid(host)
    client.ensure_provider(f"{host}:sandredu", child, parent_uuid=root_uuid)
    classes = [RC_DISK, RC_SLOT] + ([RC_VCPU, RC_MEM] if mode != "shared" else [])
    client.ensure_resource_classes(classes)
    inv = {RC_DISK: {"total": disk_gb, "reserved": 0, "min_unit": 1, "max_unit": disk_gb, "step_size": 1,
                     "allocation_ratio": 1.0},
           RC_SLOT: {"total": slots, "reserved": 0, "min_unit": 1, "max_unit": 1, "step_size": 1,
                     "allocation_ratio": 1.0}}
    if mode != "shared":
        inv[RC_VCPU] = {"total": partition_vcpus, "reserved": 0, "min_unit": 1, "max_unit": partition_vcpus,
                        "step_size": 1, "allocation_ratio": 4.0}
        inv[RC_MEM] = {"total": partition_memory_mb, "reserved": 0, "min_unit": 1,
                       "max_unit": partition_memory_mb, "step_size": 1, "allocation_ratio": 1.0}
    client.set_inventory(child, inv)
    traits = ([TRAIT_HOST, mode_trait(mode)] + [engine_trait(e) for e in engines]
              + [fingerprint_trait(f) for f in fingerprints.values()])
    client.set_traits(child, traits)
    return {"root": root_uuid, "child": child}

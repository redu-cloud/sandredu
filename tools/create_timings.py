#!/usr/bin/env python3
"""Where creates spent their time, from the `timings` the API and conductor store on each sandbox row. Reads one JSON
object per line (for example `mysql -N --raw -e "select timings from sandboxes where created_at >= ..."`), prints one
JSON object: how many creates took the warm and the cold path, the medians and p90 of their parts, how many cold
creates took a port from the pool, and how many never saw `ovn-installed` (a sandbox without network). Per cold create
also what the timed parts leave over (issue #16): of the agent's whole owner start (`shim_start_ms`, less the network
parts, the vmm's spawn, the wait for the owner's socket and its start call), and of the owner's own start
(`start_total_ms`, less restore, guest connect, MTU and prefault).

Usage: create_timings.py FILE
"""

from __future__ import annotations

import json
import statistics
import sys


def stats(values: list) -> dict:
    v = sorted(x for x in values if isinstance(x, (int, float)) and not isinstance(x, bool))
    if not v:
        return {"n": 0}
    return {"n": len(v), "median": round(statistics.median(v), 1), "p90": round(v[min(len(v) - 1, int(0.9 * len(v)))], 1),
            "max": round(v[-1], 1)}


def num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def left_over(total, parts: list) -> float | None:
    """`total` less the sum of `parts`, or None when the total or any part is missing."""
    if not num(total) or not all(num(x) for x in parts):
        return None
    return total - sum(parts)


def main() -> int:
    rows = []
    for line in open(sys.argv[1], errors="replace"):
        line = line.strip()
        if line.startswith("{"):
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    cold = [r for r in rows if "conductor_total_ms" in r]
    warm = [r for r in rows if "warm_db_claim_ms" in r]
    net = [((r.get("agent") or {}).get("network") or {}) for r in cold]
    shim = [((r.get("agent") or {}).get("shim") or {}) for r in cold]
    out = {
        "rows": len(rows), "warm": len(warm), "cold": len(cold),
        "warm_parts": {k: stats([r.get(k) for r in warm])
                       for k in ("checks_ms", "warm_db_claim_ms", "agent_claim_ms", "db_running_ms")},
        "cold_conductor_total_ms": stats([r.get("conductor_total_ms") for r in cold]),
        "cold_agent_shim_start_ms": stats([(r.get("agent") or {}).get("shim_start_ms") for r in cold]),
        "cold_parts": {"port_create_ms": stats([n.get("port_create_ms") for n in net]),
                       "plug_ms": stats([n.get("plug_ms") for n in net]),
                       "ovn_installed_ms": stats([n.get("ovn_installed_ms") for n in net]),
                       "restore_ms": stats([s.get("restore_ms") for s in shim]),
                       "guest_connect_ms": stats([s.get("guest_connect_ms") for s in shim]),
                       "guest_mtu_ms": stats([s.get("guest_mtu_ms") for s in shim]),
                       "prefault_ms": stats([s.get("prefault_ms") for s in shim]),
                       "start_total_ms": stats([s.get("start_total_ms") for s in shim]),
                       # seen from the agent (since 2026-11-07): the vmm's spawn, the owner process until its
                       # socket accepts, and its start call
                       "spawn_ms": stats([s.get("spawn_ms") for s in shim]),
                       "socket_ready_ms": stats([s.get("socket_ready_ms") for s in shim]),
                       "status_wait_ms": stats([s.get("status_wait_ms") for s in shim])},
        # what the timed parts leave over, per create (issue #16)
        "cold_owner_start_unaccounted_ms": stats([
            left_over((r.get("agent") or {}).get("shim_start_ms"),
                      [n.get("port_create_ms"), n.get("plug_ms"), n.get("ovn_installed_ms"), s.get("spawn_ms"),
                       s.get("socket_ready_ms"), s.get("status_wait_ms")])
            for r, n, s in zip(cold, net, shim)]),
        "cold_owner_own_start_unaccounted_ms": stats([
            left_over(s.get("start_total_ms"),
                      [s.get("restore_ms"), s.get("guest_connect_ms"), s.get("guest_mtu_ms"), s.get("prefault_ms", 0)])
            for s in shim]),
        "cold_port_from_pool": sum(1 for n in net if n.get("port_from_pool") is True),
        "cold_ovn_not_installed": sum(1 for n in net if n.get("ovn_installed") is False),
    }
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

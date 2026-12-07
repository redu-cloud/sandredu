#!/usr/bin/env python3
"""Where a delete's time goes, from the timing lines the conductor and the agent log (since 789423a):

    conductor: sandbox <id> deleted in <ms> ms (agent destroy <ms>, placement <ms>, database <ms>)
    agent:     sandbox <id> destroyed (<reason>) in <ms> ms: owner process and VM <ms>, network <ms>

Prints one JSON object: median, p90, p99 of each part; the agent's destroys by reason (a sandbox cleaned up more than
once shows up here); and, for deletes found in both logs, the time between the conductor's call and the start of the
agent's destroy and between its end and the conductor's reply (the RPC or data path overhead).

Usage: delete_timings.py --conductor-log FILE --agent-log FILE [--since 'YYYY-MM-DD HH:MM:SS']
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
import statistics

C_LINE = re.compile(r"sandbox (\S+) deleted in ([0-9.]+) ms \(agent destroy ([0-9.]+), placement ([0-9.]+), "
                    r"database ([0-9.]+)\)")
A_LINE = re.compile(r"sandbox (\S+) destroyed \(([^)]*)\) in ([0-9.]+) ms: owner process and VM ([0-9.]+), "
                    r"network ([0-9.]+)")


def ts(line: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S.%f")
    except ValueError:
        return None


def stats(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "median": None, "p90": None, "p99": None}
    v = sorted(values)
    return {"n": len(v), "median": round(statistics.median(v), 1), "p90": round(v[min(len(v) - 1, int(0.9 * len(v)))], 1),
            "p99": round(v[min(len(v) - 1, int(0.99 * len(v)))], 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conductor-log", required=True)
    ap.add_argument("--agent-log", required=True)
    ap.add_argument("--since", help="only lines at or after this time (the logs' own clock)")
    a = ap.parse_args()
    since = dt.datetime.fromisoformat(a.since) if a.since else None

    conductor: dict[str, tuple[dt.datetime, list[float]]] = {}
    for line in open(a.conductor_log, errors="replace"):
        m = C_LINE.search(line)
        t = ts(line)
        if m and t and (since is None or t >= since):
            conductor[m.group(1)] = (t, [float(x) for x in m.groups()[1:]])
    agent_api: dict[str, tuple[dt.datetime, float]] = {}
    parts: dict[str, list[float]] = collections.defaultdict(list)
    reasons: collections.Counter = collections.Counter()
    per_sandbox: collections.Counter = collections.Counter()
    for line in open(a.agent_log, errors="replace"):
        m = A_LINE.search(line)
        t = ts(line)
        if not (m and t and (since is None or t >= since)):
            continue
        sid, reason = m.group(1), m.group(2)
        total, own, net = (float(x) for x in m.groups()[2:])
        reasons[reason] += 1
        per_sandbox[sid] += 1
        if reason == "api":
            agent_api[sid] = (t, total)
            parts["agent_api_total"].append(total)
            parts["agent_api_owner_and_vm"].append(own)
            parts["agent_api_network"].append(net)
    for _t, (total, agent, placement, database) in conductor.values():
        parts["conductor_total"].append(total)
        parts["conductor_agent_destroy"].append(agent)
        parts["conductor_placement"].append(placement)
        parts["conductor_database"].append(database)
    for sid, (t_end, (total, agent, _p, _d)) in conductor.items():
        hit = agent_api.get(sid)
        if hit is None:
            continue
        a_end, a_total = hit
        c_start = t_end - dt.timedelta(milliseconds=total)
        a_start = a_end - dt.timedelta(milliseconds=a_total)
        parts["call_to_destroy_start"].append((a_start - c_start).total_seconds() * 1000)
        parts["destroy_end_to_reply"].append((c_start + dt.timedelta(milliseconds=agent) - a_end).total_seconds()
                                             * 1000)
    out = {name: stats(v) for name, v in sorted(parts.items())}
    out["agent_destroys_by_reason"] = dict(reasons.most_common())
    out["sandboxes_destroyed_more_than_once"] = sum(1 for n in per_sandbox.values() if n > 1)
    out["sandboxes_in_agent_log"] = len(per_sandbox)
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

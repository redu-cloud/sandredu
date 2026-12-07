#!/usr/bin/env python3
"""What Neutron did while each create's port create waited (docs/warm-networks.md section 8, the back to back port
create).

Reads a run of tools/measure_first_command.py (its records' start_unix and delete_unix, and the agent's
port_create_ms) and the two files scripts/vm/neutron-window.py cuts from neutron-server's logs. Each create's port
create, as the agent timed it, is split into Neutron's own time for the request (uwsgi's msecs) and the rest: the wait
before Neutron's API worker took the request, plus the hops (in the test VM uwsgi runs one process with one thread,
so a request waits while another is served). For each create it names the requests Neutron served while the agent's
request waited, and counts the lines Neutron's own threads (no user: OVN's port status events, which run in the same
process) logged while the request was served.

Usage: neutron_overlap.py <run.json> <neutron-uwsgi.tsv> <neutron-events.tsv> [--json out.json]
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import statistics
import sys


def port_create_ms(sc: dict) -> float | None:
    if sc.get("network"):                     # a warm create moved onto the network: the move's own timings
        return sc["network"].get("port_create_ms")
    agent = (sc.get("conductor") or {}).get("agent") or {}
    return (agent.get("network") or {}).get("port_create_ms")


def kind(method: str, uri: str) -> str:
    uri = re.sub(r"/[0-9a-f]{8}(?=[/?.]|$)", "/<id>", uri)
    uri = re.sub(r"=[^&]*", "=x", uri)
    return f"{method} {uri}"


def pct(v: list[float], p: float) -> float:
    v = sorted(v)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("run")
    ap.add_argument("uwsgi")
    ap.add_argument("events")
    ap.add_argument("--json")
    a = ap.parse_args()
    run = json.load(open(a.run))
    with open(a.uwsgi) as fh:
        reqs = sorted(({"start": int(r["start_ms"]), "ms": int(r["msecs"]), "kind": kind(r["method"], r["uri"]),
                        "post": r["method"] == "POST" and r["uri"] == "/v2.0/ports"}
                       for r in csv.DictReader(fh, delimiter="\t")), key=lambda q: q["start"])
    with open(a.events) as fh:
        evs = [{"t": int(e["time_ms"]), "by": e["by"], "event": e["event"]} for e in csv.DictReader(fh, delimiter="\t")]
    rows, prev_delete = [], None
    for r in run["records"]:
        if not r.get("start_unix"):
            continue
        t0 = r["start_unix"] * 1000
        t1 = t0 + r["create_ms"]
        pc = port_create_ms(r.get("server_create") or {})
        row = {"i": r["i"], "path": r["path"], "ok": r["ok"], "create_ms": r["create_ms"], "port_create_ms": pc,
               "since_previous_delete_ms": round(t0 - prev_delete * 1000) if prev_delete else None}
        post = next((q for q in reqs if q["post"] and q["start"] >= t0 - 5 and q["start"] + q["ms"] <= t1 + 5), None)
        if post and pc:
            end = post["start"] + post["ms"]
            send = end - pc                       # when the agent sent it, to within the hops
            ahead = [q for q in reqs if q is not post and q["start"] < post["start"] and q["start"] + q["ms"] > send]
            row.update({
                "neutron_ms": post["ms"], "wait_ms": round(pc - post["ms"], 1),
                "sent_after_create_start_ms": round(send - t0),
                "ahead": [{"kind": q["kind"], "ms": q["ms"], "started_vs_create_ms": round(q["start"] - t0),
                           "overlap_ms": round(min(q["start"] + q["ms"], post["start"]) - max(q["start"], send))}
                          for q in ahead],
                "bg_lines_while_served": dict(collections.Counter(
                    e["event"] for e in evs if e["by"] == "bg" and post["start"] <= e["t"] <= end)),
                "bg_lines_while_waiting": dict(collections.Counter(
                    e["event"] for e in evs if e["by"] == "bg" and send <= e["t"] < post["start"])),
            })
            row["ahead_overlap_ms"] = sum(x["overlap_ms"] for x in row["ahead"])
        rows.append(row)
        prev_delete = r.get("delete_unix")

    print(f"{run.get('started_utc')} to {run.get('finished_utc')}, network {run.get('network')}, gap "
          f"{run.get('gap_s')} s, wait_settled {run.get('wait_settled')}")
    print("  i path  create port  neutron wait  ahead(ms)  since_prev_delete  requests served while it waited")
    for w in rows:
        if "neutron_ms" not in w:
            print(f"  {w['i']:>2} {w['path']:<5} {w['create_ms']:>6.0f} {w['port_create_ms'] or 0:>5.0f}"
                  "  (no POST found)")
            continue
        ah = "; ".join(f"{x['kind']} {x['ms']} ({x['overlap_ms']})" for x in w["ahead"]) or "-"
        print(f"  {w['i']:>2} {w['path']:<5} {w['create_ms']:>6.0f} {w['port_create_ms']:>5.0f} {w['neutron_ms']:>7} "
              f"{w['wait_ms']:>5.0f} {w['ahead_overlap_ms']:>9} {w['since_previous_delete_ms'] or 0:>18}  {ah}")
    got = [w for w in rows if "neutron_ms" in w]
    if got:
        def s(k: str, sel=got) -> str:
            v = [w[k] for w in sel]
            return f"median {statistics.median(v):.0f}, p90 {pct(v, 0.9):.0f}, min {min(v):.0f}, max {max(v):.0f}"
        print(f"  creates with their POST found: {len(got)} of {len(rows)}")
        for k in ("port_create_ms", "neutron_ms", "wait_ms", "ahead_overlap_ms"):
            print(f"  {k}: {s(k)}")
        waited = [w for w in got if w["wait_ms"] > 100]
        print(f"  waited more than 100 ms: {len(waited)}; their wait {s('wait_ms', waited) if waited else '-'}; "
              f"served meanwhile {s('ahead_overlap_ms', waited) if waited else '-'}")
        kinds = collections.Counter(x["kind"] for w in waited for x in w["ahead"])
        print(f"  requests served while those waited, by kind: {dict(kinds.most_common())}")
        bg = collections.Counter()
        for w in got:
            bg.update(w["bg_lines_while_served"])
        print(f"  Neutron's own lines while the POSTs were served (all creates): {dict(bg.most_common())}")
    if a.json:
        json.dump(rows, open(a.json, "w"), indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())

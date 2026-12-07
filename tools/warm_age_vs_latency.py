#!/usr/bin/env python3
"""Do claims of a just-filled warm VM take longer? For a quiet-host run of tools/measure_first_command.py (its JSON
with each run's sandbox id) and the rows of those sandboxes (id, created_at, claimed_at as TSV, from
scripts/vm/release-measure.sh), print the warm VM's age at its claim (claimed_at minus created_at, the start of its
fill) against the run's total time: medians for the younger and the older half, and the rank correlation. A guess
from the code (RUNLOG 2026-11-08 01:36): on a quiet host a claim may take the VM that has just finished its fill.

Usage: tools/warm_age_vs_latency.py <run.json> <ages.tsv>
"""

from __future__ import annotations

import datetime
import json
import statistics
import sys


def _ts(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text.strip().replace(" ", "T"))


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(x: list[float], y: list[float]) -> float:
    rx, ry = _ranks(x), _ranks(y)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return num / den if den else 0.0


def main() -> int:
    run = json.load(open(sys.argv[1]))
    ages = {}
    for line in open(sys.argv[2]):
        parts = line.rstrip("\n").split("\t")
        if len(parts) >= 3 and parts[1] not in ("", "NULL") and parts[2] not in ("", "NULL"):
            ages[parts[0]] = (_ts(parts[2]) - _ts(parts[1])).total_seconds()
    pairs = [(ages[r["id"]], r["total_ms"]) for r in run["records"]
             if r.get("ok") and r.get("path") == "warm" and r.get("id") in ages]
    if len(pairs) < 4:
        print(json.dumps({"pairs": len(pairs), "note": "too few warm runs with an age"}))
        return 1
    pairs.sort()
    half = len(pairs) // 2
    young, old = pairs[:half], pairs[half:]
    out = {"pairs": len(pairs),
           "age_s_median": round(statistics.median(a for a, _ in pairs), 1),
           "younger_half": {"age_s_max": round(young[-1][0], 1),
                            "total_ms_median": round(statistics.median(t for _, t in young), 1)},
           "older_half": {"age_s_min": round(old[0][0], 1),
                          "total_ms_median": round(statistics.median(t for _, t in old), 1)},
           "youngest_quarter": {"age_s_max": round(pairs[len(pairs) // 4 - 1][0], 1),
                                "total_ms_median": round(statistics.median(t for _, t in pairs[:len(pairs) // 4]), 1)},
           "oldest_quarter": {"age_s_min": round(pairs[-(len(pairs) // 4)][0], 1),
                              "total_ms_median": round(statistics.median(t for _, t in pairs[-(len(pairs) // 4):]), 1)},
           "spearman_age_vs_total": round(spearman([a for a, _ in pairs], [t for _, t in pairs]), 3)}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

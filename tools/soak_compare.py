#!/usr/bin/env python3
"""Compare the memory trends of two soaks from their samples (the `soak_samples.jsonl` final-soak.sh writes): for the
API, conductor and agent, the RSS slope in MB per hour fitted by least squares over the samples after the first
MINUTES minutes (default 15), with the RSS at the first of those samples and at the last; also cycles per hour when
the soaks' `soak_soak.json` files are given.

Usage: tools/soak_compare.py A_samples.jsonl B_samples.jsonl [--labels A,B] [--minutes 15]
                             [--soak A_soak.json B_soak.json]
"""
import argparse
import json
import sys
from datetime import datetime

SERVICES = ("api", "conductor", "agent")


def load(path: str) -> list[dict]:
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line.startswith("{"):
                rows.append(json.loads(line))
    return rows


def hours(t: str, t0: str) -> float:
    def p(s: str) -> datetime:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
    return (p(t) - p(t0)).total_seconds() / 3600


def slope(xs: list[float], ys: list[float]) -> float | None:
    """Least-squares slope of ys over xs; None with fewer than 3 points."""
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    return None if sxx == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx


def trend(rows: list[dict], minutes: float) -> dict:
    t0 = rows[0]["t"]
    kept = [r for r in rows if hours(r["t"], t0) * 60 >= minutes]
    out = {"samples": len(kept), "hours": round(hours(kept[-1]["t"], kept[0]["t"]), 2) if kept else 0}
    for s in SERVICES:
        pts = [(hours(r["t"], t0), r[s]["rss_mb"]) for r in kept if isinstance(r.get(s), dict) and "rss_mb" in r[s]]
        k = slope([p[0] for p in pts], [p[1] for p in pts])
        out[s] = {"mb_per_h": None if k is None else round(k, 2),
                  "first": pts[0][1] if pts else None, "last": pts[-1][1] if pts else None}
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--labels", default="A,B", help="two labels without commas, joined by a comma")
    ap.add_argument("--minutes", type=float, default=15)
    ap.add_argument("--soak", nargs=2, metavar=("A_SOAK", "B_SOAK"))
    args = ap.parse_args(argv)
    la, lb = args.labels.split(",", 1)
    ta, tb = trend(load(args.a), args.minutes), trend(load(args.b), args.minutes)
    print(f"after the first {args.minutes:g} minutes: {la} {ta['samples']} samples over {ta['hours']} h, "
          f"{lb} {tb['samples']} samples over {tb['hours']} h")
    print(f"| Service | {la}: MB/h (first, last) | {lb}: MB/h (first, last) |")
    print("|---|---|---|")
    for s in SERVICES:
        a, b = ta[s], tb[s]
        print(f"| {s} | {a['mb_per_h']} ({a['first']}, {a['last']}) | {b['mb_per_h']} ({b['first']}, {b['last']}) |")
    if args.soak:
        for label, path in zip((la, lb), args.soak):
            d = json.load(open(path))
            s = d.get("summary", d)
            started, finished = d.get("started_utc"), d.get("finished_utc")
            h = hours(finished, started) if started and finished else None
            rate = f", {s.get('cycles') / h:.0f} cycles/h" if h else ""
            print(f"{label}: cycles {s.get('cycles')}, failed {s.get('failed')}{rate}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

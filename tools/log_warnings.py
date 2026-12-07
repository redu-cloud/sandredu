#!/usr/bin/env python3
"""Count the WARNING and ERROR lines of oslo.log files by message, with ids and numbers taken out, so the kinds stand
out (an operator's view of how noisy normal operation is). Prints one JSON object: per file, the total and the most
frequent kinds.

Usage: log_warnings.py [--since 'YYYY-MM-DD HH:MM:SS'] [--top 10] FILE...
"""

from __future__ import annotations

import argparse
import collections
import json
import re

LINE = re.compile(r"^(\S+ \S+) \d+ (WARNING|ERROR|CRITICAL) (\S+) \[[^\]]*\] (.*)")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
NUM = re.compile(r"\d+(\.\d+)?")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()
    out = {}
    for path in a.files:
        kinds: collections.Counter = collections.Counter()
        for line in open(path, errors="replace"):
            m = LINE.match(line)
            if not m or m.group(1) < a.since:
                continue
            msg = NUM.sub("<n>", UUID.sub("<id>", m.group(4)))[:140]
            kinds[f"{m.group(2)} {m.group(3)} {msg}"] += 1
        out[path] = {"total": sum(kinds.values()), "kinds": [[n, k] for k, n in kinds.most_common(a.top)]}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

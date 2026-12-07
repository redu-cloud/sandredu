#!/usr/bin/env python3
"""Time bare oslo.messaging round trips to the conductor, with the service's own configuration.

Each call is `grow_disk_allocation` for a sandbox id that does not exist: the conductor reads one row and answers
SandboxNotFound, so the time is the RPC call itself plus one database read. Run it where sandredu.conf is, for
example inside the API container:

    podman exec -i --user sandredu sandredu_api python3 - --iterations 30 < tools/measure_rpc.py

Prints one JSON line: the times in milliseconds and their median.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-file", default="/etc/sandredu/sandredu.conf")
    ap.add_argument("--iterations", type=int, default=30)
    a = ap.parse_args()

    from sandredu.common import context, rpc
    from sandredu.conductor.rpcapi import ConductorAPI
    from sandredu.conf import CONF

    CONF(["--config-file", a.config_file], project="sandredu")
    rpc.init(CONF)
    api = ConductorAPI()
    ctx = context.get_admin_context()
    took, answers = [], set()
    for _ in range(a.iterations):
        t = time.perf_counter()
        try:
            api.grow_disk_allocation(ctx, "00000000-0000-0000-0000-000000000000", 1)
            answers.add("ok")
        except Exception as e:  # noqa: BLE001 - SandboxNotFound is the expected answer
            answers.add(type(e).__name__)
        took.append(round((time.perf_counter() - t) * 1000, 2))
    # a call that failed in this process (a lock file root left, RUNLOG 2026-11-07 22:28) took 0.25 ms and was
    # counted as a round trip: only answers that came back from the conductor make a measurement
    reached = bool(answers & {"ok", "SandboxNotFound", "SandboxNotFound_Remote"})
    print(json.dumps({"n": len(took), "median_ms": statistics.median(took), "first_ms": took[0],
                      "ms": took, "answers": sorted(answers), "reached_conductor": reached}))
    return 0 if reached else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Concurrent warm claims against the real database: do N creates at once each get their own warm VM?

Runs inside an API container or host (it reads /etc/sandredu/sandredu.conf and uses sandredu's database code).
It needs a throwaway public template with at least N warm VMs and no other traffic on it: the claims it makes go
to no agent, and between runs it puts the claimed rows back to warm (only rows it named claimtest-*). Delete the
template afterwards.

Three forms of the claim's candidate SELECT ... LIMIT 1 FOR UPDATE SKIP LOCKED, then the compare-and-set UPDATE:
  id    reads only the id (answered from the index sandboxes_warm_idx), then the row by primary key
  row   reads the whole row (the index alone cannot answer it)
  code  sandredu.db.api.sandbox_claim_warm as shipped
Measured in MariaDB 11.4 (RUNLOG 2026-11-07 08:35 UTC): id 10 of 10, row 1 of 10, and the shipped code then read
the whole row and took 3 of 10; after the fix it takes 10 of 10.

Usage: check_claim_concurrency.py <template id> <project id> <user id> [--n 10] [--runs 3]
"""

from __future__ import annotations

import argparse
import threading
import time

from sqlalchemy import text

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db

COLS = ("id, name, project_id, user_id, template_id, engine, host, vcpus, memory_mb, disk_gb, status, network_id, "
        "port_id, ip_address, timeout_s, expires_at, metadata, decision, fault, timings, created_at, claimed_at, "
        "deleted_at")
SEL = ("FROM sandboxes WHERE status='warm' AND template_id=:t AND vcpus=:c AND memory_mb=:m "
       "LIMIT 1 FOR UPDATE SKIP LOCKED")
UPD = ("UPDATE sandboxes SET status='claiming', project_id=:p, user_id=:u, name=:n, claimed_at=NOW() "
       "WHERE id=:i AND status='warm'")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("template_id")
    ap.add_argument("project_id")
    ap.add_argument("user_id")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--vcpus", type=int, default=1)
    ap.add_argument("--memory-mb", type=int, default=512)
    ap.add_argument("--config-file", default="/etc/sandredu/sandredu.conf")
    a = ap.parse_args()
    CONF([f"--config-file={a.config_file}"], project="sandredu")
    engine = db.get_engine()
    params = {"t": a.template_id, "c": a.vcpus, "m": a.memory_mb}

    def reset() -> int:
        with engine.begin() as c:
            c.execute(text("UPDATE sandboxes SET status='warm', project_id=NULL, user_id=NULL, name=NULL, "
                           "claimed_at=NULL WHERE template_id=:t AND status='claiming' AND name LIKE 'claimtest-%'"),
                      {"t": a.template_id})
            return c.execute(text("SELECT count(*) FROM sandboxes WHERE template_id=:t AND status='warm' AND "
                                  "project_id IS NULL"), {"t": a.template_id}).scalar()

    def raw(k: int, cols: str, bar: threading.Barrier):
        with engine.connect() as c:
            bar.wait()
            with c.begin():
                for r in c.execute(text(f"SELECT {cols} {SEL}"), params).all():
                    if c.execute(text(UPD), {"p": a.project_id, "u": a.user_id, "n": f"claimtest-{k}",
                                             "i": r[0]}).rowcount == 1:
                        if cols == "id":
                            c.execute(text(f"SELECT {COLS} FROM sandboxes WHERE id=:i"), {"i": r[0]}).one()
                        return r[0]
        return None

    def code(k: int, bar: threading.Barrier):
        ctx = context.RequestContext(project_id=a.project_id, user_id=a.user_id, is_admin=True)
        bar.wait()
        r = db.sandbox_claim_warm(ctx, a.template_id, a.vcpus, a.memory_mb,
                                  {"project_id": a.project_id, "user_id": a.user_id, "name": f"claimtest-{k}"})
        return r["id"] if r else None

    worst = a.n
    for run in range(a.runs):
        for form in ("id", "row", "code"):
            before = reset()
            bar = threading.Barrier(a.n)
            got: list = [None] * a.n

            def one(k: int, form: str = form, bar: threading.Barrier = bar) -> None:
                got[k] = code(k, bar) if form == "code" else raw(k, "id" if form == "id" else COLS, bar)

            t0 = time.perf_counter()
            threads = [threading.Thread(target=one, args=(k,)) for k in range(a.n)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            n = sum(1 for g in got if g)
            if form == "code":
                worst = min(worst, n)
            print(f"run {run} {form:4s}: warm before {before}, claimed {n} of {a.n}, "
                  f"{round((time.perf_counter() - t0) * 1000)} ms")
    print("warm after reset:", reset())
    return 0 if worst == a.n else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""The API's warm create timed against a real MariaDB on this machine, with no agent (its claim answers at once):
every round trip PyMySQL makes per create counted (statements, COMMIT, ROLLBACK, COM_PING), and the create's own
timings (checks, warm_db_claim, db_running, api_phases with the request's CPU) as p50 and p90 over N creates.

It DROPS AND CREATES sandredu's tables in the database it is given: a throwaway one only (RUNLOG 2026-12-02 23:32 used
a MariaDB 11.4 container with innodb_flush_log_at_trx_commit = 0, as Kolla's Galera sets it). The quota runs with
unified limits and a fake flat enforcer (no Keystone), the hosts' list stays cached during the run.

Usage: PYTHONPATH=<tree> tools/measure_create_db.py --db mysql+pymysql://root:<pw>@127.0.0.1:<port>/<db>
       [--n 300] [--deleted 5000] [--limit 1000000000] [--profile out.prof] [--json out.json]
A/B: run it with PYTHONPATH at each tree in turn (git archive <ref> | tar -x -C <dir>).
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import sys
import threading
import time
import types
import uuid

import pymysql.connections
import webob

RT = threading.local()


def _count(kind: str) -> None:
    d = getattr(RT, "d", None)
    if d is not None:
        d[kind] += 1


_orig_exec = pymysql.connections.Connection._execute_command


def _exec(self, command, sql):
    if command == 3:   # COM_QUERY
        s = sql.decode() if isinstance(sql, (bytes, bytearray)) else str(sql)
        head = s.strip().split(None, 1)[0].upper() if s.strip() else "?"
        if head in ("COMMIT", "ROLLBACK"):
            _count(head)
        elif s.upper().startswith("SELECT ID") or "FOR UPDATE" in s.upper():
            _count("SELECT(claim)")
        else:
            _count(head)
    elif command == 14:  # COM_PING
        _count("PING")
    else:
        _count(f"cmd{command}")
    return _orig_exec(self, command, sql)


pymysql.connections.Connection._execute_command = _exec


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    return round(xs[f] + (xs[c] - xs[f]) * (k - f), 3)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--warmup", type=int, default=30)
    ap.add_argument("--deleted", type=int, default=0, help="deleted rows of the creating project (history)")
    ap.add_argument("--other-live", type=int, default=0, help="live rows of the creating project")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--quota", choices=("noop", "flat"), default="flat")
    ap.add_argument("--limit", type=int, default=100000)
    ap.add_argument("--json", default=None)
    a = ap.parse_args()

    from sandredu.conf import CONF
    from sandredu.db import api as db, models
    from sandredu.common import context, quota, hoststate
    from sandredu.api import app as api_app
    CONF([], project="sandredu", default_config_files=[])
    CONF.set_override("auth_strategy", "noauth", group="api")
    CONF.set_override("connection", a.db, group="database")
    CONF.set_override("max_pool_size", 8, group="database")

    db.configure()
    eng = db.get_engine()
    models.Base.metadata.drop_all(eng)
    models.Base.metadata.create_all(eng)
    ctx = context.get_admin_context()

    if a.quota == "flat":
        CONF.set_override("driver", "unified_limits", group="quota")
        fake = types.SimpleNamespace(model=types.SimpleNamespace(name="flat"),
                                     get_project_limits=lambda pid, res: [(r, a.limit) for r in res])
        quota._new_enforcer = lambda: fake
        quota.reset_cache()

    tpl = db.template_create(ctx, {"name": "tpl", "project_id": "admin", "visibility": "public", "engine": "fake",
                                   "local_path": "/x", "vcpus": 1, "memory_mb": 512, "disk_gb": 4,
                                   "status": "active"})
    db.host_upsert(ctx, "node1", {"engines": ["fake"], "capacity": {}, "data_url": "http://127.0.0.1:1"})
    now = datetime.datetime.utcnow().replace(microsecond=0)

    def warm_rows(k):
        rows = []
        for _ in range(k):
            rows.append({"id": str(uuid.uuid4()), "template_id": tpl["id"], "engine": "fake", "host": "node1",
                         "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "warm",
                         "decision": {"warm": True, "elastic": None, "image_generation": 1},
                         "ip_address": "10.0.0.5", "network_id": None, "created_at": now})
        return rows

    total = a.n + a.warmup + 10
    with eng.begin() as c:
        c.execute(models.Sandbox.__table__.insert(), warm_rows(total))
        if a.deleted:
            hist = []
            for i in range(a.deleted):
                hist.append({"id": str(uuid.uuid4()), "template_id": tpl["id"], "engine": "fake", "host": "node1",
                             "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "deleted", "project_id": "p1",
                             "user_id": "u", "decision": {"path": "warm", "size": {"vcpus": 1}},
                             "timings": {"x": 1}, "created_at": now, "claimed_at": now, "deleted_at": now})
                if len(hist) == 1000:
                    c.execute(models.Sandbox.__table__.insert(), hist)
                    hist = []
            if hist:
                c.execute(models.Sandbox.__table__.insert(), hist)
        if a.other_live:
            c.execute(models.Sandbox.__table__.insert(), [
                {"id": str(uuid.uuid4()), "template_id": tpl["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                 "memory_mb": 512, "disk_gb": 4, "status": "running", "project_id": "p1", "user_id": "u",
                 "created_at": now, "claimed_at": now} for _ in range(a.other_live)])
    with eng.connect() as c:
        c.exec_driver_sql("ANALYZE TABLE sandboxes")

    class Agent:
        def claim(self, ctx, host, sid, **kw):
            return {"timings": {"claim_total_ms": 0.0}}

    class Conductor:
        def post_claim(self, ctx, sid):
            pass

        def delete_sandbox(self, ctx, sid):
            pass

    app = api_app.build_app(conductor=Conductor(), agent=Agent())
    # find the API object to run after-answer work inline (no threads competing for the GIL in the measurement)
    api = None
    probe = app
    for _ in range(10):
        if isinstance(probe, api_app.API):
            api = probe
            break
        probe = getattr(probe, "application", None) or getattr(probe, "app", None) or (
            probe.__closure__ and next((c.cell_contents for c in probe.__closure__
                                        if callable(c.cell_contents)), None))
        if probe is None:
            break

    def create():
        req = webob.Request.blank("/v1/sandboxes", method="POST")
        req.headers["X-Project-Id"] = "p1"
        req.headers["X-User-Id"] = "alice"
        req.headers["X-Roles"] = "member,reader"
        req.body = json.dumps({"template": "tpl"}).encode()
        req.content_type = "application/json"
        RT.d = collections.Counter()
        t0 = time.perf_counter()
        resp = req.get_response(app)
        wall = (time.perf_counter() - t0) * 1000
        counts = RT.d
        RT.d = None
        assert resp.status_int == 201, resp.body
        sb = resp.json["sandbox"]
        return wall, sb["timings"], counts, sb

    for _ in range(a.warmup):
        create()
    hoststate._UP[0] = time.monotonic() + 3600   # the hosts list read stays cached during the run
    prof = None
    if a.profile:
        import cProfile
        prof = cProfile.Profile()
    rows = []
    for _ in range(a.n):
        if prof:
            prof.enable()
        rows.append(create())
        if prof:
            prof.disable()
    if prof:
        prof.dump_stats(a.profile)

    def col(f):
        return [f(r) for r in rows]

    out = {
        "wall_ms": col(lambda r: r[0]),
        "api_total_ms": col(lambda r: r[1]["api_total_ms"]),
        "checks_ms": col(lambda r: r[1]["checks_ms"]),
        "quota_ms": col(lambda r: r[1]["checks_detail_ms"]["quota"]),
        "template_ms": col(lambda r: r[1]["checks_detail_ms"]["template"]),
        "warm_db_claim_ms": col(lambda r: r[1]["warm_db_claim_ms"]),
        "agent_claim_ms": col(lambda r: r[1]["agent_claim_ms"]),
        "db_running_ms": col(lambda r: r[1]["db_running_ms"]),
        "db_ms": col(lambda r: r[1]["api_phases"]["db_ms"]),
        "db_queries": col(lambda r: r[1]["api_phases"]["db_queries"]),
        "cpu_ms": col(lambda r: r[1]["api_phases"]["cpu_ms"]),
    }
    print(f"{a.n} warm creates, deleted history rows {a.deleted}, quota {a.quota}")
    for k, v in out.items():
        print(f"  {k:18s} p50 {pct(v, 50):8.3f}  p90 {pct(v, 90):8.3f}  min {min(v):8.3f}")
    rt = collections.Counter()
    for r in rows:
        rt.update(r[2])
    print("  round trips per create:", {k: round(v / len(rows), 2) for k, v in sorted(rt.items())},
          "total", round(sum(rt.values()) / len(rows), 2))
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"summary": {k: {"p50": pct(v, 50), "p90": pct(v, 90)} for k, v in out.items()},
                       "round_trips": {k: v / len(rows) for k, v in rt.items()}}, f, indent=1)
    sample = rows[-1][1]
    print("  sample timings:", json.dumps(sample)[:600])
    return 0


if __name__ == "__main__":
    sys.exit(main())

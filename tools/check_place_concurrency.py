#!/usr/bin/env python3
"""Sandboxes that choose their host by its CPU at the same moment ([seam] place_by_cpu) against a real MariaDB, from several
processes as several conductors and API workers are:

- creates that record themselves on one host (db.sandbox_place), while its row is also written, as reports do: never more
  than fit;
- creates that choose among four hosts alike, as a conductor makes them (sandredu/conductor/bycpu.py): shared evenly;
- creates that go only where the sandbox gets its CPU, since a warm VM waits for them on a host that lacks it (`with_cpu`): as
  many as the hosts have it for, and no more;
- warm claims (db.sandbox_claim_warm with hoststate.by_cpu) over four hosts of different size, with --own of a project's own
  warm VMs first, as the API makes them: each takes a VM of its own, no host gets much more than its share, and a claim locks
  one VM and one host.

It DROPS AND CREATES sandredu's tables in the database it is given: a throwaway one only.

Usage: PYTHONPATH=<tree> tools/check_place_concurrency.py --db mysql+pymysql://root:<pw>@127.0.0.1:<port>/<db>
       [--processes 3] [--threads 8] [--rounds 20] [--room 6] [--warm 8] [--own 0]
       [--rtt MS] [--commit MS]   (put into every statement, and into every commit that wrote something: the network and the
                                  disks of a real database, for the times)
       [--no-lock]    (creates as they are without the lock: shows that this check sees it)
       [--any-host]   (warm claims as they are with place_by_cpu off, to compare the times)
"""
import argparse
import collections
import datetime
import multiprocessing as mp
import statistics
import threading
import time
import uuid

HOSTS = {"w1": (16, 5.3), "w2": (12, 1.8), "w3": (12, 2.8), "w4": (8, 0.1)}        # CPU threads, and used by others
NARROW = {"w1": (12, 6.0), "w2": (12, 12.0), "w3": (8, 0.0), "w4": (8, 7.5)}        # CPUs for 3, 0, 4 and 0 sandboxes of 2 vCPUs


def capacity(threads=24, busy=3.0):
    return {"sandboxes_cpu_max": "max 100000", "warm_on_networks": True,
            "cpu": {"threads": threads, "busy": busy, "sandboxes": 0.0, "waiting": 0.0}}


def setup(url, rtt=0.0, commit=0.0):
    from sqlalchemy import event

    from sandredu.common import context
    from sandredu.conf import CONF
    from sandredu.db import api as db
    CONF([], project="sandredu")
    CONF.set_override("connection", url, group="database")
    CONF.set_override("max_pool_size", 30, group="database")
    db.configure()
    if rtt or commit:
        def said(conn, cursor, statement, *_):
            conn.info["wrote"] = conn.info.get("wrote") or statement.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE")
            time.sleep(rtt / 1000)
        event.listen(db.get_engine(), "before_cursor_execute", said)
        event.listen(db.get_engine(), "commit", lambda c: time.sleep((rtt + commit * bool(c.info.pop("wrote", 0))) / 1000))
        event.listen(db.get_engine(), "rollback", lambda c: (c.info.pop("wrote", 0), time.sleep(rtt / 1000)))
    return db, context.get_admin_context()


def now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def new():
    return {"id": str(uuid.uuid4()), "template_id": "t", "engine": "fake", "vcpus": 2, "memory_mb": 1, "disk_gb": 1,
            "status": "building", "project_id": "p", "claimed_at": now()}


def create(a, db, ctx, r):
    return db.sandbox_place(ctx, new(), [f"h{r}"], now() - datetime.timedelta(seconds=90),
                            lambda host, load: load.get(host, (0, 0))[0] + 2 <= a.room, wait=True)


def choose(a, db, ctx, r, hosts=dict.fromkeys(HOSTS, ()), with_cpu=False):
    from sandredu.conductor import bycpu
    from sandredu.seam import base
    from sandredu.seam.default import DefaultSeam
    view = base.CloudView(hosts=[{"name": h, "capacity": capacity(*x)} for h, x in hosts.items()], templates=[], warm={})
    record = bycpu.Record(ctx, view, new())
    record.look()
    said = DefaultSeam().place(None, base.SizeDecision(2, 1, 1, "fake"), [base.HostCandidate(h, {}, {}, 0) for h in hosts], view)
    record.by_cpu = said.by_cpu
    host = record.on(said.hosts, with_cpu)
    return host and {"id": record.values["id"], "host": host}


def with_cpu(a, db, ctx, r):
    return choose(a, db, ctx, r, NARROW, True)


def claim(a, db, ctx, r):
    from sandredu.common import hoststate
    names = hoststate.up_hosts(ctx)
    for own in [{"preplugged": {"network_id": "net", "groups": None}}] * bool(a.own) + [{}]:
        got = db.sandbox_claim_warm(ctx, f"t{r}", 2, 512, {"project_id": "p", "decision": {"path": "warm"}}, hosts=names,
                                    usage_check=lambda usage: None, order=None if a.any_host else hoststate.by_cpu(names, 2), **own)
        if got is not None:
            return got


def worker(a, what, k, bar, out):
    if a.no_lock:                                     # before sandredu.db.api makes its statements
        from sqlalchemy import sql
        sql.Select.with_for_update = lambda self, *x, **kw: self
    db, ctx = setup(a.db, a.rtt, a.commit)
    for r in range(a.rounds):
        go = threading.Barrier(a.threads)

        def one():
            db.host_vcpus(ctx, now())                 # connected
            go.wait()
            t = time.perf_counter()
            try:
                got, e = what(a, db, ctx, r), None
            except Exception as x:  # noqa: BLE001
                got, e = None, f"{type(x).__name__}: {x}"[:200]
            out.put((r, got and got["id"], got and got["host"], time.perf_counter() - t, e))
        bar.wait()
        ts = [threading.Thread(target=one) for _ in range(a.threads)]
        for t in ts:
            t.start()
        if k == 0 and what is create:
            for _ in range(5):
                db.host_update(ctx, f"h{r}", {"capacity": {"at": time.time()}})
        for t in ts:
            t.join()
        if bar.wait() == 0 and what is not create:    # what runs there belongs to its round alone: each counts all that do
            from sqlalchemy import text
            with db.get_engine().begin() as c:
                c.execute(text("UPDATE sandboxes SET status='paused' WHERE status IN ('building', 'claiming')"))


def run(a, what):
    """[(round, id, host, seconds, error)]"""
    ctx = mp.get_context("spawn")
    bar, out = ctx.Barrier(a.processes), ctx.Queue()
    ps = [ctx.Process(target=worker, args=(a, what, k, bar, out)) for k in range(a.processes)]
    for p in ps:
        p.start()
    got = [out.get(timeout=100) for _ in range(a.processes * a.threads * a.rounds)]
    for p in ps:
        p.join()
    return got


def said(got):
    ms, errors = sorted(t * 1000 for *_, t, _ in got), [e for *_, e in got if e]
    return f"ms p50 {ms[len(ms) // 2]:.1f} p90 {ms[int(len(ms) * .9)]:.1f} max {ms[-1]:.1f}; {len(errors)} errors {errors[:2]}", errors


def spread(a, got):
    """(what each round gave each host, the fullest host of any round, in words)"""
    where = [collections.Counter(h for r, _, h, *_ in got if r == k and h) for k in range(a.rounds)]
    top = [max(w.values(), default=0) for w in where]
    return where, max(top), f"the fullest host got {statistics.mean(top):.1f} on average and {max(top)} at most"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    for n, d in (("processes", 3), ("threads", 8), ("rounds", 20), ("room", 6), ("warm", 8), ("own", 0), ("rtt", 0.0), ("commit", 0.0)):
        ap.add_argument(f"--{n}", type=type(d), default=d)
    ap.add_argument("--no-lock", action="store_true")
    ap.add_argument("--any-host", action="store_true")
    a = ap.parse_args()
    db, ctx = setup(a.db)
    from sqlalchemy import text

    from sandredu.db import models
    eng = db.get_engine()

    def fresh(hosts, rows=()):
        models.Base.metadata.drop_all(eng)
        models.Base.metadata.create_all(eng)
        for h, values in hosts.items():
            db.host_upsert(ctx, h, {"engines": ["fake"], **values})
        with eng.begin() as c:
            if rows:
                c.execute(models.Sandbox.__table__.insert(), rows)
            c.execute(text("ANALYZE TABLE sandboxes"))
    n, rounds = a.processes * a.threads, f"{a.rounds} rounds of {a.processes * a.threads} at once"
    fresh({f"h{r}": {"capacity": {}, "disabled": True} for r in range(a.rounds)})
    got, want = run(a, create), min(a.room // 2, n)
    per = {sum(bool(i) for r, i, *_ in got if r == k) for k in range(a.rounds)}
    rows = {x // 2 for x, _ in db.host_vcpus(ctx, datetime.datetime(2000, 1, 1)).values()}
    text_, errors = said(got)
    ok = per == rows == {want} and not errors
    print(f"creates on one host: {rounds} for {want} places: taken {sorted(per)}, in the database {sorted(rows)}; "
          f"{text_}: {'OK' if ok else 'NOT OK'}")

    fresh({h: {"capacity": capacity()} for h in HOSTS})
    got = run(a, choose)
    _, most, fullest = spread(a, got)
    text_, errors = said(got)
    fine = sum(bool(h) for _, _, h, *_ in got) == n * a.rounds and not errors and most <= -(-n // 4) + 1 + n // 12
    ok = ok and fine
    print(f"creates on four hosts alike: {rounds}: {fullest} (even: {n / 4:g}); {text_}: {'OK' if fine else 'NOT OK'}")

    fresh({h: {"capacity": capacity(*x)} for h, x in NARROW.items()})
    got = run(a, with_cpu)
    where, *_ = spread(a, got)
    text_, errors = said(got)
    fine = not errors and (where == [{"w1": 3, "w3": 4}] * a.rounds if n >= 7 else max(sum(w.values()) for w in where) == n)
    ok = ok and fine
    print(f"creates only where they get their CPU: {rounds} for 3 and 4 places: {sorted({tuple(sorted(w.items())) for w in where})}; "
          f"{text_}: {'OK' if fine else 'NOT OK'}")

    warm = [dict(id=str(uuid.uuid4()), template_id=f"t{r}", engine="fake", host=h, vcpus=2, memory_mb=512, disk_gb=1, status="warm",
                 created_at=now(), **own) for r in range(a.rounds) for h in HOSTS for own in
            [{"warm_project_id": "p", "network_id": "net", "warm_groups": db.groups_key(None)}] * a.own
            + [dict.fromkeys(("warm_project_id", "network_id", "warm_groups"))] * a.warm]
    fresh({h: {"capacity": capacity(*x)} for h, x in HOSTS.items()}, warm)
    if not a.any_host:                                        # what one claim locks: its VM (in the index and the row), its host
        for own in [{"warm_project_id": "p", "network_id": "net", "warm_groups": db.groups_key(None)}] * bool(a.own) + [{}]:
            with eng.connect() as c, c.begin():
                assert c.execute(db._sb_pick_stmt(True, True, one=True, alone=True, preplugged=bool(own)), {
                    "template_id": "t0", "vcpus": 2, "memory_mb": 512, "host": "w1", **own}).first()
                time.sleep(0.3)                               # innodb_trx is read again every 0.1 s
                locked = c.execute(text("SELECT trx_rows_locked FROM information_schema.innodb_trx WHERE trx_mysql_thread_id = "
                                        "connection_id()")).scalar()
                c.rollback()
            ok = ok and locked == 3
            print(f"one claim {'of a project' if own else 'of the shared ones'} locks {locked} index records (3: its VM's two and "
                  "its host's)")
    got, want = run(a, claim), a.rounds * min(n, 4 * (a.warm + a.own))
    ids = [i for _, i, *_ in got if i]
    where, most, fullest = spread(a, got)
    text_, errors = said(got)
    fine = len(ids) == len(set(ids)) == want and not errors and (a.any_host or most <= n / 4 + 2 + n // 12)
    print(f"warm claims: {rounds}, {a.own} of the project's own and {a.warm} shared warm VMs on each of 4 hosts: {len(ids)} of "
          f"{want} taken, {len(ids) - len(set(ids))} twice; {fullest} (even: {n / 4:g}), mean "
          f"{ {h: round(sum(w[h] for w in where) / a.rounds, 1) for h in HOSTS} }; {text_}: {'OK' if fine else 'NOT OK'}")
    return 0 if ok and fine else 1


if __name__ == "__main__":
    raise SystemExit(main())

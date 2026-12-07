#!/usr/bin/env python3
"""db/ping.py against a real MariaDB (3 Dec 2026, decision P40 (b)): a warm claim and a running write whose pooled
connection the server ended a moment after its last use (as a ProxySQL or Galera restart would) still succeed, by one
more run on a pinged connection, and nothing else is claimed.

It DROPS AND CREATES sandredu's tables in the database it is given: a throwaway one only.

Usage: PYTHONPATH=<tree> tools/check_recent_ping.py --db mysql+pymysql://root:<pw>@127.0.0.1:<port>/<db>
Prints one line per check and exits 1 on the first that fails.
"""

from __future__ import annotations

import argparse
import logging
import sys
import uuid

import pymysql


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    args = ap.parse_args()

    from sqlalchemy.engine import make_url

    from sandredu.common import context
    from sandredu.conf import CONF
    from sandredu.db import api as db, ping

    CONF([], project="sandredu-check")
    db.configure(args.db)
    eng = db.get_engine()
    from sandredu.db import models
    models.Base.metadata.drop_all(eng)
    models.Base.metadata.create_all(eng)
    url = make_url(args.db)
    admin = pymysql.connect(host=url.host, port=url.port or 3306, user=url.username, password=url.password,
                            database=url.database, autocommit=True)

    retried: list[str] = []

    class Seen(logging.Handler):
        def emit(self, record):
            if "found its connection lost" in record.getMessage():
                retried.append(record.getMessage().split(":")[0])

    logging.getLogger(ping.__name__).addHandler(Seen())
    logging.getLogger(ping.__name__).setLevel(logging.INFO)
    ctx = context.get_admin_context()
    failed = 0

    def check(what: str, ok: bool) -> None:
        nonlocal failed
        print(("ok: " if ok else "FAILED: ") + what)
        failed += 0 if ok else 1

    def kill_pool() -> int:
        cur = admin.cursor()
        cur.execute("SELECT id FROM information_schema.processlist WHERE user = %s AND id <> CONNECTION_ID() "
                    "AND db = %s", (url.username, url.database))
        ids = [r[0] for r in cur.fetchall()]
        for i in ids:
            cur.execute(f"KILL {int(i)}")
        return len(ids)

    for _ in range(3):
        db.sandbox_create(ctx, {"id": str(uuid.uuid4()), "template_id": "t1", "engine": "fake", "host": "node1",
                                "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "warm"})
    owner = {"project_id": "p1", "user_id": "u1", "decision": {}}
    first = db.sandbox_claim_warm(ctx, "t1", 1, 512, owner, usage_check=lambda usage: None)
    check("a first claim took a warm VM", first is not None)
    check("the engine's dialect has the recent ping", getattr(eng.dialect, ping._MARK, False))

    killed = kill_pool()
    second = db.sandbox_claim_warm(ctx, "t1", 1, 512, owner, usage_check=lambda usage: None)
    check(f"a claim right after the server ended its pooled connections ({killed}) took a VM",
          second is not None and second["id"] != first["id"])
    check("it ran once more after a statement found the connection lost", retried == ["_claim_warm_once"])
    rows = db.sandbox_list(ctx, project_id="p1")
    check("two VMs claimed, no more", sorted(r["id"] for r in rows) == sorted([first["id"], second["id"]]))

    retried.clear()
    killed = kill_pool()
    db.sandbox_set_running(ctx, second["id"], {"status": "running"})
    check(f"a running write right after the server ended its pooled connections ({killed}) wrote the row",
          db.sandbox_get(ctx, second["id"])["status"] == "running")
    check("it ran once more after its statement found the connection lost", retried == ["sandbox_set_running"])

    retried.clear()
    killed = kill_pool()
    rows = db.sandbox_list(ctx, project_id="p1")            # not hot: its checkout pings and finds the loss itself
    check(f"a transaction outside hot() pings and reconnects by itself ({killed} ended)",
          len(rows) == 2 and retried == [])
    admin.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

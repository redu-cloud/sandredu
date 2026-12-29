"""The whole stack in one process under concurrent creates, commands and deletes while the warm planner and the
reconciler run, as the soak does in the test cloud: afterwards nothing is left half done (rows, owner processes,
Placement allocations, the agent's bookkeeping). The fixes of 2026-11-07 changed how destroys, starts and cleanups
meet; this checks they still add up under load (fake engine, about 10 s)."""

import threading
import time

from sandredu.common import context
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)

WORKERS = 4
CYCLES = 15


def _sqlite_waits_for_writers():
    """SQLite answers "database is locked" at once when two transactions that began as readers both want to
    write, which MariaDB never does: every transaction takes the write lock when it begins and the others wait (a
    busy timeout), so this test sees the service's behaviour, not SQLite's (SQLAlchemy's pysqlite recipe)."""
    from sqlalchemy import event

    engine = db._main.writer.get_engine()
    if engine.dialect.name != "sqlite":                # SANDREDU_TEST_DB (tests/conftest.py): the real thing
        return

    def _connect(dbapi_conn, record):  # noqa: ARG001 - oslo.db already turns pysqlite's own BEGIN off
        dbapi_conn.execute("PRAGMA busy_timeout=30000")

    def _begin(conn):                                  # before oslo.db's listener, which then emits no BEGIN
        if "in_transaction" not in conn.info:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.info["in_transaction"] = True

    event.listen(engine, "connect", _connect)
    event.listen(engine, "begin", _begin, insert=True)
    engine.dispose()


def test_concurrent_creates_and_deletes_leave_nothing_behind(stack):  # noqa: F811
    app, c, agent, fp = stack["app"], stack["conductor"], stack["agent"], stack["fp"]
    _sqlite_waits_for_writers()
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    c.plan_warm()
    wait_warm(2)
    stop = threading.Event()
    errors: list[str] = []
    sqlite_locked: list = []
    created: list[str] = []
    lock = threading.Lock()

    def background():                        # what the conductor's loops do meanwhile
        while not stop.is_set():
            try:
                c.plan_warm()
                c.reconcile()
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(f"background: {type(e).__name__}: {e}")
            time.sleep(0.05)

    def worker(n: int):
        for _ in range(CYCLES):
            st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
            if st != 201:
                if st == 503:                # no room for a cold create at that moment: fine under this load
                    continue
                if st == 500 and "OperationalError" in str(body):
                    # SQLite's "database is locked" for the warm claim's transaction, which rolls back whole
                    # (MariaDB queues writers instead); it must leave nothing behind, which the end checks see
                    with lock:
                        sqlite_locked.append(body)
                    continue
                with lock:
                    errors.append(f"create {st}: {body}")
                continue
            sid = body["sandbox"]["id"]
            with lock:
                created.append(sid)
            st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
            if st != 200:
                with lock:
                    errors.append(f"exec {st}: {body}")
            st, body = call(app, "DELETE", f"/v1/sandboxes/{sid}")
            if st != 204:
                with lock:
                    errors.append(f"delete {st}: {body}")

    bg = threading.Thread(target=background, daemon=True)
    bg.start()
    ws = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(WORKERS)]
    for t in ws:
        t.start()
    for t in ws:
        t.join(60)
    stop.set()
    bg.join(10)
    app.drain()
    agent.drain()
    c.plan_warm()
    wait_warm(2)
    agent.drain()

    assert not errors, errors[:5]
    # enough load got through; how many warm claims SQLite refused depends on the machine (CI: 21 to 28 of 60, here
    # under 10), and every check below held in each of those runs
    assert len(created) >= WORKERS * CYCLES // 4, (len(created), len(sqlite_locked))
    ctx = context.get_admin_context()
    for sid in created:                                          # every sandbox it made is gone, row and VM
        assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted", sid
        assert sid not in agent.shims.clients, sid
        assert sid not in fp.allocs, sid
    live = {s["id"] for s in db.sandbox_list(ctx, include_warm=True)}
    assert set(agent.shims.clients) == live                       # only the warm VMs run
    assert set(fp.allocs) == live                                 # and only they hold Placement room
    assert not agent._starting and not agent._cleanup_running and not agent._destroy_requested

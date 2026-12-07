"""reqtimer: a request's phases, its Server-Timing header and its slow-request log line (2 Dec 2026)."""

import logging
import time

import sqlalchemy as sa

from sandredu.common import reqtimer


def _call(app, path="/v1/sandboxes/x/exec", method="POST"):
    seen = {}

    def start_response(status, headers, exc_info=None):
        seen["status"], seen["headers"] = status, dict(headers)

    body = b"".join(app({"PATH_INFO": path, "REQUEST_METHOD": method}, start_response))
    return seen, body


def test_outside_a_request_everything_is_a_no_op():
    reqtimer.end()
    reqtimer.add("db", 0.5, count=1)
    reqtimer.count("db_connect")
    with reqtimer.phase("agent", "exec"):
        pass
    reqtimer.app_start("sandbox_exec")
    assert reqtimer.snapshot() == {}


def test_phases_add_up_and_reach_the_header_and_the_answer():
    seen_in_handler = {}

    def api(environ, start_response):
        time.sleep(0.004)                      # middlewares and the token, before the dispatch
        reqtimer.app_start("sandbox_exec")
        with reqtimer.phase("agent", "exec"):
            time.sleep(0.010)
        with reqtimer.phase("conductor", "resume_allocation"):
            time.sleep(0.003)
        reqtimer.add("db", 0.002, count=2)
        reqtimer.add("slot", 0.001, count=1)
        seen_in_handler.update(reqtimer.snapshot())
        start_response("200 OK", [("Content-Type", "application/json")])
        return [b"{}"]

    seen, body = _call(reqtimer.middleware(api))
    s = seen_in_handler
    assert body == b"{}"
    assert s["pre_ms"] >= 4 and s["agent_ms"] >= 10 and s["conductor_ms"] >= 3
    assert s["db_ms"] >= 2 and s["db_queries"] == 2 and s["slot_ms"] >= 1
    assert s["total_ms"] >= s["pre_ms"] + s["app_ms"] - 0.5
    assert abs(s["other_ms"] - (s["app_ms"] - s["db_ms"] - s["agent_ms"] - s["conductor_ms"] - s["slot_ms"])) < 0.05
    st = seen["headers"]["Server-Timing"]
    for name in ("total;dur=", "pre;dur=", "app;dur=", "db;dur=", "agent;dur=", "conductor;dur=", "cpu;dur="):
        assert name in st
    assert 'db;desc="2 queries, 0 connects, 0 commits, 0 rollbacks (0 not sent), 0 pings (0 skipped)"' in st
    assert reqtimer.snapshot() == {}           # the thread's record cleared after the answer


def test_a_slow_request_is_logged_once_with_its_phases(caplog):
    def api(environ, start_response):
        reqtimer.app_start("sandbox_show")
        with reqtimer.phase("agent", "status"):
            time.sleep(reqtimer.SLOW_LOG_MS / 1000 + 0.005)
        start_response("200 OK", [])
        return [b""]

    with caplog.at_level(logging.INFO, logger="sandredu.common.reqtimer"):
        _call(reqtimer.middleware(api), path="/v1/sandboxes/x", method="GET")
    lines = [r.getMessage() for r in caplog.records if "request timing" in r.getMessage()]
    assert len(lines) == 1
    assert "GET sandbox_show 200" in lines[0] and "agent" in lines[0] and "status" in lines[0]


def test_a_fast_request_is_not_logged(caplog):
    def api(environ, start_response):
        reqtimer.app_start("sandbox_show")
        start_response("200 OK", [])
        return [b""]

    with caplog.at_level(logging.INFO, logger="sandredu.common.reqtimer"):
        _call(reqtimer.middleware(api), path="/v1/sandboxes/x", method="GET")
    assert not [r for r in caplog.records if "request timing" in r.getMessage()]


def test_the_health_check_passes_untimed():
    def api(environ, start_response):
        start_response("200 OK", [])
        return [b"ok"]

    seen, _ = _call(reqtimer.middleware(api), path="/healthcheck", method="GET")
    assert "Server-Timing" not in seen["headers"]


def test_a_failing_handler_still_clears_the_record():
    def api(environ, start_response):
        reqtimer.app_start("sandbox_exec")
        raise RuntimeError("boom")

    try:
        _call(reqtimer.middleware(api))
    except RuntimeError:
        pass
    assert reqtimer.snapshot() == {}


def test_sql_time_and_new_connections_count_for_the_request():
    reqtimer.install_db_hooks()
    engine = sa.create_engine("sqlite://")
    reqtimer.begin()
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("select 1"))
            conn.execute(sa.text("select 2"))
        s = reqtimer.snapshot()
    finally:
        reqtimer.end()
    assert s["db_queries"] == 2 and s["db_ms"] >= 0 and s["db_connects"] == 1


def test_the_conductor_client_times_its_calls_and_passes_the_rest_through():
    from sandredu.conductor.rpcapi import _Timed

    class Client:
        def call(self, ctx, method, **kw):
            time.sleep(0.002)
            return {"method": method, **kw}

        def prepare(self, **kw):
            return "prepared"

    c = _Timed(Client())
    reqtimer.begin()
    try:
        assert c.call(None, "resume_allocation", sandbox_id="s") == {"method": "resume_allocation", "sandbox_id": "s"}
        assert c.prepare(fanout=True) == "prepared"
        s = reqtimer.snapshot()
        t = reqtimer.end()
    finally:
        reqtimer.end()
    assert s["conductor_ms"] >= 2 and t["what"]["conductor"] == ["resume_allocation"]


# -- the timers of redu's speed plan of 4 Dec 2026: the database's round trips, an owner process's steps ---------------

def test_parts_and_the_databases_counts_reach_the_header_and_the_slow_log(caplog):
    def api(environ, start_response):
        reqtimer.app_start("sandbox_action")
        reqtimer.add("commit", 0.0012, count=1)
        reqtimer.add("rollback", 0.0004, count=2)
        reqtimer.count("rollback_unsent", 3)
        reqtimer.add("ping", 0.0005, count=1)
        reqtimer.count("ping_skipped", 2)
        reqtimer.add("owner", 0.0011)
        reqtimer.add("unpause", 0.0007)
        reqtimer.add("clock", 0.0003)
        with reqtimer.phase("agent", "action"):
            time.sleep(reqtimer.SLOW_LOG_MS / 1000 + 0.005)
        start_response("200 OK", [])
        return [b"{}"]

    with caplog.at_level(logging.INFO, logger="sandredu.common.reqtimer"):
        seen, _ = _call(reqtimer.middleware(api), path="/v1/sandboxes/x/action")
    st = seen["headers"]["Server-Timing"]
    for entry in ("commit;dur=1.2", "rollback;dur=0.4", "ping;dur=0.5", "owner;dur=1.1", "unpause;dur=0.7",
                  "clock;dur=0.3"):
        assert entry in st, (entry, st)
    assert 'db;desc="0 queries, 0 connects, 1 commits, 2 rollbacks (3 not sent), 1 pings (2 skipped)"' in st
    # every timed entry's name is lower-case letters only, as redu's reader takes them (engine_<name>; it splits on
    # commas and skips what is not name;dur=ms, as the desc's words)
    import re
    for entry in st.split(","):
        if ";dur=" in entry:
            assert re.fullmatch(r"\s*[a-z]+;dur=-?[0-9.]+\s*", entry), entry
    [line] = [r.getMessage() for r in caplog.records if "request timing" in r.getMessage()]
    # the line as before up to its closing parenthesis, then the new words
    head, tail = line.split("other ", 1)[1].split(")", 1)
    float(head)
    assert tail == ("; database: commit 1.20 ms in 1, rollback 0.40 ms in 2 (3 not sent), ping 0.50 ms in 1 (2 "
                    "skipped); parts: owner 1.10, unpause 0.70, clock 0.30"), tail


def test_parts_are_kept_out_of_the_snapshot_and_nothing_outside_a_request():
    reqtimer.end()
    reqtimer.add("commit", 0.001, count=1)
    assert reqtimer.parts() == {} and reqtimer.db_counts() == {} and reqtimer.parts_text(None) == ""
    reqtimer.begin()
    try:
        reqtimer.add("commit", 0.001, count=1)
        reqtimer.add("owner", 0.002)
        s = reqtimer.snapshot()
        assert not [k for k in s if k.startswith(("commit", "owner"))]     # a create's api_phases keep their keys
        assert reqtimer.parts() == {"commit": 1.0, "owner": 2.0}
        assert reqtimer.db_counts() == {"commit": 1, "rollback": 0, "rollback_unsent": 0, "ping": 0,
                                        "ping_skipped": 0}
    finally:
        reqtimer.end()


def test_a_collection_in_a_request_is_timed_into_it_and_outside_one_nothing():
    import gc

    reqtimer.begin()
    gc.collect()                                     # a full collection, in this request's thread
    t = reqtimer.end()
    assert t["ms"]["gc"] > 0 and t["n"]["gc"] >= 1
    assert t["ms"]["gcfull"] > 0 and t["n"]["gcfull"] >= 1
    assert {"gc", "gcfull"} <= set(reqtimer.parts(t))   # so they reach the Server-Timing header, as redu reads it
    gc.collect()                                     # outside a request: nothing recorded, nothing raised
    assert reqtimer.end() is None


def test_the_worker_freezes_what_it_made_at_its_start():
    import gc

    from sandredu.wsgi import api as wsgi_api

    try:
        assert wsgi_api.freeze_startup_objects() > 0
        assert gc.get_freeze_count() > 0
    finally:
        gc.unfreeze()

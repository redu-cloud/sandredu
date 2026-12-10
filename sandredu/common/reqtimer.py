"""Where an API request's time goes, phase by phase (2 Dec 2026).

Measured on a live cloud that morning (its API's logs and its load balancer's, which logs every API request with its queue,
connect and server times): about 30 % of reads and commands took 40 to 100 ms in this API against 5 to 20 ms for the
rest, with no time queued in haproxy (Tw 0) or connecting (Tc 0 to 1 ms), so the time is spent inside the API process.
This module says where, for every request, at the cost of a few clock reads per request and per SQL statement:

- pre:       from the outermost middleware to the API's own dispatch (request id, proxy headers, body limit, token)
- app:       the API's handler, from its dispatch to its answer
- db:        SQL statements run by this request's thread (SQLAlchemy's cursor events), with their count, and the new
             database connections opened meanwhile (a pool connection older than [database] connection_recycle_time
             is replaced on its next use)
- agent:     calls to a host agent (data path or RPC), by method
- conductor: RPC calls to the conductor, by method
- slot:      time waited for an exec slot ([api] max_execs_per_project)
- wake:      waking a suspended sandbox for a call that needs its VM (its agent, conductor and SQL time included)
- cpu:       this thread's own CPU time (time.thread_time): a request whose app time is far above its cpu, db, agent
             and conductor time waited for something else, most often the interpreter lock held by another thread
- other:     app minus db, agent, conductor and slot

Beside them, parts inside those phases that have names of their own (redu's speed plan of 4 Dec 2026, its timers): the
database's COMMIT, ROLLBACK and ping (COM_PING) round trips, which are not cursor statements and so are inside `other`
(db/rollbacks.py, db/ping.py), with how many were sent and how many a connection did without (a ROLLBACK not needed,
a ping skipped); and an owner process's own steps of a pause or resume (`owner`, `pause` or `unpause`, `clock`) with
the host agent's time on the request (`hostagent`), which are inside `agent`; and `pre`'s own parts (5 Dec 2026, before
any change to the token's check: engine-web-checks E11): `auth`, keystonemiddleware's (the token from memcached and all
its checks), and `dispatch`, the API's own request object and route (app_start).

Every answer carries them as a Server-Timing header (name;dur=ms, each part under its name; the counts in the db
entry's desc), and a request slower than SLOW_LOG_MS is logged with them at INFO, one line, so a slow mode is found
from the API log without a client change. Outside a request (a background thread, the conductor, the agent) every
function here does nothing.
"""

from __future__ import annotations

import contextlib
import gc
import logging
import threading
import time
from typing import Any, Iterator, Optional

LOG = logging.getLogger(__name__)

SLOW_LOG_MS = 30.0
_local = threading.local()


def _on_gc(phase: str, info: dict) -> None:
    """A garbage collection run in a request's thread, timed into that request (6 Dec 2026): `gc`, its ms and how many ran, and `gcfull` the full (generation 2) ones alone (letters only:
    redu reads `[a-z]+` names). redu's sandbox benchmark runs that day showed creates whose own CPU time (`cpu`) was 20
    to 39 ms against 7 at the median, with nothing else above its usual; this part says whether a collection was that
    time. A collection runs in the thread whose allocation triggered it, so it is that request's; outside a request
    nothing is recorded. Never raises."""
    try:
        t = _cur()
        if t is None:
            return
        if phase == "start":
            t["gc0"] = time.perf_counter()
        elif phase == "stop" and t.get("gc0") is not None:
            took = time.perf_counter() - t.pop("gc0")
            add("gc", took, count=1)
            if info.get("generation") == 2:
                add("gcfull", took, count=1)
    except Exception:  # noqa: BLE001 - a callback that raised would be printed for every collection
        pass


if _on_gc not in gc.callbacks:
    gc.callbacks.append(_on_gc)


def _cur() -> Optional[dict[str, Any]]:
    return getattr(_local, "t", None)


def begin() -> None:
    _local.t = {"t0": time.perf_counter(), "cpu0": time.thread_time(), "app0": None, "action": None,
                "ms": {}, "n": {}, "what": {}, "marks": {}}


def end() -> Optional[dict[str, Any]]:
    """The request's timings, and the thread's record cleared."""
    t = _cur()
    _local.t = None
    return t


def app_start(action: Optional[str]) -> None:
    """The API's dispatch reached: the time before it is `pre`. With the marks build_app sets, `pre` is split (redu's
    speed plan of 4 Dec 2026, S3, engine-web-checks E11's measurement first): `auth`, from where keystonemiddleware
    takes the request ("auth") to where it hands it to the API ("api": the token from memcached, its key derivation,
    MAC and decryption, the identity headers); `dispatch`, from there to here (the API's request object and its route).
    The rest of `pre` is the middlewares before them (request id, proxy headers, the body's size limit)."""
    t = _cur()
    if t is not None:
        t["app0"] = time.perf_counter()
        t["action"] = action
        marks = t.get("marks") or {}
        api = marks.get("api")
        if api is not None:
            if marks.get("auth") is not None:
                t["ms"]["auth"] = (api - marks["auth"]) * 1000
            t["ms"]["dispatch"] = (t["app0"] - api) * 1000


def mark(name: str) -> None:
    """A point of `pre` reached (build_app: "auth", "api"); app_start turns them into parts."""
    t = _cur()
    if t is not None:
        t["marks"][name] = time.perf_counter()


def add(name: str, seconds: float, count: int = 0, what: Optional[str] = None) -> None:
    t = _cur()
    if t is None:
        return
    t["ms"][name] = t["ms"].get(name, 0.0) + seconds * 1000
    if count:
        t["n"][name] = t["n"].get(name, 0) + count
    if what:
        seen = t["what"].setdefault(name, [])
        if what not in seen:
            seen.append(what)


def count(name: str, n: int = 1) -> None:
    t = _cur()
    if t is not None:
        t["n"][name] = t["n"].get(name, 0) + n


@contextlib.contextmanager
def phase(name: str, what: Optional[str] = None) -> Iterator[None]:
    if _cur() is None:
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        add(name, time.perf_counter() - t0, count=1, what=what)


# the phases snapshot() reports under keys of its own; every other name added is a part (parts())
_PHASES = ("db", "agent", "conductor", "slot", "wake")
# counts of the database's round trips beside its statements, in the order they are logged
DB_COUNTS = ("commit", "rollback", "rollback_unsent", "ping", "ping_skipped")


def parts(t: Optional[dict[str, Any]] = None) -> dict[str, float]:
    """The record's parts beside its phases, in ms (rounded): the database's commit, rollback and ping, an owner
    process's steps. Names of lower-case letters only, which Server-Timing readers take (redu: engine_<name>)."""
    t = t if t is not None else _cur()
    if t is None:
        return {}
    return {k: round(v, 3) for k, v in t["ms"].items() if k not in _PHASES}


def db_counts(t: Optional[dict[str, Any]] = None) -> dict[str, int]:
    """How many COMMITs, ROLLBACKs and pings the request's thread sent, and how many it did without."""
    t = t if t is not None else _cur()
    if t is None:
        return {}
    return {k: t["n"].get(k, 0) for k in DB_COUNTS}


def snapshot(t: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The phases so far (or of a finished request) in ms, rounded: what a handler puts in its answer's timings."""
    t = t if t is not None else _cur()
    if t is None:
        return {}
    now = time.perf_counter()
    app0 = t["app0"] if t["app0"] is not None else now
    ms = t["ms"]
    app = (now - app0) * 1000
    out = {
        "total_ms": round((now - t["t0"]) * 1000, 2),
        "pre_ms": round((app0 - t["t0"]) * 1000, 2),
        "app_ms": round(app, 2),
        "db_ms": round(ms.get("db", 0.0), 2), "db_queries": t["n"].get("db", 0), "db_connects": t["n"].get("db_connect", 0),
        "agent_ms": round(ms.get("agent", 0.0), 2), "conductor_ms": round(ms.get("conductor", 0.0), 2),
        "slot_ms": round(ms.get("slot", 0.0), 2), "wake_ms": round(ms.get("wake", 0.0), 2),
        "cpu_ms": round((time.thread_time() - t["cpu0"]) * 1000, 2),
    }
    out["other_ms"] = round(app - ms.get("db", 0.0) - ms.get("agent", 0.0) - ms.get("conductor", 0.0) - ms.get("slot", 0.0), 2)
    return out


def header(s: dict[str, Any], t: Optional[dict[str, Any]] = None) -> str:
    """A Server-Timing header value: name;dur=ms entries, the record `t`'s parts after the phases, and the database's
    counts in the db entry's desc."""
    out = [f"{k[:-3]};dur={v}" for k, v in s.items() if k.endswith("_ms")]
    out += [f"{k};dur={round(v, 2)}" for k, v in parts(t).items()] if t is not None else []
    desc = f"{s.get('db_queries', 0)} queries, {s.get('db_connects', 0)} connects"
    if t is not None:
        n = db_counts(t)
        desc += (f", {n['commit']} commits, {n['rollback']} rollbacks ({n['rollback_unsent']} not sent), "
                 f"{n['ping']} pings ({n['ping_skipped']} skipped)")
    out.append(f"db;desc=\"{desc}\"")
    return ", ".join(out)


def parts_text(t: Optional[dict[str, Any]]) -> str:
    """The parts and the database's counts as the slow log's last words."""
    if t is None:
        return ""
    n, ms = db_counts(t), parts(t)
    text = (f"; database: commit {ms.get('commit', 0.0):.2f} ms in {n['commit']}, rollback "
            f"{ms.get('rollback', 0.0):.2f} ms in {n['rollback']} ({n['rollback_unsent']} not sent), ping "
            f"{ms.get('ping', 0.0):.2f} ms in {n['ping']} ({n['ping_skipped']} skipped)")
    rest = [f"{k} {v:.2f}" for k, v in ms.items() if k not in ("commit", "rollback", "ping")]
    return text + (f"; parts: {', '.join(rest)}" if rest else "")


def middleware(app):
    """The outermost WSGI layer: starts the request's record, adds Server-Timing to its answer, logs it when slow.
    The health check passes through untimed (Kolla and haproxy ask it every few seconds)."""

    def timed(environ, start_response):
        if environ.get("PATH_INFO", "").rstrip("/") == "/healthcheck":
            return app(environ, start_response)
        begin()
        state: dict[str, Any] = {}

        def sr(status, headers, exc_info=None):
            try:
                s = snapshot()
                state["s"], state["status"] = s, status
                headers.append(("Server-Timing", header(s, _cur())))
            except Exception:  # noqa: BLE001 - a timing never changes an answer
                LOG.debug("request timing: no Server-Timing", exc_info=True)
            return start_response(status, headers, exc_info) if exc_info is not None else start_response(status, headers)

        t = None
        try:
            return app(environ, sr)
        finally:
            t = end()
            try:
                s = state.get("s") or (snapshot(t) if t is not None else None)
                if s and s["total_ms"] >= SLOW_LOG_MS:
                    what = {k: ",".join(v) for k, v in (t or {}).get("what", {}).items()}
                    LOG.info("request timing: %s %s %s %s: total %.1f ms (pre %.1f, app %.1f: db %.1f in %d queries "
                             "and %d connects, agent %.1f %s, conductor %.1f %s, slot %.1f, wake %.1f, cpu %.1f, "
                             "other %.1f)%s",
                             environ.get("REQUEST_METHOD"), (t or {}).get("action") or environ.get("PATH_INFO"),
                             (state.get("status") or "").split(" ")[0], threading.get_ident(), s["total_ms"],
                             s["pre_ms"], s["app_ms"], s["db_ms"], s["db_queries"], s["db_connects"], s["agent_ms"],
                             what.get("agent", ""), s["conductor_ms"], what.get("conductor", ""), s["slot_ms"],
                             s["wake_ms"], s["cpu_ms"], s["other_ms"], parts_text(t))
            except Exception:  # noqa: BLE001
                LOG.debug("request timing: not logged", exc_info=True)

    return timed


_hooks_installed = False


def install_db_hooks() -> None:
    """SQL time and new connections counted for the request whose thread runs them (SQLAlchemy events on every
    engine and pool of this process). Once per process: the API's build_app calls it."""
    global _hooks_installed
    if _hooks_installed:
        return
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.pool import Pool

    @event.listens_for(Engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        conn.info.setdefault("reqtimer_t0", []).append(time.perf_counter())

    @event.listens_for(Engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        stack = conn.info.get("reqtimer_t0")
        if stack:
            add("db", time.perf_counter() - stack.pop(), count=1)

    @event.listens_for(Pool, "connect")
    def _connect(dbapi_connection, connection_record):  # noqa: ANN001
        count("db_connect")

    _hooks_installed = True

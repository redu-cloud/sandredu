"""The live event log of a sandbox with no end, in day parts (decision D21's default, proposal P39): closed into a part at
each UTC day, a part whose day ended more than 30 days ago replaced by one summary record, the summaries older than
730 days merged into one trimmed record; reads by `since` stay in order, the hash chain stays whole across all of it,
and the archive, the long retention and the export take the parts along."""

import errno
import json
import os
import threading
import time

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.shim import eventlog
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

DAY_NS = 86400 * 10**9
DAY0 = 20000                                   # a UTC day number (2024-10-04)


class Clock:
    def __init__(self, day=DAY0):
        self.t = day * DAY_NS + 3600 * 10**9   # 01:00 of that day

    def __call__(self):
        self.t += 10**9                        # a second between records
        return self.t

    def to_day(self, day):
        self.t = day * DAY_NS + 3600 * 10**9


def _log(path, days=3, per_day=5, parts=True):
    clock = Clock()
    log = eventlog.EventLog(str(path), "sb1")
    log._now_ns = clock
    if parts:
        log.enable_parts()
    for d in range(days):
        clock.to_day(DAY0 + d)
        for i in range(per_day):
            log.append("net", "egress.connect", {"i": i, "bytes": 100 * i, "host": f"h{d}.example.com"})
    return log, clock


def _all(log_or_path, page=4):
    out, since = [], 0
    while True:
        got = (log_or_path.read(since, page) if isinstance(log_or_path, eventlog.EventLog)
               else eventlog.read_log(log_or_path, since, page))
        if not got:
            return out
        out += got
        since = got[-1]["seq"]


def test_the_log_is_closed_into_a_part_at_each_utc_day(tmp_path):
    p = tmp_path / "events.jsonl"
    log, _ = _log(p, days=3, per_day=5)
    parts = eventlog.list_parts(eventlog.parts_dir(p))
    assert [(x.first, x.last, x.kind) for x in parts] == [(1, 5, "full"), (6, 10, "full")]
    assert [r["seq"] for r in _all(log)] == list(range(1, 16))       # in order across the parts, paged by since
    log.close()
    assert eventlog.verify(str(p)) == (True, None, 15)


def test_without_parts_the_log_stays_one_file(tmp_path):
    p = tmp_path / "events.jsonl"
    log, _ = _log(p, days=3, parts=False)
    log.close()
    assert not eventlog.parts_dir(p).exists() and eventlog.verify(str(p)) == (True, None, 15)


def test_a_reopen_continues_from_the_last_part_when_the_new_file_is_empty(tmp_path):
    p = tmp_path / "events.jsonl"
    log, clock = _log(p, days=2, per_day=3)
    with log._lock:
        log._rotate_now()                       # closed, and the process stopped before its next record
    log.close()
    assert os.path.getsize(p) == 0
    again = eventlog.EventLog(str(p), "sb1")
    assert again.last_seq == 6
    again._now_ns = clock
    again.enable_parts()
    assert again.append("api", "after")["seq"] == 7
    again.close()
    assert eventlog.verify(str(p)) == (True, None, 7)


def test_old_parts_become_one_summary_record_and_the_chain_holds(tmp_path):
    p = tmp_path / "events.jsonl"
    log, clock = _log(p, days=4, per_day=6)
    now = (DAY0 + 1 + 1) * 86400 + 30 * 86400 + 10          # day DAY0+1 ended 30 days and 10 s ago
    r = log.retain_parts(30 * 86400, 0, now=now)
    assert r == {"summarised": 2, "trimmed": 0}, r
    parts = eventlog.list_parts(eventlog.parts_dir(p))
    assert [(x.first, x.last, x.kind) for x in parts] == [(1, 6, "summary"), (7, 12, "summary"), (13, 18, "full")]
    recs = _all(log)
    assert [r["seq"] for r in recs] == [6, 12] + list(range(13, 26))       # 25: log.parts_aged, naming both
    assert recs[-1]["kind"] == "log.parts_aged"
    assert [x["h"] for x in recs[-1]["data"]["records"]] == [recs[0]["h"], recs[1]["h"]]
    s0 = recs[0]
    assert s0["kind"] == "log.summarised" and s0["summary"] == "part" and s0["data"]["records"] == 6
    assert s0["data"]["verified"] is True and sum(b["count"] for b in s0["data"]["buckets"]) == 6
    assert sum(b.get("bytes", 0) for b in s0["data"]["buckets"]) == sum(100 * i for i in range(6))
    assert "h0.example.com" not in json.dumps(s0)                   # no content
    log.close()
    assert eventlog.verify(str(p)) == (True, None, 2 + 13)
    chain = eventlog.Chain()                                        # as the export checks what the API returns
    assert all(chain.add(r) for r in _all(str(p))) and chain.finish()


def test_summaries_past_the_keep_days_merge_into_one_trimmed_record(tmp_path):
    p = tmp_path / "events.jsonl"
    log, _ = _log(p, days=5, per_day=3)
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 4) * 86400 + 30 * 86400)
    now = (DAY0 + 2) * 86400 + 730 * 86400 + 1                     # the summaries of days 0 and 1 are 730 days old
    r = log.retain_parts(30 * 86400, 730 * 86400, now=now)
    assert r["trimmed"] == 2, r
    parts = eventlog.list_parts(eventlog.parts_dir(p))
    assert [(x.first, x.last, x.kind) for x in parts][0] == (1, 6, "trimmed")
    recs = _all(log)
    assert recs[0]["kind"] == "log.trimmed" and recs[0]["data"]["records"] == 6 and recs[0]["seq"] == 6
    assert [r["seq"] for r in recs][1:3] == [9, 12]                 # the summaries left, then the rest in full
    log.close()
    ok, bad, n = eventlog.verify(str(p))
    assert ok and bad is None, (bad, n)


def test_an_edited_summary_or_a_part_gone_breaks_the_chain(tmp_path):
    p = tmp_path / "events.jsonl"
    log, _ = _log(p, days=5, per_day=4)
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 2) * 86400 + 30 * 86400)   # days 0 and 1 summarised, 2 and 3 full
    log.close()
    summary = next(x for x in eventlog.list_parts(eventlog.parts_dir(p)) if x.kind == "summary")
    rec = json.loads(summary.path.read_text())
    rec["data"]["buckets"][0]["count"] += 1
    summary.path.write_text(json.dumps(rec) + "\n")
    assert eventlog.verify(str(p))[:2] == (False, summary.last)
    rec["data"]["buckets"][0]["count"] -= 1
    summary.path.write_text(json.dumps(rec) + "\n")
    assert eventlog.verify(str(p))[0]
    full = next(x for x in eventlog.list_parts(eventlog.parts_dir(p)) if x.kind == "full")
    full.path.unlink()
    assert eventlog.verify(str(p))[0] is False


def test_a_part_that_spans_many_days_ages_by_its_newest_record(tmp_path):
    """A sandbox named to have no end after it had lived 50 days: its first part holds all 50, and is not summarised
    while its newest records are under 30 days old."""
    p = tmp_path / "events.jsonl"
    log, clock = _log(p, days=50, per_day=1, parts=False)
    log.enable_parts()
    clock.to_day(DAY0 + 50)
    log.append("api", "today")
    parts = eventlog.list_parts(eventlog.parts_dir(p))
    assert [(x.first, x.last) for x in parts] == [(1, 50)]
    assert log.retain_parts(30 * 86400, 0, now=(DAY0 + 50) * 86400 + 3600)["summarised"] == 0
    assert log.retain_parts(30 * 86400, 0, now=(DAY0 + 50) * 86400 + 30 * 86400)["summarised"] == 1
    log.close()


def test_the_archive_and_the_long_retention_take_the_parts_along(tmp_path):
    wd = tmp_path / "sb1"
    wd.mkdir()
    p = wd / "events.jsonl"
    log = eventlog.EventLog(str(p), "sb1")
    clock = Clock()
    log._now_ns = clock
    log.enable_parts()
    log.append("api", "sandbox.claim", {"owner": {"project_id": "p-long"}})
    for d in range(3):
        clock.to_day(DAY0 + d)
        for i in range(3):
            log.append("net", "egress.connect", {"i": i})
    log.close()
    dest = eventlog.archive_path(tmp_path, "sb1")
    eventlog.move_log(p, dest)
    assert eventlog.parts_dir(dest).is_dir() and not eventlog.parts_dir(p).exists()
    assert [r["seq"] for r in _all(str(dest))] == list(range(1, 11))
    assert eventlog.claim_project(dest) == "p-long"                 # its claim, in its first part
    moved = eventlog.keep_long(tmp_path, "sb1", ["p-long"])
    assert moved is not None and eventlog.parts_dir(moved).is_dir()
    summary = eventlog.summarise(moved)
    assert not eventlog.parts_dir(moved).exists()                   # summarised with the rest
    info = eventlog.summary_info(summary)
    assert info["records"] == 10 and info["verified"] is True, info


# -- the owner process, the agent and the conductor -------------------------------------------------------------------

def _template(stack):
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "vcpus": 1,
                                                            "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)


def _create(stack, **body):
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", **body})
    assert st == 201, r
    stack["app"].drain()
    return r["sandbox"]["id"]


def test_the_conductor_names_sandboxes_with_no_end_and_their_logs_go_into_parts(stack):
    _template(stack)
    CONF.set_override("max_lifetime_days", 0, group="api")
    forever = _create(stack, timeout_s=0)
    ends = _create(stack, timeout_s=600)
    stack["conductor"].reconcile(context.get_admin_context())
    agent = stack["agent"]
    s_forever = agent.shims.clients[forever].shim
    s_ends = agent.shims.clients[ends].shim
    assert s_forever._live_log == {"full_days": 30, "keep_days": 730} and s_forever.log.parts_on
    assert s_ends._live_log is None and not s_ends.log.parts_on
    assert [e["kind"] for e in s_forever.events()].count("log.parts") == 1
    # once an hour: a reconcile right after names nobody again; told again it changes nothing
    stack["conductor"].reconcile(context.get_admin_context())
    agent.mark_no_end(context.get_admin_context(), [forever])
    assert [e["kind"] for e in s_forever.events()].count("log.parts") == 1


def test_the_owner_process_refuses_bad_days_and_keeps_its_setting_through_a_save(stack):
    _template(stack)
    sid = _create(stack)
    shim = stack["agent"].shims.clients[sid].shim
    for bad in ((0, 730), (30, -1), (True, 730)):
        with pytest.raises(ValueError):
            shim.set_live_log(*bad)
    shim.set_live_log(30, 0)
    st, r = call(stack["app"], "PATCH", "/v1/hosts/node1", {"disabled": True}, roles="admin,member,reader")
    assert st == 200, r
    st, r = call(stack["app"], "POST", "/v1/hosts/node1/action", {"action": "save"}, roles="admin,member,reader")
    assert st == 200 and r["result"]["saved"] == [sid], r
    saved = json.loads((stack["agent"].shims.workdir(sid) / "saved.json").read_text())
    assert saved["live_log"] == {"full_days": 30, "keep_days": 0}
    st, r = call(stack["app"], "POST", "/v1/hosts/node1/action", {"action": "restore", "force": True},
                 roles="admin,member,reader")
    assert st == 200 and r["result"]["restored"], r
    new = stack["agent"].shims.clients[sid].shim
    assert new is not shim and new._live_log == {"full_days": 30, "keep_days": 0} and new.log.parts_on
    rows = db.sandbox_list(context.get_admin_context(), statuses=["running"])
    assert sid in [x["id"] for x in rows]


# -- the review of a70adbf (one read-only review, 1 Dec 2026): each test below fails on a70adbf -----------------------

class _HookLock:
    """The writer's lock, running `hook` once right after its next release: the moment between a reader's snapshot
    and its read."""

    def __init__(self, inner):
        self.inner, self.hook = inner, None

    def acquire(self, *a, **kw):
        return self.inner.acquire(*a, **kw)

    def release(self):
        self.inner.release()
        hook, self.hook = self.hook, None
        if hook is not None:
            hook()

    def __enter__(self):
        self.inner.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


@pytest.mark.parametrize("days, since", [(1, 2), (2, 3)])
def test_f1_a_read_while_the_day_closes_returns_every_record_once(tmp_path, days, since):
    """A reader's snapshot, then the day's first record closes the day (a rename), then its read: it reads what its
    snapshot saw, not the new file (it skipped the records of the day just closed, from the current file or after the
    parts)."""
    p = tmp_path / "events.jsonl"
    log, clock = _log(p, days=days, per_day=5)
    log._lock = _HookLock(log._lock)

    def close_the_day():
        clock.to_day(DAY0 + days)
        log.append("api", "first.after.midnight")

    log._lock.hook = close_the_day
    got = log.read(since, 100)
    rest = log.read(got[-1]["seq"] if got else since, 100)
    assert log.last_seq == days * 5 + 1
    assert [r["seq"] for r in got + rest] == list(range(since + 1, log.last_seq + 1)), (got, rest)
    log.close()


def test_f2_the_claim_and_what_was_summarised_outlive_the_first_part(tmp_path):
    """The claim is in a no-end sandbox's first part: once that part is summarised its summary keeps the project, so
    the long retention still takes the log (it stayed in the archive, deleted after 168 hours), and the long
    retention's summary counts what each part's summary stood for (each was one record, its buckets dropped)."""
    wd = tmp_path / "sb1"
    wd.mkdir()
    p = wd / "events.jsonl"
    clock = Clock()
    log = eventlog.EventLog(str(p), "sb1")
    log._now_ns = clock
    log.enable_parts()
    log.append("api", "sandbox.claim", {"owner": {"project_id": "p-long"}})
    sent = 0
    for d in range(4):
        clock.to_day(DAY0 + d)
        for i in range(25):
            log.append("net", "egress.close", {"bytes_up": 10 * i, "host": "h.example.com"})
            sent += 10 * i
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 3) * 86400 + 30 * 86400 + 1)      # days 0 to 2 summarised
    assert [x.kind for x in eventlog.list_parts(eventlog.parts_dir(p))] == ["summary"] * 3
    assert eventlog.claim_project(p) == "p-long"
    log.close()
    eventlog.move_log(p, eventlog.archive_path(tmp_path, "sb1"))
    moved = eventlog.keep_long(tmp_path, "sb1", ["p-long"])
    assert moved is not None, "the long retention lost the log of its project"
    summary = eventlog.summarise(moved)
    info = eventlog.summary_info(summary)
    assert info["records"] == 1 + 100 + 1 and info["verified"] is True, info     # the claim, 100, log.parts_aged
    recs = [r for r in eventlog.iter_records(str(summary)) if r["kind"] != "log.summarised"]
    assert sum(r["data"]["count"] for r in recs) == 102
    assert sum(r["data"].get("bytes_up", 0) for r in recs) == sent


def test_f3_aging_never_hides_an_edited_record_an_edited_summary_or_a_missing_one(tmp_path):
    """The chain check once parts age: a record edited in a part is still found after its part is summarised (the
    summary's own `verified` was read by nobody); a summary edited and hashed again is found (nothing later named its
    hash); a summary deleted is still found after the trim (the trim spanned the gap)."""

    def make(name):
        p = tmp_path / name / "events.jsonl"
        p.parent.mkdir()
        return p, _log(p, days=6, per_day=3)[0]

    def exported(log):
        chain = eventlog.Chain()
        for r in _all(log):
            chain.add(r)
        return chain.finish() if hasattr(chain, "finish") else chain.bad is None     # a70adbf had no finish()

    p, log = make("untouched")                                      # the control: aged and trimmed, all of it holds
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 3) * 86400 + 30 * 86400 + 1)
    log.retain_parts(30 * 86400, 730 * 86400, now=(DAY0 + 2) * 86400 + 730 * 86400 + 1)
    assert [x.kind for x in eventlog.list_parts(eventlog.parts_dir(p))][:2] == ["trimmed", "summary"]
    assert eventlog.verify(str(p))[0] and exported(log)
    log.close()

    p, log = make("edited-record")
    first = eventlog.list_parts(eventlog.parts_dir(p))[0]
    lines = first.path.read_bytes().splitlines(keepends=True)
    rec = json.loads(lines[1])
    rec["data"]["host"] = "edited.example.org"                      # its hash left as it was
    lines[1] = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
    first.path.write_bytes(b"".join(lines))
    assert eventlog.verify(str(p))[:2] == (False, 2)
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 1) * 86400 + 30 * 86400 + 1)
    assert eventlog.list_parts(eventlog.parts_dir(p))[0].kind == "summary"
    assert eventlog.verify(str(p))[:2] == (False, 2) and not exported(log)
    log.close()

    p, log = make("edited-summary")
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 3) * 86400 + 30 * 86400 + 1)
    part = [x for x in eventlog.list_parts(eventlog.parts_dir(p)) if x.kind == "summary"][1]
    rec = json.loads(part.path.read_text())
    rec["data"]["records"] = 999
    rec["data"]["buckets"][0]["count"] = 999
    rec["h"] = eventlog._digest(rec)                                 # hashed again: no secret is involved
    part.path.write_text(json.dumps(rec, separators=(",", ":")) + "\n")
    assert eventlog.verify(str(p))[:2] == (False, part.last) and not exported(log)
    log.close()

    p, log = make("summary-gone")
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 3) * 86400 + 30 * 86400 + 1)
    eventlog.list_parts(eventlog.parts_dir(p))[1].path.unlink()      # the summary of seqs 4 to 6
    assert not eventlog.verify(str(p))[0]
    log.retain_parts(30 * 86400, 730 * 86400, now=(DAY0 + 3) * 86400 + 730 * 86400 + 1)
    top = eventlog.list_parts(eventlog.parts_dir(p))[0]
    assert top.kind == "trimmed" and json.loads(top.path.read_text())["data"]["verified"] is False
    assert not eventlog.verify(str(p))[0] and not exported(log)
    log.close()


def test_f4_a_destroy_or_a_move_cut_short_keeps_every_part(tmp_path, monkeypatch):
    """Parts a cut-short move left behind follow their log: at the agent's destroy (the log archived without them, or
    never made again after a day's close: they went with the sandbox's directory), at the long retention's sweep (its
    log moved on without them: they were pruned with the archive's day), and a summarise stopped before it removed
    them leaves no content (it stayed for 730 days)."""
    from sandredu.agent.shims import ShimSupervisor

    root = tmp_path / "sandboxes"
    root.mkdir()
    sup = ShimSupervisor(root, engines={}, engine_options={})
    monkeypatch.setattr(ShimSupervisor, "_kill_leftover_vmms", staticmethod(lambda sid: True))  # no vmm here

    def sandbox(sid, days):
        wd = root / sid
        wd.mkdir()
        return wd, _log(wd / "events.jsonl", days=days, per_day=3)[0]

    wd, log = sandbox("sb1", 3)                                     # the log archived, then the stop
    log.close()
    dest = eventlog.archive_path(root, "sb1")
    os.replace(wd / "events.jsonl", dest)
    sup.destroy("sb1", reason="test")
    assert not wd.exists() and [r["seq"] for r in eventlog.read_log(dest, 0, 100)] == list(range(1, 10))
    assert eventlog.verify(str(dest))[0]

    wd, log = sandbox("sb2", 2)                                     # a day closed, its new file never made
    with log._lock:
        log._rotate_now()
    log.close()
    os.unlink(wd / "events.jsonl")
    sup.destroy("sb2", reason="test")
    kept = eventlog.find_archive(root, "sb2")
    assert not wd.exists() and kept is not None
    assert [r["seq"] for r in eventlog.read_log(kept, 0, 100)] == list(range(1, 7)) and eventlog.verify(str(kept))[0]

    src = eventlog.archive_path(root, "sb3", when=time.time() - 3 * 86400)   # the long retention's move cut short
    _log(src, days=3, per_day=3)[0].close()
    kept = root / eventlog.LONG_ARCHIVE_DIR / src.parent.name / src.name
    kept.parent.mkdir(parents=True)
    os.replace(src, kept)
    eventlog.route_long(root, ["p-long"])
    assert not eventlog.parts_dir(src).exists() and eventlog.parts_dir(kept).is_dir()
    assert [r["seq"] for r in eventlog.read_log(kept, 0, 100)] == list(range(1, 10))

    day = root / eventlog.LONG_ARCHIVE_DIR / time.strftime("%Y-%m-%d", time.gmtime(time.time() - 40 * 86400))
    (day / "sb4.events.parts").mkdir(parents=True)                  # a summarise stopped after it removed the log
    (day / "sb4.events.parts" / "000000000001-000000000003.jsonl").write_text('{"host":"h0.example.com"}\n')
    (day / "sb4.summary.jsonl").write_text("{}\n")
    eventlog.retain_long(root, 30 * 86400, 730 * 86400)
    assert not (day / "sb4.events.parts").exists() and (day / "sb4.summary.jsonl").exists()


def test_f5_a_stopped_aging_run_leaves_no_content_behind(tmp_path):
    """A summarising stopped after it wrote the summary, before it removed the full part: the next run removes the
    part (it was kept, content and all, for the sandbox's life), and a record half written with it."""
    p = tmp_path / "events.jsonl"
    log, _ = _log(p, days=4, per_day=3)
    d = eventlog.parts_dir(p)
    full = eventlog.list_parts(d)[0]
    content = full.path.read_bytes()
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 1) * 86400 + 30 * 86400 + 1)
    full.path.write_bytes(content)                                  # as if the run had stopped before removing it
    (d / f".{full.path.name}.tmp").write_bytes(content[:40])        # and a record half written
    assert b"h0.example.com" in b"".join(x.read_bytes() for x in d.iterdir())
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 1) * 86400 + 30 * 86400 + 2)
    assert b"h0.example.com" not in b"".join(x.read_bytes() for x in d.iterdir())
    assert [(x.first, x.last, x.kind) for x in eventlog.list_parts(d)][0] == (1, 3, "summary")
    log.close()
    assert eventlog.verify(str(p))[0]


def test_f6_the_aging_look_goes_on_past_a_failure_and_starts_again_once_ended():
    """A record that could not be written (a full disk) ended the look for good, and the hourly naming never started
    another: nothing aged again until a save and restore."""
    from sandredu.shim.core import Shim

    class FullDisk:
        runs = 0

        def enable_parts(self):
            pass

        def retain_parts(self, full_s, keep_s, now=None):
            FullDisk.runs += 1
            return {"summarised": 1, "trimmed": 0}

        def append(self, *a, **kw):
            raise OSError(errno.ENOSPC, "No space left on device")

    class Owner:
        LIVE_LOG_CHECK_S = 0.02
        _live_log_on = Shim._live_log_on
        _retain_live_log = Shim._retain_live_log

        def __init__(self):
            self.state, self.log, self._live_log = "running", FullDisk(), None
            self._live_stop, self._live_thread = threading.Event(), None

    def runs_past(n, timeout=5.0):
        end = time.monotonic() + timeout
        while FullDisk.runs <= n and time.monotonic() < end:
            time.sleep(0.01)
        return FullDisk.runs > n

    o = Owner()
    o._live_log_on({"full_days": 30, "keep_days": 730})
    assert runs_past(3) and o._live_thread.is_alive()
    o._live_stop.set()                                              # ended, whatever ended it
    o._live_thread.join(2)
    assert not o._live_thread.is_alive()
    o._live_log_on({"full_days": 30, "keep_days": 730})            # the next hourly naming
    assert runs_past(FullDisk.runs) and o._live_thread.is_alive()
    o._live_stop.set()


def test_f7_reads_while_parts_age_neither_skip_records_nor_end_short(tmp_path, monkeypatch):
    """A trim between a reader's snapshot and its read: the trimmed record comes first, not a page past it (a summary
    gone was skipped); a read that keeps losing that race raises rather than answer empty (an export ended there,
    "ok"); a pager inside a part that is summarised meanwhile gets the summary for the rest of it, and the chain holds
    (it said BROKEN)."""
    p = tmp_path / "events.jsonl"
    log, _ = _log(p, days=6, per_day=3)
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 3) * 86400 + 30 * 86400 + 1)   # days 0 to 2: summaries
    log._lock = _HookLock(log._lock)
    log._lock.hook = lambda: log.retain_parts(800 * 86400, 730 * 86400,      # a trim, and nothing else
                                              now=(DAY0 + 2) * 86400 + 730 * 86400 + 1)
    got = log.read(0, 2)
    assert (got[0]["kind"], got[0]["seq"]) == ("log.trimmed", 6), got

    def gone(*a, **kw):
        raise FileNotFoundError(errno.ENOENT, "replaced meanwhile")

    with monkeypatch.context() as m:
        m.setattr(eventlog, "_read_parts", gone)
        with pytest.raises(OSError) as e:
            log.read(0, 10)
    assert e.value.errno == errno.EAGAIN
    log.close()

    p = tmp_path / "paged" / "events.jsonl"
    p.parent.mkdir()
    log, _ = _log(p, days=3, per_day=6)
    chain = eventlog.Chain()
    page = log.read(0, 4)                                           # 1 to 4 of the part 1 to 6
    assert all(chain.add(r) for r in page)
    log.retain_parts(30 * 86400, 0, now=(DAY0 + 1) * 86400 + 30 * 86400 + 1)   # that part summarised meanwhile
    since = page[-1]["seq"]
    while True:
        page = log.read(since, 4)
        if not page:
            break
        for r in page:
            chain.add(r)
        since = page[-1]["seq"]
    assert chain.finish() and chain.resumed == [6], (chain.bad, chain.resumed)
    log.close()


def test_f8_a_failed_save_leaves_one_look(stack, monkeypatch):
    """A save that failed while the look was in the middle of a run: that look ends after its run, and the one the
    failed save started is the only one left (both went on, and two runs could interleave)."""
    from sandredu.shim import core
    from tests.unit.test_save_restore import _disable, _host

    _template(stack)
    sid = _create(stack)
    shim = stack["agent"].shims.clients[sid].shim
    shim.LIVE_LOG_CHECK_S = 0.02
    inside, release = threading.Event(), threading.Event()

    def slow(full_s, keep_s, now=None):
        inside.set()
        release.wait(5)
        return {"summarised": 0, "trimmed": 0}

    shim.log.retain_parts = slow
    shim.set_live_log(30, 730)
    assert inside.wait(5)
    first = shim._live_thread                                       # in the middle of its run
    _disable(stack)

    def disk_full(path, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(core.Shim, "_write_private", staticmethod(disk_full))
        st, r = _host(stack, "save")
    assert st == 200 and r["result"]["not_saved"][0]["id"] == sid, r
    release.set()
    first.join(2)
    assert not first.is_alive(), "the look the save stopped went on beside the new one"
    assert shim._live_thread is not first and shim._live_thread.is_alive()
    shim._live_stop.set()


def test_f8_two_aging_runs_at_once_wait_for_each_other(tmp_path, monkeypatch):
    p = tmp_path / "events.jsonl"
    log, _ = _log(p, days=5, per_day=3)
    real = eventlog._write_whole
    lock, inside, most = threading.Lock(), [0], [0]

    def slow(path, rec):
        with lock:
            inside[0] += 1
            most[0] = max(most[0], inside[0])
        time.sleep(0.05)
        try:
            real(path, rec)
        finally:
            with lock:
                inside[0] -= 1

    monkeypatch.setattr(eventlog, "_write_whole", slow)
    now = (DAY0 + 4) * 86400 + 30 * 86400 + 1
    runs = [threading.Thread(target=log.retain_parts, args=(30 * 86400, 0), kwargs={"now": now}) for _ in range(2)]
    for t in runs:
        t.start()
    for t in runs:
        t.join(10)
    assert most[0] == 1, most
    log.close()
    assert eventlog.verify(str(p))[0]

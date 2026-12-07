import json

import pytest

from sandredu.shim import eventlog


def test_append_order_and_verify(tmp_path):
    p = tmp_path / "e.jsonl"
    log = eventlog.EventLog(str(p), "sb1")
    for i in range(5):
        log.append("api", "exec.request", {"i": i})
    log.close()
    ok, bad, n = eventlog.verify(str(p))
    assert ok and bad is None and n == 5
    recs = list(eventlog.iter_records(str(p)))
    assert [r["seq"] for r in recs] == [1, 2, 3, 4, 5]
    assert recs[0]["prev"] == eventlog.GENESIS
    assert all(recs[i]["prev"] == recs[i - 1]["h"] for i in range(1, 5))


def test_tamper_is_detected(tmp_path):
    p = tmp_path / "e.jsonl"
    log = eventlog.EventLog(str(p), "sb1")
    for i in range(4):
        log.append("net", "egress.connect", {"host": f"h{i}"})
    log.close()
    lines = p.read_text().splitlines()
    rec = json.loads(lines[2])
    rec["data"]["host"] = "evil"
    lines[2] = json.dumps(rec)
    p.write_text("\n".join(lines) + "\n")
    ok, bad, _ = eventlog.verify(str(p))
    assert not ok and bad == 3


def test_dropped_record_is_detected(tmp_path):
    p = tmp_path / "e.jsonl"
    log = eventlog.EventLog(str(p), "sb1")
    for i in range(4):
        log.append("api", "x", {"i": i})
    log.close()
    lines = p.read_text().splitlines()
    del lines[1]
    p.write_text("\n".join(lines) + "\n")
    ok, bad, _ = eventlog.verify(str(p))
    assert not ok and bad == 3


def test_reopen_continues_chain(tmp_path):
    p = tmp_path / "e.jsonl"
    a = eventlog.EventLog(str(p), "sb1")
    a.append("api", "one")
    a.close()
    b = eventlog.EventLog(str(p), "sb1")
    rec = b.append("api", "two")
    b.close()
    assert rec["seq"] == 2
    assert eventlog.verify(str(p))[0]
    assert [r["kind"] for r in b.read()] == ["one", "two"]


def test_manage_events_verify(tmp_path):
    import json as _json
    import subprocess
    import sys

    from sandredu.shim.eventlog import EventLog

    path = tmp_path / "events.jsonl"
    log = EventLog(str(path), "s1")
    for i in range(3):
        log.append("api", "exec.request", {"i": i})
    log.close()
    run = [sys.executable, "-m", "sandredu.cmd.manage", "events", "verify", str(path)]
    r = subprocess.run(run, capture_output=True, text=True)
    assert r.returncode == 0 and "ok: 3 records" in r.stdout, (r.stdout, r.stderr[-500:])
    lines = path.read_text().splitlines()
    rec = _json.loads(lines[1])
    rec["data"]["i"] = 99                                   # an edited record
    lines[1] = _json.dumps(rec)
    path.write_text("\n".join(lines) + "\n")
    r = subprocess.run(run, capture_output=True, text=True)
    assert r.returncode == 1 and "BROKEN" in r.stdout and "first bad seq 2" in r.stdout, r.stdout


class _FailingFile:
    """A log file whose next write fails, as a full disk's does, after part of the line reached it; the writes after it
    land (the disk has room again), so a line begun and not cut off would sit in front of the next record."""

    def __init__(self, real, partial=b""):
        self.real, self.partial, self.failed = real, partial, False

    def write(self, data):
        if self.failed:
            return self.real.write(data)
        self.failed = True
        if self.partial:
            self.real.write(self.partial)
            self.real.flush()
        raise OSError(28, "No space left on device")

    def flush(self):
        self.real.flush()

    def close(self):
        self.real.close()


def _taker(counter):
    """docs/direct-pause-resume.md section 9: a number taken inside the append, kept only once its record is written."""
    def take():
        n = counter["n"] + 1

        def commit(rec):
            counter["n"] = n
            counter["seq"] = rec["seq"]
        return {"n": n}, commit
    return take


def test_a_number_taken_inside_an_append_is_kept_only_when_its_record_is_written(tmp_path):
    p = tmp_path / "e.jsonl"
    log = eventlog.EventLog(str(p), "sbx")
    counter = {"n": 0, "seq": 0}
    r1 = log.append("api", "direct.pause", {"client": "10.0.0.5"}, take=_taker(counter))
    assert r1["data"] == {"client": "10.0.0.5", "n": 1} and counter == {"n": 1, "seq": r1["seq"]}
    log._f = _FailingFile(log._f, partial=b'{"seq":')
    try:
        log.append("api", "direct.resume", {}, take=_taker(counter))
        raise AssertionError("the append should have raised")
    except OSError:
        pass
    assert counter == {"n": 1, "seq": r1["seq"]}               # not written: its number not kept
    assert log.last_seq == r1["seq"]                           # nor its seq
    r2 = log.append("api", "direct.resume", {}, take=_taker(counter))
    assert r2["data"]["n"] == 2 and r2["seq"] == r1["seq"] + 1    # no gap of the append's own making
    log.close()
    ok, bad, n = eventlog.verify(str(p))
    assert ok and bad is None and n == r2["seq"], (ok, bad, n)   # the cut line is gone, the chain unbroken
    assert [r["data"].get("n") for r in eventlog.read_log(p, 0, 10)] == [1, 2]


def test_a_failed_append_without_a_taker_leaves_the_chain_whole(tmp_path):
    p = tmp_path / "e.jsonl"
    log = eventlog.EventLog(str(p), "sbx")
    log.append("engine", "a", {})
    log._f = _FailingFile(log._f)
    try:
        log.append("engine", "b", {})
    except OSError:
        pass
    log.append("engine", "c", {})
    log.close()
    assert eventlog.verify(str(p))[0] is True
    assert [r["kind"] for r in eventlog.read_log(p, 0, 10)] == ["a", "c"]


def test_after_close_an_append_raises_and_nothing_is_written_or_opened_at_its_path(tmp_path):
    """A destroy or a save closes the log; an append after it (a command or a thread in that moment) raises, every
    time, and never writes, cuts or opens a file at the log's path again, also once the file was archived (release
    review of 5 Dec 2026, should-fix 1: a failed write's clean-up reopened it, and the next append was written)."""
    p = tmp_path / "e.jsonl"
    log = eventlog.EventLog(str(p), "sbx")
    log.append("engine", "vm.destroyed", {})
    log.close()
    for _ in range(2):
        with pytest.raises(ValueError):
            log.append("api", "direct.pause", {})
    assert [r["kind"] for r in eventlog.read_log(p, 0, 10)] == ["vm.destroyed"]
    q = tmp_path / "f.jsonl"
    log2 = eventlog.EventLog(str(q), "sbx2")
    log2.append("engine", "vm.destroyed", {})
    log2.close()
    eventlog.move_log(q, tmp_path / "archived.jsonl")          # a destroy's archive move, after its close
    for _ in range(2):
        with pytest.raises(ValueError):
            log2.append("api", "direct.pause", {})
    assert not q.exists() and (tmp_path / "archived.jsonl").exists()

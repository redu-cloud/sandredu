"""The live event log in bounded parts (decision D20): an events call reads from the index line before the caller's
since_seq, never from the log's first line; an owner process that opens the log again reads its index and its last
line, never its history; the index moves with the log to the archive and the long retention."""

import builtins
import json
import os

import pytest

from sandredu.shim import eventlog


class _Counting:
    """open() for the eventlog module that counts the bytes read through it."""

    def __init__(self):
        self.read = 0

    def __call__(self, path, mode="r", *a, **kw):
        f = builtins.open(path, mode, *a, **kw)
        if "r" not in mode:
            return f
        counter = self

        class F:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                f.close()

            def read(self, n=-1):
                b = f.read(n)
                counter.read += len(b)
                return b

            def __iter__(self):
                for line in f:
                    counter.read += len(line)
                    yield line

            def __getattr__(self, name):
                return getattr(f, name)

        return F()


def _fill(path, n, every=4096, monkeypatch=None, data_bytes=300):
    if monkeypatch is not None:
        monkeypatch.setattr(eventlog, "INDEX_EVERY_BYTES", every)
    log = eventlog.EventLog(str(path), "sb1")
    for i in range(n):
        log.append("net", "egress.connect", {"i": i, "pad": "x" * data_bytes})
    return log


def test_seq_is_read_from_the_line_without_parsing_it():
    assert eventlog._seq_of(b'{"seq":1234,"t_ns":5}\n') == 1234
    assert eventlog._seq_of(b'{"seq": 12,"t_ns":5}\n') is None       # not as append() writes it: parsed instead
    assert eventlog._seq_of(b'{"t_ns":5,"seq":3}\n') is None
    assert eventlog._seq_of(b'{"seq":}') is None and eventlog._seq_of(b"") is None


def test_reads_start_at_the_index_line_before_since_and_return_the_same_records(tmp_path, monkeypatch):
    p = tmp_path / "events.jsonl"
    log = _fill(p, 3000, monkeypatch=monkeypatch)
    assert len(log._index) > 100 and os.path.exists(f"{p}.idx")
    offsets = {}
    pos = 0
    with open(p, "rb") as f:
        for line in f:
            offsets[json.loads(line)["seq"]] = pos
            pos += len(line)
    starts = []
    real = eventlog.read_records

    def spy(path, since_seq=0, limit=1000, start=0, end=None):
        starts.append(start)
        return real(path, since_seq, limit, start, end)

    monkeypatch.setattr(eventlog, "read_records", spy)
    for since in (0, 1, 17, 999, 2500, 2998, 2999, 3000, 5000):
        got = log.read(since_seq=since, limit=50)
        assert [r["seq"] for r in got] == list(range(since + 1, min(since + 51, 3001))), since
        if since < 3000:
            skipped = offsets[since + 1] - starts[-1]
            assert 0 <= skipped <= 4096 + 600, (since, skipped)   # at most one index step and a record
    log.close()


def test_a_reopen_reads_the_tail_and_the_index_never_the_history(tmp_path, monkeypatch):
    p = tmp_path / "events.jsonl"
    log = _fill(p, 40000, every=1 << 20, data_bytes=400)          # about 20 MB, an index line a MiB
    log.close()
    size = os.path.getsize(p)
    assert size > 18 * (1 << 20)
    counting = _Counting()
    with monkeypatch.context() as m:                     # only this patch (the shared fixture's stay as they are)
        m.setattr(eventlog, "open", counting, raising=False)
        again = eventlog.EventLog(str(p), "sb1")
        assert again.last_seq == 40000
        assert counting.read < 2 * eventlog.TAIL_CHUNK + 4096, counting.read  # the last line and the index file
        rec = again.append("api", "after")
        assert rec["seq"] == 40001
        counting.read = 0
        tail = again.read(since_seq=39990)
        assert [r["seq"] for r in tail] == list(range(39991, 40002))
        assert counting.read < (1 << 20) + 8192, counting.read                 # one index step, not 20 MB
        again.close()
    assert eventlog.verify(str(p)) == (True, None, 40001)
    assert len(eventlog.load_index(str(p), os.path.getsize(p))) >= 18


def test_a_last_line_never_finished_is_cut_off_and_said_so(tmp_path, monkeypatch):
    p = tmp_path / "events.jsonl"
    log = _fill(p, 200, monkeypatch=monkeypatch)
    log.close()
    before = os.path.getsize(p)
    entries = eventlog.load_index(str(p), before)
    partial = b'{"seq":201,"t_ns":1,"sandbox_id":"sb1","source":"api","ki'
    with open(p, "ab") as f:
        f.write(partial)                                          # its writer stopped here
    with open(f"{p}.idx", "ab") as f:
        f.write(f"201 {before}\n".encode())                       # an index line for it, written first
    again = eventlog.EventLog(str(p), "sb1")
    assert again.last_seq == 201                                 # log.tail_dropped took 201
    recs = again.read(since_seq=199)
    assert [(r["seq"], r["kind"]) for r in recs] == [(200, "egress.connect"), (201, "log.tail_dropped")]
    assert recs[-1]["data"] == {"bytes": len(partial)}
    again.close()
    assert eventlog.verify(str(p))[0]
    assert eventlog.load_index(str(p), os.path.getsize(p))[:len(entries)] == entries


def test_a_line_being_written_is_not_read(tmp_path):
    p = tmp_path / "events.jsonl"
    log = eventlog.EventLog(str(p), "sb1")
    for i in range(3):
        log.append("api", "x", {"i": i})
    with open(p, "ab") as f:
        f.write(b'{"seq":4,"t_ns"')                              # as a reader may see a write in progress
    assert [r["seq"] for r in eventlog.read_records(str(p))] == [1, 2, 3]
    assert [r["seq"] for r in log.read()] == [1, 2, 3]        # the writer's own end bounds its reads too
    log.close()


def test_the_index_goes_with_the_log_to_the_archive_and_the_long_retention_and_a_summary_has_none(tmp_path,
                                                                                                monkeypatch):
    wd = tmp_path / "sb1"
    wd.mkdir()
    log = _fill(wd / "events.jsonl", 500, monkeypatch=monkeypatch)
    log.append("api", "sandbox.claim", {"owner": {"project_id": "p-long"}})
    log.close()
    dest = eventlog.archive_path(tmp_path, "sb1")
    eventlog.move_log(wd / "events.jsonl", dest)
    assert os.path.exists(f"{dest}.idx") and not os.path.exists(wd / "events.jsonl.idx")
    assert [r["seq"] for r in eventlog.read_log(dest, since_seq=480, limit=5)] == [481, 482, 483, 484, 485]
    moved = eventlog.keep_long(tmp_path, "sb1", ["p-long"])
    assert moved is not None and os.path.exists(f"{moved}.idx") and not os.path.exists(f"{dest}.idx")
    assert eventlog.find_archive(tmp_path, "sb1") == moved
    assert [r["seq"] for r in eventlog.read_log(moved, since_seq=499)] == [500, 501]
    summary = eventlog.summarise(moved)
    assert not os.path.exists(f"{moved}.idx") and not os.path.exists(moved)
    assert [r["seq"] for r in eventlog.read_log(summary, since_seq=499)][:2] == [500, 501]


def test_pruning_counts_logs_not_their_indexes(tmp_path, monkeypatch):
    day = tmp_path / eventlog.ARCHIVE_DIR / "2026-01-01"
    day.mkdir(parents=True)
    for i in range(3):
        (day / f"s{i}.events.jsonl").write_text("")
    (day / "s0.events.jsonl.idx").write_text("")
    assert eventlog.prune_archives(tmp_path, 3600) == 3
    assert not day.exists()


@pytest.mark.parametrize("junk", [b"not json\n", b"\n\n", b'{"seq":"x"}\n'])
def test_a_reopen_steps_back_over_lines_that_are_no_record(tmp_path, junk):
    p = tmp_path / "events.jsonl"
    log = eventlog.EventLog(str(p), "sb1")
    log.append("api", "one")
    last = log.append("api", "two")
    log.close()
    with open(p, "ab") as f:
        f.write(junk)
    again = eventlog.EventLog(str(p), "sb1")
    assert again.last_seq == 2 and again._prev == last["h"]
    assert again.append("api", "three")["seq"] == 3
    again.close()

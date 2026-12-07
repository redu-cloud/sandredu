"""Archived event logs of destroyed sandboxes live under <sandboxes>/archive/<UTC day>/, so scans of the sandbox
directory stay small (6472 entries after 37 minutes of the 2026-11-07 soak in the flat layout) and pruning drops
whole days."""

import os
import time

from sandredu.agent.shims import ShimSupervisor
from sandredu.shim import eventlog


def test_archive_layout_lookup_and_the_old_flat_layout(tmp_path):
    p = eventlog.archive_path(tmp_path, "s1", when=time.mktime((2026, 11, 7, 12, 0, 0, 0, 0, 0)) - time.timezone)
    assert p == tmp_path / "archive" / "2026-11-07" / "s1.events.jsonl" and p.parent.is_dir()
    p.write_text("{}\n")
    assert eventlog.find_archive(tmp_path, "s1") == p
    (tmp_path / "s2.events.jsonl").write_text("{}\n")                # written before 2026-11-07
    assert eventlog.find_archive(tmp_path, "s2") == tmp_path / "s2.events.jsonl"
    assert eventlog.find_archive(tmp_path, "nope") is None


def test_prune_drops_whole_days_past_the_retention(tmp_path):
    day = 86400
    now = time.mktime((2026, 11, 10, 6, 0, 0, 0, 0, 0)) - time.timezone      # 2026-11-10 06:00 UTC
    for d, n in (("2026-11-01", 3), ("2026-11-02", 2), ("2026-11-09", 1), ("2026-11-10", 1)):
        (tmp_path / "archive" / d).mkdir(parents=True)
        for i in range(n):
            (tmp_path / "archive" / d / f"{d}-{i}.events.jsonl").write_text("{}\n")
    (tmp_path / "archive" / "notes").mkdir()                                  # not a day: left alone
    removed = eventlog.prune_archives(tmp_path, retention_s=7 * day, now=now)
    assert removed == 5                  # 11-01 and 11-02 ended more than 7 days ago (8 d 6 h, 7 d 6 h)
    assert sorted(os.listdir(tmp_path / "archive")) == ["2026-11-09", "2026-11-10", "notes"]
    assert eventlog.prune_archives(tmp_path, retention_s=7 * day, now=now + day) == 0   # 11-09 still kept
    assert eventlog.prune_archives(tmp_path, retention_s=7 * day, now=now + 7 * day) == 1   # 11-09 ended 11-10


def test_scans_of_the_sandbox_directory_do_not_see_archives(tmp_path):
    d = tmp_path / "sandboxes"
    sup = ShimSupervisor(d, engines={}, engine_options={})
    for i in range(50):
        eventlog.archive_path(d, f"gone-{i}").write_text("{}\n")
    live = d / "live-1"
    live.mkdir()
    (live / "shim.sock").write_text("")                                       # stands in for the socket
    assert sup.live() == ["live-1"]
    assert sorted(p.name for p in d.iterdir()) == ["archive", "live-1"]       # one entry for all archives

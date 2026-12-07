"""An idle suspend never fills the host's state filesystem (release review of 21 Nov 2026, before production turns
[agent] idle_suspend_s on): the sandbox's memory is written only when max(10 % of the filesystem, 2 GiB) stays free
after it. Otherwise the sandbox stays paused, is checked again at the agent's next run and is logged once. Suspends
asked for in the same run count against each other; the owner process checks again as it writes. An explicit suspend
(the API's action) is not checked."""

import logging
import os
import types

import pytest

from sandredu.conf import CONF
from sandredu.shim import core
from tests.unit.test_api_flow import stack  # noqa: F401  (stack is a fixture)
from tests.unit.test_idle_suspend import _paused_for, _scan
from tests.unit.test_suspend import _action, _sandbox, _shim, _status, _template

GIB = 1024 ** 3


def _disk(monkeypatch, total_gib, free_gib):
    """The state filesystem as statvfs reports it: total_gib in all, free_gib available."""
    def statvfs(path):
        return types.SimpleNamespace(f_frsize=4096, f_blocks=int(total_gib * GIB) // 4096,
                                     f_bavail=int(free_gib * GIB) // 4096)
    monkeypatch.setattr(os, "statvfs", statvfs)


def _idle_paused(stack):
    sid = _sandbox(stack)
    assert _action(stack, sid, "pause")[0] == 200
    _paused_for(stack, sid, 700)
    return sid


def _mem_gib(stack, sid):
    mb = _shim(stack, sid).status()["memory_mb"]
    assert mb == 512                                      # the template's size, what a suspend writes
    return mb / 1024


def test_the_floor_is_two_gib_on_a_small_disk_and_ten_percent_on_a_large_one(monkeypatch):
    need = GIB // 2
    _disk(monkeypatch, 10, 2.4)                           # 10 % is 1 GiB: the floor is 2 GiB
    assert "under 2.00 GiB" in core.idle_suspend_disk_short("/x", need)
    _disk(monkeypatch, 10, 2.6)
    assert core.idle_suspend_disk_short("/x", need) is None
    _disk(monkeypatch, 1000, 100.4)                       # 10 % is 100 GiB
    assert "under 100.00 GiB" in core.idle_suspend_disk_short("/x", need)
    _disk(monkeypatch, 1000, 100.6)
    assert core.idle_suspend_disk_short("/x", need) is None
    assert core.idle_suspend_disk_short("/x", need, reserved_bytes=GIB)       # what others will write counts

    def broken(path):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(os, "statvfs", broken)
    assert "could not be read" in core.idle_suspend_disk_short("/x", need)


def test_a_suspend_that_would_leave_the_disk_short_is_skipped_logged_once_and_tried_again(stack, monkeypatch, caplog):
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _idle_paused(stack)
    _disk(monkeypatch, 100, 10 + _mem_gib(stack, sid) - 0.01)      # 10 GiB floor, 0.01 GiB short after the write
    with caplog.at_level(logging.WARNING, logger="sandredu.agent.manager"):
        for _ in range(3):                                         # three runs of the agent's report loop
            assert _scan(stack) == []
    warned = [r for r in caplog.records if sid in r.getMessage() and "stays paused" in r.getMessage()]
    assert len(warned) == 1, [r.getMessage() for r in caplog.records]
    assert "under 10.00 GiB" in warned[0].getMessage()
    assert _status(sid) == "paused" and _shim(stack, sid).state == "paused"
    _disk(monkeypatch, 100, 50)                                    # room again: the next run suspends it
    assert _scan(stack) == [sid]
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "suspended"


def test_suspends_asked_in_one_run_count_against_each_other(stack, monkeypatch):
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    a, b = sorted([_idle_paused(stack), _idle_paused(stack)])
    _disk(monkeypatch, 100, 10 + 1.5 * _mem_gib(stack, a))        # room for one memory file, not two
    assert _scan(stack) == [a]
    assert _status(a) == "suspended" and _status(b) == "paused" and _shim(stack, b).state == "paused"


def test_the_owner_process_checks_again_as_it_writes_and_an_explicit_suspend_is_not_checked(stack, monkeypatch):
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _idle_paused(stack)
    _disk(monkeypatch, 100, 5)                                     # well under the 10 GiB floor
    with pytest.raises(core.InvalidState, match="disk short"):
        _shim(stack, sid).suspend(reason="idle", if_paused_s=600)  # the conductor's call of an idle suspend
    assert _shim(stack, sid).state == "paused"
    st, r = _action(stack, sid, "suspend")                         # the API's: the caller asked for it
    assert st == 200 and r["result"]["state"] == "suspended", r
    assert _status(sid) == "suspended"

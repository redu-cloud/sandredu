"""Paused sandboxes suspended to disk after an idle time ([agent] idle_suspend_s, 21 Nov 2026; redu prices paused and
suspended alike, as storage, while a paused one still holds its host's memory). The agent finds the sandboxes paused
that long (their owner process's `paused_s`) and hands each to the conductor, which suspends it as the action suspend
does: the row's take, the owner process (only while it is still paused that long), the unbook, the status."""

import os
import threading
import time
import types

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.placement import client as pclient
from sandredu.shim import core
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)
from tests.unit.test_suspend import _action, _booked, _events, _guests, _sandbox, _shim, _status, _template


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch):
    """The state filesystem with room for every idle suspend: the real check runs on what statvfs says, and this PC's
    own disk passed under its floor (10 % free) on 23 Nov 2026 (RUNLOG 17:14), which failed these tests while the code
    was right. tests/unit/test_idle_suspend_disk.py tests the floor itself."""
    real = os.statvfs

    def statvfs(path):
        st = real(path)
        fields = {k: getattr(st, k) for k in dir(st) if k.startswith("f_")}
        return types.SimpleNamespace(**{**fields, "f_bavail": st.f_blocks, "f_bfree": st.f_blocks})

    monkeypatch.setattr(os, "statvfs", statvfs)


def _paused_for(stack, sid, seconds):
    """Its owner process paused `seconds` ago (the clock the idle check reads)."""
    shim = _shim(stack, sid)
    assert shim.state == "paused"
    shim._paused_at -= seconds


def _scan(stack):
    return stack["agent"].idle_suspends(context.get_admin_context())


def test_a_sandbox_paused_long_enough_is_suspended_unbooked_and_wakes_on_its_next_command(stack):
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _sandbox(stack)
    before = _booked(stack, sid)
    assert _action(stack, sid, "pause")[0] == 200
    assert _scan(stack) == []                                     # paused, but not for 600 s yet
    _paused_for(stack, sid, 601)
    assert _shim(stack, sid).status()["paused_s"] >= 601
    assert _scan(stack) == [sid]
    assert _status(sid) == "suspended" and _shim(stack, sid).state == "suspended" and sid not in _guests(stack)
    held = _booked(stack, sid)
    assert "VCPU" not in held and "MEMORY_MB" not in held and held[pclient.RC_SLOT] == 1
    assert db.sandbox_get(context.get_admin_context(), sid)["resizing_at"] is None
    rec = [e for e in _events(stack, sid) if e["kind"] == "vm.suspended"]
    assert rec and rec[-1]["data"]["reason"] == "idle" and rec[-1]["data"]["from"] == "paused"
    # its next command wakes it, booked again first
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "back"]})
    assert st == 200 and r["stdout"] == "back\n", r
    assert _status(sid) == "running" and _booked(stack, sid) == before


def test_an_idle_paused_sandbox_is_suspended_too(stack):
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    with shim._lock:                                              # what the idle loop does after idle_pause_s
        shim.engine.pause(shim.handle)
        shim.state = "paused"
        shim._auto_paused = True
    assert _status(sid) == "running"                              # an idle pause is the owner process's own
    _paused_for(stack, sid, 700)
    assert _scan(stack) == [sid]
    assert _status(sid) == "suspended" and shim.state == "suspended" and shim._auto_paused is False


def test_running_and_recently_paused_sandboxes_are_left_alone_and_off_means_off(stack):
    _template(stack)
    sid = _sandbox(stack)
    other = _sandbox(stack)
    assert _action(stack, other, "pause")[0] == 200
    _paused_for(stack, other, 10_000)
    assert _scan(stack) == []                                     # [agent] idle_suspend_s 0: off
    CONF.set_override("idle_suspend_s", 600, group="agent")
    assert _scan(stack) == [other]
    assert _status(sid) == "running" and _shim(stack, sid).state == "running"


def test_a_sandbox_resumed_after_the_agent_looked_is_not_suspended(stack):
    """The agent saw it paused; its owner resumed it before the conductor's call: the owner process refuses under the
    lock a resume takes, and nothing changes."""
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _sandbox(stack)
    before = _booked(stack, sid)
    assert _action(stack, sid, "pause")[0] == 200
    _paused_for(stack, sid, 601)
    agent, conductor = stack["agent"], stack["conductor"]
    real = conductor.idle_suspend
    outcome = []

    def resumed_first(ctx, request):
        assert _action(stack, sid, "resume")[0] == 200
        outcome.append(real(ctx, request))

    conductor.idle_suspend = resumed_first
    assert _scan(stack) == [sid]
    assert outcome == ["refused"]
    assert _status(sid) == "running" and _shim(stack, sid).state == "running" and _booked(stack, sid) == before
    assert db.sandbox_get(context.get_admin_context(), sid)["resizing_at"] is None
    assert agent._idle_suspend_next.get(sid)                      # asked again only after a while


def test_a_sandbox_that_cannot_be_suspended_now_stays_paused_and_is_asked_again_later(stack):
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _sandbox(stack)
    st, x = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "30"], "wait": False})
    assert st == 202, x
    assert _action(stack, sid, "pause")[0] == 200
    _paused_for(stack, sid, 601)
    assert _scan(stack) == [sid]                                  # asked; the owner process refused
    assert _status(sid) == "paused" and _shim(stack, sid).state == "paused"
    assert _booked(stack, sid)["MEMORY_MB"] == 512
    assert _scan(stack) == []                                     # not asked again at once
    agent = stack["agent"]
    agent._idle_suspend_next[sid] = 0.0                           # IDLE_SUSPEND_RETRY_S later
    assert _action(stack, sid, "resume")[0] == 200
    st, _ = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}/execs/{x['exec']['id']}")
    assert st == 202
    for _ in range(200):
        if not _shim(stack, sid)._bg_running():
            break
        threading.Event().wait(0.01)
    assert _action(stack, sid, "pause")[0] == 200
    _paused_for(stack, sid, 601)
    assert _scan(stack) == [sid] and _status(sid) == "suspended"


def test_the_conductor_suspends_only_a_paused_sandbox_of_the_host_that_asks(stack):
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _sandbox(stack)
    conductor, ctx = stack["conductor"], context.get_admin_context()
    # another host's name, a running sandbox, no sandbox, a request without a pause: nothing changes
    assert conductor.idle_suspend(ctx, {"name": "node2", "sandbox_id": sid, "paused_s": 900}) == "skipped"
    assert conductor.idle_suspend(ctx, {"name": "node1", "sandbox_id": sid, "paused_s": 900}) == "refused"
    assert conductor.idle_suspend(ctx, {"name": "node1", "sandbox_id": "nope", "paused_s": 900}) == "gone"
    CONF.set_override("idle_suspend_s", 0, group="agent")
    assert conductor.idle_suspend(ctx, {"name": "node1", "sandbox_id": sid}) == "dropped"
    assert _status(sid) == "running" and _shim(stack, sid).state == "running"


def test_the_report_runs_the_scan_only_when_it_is_on(stack, monkeypatch):
    agent = stack["agent"]
    ran = []
    monkeypatch.setattr(agent, "_idle_suspends_in_background", lambda ctx: ran.append(1))
    agent.report()
    assert ran == []
    CONF.set_override("idle_suspend_s", 60, group="agent")
    agent.report()
    assert ran == [1]


class _HeldClock:
    """The time module as the owner process reads it, its monotonic clock held still (the rest is the real module)."""

    def __init__(self, now):
        self.now = now

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


def test_the_paused_time_the_agent_reads_is_never_more_than_its_owner_process_then_measures(stack, monkeypatch):
    """27 Nov 2026: test_idle_suspend_disk's test of suspends asked in one run failed in 2 of 7 full runs (its first
    sandbox stayed paused). The owner process said paused_s rounded to 0.1 s, and the conductor asks it to suspend
    only while paused that long (if_paused_s): paused 700.06 s, it said 700.1, and its own check, 700.06 < 700.1,
    refused when the round trip took under 0.04 s; at 599.96 s it said 600.0 and the agent asked too early. The agent
    asks again only after IDLE_SUSPEND_RETRY_S. Here the clock is held still: the round trip takes no time at all."""
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    sid = _sandbox(stack)
    assert _action(stack, sid, "pause")[0] == 200
    clock = _HeldClock(time.monotonic())
    monkeypatch.setattr(core, "time", clock)
    shim = _shim(stack, sid)
    shim._paused_at = clock.now - 599.96
    assert shim.status()["paused_s"] < 600
    assert _scan(stack) == [] and _status(sid) == "paused"           # not yet: nothing asked, nothing refused
    shim._paused_at = clock.now - 700.06
    assert shim.status()["paused_s"] <= 700.06
    assert _scan(stack) == [sid]
    assert _status(sid) == "suspended" and shim.state == "suspended"

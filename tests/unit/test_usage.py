"""Usage for billing by busy time (decision D14, item 3).

The agent sends sandbox.usage for each claimed sandbox every [agent] usage_interval_s, and a final one (final=true) as
the sandbox is destroyed: its VM's CPU seconds, its seconds paused and its seconds since the claim, all counted from
the claim (a warm VM's are never counted), with the period since its last one. A resize that changes the size the row
holds sends sandbox.resize.end."""

import time

import pytest

from sandredu.common import context, rpc
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.shim import core
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)
from tests.unit.test_elastic import _create, _resize, elastic  # noqa: F401  (elastic is a fixture)


@pytest.fixture
def sent(monkeypatch):
    events = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, kind, payload: events.append((kind, payload)))
    return events


@pytest.fixture
def cpu(monkeypatch):
    """The VM's CPU time as the owner process reads it, set by the test (the fake engine has no VMM process)."""
    clock = {"s": 100.0}
    monkeypatch.setattr(core.Shim, "_vm_cpu_seconds", lambda self: clock["s"])
    return clock


def _template(stack):
    call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    stack["conductor"].plan_warm()
    return wait_warm(2)


def _sandbox(stack):
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    return body["sandbox"]["id"]


def _shim(stack, sid):
    return stack["agent"].shims.clients[sid].shim


def _usage(sent):
    return [p for k, p in sent if k == "usage"]


def test_a_warm_vm_has_no_usage_and_its_claim_starts_the_count(stack, cpu):
    warm = _template(stack)
    assert _shim(stack, warm[0]["id"]).usage() == {}          # a warm VM belongs to nobody: nothing to bill
    cpu["s"] = 140.0                                          # the warm pool's own CPU time, before any claim
    sid = _sandbox(stack)
    cpu["s"] = 143.5
    u = _shim(stack, sid).usage()
    assert u["cpu_seconds"] == 3.5 and u["project_id"] == "p1" and u["user_id"] == "alice"
    assert u["since"].endswith("Z") and u["state"] == "running" and u["paused_seconds"] == 0.0


def test_paused_seconds_count_the_time_paused(stack, cpu):
    _template(stack)
    sid = _sandbox(stack)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})
    assert st == 200, r
    time.sleep(0.25)
    during = _shim(stack, sid).usage()["paused_seconds"]
    assert during >= 0.2                                     # still paused: counted up to now
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})
    assert st == 200, r
    after = _shim(stack, sid).usage()
    time.sleep(0.1)
    later = _shim(stack, sid).usage()
    assert during <= after["paused_seconds"] < after["wall_seconds"]
    assert later["paused_seconds"] == after["paused_seconds"]  # running again: no longer counted


def test_the_agent_sends_usage_for_claimed_sandboxes_with_the_period(stack, cpu, sent):
    _template(stack)
    sid = _sandbox(stack)
    cpu["s"] = 110.0
    assert stack["agent"].emit_usage() == 1                   # the warm VMs send none
    first = _usage(sent)[-1]
    assert first["sandbox_id"] == sid and first["final"] is False and first["cpu_seconds"] == 10.0
    assert first["period"]["start"] == first["since"] and first["period"]["cpu_seconds"] == 10.0
    cpu["s"] = 112.0
    stack["agent"].emit_usage()
    second = _usage(sent)[-1]
    assert second["cpu_seconds"] == 12.0 and second["period"]["cpu_seconds"] == 2.0
    assert second["period"]["start"] == first["at"] and second["period"]["end"] == second["at"]


def test_a_destroyed_sandbox_sends_its_final_usage(stack, cpu, sent):
    _template(stack)
    sid = _sandbox(stack)
    cpu["s"] = 105.0
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    assert stack["agent"].flush_notifications()               # sent from the agent's sender thread
    finals = [p for p in _usage(sent) if p["final"]]
    assert [p["sandbox_id"] for p in finals] == [sid] and finals[0]["cpu_seconds"] == 5.0
    assert any(k == "delete.end" and p["sandbox_id"] == sid for k, p in sent)
    assert sid not in stack["agent"]._usage_last


def test_the_report_loop_sends_usage_once_the_interval_has_passed(stack, cpu, sent):
    _template(stack)
    _sandbox(stack)
    agent = stack["agent"]
    CONF.set_override("usage_interval_s", 60, group="agent")
    try:
        agent._usage_at = time.monotonic() - 61
        agent.report()
        agent._usage_thread.join(5)                           # off the report loop: the report is the heartbeat
        assert len(_usage(sent)) == 1
        agent.report()                                        # not again before another interval
        agent._usage_thread.join(5)
        assert len(_usage(sent)) == 1
        CONF.set_override("usage_interval_s", 0, group="agent")
        agent._usage_at = time.monotonic() - 10 ** 6
        agent.report()                                        # 0: no periodic ones
        agent._usage_thread.join(5)
        assert len(_usage(sent)) == 1
    finally:
        CONF.clear_override("usage_interval_s", group="agent")


def test_a_resize_sends_the_size_the_row_holds(elastic, sent):
    sid = _create(elastic)
    st, body = _resize(elastic, sid, vcpus=3, memory_mb=1536)
    assert st == 200, body
    ends = [p for k, p in sent if k == "resize.end"]
    assert len(ends) == 1 and ends[0]["sandbox_id"] == sid
    assert (ends[0]["vcpus"], ends[0]["memory_mb"], ends[0]["from"]) == (3, 1536, {"vcpus": 1, "memory_mb": 512})
    st, body = _resize(elastic, sid, vcpus=99)               # refused before anything changed: nothing sent
    assert st == 400, body
    assert len([p for k, p in sent if k == "resize.end"]) == 1
    row = db.sandbox_get(context.get_admin_context(), sid)
    assert (row["vcpus"], row["memory_mb"]) == (3, 1536)


def test_a_stuck_owner_process_does_not_hold_the_report_loop(stack, sent, monkeypatch):
    """The usage run is off the report loop, one at a time: a run held by an owner process that does not answer makes
    the next interval's run skip, and the report itself returns at once."""
    import threading
    _template(stack)
    _sandbox(stack)
    agent = stack["agent"]
    release = threading.Event()
    monkeypatch.setattr(agent, "emit_usage", lambda ctx=None: release.wait(5))
    CONF.set_override("usage_interval_s", 60, group="agent")
    try:
        agent._usage_at = time.monotonic() - 61
        t0 = time.monotonic()
        agent.report()
        assert time.monotonic() - t0 < 2                      # the report did not wait for the stuck run
        held = agent._usage_thread
        agent._usage_at = time.monotonic() - 61
        agent.report()                                        # the last run still goes: this one skips
        assert agent._usage_thread is held
        release.set()
        held.join(5)
        assert not held.is_alive() and agent._usage_running.acquire(blocking=False)
        agent._usage_running.release()
    finally:
        release.set()
        CONF.clear_override("usage_interval_s", group="agent")


def test_the_destroy_answer_carries_the_last_usage(stack, cpu):
    """No call of its own before the destroy: the owner process's destroy answer carries it."""
    _template(stack)
    sid = _sandbox(stack)
    cpu["s"] = 107.0
    r = _shim(stack, sid).destroy(reason="test")
    assert r["state"] == "destroyed" and r["usage"]["cpu_seconds"] == 7.0 and r["usage"]["project_id"] == "p1"


def test_a_broker_that_does_not_answer_does_not_hold_a_delete(stack, cpu, monkeypatch):
    """Review of 8ce49a0: the final usage was sent inside the cleanup, and the notifier retries until the broker
    answers, so every delete waited on it (and held one of the agent's RPC threads)."""
    import threading
    _template(stack)
    sid = _sandbox(stack)
    release = threading.Event()
    got = []

    def slow(ctx, kind, payload):
        if kind == "usage":
            release.wait(10)
        got.append((kind, payload))

    monkeypatch.setattr(rpc, "notify", slow)
    t0 = time.monotonic()
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    took = time.monotonic() - t0
    assert st in (202, 204) and took < 2, (st, took)
    release.set()
    assert stack["agent"].flush_notifications()
    assert [p["sandbox_id"] for k, p in got if k == "usage" and p["final"]] == [sid]


def test_a_sandbox_destroyed_in_its_owner_process_stops_counting_and_still_gets_its_final(stack, cpu, sent):
    """Review of 8ce49a0: a rule's kill destroys the VM in the owner process; its usage went on counting wall seconds,
    the agent kept reporting it, and the later delete sent no final one."""
    _template(stack)
    sid = _sandbox(stack)
    cpu["s"] = 104.0
    shim = _shim(stack, sid)
    shim.destroy(reason="rule rule-1 kill")
    frozen = shim.usage()
    time.sleep(0.2)
    assert shim.usage()["wall_seconds"] == frozen["wall_seconds"] and frozen["cpu_seconds"] == 4.0
    assert stack["agent"].emit_usage() == 0                   # no periodic one for a destroyed VM
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    assert stack["agent"].flush_notifications()
    finals = [p for p in _usage(sent) if p["final"]]
    assert [p["sandbox_id"] for p in finals] == [sid] and finals[0]["wall_seconds"] == frozen["wall_seconds"]


def test_no_periodic_usage_follows_a_final_one(stack, cpu):
    """Review of 8ce49a0: a run that read a sandbox's usage before its delete sent it after the final one, counting
    the period twice, and kept the sandbox in its table for good."""
    _template(stack)
    sid = _sandbox(stack)
    agent = stack["agent"]
    u = _shim(stack, sid).usage()
    assert agent._usage_payload(sid, u, final=True)["final"] is True
    assert agent._usage_payload(sid, u, final=False) is None
    assert sid not in agent._usage_last

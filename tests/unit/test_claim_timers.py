"""A claim's untimed steps, timed (3 Dec 2026: about 3 to 4 ms of a claim with a direct endpoint were in no timer; packet
timing on the agent hosts put the agent's own time on a claim at 5.7 ms against the owner process's claim_total_ms of
1.0 ms). The API logs a create's timings, these included. Pinned:
- the owner process: `direct_start_ms` when a direct endpoint was asked for, and `claim_answer_ms` (its whole claim, to
  its answer) beside `claim_total_ms`, which stops before them;
- the agent: `agent_before_owner_ms`, `agent_owner_call_ms` and `agent_after_owner_ms` in the claim's timings; an
  answer without timings is left as it is;
- the data path: `agent_request_ms` on a call whose answer carries timings, and on no other."""
import threading
import time

from sandredu.agent import datapath
from sandredu.agent import manager as agent_manager
from sandredu.common import context
from tests.unit.test_net_rate import FakeEngine, _shim


def test_the_owner_process_times_its_direct_start_and_its_whole_claim(tmp_path):
    s = _shim(tmp_path, FakeEngine())
    try:
        s.start(warm=True)
        t = s.claim({"project_id": "p1"}, direct={"port": 49983, "token": "t" * 40, "address": "10.1.1.23"})["timings"]
        assert "direct_start_ms" in t and t["direct_start_ms"] >= 0      # no namespace here: the start fails, timed
        assert t["claim_answer_ms"] >= t["claim_total_ms"]
    finally:
        s.destroy()


def test_without_a_direct_endpoint_only_the_whole_claim_is_added(tmp_path):
    s = _shim(tmp_path, FakeEngine())
    try:
        s.start(warm=True)
        t = s.claim({"project_id": "p1"})["timings"]
        assert "direct_start_ms" not in t and t["claim_answer_ms"] >= t["claim_total_ms"]
    finally:
        s.destroy()


def _agent(answer, owner_s=0.0):
    a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
    a.netinfo = {}
    a.network = None
    a._cleanups_lock = threading.Lock()
    a._claiming = set()
    a._not_in_maintenance = lambda: None

    class Client:
        def __init__(self, sid):
            pass

        def call(self, op, **kw):
            time.sleep(owner_s)
            return answer()
    a._shim = Client
    return a


def _ctx():
    return context.RequestContext(project_id="p1", user_id="u1", request_id="req-1")


def test_the_agent_adds_its_own_steps_and_the_owner_call_as_it_saw_it():
    a = _agent(lambda: {"state": "running", "timings": {"claim_total_ms": 1.0}}, owner_s=0.03)
    t = a.claim(_ctx(), "sb-1", owner={"project_id": "p1"})["timings"]
    assert t["claim_total_ms"] == 1.0
    assert t["agent_owner_call_ms"] >= 30
    assert 0 <= t["agent_before_owner_ms"] < 30 and 0 <= t["agent_after_owner_ms"] < 30


def test_an_owner_answer_without_timings_is_left_as_it_is():
    a = _agent(lambda: {"state": "running"})
    assert a.claim(_ctx(), "sb-1", owner={"project_id": "p1"}) == {"state": "running"}


def test_the_data_path_adds_its_time_only_to_an_answer_with_timings():
    t0 = time.perf_counter() - 0.005
    with_timings = {"state": "running", "timings": {"claim_total_ms": 1.0}}
    datapath._note_request_time(with_timings, t0)
    assert with_timings["timings"]["agent_request_ms"] >= 5
    for other in ({"exit_code": 0}, [{"seq": 1}], None, {"timings": "x"}):
        before = repr(other)
        datapath._note_request_time(other, t0)
        assert repr(other) == before


from tests.unit.test_datapath import SECRET, server  # noqa: E402,F401  (fixture reused)


def test_a_claim_through_the_data_path_carries_the_agents_request_time(server):  # noqa: F811
    from sandredu.agent import datapath_client as dpc
    _, _, url = server
    r = dpc.DataPathClient(SECRET).call(url, "claim", _ctx(), {"sandbox_id": "sb1", "owner": {"project_id": "p1"}})
    assert r["timings"]["claim_total_ms"] == 1.0 and r["timings"]["agent_request_ms"] >= 0
    assert "agent_request_ms" not in dpc.DataPathClient(SECRET).call(url, "exec", _ctx(), {"sandbox_id": "sb1", "argv": ["true"]})

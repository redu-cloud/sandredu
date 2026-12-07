"""A create's caller questions asked together, and the caller checks' Neutron endpoint read at a process's start (redu's
speed plan of 4 Dec 2026, S4; analyses E1, E2 and K1). A cold create asked Neutron for its security group, then for its
network, one after the other (run 26: 35 to 93 ms, then 46 to 87 ms), and each new process's first check first logged
the service user in and read the catalog (run 25: 293 to 363 ms). Pinned here:
- the two questions run at the same time, and each is asked once;
- the refusals come in today's order (the group's first), and are exactly today's;
- a refusal or a failure is only the answer of the request that asked, and is never kept; a found answer is kept;
- a question still waiting for a thread is taken back and asked at once;
- nothing is asked early where nothing would be asked, or where a kept answer serves;
- the warm-up reads Neutron's endpoint once with the service user, and a failure there stops nothing."""

import concurrent.futures
import threading
import time

import pytest

from sandredu.api import app as api_app
from sandredu.common import context, exception, quota
from sandredu.conf import CONF
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)
from tests.unit.test_caller_neutron_kept import _fake_neutron
from tests.unit.test_network_integration import NET, SG1, neutron  # noqa: F401  (fixture reused)
from tests.unit.test_warm_networks_claim import wstack  # noqa: F401  (fixture reused)

GROUP = f"/v2.0/security-groups/{SG1}"
NETWORK = f"/v2.0/networks/{NET}"


@pytest.fixture(autouse=True)
def kept():
    CONF.set_override("caller_check_cache_s", 60, group="api")
    yield
    CONF.clear_override("caller_check_cache_s", group="api")


def _member(token="tok-m"):
    return context.RequestContext(user_id="m", project_id="p1", roles=["member"], auth_token=token)


def _admin(token="tok-a"):
    return context.RequestContext(user_id="a", project_id="p1", roles=["admin"], is_admin=True, auth_token=token)


def _settled(timeout=5.0):
    t0 = time.monotonic()
    while api_app._CALLER_ASKED and time.monotonic() - t0 < timeout:
        time.sleep(0.005)
    assert not api_app._CALLER_ASKED


def test_a_cold_creates_group_and_network_questions_run_at_the_same_time(wstack, neutron, monkeypatch):  # noqa: F811
    neutron[GROUP] = {"id": SG1, "project_id": "p1"}
    net_asked, asked, overlap = threading.Event(), [], []

    def as_caller(ctx, path, key):
        asked.append(path)
        if path == GROUP:
            overlap.append(net_asked.wait(3))     # the network's question came while this one was unanswered
        elif path == NETWORK:
            net_asked.set()
        return neutron.get(path)

    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    st, body = call(wstack["app"], "POST", "/v1/sandboxes", {"template": "g", "network_id": NET,
                                                             "security_groups": [SG1]})
    assert st == 201, body
    assert overlap == [True] and sorted(asked) == sorted([GROUP, NETWORK])      # at once, each asked once
    # kept, as before: the next create asks nothing
    asked.clear()
    st, body = call(wstack["app"], "POST", "/v1/sandboxes", {"template": "g", "network_id": NET,
                                                             "security_groups": [SG1]})
    assert st == 201 and asked == [], (body, asked)


@pytest.mark.parametrize("group, network, refused", [
    (False, False, f"security group {SG1} not found"),         # both refuse: the group's refusal first, as before
    (False, True, f"security group {SG1} not found"),
    (True, False, f"network {NET} not found"),
])
def test_the_refusals_come_in_todays_order(wstack, neutron, group, network, refused):  # noqa: F811
    neutron.pop(NETWORK, None)
    if group:
        neutron[GROUP] = {"id": SG1, "project_id": "p1"}
    if network:
        neutron[NETWORK] = {"id": NET, "project_id": "p1", "shared": False}
    st, body = call(wstack["app"], "POST", "/v1/sandboxes", {"template": "g", "network_id": NET,
                                                             "security_groups": [SG1]})
    assert st == 404 and refused in str(body), (st, body)
    _settled()
    # a refusal is never kept: only what was found
    assert all(v[1] for v in api_app._CALLER_CHECKS.values())
    assert {k[2] for k in api_app._CALLER_CHECKS} == ({"security_group"} if group else set()) | \
        ({"network"} if network else set())


def _failed(error):
    """A question that has failed with `error` (a done future)."""
    fut = concurrent.futures.Future()
    fut.set_exception(error)
    return fut


def _answers(monkeypatch, answer, gate=None, raises=None, started=None):
    """_neutron_as_caller answering `answer(ctx)`; `gate`: an event each question waits for first; `raises`: a dict
    token -> an error its first question raises; `started`: an event set as a question begins."""
    asked = []

    def as_caller(ctx, path, key):
        asked.append((ctx.auth_token, path))
        if started is not None:
            started.set()
        if gate is not None:
            gate.wait(5)
        if raises and ctx.auth_token in raises:
            raise raises.pop(ctx.auth_token)
        return answer(ctx)

    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    return asked


def test_a_refusal_is_only_its_own_requests_answer_and_never_kept(monkeypatch):
    found = {"id": NET, "project_id": "p1"}
    gate, started = threading.Event(), threading.Event()
    asked = _answers(monkeypatch, lambda ctx: None if ctx.auth_token == "tok-1" else found, gate=gate,
                     started=started)
    a, b = _member("tok-1"), _member("tok-2")
    api_app._caller_ask_soon(a, "network", NET, NETWORK, "network")
    assert started.wait(5)                # a's question runs
    out = {}
    t = threading.Thread(target=lambda: out.update(b=api_app._caller_check(b, "network", NET, NETWORK, "network")))
    t.start()
    time.sleep(0.2)                       # b waits on a's question, which is running
    gate.set()
    t.join(5)
    assert out["b"] == found                                                       # b asked for itself
    assert asked == [("tok-1", NETWORK), ("tok-2", NETWORK)]
    _settled()
    ck = ("p1", False, "network", NET)
    assert api_app._CALLER_CHECKS[ck][1] == found                                  # b's answer kept, a's refusal not
    # a's own refusal is a's answer, and is not kept
    api_app._CALLER_CHECKS.clear()
    api_app._caller_ask_soon(a, "network", NET, NETWORK, "network")
    assert api_app._caller_check(a, "network", NET, NETWORK, "network") is None
    _settled()
    assert ck not in api_app._CALLER_CHECKS and len(asked) == 3


def test_a_failure_is_raised_to_the_request_that_asked_and_another_asks_for_itself(monkeypatch):
    found = {"id": NET, "project_id": "p1"}
    a, b = _member("tok-1"), _member("tok-2")
    started = threading.Event()
    asked = _answers(monkeypatch, lambda ctx: found, raises={"tok-1": RuntimeError("Neutron: 503")}, started=started)
    api_app._caller_ask_soon(a, "network", NET, NETWORK, "network")
    assert started.wait(5)
    _settled()                                                                     # a's early question failed
    api_app._CALLER_ASKED[("p1", False, "network", NET)] = (_failed(RuntimeError("Neutron: 503")), id(a))
    with pytest.raises(RuntimeError, match="503"):
        api_app._caller_check(a, "network", NET, NETWORK, "network")            # as asking itself would have
    assert asked == [("tok-1", NETWORK)]                                           # not asked again
    api_app._CALLER_ASKED.clear()
    gate, started = threading.Event(), threading.Event()
    asked = _answers(monkeypatch, lambda ctx: found, gate=gate, raises={"tok-1": RuntimeError("Neutron: 503")},
                     started=started)
    api_app._caller_ask_soon(a, "network", NET, NETWORK, "network")
    assert started.wait(5)
    out = {}
    t = threading.Thread(target=lambda: out.update(b=api_app._caller_check(b, "network", NET, NETWORK, "network")))
    t.start()
    time.sleep(0.2)
    gate.set()
    t.join(5)
    assert out["b"] == found and asked == [("tok-1", NETWORK), ("tok-2", NETWORK)]


def test_a_question_still_waiting_for_a_thread_is_taken_back_and_asked_at_once(monkeypatch):
    found = {"id": NET, "project_id": "p1"}
    asked = _answers(monkeypatch, lambda ctx: found)
    busy = threading.Event()
    pool = concurrent.futures.ThreadPoolExecutor(1)
    pool.submit(busy.wait, 10)                                                     # its one thread is busy
    monkeypatch.setattr(api_app, "_CALLER_POOL", pool)
    try:
        ctx = _member()
        api_app._caller_ask_soon(ctx, "network", NET, NETWORK, "network")
        t0 = time.monotonic()
        assert api_app._caller_check(ctx, "network", NET, NETWORK, "network") == found
        assert time.monotonic() - t0 < 2 and asked == [("tok-m", NETWORK)] and not api_app._CALLER_ASKED
    finally:
        busy.set()
        pool.shutdown(wait=True)


def test_another_requests_question_still_waiting_for_a_thread_is_left_to_it(monkeypatch):
    found = {"id": NET, "project_id": "p1"}
    asked = _answers(monkeypatch, lambda ctx: found)
    busy = threading.Event()
    pool = concurrent.futures.ThreadPoolExecutor(1)
    pool.submit(busy.wait, 10)
    monkeypatch.setattr(api_app, "_CALLER_POOL", pool)
    try:
        a, b = _member("tok-1"), _member("tok-2")
        api_app._caller_ask_soon(a, "network", NET, NETWORK, "network")
        fut = api_app._CALLER_ASKED[("p1", False, "network", NET)][0]
        t0 = time.monotonic()
        assert api_app._caller_check(b, "network", NET, NETWORK, "network") == found       # at once, itself
        assert time.monotonic() - t0 < 2 and asked == [("tok-2", NETWORK)] and not fut.cancelled()
    finally:
        busy.set()
        pool.shutdown(wait=True)
    _settled()
    assert asked == [("tok-2", NETWORK), ("tok-1", NETWORK)]                               # a's ran later


def test_one_question_per_key_at_a_time(monkeypatch):
    gate = threading.Event()
    asked = _answers(monkeypatch, lambda ctx: {"id": "x"}, gate=gate)
    api_app._caller_ask_early(_member("tok-1"), {"network_id": NET, "security_groups": [SG1, SG1]})
    api_app._caller_ask_early(_member("tok-2"), {"network_id": NET, "security_groups": [SG1]})
    gate.set()
    _settled()
    assert sorted(asked) == sorted([("tok-1", GROUP), ("tok-1", NETWORK)])


def test_an_admins_direct_create_asks_its_network_once_for_both_checks(monkeypatch):
    found = {"id": NET, "project_id": "p1", "shared": False}
    asked = _answers(monkeypatch, lambda ctx: found)
    admin = _admin()
    api_app._caller_ask_early(admin, {"network_id": NET, "direct": True})
    _settled()
    assert asked == [("tok-a", NETWORK)]                                               # asked early
    assert api_app._caller_check(admin, "network", NET, NETWORK, "network") == found   # _direct_wanted's read
    assert asked == [("tok-a", NETWORK)]


def test_nothing_is_asked_early_where_nothing_would_be_asked_or_a_kept_answer_serves(monkeypatch):
    asked = _answers(monkeypatch, lambda ctx: {"id": "x"})
    shared = "99999999-8888-4777-8666-555555555555"
    CONF.set_override("sandbox_network_id", shared, group="neutron")
    try:
        cases = [({"network_id": shared, "security_groups": [SG1]}, _member()),         # the cloud's network
                 ({"network_id": NET, "port_id": "up1"}, _member()),                    # the caller's own port
                 ({"network_id": "not-an-id", "security_groups": [SG1]}, _member()),    # not a network's id
                 ({"security_groups": [SG1]}, _member()),                               # no network named
                 ({"network_id": NET}, _admin())]                                       # an admin, no direct asked
        for body, ctx in cases:
            api_app._caller_ask_early(ctx, body)
            _settled()
            assert asked == [], (body, asked)
        # a group by name is not kept, so not asked early either; a kept answer (fresh or stale) serves
        api_app._CALLER_CHECKS[("p1", False, "network", NET)] = (time.monotonic() - 1800, {"id": NET})
        api_app._caller_ask_early(_member(), {"network_id": NET, "security_groups": ["web"]})
        _settled()
        assert asked == []
        # where answers are not kept, nothing is asked early
        api_app._CALLER_CHECKS.clear()
        CONF.set_override("caller_check_cache_s", 0, group="api")
        api_app._caller_ask_early(_member(), {"network_id": NET, "security_groups": [SG1]})
        _settled()
        assert asked == []
        # POSITIVE CONTROL: a member's create on its network, with a group by id
        CONF.set_override("caller_check_cache_s", 60, group="api")
        api_app._caller_ask_early(_member(), {"network_id": NET, "security_groups": [SG1]})
        _settled()
        assert sorted(asked) == sorted([("tok-m", GROUP), ("tok-m", NETWORK)])
    finally:
        CONF.clear_override("sandbox_network_id", group="neutron")


def test_the_warm_up_reads_neutrons_endpoint_once_and_a_failure_stops_nothing(monkeypatch):
    made, log = [], []
    _fake_neutron(monkeypatch, made, log)
    prefetched = []
    monkeypatch.setattr(quota, "prefetch", lambda ids: prefetched.append(list(ids)) or 0)
    api = api_app.API(conductor=object(), agent=object())
    api._warm_up_now()
    assert log == [("get_endpoint",)] and api_app._CALLER_NEUTRON_URL == "http://neutron.test:9696"
    # a create's first check is then the caller's GET alone
    api_app._neutron_as_caller(_member(), NETWORK, "network")
    assert [e[0] for e in log] == ["get_endpoint", "session.get"] and prefetched == [[]]
    # Keystone not answering: the rest of the warm-up runs, and the first check reads the endpoint then
    monkeypatch.setattr(api_app, "_CALLER_NEUTRON_URL", None)

    def no_keystone():
        raise exception.SandreduException("Keystone did not answer")

    monkeypatch.setattr(api_app, "_caller_neutron_ready", no_keystone)
    api._warm_up_now()
    assert prefetched == [[], []] and api_app._CALLER_NEUTRON_URL is None

"""A new API process keeps its caller checks ahead at its start (api/app.py _caller_checks_warm, 7 Dec 2026). redu's speed test right after release 17
had five slow starts in its first two minutes, each one process's first create of the project on its network, which
asks Neutron with the caller's token on the create's path. Now the process asks Neutron as the service user at its
start for the networks and groups its projects' live sandboxes use, keeps only what that project owns, kept as old as
the cache's time so the first use asks again as the caller, and never replaces an answer asked as the caller."""
import datetime
import threading
import time

import pytest

from sandredu.api import app as api_app
from sandredu.common import context, reqtimer
from sandredu.conf import CONF
from sandredu.db import api as db

SANDBOX_NET = "sandbox-net"


@pytest.fixture
def kept():
    CONF.set_override("caller_check_cache_s", 60, group="api")
    CONF.set_override("sandbox_network_id", SANDBOX_NET, group="neutron")
    yield 60
    CONF.clear_override("caller_check_cache_s", group="api")
    CONF.clear_override("sandbox_network_id", group="neutron")


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _sandbox(ctx, project_id, network_id, status="running", groups=None, claimed_ago_s=0.0):
    decision = {"network": {"security_groups": groups}} if groups is not None else {}
    return db.sandbox_create(ctx, {
        "template_id": "t1", "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 512, "disk_gb": 4,
        "status": status, "project_id": project_id, "network_id": network_id, "decision": decision,
        "created_at": _now() - datetime.timedelta(seconds=claimed_ago_s),
        "claimed_at": _now() - datetime.timedelta(seconds=claimed_ago_s)})


def _uuid(n):
    return f"00000000-0000-4000-8000-{n:012d}"


N1, N2, G1, G2 = _uuid(1), _uuid(2), _uuid(11), _uuid(12)


def _service(monkeypatch, views, fail=()):
    asked = []

    def as_service(path, key):
        asked.append(path)
        rid = path.rsplit("/", 1)[1]
        if rid in fail:
            raise RuntimeError("Neutron is down")
        return views.get(rid)
    monkeypatch.setattr(api_app, "_neutron_as_service", as_service)
    return asked


def _caller(monkeypatch, views, delay=0.0):
    asked = []

    def as_caller(ctx, path, key):
        time.sleep(delay)                                                # Neutron's own time
        asked.append((ctx.project_id, path))
        return views.get(path.rsplit("/", 1)[1])
    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    return asked


def _ctx(project_id="p1"):
    return context.RequestContext(user_id="u", project_id=project_id, roles=["member"], auth_token="tok")


def _wait_refreshed(timeout=5.0):
    t0 = time.time()
    while api_app._CALLER_REFRESHING and time.time() - t0 < timeout:
        time.sleep(0.01)


def test_live_network_checks_reads_each_live_pair_with_its_groups():
    ctx = context.get_admin_context()
    _sandbox(ctx, "p1", N1, groups=[G1], claimed_ago_s=30)
    _sandbox(ctx, "p1", N1, status="paused", groups=[G2, G1], claimed_ago_s=20)
    _sandbox(ctx, "p2", N2, status="suspended", claimed_ago_s=10)
    _sandbox(ctx, "p3", _uuid(3), status="deleted")                       # not live
    _sandbox(ctx, "p4", SANDBOX_NET)                                     # the cloud's sandbox network
    _sandbox(ctx, None, N1, status="warm")                               # a warm VM: no project
    got = db.live_network_checks(ctx, SANDBOX_NET, 10)
    assert got == [{"project_id": "p2", "network_id": N2, "groups": []},
                   {"project_id": "p1", "network_id": N1, "groups": [G2, G1]}]
    assert db.live_network_checks(ctx, SANDBOX_NET, 1) == [{"project_id": "p2", "network_id": N2, "groups": []}]


def test_owned_network_and_groups_are_kept_as_old_as_the_cache_and_the_first_use_asks_as_the_caller(kept,
                                                                                                       monkeypatch):
    admin = context.get_admin_context()
    _sandbox(admin, "p1", N1, groups=[G1])
    views = {N1: {"id": N1, "project_id": "p1", "shared": False}, G1: {"id": G1, "project_id": "p1"}}
    _service(monkeypatch, views)
    asked = _caller(monkeypatch, views, delay=0.3)
    assert api_app._caller_checks_warm(admin) == 4                       # network and group, both admin flags
    for kind, rid in (("network", N1), ("security_group", G1)):
        for flag in (False, True):
            t, found = api_app._CALLER_CHECKS[("p1", flag, kind, rid)]
            assert found == views[rid]
            assert kept - 1 <= time.monotonic() - t < kept + 5          # past the cache's time, within the stale limit
    t0 = time.monotonic()
    got = api_app._caller_check(_ctx(), "network", N1, f"/v2.0/networks/{N1}", "network")
    assert got == views[N1] and time.monotonic() - t0 < 0.15            # served at once: no wait on Neutron's 0.3 s
    _wait_refreshed()
    assert asked == [("p1", f"/v2.0/networks/{N1}")]                     # then asked again with the caller's token
    assert time.monotonic() - api_app._CALLER_CHECKS[("p1", False, "network", N1)][0] < 5


def test_nothing_is_kept_for_a_network_or_group_the_project_does_not_own(kept, monkeypatch):
    admin = context.get_admin_context()
    _sandbox(admin, "p1", N1, groups=[G1])                               # a network shared with p1, another's group
    _service(monkeypatch, {N1: {"id": N1, "project_id": "owner", "shared": True},
                           G1: {"id": G1, "project_id": "owner"}})
    asked = _caller(monkeypatch, {N1: {"id": N1, "project_id": "owner", "shared": True}})
    assert api_app._caller_checks_warm(admin) == 0
    assert api_app._CALLER_CHECKS == {}
    api_app._caller_check(_ctx(), "network", N1, f"/v2.0/networks/{N1}", "network")
    assert asked == [("p1", f"/v2.0/networks/{N1}")]                     # asked as the caller on its first use, as before


def test_an_answer_asked_as_the_caller_is_never_replaced(kept, monkeypatch):
    admin = context.get_admin_context()
    _sandbox(admin, "p1", N1)
    mine = (time.monotonic(), {"id": N1, "project_id": "p1", "as": "caller"})
    api_app._CALLER_CHECKS[("p1", False, "network", N1)] = mine
    _service(monkeypatch, {N1: {"id": N1, "project_id": "p1", "as": "service"}})
    assert api_app._caller_checks_warm(admin) == 1                       # the admin flag's only
    assert api_app._CALLER_CHECKS[("p1", False, "network", N1)] is mine


def test_each_network_is_asked_once_and_a_failure_keeps_nothing_for_it(kept, monkeypatch):
    admin = context.get_admin_context()
    _sandbox(admin, "p1", N1, groups=[G1, G2])
    _sandbox(admin, "p1", N1, groups=[G1])
    asked = _service(monkeypatch, {N1: {"id": N1, "project_id": "p1"}, G2: {"id": G2, "project_id": "p1"}},
                     fail=(G1,))
    assert api_app._caller_checks_warm(admin) == 4
    assert sorted(asked) == sorted([f"/v2.0/networks/{N1}", f"/v2.0/security-groups/{G1}",
                                    f"/v2.0/security-groups/{G2}"])
    assert ("p1", False, "security_group", G1) not in api_app._CALLER_CHECKS
    assert ("p1", False, "security_group", G2) in api_app._CALLER_CHECKS


def test_a_network_and_group_two_projects_use_are_asked_once_and_kept_for_their_owner_only(kept, monkeypatch):
    admin = context.get_admin_context()
    _sandbox(admin, "p1", N1, groups=[G1])
    _sandbox(admin, "p2", N1, groups=[G1])                               # p1's network and group, shared with p2
    asked = _service(monkeypatch, {N1: {"id": N1, "project_id": "p1"}, G1: {"id": G1, "project_id": "p1"}})
    assert api_app._caller_checks_warm(admin) == 4                       # p1's two, both flags; nothing of p2's
    assert sorted(asked) == sorted([f"/v2.0/networks/{N1}", f"/v2.0/security-groups/{G1}"])
    assert not any(ck[0] == "p2" for ck in api_app._CALLER_CHECKS)


def test_off_where_answers_are_not_kept(monkeypatch):
    monkeypatch.setattr(db, "live_network_checks", lambda *a, **k: pytest.fail("no read when nothing is kept"))
    assert api_app._caller_checks_warm(context.get_admin_context()) == 0


def test_the_warm_up_thread_starts_for_kept_answers_without_unified_limits(kept, monkeypatch):
    started = []

    class FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            started.append(name)

        def start(self):
            pass
    monkeypatch.setattr(threading, "Thread", FakeThread)
    api_app.API(conductor=object(), agent=object()).warm_up()
    assert started == ["api-warm-up"]


def test_a_requests_wait_on_neutron_is_timed_as_caller(kept, monkeypatch):
    def slow_get(ctx, path, key):
        with reqtimer.phase("caller"):                                   # as _neutron_as_caller times its GET
            time.sleep(0.02)
        return {"id": N1, "project_id": "p1"}
    monkeypatch.setattr(api_app, "_neutron_as_caller", slow_get)
    reqtimer.begin()
    try:
        api_app._caller_check(_ctx(), "network", N1, f"/v2.0/networks/{N1}", "network")
        assert reqtimer.parts().get("caller", 0) >= 15
    finally:
        reqtimer.end()


def test_the_real_ask_is_timed_inside_a_request_and_not_outside(kept, monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {"network": {"id": N1}}

    class Svc:
        session = type("S", (), {"get": staticmethod(lambda *a, **k: (time.sleep(0.01), Resp())[1])})()

        def get_endpoint(self):
            return "http://neutron"

        def get(self, *a, **k):
            return Resp()
    monkeypatch.setattr(api_app, "_caller_neutron", lambda: (Svc(), "http://neutron"))
    reqtimer.begin()
    try:
        assert api_app._neutron_as_caller(_ctx(), f"/v2.0/networks/{N1}", "network") == {"id": N1}
        assert reqtimer.parts().get("caller", 0) >= 5
    finally:
        reqtimer.end()
    assert api_app._neutron_as_caller(_ctx(), f"/v2.0/networks/{N1}", "network") == {"id": N1}   # no record, no error


def test_the_wait_for_a_question_asked_early_is_timed_as_caller(kept, monkeypatch):
    def slow(ctx, path, key):
        time.sleep(0.05)                                                 # in the pool's thread: no record there
        return {"id": N1, "project_id": "p1"}
    monkeypatch.setattr(api_app, "_neutron_as_caller", slow)
    reqtimer.begin()
    try:
        ctx = _ctx()
        api_app._caller_ask_early(ctx, {"network_id": N1})               # the create's question, asked at once
        fut = api_app._CALLER_ASKED[("p1", False, "network", N1)][0]
        t0 = time.time()
        while not (fut.running() or fut.done()) and time.time() - t0 < 5:
            time.sleep(0.001)                                            # started: the check waits for it
        got = api_app._caller_check(ctx, "network", N1, f"/v2.0/networks/{N1}", "network")
        assert got == {"id": N1, "project_id": "p1"}
        assert reqtimer.parts().get("caller", 0) >= 20
    finally:
        reqtimer.end()

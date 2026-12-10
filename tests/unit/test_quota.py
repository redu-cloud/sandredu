"""Quota enforcement: limits cached per project, usage counted live, same over-limit semantics as oslo.limit."""

import time
import types

import pytest

from sandredu.common import exception, quota
from sandredu.conf import CONF


class FakeEnforcer:
    def __init__(self, limits, model="flat"):
        self.limits = limits
        self.model = types.SimpleNamespace(name=model)
        self.limit_calls = 0
        self.enforce_calls = 0

    def get_project_limits(self, project_id, resources):
        self.limit_calls += 1
        return [(r, self.limits.get(r, 0)) for r in resources]

    def enforce(self, project_id, deltas):
        self.enforce_calls += 1


@pytest.fixture
def unified(monkeypatch):
    CONF.set_override("driver", "unified_limits", group="quota")
    quota.reset_cache()
    usage = {"sandboxes": 0, "sandbox_vcpus": 0, "sandbox_memory_mb": 0, "sandbox_disk_gb": 0}
    monkeypatch.setattr(quota, "_usage_callback", lambda pid, names: {n: usage[n] for n in names})
    yield usage
    CONF.clear_override("driver", group="quota")
    CONF.clear_override("limits_cache_s", group="quota")
    quota.reset_cache()


def _use(monkeypatch, enf):
    monkeypatch.setattr(quota, "_enforcer", lambda: enf)


def test_limits_fetched_once_per_project_within_ttl(unified, monkeypatch):
    enf = FakeEnforcer({"sandboxes": 5, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    for _ in range(5):
        quota.enforce(None, "p1", 1, 512)
    assert enf.limit_calls == 1
    quota.enforce(None, "p2", 1, 512)
    assert enf.limit_calls == 2


def test_ttl_zero_asks_every_time(unified, monkeypatch):
    CONF.set_override("limits_cache_s", 0, group="quota")
    enf = FakeEnforcer({"sandboxes": 5, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    quota.enforce(None, "p1", 1, 512)
    quota.enforce(None, "p1", 1, 512)
    assert enf.limit_calls == 2


def _age(project_id, seconds):
    at, limits = quota._LIMITS[project_id]
    quota._LIMITS[project_id] = (at - seconds, limits)


def _wait_refresh(timeout=5.0):
    deadline = time.monotonic() + timeout
    while quota._REFRESHING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not quota._REFRESHING


def test_stale_limits_served_while_refreshed_in_background(unified, monkeypatch):
    enf = FakeEnforcer({"sandboxes": 1, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    quota.enforce(None, "p1", 1, 512)
    unified["sandboxes"] = 1
    enf.limits["sandboxes"] = 5          # raised in Keystone
    _age("p1", 61)
    with pytest.raises(exception.QuotaExceeded):
        quota.enforce(None, "p1", 1, 512)  # this request still sees the cached limit of 1 ...
    _wait_refresh()
    assert enf.limit_calls == 2            # ... while one background refresh fetched the new one
    quota.enforce(None, "p1", 1, 512)      # the next request sees 5


def test_very_stale_limits_still_served_while_refreshed(unified, monkeypatch):
    # 2 Dec 2026: however old the cached limits, a request never waits for Keystone (it waited past 10 x
    # limits_cache_s before, 280 to 400 ms per process on a live cloud); one background refresh fetches the new ones.
    enf = FakeEnforcer({"sandboxes": 1, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    quota.enforce(None, "p1", 1, 512)
    unified["sandboxes"] = 1
    enf.limits["sandboxes"] = 5
    _age("p1", 24 * 3600)
    with pytest.raises(exception.QuotaExceeded):
        quota.enforce(None, "p1", 1, 512)  # still the cached limit of 1, answered at once
    _wait_refresh()
    assert enf.limit_calls == 2            # one background refresh
    quota.enforce(None, "p1", 1, 512)      # the next request sees 5


def test_never_fetched_project_is_fetched_on_the_request(unified, monkeypatch):
    enf = FakeEnforcer({"sandboxes": 5, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    assert "p9" not in quota._LIMITS
    quota.enforce(None, "p9", 1, 512)      # nothing cached: the request fetches
    assert enf.limit_calls == 1
    assert "p9" in quota._LIMITS


def test_failed_refresh_keeps_cached_limits(unified, monkeypatch):
    enf = FakeEnforcer({"sandboxes": 5, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    quota.enforce(None, "p1", 1, 512)

    def down(project_id, resources):
        raise ConnectionError("keystone down")

    monkeypatch.setattr(enf, "get_project_limits", down)
    _age("p1", 61)
    quota.enforce(None, "p1", 1, 512)
    _wait_refresh()
    assert quota._LIMITS["p1"][1]["sandboxes"] == 5


def test_over_limit_uses_live_usage(unified, monkeypatch):
    enf = FakeEnforcer({"sandboxes": 2, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    quota.enforce(None, "p1", 1, 512)
    unified["sandboxes"] = 2
    with pytest.raises(exception.QuotaExceeded) as e:
        quota.enforce(None, "p1", 1, 512)
    assert "Resource sandboxes is over limit of 2 due to current usage 2 and delta 1" in str(e.value)
    assert enf.limit_calls == 1


def test_unlimited_and_missing_limits(unified, monkeypatch):
    enf = FakeEnforcer({"sandboxes": -1, "sandbox_vcpus": -1})  # memory has no limit at all: counts as 0
    _use(monkeypatch, enf)
    unified["sandboxes"] = 10**6
    with pytest.raises(exception.QuotaExceeded) as e:
        quota.enforce(None, "p1", 1, 512)
    assert "sandbox_memory_mb" in str(e.value) and "Resource sandboxes" not in str(e.value)


def test_strict_two_level_left_to_oslo_limit(unified, monkeypatch):
    enf = FakeEnforcer({}, model="strict-two-level")
    _use(monkeypatch, enf)
    quota.enforce(None, "p1", 1, 512)
    assert enf.enforce_calls == 1 and enf.limit_calls == 0


def test_noop_driver_does_nothing(monkeypatch):
    def boom():
        raise AssertionError("enforcer must not be built")

    monkeypatch.setattr(quota, "_enforcer", boom)
    quota.enforce(None, "p1", 1, 512)


def test_warm_up_builds_the_enforcer_in_the_background(unified, monkeypatch):
    built = []
    monkeypatch.setattr(quota, "_enforcer", lambda: built.append(1))
    quota.warm_up()
    deadline = time.monotonic() + 5
    while not built and time.monotonic() < deadline:
        time.sleep(0.01)
    assert built == [1]


def test_cold_cache_burst_fetches_once(unified, monkeypatch):
    import threading

    enf = FakeEnforcer({"sandboxes": 50, "sandbox_vcpus": 50, "sandbox_memory_mb": 50000, "sandbox_disk_gb": 1000})
    real = enf.get_project_limits

    def slow(project_id, resources):
        time.sleep(0.05)              # a Keystone round trip
        return real(project_id, resources)

    enf.get_project_limits = slow
    _use(monkeypatch, enf)
    barrier = threading.Barrier(10)

    def one():
        barrier.wait()
        quota.enforce(None, "p1", 1, 512)

    threads = [threading.Thread(target=one) for _ in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert enf.limit_calls == 1


def test_recheck_catches_a_concurrent_overrun(unified, monkeypatch):
    # two creates that both passed enforce() at the same moment: the recheck after the create sees the overrun
    _use(monkeypatch, FakeEnforcer({"sandboxes": 2, "sandbox_vcpus": 10, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 1000}))
    unified.update({"sandboxes": 2, "sandbox_vcpus": 2, "sandbox_memory_mb": 1024})
    quota.recheck(None, "p1")                              # exactly at the limit: fine
    unified["sandboxes"] = 3                               # the other create landed too
    with pytest.raises(exception.QuotaExceeded):
        quota.recheck(None, "p1")
    CONF.set_override("recheck", False, group="quota")
    try:
        quota.recheck(None, "p1")                          # off: no recheck
    finally:
        CONF.clear_override("recheck", group="quota")


def test_recheck_runs_only_near_the_limit(unified, monkeypatch):
    # the recheck costs a usage count (2.4 ms measured): far from every limit it is skipped
    _use(monkeypatch, FakeEnforcer({"sandboxes": 20, "sandbox_vcpus": 40, "sandbox_memory_mb": 40960, "sandbox_disk_gb": 1000}))
    unified.update({"sandboxes": 2, "sandbox_vcpus": 2, "sandbox_memory_mb": 1024})
    room = quota.enforce(None, "p1", 1, 512)
    assert room == 17                                       # sandboxes: 20 - 2 - 1 more of this size
    calls = []
    monkeypatch.setattr(quota, "_usage_callback", lambda pid, names: calls.append(1) or
                        {n: unified[n] for n in names})
    quota.recheck(None, "p1", headroom=room)
    assert calls == []                                      # skipped: 17 >= recheck_headroom (10)
    quota.recheck(None, "p1", headroom=3)
    assert calls == [1]                                     # near the limit: counted again


def test_oslo_limit_2_6_endpoint_lookup_is_worked_around(monkeypatch):
    # oslo.limit 2.6.1 (2025.1) with openstacksdk 4.4.1 failed in its endpoint lookup by service type:
    # "object of type 'generator' has no len()" (measured on the 2025.1 deploy); the lookup by endpoint_id works
    from oslo_limit import limit

    made = []

    class FlakyEnforcer:
        def __init__(self, usage_callback, cache=True):
            made.append(CONF.oslo_limit.endpoint_id)
            if not CONF.oslo_limit.endpoint_id:
                raise TypeError("object of type 'generator' has no len()")
            self.model = types.SimpleNamespace(name="flat")

    monkeypatch.setattr(limit, "Enforcer", FlakyEnforcer)
    monkeypatch.setattr(quota, "_resolve_endpoint_id", lambda: "ep-123")
    try:
        assert isinstance(quota._new_enforcer(), FlakyEnforcer)
        assert made == [None, "ep-123"] and CONF.oslo_limit.endpoint_id == "ep-123"
    finally:
        CONF.clear_override("endpoint_id", group="oslo_limit")
    # any other TypeError is not swallowed
    monkeypatch.setattr(limit, "Enforcer", lambda *a, **kw: (_ for _ in ()).throw(TypeError("something else")))
    with pytest.raises(TypeError):
        quota._new_enforcer()


def test_prefetch_fills_the_cache_so_the_first_create_fetches_nothing(unified, monkeypatch):
    # 2 Dec 2026: a new API process's first create of a project fetched its limits (130 to 240 ms on a live cloud);
    # the warm-up prefetches them, each project once, so that create is answered from the cache
    enf = FakeEnforcer({"sandboxes": 50, "sandbox_vcpus": 50, "sandbox_memory_mb": 50000, "sandbox_disk_gb": 1000})
    _use(monkeypatch, enf)
    assert quota.prefetch(["p1", "p2", "p1"]) == 2
    assert enf.limit_calls == 2
    quota.enforce(None, "p1", 1, 512)
    quota.enforce(None, "p2", 1, 512)
    assert enf.limit_calls == 2                    # both creates answered from the prefetched limits
    assert quota.prefetch(["p1"]) == 0             # cached already: not fetched again


def test_prefetch_stops_at_the_cap_and_survives_a_failing_project(unified, monkeypatch):
    enf = FakeEnforcer({"sandboxes": 50, "sandbox_vcpus": 50, "sandbox_memory_mb": 50000, "sandbox_disk_gb": 1000})
    real = enf.get_project_limits

    def flaky(project_id, resources):
        if project_id == "bad":
            raise RuntimeError("keystone said no")
        return real(project_id, resources)

    enf.get_project_limits = flaky
    _use(monkeypatch, enf)
    monkeypatch.setattr(quota, "WARM_UP_PROJECTS", 3)
    assert quota.prefetch(["bad", "p1", "p2", "p3", "p4"]) == 2      # bad failed, p3 and p4 past the cap
    quota.enforce(None, "p1", 1, 512)                               # cached: no fetch
    assert enf.limit_calls == 2


def test_prefetch_does_nothing_without_unified_limits(monkeypatch):
    def boom():
        raise AssertionError("no enforcer without unified limits")

    monkeypatch.setattr(quota, "_enforcer", boom)
    assert quota.prefetch(["p1"]) == 0


def test_an_old_enforcer_is_rebuilt_in_the_background_while_requests_use_it(unified, monkeypatch):
    # 2 Dec 2026: rebuilt on the request once an hour, it cost a create 224 to 232 ms on a live cloud
    import threading

    built, release = [], threading.Event()

    def slow_new():
        release.wait(5)
        built.append(object())
        return built[-1]

    old = object()
    monkeypatch.setattr(quota, "_new_enforcer", slow_new)
    quota._set_enforcer(old, time.monotonic() - quota.ENFORCER_MAX_AGE_S - 1)
    t0 = time.monotonic()
    assert quota._enforcer() is old and quota._enforcer() is old       # answered at once, the build still running
    assert time.monotonic() - t0 < 1
    release.set()
    deadline = time.monotonic() + 5
    while not built and time.monotonic() < deadline:
        time.sleep(0.01)
    deadline = time.monotonic() + 5
    while quota._enforcer() is old and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(built) == 1 and quota._enforcer() is built[0]           # one rebuild, then the new one in use


def test_a_failed_rebuild_keeps_the_old_enforcer_and_waits_before_trying_again(unified, monkeypatch):
    calls = []

    def failing_new():
        calls.append(1)
        raise RuntimeError("keystone down")

    old = object()
    monkeypatch.setattr(quota, "_new_enforcer", failing_new)
    quota._set_enforcer(old, time.monotonic() - quota.ENFORCER_MAX_AGE_S - 1)
    assert quota._enforcer() is old
    deadline = time.monotonic() + 5
    while (not calls or quota._ENFORCER_REBUILDING) and time.monotonic() < deadline:
        time.sleep(0.01)
    for _ in range(20):
        assert quota._enforcer() is old
    assert len(calls) == 1                                              # no new try until ENFORCER_RETRY_S


def test_a_process_with_no_enforcer_builds_it_once(unified, monkeypatch):
    import threading

    built = []
    monkeypatch.setattr(quota, "_new_enforcer", lambda: built.append(object()) or built[-1])
    barrier = threading.Barrier(8)
    got = []

    def one():
        barrier.wait()
        got.append(quota._enforcer())

    threads = [threading.Thread(target=one) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(built) == 1 and all(g is built[0] for g in got)

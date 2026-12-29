"""A create's quota counted by its warm claim's own transaction (2 Dec 2026, quota.claim_check): one database
transaction less per warm create, and every path still checked once before anything is taken or built. The whole
control plane runs in one process (tests/unit/test_api_flow.py)."""

import pytest

from sandredu.common import context, exception, hoststate, quota
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_quota import FakeEnforcer

ADMIN = context.get_admin_context()


@pytest.fixture
def limited(stack, monkeypatch):
    """Unified limits with a flat model; `set(n)` gives project p1 room for n sandboxes (and plenty of the rest). 30
    by default: room enough that the recheck ([quota] recheck_headroom, 10) is skipped."""
    enf = FakeEnforcer({})
    monkeypatch.setattr(quota, "_enforcer", lambda: enf)
    CONF.set_override("driver", "unified_limits", group="quota")
    quota.reset_cache()

    def set_limit(n):
        enf.limits = {"sandboxes": n, "sandbox_vcpus": 64, "sandbox_memory_mb": 65536, "sandbox_disk_gb": 1000}
        quota.reset_cache()

    set_limit(30)
    yield set_limit
    CONF.clear_override("driver", group="quota")
    quota.reset_cache()


def _template(stack, warm=2):
    st, body = call(stack["app"], "POST", "/v1/templates",
                    {"name": "q", "engine": "fake", "local_path": str(stack["tdir"]), "vcpus": 1, "memory_mb": 512,
                     "visibility": "public", "extra": {"warm": warm}}, roles="admin,member,reader")
    assert st == 201, body
    if warm:
        stack["conductor"].plan_warm()
        wait_warm(warm)
    return body["template"]


def _warm_ids():
    return {r["id"] for r in db.sandbox_list(ADMIN, statuses=["warm"], include_warm=True)}


def _spy_usage(monkeypatch):
    """Calls of db.project_usage: the count made apart from a claim (enforce, run_apart, recheck)."""
    calls = []
    real = db.project_usage

    def spy(ctx, project_id):
        calls.append(project_id)
        return real(ctx, project_id)

    monkeypatch.setattr(db, "project_usage", spy)
    return calls


def test_a_warm_create_counts_its_quota_in_the_claim_only(stack, limited, monkeypatch):
    _template(stack)
    calls = _spy_usage(monkeypatch)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 201, body
    t = body["sandbox"]["timings"]
    assert t["path"] == "warm" and t.get("quota_in_claim") is True, t
    assert calls == [], calls                      # no count apart: the claim's transaction made it (room 28: no recheck)


def test_a_warm_create_over_quota_takes_no_vm(stack, limited, monkeypatch):
    _template(stack)
    limited(1)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 201, body
    before = _warm_ids()
    built = []
    monkeypatch.setattr(stack["app"].conductor, "create_sandbox", lambda *a, **kw: built.append(a))
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 413 and "sandboxes" in str(body), body
    assert _warm_ids() == before and built == []
    rows = db.sandbox_list(ADMIN, project_id="p1")
    assert len(rows) == 1 and rows[0]["status"] == "running"


def test_a_create_with_no_warm_vm_left_is_checked_apart_before_the_cold_path(stack, limited, monkeypatch):
    # since 3 Dec 2026 (decision P40 (a)) the claim's count comes with the warm VM it would take: a claim that found
    # none checked nothing, and the create counts apart (run_apart) before the cold path builds anything
    _template(stack, warm=1)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    limited(1)
    built = []
    real_create = stack["app"].conductor.create_sandbox
    monkeypatch.setattr(stack["app"].conductor, "create_sandbox",
                        lambda ctx, request, timeout=None: built.append(request) or real_create(ctx, request, timeout))
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 413, body
    assert built == []                              # the cold path never started
    limited(30)                                     # room 28 after this create: no recheck either
    calls = _spy_usage(monkeypatch)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    assert body["sandbox"]["timings"].get("quota_in_claim") is None and calls == ["p1"], (body, calls)
    assert len(built) == 1


def test_a_create_that_tries_no_claim_is_counted_apart_before_anything_is_built(stack, limited, monkeypatch):
    # no host up: no warm claim is tried, so nothing counted the usage yet; it is counted apart, before the cold path
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 201, body
    monkeypatch.setattr(hoststate, "up_hosts", lambda ctx, max_age_s=5.0: [])
    limited(1)
    built = []
    monkeypatch.setattr(stack["app"].conductor, "create_sandbox", lambda *a, **kw: built.append(a))
    calls = _spy_usage(monkeypatch)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 413, body
    assert built == [] and calls == ["p1"]


def test_a_cold_create_that_tried_no_claim_reports_the_count_in_its_quota_time(stack, limited, monkeypatch):
    _template(stack, warm=0)
    monkeypatch.setattr(hoststate, "up_hosts", lambda ctx, max_age_s=5.0: [])
    calls = _spy_usage(monkeypatch)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    t = body["sandbox"]["timings"]
    assert calls == ["p1"] and "quota_in_claim" not in t and t["cold_reason"] == "no_host_up", t


def test_the_recheck_still_holds_the_limit_against_a_create_that_landed_meanwhile(stack, limited, monkeypatch):
    # Two creates whose counts both passed: the claim's count does not see the other one, as a count apart did not;
    # the recheck after the claim does, and undoes this create (quota.recheck, unchanged)
    _template(stack)
    limited(1)
    real_claim = stack["app"].agent.claim

    def claim_and_another_lands(ctx, host, sid, **kw):
        r = real_claim(ctx, host, sid, **kw)
        db.sandbox_create(ADMIN, {"project_id": "p1", "user_id": "bob", "template_id": "x", "engine": "fake",
                                  "host": "node1", "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "running"})
        return r

    monkeypatch.setattr(stack["app"].agent, "claim", claim_and_another_lands)
    deleted = []
    real_delete = stack["app"].conductor.delete_sandbox
    monkeypatch.setattr(stack["app"].conductor, "delete_sandbox",
                        lambda ctx, sid: deleted.append(sid) or real_delete(ctx, sid))
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 413, body
    assert len(deleted) == 1                         # this create's own sandbox, undone


def test_a_noop_quota_counts_nothing(stack, monkeypatch):
    _template(stack)
    calls = _spy_usage(monkeypatch)
    seen = []
    real = db.sandbox_claim_warm
    monkeypatch.setattr(db, "sandbox_claim_warm", lambda *a, **kw: seen.append(kw.get("usage_check")) or real(*a, **kw))
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
    assert st == 201 and calls == [] and seen == [None], (body, calls, seen)
    assert "quota_in_claim" not in body["sandbox"]["timings"]


def test_a_model_other_than_flat_is_left_to_oslo_limit(stack, monkeypatch):
    # strict-two-level also checks the parent project: oslo.limit counts, as before, and the claim counts nothing
    enf = FakeEnforcer({}, model="strict-two-level")
    monkeypatch.setattr(quota, "_enforcer", lambda: enf)
    CONF.set_override("driver", "unified_limits", group="quota")
    quota.reset_cache()
    try:
        _template(stack)
        seen = []
        real = db.sandbox_claim_warm
        monkeypatch.setattr(db, "sandbox_claim_warm",
                            lambda *a, **kw: seen.append(kw.get("usage_check")) or real(*a, **kw))
        st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q"})
        # the check and the recheck (always, for such a model), as before; the claim counted nothing
        assert st == 201 and enf.enforce_calls == 2 and seen == [None], (body, seen)
    finally:
        CONF.clear_override("driver", group="quota")
        quota.reset_cache()


def test_claim_check_reads_limits_before_and_compares_as_enforce(monkeypatch):
    enf = FakeEnforcer({"sandboxes": 3, "sandbox_vcpus": 8, "sandbox_memory_mb": 4096, "sandbox_disk_gb": 100})
    monkeypatch.setattr(quota, "_enforcer", lambda: enf)
    CONF.set_override("driver", "unified_limits", group="quota")
    quota.reset_cache()
    try:
        c = quota.claim_check(None, "p1", 2, 1024, 10)
        assert enf.limit_calls == 1 and not c.ran
        c({"sandboxes": 1, "sandbox_vcpus": 2, "sandbox_memory_mb": 1024, "sandbox_disk_gb": 10})
        # as enforce() says it: (3 - 1 - 1) // 1 = 1 more of this size by count, (8 - 2 - 2) // 2 = 2 by vCPUs, ...
        assert c.ran and c.room == 1
        with pytest.raises(exception.QuotaExceeded):
            quota.claim_check(None, "p1", 2, 1024, 10)({"sandboxes": 3, "sandbox_vcpus": 0, "sandbox_memory_mb": 0,
                                                        "sandbox_disk_gb": 0})
        with pytest.raises(exception.QuotaExceeded):     # disk counts too
            quota.claim_check(None, "p1", 1, 512, 95)({"sandboxes": 0, "sandbox_vcpus": 0, "sandbox_memory_mb": 0,
                                                       "sandbox_disk_gb": 10})
        assert enf.limit_calls == 1                       # cached
    finally:
        CONF.clear_override("driver", group="quota")
        quota.reset_cache()


def test_a_preplugged_claim_counts_the_quota_and_the_next_claim_does_not(stack, limited, monkeypatch):
    # [seam] warm_on_networks: two claims may be tried (a VM already on the network, then a plain one); the first
    # counts, the second must not count again
    seen = []

    def fake_claim(ctx, template_id, vcpus, memory_mb, owner, hosts=None, preplugged=None, usage_check=None, order=None):
        seen.append((preplugged is not None, usage_check))
        if usage_check is not None:
            usage_check({"sandboxes": 0, "sandbox_vcpus": 0, "sandbox_memory_mb": 0, "sandbox_disk_gb": 0})
        return None

    _template(stack, warm=0)
    monkeypatch.setattr(db, "sandbox_claim_warm", fake_claim)
    monkeypatch.setattr(hoststate, "preplug_hosts", lambda ctx, max_age_s=5.0: ["node1"])
    CONF.set_override("warm_on_networks", True, group="seam")
    from sandredu.api import app as api_app
    monkeypatch.setattr(api_app, "_network_request", lambda ctx, body, nid: (nid, None))
    monkeypatch.setattr(api_app, "_check_network", lambda ctx, nid: None)
    CONF.set_override("warm_network_attach", True, group="api")
    monkeypatch.setattr(hoststate, "attach_hosts", lambda ctx, max_age_s=5.0: ["node1"])
    built = []
    monkeypatch.setattr(stack["app"].conductor, "create_sandbox", lambda *a, **kw: built.append(a) or (
        _ for _ in ()).throw(exception.NoValidHost(reason="test")))
    try:
        st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "q", "network_id": "net-of-p1"})
    finally:
        CONF.clear_override("warm_on_networks", group="seam")
        CONF.clear_override("warm_network_attach", group="api")
    assert [p for p, _ in seen] == [True, False], seen
    assert seen[0][1] is not None and seen[1][1] is None, seen
    assert len(built) == 1                           # then the cold path, with no third count

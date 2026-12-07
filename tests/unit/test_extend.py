"""Extending a sandbox's lifetime (2026-11-18): POST /v1/sandboxes/{id}/action {"action": "extend", "timeout_s": N}.

It ends N seconds from now, never sooner than it already would, and never more than [api] max_lifetime_days (365 by
default; 30 days until 30 Nov 2026) after it began; repeated, it moves the end to N seconds from the repeat (an agent's
keep-alive), and a retry after a lost answer is safe. The reconciler's delete of an expired sandbox takes only a row
that is still expired, so an extend that lands after the reconciler read the row wins."""

import datetime

from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.conductor import manager as conductor_manager
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)


YEAR_S = 365 * 86400


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _ts(s):
    return datetime.datetime.fromisoformat(str(s))


def _sandbox(stack, timeout_s=60):
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "timeout_s": timeout_s})
    assert st == 201, body
    return body["sandbox"]


def _extend(stack, sid, timeout_s, **kw):
    return call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "extend", "timeout_s": timeout_s},
                **kw)


def test_extend_keeps_it_longer_and_never_shortens_it(stack):
    sb = _sandbox(stack, timeout_s=60)
    sid, first = sb["id"], _ts(sb["expires_at"])
    t0 = _now()
    st, r = _extend(stack, sid, 3600)
    assert st == 200, r
    ends = _ts(r["result"]["expires_at"])
    assert abs((ends - (t0 + datetime.timedelta(seconds=3600))).total_seconds()) < 5
    assert _ts(r["result"]["from"]) == first and r["result"]["capped"] is False
    began = _ts(r["sandbox"]["claimed_at"] or r["sandbox"]["created_at"])
    assert r["sandbox"]["expires_at"] == r["result"]["expires_at"]
    assert abs(r["sandbox"]["timeout_s"] - (ends - began).total_seconds()) <= 1      # timeout_s follows
    # a shorter ask changes nothing: an extend never shortens a sandbox's life
    st, r2 = _extend(stack, sid, 10)
    assert st == 200 and _ts(r2["result"]["expires_at"]) == ends, r2
    # the same ask again: the same end, give or take the seconds between the two calls (a keep-alive, a retry)
    st, r3 = _extend(stack, sid, 3600)
    assert st == 200 and 0 <= (_ts(r3["result"]["expires_at"]) - ends).total_seconds() < 5
    # what the API and the database say afterwards
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sid}")
    assert got["sandbox"]["expires_at"] == r3["result"]["expires_at"]


def test_a_paused_sandbox_can_be_extended(stack):
    sid = _sandbox(stack)["id"]
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})
    assert st == 200, r
    st, r = _extend(stack, sid, 7200)
    assert st == 200 and r["sandbox"]["status"] == "paused", r


def test_extend_is_capped_365_days_after_it_began(stack):
    sid = _sandbox(stack)["id"]
    ctx = context.get_admin_context()
    began = _now() - datetime.timedelta(days=364)
    db.sandbox_update(ctx, sid, {"claimed_at": began, "created_at": began})
    assert api_app.max_lifetime_s() == YEAR_S                    # the default: [api] max_lifetime_days = 365
    st, r = _extend(stack, sid, YEAR_S)
    assert st == 200, r
    assert r["result"]["capped"] is True
    limit = began + datetime.timedelta(days=365)
    assert abs((_ts(r["result"]["expires_at"]) - limit).total_seconds()) < 1
    assert r["result"]["timeout_s"] == YEAR_S
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sid}")
    assert got["sandbox"]["expires_at"] == r["result"]["expires_at"] and got["sandbox"]["timeout_s"] == YEAR_S


def test_extends_within_365_days_of_its_start_are_not_capped(stack):
    """Past the 30 days that capped it until 30 Nov 2026: a sandbox 200 days old is kept 100 days more, then to 5 s
    before the end of its year, neither cut."""
    sid = _sandbox(stack)["id"]
    ctx = context.get_admin_context()
    began = _now() - datetime.timedelta(days=200)
    db.sandbox_update(ctx, sid, {"claimed_at": began, "created_at": began})
    t0 = _now()
    st, r = _extend(stack, sid, 100 * 86400)
    assert st == 200 and r["result"]["capped"] is False, r
    assert abs((_ts(r["result"]["expires_at"]) - (t0 + datetime.timedelta(days=100))).total_seconds()) < 5
    assert abs(r["result"]["timeout_s"] - 300 * 86400) <= 5
    left = int((began + datetime.timedelta(days=365) - _now()).total_seconds()) - 5
    st, r = _extend(stack, sid, left)
    assert st == 200 and r["result"]["capped"] is False, r
    assert YEAR_S - 10 <= r["result"]["timeout_s"] <= YEAR_S, r


def test_a_lower_cap_holds_for_extends_and_shortens_nothing(stack):
    """[api] max_lifetime_days lowered to 30 (the cap until 30 Nov 2026): an extend ends no later than 30 days after
    the start, and a sandbox that already ends later keeps its end."""
    sid = _sandbox(stack)["id"]
    ctx = context.get_admin_context()
    began = _now() - datetime.timedelta(days=20)
    later = _now() + datetime.timedelta(days=100)                # set while the cap was a year
    db.sandbox_update(ctx, sid, {"claimed_at": began, "created_at": began, "expires_at": later})
    CONF.set_override("max_lifetime_days", 30, group="api")
    st, r = _extend(stack, sid, 30 * 86400 + 1)
    assert st == 400 and "2592000" in r["errors"][0]["detail"], r
    st, r = _extend(stack, sid, 30 * 86400)
    assert st == 200 and r["result"]["capped"] is True, r
    assert abs((_ts(r["result"]["expires_at"]) - later).total_seconds()) < 1     # not shortened
    db.sandbox_update(ctx, sid, {"expires_at": _now() + datetime.timedelta(hours=1)})
    st, r = _extend(stack, sid, 30 * 86400)
    assert st == 200 and r["result"]["capped"] is True, r
    limit = began + datetime.timedelta(days=30)
    assert abs((_ts(r["result"]["expires_at"]) - limit).total_seconds()) < 1
    assert r["result"]["timeout_s"] == 30 * 86400


def test_extend_refuses_bad_input_and_other_states(stack):
    sid = _sandbox(stack)["id"]
    for bad in (None, 0, -5, "soon", True, YEAR_S + 1, 400 * 86400):
        st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action",
                     {"action": "extend"} if bad is None else {"action": "extend", "timeout_s": bad})
        assert st == 400, (bad, r)
        if bad is None or (isinstance(bad, int) and bad > YEAR_S):
            assert "31536000" in r["errors"][0]["detail"], (bad, r)    # the cap, in seconds
    st, r = _extend(stack, sid, 3600, project="p2")
    assert st == 404, r                                   # another project's sandbox: not found, no existence leak
    st, r = _extend(stack, sid, 3600, roles="reader")
    assert st == 403, r                                   # the action rule: admin or member
    db.sandbox_update(context.get_admin_context(), sid, {"status": "error"})
    st, r = _extend(stack, sid, 3600)
    assert st == 409, r
    st, r = _extend(stack, "0b6f3c1e-2d4a-4b5c-9d8e-7f6a5b4c3d2e", 3600)
    assert st == 404, r


def test_an_extend_after_the_reconciler_read_the_row_wins(stack, monkeypatch):
    sid = _sandbox(stack)["id"]
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"expires_at": _now() - datetime.timedelta(minutes=1)})
    # the reconciler reads the expired row, then the owner's extend lands before its delete takes the row
    stale = db.sandbox_list(ctx, statuses=["running", "paused", "error"])
    assert [s["id"] for s in stale] == [sid]
    st, r = _extend(stack, sid, 3600)
    assert st == 200, r
    real = db.sandbox_list

    def as_read_before(ctx_, statuses=None, **kw):
        return stale if statuses == ["running", "paused", "error"] else real(ctx_, statuses=statuses, **kw)

    monkeypatch.setattr(conductor_manager.db, "sandbox_list", as_read_before)
    assert stack["conductor"].reconcile(ctx)["expired"] == 0
    monkeypatch.setattr(conductor_manager.db, "sandbox_list", real)
    assert db.sandbox_get(ctx, sid)["status"] == "running"


def test_an_expired_sandbox_nobody_extended_is_still_deleted(stack):
    sid = _sandbox(stack)["id"]
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"expires_at": _now() - datetime.timedelta(minutes=1)})
    assert stack["conductor"].reconcile(ctx)["expired"] == 1
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted"

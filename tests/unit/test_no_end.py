"""Sandboxes with no end (decision D20, 1 Dec 2026): with [api] max_lifetime_days = 0 a
create may ask for no end (timeout_s 0), its row's expires_at is null, GET shows it so, the conductor's reconcile never
ends it, and an extend of it changes nothing; an extend with timeout_s 0 takes a sandbox's end away. With a cap (365
days by default) timeout_s 0 answers 400, as it always did."""

import datetime

from sandredu import conf
from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

YEAR_S = 365 * 86400


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _template(stack, warm: bool = True) -> None:
    st, body = call(stack["app"], "POST", "/v1/templates",
                    {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]), "vcpus": 1,
                     "memory_mb": 512, "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    if warm:
        stack["conductor"].plan_warm()
        wait_warm(2)


def _no_cap():
    CONF.set_override("max_lifetime_days", 0, group="api")
    assert api_app.max_lifetime_s() is None


def _create(stack, **body):
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", **body})
    assert st == 201, r
    return r["sandbox"]


def _extend(stack, sid, timeout_s):
    return call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "extend", "timeout_s": timeout_s})


def test_the_option_allows_no_cap_and_no_more_than_the_column_holds():
    opt = next(o for o in conf.api_opts if o.name == "max_lifetime_days")
    assert (opt.default, opt.type.min) == (365, 0)
    assert opt.type.max * 86400 < 2 ** 31            # timeout_s is a 32-bit INT column
    assert api_app.TIMEOUT_S_MAX == 2 ** 31 - 1 == db.TIMEOUT_S_MAX


def test_no_end_on_the_warm_path(stack):
    _template(stack)
    _no_cap()
    sb = _create(stack, timeout_s=0)
    assert sb["timings"]["path"] == "warm", sb
    assert sb["expires_at"] is None and sb["timeout_s"] == 0, sb
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sb['id']}")
    assert st == 200 and got["sandbox"]["expires_at"] is None and got["sandbox"]["timeout_s"] == 0, got
    row = db.sandbox_get(context.get_admin_context(), sb["id"])
    assert row["expires_at"] is None and row["timeout_s"] == 0


def test_no_end_on_the_cold_path(stack):
    _template(stack, warm=False)                       # no warm VM: the conductor builds it and writes its row
    _no_cap()
    sb = _create(stack, timeout_s=0)
    assert sb["timings"]["path"] == "cold", sb
    assert sb["expires_at"] is None and sb["timeout_s"] == 0, sb


def test_a_conductor_from_before_that_gave_it_an_end_has_it_taken_away(stack, monkeypatch):
    """A conductor older than D20 read timeout_s 0 as the default (3600 s): the API takes that end away before it
    answers, so a caller who asked for no end never gets a sandbox that ends."""
    _template(stack, warm=False)
    _no_cap()
    real = stack["conductor"].create_sandbox

    def as_before(ctx, request, **kw):
        return real(ctx, {**request, "timeout_s": request["timeout_s"] or CONF.conductor.default_timeout_s}, **kw)

    monkeypatch.setattr(stack["conductor"], "create_sandbox", as_before)
    sb = _create(stack, timeout_s=0)
    assert sb["expires_at"] is None and sb["timeout_s"] == 0, sb
    assert db.sandbox_get(context.get_admin_context(), sb["id"])["expires_at"] is None


def test_with_a_cap_no_end_is_refused_before_anything_is_claimed(stack):
    _template(stack)
    assert api_app.max_lifetime_s() == YEAR_S           # the default cap
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": 0})
    assert st == 400 and "timeout_s must be between 1 and 31536000" in r["errors"][0]["detail"], r
    ctx = context.get_admin_context()
    assert len(db.sandbox_list(ctx, statuses=["warm"], include_warm=True)) == 2      # both warm VMs still there


def test_without_a_cap_any_lifetime_up_to_the_column_and_the_default_is_not_cut(stack):
    _template(stack)
    _no_cap()
    sb = _create(stack, timeout_s=10 * YEAR_S)
    assert sb["timeout_s"] == 10 * YEAR_S, sb
    for bad in (-1, api_app.TIMEOUT_S_MAX + 1, "soon", True):
        st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": bad})
        assert st == 400, (bad, r)
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": -1})
    assert "or 0 for no end" in r["errors"][0]["detail"], r
    CONF.set_override("default_timeout_s", 400 * 86400, group="conductor")
    sb = _create(stack)                                 # no timeout_s: the operator's default, uncut
    assert sb["timeout_s"] == 400 * 86400 and sb["expires_at"] is not None, sb


def test_the_reconcile_never_ends_a_sandbox_with_no_end(stack):
    _template(stack)
    _no_cap()
    forever = _create(stack, timeout_s=0)["id"]
    ends = _create(stack, timeout_s=60)["id"]
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, ends, {"expires_at": _now() - datetime.timedelta(minutes=1)})
    for status in ("running", "paused", "suspended", "error"):
        db.sandbox_update(ctx, forever, {"status": status})
        stack["conductor"].reconcile(ctx)
        row = db.sandbox_get(ctx, forever)
        assert row["status"] == status and row["expires_at"] is None, (status, row)
    assert db.sandbox_get(ctx, ends, include_deleted=True)["status"] == "deleted"   # the reconcile did run


def test_an_extend_of_a_sandbox_with_no_end_changes_nothing(stack):
    _template(stack)
    _no_cap()
    sid = _create(stack, timeout_s=0)["id"]
    ctx = context.get_admin_context()
    before = db.sandbox_get(ctx, sid)
    for ask in (60, 3600, 0):
        st, r = _extend(stack, sid, ask)
        assert st == 200, r
        assert r["result"] == {"expires_at": None, "timeout_s": 0, "from": None, "capped": False}, r
        assert r["sandbox"]["expires_at"] is None
    after = db.sandbox_get(ctx, sid)
    assert (after["expires_at"], after["timeout_s"]) == (before["expires_at"], before["timeout_s"]) == (None, 0)
    # a cap set again later shortens it neither: it keeps no end
    CONF.set_override("max_lifetime_days", 30, group="api")
    st, r = _extend(stack, sid, 60)
    assert st == 200 and r["result"]["expires_at"] is None, r


def test_an_extend_with_timeout_0_takes_the_end_away_only_without_a_cap(stack):
    _template(stack)
    sid = _create(stack, timeout_s=60)["id"]
    st, r = _extend(stack, sid, 0)
    assert st == 400 and "31536000" in r["errors"][0]["detail"], r          # with the default cap
    _no_cap()
    st, r = _extend(stack, sid, 0)
    assert st == 200, r
    assert r["result"]["expires_at"] is None and r["result"]["timeout_s"] == 0 and r["result"]["from"], r
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sid}")
    assert got["sandbox"]["expires_at"] is None and got["sandbox"]["timeout_s"] == 0, got
    ctx = context.get_admin_context()
    stack["conductor"].reconcile(ctx)
    assert db.sandbox_get(ctx, sid)["status"] == "running"


def test_without_a_cap_an_extend_is_not_capped_and_fits_the_column(stack):
    _template(stack)
    _no_cap()
    sid = _create(stack, timeout_s=60)["id"]
    ctx = context.get_admin_context()
    began = _now() - datetime.timedelta(days=4000)
    db.sandbox_update(ctx, sid, {"claimed_at": began, "created_at": began})
    st, r = _extend(stack, sid, api_app.TIMEOUT_S_MAX)
    assert st == 200 and r["result"]["capped"] is False, r
    assert r["result"]["timeout_s"] == api_app.TIMEOUT_S_MAX, r     # kept within the column, the end as asked
    ends = datetime.datetime.fromisoformat(str(r["result"]["expires_at"]))
    assert abs((ends - (_now() + datetime.timedelta(seconds=api_app.TIMEOUT_S_MAX))).total_seconds()) < 5


def test_a_fractional_timeout_is_refused_never_read_as_no_end(stack):
    """int() would cut 0.5 to 0, no end (review of 1fdd3a0, finding 9)."""
    _template(stack)
    _no_cap()
    for bad in (0.5, 0.999, 1.5):
        st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": bad})
        assert st == 400 and "whole number" in r["errors"][0]["detail"], (bad, r)
    assert _create(stack, timeout_s=60.0)["timeout_s"] == 60      # a whole float stays as it was

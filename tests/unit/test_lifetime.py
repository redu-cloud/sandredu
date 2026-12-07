"""A sandbox's whole life, counted from its claim or create: [api] max_lifetime_days, 365 days by default (decision
D18; 30 days until 30 Nov 2026). A create may ask for up to that on the warm and on the cold path, one second more
answers 400 before anything is claimed, and the operator's default lifetime is cut to it. The extend's side is in
test_extend.py."""

import datetime

import sqlalchemy

from sandredu import conf
from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.db import models
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

YEAR_S = 365 * 86400


def _ts(s):
    return datetime.datetime.fromisoformat(str(s))


def _template(stack, warm: bool) -> None:
    st, body = call(stack["app"], "POST", "/v1/templates",
                    {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]), "vcpus": 1,
                     "memory_mb": 512, "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    if warm:
        stack["conductor"].plan_warm()
        wait_warm(2)


def _lives(sb, seconds: int) -> bool:
    """Its row ends `seconds` after it began (a few seconds of slack for the create itself)."""
    began = _ts(sb["claimed_at"] or sb["created_at"])
    return sb["timeout_s"] == seconds and abs((_ts(sb["expires_at"]) - began).total_seconds() - seconds) < 5


def test_a_create_may_ask_for_365_days_on_the_warm_path(stack):
    _template(stack, warm=True)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": YEAR_S})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    assert _lives(body["sandbox"], YEAR_S), body["sandbox"]
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{body['sandbox']['id']}")
    assert _lives(got["sandbox"], YEAR_S), got


def test_a_create_may_ask_for_365_days_on_the_cold_path(stack):
    _template(stack, warm=False)                    # no warm VM: the conductor builds it and writes its row
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": YEAR_S})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    assert _lives(body["sandbox"], YEAR_S), body["sandbox"]


def test_a_create_over_365_days_answers_400_before_anything_is_claimed(stack):
    _template(stack, warm=True)
    for bad in (YEAR_S + 1, 400 * 86400, 10 ** 12):
        st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": bad})
        assert st == 400 and "timeout_s must be between 1 and 31536000" in r["errors"][0]["detail"], (bad, r)
    ctx = context.get_admin_context()
    assert len(db.sandbox_list(ctx, statuses=["warm"], include_warm=True)) == 2      # both warm VMs still there
    st, lst = call(stack["app"], "GET", "/v1/sandboxes")
    assert lst["sandboxes"] == [], lst


def test_a_lower_cap_holds_for_creates(stack):
    """An operator who keeps sandboxes short, as they were until 30 Nov 2026: [api] max_lifetime_days = 30."""
    _template(stack, warm=True)
    CONF.set_override("max_lifetime_days", 30, group="api")
    assert api_app.max_lifetime_s() == 30 * 86400
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": 30 * 86400 + 1})
    assert st == 400 and "timeout_s must be between 1 and 2592000" in r["errors"][0]["detail"], r
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "timeout_s": 30 * 86400})
    assert st == 201 and _lives(body["sandbox"], 30 * 86400), body


def test_the_default_lifetime_is_cut_to_the_cap(stack):
    """A create without timeout_s gets [conductor] default_timeout_s, never more than the cap, on either path."""
    _template(stack, warm=True)

    def made(extra, seconds, path):
        st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", **extra})
        assert st == 201 and body["sandbox"]["timings"]["path"] == path, body
        assert _lives(body["sandbox"], seconds), body["sandbox"]
        st, _ = call(stack["app"], "DELETE", f"/v1/sandboxes/{body['sandbox']['id']}")
        assert st == 204

    CONF.set_override("default_timeout_s", 400 * 86400, group="conductor")
    made({}, YEAR_S, "warm")
    made({"vcpus": 2}, YEAR_S, "cold")                                  # no warm VM of 2 vCPUs: the cold path
    CONF.set_override("max_lifetime_days", 30, group="api")
    made({}, 30 * 86400, "warm")
    made({"vcpus": 2}, 30 * 86400, "cold")
    CONF.clear_override("default_timeout_s", group="conductor")         # 3600, under the cap: kept as it is
    made({"vcpus": 2}, 3600, "cold")


def test_the_longest_lifetime_fits_the_column():
    """What bounds the option: timeout_s is a plain Integer column, a 32-bit signed INT on MariaDB and MySQL. 0 is no
    cap (decision D20, test_no_end.py). The secrets CA no longer bounds it: it is renewed before it expires
    (test_secrets_ca.py)."""
    opt = next(o for o in conf.api_opts if o.name == "max_lifetime_days")
    assert (opt.default, opt.type.min, opt.type.max) == (365, 0, 24855)
    assert type(models.Sandbox.__table__.c.timeout_s.type) is sqlalchemy.Integer
    assert opt.type.max * 86400 < 2 ** 31

"""An existing template made elastic in place (docs/elastic.md, "Making an existing template elastic"; production's
ubuntu-node): `sandredu-manage template set-elastic` keeps its id (its sandboxes' forks and creates from their
snapshots need it active), checks the range as a template's create does and refuses sizes in use that the range would
refuse; the conductor then replaces the template's warm VMs built for the range before, one by one, never emptying the
pool; and a template's view shows its range."""

import types

import pytest

from sandredu import engines as engines_mod
from sandredu.cmd import manage
from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

EL = {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2048}
ADMIN = context.get_admin_context


def _template(stack, name="node", extra=None):
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": name, "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "vcpus": 1,
                                                            "memory_mb": 512, "visibility": "public",
                                                            **({"extra": extra} if extra else {})},
                    roles="admin,member,reader")
    assert st == 201, body
    return body["template"]


def _warm(tid):
    return [s for s in db.sandbox_list(ADMIN(), statuses=["warm", "building"], include_warm=True)
            if s["template_id"] == tid and s["project_id"] is None]


def _settle(stack):
    stack["agent"].drain()                      # the warm fills the plan cast


def test_a_templates_view_shows_its_range(stack):
    _template(stack, "e", {"elastic": EL})
    _template(stack, "plain")
    assert call(stack["app"], "GET", "/v1/templates/e")[1]["template"]["elastic"] == EL
    assert call(stack["app"], "GET", "/v1/templates/plain")[1]["template"]["elastic"] is None
    listed = {t["name"]: t["elastic"] for t in call(stack["app"], "GET", "/v1/templates")[1]["templates"]}
    assert listed == {"e": EL, "plain": None}


def test_set_elastic_keeps_the_template_and_checks_the_range_as_a_create_does(stack, monkeypatch):
    t = _template(stack)
    out = manage.template_set_elastic(ADMIN(), "node", dict(EL))
    assert out["id"] == t["id"] and out["elastic"] == EL and out["outside"] == []
    row = db.template_get(ADMIN(), t["id"])
    assert row["extra"]["elastic"] == EL and row["status"] == "active" and row["name"] == "node"
    assert call(stack["app"], "GET", f"/v1/templates/{t['id']}")[1]["template"]["elastic"] == EL
    for bad in ({**EL, "min_memory_mb": 1024},                   # the template's own size inside it
                {**EL, "max_memory_mb": 2047},                   # whole 2 MiB blocks
                {"max_vcpus": 4},                                # all three
                {**EL, "max_vcpus": 65}):
        with pytest.raises(exception.Invalid):
            manage.template_set_elastic(ADMIN(), "node", bad)
    assert db.template_get(ADMIN(), t["id"])["extra"]["elastic"] == EL      # unchanged by the refusals
    # redu's limits (21 Nov): a top more than 4 times the floor is a template's limit now, each sandbox's range
    # keeping the 4x rule (docs/elastic.md)
    top = {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 8192}
    assert manage.template_set_elastic(ADMIN(), "node", dict(top))["elastic"] == top
    assert call(stack["app"], "GET", f"/v1/templates/{t['id']}")[1]["template"]["elastic"] == top
    monkeypatch.setattr(engines_mod, "can_resize", lambda name: False)
    with pytest.raises(exception.Invalid, match="cannot resize"):
        manage.template_set_elastic(ADMIN(), "node", {**EL, "max_vcpus": 2})
    out = manage.template_set_elastic(ADMIN(), "node", None)              # --off works on any engine
    assert out["elastic"] is None and "elastic" not in (db.template_get(ADMIN(), t["id"])["extra"] or {})


def test_sizes_in_use_outside_the_new_range_refuse_it_unless_forced(stack):
    t = _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "vcpus": 5, "memory_mb": 512})
    assert st == 201, body
    stack["app"].drain()
    big = body["sandbox"]["id"]
    with pytest.raises(exception.Conflict, match=big):
        manage.template_set_elastic(ADMIN(), "node", dict(EL))
    assert "elastic" not in (db.template_get(ADMIN(), t["id"])["extra"] or {})
    out = manage.template_set_elastic(ADMIN(), "node", dict(EL), force=True)
    assert out["elastic"] == EL and len(out["outside"]) == 1 and big in out["outside"][0]
    # a range that holds every size in use needs no force
    manage.template_set_elastic(ADMIN(), "node", {**EL, "max_vcpus": 5})
    # a create at 4096 MiB is over the template's top (2048) now
    # (API workers see the change once their template cache, [api] template_cache_s, has let it go)
    stack["app"]._tpl_cache.clear()
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "vcpus": 1, "memory_mb": 4096})
    assert st == 400 and "do not fit its range" in body["errors"][0]["detail"], body


def test_the_cli_takes_a_range_or_off_never_both():
    def ns(**kw):
        return types.SimpleNamespace(**{"max_vcpus": None, "min_memory_mb": None, "max_memory_mb": None,
                                        "off": False, **kw})

    for bad in (ns(), ns(off=True, max_vcpus=2)):
        with pytest.raises(ValueError, match="or --off"):
            manage.elastic_given(bad)
    assert manage.elastic_given(ns(off=True)) is None
    assert manage.elastic_given(ns(max_vcpus=4, min_memory_mb=512, max_memory_mb=2048)) == EL


def test_warm_vms_built_before_a_range_change_are_replaced_one_by_one(stack):
    t = _template(stack)
    conductor = stack["conductor"]
    conductor.plan_warm()
    _settle(stack)
    before = wait_warm(2)
    assert all((s.get("decision") or {}).get("elastic") is None for s in before)
    manage.template_set_elastic(ADMIN(), "node", dict(EL))
    r = conductor.plan_warm()
    # the replacements are built beside the old ones, which stay until they are ready: the pool never empties
    assert r["created"] == 2 and r["trimmed"] == 0
    assert {s["id"] for s in before} <= {s["id"] for s in _warm(t["id"])}
    _settle(stack)
    r = conductor.plan_warm()
    assert r["trimmed"] == 2 and r["created"] == 0
    _settle(stack)
    left = _warm(t["id"])
    assert len(left) == 2 and not {s["id"] for s in before} & {s["id"] for s in left}
    assert all(s["decision"]["elastic"] == EL for s in left)
    assert conductor.plan_warm() == {"created": 0, "trimmed": 0}            # settled: nothing more to replace
    # a sandbox from the new pool is elastic: it resizes
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and body["sandbox"]["id"] in {s["id"] for s in left}, body
    stack["app"].drain()
    st, out = call(stack["app"], "POST", f"/v1/sandboxes/{body['sandbox']['id']}/action",
                   {"action": "resize", "vcpus": 2, "memory_mb": 1024})
    assert st == 200, out


def test_a_full_host_replaces_one_stale_warm_vm_each_plan(stack, monkeypatch):
    t = _template(stack)
    conductor = stack["conductor"]
    conductor.plan_warm()
    _settle(stack)
    wait_warm(2)
    manage.template_set_elastic(ADMIN(), "node", dict(EL))

    def full(*a, **kw):
        raise exception.NoValidHost(reason="no room")

    monkeypatch.setattr(conductor, "_allocate", full)
    r = conductor.plan_warm()
    assert r == {"created": 0, "trimmed": 1}          # one goes, so that its replacement fits next time
    _settle(stack)
    assert len([s for s in _warm(t["id"]) if s["status"] == "warm"]) == 1


def test_warm_vms_of_a_template_whose_range_did_not_change_are_kept(stack):
    CONF.set_override("warm_per_template", 2, group="seam")
    t = _template(stack, "e", {"elastic": EL})
    conductor = stack["conductor"]
    conductor.plan_warm()
    _settle(stack)
    wait_warm(2)
    assert all(s["decision"]["elastic"] == EL for s in _warm(t["id"]))
    assert conductor.plan_warm() == {"created": 0, "trimmed": 0}


def test_a_warm_vm_claimed_before_its_replacement_keeps_the_range_it_was_built_with(stack):
    """A create that claims a warm VM built for the template's range before set-elastic changed it (not replaced
    yet) gets the range that VM has, from the claim's answer: the sandbox's view and resizes follow its VM."""
    CONF.set_override("warm_per_template", 1, group="seam")
    t = _template(stack, "e", {"elastic": EL})
    stack["conductor"].plan_warm()
    _settle(stack)
    assert [s["decision"]["elastic"] for s in wait_warm(1) if s["template_id"] == t["id"]] == [EL]
    manage.template_set_elastic(ADMIN(), "e", {**EL, "max_memory_mb": 1024})
    stack["app"]._tpl_cache.clear()
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "e"})
    assert st == 201 and body["sandbox"]["resize"]["max_memory_mb"] == 2048, body
    stack["app"].drain()
    sid = body["sandbox"]["id"]
    assert db.sandbox_get(ADMIN(), sid)["decision"]["elastic"] == EL
    st, out = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resize", "memory_mb": 2048})
    assert st == 200, out

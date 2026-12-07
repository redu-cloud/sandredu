"""The warm planner never deletes a sandbox a customer claimed (release review of 21 Nov 2026, found by the rollout
script's reviewer). Each warm-pool removal (a pool that shrinks, a disabled host, a template changed so its warm VMs
are no longer wanted, the replacement of warm VMs built for another elastic range) lists the warm VMs and deletes them
later; the delete took the row in `claiming` or `running` too, so a claim that landed in between lost the customer's
sandbox. A warm-pool delete now takes a row only while it is still `warm` (the same compare-and-set the claim makes):
a claim that won the race is left as it is."""

import datetime

import pytest

from sandredu.cmd import manage
from sandredu.common import context
from sandredu.conductor import manager as cmgr
from sandredu.db import api as db
from tests.unit.test_api_flow import stack, wait_warm  # noqa: F401  (stack is a fixture)
from tests.unit.test_elastic_set import EL, _settle, _template

ADMIN = context.get_admin_context


def _claim_after_the_list(monkeypatch, wanted):
    """The first list the planner makes with `wanted` statuses returns the warm VMs as they were, and a customer's
    claim lands on each of them right after it (warm to claiming, as db.sandbox_claim_warm writes it)."""
    real, claimed = db.sandbox_list, []

    def sandbox_list(ctx, *a, **kw):
        rows = real(ctx, *a, **kw)
        if not claimed and kw.get("statuses") == wanted:
            for s in rows:
                if s["status"] == "warm" and s["project_id"] is None:
                    db.sandbox_update(ADMIN(), s["id"], {"status": "claiming", "project_id": "customer",
                                                         "user_id": "someone", "claimed_at": datetime.datetime.utcnow()},
                                      expected_status=["warm"])
                    claimed.append(s["id"])
        return rows

    monkeypatch.setattr(cmgr.db, "sandbox_list", sandbox_list)
    return claimed


def _shrink(stack, t):
    db.template_update(ADMIN(), t["id"], {"extra": {"warm": 1}})          # a pool of 2 that should be 1


def _disable(stack, t):
    db.host_update(ADMIN(), "node1", {"disabled": True})


def _template_change(stack, t):
    db.template_update(ADMIN(), t["id"], {"extra": {"warm": 0}})          # its warm VMs are no longer wanted


def _replace(stack, t):
    manage.template_set_elastic(ADMIN(), t["name"], dict(EL))
    assert stack["conductor"].plan_warm()["created"] == 2                 # their replacements, built beside them
    _settle(stack)


@pytest.mark.parametrize("change,listed", [(_shrink, ["warm"]), (_disable, ["warm"]), (_template_change, ["warm"]),
                                           (_replace, ["warm", "building"])],
                         ids=["shrink", "disable", "template_change", "replace"])
def test_a_claim_between_the_warm_plans_list_and_its_delete_is_never_deleted(stack, monkeypatch, change, listed):
    t = _template(stack)
    stack["conductor"].plan_warm()
    _settle(stack)
    wait_warm(2)
    change(stack, t)
    claimed = _claim_after_the_list(monkeypatch, listed)
    stack["conductor"].plan_warm()
    _settle(stack)
    assert claimed, "the planner never listed the warm VMs it removes"
    for sid in claimed:
        row = db.sandbox_get(ADMIN(), sid, include_deleted=True)
        assert row["status"] == "claiming" and row["project_id"] == "customer", (sid, row["status"])
        assert sid in stack["agent"].shims.clients, f"{sid}: its VM was destroyed"

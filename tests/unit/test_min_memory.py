"""[seam] min_memory_mb, the cloud's smallest sandbox (23 Nov 2026: 1 GiB): creates get at least it, and warm VMs
are built at it for templates whose own size is smaller, so creates that ask for it are warm hits."""

import time

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.seam import base as seam_base
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)
from tests.unit.test_suspend import _template


def _create(stack, body):
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", **body})
    assert st == 201, r
    stack["app"].drain()
    return r["sandbox"]["memory_mb"], (r["sandbox"].get("timings") or {}).get("path")


def _warm_sizes():
    return {k[3]: n for k, n in db.warm_counts(context.get_admin_context(), statuses=("warm",)).items()}


def _until(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_off_a_create_above_the_templates_size_goes_cold(stack):
    _template(stack)                                              # "node": 512 MiB
    assert _create(stack, {"memory_mb": 1024}) == (1024, "cold")


def test_on_creates_get_the_smallest_sandbox_from_warm_vms_built_at_it(stack):
    CONF.set_override("min_memory_mb", 1024, group="seam")
    _template(stack)
    assert _warm_sizes() == {1024: 2}
    assert _create(stack, {"memory_mb": 1024}) == (1024, "warm")
    assert _create(stack, {"memory_mb": 512}) == (1024, "warm")  # raised, never less
    rows = db.sandbox_list(context.get_admin_context(), statuses=["running"])
    assert any("raised to the smallest sandbox" in (r.get("decision") or {}).get("size", {}).get("reason", "")
               for r in rows)


def test_turning_it_on_replaces_the_warm_vms(stack):
    _template(stack)
    assert _warm_sizes() == {512: 2}
    CONF.set_override("min_memory_mb", 1024, group="seam")
    stack["conductor"].plan_warm()
    assert _until(lambda: _warm_sizes() == {1024: 2}), _warm_sizes()
    assert _create(stack, {}) == (1024, "warm")


def test_targets_and_sizes_below_it_are_raised():
    CONF.set_override("min_memory_mb", 1024, group="seam")
    t = [seam_base.WarmTarget("h", "t", 1, 512, 1), seam_base.WarmTarget("h", "t", 1, 1024, 2),
         seam_base.WarmTarget("h", "t", 1, 2048, 1)]
    out = sorted((x.memory_mb, x.count) for x in seam_base.targets_at_least(t))
    assert out == [(1024, 3), (2048, 1)]
    s = seam_base.at_least(seam_base.SizeDecision(1, 512, 4, "fake", "requested"))
    assert s.memory_mb == 1024 and "raised" in s.reason
    assert seam_base.at_least(seam_base.SizeDecision(1, 2048, 4, "fake")).memory_mb == 2048
    assert seam_base.effective_template({"memory_mb": 512})["memory_mb"] == 1024
    CONF.set_override("min_memory_mb", 0, group="seam")
    assert seam_base.effective_template({"memory_mb": 512})["memory_mb"] == 512

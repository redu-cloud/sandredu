"""Proposal P21, opt-in: the default seam sizes warm sets from demand ([seam] warm_max_per_template), counted by the
conductor from the database (every conductor's creates, only those a warm VM could have served)."""

import datetime

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.seam import base
from sandredu.seam.default import DefaultSeam

FC = {"id": "t1", "engine": "firecracker", "vcpus": 1, "memory_mb": 512, "status": "active"}
H1 = {"name": "h1", "engines": ["firecracker"]}
H2 = {"name": "h2", "engines": ["firecracker"]}


@pytest.fixture
def demand():
    CONF.set_override("warm_max_per_template", 8, group="seam")
    yield
    CONF.clear_override("warm_max_per_template", group="seam")


def _view(hosts, claims=0, misses=0, templates=(FC,), warm=None, ready=None):
    return base.CloudView(hosts=hosts, templates=list(templates), warm=warm or {},
                          recent_claims={"t1": claims} if claims else {},
                          recent_misses={"t1": misses} if misses else {}, ready=ready)


def _targets(hosts, **kw):
    return {(t.host, t.template_id): t.count for t in DefaultSeam().warm_targets(_view(hosts, **kw))}


def _sized(hosts, claims=0, misses=0, cap=8, fixed=2, template=FC):
    """What the demand asks of each host (one host: its count), before the dead band and the growth step."""
    shares = DefaultSeam._from_demand(_view(hosts, claims, misses), template, hosts, fixed, cap)[0]
    if len(hosts) == 1:
        return shares.get(hosts[0]["name"], fixed)
    return shares


def test_off_by_default_whatever_the_demand():
    assert CONF.seam.warm_max_per_template == 0
    assert _targets([H1], claims=500, misses=100) == {("h1", "t1"): 2}


def test_the_operator_guides_table():
    # docs/admin/operator-guide.md, "How many warm VMs": warm VMs for at most 5 % cold at loads 0.5, 1, 5 and 10; with
    # a 300 s window and 2 s of refill, a load of 1 is 150 creates
    assert _sized([H1], claims=75, cap=20) == 3
    assert _sized([H1], claims=100, misses=50, cap=20) == 4
    assert _sized([H1], claims=750, cap=20) == 9
    assert _sized([H1], claims=1500, cap=20) == 15


def test_hosts_pool_their_warm_vms():
    # a claim takes a warm VM on any host: a load of 2 over two hosts needs 5 warm VMs in all (5 % cold), shared 3
    # and 2, not the 4 each that two separate loads of 1 would ask (review of P21)
    assert _sized([H1, H2], claims=300) == {"h1": 3, "h2": 2}


def test_a_trickle_puts_one_warm_vm_on_one_host_not_on_each():
    # one create for a --warm 0 template: the pooled need is 1, and rounding up on each host gave one to each of ten
    # (second look at the review of P21)
    hosts = [{"name": f"h{i:02d}", "engines": ["firecracker"]} for i in range(10)]
    shares = _sized(hosts, claims=1, fixed=0, template=dict(FC, extra={"warm": 0}))
    assert sum(shares.values()) == 1 and shares["h00"] == 1


def test_hosts_that_are_down_take_no_share():
    old = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(hours=1)
    down = dict(H2, last_seen=old)
    assert _sized([H1, down], claims=300) == {"h1": 5}


def test_no_demand_asks_for_nothing_beyond_the_fixed_count(demand):
    # Erlang's B(0, 0) is 1: a template set to --warm 0 that nothing creates got a warm VM per host
    none = dict(FC, extra={"warm": 0})
    assert _targets([H1], templates=(none,)) == {("h1", "t1"): 0}
    assert _targets([H1]) == {("h1", "t1"): 2}


def test_growth_is_at_most_two_more_a_pass(demand):
    assert _targets([H1], claims=750, warm={("h1", "t1", 1, 512): 2}) == {("h1", "t1"): 4}
    assert _targets([H1], claims=750, warm={("h1", "t1", 1, 512): 7}) == {("h1", "t1"): 8}     # cap 8


def test_growth_counts_from_the_ready_vms_not_the_builds_in_flight(demand):
    # `warm` counts VMs being built too: passes 0.5 s apart went 4, 6, 8 with six builds at once (second look)
    key = ("h1", "t1", 1, 512)
    assert _targets([H1], claims=750, warm={key: 6}, ready={key: 2}) == {("h1", "t1"): 6}   # no new build
    assert _targets([H1], claims=750, warm={key: 6}, ready={key: 5}) == {("h1", "t1"): 7}
    assert _targets([H1], claims=750, warm={key: 2}, ready={}) == {("h1", "t1"): 2}         # two building, none ready


def test_a_dead_band_of_one_before_trimming(demand):
    # demand for 3 a host: one more than that stays, two more go
    assert _targets([H1], claims=75, warm={("h1", "t1", 1, 512): 4}) == {("h1", "t1"): 4}
    assert _targets([H1], claims=75, warm={("h1", "t1", 1, 512): 5}) == {("h1", "t1"): 3}


def test_when_demand_stops_the_extra_vms_go(demand):
    assert _targets([H1], warm={("h1", "t1", 1, 512): 3}) == {("h1", "t1"): 2}


def test_capped_and_never_below_the_fixed_count():
    assert _sized([H1], claims=6000, cap=5) == 5
    own = dict(FC, extra={"warm": 6})
    assert _sized([H1], claims=75, fixed=6, template=own) == 6          # the load asks for 3


def test_erlang_b_matches_the_guides_cold_shares():
    from sandredu.seam.default import erlang_b, warm_for

    # 2.25 (the 2025.1 soak): 43.8 / 12.2 / 1.9 / 0.2 % cold with 2 / 4 / 6 / 8 warm VMs
    assert [round(erlang_b(n, 2.25) * 100, 1) for n in (2, 4, 6, 8)] == [43.8, 12.2, 1.9, 0.2]
    assert warm_for(0.0, 0.05, 8) == 0


def _row(ctx, sid, tpl, claimed_ago_s, path, vcpus=1, memory_mb=512, network_id=None):
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    db.sandbox_create(ctx, {"id": sid, "project_id": "p1", "user_id": "u1", "template_id": tpl, "engine": "firecracker",
                            "host": "h1", "vcpus": vcpus, "memory_mb": memory_mb, "disk_gb": 4, "status": "deleted",
                            "network_id": network_id, "decision": {"path": path},
                            "claimed_at": now - datetime.timedelta(seconds=claimed_ago_s)})


def test_the_conductor_counts_recent_creates_a_warm_vm_could_have_served():
    # from the database: every conductor's creates (each counted only its own, and only the lease holder plans), and
    # only the template's size on the default network (others always go cold; counted, they grew the sets)
    from sandredu.conductor.manager import ConductorManager

    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "py", "project_id": "p1", "engine": "firecracker", "local_path": "/x",
                                 "vcpus": 1, "memory_mb": 512, "disk_gb": 4, "status": "active"})
    CONF.set_override("sandbox_network_id", "net-1", group="neutron")
    try:
        _row(ctx, "a", t["id"], 10, "warm", network_id="net-1")
        _row(ctx, "b", t["id"], 20, "warm", network_id="net-1")
        _row(ctx, "c", t["id"], 30, "cold", network_id="net-1")
        _row(ctx, "d", t["id"], 30, "cold", vcpus=2, network_id="net-1")       # another size
        _row(ctx, "e", t["id"], 30, "cold", network_id="tenant-net")            # another network
        _row(ctx, "f", t["id"], 600, "warm", network_id="net-1")               # before the window
        claims, misses = ConductorManager.recent_creates(None, ctx, [t])
        assert claims == {t["id"]: 2} and misses == {t["id"]: 1}
    finally:
        CONF.clear_override("sandbox_network_id", group="neutron")


def test_warm_planning_reads_the_database_only_when_asked(monkeypatch):
    from sandredu.conductor.manager import ConductorManager

    calls = []
    monkeypatch.setattr(ConductorManager, "recent_creates",
                        lambda self, ctx, templates: calls.append(1) or ({}, {}))
    c = ConductorManager.__new__(ConductorManager)
    monkeypatch.setattr(c, "view", lambda ctx: base.CloudView(hosts=[], templates=[], warm={}), raising=False)
    monkeypatch.setattr(c, "service_ids", lambda: ("svc", "user"), raising=False)
    c.seam = DefaultSeam()
    c._warm_backoff, c._warm_backoff_lock = {}, __import__("threading").Lock()
    c._net_backoff = {}
    c.plan_warm(context.get_admin_context())
    assert calls == []
    CONF.set_override("warm_max_per_template", 8, group="seam")
    try:
        c.plan_warm(context.get_admin_context())
        assert calls == [1]
    finally:
        CONF.clear_override("warm_max_per_template", group="seam")

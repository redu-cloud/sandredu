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


def _says(name, threads, busy, **kw):
    return {"name": name, "engines": ["firecracker"], "capacity": {"sandboxes_cpu_max": "max 100000", "cpu": {
        "threads": threads, "busy": busy, "sandboxes": 0.0, "waiting": 0.0}}, **kw}


def _more(hosts, load=(), warm=(), no_room=(), claims=1, vcpus=2):
    """The hosts that get one warm VM more than the others for this demand (one create asks for one in all, 300 for five)."""
    t = dict(FC, extra={"warm": 0}, vcpus=vcpus)
    v = _view(hosts, claims, warm={(h, "t1", vcpus, 512): n for h, n in dict(warm).items()})
    v.load = None if load is None else dict(load)
    v.no_room = frozenset((h, "t1", vcpus, 512) for h in no_room)
    shares = DefaultSeam._from_demand(v, t, hosts, 0, 8)[0]
    return sorted(h for h, n in shares.items() if n > min(shares.values()))


def test_the_warm_vm_of_a_small_demand_is_made_where_the_cpu_is():
    # a create takes the warm VM there is, so its host gets the sandbox: always the first by name, whatever ran there
    a, b, c = _says("a", 8, 0.5), _says("b", 12, 0.1), _says("c", 12, 3.0)
    assert _more([a, b, c]) == ["b"]
    assert _more([a, b, c], load={"b": (2, 2)}) == ["a"]             # the one it just gave a sandbox
    assert _more([a, b, c], load={"b": (2, 2), "a": (2, 2)}) == ["b"]
    assert _more([a, b, c], load=None) == ["a"]                      # one host does not say: by name
    assert _more([a, b, {"name": "c", "engines": ["firecracker"]}], load={}) == ["a"]
    assert _more([_says("a", 12, 11.9), _says("b", 12, 10.9)]) == ["b"]      # both lack the CPU, this one less
    held = _says("a", 12, 2.0)                                       # nothing to do, but its sandboxes may have no more
    held["capacity"].update(sandboxes_cpu_max="200000 100000", cpu={**held["capacity"]["cpu"], "sandboxes": 2.0})
    assert _more([held, _says("b", 12, 7.0)], load={"a": (2, 0)}) == ["b"]
    # five in all on three hosts: two of them get two
    assert _more([a, b, c], claims=300) == ["a", "b"]
    # it stays where it is while a core each is left there, and not longer
    assert _more([a, b, c], warm={"c": 1}) == ["c"] and _more([a, b, c], load={"c": (2, 2)}, warm={"c": 1}) == ["b"]
    # where one found no room a moment ago it is not tried first again
    assert _more([a, b, c], no_room=["b"]) == ["a"] and _more([a, b, c], load=None, no_room=["a"]) == ["b"]
    assert _more([a, b, c], no_room=["a", "b", "c"]) == ["b"]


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


def _row(ctx, sid, tpl, claimed_ago_s, path, vcpus=1, memory_mb=512, network_id=None, **decision):
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    db.sandbox_create(ctx, {"id": sid, "project_id": "p1", "user_id": "u1", "template_id": tpl, "engine": "firecracker",
                            "host": "h1", "vcpus": vcpus, "memory_mb": memory_mb, "disk_gb": 4, "status": "deleted",
                            "network_id": network_id, "decision": {"path": path, **decision},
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
        # no warm VM can serve these: a burst from a snapshot had the hosts build warm VMs for nobody meanwhile
        _row(ctx, "g", t["id"], 30, "cold", network_id="net-1", snapshot_id="s1")
        _row(ctx, "h", t["id"], 30, "cold", network_id="net-1", volumes=[{"volume_id": "v1"}])
        claims, misses = ConductorManager.recent_creates(None, ctx, [t])
        assert claims == {t["id"]: 2} and misses == {t["id"]: 1}
    finally:
        CONF.clear_override("sandbox_network_id", group="neutron")


def test_warm_planning_reads_the_database_only_when_asked(monkeypatch):
    from sandredu.conductor.manager import ConductorManager

    calls, counted = [], []
    monkeypatch.setattr(ConductorManager, "recent_creates",
                        lambda self, ctx, templates: calls.append(1) or ({}, {}))
    monkeypatch.setattr(db, "host_vcpus", lambda *a, **kw: counted.append(1) or {})
    c = ConductorManager.__new__(ConductorManager)
    monkeypatch.setattr(c, "view", lambda ctx: base.CloudView(hosts=[], templates=[], warm={}), raising=False)
    monkeypatch.setattr(c, "service_ids", lambda: ("svc", "user"), raising=False)
    c.seam = DefaultSeam()
    c._warm_backoff, c._warm_backoff_lock = {}, __import__("threading").Lock()
    c._net_backoff, c._no_room = {}, {}
    c.plan_warm(context.get_admin_context())
    assert calls == [] and counted == []                             # fixed sets: nothing to choose
    CONF.set_override("warm_max_per_template", 8, group="seam")
    c.plan_warm(context.get_admin_context())
    assert calls == [1] and counted == [1]
    CONF.set_override("place_by_cpu", False, group="seam")
    c.plan_warm(context.get_admin_context())
    assert calls == [1, 1] and counted == [1]
    CONF.clear_override("place_by_cpu", group="seam")
    CONF.clear_override("warm_max_per_template", group="seam")
    CONF.set_override("warm_on_networks", True, group="seam")        # those sets go by the hosts' CPU too
    c.plan_warm(context.get_admin_context())
    assert calls == [1, 1] and counted == [1, 1]


def test_the_plan_counts_what_was_started_a_moment_ago_and_remembers_where_no_room_was(monkeypatch):
    # what the hosts say is an average of the last minute: the sandboxes made since are counted from the database
    from sandredu.common import exception
    from sandredu.conductor.manager import ConductorManager

    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "py", "project_id": "p1", "engine": "firecracker", "local_path": "/x", "vcpus": 1,
                                 "memory_mb": 512, "disk_gb": 4, "status": "active", "extra": {"warm": 0}})
    c = ConductorManager.__new__(ConductorManager)
    c.seam, c._warm_backoff, c._net_backoff, c._no_room = DefaultSeam(), {}, {}, {}
    c._unplaceable_logged, c._warm_backoff_lock = {}, __import__("threading").Lock()
    monkeypatch.setattr(c, "service_ids", lambda: ("svc", "user"), raising=False)
    monkeypatch.setattr(c, "agent", __import__("types").SimpleNamespace(fill_warm=lambda *a: None), raising=False)
    for name, busy in (("h1", 0.0), ("h2", 1.0), ("h3", 2.0)):
        db.host_upsert(ctx, name, _says(name, 12, busy))
    full, asked = set(), []

    def allocate(ctx, sid, size, req, view, *a, **kw):
        host = view.hosts[0]["name"]
        asked.append(host)
        if host in full:
            raise exception.NoValidHost(reason="full")
        return host, {}
    monkeypatch.setattr(c, "_allocate", allocate, raising=False)

    def plan():
        asked.clear()
        c.plan_warm(ctx)
        return asked[:]
    CONF.set_override("warm_max_per_template", 4, group="seam")
    _row(ctx, "a", t["id"], 1, "cold")
    assert plan() == ["h1"] and plan() == []                         # there it is
    def the_warm_one(**kw):
        db.sandbox_update(ctx, next(s["id"] for s in db.sandbox_list(ctx, statuses=["building"], include_warm=True)), kw)
    the_warm_one(status="running", project_id="p1", vcpus=4, claimed_at=db._now())
    assert plan() == ["h2"]                                          # taken, and at work on h1
    the_warm_one(status="deleted")
    full.add("h2")
    assert plan() == ["h2"] and plan() == ["h3"]                     # no room there: the next plan tries another
    full.clear()
    c._no_room.clear()
    the_warm_one(status="deleted")
    db.host_upsert(ctx, "h9", {"engines": ["firecracker"], "capacity": {}})
    assert plan() == ["h1"]                                          # one of them does not say what its CPUs do: by name
    the_warm_one(status="deleted")
    db.host_update(ctx, "h9", {"disabled": True})
    assert plan() == ["h2"]                                          # and one that takes none is not asked
    CONF.set_override("place_by_cpu", False, group="seam")
    the_warm_one(status="deleted")
    assert plan() == ["h1"]
    the_warm_one(status="deleted")
    full.update(("h1", "h2", "h3"))
    assert plan() == ["h1"] and set(c._no_room) == {("h1", t["id"], 1, 512)}
    monkeypatch.setattr(ConductorManager, "NO_ROOM_S", 0.0)          # as long as that lasts
    full.clear()
    assert plan() == ["h1"] and c._no_room == {}

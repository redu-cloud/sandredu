import pytest

from sandredu.placement import client as pclient
from tests.unit.fake_placement import FakePlacement


def _setup():
    fp = FakePlacement()
    fp.add_root("node1", "root-1", {"VCPU": 4, "MEMORY_MB": 2048, "DISK_GB": 50})
    c = pclient.PlacementClient(adapter=fp)
    rp = pclient.report_host(c, "node1", "shared", ["firecracker"], {"firecracker": "fc1.17.0-abc"}, 20, 3)
    return fp, c, rp


def test_report_host_creates_child_with_custom_inventory_and_traits():
    fp, c, rp = _setup()
    assert rp["root"] == "root-1" and rp["child"] == pclient.child_rp_uuid("node1")
    child = fp.rps[rp["child"]]
    assert child["parent"] == "root-1"
    assert child["inv"] == {pclient.RC_DISK: 20, pclient.RC_SLOT: 3}
    assert {"CUSTOM_SANDREDU_HOST", "CUSTOM_SANDREDU_ENGINE_FIRECRACKER"} <= child["traits"]
    # nova's root untouched
    assert fp.rps["root-1"]["traits"] == {"COMPUTE_NODE"} and fp.rps["root-1"]["generation"] == 0
    # idempotent
    assert pclient.report_host(c, "node1", "shared", ["firecracker"], {"firecracker": "fc1.17.0-abc"}, 20, 3) == rp


def test_shared_mode_draws_cpu_ram_from_nova_rp_and_cannot_overbook():
    fp, c, rp = _setup()
    res = pclient.resources_for(1, 1024, 2, "shared")
    cands = c.allocation_candidates(res, [pclient.engine_trait("firecracker")])
    ar = cands["allocation_requests"][0]["allocations"]
    assert ar["root-1"]["resources"] == {"VCPU": 1, "MEMORY_MB": 1024}
    assert ar[rp["child"]]["resources"] == {pclient.RC_DISK: 2, pclient.RC_SLOT: 1}
    c.put_allocations("sb-1", ar, "p1", "u1")
    assert fp.allocs["sb-1"]["type"] == "SANDBOX"
    c.put_allocations("sb-2", ar, "p1", "u1")
    # a nova instance now sees the memory gone (shared inventory): 2048 MB all used
    assert fp.used("root-1", "MEMORY_MB") == 2048
    assert c.allocation_candidates(res, [])["allocation_requests"] == []
    c.delete_allocations("sb-1")
    assert c.allocation_candidates(res, [])["allocation_requests"]


def test_engine_trait_filters_hosts():
    fp, c, rp = _setup()
    res = pclient.resources_for(1, 512, 1, "shared")
    c.ensure_traits([pclient.engine_trait("cloud-hypervisor")])  # another host offers it; Placement 400s unknown ones
    assert c.allocation_candidates(res, [pclient.engine_trait("cloud-hypervisor")])["allocation_requests"] == []


def test_move_allocation_to_new_project_keeps_resources():
    fp, c, rp = _setup()
    ar = c.allocation_candidates(pclient.resources_for(1, 512, 1, "shared"), [])["allocation_requests"][0]
    c.put_allocations("sb-1", ar["allocations"], "service", "sandredu")
    cur = c.get_allocations("sb-1")
    c.put_allocations("sb-1", cur["allocations"], "tenant", "alice")
    assert fp.allocs["sb-1"]["project"] == "tenant" and fp.allocs["sb-1"]["gen"] == 2


def test_partition_mode_reports_the_slice_and_refuses_none(monkeypatch):
    # the agent never passed the slice, so partition and dedicated providers had totals of 0, which Placement
    # refuses (issue #1)
    from sandredu.agent.manager import AgentManager
    from sandredu.conf import CONF

    fp = FakePlacement()
    fp.add_root("node1", "root-1", {"VCPU": 16, "MEMORY_MB": 65536, "DISK_GB": 500})
    c = pclient.PlacementClient(adapter=fp)
    CONF.set_override("capacity_mode", "partition", group="placement")
    try:
        try:
            AgentManager.partition()
            raise AssertionError("a partition without a slice must be refused")
        except ValueError as e:
            assert "partition_vcpus and partition_memory_mb" in str(e)
        CONF.set_override("partition_vcpus", 8, group="placement")
        CONF.set_override("partition_memory_mb", 16384, group="placement")
        v, m = AgentManager.partition()
        rp = pclient.report_host(c, "node1", "partition", ["firecracker"], {}, 20, 3, partition_vcpus=v,
                                 partition_memory_mb=m)
        assert fp.rps[rp["child"]]["inv"][pclient.RC_VCPU] == 8
        assert fp.rps[rp["child"]]["inv"][pclient.RC_MEM] == 16384
        CONF.set_override("capacity_mode", "dedicated", group="placement")
        CONF.clear_override("partition_vcpus", group="placement")
        CONF.clear_override("partition_memory_mb", group="placement")
        monkeypatch.setattr("os.cpu_count", lambda: 12)
        v, m = AgentManager.partition()                     # dedicated: the whole host minus the reserve
        assert v == 12 and m > 0
    finally:
        for o in ("capacity_mode", "partition_vcpus", "partition_memory_mb"):
            CONF.clear_override(o, group="placement")


def _two_sandredu_providers_on_one_node(monkeypatch):
    """Two sandredu hosts under one Nova compute node (the test VM's two-host check), the first with no disk left."""
    from sandredu.conf import CONF

    fp = FakePlacement()
    fp.add_root("node1", "root-1", {"VCPU": 8, "MEMORY_MB": 8192})
    c = pclient.PlacementClient(adapter=fp)
    CONF.set_override("compute_node_name", "node1", group="placement")
    try:
        h1 = pclient.report_host(c, "h1", "shared", ["firecracker"], {"firecracker": "fc"}, 4, 3)
        h2 = pclient.report_host(c, "h2", "shared", ["firecracker"], {"firecracker": "fc"}, 20, 3)
    finally:
        CONF.clear_override("compute_node_name", group="placement")
    c.put_allocations("full", {h1["child"]: {pclient.RC_DISK: 4}}, "p1", "u1")     # h1's disk taken, its slots free
    return fp, c, h1, h2


def test_one_sandredu_provider_gives_both_disk_and_slot(monkeypatch):
    # one unnumbered group let Placement take the disk from h2 and the slot from h1, and the scheduler named the host
    # after the last sandredu provider in the request: a sandbox booked half on a host it did not run on, which
    # blocked that host's delete (RUNLOG 2026-11-08 00:05)
    fp, c, h1, h2 = _two_sandredu_providers_on_one_node(monkeypatch)
    old = c.allocation_candidates(pclient.resources_for(1, 512, 4, "shared"), [pclient.engine_trait("firecracker")])
    split = old["allocation_requests"][0]["allocations"]
    assert split[h2["child"]]["resources"] == {pclient.RC_DISK: 4} and split[h1["child"]]["resources"] == {
        pclient.RC_SLOT: 1}                                       # what one group allowed
    new = c.allocation_candidates_grouped(pclient.request_groups(1, 512, 4, "shared", "firecracker"))
    ar = new["allocation_requests"][0]["allocations"]
    assert ar[h2["child"]]["resources"] == {pclient.RC_DISK: 4, pclient.RC_SLOT: 1}
    assert h1["child"] not in ar and ar["root-1"]["resources"] == {"VCPU": 1, "MEMORY_MB": 512}


def test_the_scheduler_names_the_host_whose_provider_gives_disk_and_slot(monkeypatch):
    from sandredu.scheduler.scheduler import Scheduler
    from sandredu.seam import base as seam_base

    fp, c, h1, h2 = _two_sandredu_providers_on_one_node(monkeypatch)
    hosts = [{"name": "h1", "sandredu_rp_uuid": h1["child"], "disabled": False},
             {"name": "h2", "sandredu_rp_uuid": h2["child"], "disabled": False}]
    size = seam_base.SizeDecision(vcpus=1, memory_mb=512, disk_gb=4, engine="firecracker")
    cands = Scheduler(c, seam=None).candidates(size, hosts, {}, "tpl-1")
    assert [x.host for x in cands] == ["h2"]
    assert set(cands[0].allocation_request["allocations"]) == {"root-1", h2["child"]}


def test_dedicated_mode_takes_everything_from_sandredus_own_provider():
    groups = pclient.request_groups(2, 1024, 8, "dedicated", "cloud-hypervisor")
    assert groups == [("1", {pclient.RC_VCPU: 2, pclient.RC_MEM: 1024, pclient.RC_DISK: 8, pclient.RC_SLOT: 1},
                       [pclient.engine_trait("cloud-hypervisor")])]


def _mixed_modes():
    """A host in shared mode under Nova's compute node, one in dedicated mode with its own root, one in partition
    mode under another compute node; the conductor itself in shared mode (the default)."""
    from sandredu.conf import CONF

    fp = FakePlacement()
    fp.add_root("node1", "root-1", {"VCPU": 8, "MEMORY_MB": 8192})
    fp.add_root("node3", "root-3", {"VCPU": 8, "MEMORY_MB": 8192})
    c = pclient.PlacementClient(adapter=fp)
    shared = pclient.report_host(c, "node1", "shared", ["firecracker"], {"firecracker": "fc"}, 20, 3)
    dedicated = pclient.report_host(c, "node2", "dedicated", ["firecracker"], {"firecracker": "fc"}, 20, 3,
                                    partition_vcpus=2, partition_memory_mb=2048)
    partition = pclient.report_host(c, "node3", "partition", ["firecracker"], {"firecracker": "fc"}, 20, 3,
                                    partition_vcpus=2, partition_memory_mb=2048)
    hosts = [{"name": "node1", "sandredu_rp_uuid": shared["child"], "capacity": {"mode": "shared"}},
             {"name": "node2", "sandredu_rp_uuid": dedicated["child"], "capacity": {"mode": "dedicated"}},
             {"name": "node3", "sandredu_rp_uuid": partition["child"], "capacity": {"mode": "partition"}}]
    assert CONF.placement.capacity_mode == "shared"
    return fp, c, hosts, shared, dedicated, partition


def test_hosts_in_another_capacity_mode_than_the_conductors_are_offered():
    # the conductor asked Placement in its own mode only: a dedicated host was never offered (issue #21)
    from sandredu.scheduler.scheduler import Scheduler
    from sandredu.seam import base as seam_base

    fp, c, hosts, shared, dedicated, partition = _mixed_modes()
    size = seam_base.SizeDecision(vcpus=1, memory_mb=512, disk_gb=4, engine="firecracker")
    cands = {x.host: x.allocation_request["allocations"] for x in Scheduler(c, seam=None).candidates(size, hosts, {},
                                                                                                    "tpl-1")}
    assert set(cands) == {"node1", "node2", "node3"}
    assert cands["node1"]["root-1"]["resources"] == {"VCPU": 1, "MEMORY_MB": 512}
    # dedicated and partition: CPU and memory in sandredu's own classes on sandredu's provider, never Nova's VCPU
    for name, rp in (("node2", dedicated), ("node3", partition)):
        assert set(cands[name]) == {rp["child"]}, cands[name]
        assert cands[name][rp["child"]]["resources"][pclient.RC_VCPU] == 1


def test_an_agent_without_a_reported_mode_counts_as_the_conductors():
    assert pclient.host_mode({"name": "old"}) == "shared"
    assert pclient.host_mode({"capacity": {"disk_gb": 20}}) == "shared"
    assert pclient.host_mode({"capacity": {"mode": "dedicated"}}) == "dedicated"


def _hosts_of(c, fp, spec):
    """spec: (name, mode) in the order their trees are made; shared and partition hosts under a compute node of
    their own. Returns the host rows as the conductor has them."""
    rows = []
    for name, mode in spec:
        if mode != "dedicated":
            fp.add_root(name, "root-" + name, {"VCPU": 8, "MEMORY_MB": 8192})
        rp = pclient.report_host(c, name, mode, ["firecracker"], {"firecracker": "fc"}, 20, 3,
                                 partition_vcpus=2, partition_memory_mb=2048)
        rows.append({"name": name, "sandredu_rp_uuid": rp["child"], "compute_rp_uuid": rp["root"],
                     "capacity": {"mode": mode}})
    return rows


def _cut(c, limit):
    """Placement cuts its answer at `limit` in a fixed order (placement@f4a89d38:
    placement/objects/research_context.py:298-303)."""
    real = c.allocation_candidates_grouped
    c.allocation_candidates_grouped = lambda groups, limit_=50, in_tree=None: real(groups, limit=limit,
                                                                                   in_tree=in_tree)


def _offered(c, hosts):
    from sandredu.scheduler.scheduler import Scheduler
    from sandredu.seam import base as seam_base

    size = seam_base.SizeDecision(vcpus=1, memory_mb=512, disk_gb=4, engine="firecracker")
    return {x.host for x in Scheduler(c, seam=None).candidates(size, hosts, {}, "tpl-1")}


def test_other_modes_hosts_cannot_fill_a_cut_answer():
    # a partition host also answers the shared request: two of them, made first, filled an answer cut at 2 and the
    # shared hosts were never offered (review of issue #21's fix)
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    hosts = _hosts_of(c, fp, [("p1", "partition"), ("p2", "partition"), ("s1", "shared"), ("s2", "shared")])
    _cut(c, 2)
    assert _offered(c, hosts) == {"p1", "p2", "s1", "s2"}


def test_a_question_about_one_host_stays_in_its_tree():
    # warm planning asks about one host; with more trees than Placement's limit it could be left out every time
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    hosts = _hosts_of(c, fp, [("s1", "shared"), ("s2", "shared"), ("s3", "shared")])
    _cut(c, 1)
    assert _offered(c, [hosts[2]]) == {"s3"}
    assert _offered(c, hosts) == {"s1"}                       # many hosts: Placement's first answer, as before


def test_mode_traits_are_made_before_a_query_forbids_them():
    # Placement answers 400 to a trait it does not know; no agent here made the partition mode's
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    hosts = _hosts_of(c, fp, [("s1", "shared"), ("d1", "dedicated")])
    assert pclient.mode_trait("partition") not in fp.traits
    assert _offered(c, hosts) == {"s1", "d1"}
    assert {pclient.mode_trait(m) for m in pclient.MODES} <= fp.traits


def test_an_agent_from_before_mode_traits_is_still_offered_among_mixed_modes():
    # it reports no mode (the conductor's, shared, counts) and its provider has no mode trait
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    hosts = _hosts_of(c, fp, [("old", "shared"), ("d1", "dedicated")])
    old = hosts[0]
    fp.rps[old["sandredu_rp_uuid"]]["traits"].discard(pclient.mode_trait("shared"))
    del old["capacity"]
    assert _offered(c, hosts) == {"old", "d1"}


def test_an_agent_puts_its_mode_on_its_provider():
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    (h,) = _hosts_of(c, fp, [("d1", "dedicated")])
    assert pclient.mode_trait("dedicated") in fp.rps[h["sandredu_rp_uuid"]]["traits"]
    assert h["compute_rp_uuid"] == pclient.dedicated_root_uuid("d1")


def test_a_report_that_is_not_a_mode_counts_as_the_conductors():
    # a report is the agent's word: these made every cold create raise (review of issue #21's fix)
    for cap in ("x", {"mode": 1}, {"mode": ["dedicated"]}, {"mode": "bogus"}, None, {"mode": None}):
        assert pclient.host_mode({"capacity": cap}) == "shared", cap
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    (h,) = _hosts_of(c, fp, [("s1", "shared")])
    h["capacity"] = {"mode": ["dedicated"]}
    assert _offered(c, [h]) == {"s1"}


def test_a_child_left_under_an_old_parent_is_still_offered_alone():
    # a child is never moved to a new parent, so the root an agent reports can be stale; in_tree1 with it left the
    # host out of every answer about it (second look at the review of issue #21's fix)
    import uuid as uuidlib

    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    (h,) = _hosts_of(c, fp, [("n1", "shared")])
    h["compute_rp_uuid"] = str(uuidlib.uuid4())             # what it reports now; its child stays where it was
    assert _offered(c, [h]) == {"n1"}


def test_two_agents_under_one_compute_node_are_each_offered_alone():
    # warm planning asks about one host at a time; Placement answers one candidate per provider of the tree
    from sandredu.conf import CONF

    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    fp.add_root("cn", "root-cn", {"VCPU": 8, "MEMORY_MB": 8192})
    CONF.set_override("compute_node_name", "cn", group="placement")
    try:
        rows = []
        for name in ("h1", "h2"):
            rp = pclient.report_host(c, name, "shared", ["firecracker"], {"firecracker": "fc"}, 20, 3)
            rows.append({"name": name, "sandredu_rp_uuid": rp["child"], "compute_rp_uuid": rp["root"],
                         "capacity": {"mode": "shared"}})
    finally:
        CONF.clear_override("compute_node_name", group="placement")
    assert _offered(c, [rows[1]]) == {"h2"} and _offered(c, [rows[0]]) == {"h1"}
    assert _offered(c, rows) == {"h1", "h2"}


def test_no_reported_value_reaches_the_query():
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    (h,) = _hosts_of(c, fp, [("n1", "shared")])
    h["compute_rp_uuid"] = "x&limit=1"
    urls = []
    real = fp.request
    fp.request = lambda url, method, **kw: urls.append(url) or real(url, method, **kw)
    assert _offered(c, [h]) == {"n1"}
    q = [u for u in urls if "/allocation_candidates" in u][0]
    assert f"in_tree1={pclient.child_rp_uuid('n1')}" in q and "limit=1&" not in q and "x&" not in q


def test_names_in_the_query_are_quoted():
    fp = FakePlacement()
    c = pclient.PlacementClient(adapter=fp)
    urls = []
    real = fp.request
    fp.request = lambda url, method, **kw: urls.append(url) or real(url, method, **kw)
    with pytest.raises(pclient.PlacementError):              # a trait nobody made: 400, as in Placement
        c.allocation_candidates_grouped([("1", {pclient.RC_SLOT: 1}, ["CUSTOM_X&limit=1"])])
    assert "CUSTOM_X%26limit%3D1" in urls[-1] and "&limit=1&" not in urls[-1]

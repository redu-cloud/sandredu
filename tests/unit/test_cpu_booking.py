"""Sandboxes stop booking CPU, and all of a host's sandboxes get one CPU cap (decision D24, 4 Dec 2026;
docs/placement.md).

Part A, `[placement] book_vcpus` (on by default): in shared mode, off, a sandbox books MEMORY_MB on Nova's compute node
and its disk and slot on sandredu's provider, and no VCPU: in its create's candidates request, its allocation, a
resize, a suspend and a resume; warm VMs too. The conductor's reconcile brings allocations made before a change of the
option to the new shape, written at the consumer generation it read, and then leaves them alone. Partition and
dedicated modes book CUSTOM_SANDREDU_VCPU whatever the option.

Part B, `[agent] sandboxes_cpu_share` (0 by default, no cap): the agent sends share x CPU threads to sandredu-vmm at
every report, the vmm writes it as the cpu.max of the VMs' parent cgroup when it changes, and the agent reports what
is in effect as capacity.sandboxes_cpu_max; a vmm from before the op is logged once and the report goes on."""

import logging
import pathlib
import time
import urllib.parse

import pytest

from sandredu.common import cgroups, context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.placement import client as pclient
from sandredu.scheduler.scheduler import Scheduler
from sandredu.seam import base as seam_base
from tests.unit.fake_placement import FakePlacement
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_elastic import _booked, _create, _resize, _row, elastic  # noqa: F401  (fixture reused)
from tests.unit.test_network_integration import neutron  # noqa: F401  (fixture reused)
from tests.unit.test_suspend import _action, _sandbox, _template
from tests.unit.test_warm_networks_claim import wstack  # noqa: F401  (fixture reused)
from tests.unit.test_warm_networks_preplugged import _first_on_network, _wait_preplugged, pstack  # noqa: F401

ADMIN = context.get_admin_context()
DISK, SLOT = pclient.RC_DISK, pclient.RC_SLOT


@pytest.fixture
def book_off():
    CONF.set_override("book_vcpus", False, group="placement")
    yield
    CONF.clear_override("book_vcpus", group="placement")


def _set_book(on: bool) -> None:
    CONF.set_override("book_vcpus", on, group="placement")


def _alloc(fp, sid):
    """The sandbox's allocation as the fake Placement holds it: resources per provider."""
    return {rp: dict(res) for rp, res in fp.allocs[sid]["allocations"].items()}


def _vm_rows():
    return db.sandbox_list(ADMIN, statuses=["warm", "running", "paused"], include_warm=True)


# -- Part A: the shapes ----------------------------------------------------------------------------------------------

def test_shared_mode_books_vcpu_only_while_the_option_is_on():
    on = {"VCPU": 2, "MEMORY_MB": 1024, DISK: 4, SLOT: 1}
    assert pclient.resources_for(2, 1024, 4, "shared") == on                     # the default: as before
    assert pclient.resources_for(2, 1024, 4, "shared", book_vcpus=False) == {"MEMORY_MB": 1024, DISK: 4, SLOT: 1}
    assert pclient.allocations_for(2, 1024, 4, "shared", "root", "child") == {
        "root": {"VCPU": 2, "MEMORY_MB": 1024}, "child": {DISK: 4, SLOT: 1}}
    assert pclient.allocations_for(2, 1024, 4, "shared", "root", "child", book_vcpus=False) == {
        "root": {"MEMORY_MB": 1024}, "child": {DISK: 4, SLOT: 1}}
    trait = [pclient.engine_trait("firecracker")]
    assert pclient.request_groups(2, 1024, 4, "shared", "firecracker") == [
        ("", {"VCPU": 2, "MEMORY_MB": 1024}, []), ("1", {DISK: 4, SLOT: 1}, trait)]
    assert pclient.request_groups(2, 1024, 4, "shared", "firecracker", book_vcpus=False) == [
        ("", {"MEMORY_MB": 1024}, []), ("1", {DISK: 4, SLOT: 1}, trait)]
    # without a value given, the configuration's; a value given wins over it
    _set_book(False)
    try:
        assert "VCPU" not in pclient.resources_for(2, 1024, 4, "shared")
        assert pclient.allocations_for(2, 1024, 4, "shared", "root", "child")["root"] == {"MEMORY_MB": 1024}
        assert pclient.request_groups(2, 1024, 4, "shared", "firecracker")[0] == ("", {"MEMORY_MB": 1024}, [])
        assert pclient.resources_for(2, 1024, 4, "shared", book_vcpus=True) == on
    finally:
        CONF.clear_override("book_vcpus", group="placement")


def test_partition_and_dedicated_modes_book_their_own_vcpus_whatever_the_option():
    own = {pclient.RC_VCPU: 2, pclient.RC_MEM: 1024, DISK: 4, SLOT: 1}
    for mode in ("partition", "dedicated"):
        for book in (True, False):
            assert pclient.resources_for(2, 1024, 4, mode, book) == own
            assert pclient.allocations_for(2, 1024, 4, mode, "root", "child", book) == {"child": own}
            assert pclient.request_groups(2, 1024, 4, mode, "firecracker", book_vcpus=book) == [
                ("1", own, [pclient.engine_trait("firecracker")])]
            assert pclient.vcpus_shaped({"child": own}, 2, book) == {"child": own}


def test_a_suspended_sandbox_books_its_disk_and_slot_in_either_shape():
    for book in (True, False):
        assert pclient.without_vm(pclient.allocations_for(2, 1024, 4, "shared", "root", "child", book)) == {
            "child": {DISK: 4, SLOT: 1}}


def test_a_booking_is_brought_to_the_shape_the_option_asks_and_nothing_else_changes():
    on = {"root": {"VCPU": 2, "MEMORY_MB": 1024}, "child": {DISK: 4, SLOT: 1}}
    off = {"root": {"MEMORY_MB": 1024}, "child": {DISK: 4, SLOT: 1}}
    assert pclient.vcpus_shaped(on, 2, False) == off
    assert pclient.vcpus_shaped(off, 3, True) == {"root": {"VCPU": 3, "MEMORY_MB": 1024}, "child": {DISK: 4, SLOT: 1}}
    assert pclient.vcpus_shaped(on, 5, True) == on               # a VCPU it holds stays as it is (sizes: resizes)
    assert pclient.vcpus_shaped(off, 2, False) == off
    suspended = {"child": {DISK: 4, SLOT: 1}}
    assert pclient.vcpus_shaped(suspended, 2, True) == suspended  # nothing of a VM booked: none added
    assert on == {"root": {"VCPU": 2, "MEMORY_MB": 1024}, "child": {DISK: 4, SLOT: 1}}    # its input untouched


def _full_vcpus_host():
    """One shared host whose compute node's vCPUs Nova's VMs took (VCPU 4 of 4), with memory left."""
    fp = FakePlacement()
    fp.add_root("node1", "root-1", {"VCPU": 4, "MEMORY_MB": 8192})
    c = pclient.PlacementClient(adapter=fp)
    rp = pclient.report_host(c, "node1", "shared", ["firecracker"], {"firecracker": "fc"}, 20, 3)
    fp.allocs["nova-vm"] = {"allocations": {"root-1": {"VCPU": 4, "MEMORY_MB": 2048}}, "project": "x", "user": "y",
                            "gen": 1, "type": "INSTANCE"}
    return fp, c, [{"name": "node1", "sandredu_rp_uuid": rp["child"], "disabled": False}]


def test_the_candidates_request_asks_no_vcpu_and_a_host_nova_took_the_vcpus_of_still_takes_sandboxes(monkeypatch):
    fp, c, hosts = _full_vcpus_host()
    urls = []
    real = fp.request
    monkeypatch.setattr(fp, "request", lambda url, method, **kw: urls.append(url) or real(url, method, **kw))
    size = seam_base.SizeDecision(vcpus=1, memory_mb=1024, disk_gb=4, engine="firecracker")
    assert Scheduler(c, seam=None).candidates(size, hosts, {}, "tpl-1") == []          # on (as before): no room
    _set_book(False)
    try:
        cands = Scheduler(c, seam=None).candidates(size, hosts, {}, "tpl-1")
    finally:
        CONF.clear_override("book_vcpus", group="placement")
    assert [x.host for x in cands] == ["node1"]
    assert cands[0].allocation_request["allocations"]["root-1"]["resources"] == {"MEMORY_MB": 1024}
    q = urllib.parse.parse_qs(urllib.parse.urlparse(urls[-1]).query)
    assert q["resources"] == ["MEMORY_MB:1024"] and "VCPU" not in urls[-1], urls[-1]


# -- Part A: the conductor's bookings --------------------------------------------------------------------------------

def test_with_the_option_off_creates_and_resizes_book_no_vcpu(elastic, book_off):  # noqa: F811
    fp = elastic["fp"]
    sid = _create(elastic)
    assert _booked(elastic, sid) == (None, 512) and fp.used("root-1", "VCPU") == 0
    st, body = _resize(elastic, sid, vcpus=3)                     # vCPUs alone: nothing written on Nova's VCPU
    assert st == 200, body
    assert _booked(elastic, sid) == (None, 512) and _row(sid) == (3, 512)
    st, body = _resize(elastic, sid, memory_mb=1536)              # the memory still follows
    assert st == 200, body
    assert _booked(elastic, sid) == (None, 1536) and _row(sid) == (3, 1536)
    assert _alloc(fp, sid)["root-1"] == {"MEMORY_MB": 1536} and fp.used("root-1", "VCPU") == 0


def test_a_resize_brings_a_booking_from_before_a_change_of_the_option_along(elastic):  # noqa: F811
    sid = _create(elastic)
    assert _booked(elastic, sid) == (1, 512)                       # made with the option on
    _set_book(False)
    try:
        st, body = _resize(elastic, sid, memory_mb=1024)
        assert st == 200, body
        assert _booked(elastic, sid) == (None, 1024)               # its VCPU dropped with the resize
        _set_book(True)
        st, body = _resize(elastic, sid, vcpus=2)
        assert st == 200, body
        assert _booked(elastic, sid) == (2, 1024)                  # and booked again
    finally:
        CONF.clear_override("book_vcpus", group="placement")


def test_with_the_option_off_warm_vms_suspends_and_resumes_book_no_vcpu(stack, book_off):  # noqa: F811
    fp = stack["fp"]
    _template(stack)                                               # two warm VMs
    assert all(_alloc(fp, r["id"])["root-1"] == {"MEMORY_MB": 512} for r in _vm_rows())
    sid = _sandbox(stack)                                          # a warm claim, moved to its owner
    assert _alloc(fp, sid)["root-1"] == {"MEMORY_MB": 512} and fp.allocs[sid]["project"] == "p1"
    assert _action(stack, sid, "suspend")[0] == 200
    assert list(_alloc(fp, sid)) == [stack["agent"].rp["child"]]   # its disk and its slot only
    assert _action(stack, sid, "resume")[0] == 200
    assert _alloc(fp, sid)["root-1"] == {"MEMORY_MB": 512}
    assert fp.used("root-1", "VCPU") == 0


def test_warm_vms_on_a_projects_network_book_no_vcpu_with_the_option_off(pstack, book_off):  # noqa: F811
    fp = pstack["fp"]
    _first_on_network(pstack["app"])
    assert pstack["conductor"].plan_warm()["created"] >= 2
    rows = _wait_preplugged(2)
    for r in rows:
        root = _alloc(fp, r["id"])["root-1"]
        assert "VCPU" not in root and root["MEMORY_MB"] == r["memory_mb"], (r["id"], root)


# -- Part A: the reconcile brings old bookings to the new shape ------------------------------------------------------

def _made_with_vcpus(stack):  # noqa: F811
    """Made with the option on: two warm VMs and a running sandbox (one of them claimed, the set not refilled)."""
    _template(stack)
    sid = _sandbox(stack)
    rows = _vm_rows()
    assert len(rows) == 2 and all("VCPU" in _alloc(stack["fp"], r["id"])["root-1"] for r in rows)
    return sid, rows


def test_the_reconcile_rewrites_bookings_from_before_without_vcpu_then_leaves_them(stack, book_off):  # noqa: F811
    fp, c = stack["fp"], stack["conductor"]
    _set_book(True)
    sid, rows = _made_with_vcpus(stack)
    before = {r["id"]: (_alloc(fp, r["id"]), fp.allocs[r["id"]]["gen"], fp.allocs[r["id"]]["project"],
                        fp.allocs[r["id"]]["user"]) for r in rows}
    _set_book(False)
    assert c.reconcile()["allocations_reshaped"] == 2
    for rid, (alloc, gen, project, user) in before.items():
        alloc["root-1"].pop("VCPU")
        assert _alloc(fp, rid) == alloc                          # memory, disk and slot as they were
        assert fp.allocs[rid]["gen"] == gen + 1 and (fp.allocs[rid]["project"], fp.allocs[rid]["user"]) == (
            project, user)
    assert fp.used("root-1", "VCPU") == 0
    # stays so: nothing to change, nothing written (no flapping), also after a resize-free claim and a warm refill
    gens = {r["id"]: fp.allocs[r["id"]]["gen"] for r in rows}
    assert c._heal_allocations(ADMIN)["allocations_reshaped"] == 0
    assert {rid: fp.allocs[rid]["gen"] for rid in gens} == gens
    c.plan_warm()
    wait_warm(2)
    assert _action(stack, sid, "suspend")[0] == 200 and _action(stack, sid, "resume")[0] == 200
    assert c._heal_allocations(ADMIN)["allocations_reshaped"] == 0
    assert fp.used("root-1", "VCPU") == 0


def test_turning_the_option_back_on_books_the_vcpus_again(stack, book_off):  # noqa: F811
    fp, c = stack["fp"], stack["conductor"]
    _template(stack)
    sid = _sandbox(stack)
    db.sandbox_update(ADMIN, sid, {"vcpus": 3})                     # a size the row holds (a resize's)
    assert fp.used("root-1", "VCPU") == 0
    _set_book(True)
    assert c._heal_allocations(ADMIN)["allocations_reshaped"] == 2
    assert _alloc(fp, sid)["root-1"] == {"VCPU": 3, "MEMORY_MB": 512}
    assert all(_alloc(fp, r["id"])["root-1"] == {"VCPU": r["vcpus"], "MEMORY_MB": 512} for r in _vm_rows())
    assert c._heal_allocations(ADMIN)["allocations_reshaped"] == 0


def test_back_on_a_compute_node_nova_filled_keeps_its_bookings_and_breaks_nothing(stack, book_off,  # noqa: F811
                                                                                     caplog):
    fp, c = stack["fp"], stack["conductor"]
    _template(stack)
    _sandbox(stack)
    fp.allocs["nova-vm"] = {"allocations": {"root-1": {"VCPU": 8, "MEMORY_MB": 1024}}, "project": "x", "user": "y",
                            "gen": 1, "type": "INSTANCE"}             # Nova's VMs took every vCPU meanwhile
    held = {r["id"]: _alloc(fp, r["id"]) for r in _vm_rows()}
    _set_book(True)
    caplog.set_level(logging.WARNING, logger="sandredu.conductor.manager")
    out = c.reconcile()
    assert out["allocations_reshaped"] == 0 and out["allocations_restored"] == 0
    assert {rid: _alloc(fp, rid) for rid in held} == held           # booked without VCPU, as they were
    lines = [r for r in caplog.records if "not in the shape" in r.getMessage()]
    assert len(lines) == 1 and "node1" in lines[0].getMessage()     # one line for the host and the pass


def test_the_reconcile_leaves_sandboxes_being_built_or_claimed_to_their_next_pass(stack, book_off):  # noqa: F811
    fp, c = stack["fp"], stack["conductor"]
    _set_book(True)
    _template(stack)
    building, claiming = (r["id"] for r in _vm_rows())
    db.sandbox_update(ADMIN, building, {"status": "building"})
    db.sandbox_update(ADMIN, claiming, {"status": "claiming"})
    held = {rid: _alloc(fp, rid) for rid in (building, claiming)}
    _set_book(False)
    assert c._heal_allocations(ADMIN)["allocations_reshaped"] == 0
    assert {rid: _alloc(fp, rid) for rid in held} == held
    db.sandbox_update(ADMIN, building, {"status": "warm"})          # built
    assert c._heal_allocations(ADMIN)["allocations_reshaped"] == 1
    assert "VCPU" not in _alloc(fp, building)["root-1"] and "VCPU" in _alloc(fp, claiming)["root-1"]


def _after_first_read(fp, monkeypatch, sid, then):
    """Run `then()` right after the first read of the sandbox's allocations by the code under test, as a resize or a
    delete landing between the read and the write would."""
    real, done = fp.request, []

    def request(url, method, **kw):
        r = real(url, method, **kw)
        if method == "GET" and url == f"/allocations/{sid}" and not done:
            done.append(1)
            then()
        return r
    monkeypatch.setattr(fp, "request", request)


def test_a_rewrite_never_writes_over_a_change_made_after_it_read(stack, monkeypatch):  # noqa: F811
    fp, c = stack["fp"], stack["conductor"]
    _template(stack)
    sid = _sandbox(stack)

    def resized():               # a resize of its memory lands meanwhile (new dicts: the read's answer holds the old)
        a = fp.allocs[sid]
        a["allocations"] = {**a["allocations"], "root-1": {**a["allocations"]["root-1"], "MEMORY_MB": 1024}}
        a["gen"] += 1
    _after_first_read(fp, monkeypatch, sid, resized)
    _set_book(False)
    try:
        assert c._heal_allocations(ADMIN)["allocations_reshaped"] == 2
    finally:
        CONF.clear_override("book_vcpus", group="placement")
    assert _alloc(fp, sid)["root-1"] == {"MEMORY_MB": 1024}           # the resize kept, the VCPU gone


def test_a_rewrite_never_brings_back_an_allocation_deleted_after_it_read(stack, monkeypatch):  # noqa: F811
    fp, c = stack["fp"], stack["conductor"]
    _template(stack)
    sid = _sandbox(stack)
    _after_first_read(fp, monkeypatch, sid, lambda: fp.allocs.pop(sid))
    assert c.placement.change_allocations(sid, lambda have: pclient.vcpus_shaped(have, 1, False)) is False
    assert sid not in fp.allocs


def test_a_change_writes_nothing_for_a_consumer_without_allocations_or_when_nothing_changes(stack):  # noqa: F811
    fp, c = stack["fp"], stack["conductor"]
    assert c.placement.change_allocations("gone", lambda have: {**have, "root-1": {"MEMORY_MB": 1}}) is False
    assert "gone" not in fp.allocs
    _template(stack)
    rid = _vm_rows()[0]["id"]
    gen = fp.allocs[rid]["gen"]
    assert c.placement.change_allocations(rid, lambda have: have) is False and fp.allocs[rid]["gen"] == gen


# -- Part B: the cap on all sandboxes together -----------------------------------------------------------------------

def test_cpu_max_for_a_number_of_cpus():
    assert cgroups.cpu_max_for(0) == "max 100000"
    assert cgroups.cpu_max_for(6.0) == "600000 100000"
    assert cgroups.cpu_max_for(2.5) == "250000 100000"
    assert cgroups.cpu_max_for(0.3) == "100000 100000"            # never less than one CPU
    for bad in (-1, float("nan"), float("inf"), "6", True, None):
        with pytest.raises(ValueError):
            cgroups.cpu_max_for(bad)


@pytest.mark.parametrize("own, under", [("0::/vmm\n", "sandredu"),
                                        ("0::/system.slice/sandredu-vmm.service/vmm\n",
                                         "system.slice/sandredu-vmm.service/sandredu")])
def test_the_cap_is_written_in_the_vms_parent_cgroup_only_when_it_changes(tmp_path, monkeypatch, own, under):
    parent = tmp_path / under
    parent.mkdir(parents=True)
    (parent / "cpu.max").write_text("max 100000\n")                 # as a new cgroup reads
    writes = []
    real = pathlib.Path.write_text
    monkeypatch.setattr(pathlib.Path, "write_text",
                        lambda self, text, *a, **kw: writes.append((self, text)) or real(self, text, *a, **kw))

    def cap(cpus):
        return cgroups.set_vms_cpu_max(cpus, root=tmp_path, proc_cgroup=own)
    assert cap(0) == "max 100000" and writes == []                   # no cap asked, none there: nothing written
    assert cap(6.0) == "600000 100000" and writes == [(parent / "cpu.max", "600000 100000")]
    assert cap(6.0) == "600000 100000" and len(writes) == 1           # the same again: not written again
    assert cap(0.2) == "100000 100000"                                # below one CPU: one
    assert cap(0) == "max 100000" and (parent / "cpu.max").read_text() == "max 100000"
    assert len(writes) == 3


def test_without_the_vms_cgroup_no_cap_is_nothing_and_a_cap_is_an_error(tmp_path):
    assert cgroups.set_vms_cpu_max(0, root=tmp_path, proc_cgroup="0::/vmm\n") is None
    with pytest.raises(RuntimeError, match="no cpu controller"):
        cgroups.set_vms_cpu_max(2, root=tmp_path, proc_cgroup="0::/vmm\n")


def test_the_vmm_writes_the_cap_and_weight_it_is_sent_and_answers_what_is_in_effect(short_tmp, monkeypatch):
    import threading

    from sandredu.vmm.server import Registry, VMMClient, VMMServer

    d = short_tmp("sr-cap-")
    (d / "cg" / "sandredu").mkdir(parents=True)
    (d / "cg" / "sandredu" / "cpu.max").write_text("max 100000\n")
    reg = Registry(str(d))
    reg.cgroup_root, reg.proc_cgroup = d / "cg", "0::/vmm\n"
    srv = VMMServer(str(d / "vmm.sock"), reg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = VMMClient(str(d / "vmm.sock"))
        assert c.call("cpu_cap", cpus=6.0) == {"cpu_max": "600000 100000", "weight": None, "stat": None}
        assert (d / "cg" / "sandredu" / "cpu.max").read_text() == "600000 100000"
        with pytest.raises(RuntimeError, match="cpus must be"):
            c.call("cpu_cap", cpus=-1)                               # refused, nothing changed, still serving
        (d / "cg" / "sandredu" / "cpu.stat").write_text("usage_usec 12\nuser_usec 7\nnr_periods 3\nnr_throttled 1\nthrottled_usec 9\n")
        assert c.call("cpu_cap", cpus=0) == {"cpu_max": "max 100000", "weight": None, "stat": {"usage_usec": 12}}
        (d / "cg" / "sandredu" / "cpu.pressure").write_text("some avg10=1.00 avg60=0.50 avg300=0.10 total=345\n"
                                                            "full avg10=0.00 avg60=0.00 avg300=0.00 total=7\n")
        assert c.call("cpu_cap", cpus=0)["stat"] == {"usage_usec": 12, "waiting_usec": 345}
        # a weight sets them against the rest of the host only in a cgroup of their own at the top of its tree
        weight = d / "cg" / "sandredu" / "cpu.weight"
        weight.write_text("100\n")
        assert c.call("cpu_cap", cpus=0, weight=10)["weight"] is None and weight.read_text() == "100\n"
        monkeypatch.setenv(cgroups.VMS_ENV, "sandredu")
        assert c.call("cpu_cap", cpus=0, weight=10)["weight"] == 10 and weight.read_text() == "10"
        assert c.call("cpu_cap", cpus=0)["weight"] is None and weight.read_text() == "10"      # an agent from before it
        c.call("cpu_cap", cpus=6.0, weight=10)
        for bad in (-1, 10001, 2.5, "10", True):
            with pytest.raises(RuntimeError, match="weight must be"):
                c.call("cpu_cap", cpus=0, weight=bad)
        # the weight goes first: where it cannot be set the cap stays, so that never neither of them holds
        assert weight.read_text() == "10" and (d / "cg" / "sandredu" / "cpu.max").read_text() == "600000 100000"
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_agents_cpus_are_the_share_of_the_hosts_threads(monkeypatch):
    from sandredu.agent.manager import AgentManager

    monkeypatch.setattr("os.cpu_count", lambda: 12)
    assert AgentManager.sandboxes_cpus() == 0.0                       # the default: no cap
    for share, cpus in ((0.5, 6.0), (1.0, 12.0), (0.3, 3.6)):
        CONF.set_override("sandboxes_cpu_share", share, group="agent")
        assert AgentManager.sandboxes_cpus() == cpus
    CONF.clear_override("sandboxes_cpu_share", group="agent")


def test_the_share_is_0_or_up_to_1():
    for bad in (-0.1, 1.5):
        with pytest.raises(ValueError):
            CONF.set_override("sandboxes_cpu_share", bad, group="agent")
    CONF.set_override("sandboxes_cpu_share", 1.0, group="agent")
    CONF.clear_override("sandboxes_cpu_share", group="agent")


def _vmm_reports(stack, monkeypatch, vmm_class, share, times=1):  # noqa: F811
    import sandredu.vmm.server as vmm_server

    monkeypatch.setattr(vmm_server, "VMMClient", vmm_class)
    monkeypatch.setattr("os.cpu_count", lambda: 12)
    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    CONF.set_override("sandboxes_cpu_share", share, group="agent")
    try:
        for _ in range(times):
            stack["agent"].report()
    finally:
        CONF.set_override("shim_mode", "inline", group="agent")
        CONF.clear_override("shim_launcher", group="agent")
        CONF.clear_override("sandboxes_cpu_share", group="agent")
    return (db.host_list(ADMIN)[0].get("capacity") or {}).get("sandboxes_cpu_max", "missing")


def test_the_agent_sends_the_cap_at_every_report_and_reports_what_is_in_effect(stack, monkeypatch):  # noqa: F811
    calls = []

    class VMM:
        def __init__(self, path):
            pass

        def call(self, op, **kw):
            calls.append((op, kw))
            return {"shims": []} if op == "list" else {"standby": kw.get("size")} if op == "standby" else {
                "cpu_max": cgroups.cpu_max_for(kw["cpus"]), "weight": kw["weight"], "stat": {
                    "usage_usec": len(calls) * 100000, "waiting_usec": len(calls) * 10000}}
    assert _vmm_reports(stack, monkeypatch, VMM, 0.5) == "600000 100000"
    assert ("cpu_cap", {"cpus": 6.0, "weight": 10}) in calls

    def capacity():
        st, body = call(stack["app"], "GET", "/v1/hosts", roles="admin,member,reader")
        assert st == 200
        return body["hosts"][0]["capacity"]
    assert capacity()["sandboxes_cpu_max"] == "600000 100000" and capacity()["sandboxes_cpu_weight"] == 10
    CONF.set_override("sandboxes_cpu_weight", 0, group="agent")             # only what nothing else wants: a weight as others
    try:
        _vmm_reports(stack, monkeypatch, VMM, 0.5)
        assert calls[-1] == ("cpu_cap", {"cpus": 6.0, "weight": 0}) and capacity()["sandboxes_cpu_weight"] == 0
        CONF.set_override("sandboxes_cpu_weight", 25, group="agent")
        assert _vmm_reports(stack, monkeypatch, VMM, 0.0) == "max 100000"   # back to 0: the cap goes at the next report
        assert calls[-1] == ("cpu_cap", {"cpus": 0.0, "weight": 25}) and capacity()["sandboxes_cpu_weight"] == 25
        # what the host's CPUs do, from a real report to the hosts' row, once two reads can be compared
        monkeypatch.setattr(stack["agent"]._cpu_meter, "_clock", lambda: time.monotonic() + 10)
        assert _vmm_reports(stack, monkeypatch, VMM, 0.0) == "max 100000"
    finally:
        CONF.clear_override("sandboxes_cpu_weight", group="agent")
    cpu = capacity()["cpu"]
    assert cpu["threads"] == 12 and cpu["busy"] >= cpu["sandboxes"] > 0 and 0 < cpu["waiting"] < cpu["sandboxes"]

    class Gone(VMM):
        def call(self, op, **kw):
            if op == "cpu_cap":
                raise OSError("the vmm went away")
            return super().call(op, **kw)
    assert _vmm_reports(stack, monkeypatch, Gone, 0.5) is None          # not known now: never the last value
    assert capacity()["sandboxes_cpu_weight"] is None and capacity()["cpu"] is None


def test_neither_a_weight_nor_a_cap_in_effect_is_said_once(stack, monkeypatch, caplog):  # noqa: F811
    weight = [None]

    class VMM:
        def __init__(self, path):
            pass

        def call(self, op, **kw):
            return {"shims": []} if op == "list" else {"standby": kw.get("size")} if op == "standby" else {
                "cpu_max": cgroups.cpu_max_for(kw["cpus"]), "weight": weight[0], "stat": None}

    def said():
        got = [r for r in caplog.records if "give way" in r.getMessage()]
        caplog.clear()
        assert all(r.levelno == logging.WARNING for r in got)
        return len(got)
    caplog.set_level(logging.DEBUG, logger="sandredu.agent.manager")
    _vmm_reports(stack, monkeypatch, VMM, 0.5, times=2)
    assert said() == 0                                                  # held by their cap
    _vmm_reports(stack, monkeypatch, VMM, 0.0, times=3)
    assert said() == 1
    weight[0] = 10
    _vmm_reports(stack, monkeypatch, VMM, 0.0, times=2)
    assert said() == 0
    weight[0] = 0                                                       # only what nothing else wants
    _vmm_reports(stack, monkeypatch, VMM, 0.0, times=2)
    assert said() == 0
    weight[0] = None                                                    # a later start of the vmm that could not make its group
    _vmm_reports(stack, monkeypatch, VMM, 0.0, times=2)
    assert said() == 1


@pytest.mark.parametrize("share, level", [(0.5, logging.WARNING), (0.0, logging.DEBUG)])
def test_a_vmm_from_before_the_cap_is_logged_once_and_the_report_goes_on(stack, monkeypatch, caplog,  # noqa: F811
                                                                         share, level):
    class OldVMM:
        def __init__(self, path):
            pass

        def call(self, op, **kw):
            if op == "list":
                return {"shims": []}
            if op == "standby":
                return {"standby": kw.get("size")}
            raise RuntimeError(f"vmm {op}: ValueError: unknown op {op!r}")   # as VMMClient raises the vmm's answer
    caplog.set_level(logging.DEBUG, logger="sandredu.agent.manager")
    assert _vmm_reports(stack, monkeypatch, OldVMM, share, times=3) is None
    said = [r for r in caplog.records if "older than the sandboxes' CPU cap" in r.getMessage()]
    assert [r.levelno for r in said] == [level]                       # once over three reports
    assert "vmm list failed" not in caplog.text                       # the rest of the vmm's part ran

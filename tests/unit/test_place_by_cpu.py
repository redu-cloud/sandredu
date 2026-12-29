"""[seam] place_by_cpu (docs/placement.md, "Where a sandbox gets its CPU"): a new sandbox goes where it gets the CPU it asks
for. Hosts and copies as in test_snapshot_copies.py; what the hosts say of their CPUs is written into their rows."""
import collections
import datetime
import re
import threading
import time
import types

import oslo_messaging as messaging
import pytest

from sandredu.agent.templates import TemplateStore
from sandredu.api import app as api_app
from sandredu.common import context, exception, hostcpu, hoststate
from sandredu.conductor import bycpu
from sandredu.conductor.manager import ConductorManager
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.placement import client as pclient
from sandredu.seam import base as seam_base
from sandredu.seam.default import DefaultSeam
from sandredu.shim.client import ShimError
from tests.unit.test_snapshot_copies import (  # noqa: F401  (fixtures too)
    ADMIN, _copy, _dir, _full, _other, _report, _rows, _snapshot, _start, call, hosts, two_hosts)
from tests.unit.test_multi_host import _settle


def _host(name="h", threads=12, busy=2.0, mine=0.0, cap=6, **kw):
    return {"name": name, "capacity": {"sandboxes_cpu_max": f"{cap}00000 100000" if cap else "max 100000", "cpu": {
        "threads": threads, "busy": busy, "sandboxes": mine, "waiting": 0.0}}, **kw}


# -- the rule ------------------------------------------------------------------------------------------------------
def test_how_a_host_would_be_with_one_more():
    def after(load, vcpus=2, **kw):
        over, busy = hostcpu.after(_host(**kw), load, vcpus)
        return round(over, 3), round(busy, 3)
    assert after((0, 0)) == (0.0, 0.333)                             # 2 of its own and 2 of 12
    assert after((4, 4)) == (0.0, 0.667)                             # 6 of the 6 they may have
    assert after((6, 6)) == (0.333, 0.833)                           # 8 of 6
    assert after((14, 0), busy=6.0, mine=4.0) == (0.0, 0.667)        # not all their vCPUs: what they use is what counts
    assert after((14, 2), busy=6.0, mine=4.0) == (0.333, 0.833)      # and the young ones'
    assert after((14, 0), busy=8.0, mine=6.0) == (1.667, 1.5)        # held at the cap: then how many share it
    assert after((14, 14), busy=8.0, mine=6.0) == (1.667, 1.5)       # never over their vCPUs
    assert after((6, 0), busy=8.0, mine=5.5) == after((6, 0), busy=8.5, mine=6.0) == (0.333, after((6, 0), busy=8.5, mine=6.0)[1])
    assert after((3, 0), threads=4, cap=0, busy=4.0, mine=4.0) == (0.5, 1.5)         # held, and one of them has ended since
    assert after((4, 0), busy=7.5, mine=5.5) == (0.0, 0.667)         # so many ended that this one fits: it is not full any more
    assert after((8, 0)) == (0.0, 0.5)                               # eight that do nothing count as two
    assert after((40, 0), vcpus=1, threads=16, cap=0, busy=14.5, mine=14.5) == (0.0, 0.969)     # nearly full, and one more fits
    assert after((0, 0), busy=11.0) == (1.0, 1.083)                  # one thread left by the host's other work
    assert after((0, 0), cap=0, busy=0.0, threads=1) == (1.0, 2.0)
    assert after((0, 0), cap=0, busy=12.0)[0] == after((0, 0), cap=0, busy=12.3)[0] == 3.0       # none left: half a one, never 0
    assert after((4, 4), busy=5.0, mine=3.0) == after((4, 4)) == (0.0, 0.667)        # the young ones already use some of theirs
    assert after((0, 0), busy=1.0, mine=1.2)[0] == 0.0               # two counters read a moment apart


@pytest.mark.parametrize("capacity", [None, {}, {"cpu": None}, {"cpu": {"threads": 4}}, {"cpu": {
    "threads": 0, "busy": 0, "sandboxes": 0}}, {"cpu": {"threads": "x", "busy": 0, "sandboxes": 0}}])
def test_a_host_that_does_not_say_is_not_judged(capacity):
    assert hostcpu.after({"name": "h", "capacity": capacity}, (0, 0), 1) is None and not hostcpu.known({"capacity": capacity})


def test_the_meter_averages_the_last_minute():
    now = [1000.0]
    m = hostcpu.Meter(12, clock=lambda: now[0])

    def read(at, busy, mine, waiting=None):
        now[0] = 1000.0 + at
        return m.read(busy, {"usage_usec": int(mine * 1e6), **({} if waiting is None else {"waiting_usec": int(waiting * 1e6)})})
    assert read(0, 500, 100, 7) is None and read(0.5, 502, 101, 7) is None           # nothing to compare with yet, or too near
    assert read(10, 580, 160, 9.5) == {"threads": 12, "busy": 8.0, "sandboxes": 6.0, "waiting": 0.25}
    for k in range(2, 14):
        got = read(10 * k, 580 + 20 * (k - 1), 160, 9.5)
    assert got == {"threads": 12, "busy": 2.0, "sandboxes": 0.0, "waiting": 0.0}  # the busy ten seconds left the window
    assert read(135, 830, 160)["waiting"] is None                    # a kernel that does not count it
    assert read(140, 700, 5) is None                                 # the vmm began again: its counters too
    assert read(150, 720, 15)["sandboxes"] == 1.0
    assert m.read(None, {"usage_usec": 1}) is None and m.read(1.0, None) is None and read(170, 800, 20) is None
    for at in (185, 200, 215, 230):                                  # reports 15 s apart, 4 CPUs busy between the first two
        got = read(at, 860, 80)
    assert (got["busy"], got["sandboxes"]) == (1.0, 1.0)             # of the minute, not of the last fifteen seconds


def test_waiting_is_a_part_of_the_time():
    now = [0.0]
    m = hostcpu.Meter(4, clock=lambda: now[0])
    m.read(0.0, {"usage_usec": 0, "waiting_usec": 5000000})
    for at, counted, says in ((10.0, 15200000, 1.0), (20.0, 4000000, 0.0)):      # counters read a moment before or after the clock
        now[0] = at
        assert m.read(at, {"usage_usec": int(at), "waiting_usec": counted})["waiting"] == says


def test_the_busy_time_of_a_host_is_read_without_idle_and_waiting(tmp_path):
    f = tmp_path / "stat"
    f.write_text("cpu  100 20 30 5000 700 1 2 3 90 0\ncpu0 1 1 1 1 1 1 1 1 1 1\n")
    assert hostcpu.busy_seconds(str(f)) == pytest.approx(1.56)
    assert hostcpu.busy_seconds(str(tmp_path / "none")) is None and hostcpu.busy_seconds() > 0


def _decide(view_hosts, load=(), warm=(), free=None, vcpus=2, whole=(), ready=()):
    cands = [seam_base.HostCandidate(h["name"], {}, {"rp": {"resources": {"MEMORY_MB": {
        "capacity": (free or {}).get(h["name"], 1000), "used": 0}}}}, dict(warm).get(h["name"], 0)) for h in view_hosts]
    view = seam_base.CloudView(hosts=view_hosts, templates=[], warm={}, load=dict(load), whole_copy=frozenset(whole),
                               template_on=frozenset(ready))
    return DefaultSeam().place(None, seam_base.SizeDecision(vcpus, 4096, 4, "firecracker"), cands, view)


def _place(*a, **kw):
    return _decide(*a, **kw).hosts


def test_the_order_of_hosts():
    a, b, c = _host("a", busy=5, threads=16, cap=8), _host("b"), _host("c", busy=0.2, threads=8, cap=4)
    assert _place([a, b, c]) == ["c", "b", "a"]                      # the least busy
    assert _place([a, b, c], free={"a": 90000}) == ["c", "b", "a"]   # whatever memory is free
    assert _place([a, b, c], ready=("a", "b")) == ["b", "a", "c"]    # where the template is ready, while it gets its CPU there
    assert _place([a, b, c], load={"c": (4, 4)}, ready=("c",)) == ["b", "a", "c"]
    full = {"a": (8, 8), "b": (6, 6), "c": (6, 6)}
    assert _place([a, b, c], load=full) == ["a", "b", "c"]           # none has it: where the least is missing
    assert _place([a, b, c], whole=("c", "b"), ready=("b",)) == ["a", "b", "c"]      # its disk copied: after all that need not
    # and while a core each is left there: the first start on another host takes seconds once, two to a core all it does
    x, y = _host("x", cap=0, busy=4.0), _host("y", cap=0, busy=1.0)
    assert _place([x, y], ready=("x",)) == ["x", "y"] and _place([x, y], ready=("x",), vcpus=3) == ["y", "x"]
    assert _place([x, y], ready=("x",), load={"x": (1, 1)}) == ["y", "x"] and _place([x, y], ready=("y",)) == ["y", "x"]
    assert _place([x, y], ready=("x",), load={"x": (2, 2), "y": (6, 6)}) == ["x", "y"]       # both beyond that: the least busy
    assert _place([x, y], warm={"x": 1}, vcpus=3) == ["y", "x"]      # a warm VM's host is one where the template is ready
    assert _place([a, b, c], whole=("c",), load={"a": (8, 8), "b": (6, 6)}) == ["c", "a", "b"]       # but before one without the CPU
    same = [_host("a"), _host("b"), _host("d")]
    assert _place(same, free={"d": 5000}) == ["d", "a", "b"]         # alike: free memory, then the name
    assert _place([_host("a", busy=2.01), _host("b")], free={"a": 5000}) == ["a", "b"]       # a hundredth of a CPU is alike too
    full = [_host("a", cap=0, busy=11.0), _host("b", cap=0, busy=10.999)]
    assert _place(full, free={"a": 5000}) == ["a", "b"]


def test_one_host_that_does_not_say_or_the_option_off_and_the_order_is_the_old_one():
    a, b, old = _host("a", busy=9), _host("b"), {"name": "c", "capacity": {}}
    free = {"a": 9000, "b": 100, "c": 500}
    assert _place([a, b, old], free=free) == ["a", "c", "b"]
    assert _place([a, b, old], free=free, warm={"b": 1}, ready=("c",), whole=("b",)) == ["b", "a", "c"]
    assert _decide([a, b]).by_cpu and not _decide([a, b, old]).by_cpu        # then creates neither count nor wait (bycpu.py)
    CONF.set_override("place_by_cpu", False, group="seam")
    assert _place([a, b], free=free) == ["a", "b"] and not _decide([a, b]).by_cpu


def test_full_hosts_share_what_comes_next():
    # A and B: 12 threads, a cap of 6; C: 8 and 4. All busy, one more every few minutes: each host's sandboxes use its whole
    # cap, however many they are
    on = {"a": 0, "b": 0, "c": 0}
    for _ in range(16):
        view = []
        for n, threads, cap, other in (("a", 12, 6, 2.1), ("b", 12, 6, 2.0), ("c", 8, 4, 0.1)):
            mine = min(2 * on[n], cap)
            view.append(_host(n, threads, other + mine, mine, cap))
        on[_place(view, load={n: (2 * k, 0) for n, k in on.items()})[0]] += 1
    assert on == {"a": 6, "b": 6, "c": 4}


@pytest.mark.parametrize("net", [True, False])
def test_a_host_has_a_template_ready_by_the_names_of_its_snapshots(net):
    t = {"id": "0123456789abcdef", "extra": {"image_generation": 3}}
    h = {"name": "h", "snapshots": {TemplateStore.snapshot_key(None, t, 2, 4096, net, "fc1.17", "v4"): True}}
    assert hoststate.has_template(h, t["id"], 2, 4096)
    for other in (("0123456889abcdef", 2, 4096), (t["id"], 1, 4096), (t["id"], 2, 409), (t["id"], 12, 4096)):
        assert not hoststate.has_template(h, *other)
    assert not hoststate.has_template({"name": "h"}, t["id"], 2, 4096) and not hoststate.has_template({"snapshots": None}, "", 2, 1)


# -- sandboxes from one snapshot -----------------------------------------------------------------------------------
def _cpu(h, **of):
    """What each host says of its CPUs from now on, as _host() takes it."""
    ctx = context.get_admin_context()
    for name in h["agents"]:
        row = next(x for x in db.host_list(ctx) if x["name"] == name)
        db.host_update(ctx, name, {"capacity": {**row["capacity"], **_host(**of.get(name, {}))["capacity"]}})
    hoststate.forget_up()


def _where(h, snap_id, n):
    return collections.Counter(_start(h, snap_id)[2] for _ in range(n))


def test_eight_from_one_snapshot_share_the_hosts_by_their_cpu(hosts):  # noqa: F811
    s = _snapshot(hosts)                                             # 1 vCPU each
    there = _other(s["host"])
    _copy(hosts)
    _cpu(hosts, **{s["host"]: {"cap": 4}, there: {"cap": 4}})
    on = _where(hosts, s["id"], 8)
    on[s["host"]] += 1                                               # the one it was taken from runs there
    assert sorted(on.values()) == [4, 5]


def test_a_busy_host_of_the_snapshot_gives_its_starts_to_the_copies(hosts):  # noqa: F811
    s = _snapshot(hosts)
    there = _other(s["host"])
    _copy(hosts)
    _cpu(hosts, **{s["host"]: {"busy": 11.5}, there: {}})
    assert _where(hosts, s["id"], 3) == {there: 3}
    _cpu(hosts, **{there: {"busy": 11.5}, s["host"]: {}})
    assert _where(hosts, s["id"], 3) == {s["host"]: 3}


def test_warm_vms_of_its_template_do_not_draw_a_start_from_a_snapshot(hosts, monkeypatch):  # noqa: F811
    s, ctx = _snapshot(hosts), context.get_admin_context()
    _copy(hosts)
    _none_running(hosts)
    for sb in db.sandbox_list(ctx, statuses=["warm"], include_warm=True):
        if sb["host"] == _other(s["host"]):                          # there are some on the snapshot's host alone, of no use to it
            db.sandbox_update(ctx, sb["id"], {"status": "deleted"})
    assert set(db.warm_counts(ctx)) == {(s["host"], s["template_id"], 1, 512)}
    _cpu(hosts, **{s["host"]: {"cap": 0}, _other(s["host"]): {"cap": 0}})
    told, place = [], hosts["conductor"].seam.place
    monkeypatch.setattr(hosts["conductor"].seam, "place", lambda req, size, cands, view: told.extend(
        c.warm for c in cands) or place(req, size, cands, view))
    assert _where(hosts, s["id"], 4) == {"node1": 2, "node2": 2}
    assert told and not any(told)                                    # nor is whatever chooses told of them


@pytest.mark.parametrize("here", ["node1", "node2"])
@pytest.mark.parametrize("how", ["no copy", "off", "one host does not say"])
def test_else_they_stay_on_the_snapshots_host(hosts, how, here):  # noqa: F811
    _full(hosts, _other(here))
    s = _snapshot(hosts)
    _full(hosts, _other(here), False)
    assert s["host"] == here
    if how != "no copy":
        _copy(hosts)
    _cpu(hosts, **{s["host"]: {"busy": 11.5}})
    if how == "off":
        CONF.set_override("place_by_cpu", False, group="seam")
    if how == "one host does not say":
        ctx, name = context.get_admin_context(), _other(s["host"])
        row = next(x for x in db.host_list(ctx) if x["name"] == name)
        db.host_update(ctx, name, {"capacity": {**row["capacity"], "cpu": None}})
    assert _where(hosts, s["id"], 3) == {s["host"]: 3}


def test_a_copy_that_says_no_gives_the_start_back_and_books_nothing(hosts):  # noqa: F811
    s, ctx = _snapshot(hosts), context.get_admin_context()
    there = _other(s["host"])
    _copy(hosts)
    _cpu(hosts, **{s["host"]: {"busy": 11.5}})
    hosts["agents"][there].delete_snapshot(ctx, s["id"])
    assert _where(hosts, s["id"], 2) == {s["host"]: 2} and _rows(s["id"])[there]["status"] == "failed"


def test_a_sandbox_counts_in_full_until_its_host_says_what_it_uses(hosts):  # noqa: F811
    # a host's numbers are averages of a minute and come with its reports; until then one that works looks idle
    assert hostcpu.NEW_S >= hostcpu.WINDOW_S + 2 * CONF.agent.report_interval
    s, ctx = _snapshot(hosts), context.get_admin_context()
    _copy(hosts)
    _none_running(hosts)
    _cpu(hosts, **{s["host"]: {"cap": 0, "busy": 2.0}, _other(s["host"]): {"cap": 0, "busy": 4.0}})
    on = collections.Counter()
    for _ in range(6):                                               # one a minute
        _, body, host = _start(hosts, s["id"])
        on[host] += 1
        db.sandbox_update(ctx, body["sandbox"]["id"], {"claimed_at": db._now() - datetime.timedelta(seconds=60)})
    assert on == {s["host"]: 4, _other(s["host"]): 2}


# -- at the same moment --------------------------------------------------------------------------------------------
def _at_once(h, snap_id, n):
    got, go = [], threading.Barrier(n)

    def one():
        go.wait(20)
        got.append(_start(h, snap_id))
    ts = [threading.Thread(target=one) for _ in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert [g[0] for g in got] == [201] * n
    for g in got:                                                    # the row, its record and its booking say the same
        sb = db.sandbox_get(context.get_admin_context(), g[1]["sandbox"]["id"])
        root = {"node1": "root-1", "node2": "root-2"}[sb["host"]]
        assert sb["decision"]["host"] == sb["host"] == g[2]
        assert root in h["conductor"].placement.get_allocations(sb["id"])["allocations"]
    return collections.Counter(g[2] for g in got)


def _asked(h, monkeypatch, slow_s=0.02):
    """How often Placement is asked, which answers over a network."""
    asked, p = collections.Counter(), h["conductor"].placement
    for name in ("allocation_candidates_grouped", "put_allocations"):
        def call_it(*a, _real=getattr(p, name), _name=name, **kw):
            asked[_name] += 1
            time.sleep(slow_s)
            return _real(*a, **kw)
        monkeypatch.setattr(p, name, call_it)
    return asked


def _none_running(h):
    for sb in db.sandbox_list(context.get_admin_context()):
        assert call(h["app"], "DELETE", f"/v1/sandboxes/{sb['id']}")[0] in (200, 202, 204)


def test_creates_at_the_same_moment_do_not_share_a_host_that_is_too_small_for_all(hosts, monkeypatch):  # noqa: F811
    s = _snapshot(hosts)
    there, c = _other(s["host"]), hosts["conductor"]
    _copy(hosts)
    # all six like the snapshot's host better, and the sandbox it was taken of runs there
    _cpu(hosts, **{s["host"]: {"cap": 4, "busy": 0.0, "threads": 24}, there: {"cap": 3}})
    real, wait, chose = c.scheduler.select, threading.Barrier(6), []

    def together(*a, **kw):
        got = real(*a, **kw)
        chose.append(got[0].host)
        wait.wait(20)                                                # none is recorded before all have chosen
        return got
    monkeypatch.setattr(c.scheduler, "select", together)
    asked = _asked(hosts, monkeypatch, 0)
    assert _at_once(hosts, s["id"], 6) == {s["host"]: 3, there: 3} and chose == [s["host"]] * 6
    assert asked == {"allocation_candidates_grouped": 6, "put_allocations": 6}       # once each, whoever came first


@pytest.mark.parametrize("n", [4, 8])
def test_a_burst_spreads_though_one_host_has_threads_for_all(hosts, monkeypatch, n):  # noqa: F811
    # without a cap each host gives all n what they ask for, but two to a core: chosen by the same count, seven of eight stayed on one
    s = _snapshot(hosts)
    _copy(hosts)
    _none_running(hosts)
    _cpu(hosts, **{s["host"]: {"cap": 0, "busy": 1.8}, _other(s["host"]): {"cap": 0, "busy": 2.0}})
    asked = _asked(hosts, monkeypatch)
    got = _at_once(hosts, s["id"], n)
    assert sum(got.values()) == n and max(got.values()) <= n / 2 + (n > 4)   # on a busy computer one of them gets one more (Record.EXACT)
    assert asked == {"allocation_candidates_grouped": n, "put_allocations": n}


@pytest.mark.parametrize("burst", [False, True])
@pytest.mark.parametrize("own_shares", [True, False])
def test_a_host_that_copies_the_whole_disk_comes_after_those_with_the_cpu(hosts, own_shares, burst):  # noqa: F811
    s, ctx = _snapshot(hosts), context.get_admin_context()
    quick, slow = (s["host"], _other(s["host"])) if own_shares else (_other(s["host"]), s["host"])
    _copy(hosts)
    _none_running(hosts)
    row = next(x for x in db.host_list(ctx) if x["name"] == quick)
    db.host_update(ctx, quick, {"capacity": {**row["capacity"], "shared_disks": True}})
    _cpu(hosts, **{quick: {"cap": 4, "busy": 5.0}, slow: {"cap": 4, "busy": 0.0}})
    assert (_at_once if burst else _where)(hosts, s["id"], 6) == {quick: 4, slow: 2}         # four of 1 vCPU have it there


def test_a_start_from_a_template_does_not_mind_a_host_that_copies_whole_disks(hosts):  # noqa: F811
    ctx = context.get_admin_context()                                # it brings no used disk along
    for r in ("root-1", "root-2"):
        hosts["conductor"].placement.adapter.rps[r]["inv"].update(MEMORY_MB=65536, VCPU=64)
    row = next(x for x in db.host_list(ctx) if x["name"] == "node1")
    db.host_update(ctx, "node1", {"capacity": {**row["capacity"], "shared_disks": True}})
    _cpu(hosts, node1={"cap": 0, "busy": 4.0}, node2={"cap": 0, "busy": 1.0})
    st, b = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "node", "vcpus": 2})
    assert st == 201 and db.sandbox_get(ctx, b["sandbox"]["id"])["host"] == "node2"


def test_a_create_goes_where_its_template_is_ready_or_being_made_ready(hosts):  # noqa: F811
    ctx = context.get_admin_context()
    st, body = call(hosts["app"], "POST", "/v1/templates", {
        "name": "seldom", "engine": "fake", "vcpus": 1, "memory_mb": 512, "local_path": str(hosts["tdir"]), "visibility": "public",
        "warm": 0}, roles=ADMIN)
    assert st == 201, body
    tid = body["template"]["id"]

    def where():
        st, body = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "seldom"})
        assert st == 201, body
        host = db.sandbox_get(ctx, body["sandbox"]["id"])["host"]
        assert call(hosts["app"], "DELETE", f"/v1/sandboxes/{body['sandbox']['id']}")[0] in (200, 202, 204)
        return host
    _cpu(hosts, node1={"busy": 3.0}, node2={"busy": 0.5})
    assert where() == "node2"                                        # the least busy one
    ready = {TemplateStore.snapshot_key(None, {"id": tid}, 1, 512, True, "fc1", "v4"): True}
    db.host_update(ctx, "node1", {"snapshots": ready})
    assert where() == "node1"
    db.host_update(ctx, "node1", {"snapshots": {}})
    assert where() == "node2"
    db.sandbox_create(ctx, {"id": "first-one", "project_id": None, "template_id": tid, "engine": "fake", "host": "node1",
                            "vcpus": 1, "memory_mb": 512, "disk_gb": 0, "status": "building"})
    assert where() == "node1"                                        # its first warm VM is being built there
    _cpu(hosts, node1={"busy": 0.5}, node2={"busy": 3.0})
    db.host_update(ctx, "node2", {"snapshots": ready})
    assert where() == "node1"                                        # which is as good as ready: so the least busy one again


@pytest.mark.parametrize("why", ["one host", "a remote seam"])
def test_with_nothing_to_choose_it_neither_counts_nor_waits(hosts, monkeypatch, why):  # noqa: F811
    s, c = _snapshot(hosts), hosts["conductor"]
    if why == "a remote seam":                                       # its order is its own: no CPU of ours changes it
        _copy(hosts)
        real_place = c.scheduler.seam.place
        monkeypatch.setattr(c.scheduler.seam, "place", lambda *a: seam_base.PlaceDecision(
            sorted(real_place(*a).hosts, key=lambda h: h != s["host"]), "its own"))
    _cpu(hosts, **{s["host"]: {"cap": 1, "busy": 11.5}, _other(s["host"]): {}})
    real, asked, counts = db.sandbox_place, [], []

    def place(ctx, values, on, new_since=None, fits=None, **kw):
        asked.append((on, fits))
        return real(ctx, values, on, new_since, fits, **kw)
    monkeypatch.setattr(db, "sandbox_place", place)
    monkeypatch.setattr(db, "host_vcpus", lambda *a, **kw: counts.append(1) or {})
    st, body, host = _start(hosts, s["id"])
    assert (st, host, asked) == (201, s["host"], [([s["host"]], None)]) and len(counts) == (why != "one host")
    assert c.placement.get_allocations(body["sandbox"]["id"])["allocations"]


def test_it_does_not_look_for_ever(hosts, monkeypatch):  # noqa: F811
    s, real, n = _snapshot(hosts), db.sandbox_place, []
    _copy(hosts)
    _cpu(hosts)

    def always_another(ctx, values, on, new, fits, **kw):            # wherever it looks, ten more just came
        def more(host, load):
            n.append(host)
            return fits(host, {host: (10 * len(n), 10 * len(n))})
        assert len(n) < 100
        return real(ctx, values, on, new, more, **kw)
    monkeypatch.setattr(db, "sandbox_place", always_another)
    assert _start(hosts, s["id"])[0] == 201 and len(n) == bycpu.Record.ROUNDS + 1 and set(n) == {"node1", "node2"}


@pytest.mark.parametrize("more,looks", [(1, bycpu.Record.EXACT + 1), (2, bycpu.Record.ROUNDS + 1)])
def test_after_a_few_looks_one_more_than_on_the_best_host_will_do(monkeypatch, more, looks):
    # wherever it looks, there are by then so many more like it than on the other one, which is as good otherwise
    seen = []

    def place(ctx, values, on, new, fits, **kw):
        seen.append(on[0])
        load = {h: (4 + 2 * more, 4 + 2 * more) if h == on[0] else (4, 4) for h in "ab"}
        return {"host": on[0]} if fits(on[0], load) else None
    monkeypatch.setattr(db, "sandbox_place", place)
    r = bycpu.Record(None, seam_base.CloudView(hosts=[_host("a", cap=0), _host("b", cap=0)], templates=[], warm={}, load={}),
                     {"id": "s", "vcpus": 2})
    r.by_cpu = True
    r.on(["a", "b"])
    assert len(seen) == looks and seen[:3] == ["a", "b", "a"]


def _record(monkeypatch, view_hosts, held, load=None, vcpus=2, whole=(), ready=(), came=True):
    """A Record of one create, and what it asks of a database in which other creates hold the rows of `held` until it waits.
    `came`: they are there then; False: they only wrote to the host's row, as its report does."""
    asked = []

    def place(ctx, values, on, new_since=None, fits=None, move=False, wait=False):
        host = on[0] if wait or fits is None else next((h for h in on if h not in held), None)
        asked.append((list(on), wait))
        if wait and host in held:                                    # the one that held it is through, and there
            held.remove(host)
            if came:
                now[host] = tuple(n + vcpus for n in now.get(host, (0, 0)))
        if host is None or (fits is not None and not fits(host, dict(now))):
            return None
        return {"host": host}
    now = dict(load or {})
    monkeypatch.setattr(db, "sandbox_place", place)
    view = seam_base.CloudView(hosts=view_hosts, templates=[], warm={}, load=dict(now), whole_copy=frozenset(whole),
                               template_on=frozenset(ready))
    r = bycpu.Record(None, view, {"id": "s", "vcpus": vcpus})
    r.by_cpu = True
    return r, asked


def test_a_host_where_another_is_being_recorded_is_passed_over(monkeypatch):
    abc = [_host(n, cap=0, busy=b) for n, b in (("a", 1.0), ("b", 1.5), ("c", 2.0))]
    r, asked = _record(monkeypatch, abc, {"a"})
    assert r.on(["a", "b", "c"]) == "b" and asked == [(["a", "b", "c"], False)]
    r, asked = _record(monkeypatch, abc, {"a", "b"})
    assert r.on(["a", "b", "c"]) == "c" and len(asked) == 1
    # not to one that is worse than the best with one more there: it waits for that one
    r, asked = _record(monkeypatch, [abc[0], _host("b", cap=0, busy=9.0)], {"a"})
    assert r.on(["a", "b"]) == "a" and asked == [(["a"], False), (["a"], True)]
    r, asked = _record(monkeypatch, [abc[0], _host("b", cap=1)], {"a"})
    assert r.on(["a", "b"]) == "a" and asked[-1] == (["a"], True)


def test_the_one_it_passes_over_counts_as_there_when_it_decides(monkeypatch):
    # somebody came to "b" after the count, somebody is being recorded on "a": with that one "a" is no better, so one look does
    r, asked = _record(monkeypatch, [_host("a", cap=0, busy=1.0), _host("b", cap=0, busy=1.5)], {"a"})
    r.view.load = {"b": (0, 0)}
    real = db.sandbox_place
    monkeypatch.setattr(db, "sandbox_place", lambda ctx, v, on, new, fits, **kw: real(
        ctx, v, on, new, lambda h, _: fits(h, {"b": (1, 1)}), **kw))
    assert r.on(["a", "b"]) == "b" and asked == [(["a", "b"], False)]


def test_with_one_host_it_locks_nothing(monkeypatch):
    r, asked = _record(monkeypatch, [_host("a", cap=0)], {"a"})
    looks = []
    real = db.sandbox_place
    monkeypatch.setattr(db, "sandbox_place", lambda ctx, v, on, new=None, fits=None, **kw: looks.append(fits) or real(
        ctx, v, on, new, fits, **kw))
    assert r.by_cpu and r.on(["a"]) == "a" and looks == [None] and asked == [(["a"], False)]


def test_a_wait_is_shorter_than_a_cpu_it_lacks_or_a_whole_disk(monkeypatch):
    # "b" has the CPU for this one and for no other after it, "a" for none: with one more on "b" they are alike
    a, b = _host("a", cap=4, busy=0.0, threads=24), _host("b", cap=3)
    r, asked = _record(monkeypatch, [a, b], {"b"}, {"a": (4, 4), "b": (1, 1)}, vcpus=1)
    assert r.on(["b", "a"]) == "b" and asked == [(["b"], False), (["b"], True)]
    # none has it: then the other will do, if it is no worse than this one with one more
    r, asked = _record(monkeypatch, [a, b], {"b"}, {"a": (5, 5), "b": (3, 3)}, vcpus=1)
    assert r.on(["b", "a"]) == "a" and len(asked) == 1
    for load in ({"b": (1, 1)}, {"a": (6, 6), "b": (3, 3)}):         # "a" would do, but copies the whole disk for each start
        r, asked = _record(monkeypatch, [a, b], {"b"}, load, vcpus=1, whole=("a",))
        assert r.on(["b", "a"]) == "b" and asked[-1] == (["b"], True)
    r, asked = _record(monkeypatch, [a, b], {"b"}, {}, vcpus=1, whole=("a", "b"))
    assert r.on(["b", "a"]) == "a"


def test_a_wait_is_shorter_than_a_template_that_is_not_ready(monkeypatch):
    a, b = _host("a", cap=0, busy=1.0), _host("b", cap=0, busy=1.0)
    r, asked = _record(monkeypatch, [a, b], {"a"}, ready=("a",))
    assert r.on(["a", "b"]) == "a" and asked == [(["a"], False), (["a"], True)]
    # but not than two to a core there: with one more on "a" it would come to that
    r, asked = _record(monkeypatch, [a, b], {"a"}, {"a": (2, 2)}, ready=("a",))
    assert r.on(["a", "b"]) == "b" and len(asked) == 1


def test_when_all_are_held_it_waits_at_any_of_them(monkeypatch):
    at = collections.Counter()
    for _ in range(80):
        r, asked = _record(monkeypatch, [_host(n, cap=0) for n in "abcd"], set("abcd"))
        host = r.on(list("abcd"))
        assert [w for _, w in asked] == [False, True] and asked[0][0] == list("abcd") and asked[1][0] == [host]
        at[host] += 1
    assert set(at) == set("abcd") and max(at.values()) < 45


def test_a_host_that_filled_up_meanwhile_is_left_for_one_that_is_better_now(monkeypatch):
    ab = [_host("a", cap=0, busy=1.0), _host("b", cap=0, busy=2.0)]
    now = {"a": (8, 8)}

    def by_then(real):
        monkeypatch.setattr(db, "sandbox_place", lambda ctx, v, on, new, fits, **kw: real(
            ctx, v, on, new, lambda h, _: fits(h, now), **kw))
    r, asked = _record(monkeypatch, ab, set())
    by_then(db.sandbox_place)
    assert r.on(["a", "b"]) == "b" and [on[0] for on, _ in asked] == ["a", "b"]
    # while nobody came the seam's first stays, though another is less busy: what was read a moment ago still holds
    now.clear()
    r, asked = _record(monkeypatch, ab[::-1], set())
    by_then(db.sandbox_place)
    assert r.on(["b", "a"]) == "b" and len(asked) == 1
    now["a"] = (8, 8)
    # and one that filled up but is still the best is kept, without another look
    r, asked = _record(monkeypatch, [ab[0], _host("b", cap=0, busy=11.0)], set())
    by_then(db.sandbox_place)
    assert r.on(["a", "b"]) == "a" and len(asked) == 1


def _by_then(monkeypatch, now):
    """What those who came since the look have there, once its row is locked."""
    real = db.sandbox_place
    monkeypatch.setattr(db, "sandbox_place", lambda ctx, v, on, new, fits, **kw: real(ctx, v, on, new, lambda h, _: fits(h, now), **kw))


@pytest.mark.parametrize("order", ["ab", "ba", "a"])
@pytest.mark.parametrize("by_cpu", [True, False])
def test_with_cpu_it_goes_only_where_it_does_not_lack_it_by_then(monkeypatch, order, by_cpu):
    # "a" has 3 CPUs left, for one of 2 vCPUs, and "b" none. `by_cpu` False: the order is another seam's
    ab = [_host("a", cap=0, busy=9.0), _host("b", cap=0, busy=11.5)]

    def on(held=(), now=None, **kw):
        monkeypatch.undo()
        r, asked = _record(monkeypatch, ab, set(held), now, **kw)
        r.by_cpu = by_cpu
        monkeypatch.setattr(db, "host_vcpus", lambda *a, **kw: dict(now or {}))
        if len(order) == 1:                                          # then nobody has looked before
            r.view.load = {}
        return r, asked
    r, asked = on()
    assert r.on(list(order), with_cpu=True) == "a" and asked == [(["a"], False)]
    r, asked = on(now={"a": (2, 2)})
    assert r.on(list(order), with_cpu=True) is None and asked == []
    r, asked = on()                                                  # another create went there since it looked
    _by_then(monkeypatch, {"a": (2, 2)})
    assert r.on(list(order), with_cpu=True) is None and asked == [(["a"], False)]
    r, asked = on("a")                                               # or is being recorded there: it waits, then sees it
    assert r.on(list(order), with_cpu=True) is None and asked == [(["a"], False), (["a"], True)]
    r, asked = on("a", came=False)                                   # and that was only the host's report
    assert r.on(list(order), with_cpu=True) == "a" and asked == [(["a"], False), (["a"], True)]


def test_with_cpu_it_takes_the_better_of_those_that_have_it(monkeypatch):
    abc = [_host("a", cap=0, busy=9.0), _host("b", cap=0, busy=3.0), _host("c", cap=0, busy=11.5)]
    r, asked = _record(monkeypatch, abc, {"b"})
    assert r.on(["b", "a", "c"], with_cpu=True) == "b" and asked[-1] == (["b"], True)      # worth the wait: a core of its own
    r, asked = _record(monkeypatch, abc, set())
    _by_then(monkeypatch, {"b": (12, 12)})                           # that one filled up since
    assert r.on(["b", "a", "c"], with_cpu=True) == "a" and [on for on, _ in asked] == [["b"], ["a"]]
    # another seam's order is kept: it waits for the first that has it, though "b" is free and less busy
    monkeypatch.undo()
    r, asked = _record(monkeypatch, abc, {"a"}, came=False)
    r.by_cpu = False
    assert r.on(["c", "a", "b"], with_cpu=True) == "a" and asked == [(["a"], False), (["a"], True)]


def test_a_host_that_does_not_say_is_not_taken_for_one_without_the_cpu(monkeypatch):
    r, _ = _record(monkeypatch, [_host("a", cap=0, busy=11.5), {**_host("b"), "capacity": {}}], set())
    assert (r._has_cpu("a"), r._has_cpu("b")) == (False, True)


@pytest.mark.parametrize("last,goes", [(8, "a"), (40, None)])
def test_with_cpu_it_does_not_look_for_ever_either(monkeypatch, last, goes):
    looks = []

    def place(ctx, values, on, new, fits, **kw):                     # wherever it looks others just came, and the other is better
        looks.append(on[0])
        n = last if len(looks) > bycpu.Record.ROUNDS else 8
        return {"host": on[0]} if fits(on[0], {on[0]: (n, n)}) else None
    monkeypatch.setattr(db, "sandbox_place", place)
    r = bycpu.Record(None, seam_base.CloudView(hosts=[_host(n, threads=24, cap=0) for n in "ab"], templates=[], warm={}, load={}),
                     {"id": "s", "vcpus": 2})
    r.by_cpu = True
    assert r.on(["a", "b"], with_cpu=True) == goes and len(looks) == bycpu.Record.ROUNDS + 1


@pytest.mark.parametrize("refused", [1, 2])
def test_a_refused_booking_takes_the_row_along(hosts, monkeypatch, refused):  # noqa: F811
    s, c, ctx = _snapshot(hosts), hosts["conductor"], context.get_admin_context()
    _copy(hosts)
    _cpu(hosts)
    real, asked, before = c.placement.put_allocations, [], {x["id"] for x in db.sandbox_list(ctx)}

    def full(sid, allocs, *a, **kw):
        asked.append((db.sandbox_get(ctx, sid)["host"], next(iter({"root-1": "node1", "root-2": "node2"}[r] for r in allocs if r in (
            "root-1", "root-2")))))
        if len(asked) <= refused:
            raise pclient.PlacementError("the test says it is full")
        return real(sid, allocs, *a, **kw)
    monkeypatch.setattr(c.placement, "put_allocations", full)
    if refused == 2:
        real_starts = c._copies_that_start
        monkeypatch.setattr(c, "_copies_that_start", lambda *a: (real_starts(*a), set())[1])
    st, body, host = _start(hosts, s["id"])
    assert all(row == booked for row, booked in asked) and {row for row, _ in asked} == {"node1", "node2"}
    if refused == 1:
        assert st == 201 and host == asked[1][0]
    else:                                                            # none takes it: as if it had never been
        assert st == 503 and {x["id"] for x in db.sandbox_list(ctx)} == before


def test_a_host_that_refused_is_not_asked_again_wherever_it_was_in_the_order():
    c, asked = ConductorManager.__new__(ConductorManager), []

    def put(sid, allocations, *a):
        asked.append(allocations)
        if len(asked) < 3:
            raise pclient.PlacementError("full")
    c.placement = types.SimpleNamespace(put_allocations=put)
    c.scheduler = types.SimpleNamespace(select=lambda *a, **kw: [
        types.SimpleNamespace(host=h, allocation_request={"allocations": h}) for h in "abc"])
    rules = []
    second = types.SimpleNamespace(on=lambda order, with_cpu: (rules.append(with_cpu), order[:2][-1])[1])    # others came to the first
    assert c._allocate(None, "s", None, None, None, "p", "u", record=second)[0] == "a" and asked == ["b", "c", "a"]
    asked.clear()
    assert c._allocate(None, "s", None, None, None, "p", "u", record=second, with_cpu=True)[0] == "a"
    assert rules == [False] * 3 + [True] * 3                         # only where its CPU is: the next one too


def test_one_deleted_while_it_looks_for_a_host_starts_nowhere(hosts, monkeypatch):  # noqa: F811
    s, c, ctx = _snapshot(hosts), hosts["conductor"], context.get_admin_context()
    _copy(hosts)
    _cpu(hosts)
    ids = []

    def deleted_meanwhile(sid, *a, **kw):
        ids.append(sid)
        c.delete_sandbox(ctx, sid)
        raise pclient.PlacementError("the test says it is full")
    monkeypatch.setattr(c.placement, "put_allocations", deleted_meanwhile)
    st, body, _ = _start(hosts, s["id"])
    assert st == 409 and len(ids) == 1 and db.sandbox_get(ctx, ids[0], include_deleted=True)["status"] == "deleted", body


def test_a_copy_that_ends_up_nowhere_leaves_no_booking(hosts, monkeypatch):  # noqa: F811
    # booked on the copy's host, which then says no, while the snapshot's own takes no more
    s, c, ctx = _snapshot(hosts), hosts["conductor"], context.get_admin_context()
    there = _other(s["host"])
    _copy(hosts)
    _cpu(hosts)
    _full(hosts, s["host"])
    before, ids, real = {x["id"] for x in db.sandbox_list(ctx)}, [], c.placement.put_allocations
    monkeypatch.setattr(c.placement, "put_allocations", lambda sid, *a, **kw: (ids.append(sid), real(sid, *a, **kw))[1])
    hosts["agents"][there].delete_snapshot(ctx, s["id"])
    assert _start(hosts, s["id"])[0] == 503 and len(set(ids)) == 1
    assert not c.placement.get_allocations(ids[0]).get("allocations") and {x["id"] for x in db.sandbox_list(ctx)} == before


def test_the_hosts_row_is_locked_before_its_sandboxes_are_counted(monkeypatch):
    # MariaDB's part, which SQLite does not run (tools/check_place_concurrency.py runs it)
    import contextlib

    from sqlalchemy.dialects import mysql
    said = []

    class Session:
        class bind:
            dialect = mysql.dialect()

        def execute(self, st, params):
            said.append((" ".join(str(st.compile(dialect=mysql.dialect())).split()), params))
            return self

        def first(self):
            name = said[-1][1]["name"]
            return None if name in held and "SKIP LOCKED" in said[-1][0] else (name,)

        def all(self):
            return [("h1", 4, 2), ("h2", 3, 0)]
    monkeypatch.setattr(db, "_main", type("M", (), {"writer": type("W", (), {"using": staticmethod(
        lambda ctx: contextlib.nullcontext(Session()))})}))
    since = datetime.datetime(2026, 1, 1)

    def place(**kw):
        said.clear()
        asked = []
        assert db.sandbox_place(None, {"id": "s"}, ["h1", "h2"], since, lambda h, load: asked.append((h, load)), **kw) is None
        return asked, [p.get("name") for _, p in said]
    held, both = set(), {"h1": (4, 2), "h2": (3, 0)}
    assert place() == ([("h1", both)], ["h1", None])                 # the first that is free, then what runs everywhere
    assert said[0][0] == "SELECT hosts.name FROM hosts WHERE hosts.name = %s FOR UPDATE SKIP LOCKED"
    assert "sum(sandboxes.vcpus)" in said[1][0] and "FOR UPDATE" not in said[1][0] and said[1][1] == {"new_since": since, "but": "s"}
    held = {"h1"}
    assert place() == ([("h2", both)], ["h1", "h2", None])
    assert place(wait=True) == ([("h1", both)], ["h1", None]) and said[0][0].endswith("WHERE hosts.name = %s FOR UPDATE")
    held = {"h1", "h2"}
    assert place() == ([], ["h1", "h2"])                             # all held: nothing counted, nothing written


def test_a_full_host_that_is_the_only_one_is_chosen_once(hosts, monkeypatch):  # noqa: F811
    s, c = _snapshot(hosts), hosts["conductor"]                      # no copy: it can start nowhere else
    _cpu(hosts, **{s["host"]: {"busy": 11.5}})
    real, calls = c._allocate, []
    monkeypatch.setattr(c, "_allocate", lambda *a, **kw: (calls.append(1), real(*a, **kw))[1])
    assert _start(hosts, s["id"])[2] == s["host"] and len(calls) == 1


def test_more_at_once_than_there_is_cpu_for_are_shared_evenly(hosts, monkeypatch):  # noqa: F811
    s = _snapshot(hosts)
    _copy(hosts)
    _none_running(hosts)
    _cpu(hosts, **{s["host"]: {"cap": 2}, _other(s["host"]): {"cap": 2}})        # 4 CPUs for 8
    asked = _asked(hosts, monkeypatch)
    got = _at_once(hosts, s["id"], 8)
    assert sum(got.values()) == 8 and max(got.values()) <= 5         # as above
    assert asked == {"allocation_candidates_grouped": 8, "put_allocations": 8}


def test_a_host_nobody_offers_that_does_not_say_leaves_the_old_order(hosts):  # noqa: F811
    # an agent of an older version, or a vmm not restarted yet, on a host that cannot take the sandbox
    ctx, fp = context.get_admin_context(), hosts["conductor"].placement.adapter
    for r, memory in (("root-1", 8192), ("root-2", 65536)):
        fp.rps[r]["inv"].update(MEMORY_MB=memory, VCPU=64)
    for i in range(10):
        db.sandbox_create(ctx, {"id": f"busy-{i}", "project_id": "p2", "user_id": "u", "template_id": "x", "engine": "fake",
                                "host": "node1", "vcpus": 2, "memory_mb": 1, "disk_gb": 0, "status": "running"})
    _cpu(hosts, node1={"busy": 8.0, "mine": 6.0}, node2={"busy": 2.5})
    db.host_upsert(ctx, "node3", {"engines": ["firecracker"], "capacity": {}})
    db.host_update(ctx, "node3", {"last_seen": db._now()})
    for _ in range(3):
        st, b = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "node", "vcpus": 2})
        assert st == 201 and db.sandbox_get(ctx, b["sandbox"]["id"])["host"] == "node2"


def test_who_is_counted(hosts):  # noqa: F811
    ctx, now = context.get_admin_context(), datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, microsecond=0)
    t = db.template_list(ctx)[0]["id"]
    for host in ("x1", "x2", "x3"):
        db.host_upsert(ctx, host, {"engines": ["fake"], "capacity": {}, "disabled": True})
    for i, (host, vcpus, status, project, ago) in enumerate([
            ("x1", 2, "running", "p", 600), ("x1", 1, "building", "p", 1), ("x1", 4, "claiming", "p", 1), ("x1", 8, "paused", "p", 1),
            ("x1", 8, "suspended", "p", 1), ("x1", 8, "warm", None, 1), ("x1", 8, "building", None, 1), ("x2", 3, "running", "p", 1),
            ("x2", 8, "deleted", "p", 1)]):
        db.sandbox_create(ctx, {"id": f"s{i}", "template_id": t, "engine": "fake", "host": host, "vcpus": vcpus, "memory_mb": 1,
                                "disk_gb": 1, "status": status, "project_id": project,
                                "claimed_at": now - datetime.timedelta(seconds=ago)})

    def count():
        got = db.host_vcpus(ctx, now - datetime.timedelta(seconds=90))
        return {h: got[h] for h in got if h.startswith("x")}
    assert count() == {"x1": (7, 5), "x2": (3, 3)}
    assert db.host_vcpus(ctx, now - datetime.timedelta(seconds=90), but="s0")["x1"] == (5, 5)
    asked = []

    def place(sid, host, answer, **kw):
        def fits(h, load):
            assert h == host
            asked.append(load.get(host, (0, 0)))
            return answer
        return db.sandbox_place(ctx, {"id": sid, "template_id": t, "engine": "fake", "vcpus": 1, "memory_mb": 1,
                                      "disk_gb": 1, "status": "building", "project_id": "p", "claimed_at": now, "metadata": {
                                          "a": "b"}, "decision": {"why": "x"}}, [host, "x9"], now - datetime.timedelta(seconds=90),
                                fits, **kw)
    assert place("n1", "x1", False) is None and count()["x1"] == (7, 5)        # nothing written
    assert place("n1", "x1", True)["metadata"] == {"a": "b"} and count()["x1"] == (8, 6)
    assert place("n2", "x3", True)["host"] == "x3" and asked == [(7, 5), (7, 5), (0, 0)]
    # moved, itself not counted where it is or goes
    assert place("n1", "x2", False, move=True) is None and count() == {"x1": (8, 6), "x2": (3, 3), "x3": (1, 1)}
    got = place("n1", "x2", True, move=True)
    assert got["host"] == "x2" and got["decision"] == {"why": "x", "host": "x2"}
    assert count() == {"x1": (7, 5), "x2": (4, 4), "x3": (1, 1)}
    assert place("n1", "x2", True, move=True) and asked[-1] == (3, 3)
    db.sandbox_update(ctx, "n1", {"status": "running"})
    with pytest.raises(exception.SandboxDestroyed):
        place("n1", "x1", True, move=True)
    assert not db.sandbox_unplace(ctx, "n1") and db.sandbox_unplace(ctx, "n2") and "x3" not in count()


def test_the_metrics_say_it(hosts):  # noqa: F811
    _cpu(hosts, node1={"busy": 8.0, "mine": 6.0})
    ctx = context.get_admin_context()
    row = next(x for x in db.host_list(ctx) if x["name"] == "node2")

    def text(cpu, **kw):
        db.host_update(ctx, "node2", {"capacity": {**row["capacity"], "cpu": cpu, **kw}})
        got = call(hosts["app"], "GET", "/v1/metrics", roles=ADMIN)
        assert got[0] == 200
        return got[1] if isinstance(got[1], str) else str(got[1])
    now = text(None)
    assert 'sandredu_host_cpu{host="node1",of="busy"} 8.0' in now and 'sandredu_host_cpu_waiting{host="node1"} 0.0' in now
    assert 'sandredu_host_cpu{host="node2"' not in now
    for cpu in ({"threads": 4, "busy": 1.0, "sandboxes": 0.5, "waiting": None}, {"threads": 4, "busy": 1.0, "sandboxes": 0.5}):
        now = text(cpu)                                              # a kernel that does not count it; an agent from before
        assert 'sandredu_host_cpu{host="node2",of="busy"} 1.0' in now and 'sandredu_host_cpu_waiting{host="node2"}' not in now
    for weight, cap, says in ((10, "max 100000", 1), (0, "max 100000", 1), (None, "600000 100000", 1), (None, "max 100000", 0),
                              (None, None, None)):
        now = text(cpu, sandboxes_cpu_weight=weight, sandboxes_cpu_max=cap)
        assert re.findall(r'sandredu_host_cpu_gives_way{host="node2"} (\d)', now) == ([] if says is None else [str(says)])
    db.host_update(ctx, "node1", {"last_seen": row["last_seen"] - datetime.timedelta(hours=1)})      # down: nothing old of it
    now = text(cpu)
    assert 'sandredu_host_up{host="node1"} 0' in now and not re.search(r'sandredu_host_cpu\w*{host="node1"', now)
    del row["capacity"]["sandboxes_cpu_weight"]                      # an agent from before the weight does not say
    assert 'sandredu_host_cpu_gives_way{host="node2"}' not in text(cpu, sandboxes_cpu_max="max 100000")


def test_a_second_look_leaves_out_what_it_recorded_itself(hosts):  # noqa: F811
    # a copy that said no when asked, and may say yes a moment later: its host is not fuller for having been chosen
    _cpu(hosts)
    ctx = context.get_admin_context()
    view = hosts["conductor"].view(ctx)
    r = bycpu.Record(ctx, view, {"id": "s1", "template_id": "t", "engine": "fake", "vcpus": 2, "memory_mb": 1, "disk_gb": 1,
                                 "status": "building", "project_id": "p", "claimed_at": db._now(), "decision": {}})
    r.look()
    r.by_cpu = True
    assert r.on(["node1", "node2"]) == r.row["host"] == "node1" and view.load == {}
    r.look()
    assert view.load == {} and db.host_vcpus(ctx, db._now() - datetime.timedelta(seconds=90)) == {"node1": (2, 2)}
    r.drop()
    assert db.host_vcpus(ctx, db._now() - datetime.timedelta(seconds=90)) == {}


# -- warm VMs ------------------------------------------------------------------------------------------------------
def _busy(host, n, vcpus=2):
    ctx = context.get_admin_context()
    for i in range(n):
        db.sandbox_create(ctx, {"id": f"busy-{host}-{i}", "project_id": "p2", "user_id": "u", "template_id": "x", "engine": "fake",
                                "host": host, "vcpus": vcpus, "memory_mb": 1, "disk_gb": 0, "status": "running"})


def _warm_creates(h, n):
    out = []
    for _ in range(n):
        st, body = call(h["app"], "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 201, body
        sb = db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])
        out.append((sb["host"], sb["decision"]["path"]))
    return out


def test_a_warm_vm_is_taken_where_the_sandbox_gets_its_cpu_while_there_is_one(hosts):  # noqa: F811
    _busy("node1", 3)
    _cpu(hosts, node1={"busy": 8.0, "mine": 6.0})
    assert _warm_creates(hosts, 2) == [("node2", "warm")] * 2        # two warm VMs on each
    assert _warm_creates(hosts, 1) == [("node1", "warm")]            # none there any more: a busy host's beats a cold start


def test_warm_claims_see_the_ones_before_them(hosts):  # noqa: F811
    # what this process read of the hosts is seconds old; what runs there is read by each claim
    _cpu(hosts)
    first, second = _warm_creates(hosts, 2)
    assert {first[0], second[0]} == {"node1", "node2"} and first[1] == second[1] == "warm"


def test_the_order_of_a_warm_claim(monkeypatch):
    rows, abc = {"a": _host("a", busy=9.0, mine=6.0), "b": _host("b"), "c": _host("c", busy=3.0)}, {"a", "b", "c"}
    monkeypatch.setattr(hoststate, "_CPU", rows)
    order = hoststate.by_cpu(["a", "b", "c"], 1)
    assert order({"a": (6, 0)}, abc) == ["b", "c", "a"] and order({"a": (6, 0)}, {"a", "c", "x"}) == ["c", "a"]
    assert order({"a": (6, 0), "b": (2, 2)}, abc) == ["c", "b", "a"]         # what is claimed since counts
    assert order({"a": (8, 0), "b": (9, 9), "c": (10, 10)}, abc) == ["a", "b", "c"]
    same = hoststate.by_cpu(["b", "b2"], 2)
    assert same is None                                              # one that does not say
    rows["b2"] = _host("b2")
    same = hoststate.by_cpu(["b", "b2"], 2)
    assert {tuple(same({}, {"b", "b2"})) for _ in range(60)} == {("b", "b2"), ("b2", "b")}   # alike: by chance
    # for a claim that shares its host: any of those that give it all its CPU, before those that do not
    assert {tuple(order({"a": (6, 0)}, abc, True)) for _ in range(60)} == {("b", "c", "a"), ("c", "b", "a")}
    assert hoststate.by_cpu(["a"], 1) is None and hoststate.by_cpu(None, 1) is None and hoststate.by_cpu([], 1) is None
    CONF.set_override("place_by_cpu", False, group="seam")
    assert hoststate.by_cpu(["a", "b"], 1) is None


def test_a_warm_vm_stays_on_a_host_without_the_cpu_while_another_has_it(monkeypatch):
    # "a": 6 CPUs for its sandboxes, 6 vCPUs there; one more vCPU is a sixth too much, two are a third
    monkeypatch.setattr(hoststate, "_CPU", {"a": _host("a", busy=9.0, mine=6.0), "b": _host("b")})
    one, two = hoststate.by_cpu(["a", "b"], 1), hoststate.by_cpu(["a", "b"], 2)
    assert one({"a": (6, 0)}, {"a"}) == ["a"] and one.left == set()
    assert two({"a": (6, 0)}, {"a"}) == [] and two.left == {"a"} and two({"a": (6, 0)}, {"a"}, True) == [] and two.left == {"a"}
    assert two({"a": (6, 0)}, {"a", "b"}) == ["b"] and two({"a": (6, 0)}, {"b"}) == ["b"] and two.left == set()
    # nowhere better: there it is; and when the create asks for it
    assert two({"a": (6, 0), "b": (6, 6)}, {"a"}) == ["a"] and two.left == set()
    asked = hoststate.by_cpu(["a", "b"], 2, anywhere=True)
    assert asked({"a": (6, 0)}, {"a"}) == ["a"] and asked.left == set()


def _busy_host_with_the_warm_vms(h):
    """node1 lacks the CPU for one more and has two warm VMs; node2 has the CPU and the template ready, and none left."""
    _report(h)
    _busy("node1", 4)                                                # 8 vCPUs, for which its sandboxes have 6 CPUs
    _cpu(h, node1={"busy": 8.0, "mine": 6.0})
    assert _warm_creates(h, 2) == [("node2", "warm")] * 2
    return {x["id"] for x in db.sandbox_list(context.get_admin_context(), include_warm=True)}


def test_a_create_starts_cold_where_the_cpu_is_rather_than_warm_where_it_is_not(hosts, monkeypatch):  # noqa: F811
    ctx = context.get_admin_context()
    _busy_host_with_the_warm_vms(hosts)
    st, body = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "node"})
    t = body["sandbox"]["timings"] if st == 201 else {}
    assert t.get("cold_reason") == "busy_host" and "cold_tried_first_ms" not in t, body
    assert db.sandbox_get(ctx, body["sandbox"]["id"])["host"] == "node2"
    # no room for a cold start anywhere: a warm VM that lacks the CPU is better than none, and each request makes one sandbox
    tries, before = [], len(db.sandbox_list(ctx))
    monkeypatch.setattr(hosts["conductor"].scheduler, "candidates", lambda *a, **kw: tries.append(1) or [])
    assert _warm_creates(hosts, 2) == [("node1", "warm")] * 2 and len(tries) == 2
    st, body = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 503 and len(db.sandbox_list(ctx)) == before + 2 and len(tries) == 3, body


def test_a_template_is_ready_at_the_size_its_sandboxes_get(hosts):  # noqa: F811
    # [seam] min_memory_mb: they are larger than the template says, and so are its warm VMs
    ctx, t = context.get_admin_context(), next(x for x in db.template_list(context.get_admin_context()) if x["name"] == "node")
    _busy_host_with_the_warm_vms(hosts)
    CONF.set_override("min_memory_mb", 1024, group="seam")
    db.sandbox_create(ctx, {"id": "larger", "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 1024,
                            "disk_gb": t.get("disk_gb") or 1, "status": "warm"})
    db.host_update(ctx, "node2", {"snapshots": {f"{t['id'][:8]}-1c1024m-x": True}})
    st, body = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and body["sandbox"]["timings"].get("cold_reason") == "busy_host", body
    row = db.sandbox_get(ctx, body["sandbox"]["id"])
    assert (row["host"], row["memory_mb"]) == ("node2", 1024)


@pytest.mark.parametrize("why", ["no room", "it lacks the CPU too", "the conductor cannot tell", "no template ready there",
                                 "one being made there", "another template ready there", "ready there at another size"])
def test_a_warm_vm_on_a_busy_host_beats_a_cold_start_on_it(hosts, monkeypatch, caplog, why):  # noqa: F811
    # node2 was better when this API process looked. Before, the sandbox then started cold on the busy node1, with
    # the two warm VMs there left as they were
    before, c, ctx = _busy_host_with_the_warm_vms(hosts), hosts["conductor"], context.get_admin_context()
    if why == "no room":
        c.placement.adapter.rps["root-2"]["inv"]["MEMORY_MB"] = 1
    elif why == "it lacks the CPU too":
        real = c.view

        def view(*a, **kw):
            v = real(*a, **kw)
            v.hosts = [{**h, "capacity": {**h["capacity"], **_host(busy=11.9, mine=6.0)["capacity"]}} for h in v.hosts]
            return v
        monkeypatch.setattr(c, "view", view)
        monkeypatch.setattr(db, "host_vcpus", lambda *a, _real=db.host_vcpus, **kw: {**_real(*a, **kw), "node2": (8, 0)})
    elif why != "the conductor cannot tell":
        t = next(x for x in db.template_list(ctx) if x["name"] == "node")
        there = {"another template ready there": "ffffffff-1c512m-x", "ready there at another size": f"{t['id'][:8]}-2c512m-x"}.get(why)
        db.host_update(ctx, "node2", {"snapshots": {there: True} if there else {}})      # to make it ready takes seconds
        if why == "one being made there":                            # with the warm VM that waits for it
            db.sandbox_create(ctx, {"id": "first-one", "project_id": None, "template_id": t["id"], "engine": "fake", "host": "node2",
                                    "vcpus": 1, "memory_mb": 512, "disk_gb": 0, "status": "building"})
            before.add("first-one")
    else:
        monkeypatch.setattr(c, "_by_cpu", lambda view: False)
    built = []
    monkeypatch.setattr(c.agent, "build_sandbox", lambda ctx, host, *a, **kw: built.append(host))
    caplog.set_level("INFO")
    st, body = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and "where the sandbox would get its CPU (NoValidHost)" in caplog.text, body
    t, row = body["sandbox"]["timings"], db.sandbox_get(ctx, body["sandbox"]["id"])
    assert (row["host"], t["path"], built) == ("node1", "warm", []) and row["id"] in before and "cold_reason" not in t
    assert 0 < t["cold_tried_first_ms"] < t["api_total_ms"]
    assert {x["id"] for x in db.sandbox_list(ctx, include_warm=True)} == before
    hosts["app"].drain()
    assert "after the answer failed" not in caplog.text              # no row of the first try to delete


@pytest.mark.parametrize("error", [
    RuntimeError("no VM starts here"), exception.NoValidHost(reason="the host itself says no"),
    ShimError("guest", "the guest did not answer claim within 10 s"), ShimError("start_failed", "ended in state error"),
    exception.SandreduException("the build failed")], ids=["any", "no host", "the hand-over", "the start", "its own"])
def test_a_warm_vm_on_a_busy_host_is_taken_when_the_start_elsewhere_fails(hosts, monkeypatch, error):  # noqa: F811
    before, c, ctx = _busy_host_with_the_warm_vms(hosts), hosts["conductor"], context.get_admin_context()
    tried, app = [], hosts["app"]

    def broken(ctx, host, sb, *a, **kw):
        tried.append((host, sb["id"], kw["timeout"]))
        raise error
    monkeypatch.setattr(c.agent, "build_sandbox", broken)
    kept, clean = [], app._delete_first_try                          # what is kept for after the answer
    monkeypatch.setattr(app, "_after_answer", lambda fn, *a, **kw: kept.append(a) if fn == clean else fn(*a))
    asked, claim = [], app.agent.claim
    monkeypatch.setattr(app.agent, "claim", lambda *a, **kw: asked.append(kw["env"]) or claim(*a, **kw))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "env": {"A": "1"}, "exec": {"argv": ["node", "-v"]}})
    assert st == 201 and asked == [{"A": "1"}] and body["exec"]["exit_code"] == 0, body      # all it asked for
    row = db.sandbox_get(ctx, body["sandbox"]["id"])
    assert (row["host"], row["decision"]["path"]) == ("node1", "warm")
    (host, sid, seconds), = tried
    assert db.sandbox_get(ctx, sid)["status"] == "error" and [a[1] for a in kept] == [sid]   # its delete is not waited for
    clean(*kept[0])
    # there it had half of the create's time, and nothing of it is left: no row, no booking
    assert host == "node2" and CONF.api.create_timeout / 2 - 5 < seconds <= CONF.api.create_timeout / 2
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted"
    assert {x["id"] for x in db.sandbox_list(ctx, include_warm=True)} == before
    assert not c.placement.get_allocations(sid).get("allocations")


@pytest.mark.parametrize("attach, own", [(False, True), (True, True), (True, False)])
def test_a_warm_vm_for_a_projects_network_left_on_a_busy_host_is_there_when_no_other_start_is(hosts, monkeypatch, attach, own):  # noqa: F811
    # [seam] warm_on_networks: a warm VM on this network of the project's. Without [api] warm_network_attach no other warm VM
    # is looked for, and until 29 Dec 2026 the create then said "no host" with that one waiting. With it, one of everybody's
    # that can be moved there is looked for second, and left as well
    ctx, app, c, asked = context.get_admin_context(), hosts["app"], hosts["conductor"], []
    CONF.set_override("warm_on_networks", True, group="seam")
    CONF.set_override("warm_network_attach", attach, group="api")
    for name, says in (("_check_network", None), ("_network_request", ("net-x", None)), ("_caller_ask_early", None)):
        monkeypatch.setattr(api_app, name, lambda *a, says=says: says)
    for x in db.sandbox_list(ctx, statuses=["warm"], include_warm=True):
        c.delete_sandbox(ctx, x["id"])
    _busy("node1", 4)
    _cpu(hosts, node1={"busy": 8.0, "mine": 6.0})
    for h in db.host_list(ctx):
        db.host_update(ctx, h["name"], {"capacity": {**h["capacity"], "warm_on_networks": True, "network_attach": True}})
    hoststate.forget_up()
    t = next(x for x in db.template_list(ctx) if x["name"] == "node")
    db.sandbox_create(ctx, {"id": "left", "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 512,
                            "disk_gb": t.get("disk_gb") or 1, "status": "warm",
                            **({"warm_project_id": "p1", "network_id": "net-x", "warm_groups": db.groups_key(None)} if own else {})})

    def none(ctx, request, timeout):
        asked.append(request.get("with_cpu"))
        raise exception.NoValidHost(reason="no room")
    monkeypatch.setattr(app.conductor, "create_sandbox", none)
    monkeypatch.setattr(app.agent, "claim", lambda *a, **kw: {"timings": {}})
    monkeypatch.setattr(app.agent, "attach_network", lambda *a, **kw: {"network_id": "net-x", "port_id": "moved"})
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "network_id": "net-x"})
    assert st == 201 and body["sandbox"]["id"] == "left" and asked == [True], (body, asked)


def test_a_second_try_has_what_the_first_left_of_the_time(hosts, monkeypatch):  # noqa: F811
    # the warm VMs are gone by then: it starts cold wherever it can, and the caller waits no longer than for one create
    _busy_host_with_the_warm_vms(hosts)
    c, asked = hosts["conductor"], []
    create, build = hosts["app"].conductor.create_sandbox, c.agent.build_sandbox

    def asks(ctx, request, timeout):
        asked.append((request.get("with_cpu"), round(request["deadline_unix"] - time.time()), timeout))
        return create(ctx, request, timeout=timeout)

    def builds(ctx, *a, **kw):
        if len(asked) == 1:
            for x in db.sandbox_list(ctx, statuses=["warm"], include_warm=True):
                c.delete_sandbox(ctx, x["id"])
            time.sleep(1.1)
            raise exception.AgentUnavailable(reason="the test says so")
        return build(ctx, *a, **kw)
    monkeypatch.setattr(hosts["app"].conductor, "create_sandbox", asks)
    monkeypatch.setattr(c.agent, "build_sandbox", builds)
    st, body = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and asked == [(True, 30, 60), (None, 57, 59)], (body, asked)
    t = body["sandbox"]["timings"]
    assert t["cold_reason"] == "no_warm_vm" and t["cold_tried_first_ms"] > 1100 and t["api_total_ms"] > t["cold_tried_first_ms"]


@pytest.mark.parametrize("why", ["the caller's fault", "no answer", "no time left", "a port of the owner's"])
def test_a_failed_start_that_is_not_tried_again(hosts, monkeypatch, why):  # noqa: F811
    before, app, asked = _busy_host_with_the_warm_vms(hosts), hosts["app"], []
    error = {"the caller's fault": exception.Conflict(reason="deleted meanwhile"),
             "no answer": messaging.MessageDeliveryFailure("the queue is gone")}.get(why, RuntimeError("no VM starts here"))
    if why == "a port of the owner's":
        monkeypatch.setattr(api_app, "_network_request", lambda *a: (None, {"port": "theirs"}))

    def create(ctx, request, timeout):
        asked.append(request["id"])
        if why == "no time left":
            monkeypatch.setattr(api_app.time, "time", lambda _now=time.time() + 51: _now)
        raise error
    monkeypatch.setattr(app.conductor, "create_sandbox", create)
    deleted = []
    monkeypatch.setattr(app.conductor, "delete_sandbox", lambda ctx, sid: deleted.append(sid))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == (409 if why == "the caller's fault" else 500) and len(asked) == 1 and deleted == [], body
    assert {x["id"] for x in db.sandbox_list(context.get_admin_context(), include_warm=True)} == before


def test_sandboxes_made_one_after_the_other_from_a_growing_set_share_the_hosts(hosts):  # noqa: F811
    # each takes the warm VM the one before it asked for, so that VM's host is its host: always the first by name before
    ctx, c, on = context.get_admin_context(), hosts["conductor"], collections.Counter()
    for r in ("root-1", "root-2"):
        c.placement.adapter.rps[r]["inv"].update(MEMORY_MB=65536, VCPU=64)
    st, body = call(hosts["app"], "POST", "/v1/templates", {
        "name": "grows", "engine": "fake", "vcpus": 2, "memory_mb": 512, "local_path": str(hosts["tdir"]), "visibility": "public",
        "warm": 0}, roles=ADMIN)
    assert st == 201, body
    CONF.set_override("warm_max_per_template", 4, group="seam")
    _cpu(hosts, node1={"threads": 8, "busy": 0.5, "cap": 0}, node2={"threads": 12, "busy": 0.5, "cap": 0})
    paths = []
    for _ in range(8):
        st, body = call(hosts["app"], "POST", "/v1/sandboxes", {"template": "grows"})
        assert st == 201, body
        sb = db.sandbox_get(ctx, body["sandbox"]["id"])
        on[sb["host"]] += 1
        paths.append(sb["decision"]["path"])
        c.plan_warm()
        _settle(ctx)
    assert on == {"node1": 3, "node2": 5} and paths == ["cold"] + ["warm"] * 7


@pytest.mark.parametrize("how", ["disabled", "down"])
def test_a_silent_host_that_takes_no_sandboxes_turns_it_off_for_nobody(hosts, how):  # noqa: F811
    s, ctx = _snapshot(hosts), context.get_admin_context()
    there = _other(s["host"])
    _copy(hosts)
    _cpu(hosts, **{s["host"]: {"busy": 11.5}, there: {}})
    db.host_upsert(ctx, "node3", {"engines": ["fake"], "capacity": {}})
    db.host_update(ctx, "node3", {"disabled": True} if how == "disabled" else {
        "last_seen": db._now() - datetime.timedelta(seconds=CONF.conductor.host_down_after_s + 60)})
    hoststate.forget_up()
    assert _where(hosts, s["id"], 2) == {there: 2}
    assert hoststate.by_cpu(hoststate.up_hosts(ctx), 1) is not None

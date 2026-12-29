"""Copies of user snapshots on other hosts, made ahead (docs/snapshots-any-host.md): the conductor's planner
(copy_snapshots), the transfer between two agents over real TLS (sandredu/agent/copies.py), starts on either host, and
every way a copy goes. The fake engine carries the guest's files in its snapshots, as a real one carries its disks."""

import datetime
import hashlib
import http.client
import json
import os
import pathlib
import ssl
import threading
import time
import types

import pytest

from sandredu.agent import copies
from sandredu.agent.datapath import DataPathServer
from sandredu.agent.manager import AgentManager
from sandredu.cmd import manage
from sandredu.common import context
from sandredu.common.datapath import derive_host_key
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.engines import base, cloud_hypervisor, firecracker, qemu
from tests.unit.test_api_flow import call, wait_warm
from tests.unit.test_multi_host import two_hosts  # noqa: F401  (a fixture)

ADMIN = "admin,member,reader"
SECRET = "tests-secret"
GB = 1 << 30


@pytest.fixture
def hosts(two_hosts, monkeypatch):  # noqa: F811
    """node1 and node2, each with its own state directory and data path, one CPU, and copies on."""
    CONF.set_override("secret", SECRET, group="data_path")
    CONF.set_override("copies", 1, group="snapshots")
    CONF.set_override("copy_mb_s", 1000, group="snapshots")
    CONF.set_override("copy_keep_free_percent", 0, group="snapshots")
    root, free = pathlib.Path(CONF.state_path).parent, {}
    ours = {}

    def directory(self, snapshot_id):
        plain(snapshot_id)                                     # the check of the id
        return root / self.host / "user-snapshots" / snapshot_id
    plain = AgentManager._user_snapshot_dir
    monkeypatch.setattr(AgentManager, "_user_snapshot_dir", directory)
    for name, agent in two_hosts["agents"].items():
        dp = DataPathServer(agent, "127.0.0.1", 0, derive_host_key(SECRET, name), 60)
        agent.copy_certificate = dp.certificate(None, name)
        dp.start()
        ours[name] = dp
        monkeypatch.setattr(agent, "data_url", lambda port=dp.server_address[1]: f"http://127.0.0.1:{port}")
    two_hosts.update(dps=ours, free=free, root=root)
    _report(two_hosts)
    app, c = two_hosts["app"], two_hosts["conductor"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "vcpus": 1, "memory_mb": 512,
                                                   "local_path": str(two_hosts["tdir"]), "visibility": "public"},
                    roles=ADMIN)
    assert st == 201, body
    assert c.plan_warm()["created"] == 4
    wait_warm(4)
    yield two_hosts
    for dp in ours.values():
        dp.shutdown()
    for agent in two_hosts["agents"].values():
        agent._fetches.wait(5)


def _report(h, **free):
    """Both hosts report; `node1=40`: 40 percent of that host's 100 GB is free."""
    h["free"].update(free)
    for name, agent in h["agents"].items():
        agent.report()
        row = next(x for x in db.host_list(context.get_admin_context()) if x["name"] == name)
        db.host_update(context.get_admin_context(), name, {"capacity": {**row["capacity"], "state_disk": {
            "total_bytes": 100 * GB, "free_bytes": h["free"].get(name, 90) * GB}}})


def _snapshot(h, data=b"written before the snapshot"):
    st, body = call(h["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    assert call(h["app"], "PUT", f"/v1/sandboxes/{sid}/files?path=/root/notes.txt", raw=data)[0] == 200
    st, r = call(h["app"], "POST", f"/v1/sandboxes/{sid}/snapshots", {})
    assert st == 201, r
    return db.snapshot_get(context.get_admin_context(), r["snapshot"]["id"])


def _copy(h):
    """One pass of the planner, and the copies it began ended."""
    n = h["conductor"].copy_snapshots()
    for agent in h["agents"].values():
        assert agent._fetches.wait(10)
    return n


def _dir(h, host, snap_id):
    return h["root"] / host / "user-snapshots" / snap_id


def _other(host):
    return "node2" if host == "node1" else "node1"


def _rows(snap_id):
    return {c["host"]: c for c in db.snapshot_copies(context.get_admin_context(), snapshot_id=snap_id)}


def _start(h, snap_id):
    st, body = call(h["app"], "POST", "/v1/sandboxes", {"snapshot": snap_id})
    return st, body, db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])["host"] if st == 201 else None


def _later(snap_id, host, **ago):
    """The copy's row as it would be `ago` from now."""
    import sqlalchemy as sa

    from sandredu.db import models
    with db._main.writer.using(context.get_admin_context()) as session:
        session.execute(sa.update(models.SnapshotCopy).where(
            models.SnapshotCopy.snapshot_id == snap_id, models.SnapshotCopy.host == host).values(
                updated_at=models._now() - datetime.timedelta(**ago)))


# -- made ahead, and used ------------------------------------------------------------------------------------------
def test_a_snapshot_starts_on_the_other_host_once_its_copy_is_there(hosts):
    s = _snapshot(hosts)
    here, there = s["host"], _other(s["host"])
    call(hosts["app"], "PATCH", f"/v1/hosts/{here}", {"disabled": True}, roles="admin")
    st, body, _ = _start(hosts, s["id"])
    assert st == 503, body                                         # no copy yet, and its own host takes no more
    call(hosts["app"], "PATCH", f"/v1/hosts/{here}", {"disabled": False}, roles="admin")

    assert _copy(hosts) == 1
    assert {k: v["status"] for k, v in _rows(s["id"]).items()} == {there: "ready"}
    a, b = _dir(hosts, here, s["id"]), _dir(hosts, there, s["id"])
    assert sorted(p.name for p in b.iterdir()) == sorted(p.name for p in a.iterdir())
    for p in a.iterdir():
        assert (b / p.name).read_bytes() == p.read_bytes() or p.name == "snapshot.json"
    assert json.loads((b / "snapshot.json").read_text()) == json.loads((a / "snapshot.json").read_text())
    assert _copy(hosts) == 0                                       # one is what [snapshots] copies asks for

    call(hosts["app"], "PATCH", f"/v1/hosts/{here}", {"disabled": True}, roles="admin")
    st, body, host = _start(hosts, s["id"])
    assert st == 201 and host == there, body
    assert hosts["agents"][there].engines["fake"].restores[-1] == (body["sandbox"]["id"], s["id"])
    assert hosts["agents"][there].engines["fake"].guests[body["sandbox"]["id"]].files == {
        "/root/notes.txt": b"written before the snapshot"}


def test_who_sees_the_copies(hosts):
    s = _snapshot(hosts)
    _copy(hosts)
    st, body = call(hosts["app"], "GET", f"/v1/snapshots/{s['id']}")
    assert st == 200 and "copies" not in body["snapshot"] and "host" not in body["snapshot"]
    st, body = call(hosts["app"], "GET", f"/v1/snapshots/{s['id']}", roles=ADMIN)
    assert body["snapshot"]["copies"] == [{"host": _other(s["host"]), "status": "ready", "fault": None}]
    assert body["snapshot"]["size_bytes"] == s["size_bytes"]       # what is billed is the snapshot, not its copies


def test_a_fork_and_a_snapshot_of_another_cpu_get_no_copy(hosts):
    s = _snapshot(hosts)
    ctx = context.get_admin_context()
    db.snapshot_update(ctx, s["id"], {"host_fingerprint": "another"})
    assert _copy(hosts) == 0
    db.snapshot_update(ctx, s["id"], {"host_fingerprint": s["host_fingerprint"], "fork": True})
    assert _copy(hosts) == 0
    db.snapshot_update(ctx, s["id"], {"fork": False})
    assert _copy(hosts) == 1


def test_a_copy_goes_where_a_start_need_not_copy_the_disk_then_where_the_most_room_is(hosts, monkeypatch):
    s = _snapshot(hosts)
    ctx, there = context.get_admin_context(), _other(s["host"])
    row = next(x for x in db.host_list(ctx) if x["name"] == there)
    for name, shares, free in (("node3", True, 60), ("node4", True, 70), ("node5", False, 99), ("node6", None, 98)):
        db.host_upsert(ctx, name, {"engines": row["engines"], "fingerprints": row["fingerprints"], "capacity": {
            **row["capacity"], "shared_disks": shares, "state_disk": {"total_bytes": 100 * GB, "free_bytes": free * GB}}})
    db.host_update(ctx, there, {"disabled": True})
    asked = []
    monkeypatch.setattr(hosts["conductor"], "_begin_copy", lambda ctx, s, name: asked.append(name) or False)
    for gone in ("node4", "node3", "node5", "node6"):
        hosts["conductor"].copy_snapshots()
        db.host_update(ctx, gone, {"disabled": True})
    assert asked == ["node4", "node3", "node5", "node6"]


def test_a_snapshot_waits_for_a_good_host_that_is_only_busy(hosts, monkeypatch):
    # a copy stays where it was made: twelve snapshots at once had 8 of their 24 copies on the one host that shares nothing
    s, ctx = _snapshot(hosts), context.get_admin_context()
    there = _other(s["host"])
    row = next(x for x in db.host_list(ctx) if x["name"] == there)
    for name, shares in (("node3", True), ("node4", True), ("node5", False)):
        db.host_upsert(ctx, name, {"engines": row["engines"], "fingerprints": row["fingerprints"], "capacity": {
            **row["capacity"], "shared_disks": shares, "state_disk": {"total_bytes": 100 * GB, "free_bytes": 90 * GB}}})
    db.host_update(ctx, there, {"disabled": True})
    for sid, at in (("one", "node3"), ("two", "node4")):             # copies of others under way
        db.snapshot_create(ctx, {**{k: s[k] for k in (
            "engine", "host_fingerprint", "template_id", "sandbox_id", "project_id", "user_id", "vcpus", "memory_mb", "disk_gb")},
            "id": sid, "host": "elsewhere", "status": "available"})
        assert db.snapshot_copy_begin(ctx, sid, at)
    asked = []
    monkeypatch.setattr(hosts["conductor"], "_begin_copy", lambda ctx, s, name: asked.append((s["id"], name)) or False)

    def one_pass():
        asked.clear()
        hosts["conductor"].copy_snapshots()
        return asked
    assert one_pass() == []                                          # both good ones are busy: not the third
    db.host_update(ctx, "node4", {"disabled": True})
    assert one_pass() == []                                          # one is
    db.snapshot_copy_end(ctx, "one", "node3", None)
    assert one_pass() == [(s["id"], "node3")]                        # its turn
    db.host_update(ctx, "node3", {"disabled": True})
    assert one_pass() == [(s["id"], "node5")]                        # none of them takes it: then the third
    db.host_update(ctx, "node3", {"disabled": False, "fingerprints": {}})
    db.host_update(ctx, "node4", {"disabled": False, "fingerprints": {}})
    assert one_pass() == [(s["id"], "node5")]                        # nor will: busy or not, theirs is another CPU
    db.host_update(ctx, "node3", {"fingerprints": row["fingerprints"], "capacity": {
        **row["capacity"], "shared_disks": False, "state_disk": {"total_bytes": 100 * GB, "free_bytes": 99 * GB}}})
    assert one_pass() == [(s["id"], "node3")]                        # of two that share nothing the one with more room
    assert db.snapshot_copy_begin(ctx, "two", "node3")
    assert one_pass() == [(s["id"], "node5")]                        # and no waiting for that one: it is no better


def test_the_newest_goes_first_one_at_a_time(hosts):
    first, second = _snapshot(hosts), _snapshot(hosts)
    ctx = context.get_admin_context()
    db.snapshot_update(ctx, first["id"], {"created_at": first["created_at"] - datetime.timedelta(hours=1)})
    assert _copy(hosts) == 1 and _rows(second["id"]) and not _rows(first["id"])
    assert _copy(hosts) == 1 and _rows(first["id"])


# -- where a start goes --------------------------------------------------------------------------------------------
def _full(h, host, full=True):
    """The host takes no more sandboxes, or does again."""
    assert call(h["app"], "PATCH", f"/v1/hosts/{host}", {"disabled": full}, roles="admin")[0] == 200


@pytest.mark.parametrize("here", ["node1", "node2"])
def test_a_start_goes_to_the_snapshots_own_host_while_that_takes_it(hosts, here):
    _full(hosts, _other(here))
    s = _snapshot(hosts)
    _full(hosts, _other(here), False)
    assert s["host"] == here and _copy(hosts) == 1
    assert [_start(hosts, s["id"])[2] for _ in range(3)] == [here] * 3
    _full(hosts, here)
    assert _start(hosts, s["id"])[2] == _other(here)


@pytest.mark.parametrize("fault", ["files gone", "one file gone", "another engine", "no answer"])
def test_a_copy_that_does_not_start_any_more_is_not_tried_twice(hosts, monkeypatch, fault):
    s = _snapshot(hosts)
    here, there, ctx = s["host"], _other(s["host"]), context.get_admin_context()
    _copy(hosts)
    agent, d = hosts["agents"][there], _dir(hosts, there, s["id"])
    if fault == "files gone":
        agent.delete_snapshot(ctx, s["id"])
    elif fault == "one file gone":
        os.unlink(d / next(iter(base.load_snapshot(d).files.values())))
    elif fault == "another engine":
        monkeypatch.setattr(agent.engines["fake"], "starts", lambda snap: False)
    else:
        monkeypatch.setattr(agent, "can_start_snapshot", lambda ctx, snapshot_id: 1 / 0)
    assert _start(hosts, s["id"])[2] == here
    _full(hosts, here)
    st, body, _ = _start(hosts, s["id"])
    assert st == 503 and there not in json.dumps(body), body
    row = _rows(s["id"])[there]
    if fault == "no answer":                                       # says nothing about the copy
        assert row["status"] == "ready"
        return
    assert row["status"] == "failed" and "does not start there" in row["fault"] and d.exists() is (fault != "files gone")
    if fault in ("files gone", "one file gone"):                   # made again, whole, after its wait
        _full(hosts, here, False)
        _later(s["id"], there, hours=1)
        assert _copy(hosts) == 1 and _rows(s["id"])[there]["status"] == "ready"
        _full(hosts, here)
        assert _start(hosts, s["id"])[2] == there
    else:                                                          # its engine is back: so is the copy
        monkeypatch.setattr(agent.engines["fake"], "starts", lambda snap: True)
        assert _start(hosts, s["id"])[2] == there and _rows(s["id"])[there]["status"] == "ready"


def _down(h, host, down=True):
    """The host stopped reporting an hour ago, or reports again."""
    import sqlalchemy as sa

    from sandredu.db import models
    CONF.set_override("host_down_after_s", 60, group="conductor")
    with db._main.writer.using(context.get_admin_context()) as session:
        session.execute(sa.update(models.Host).where(models.Host.name == host).values(
            last_seen=models._now() - datetime.timedelta(hours=1 if down else 0)))


def test_the_last_copy_stays_whatever_happens_while_the_snapshots_own_host_is_down(hosts, monkeypatch):
    s = _snapshot(hosts)
    _copy(hosts)
    here, there, ctx = s["host"], _other(s["host"]), context.get_admin_context()
    agent = hosts["agents"][there]

    def kept():
        return _rows(s["id"])[there]["status"] == "ready" and _dir(hosts, there, s["id"]).exists()
    CONF.set_override("copy_keep_free_percent", 35, group="snapshots")
    _report(hosts, **{there: 29})
    _down(hosts, here)
    hosts["conductor"].copy_snapshots()                            # short of room
    assert kept()
    _later(s["id"], there, hours=2)
    hosts["conductor"].report_host(ctx, agent._signed_report({"name": there, "user_snapshots": []}))
    assert kept()                                                  # not in a report, its disk not there at that moment
    _later(s["id"], there, hours=0)
    _report(hosts, **{there: 90})
    _down(hosts, here)
    with monkeypatch.context() as m:
        m.setattr(agent.engines["fake"], "starts", lambda snap: False)
        assert _start(hosts, s["id"])[0] == 503 and kept()         # another engine for a while
    with monkeypatch.context() as m:
        m.setattr(base, "load_snapshot", lambda d: (_ for _ in ()).throw(OSError(24, "Too many open files")))
        assert _start(hosts, s["id"])[0] == 503 and kept()
    assert _start(hosts, s["id"])[2] == there
    _report(hosts, **{there: 29})
    hosts["conductor"].copy_snapshots()                            # its own host is back: room it is
    assert _rows(s["id"]) == {} and not _dir(hosts, there, s["id"]).exists()


def test_a_host_short_of_room_takes_a_start_only_when_its_disks_share_blocks(hosts):
    s = _snapshot(hosts)
    _copy(hosts)
    there, ctx = _other(s["host"]), context.get_admin_context()
    _full(hosts, s["host"])
    CONF.set_override("copy_keep_free_percent", 35, group="snapshots")
    _report(hosts, **{there: 29})
    assert _start(hosts, s["id"])[0] == 503 and _rows(s["id"])[there]["status"] == "ready"
    row = next(x for x in db.host_list(ctx) if x["name"] == there)
    db.host_update(ctx, there, {"capacity": {**row["capacity"], "shared_disks": True}})
    assert _start(hosts, s["id"])[2] == there


# -- a copy that goes ----------------------------------------------------------------------------------------------
def test_a_copy_without_a_row_stays_while_the_snapshots_own_host_is_down(hosts):
    """`host delete` of the copy's host, whose agent then reports again: the files may be all there is."""
    s = _snapshot(hosts)
    _copy(hosts)
    here, there, ctx = s["host"], _other(s["host"]), context.get_admin_context()

    def report():
        hosts["conductor"].report_host(ctx, hosts["agents"][there]._signed_report(
            {"name": there, "user_snapshots": [s["id"]]}))
        return _dir(hosts, there, s["id"]).exists()
    db.snapshot_copies_delete(ctx, s["id"])
    _down(hosts, here)
    assert report()
    _down(hosts, here, False)
    assert not report()


def test_a_failed_copy_that_has_its_files_gives_room_too(hosts):
    s = _snapshot(hosts)
    _copy(hosts)
    there, ctx = _other(s["host"]), context.get_admin_context()
    assert db.snapshot_copy_end(ctx, s["id"], there, "another engine", "ready")
    CONF.set_override("copy_keep_free_percent", 35, group="snapshots")
    _report(hosts, **{there: 29})
    assert _copy(hosts) == 0 and _rows(s["id"]) == {} and not _dir(hosts, there, s["id"]).exists()


def test_a_snapshot_deleted_by_an_api_that_knows_no_copies(hosts):
    """Its copies' rows stay: they neither keep the files nor count."""
    s = _snapshot(hosts)
    _copy(hosts)
    there, ctx = _other(s["host"]), context.get_admin_context()
    db.snapshot_update(ctx, s["id"], {"status": "deleted"})
    hosts["conductor"].report_host(ctx, hosts["agents"][there]._signed_report(
        {"name": there, "user_snapshots": [s["id"]]}))
    assert not _dir(hosts, there, s["id"]).exists()
    CONF.set_override("copies", 0, group="snapshots")              # also with no copies wanted any more
    assert _copy(hosts) == 0 and _rows(s["id"]) == {}


def test_a_copy_whose_files_its_host_no_longer_reports_is_made_again(hosts):
    s = _snapshot(hosts)
    _copy(hosts)
    there, ctx = _other(s["host"]), context.get_admin_context()

    def report(ids):
        hosts["conductor"].report_host(ctx, hosts["agents"][there]._signed_report({"name": there, "user_snapshots": ids}))
        return _rows(s["id"])[there]["status"]
    assert report([]) == "ready"                                   # a new one is not in the report yet
    _later(s["id"], there, hours=2)
    assert report([s["id"]]) == "ready"
    assert report([]) == "failed" and "gone" in _rows(s["id"])[there]["fault"]
    _later(s["id"], there, hours=1)
    assert _copy(hosts) == 1 and _rows(s["id"])[there]["status"] == "ready"


def test_a_copy_that_becomes_the_snapshot_while_its_host_reports_stays(hosts, monkeypatch):
    s = _snapshot(hosts)
    _copy(hosts)
    there, ctx = _other(s["host"]), context.get_admin_context()
    real, gone = db.snapshot_list, []

    def then(*a, **kw):                                            # `host delete` between the two reads
        gone or gone.append(db.snapshot_host_gone(ctx, s["host"]))
        return real(*a, **kw)
    monkeypatch.setattr(db, "snapshot_list", then)
    hosts["conductor"].report_host(ctx, hosts["agents"][there]._signed_report(
        {"name": there, "user_snapshots": [s["id"]]}))
    assert gone == [1] and db.snapshot_get(ctx, s["id"])["host"] == there and _dir(hosts, there, s["id"]).exists()


def test_with_no_copies_wanted_the_old_ones_still_make_room(hosts):
    s = _snapshot(hosts)
    _copy(hosts)
    there = _other(s["host"])
    CONF.set_override("copies", 0, group="snapshots")
    CONF.set_override("copy_keep_free_percent", 35, group="snapshots")
    for agent in hosts["agents"].values():
        agent.copy_certificate = None                              # as cmd/agent.py leaves it with copies = 0
    _report(hosts, **{there: 31})
    assert _copy(hosts) == 0 and _rows(s["id"])[there]["status"] == "ready"
    _report(hosts, **{there: 29})
    assert _copy(hosts) == 0 and _rows(s["id"]) == {} and not _dir(hosts, there, s["id"]).exists()


def test_deleting_the_snapshot_removes_every_copy(hosts):
    s = _snapshot(hosts)
    _copy(hosts)
    assert call(hosts["app"], "DELETE", f"/v1/snapshots/{s['id']}")[0] == 204
    assert _rows(s["id"]) == {}
    for name in ("node1", "node2"):
        assert not _dir(hosts, name, s["id"]).exists()
    assert _start(hosts, s["id"])[0] == 404


def test_a_snapshot_deleted_while_it_is_copied_leaves_nothing(hosts, monkeypatch):
    s = _snapshot(hosts)
    there = _other(s["host"])
    begun, go = threading.Event(), threading.Event()
    read = copies.read_part

    def slow(*a):
        begun.set()
        assert go.wait(10)
        return read(*a)
    monkeypatch.setattr(copies, "read_part", slow)
    assert hosts["conductor"].copy_snapshots() == 1
    assert begun.wait(10) and _dir(hosts, there, s["id"] + "").with_name(s["id"] + ".part").exists()
    assert call(hosts["app"], "DELETE", f"/v1/snapshots/{s['id']}")[0] == 204
    go.set()
    assert hosts["agents"][there]._fetches.wait(10)
    assert _rows(s["id"]) == {} and list(_dir(hosts, there, s["id"]).parent.iterdir()) == []


def test_a_copy_no_row_knows_goes_when_its_host_reports_it(hosts):
    s = _snapshot(hosts)
    there, ctx = _other(s["host"]), context.get_admin_context()
    _copy(hosts)
    hosts["conductor"].report_host(ctx, hosts["agents"][there]._signed_report(
        {"name": there, "user_snapshots": [s["id"]]}))
    assert _dir(hosts, there, s["id"]).exists()                    # a copy with its row stays
    db.snapshot_copies_delete(ctx, s["id"])
    hosts["conductor"].report_host(ctx, hosts["agents"][there]._signed_report(
        {"name": there, "user_snapshots": [s["id"]]}))
    assert not _dir(hosts, there, s["id"]).exists()
    assert _dir(hosts, s["host"], s["id"]).exists()


def test_a_deleted_hosts_snapshots_live_on_in_their_copies(hosts, capsys):
    s = _snapshot(hosts)
    _copy(hosts)
    ctx, there = context.get_admin_context(), _other(s["host"])
    only_there = _snapshot(hosts)
    db.snapshot_update(ctx, only_there["id"], {"host": s["host"]})      # one with no copy goes with its host
    assert db.snapshot_host_gone(ctx, s["host"]) == 1
    assert db.snapshot_get(ctx, s["id"])["host"] == there and _rows(s["id"]) == {}
    assert db.snapshot_get(ctx, only_there["id"])["host"] == s["host"]
    st, body, host = _start(hosts, s["id"])
    assert st == 201 and host == there, body


def test_deleting_the_host_that_has_the_copy_forgets_it(hosts):
    s = _snapshot(hosts)
    _copy(hosts)
    ctx = context.get_admin_context()
    assert db.snapshot_host_gone(ctx, _other(s["host"])) == 0
    assert _rows(s["id"]) == {} and db.snapshot_get(ctx, s["id"])["host"] == s["host"]


# -- room ----------------------------------------------------------------------------------------------------------
def _disk(monkeypatch, free_percent):
    """The agents' state filesystem as it would be with that much free."""
    real = os.statvfs

    def statvfs(path):
        v = real(path)
        n = 1 << 24
        return os.statvfs_result((4096, 4096, n, n * free_percent // 100, n * free_percent // 100, *v[5:])) \
            if "user-snap" in str(path) else v
    monkeypatch.setattr(os, "statvfs", statvfs)


def test_a_host_short_of_room_gets_none_and_gives_up_its_oldest(hosts, monkeypatch):
    _disk(monkeypatch, 90)
    s = _snapshot(hosts)
    there = _other(s["host"])
    CONF.set_override("copy_keep_free_percent", 35, group="snapshots")
    _report(hosts, **{there: 34})
    assert _copy(hosts) == 0
    _report(hosts, **{there: 90})
    assert _copy(hosts) == 1
    later = _snapshot(hosts)
    while later["host"] != s["host"]:                              # both on one host, so both copied to the other
        later = _snapshot(hosts)
    ctx = context.get_admin_context()
    for x in db.snapshot_list(ctx, statuses=["available"]):
        if x["id"] not in (s["id"], later["id"]):
            db.snapshot_update(ctx, x["id"], {"fork": True})
    db.snapshot_update(ctx, s["id"], {"created_at": s["created_at"] - datetime.timedelta(hours=1)})
    assert _copy(hosts) == 1
    _report(hosts, **{there: 31})
    assert _copy(hosts) == 0 and _rows(s["id"]) and _rows(later["id"])      # nothing goes yet, nothing comes
    _report(hosts, **{there: 29})
    assert _copy(hosts) == 0
    assert _rows(s["id"]) == {} and not _dir(hosts, there, s["id"]).exists()
    assert _dir(hosts, s["host"], s["id"]).exists() and _dir(hosts, there, later["id"]).exists()


def test_the_new_host_looks_at_its_own_disk_too(hosts, monkeypatch):
    s = _snapshot(hosts)
    there = _other(s["host"])
    _disk(monkeypatch, 34)
    CONF.set_override("copy_keep_free_percent", 35, group="snapshots")
    _copy(hosts)
    row = _rows(s["id"])[there]
    assert row["status"] == "failed" and "no room" in row["fault"] and not _dir(hosts, there, s["id"]).exists()


# -- failures ------------------------------------------------------------------------------------------------------
def test_a_failed_copy_leaves_no_files_and_is_tried_again_later(hosts, monkeypatch):
    s = _snapshot(hosts)
    there, c = _other(s["host"]), hosts["conductor"]
    engine = hosts["agents"][there].engines["fake"]

    def refuses(*a):
        raise RuntimeError("cannot load it here")
    monkeypatch.setattr(engine, "try_load", refuses, raising=False)
    assert _copy(hosts) == 1
    row = _rows(s["id"])[there]
    assert (row["status"], row["attempts"]) == ("failed", 1) and "cannot load it here" in row["fault"]
    assert list(_dir(hosts, there, s["id"]).parent.iterdir()) == []
    call(hosts["app"], "PATCH", f"/v1/hosts/{s['host']}", {"disabled": True}, roles="admin")
    assert _start(hosts, s["id"])[0] == 503                        # a failed copy starts nothing
    assert _copy(hosts) == 0
    _later(s["id"], there, seconds=c.COPY_RETRY_S + 1)
    assert _copy(hosts) == 1 and _rows(s["id"])[there]["attempts"] == 2
    _later(s["id"], there, seconds=c.COPY_RETRY_S + 1)
    assert _copy(hosts) == 0                                       # twice as long after the second
    monkeypatch.delattr(engine, "try_load")
    _later(s["id"], there, seconds=2 * c.COPY_RETRY_S + 1)
    assert _copy(hosts) == 1 and _rows(s["id"])[there]["status"] == "ready"


def test_a_copy_whose_host_went_silent_is_given_up_and_a_late_word_changes_nothing(hosts, monkeypatch):
    s = _snapshot(hosts)
    there, ctx = _other(s["host"]), context.get_admin_context()
    monkeypatch.setattr(hosts["agents"][there], "fetch_snapshot", lambda ctx, *a, **kw: None)
    assert _copy(hosts) == 1 and _rows(s["id"])[there]["status"] == "copying"
    assert _copy(hosts) == 0 and _rows(s["id"])[there]["status"] == "copying"
    _later(s["id"], there, hours=1)
    _copy(hosts)
    assert _rows(s["id"])[there]["status"] == "failed"
    # what its host says now is of a copy given up: a start must not count on it
    ok = hosts["conductor"].snapshot_copied(ctx, hosts["agents"][there]._signed_report(
        {"name": there, "snapshot_id": s["id"], "fault": None}))
    assert ok is False and _rows(s["id"])[there]["status"] == "failed"


def test_only_its_own_host_says_a_copy_is_ready(hosts, monkeypatch):
    s = _snapshot(hosts)
    there, ctx, c = _other(s["host"]), context.get_admin_context(), hosts["conductor"]
    monkeypatch.setattr(hosts["agents"][there], "fetch_snapshot", lambda ctx, *a, **kw: None)
    _copy(hosts)
    word = {"name": there, "snapshot_id": s["id"], "fault": None}
    forged = hosts["agents"][s["host"]]._signed_report(word)       # signed with the other host's key
    for bad in (word, forged, {**hosts["agents"][there]._signed_report({**word, "fault": "no"}), "fault": None},
                None, [], hosts["agents"][there]._signed_report({"name": there, "snapshot_id": 5, "fault": None}),
                hosts["agents"][there]._signed_report({"name": there, "snapshot_id": s["id"]})):
        assert c.snapshot_copied(ctx, bad) is False
    assert _rows(s["id"])[there]["status"] == "copying"
    assert c.snapshot_copied(ctx, hosts["agents"][there]._signed_report(word)) is True


# -- the transfer --------------------------------------------------------------------------------------------------
@pytest.fixture
def offered(hosts, tmp_path, monkeypatch):
    """A snapshot node1 offers under the token `tok`, and a fetch of it with anything changed."""
    agent, ctx = hosts["agents"]["node1"], context.get_admin_context()
    sid = "11111111-2222-4333-8444-555555555555"
    d = _dir(hosts, "node1", sid)
    d.mkdir(parents=True)
    (d / "vmstate").write_bytes(b"state")
    with open(d / "mem", "wb") as f:                               # mostly holes, as a guest's memory is
        f.truncate(40 << 20)
        for off in (0, 20 << 20, (40 << 20) - 4096):
            f.seek(off)
            f.write(os.urandom(4096))
    (d / "secret").write_text("not named by the snapshot")
    (d / "snapshot.json").write_text(json.dumps({"id": sid, "engine": "fake", "vcpus": 1, "memory_mb": 512,
                                                 "files": {"vmstate": "vmstate", "rootfs": "mem"}, "network": False,
                                                 "host_fingerprint": "fake-1", "meta": {}}))
    monkeypatch.setattr(copies, "IMAGE_FILE", "mem")               # what is the root filesystem here
    offer = agent.offer_snapshot(ctx, sid, copies.token_hash("tok"))

    def fetch(dest=tmp_path / "copy", tok="tok", link=lambda *a: False, **kw):
        a = {"url": offer["url"], "cert_sha256": offer["cert_sha256"], "snapshot_id": sid, "mb_s": 1000, **kw}
        return copies.pull(a["url"], a["cert_sha256"], a["snapshot_id"], tok, dest, link, a["mb_s"],
                           a.get("room", lambda: 1 << 40), a.get("max_s", 60), stopped=a.get("stopped", lambda: False))
    return {"sid": sid, "dir": d, "offer": offer, "fetch": fetch, "dest": tmp_path / "copy", "agent": agent,
            "port": hosts["dps"]["node1"].server_address[1]}


def test_only_the_named_files_travel_and_holes_stay_holes(offered):
    got = offered["fetch"]()
    d, dest = offered["dir"], offered["dest"]
    assert sorted(p.name for p in dest.iterdir()) == ["mem", "snapshot.json", "vmstate"]
    for name in ("mem", "vmstate"):
        assert (dest / name).read_bytes() == (d / name).read_bytes()
        assert (dest / name).stat().st_mode & 0o777 == (d / name).stat().st_mode & 0o777
    assert got["bytes"] < 1 << 20 and (dest / "mem").stat().st_blocks * 512 < 1 << 20


def test_a_fetch_with_the_wrong_token_or_from_another_certificate_gets_nothing(offered, monkeypatch):
    with pytest.raises(copies.CopyFailed, match="HTTP 404"):
        offered["fetch"](tok="another")
    with pytest.raises(copies.CopyFailed, match="HTTP 404"):
        offered["fetch"](snapshot_id="66666666-7777-4888-9999-aaaaaaaaaaaa")
    sent = []
    monkeypatch.setattr(copies._Pinned, "request", lambda self, *a, **kw: (self.connect(), sent.append(a)))
    with pytest.raises(copies.CopyFailed, match="another certificate"):
        offered["fetch"](cert_sha256=hashlib.sha256(b"another").hexdigest())
    assert sent == [] and not offered["dest"].exists()             # not even the token


def test_nothing_of_a_snapshot_goes_out_without_tls(offered):
    c = http.client.HTTPConnection("127.0.0.1", offered["port"], timeout=5)
    c.request("GET", f"{copies.ROUTE}{offered['sid']}/manifest", headers={"Authorization": "Bearer tok"})
    assert c.getresponse().status == 404
    c.close()
    c = http.client.HTTPConnection("127.0.0.1", offered["port"], timeout=5)
    c.request("GET", "/healthcheck")                               # the rest of the port answers as before
    assert c.getresponse().status == 200
    c.close()


def _ask(offered, what, rng=None, tok="tok"):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    c = http.client.HTTPSConnection("127.0.0.1", offered["port"], timeout=5, context=ctx)
    try:
        c.putrequest("GET", f"{copies.ROUTE}{offered['sid']}/{what}", skip_accept_encoding=True)
        c.putheader("Authorization", f"Bearer {tok}")
        if rng:
            c.putheader("Range", rng)
        c.endheaders()
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def test_what_an_offer_answers(offered):
    assert _ask(offered, "vmstate", "bytes=1-3") == (206, b"tat")
    for what, rng in (("secret", "bytes=0-3"), ("snapshot.json", "bytes=0-3"), ("../../x", "bytes=0-3"),
                      ("%2e%2e/x", "bytes=0-3"), ("/etc/passwd", "bytes=0-3"), ("vmstate", None),
                      ("vmstate", "bytes=0-5"), ("vmstate", "bytes=3-1"), ("vmstate", "bytes=-3"),
                      ("mem", f"bytes=0-{copies.PART_BYTES}"), ("", None)):
        assert _ask(offered, what, rng)[0] == 404, (what, rng)
    assert _ask(offered, "vmstate", "bytes=1-3", tok="")[0] == 404
    # a file that became a link since is not followed
    (offered["dir"] / "vmstate").unlink()
    (offered["dir"] / "vmstate").symlink_to(offered["dir"] / "secret")
    assert _ask(offered, "vmstate", "bytes=1-3")[0] == 404


def test_an_offer_ends(offered, monkeypatch):
    offered["agent"].delete_snapshot(None, offered["sid"])
    with pytest.raises(copies.CopyFailed, match="HTTP 404"):
        offered["fetch"]()
    o = copies.Offers()
    o.add("s", copies.token_hash("t"), pathlib.Path("/x"), {})
    assert o.find("s", "t") and o.find("s", "") is None and o.find("s", None) is None
    now = time.monotonic()
    monkeypatch.setattr(copies.time, "monotonic", lambda: now + copies.OFFER_TTL_S + 1)
    assert o.find("s", "t") is None
    o.add("s2", copies.token_hash("t"), pathlib.Path("/x"), {})
    assert list(o._offers) == [("s2", copies.token_hash("t"))]


def test_a_root_filesystem_that_is_a_glance_image_is_linked_not_sent(offered, tmp_path):
    image = "0a1b2c3d-0000-4000-8000-000000000001"
    store = offered["agent"].templates
    (store.idir / image).mkdir(parents=True)
    os.rename(offered["dir"] / "mem", store.idir / image / "rootfs.ext4")
    os.link(store.idir / image / "rootfs.ext4", offered["dir"] / "mem")
    offered["agent"].offer_snapshot(None, offered["sid"], copies.token_hash("tok"))
    asked = []

    def link(image_id, path):
        asked.append(image_id)
        os.link(store.idir / image / "rootfs.ext4", path)
        return True
    assert offered["fetch"](link=link)["bytes"] == 5 and asked == [image]
    assert (offered["dest"] / "mem").stat().st_ino == (offered["dir"] / "mem").stat().st_ino

    def another(image_id, path):                                   # an image of that id with another size
        path.write_bytes(b"short")
        return True
    assert offered["fetch"](dest=tmp_path / "b", link=another)["bytes"] > 5
    assert (tmp_path / "b" / "mem").read_bytes() == (offered["dir"] / "mem").read_bytes()
    assert store.link_image(image, tmp_path / "linked") and store.link_image("../../etc", tmp_path / "x") is False


@pytest.mark.parametrize("change", [
    lambda m: m["files"].update({"../evil": m["files"].pop("mem")}),
    lambda m: (m["files"].update({"snapshot.json": m["files"].pop("mem")}),
               m["snapshot"]["files"].update(rootfs="snapshot.json")),
    lambda m: (m["files"].update({"../evil": m["files"].pop("mem")}), m["snapshot"]["files"].update(rootfs="../evil")),
    lambda m: m["files"]["mem"].update(extents=[[0, 41 << 20]]), lambda m: m["files"]["mem"].update(extents=[[-1, 5]]),
    lambda m: m["files"]["mem"].update(extents=[[4096, 10], [0, 10]]), lambda m: m["files"]["mem"].update(size="5"),
    lambda m: m["files"]["mem"].update(extents=[[0, 1.5]]), lambda m: m["files"].pop("mem"),
    lambda m: m["files"]["vmstate"].update(image="0a1b2c3d-0000-4000-8000-000000000001"),
    lambda m: [(m["files"].update({f"x{i}": m["files"]["mem"]}), m["snapshot"]["files"].update({f"x{i}": f"x{i}"}))
               for i in range(7)],
    lambda m: m.update(version=2), lambda m: m.update(files=[])])
def test_a_manifest_that_names_anything_else_is_refused(offered, change, tmp_path):
    m = copies.manifest(offered["dir"], lambda p: None)
    change(m)
    offered["agent"].offers.add(offered["sid"], copies.token_hash("tok"), offered["dir"], m)
    with pytest.raises(copies.CopyFailed, match="manifest"):
        offered["fetch"]()
    assert not (tmp_path / "evil").exists() and not offered["dest"].exists()


def test_a_fetch_keeps_to_its_rate_and_stops_when_told(offered):
    (offered["dir"] / "mem").write_bytes(os.urandom(12 << 20))
    offered["agent"].offer_snapshot(None, offered["sid"], copies.token_hash("tok"))
    t0 = time.monotonic()
    offered["fetch"](mb_s=20)
    assert time.monotonic() - t0 >= 12 * 1.048 / 20
    with pytest.raises(copies.CopyFailed, match="stopped"):
        offered["fetch"](dest=offered["dest"].with_name("c"), stopped=lambda: True)


def test_a_copy_writes_and_takes_no_more_than_it_may(offered, monkeypatch):
    """However the other host cut its files up, or answers."""
    (offered["dir"] / "mem").write_bytes(os.urandom(12 << 20))
    offered["agent"].offer_snapshot(None, offered["sid"], copies.token_hash("tok"))
    with pytest.raises(copies.CopyFailed, match="no room"):
        offered["fetch"](room=lambda: 12 << 20)                            # vmstate's 5 bytes more than that
    assert not any((offered["dest"] / n).exists() for n in ("mem", "vmstate"))
    with pytest.raises(copies.CopyFailed, match="not done in 1 s"):
        offered["fetch"](dest=offered["dest"].with_name("b"), mb_s=4, max_s=1)
    read, go = copies.read_part, threading.Event()
    monkeypatch.setattr(copies, "read_part", lambda *a: (go.wait(20), read(*a))[1])
    t0 = time.monotonic()
    with pytest.raises(copies.CopyFailed):
        offered["fetch"](dest=offered["dest"].with_name("c"), max_s=1)     # one answer that does not come
    assert time.monotonic() - t0 < 5
    go.set()


def test_an_image_takes_of_the_room_and_the_time_too(offered, tmp_path):
    left = [1 << 30]

    def link(image_id, path):                                      # a download that fills the disk, and is another image
        left[0] = 4
        path.write_bytes(b"short")
        return True
    m = copies.manifest(offered["dir"], lambda p: "0a1b2c3d-0000-4000-8000-000000000001")
    assert m["files"]["mem"]["image"] and m["files"]["vmstate"]["image"] is None
    offered["agent"].offers.add(offered["sid"], copies.token_hash("tok"), offered["dir"], m)
    with pytest.raises(copies.CopyFailed, match="no room"):
        offered["fetch"](link=link, room=lambda: left[0])
    with pytest.raises(copies.CopyFailed, match="stopped"):
        offered["fetch"](dest=tmp_path / "b", link=lambda *a: pytest.fail("asked for"), stopped=lambda: True)


def test_no_other_name_is_linked_to_an_image(offered):
    # an engine writes files of its own beside a snapshot's: through a link it would write the host's shared image
    image = "0a1b2c3d-0000-4000-8000-000000000001"
    m = copies.manifest(offered["dir"], lambda p: image)
    m["files"]["clock_realtime"] = m["files"].pop("mem")
    m["snapshot"]["files"]["rootfs"] = "clock_realtime"
    offered["agent"].offers.add(offered["sid"], copies.token_hash("tok"), offered["dir"], m)
    with pytest.raises(copies.CopyFailed, match="names an image for 'clock_realtime'"):
        offered["fetch"](link=lambda *a: pytest.fail("linked"))


def test_the_file_that_may_be_an_image_is_every_engines_root_filesystem():
    assert {copies.IMAGE_FILE} == {e.ROOTFS_NAME for e in (firecracker, qemu, cloud_hypervisor)}


def test_a_copy_is_on_the_disk_before_it_counts(offered, monkeypatch):
    done, real = [], os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (done.append(os.readlink(f"/proc/self/fd/{fd}")), real(fd))[1])
    offered["fetch"]()
    assert set(done) == {str(offered["dest"] / n) for n in ("vmstate", "mem", "snapshot.json")} | {str(offered["dest"])}
    assert done[-1] == str(offered["dest"])


def test_a_guest_does_not_choose_how_many_requests_its_snapshot_takes(offered, monkeypatch):
    """Data in every second block: small holes travel as zeros, and are holes again on the other host."""
    monkeypatch.setattr(copies, "EXTENTS_MAX", 8)
    path, step = offered["dir"] / "mem", 256 << 10
    os.truncate(path, 0)
    os.truncate(path, 40 << 20)
    with open(path, "r+b") as f:
        for i in range(0, 1 << 20, 8192):                          # 128 pieces, 4 KiB apart: one extent
            f.seek(i)
            f.write(b"a" * 4096)
        for i in range(8 << 20, 24 << 20, step):                   # 64 more, 256 KiB apart: too many as they are
            f.seek(i)
            f.write(b"b" * 4096)
    with open(path, "rb") as f:
        extents = copies._extents(f.fileno(), 40 << 20)
    assert len(extents) <= 8 and sum(n for _off, n in extents) < 26 << 20
    assert all(a + n <= b for (a, n), (b, _n) in zip(extents, extents[1:]))
    offered["agent"].offer_snapshot(None, offered["sid"], copies.token_hash("tok"))
    offered["fetch"]()
    there = offered["dest"] / "mem"
    assert there.read_bytes() == path.read_bytes() and there.stat().st_size == 40 << 20
    assert there.stat().st_blocks <= path.stat().st_blocks


def test_one_offer_a_snapshot_the_last(offered):
    offered["agent"].offer_snapshot(None, offered["sid"], copies.token_hash("later"))
    with pytest.raises(copies.CopyFailed, match="HTTP 404"):
        offered["fetch"]()
    assert offered["fetch"](tok="later")["bytes"] and len(offered["agent"].offers._offers) == 1


def test_a_snapshot_whose_file_got_shorter_is_no_copy(offered):
    os.truncate(offered["dir"] / "mem", 1 << 20)
    with pytest.raises((copies.CopyFailed, OSError)):
        offered["fetch"]()


def test_an_agent_without_a_listener_offers_and_reports_no_copies(hosts):
    agent = hosts["agents"]["node1"]
    agent.copy_certificate = None
    with pytest.raises(Exception, match="offers no copies"):
        agent.offer_snapshot(None, "11111111-2222-4333-8444-555555555555", "x")
    s = _snapshot(hosts)
    _report(hosts)
    assert _copy(hosts) == 0 and _rows(s["id"]) == {}


def test_the_certificate_is_the_listeners_where_the_data_path_has_one(hosts, tmp_path):
    from tests.unit.test_datapath import _self_signed
    cert, key = _self_signed(tmp_path)
    dp = DataPathServer(hosts["agents"]["node1"], "127.0.0.1", 0, "k", 60, cert_file=cert, key_file=key)
    try:
        assert dp.certificate(cert, "node1") == hashlib.sha256(
            ssl.PEM_cert_to_DER_cert(pathlib.Path(cert).read_text())).hexdigest()
        assert dp.copies_context is None
    finally:
        dp.server_close()


def test_manage_host_delete_says_what_lives_on(hosts, capsys):
    s = _snapshot(hosts)
    _copy(hosts)
    ctx = context.get_admin_context()
    for sb in db.sandbox_list(ctx, host=s["host"], include_warm=True):
        db.sandbox_update(ctx, sb["id"], {"status": "deleted"})
    manage.host_delete(ctx, s["host"], placement=types.SimpleNamespace(delete_provider=lambda rp: None))
    assert "1 snapshots taken there live on in their copies" in capsys.readouterr().out
    assert db.snapshot_get(ctx, s["id"])["host"] == _other(s["host"])

"""The review of d3b45e6 (user snapshots and fork, decision D14), its findings fixed:

1. size_bytes is 64-bit, and an answer the row cannot take leaves no row in creating and no files: the row is deleted
   and a delete of the files sent to the host;
2. the files a VMM can write in its jail are copied and moved out only through descriptors opened without following
   links, and the rootfs is linked from the file the VM started from, never from the jail's name;
3. a snapshot the API gave up on leaves nothing: the delete sent to the host, the host's orphans removed when it reports
   them, rows left in creating or deleting by a stopped API worker finished by the conductor, and the API waits longer
   than the agent does;
4. the guest's event stream is opened again after a snapshot (at once, or at the resume of a paused VM), and a snapshot
   is refused while a call holds a guest connection;
5. the snapshot's own API timeout grows with the VM's memory;
6. the snapshot records the size the VM has (its answer), not the sandbox row's;
7. the per-project limit is checked again once the row is written, and a fork's snapshot and one in error are not
   counted."""

import datetime
import os
import pathlib
import time

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.db import models
from sandredu.engines import base
from sandredu.engines import firecracker as fc
from sandredu.shim.core import InvalidState
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)
from tests.unit.test_snapshots import _engine, _sandbox, _snap, _snap_dir, _template


def _shim(stack, sid):
    return stack["agent"].shims.client(sid).shim


# -- 1 and 6 --------------------------------------------------------------------------------------------------------
def test_size_bytes_is_a_64_bit_column():
    assert isinstance(models.Snapshot.__table__.c.size_bytes.type, models.BigInteger)


def test_the_snapshot_records_the_vms_size_and_its_bytes_past_2_gib(stack, monkeypatch):
    _template(stack)
    sb = _sandbox(stack)
    real = stack["agent"].snapshot_sandbox

    def bigger(ctx, sandbox_id, snapshot_id):
        r = real(ctx, sandbox_id, snapshot_id)
        return {**r, "bytes": 3 * 1024 ** 3, "vcpus": 1, "memory_mb": 512}

    monkeypatch.setattr(stack["agent"], "snapshot_sandbox", bigger)
    # the sandbox's row says more than the VM has (a resize under way wrote the larger size first)
    db.sandbox_update(context.get_admin_context(), sb["id"], {"memory_mb": 1024})
    st, r = _snap(stack, sb["id"])
    assert st == 201, r
    assert r["snapshot"]["size_bytes"] == 3 * 1024 ** 3 and r["snapshot"]["memory_mb"] == 512


def test_an_answer_the_row_cannot_take_leaves_no_row_and_no_files(stack, monkeypatch):
    _template(stack)
    sb = _sandbox(stack)
    real = db.snapshot_update

    def refuse_available(ctx, snap_id, values, expected_status=None):
        if values.get("status") == "available":
            raise RuntimeError("(pymysql.err.DataError) Out of range value for column 'size_bytes'")
        return real(ctx, snap_id, values, expected_status=expected_status)

    monkeypatch.setattr(db, "snapshot_update", refuse_available)
    st, r = _snap(stack, sb["id"], name="big")
    assert st == 500, r
    monkeypatch.setattr(db, "snapshot_update", real)
    rows = db.snapshot_list(context.get_admin_context(), statuses=["creating", "available", "deleting", "error"])
    assert rows == []                                     # no row in creating that a DELETE would refuse for good
    left = [p for p in (pathlib.Path(CONF.state_path) / "user-snapshots").iterdir()]
    assert left == []                                     # the delete sent to the host removed its files


# -- 7 -------------------------------------------------------------------------------------------------------------
def test_the_limit_is_checked_again_once_the_row_is_written(stack, monkeypatch):
    _template(stack)
    sb = _sandbox(stack)
    CONF.set_override("max_snapshots_per_project", 1, group="api")
    try:
        real = db.snapshot_count
        calls = {"n": 0}

        def raced(ctx, project_id):
            # another request wrote its row between this one's count and its insert
            calls["n"] += 1
            return real(ctx, project_id) + (1 if calls["n"] > 1 else 0)

        monkeypatch.setattr(db, "snapshot_count", raced)
        st, r = _snap(stack, sb["id"])
        assert st == 413, r
        assert _engine(stack).snapshots == []             # nothing was taken
        monkeypatch.setattr(db, "snapshot_count", real)
        assert db.snapshot_list(context.get_admin_context(), statuses=["creating", "available"]) == []
    finally:
        CONF.clear_override("max_snapshots_per_project", group="api")


def test_a_forks_snapshot_and_one_in_error_are_not_counted(stack):
    _template(stack)
    sb = _sandbox(stack)
    ctx = context.get_admin_context()
    st, r = _snap(stack, sb["id"])
    assert st == 201, r
    project = r["snapshot"]["project_id"]
    assert db.snapshot_count(ctx, project) == 1
    db.snapshot_create(ctx, {"id": "0a4c2e6b-8d1f-4b3a-9c5e-7f2d1b6a8e40", "project_id": project, "sandbox_id": sb["id"],
                             "template_id": "t", "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 512,
                             "disk_gb": 1, "status": "available", "fork": True})
    db.snapshot_update(ctx, r["snapshot"]["id"], {"status": "error"})
    assert db.snapshot_count(ctx, project) == 0


# -- 3 -------------------------------------------------------------------------------------------------------------
def test_the_api_waits_longer_than_the_agent_for_a_snapshot():
    from sandredu.agent.rpcapi import AgentAPI
    from sandredu.shim import client as shim_client
    assert AgentAPI.SNAPSHOT_RPC_S > shim_client.SNAPSHOT_WAIT_S + 30


def test_a_hosts_orphan_snapshots_are_removed_when_it_reports_them(stack):
    _template(stack)
    sb = _sandbox(stack)
    st, r = _snap(stack, sb["id"])
    kept = r["snapshot"]["id"]
    orphan = "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
    (_snap_dir(orphan)).mkdir(parents=True)
    (_snap_dir(orphan) / "mem").write_bytes(b"left by a snapshot whose answer came too late")
    stack["conductor"].report_host(context.get_admin_context(), {"name": "node1", "user_snapshots": [kept, orphan, "../etc"]})
    assert not _snap_dir(orphan).exists()
    assert (_snap_dir(kept) / "snapshot.json").exists()


def test_the_agent_reports_only_snapshot_directories_that_have_not_changed_for_a_while(stack, tmp_path):
    base_dir = pathlib.Path(CONF.state_path) / "user-snapshots"
    base_dir.mkdir(parents=True, exist_ok=True)
    old, new = "11111111-2222-4333-8444-555555555555", "66666666-7777-4888-9999-aaaaaaaaaaaa"
    for name in (old, new, "not-a-uuid"):
        (base_dir / name).mkdir()
    (base_dir / "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff").symlink_to(tmp_path)
    then = time.time() - stack["agent"].SNAPSHOT_REPORT_AFTER_S - 60
    for name in (old, "not-a-uuid"):
        os.utime(base_dir / name, (then, then))
    assert stack["agent"].user_snapshots_for_report() == [old]


def test_rows_left_in_creating_or_deleting_by_a_stopped_api_worker_are_finished(stack):
    _template(stack)
    sb = _sandbox(stack)
    ctx = context.get_admin_context()
    st, r = _snap(stack, sb["id"])
    deleting = r["snapshot"]["id"]
    creating = "0b6f3c1e-2d4a-4b5c-9d8e-7f6a5b4c3d2e"
    db.snapshot_create(ctx, {"id": creating, "project_id": r["snapshot"]["project_id"], "sandbox_id": sb["id"],
                             "template_id": "t", "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 512,
                             "disk_gb": 1, "status": "creating"})
    _snap_dir(creating).mkdir(parents=True)
    old = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(hours=1)
    db.snapshot_update(ctx, deleting, {"status": "deleting", "updated_at": old})
    db.snapshot_update(ctx, creating, {"updated_at": old})
    assert stack["conductor"].reconcile(ctx)["snapshots_fixed"] == 2
    for snap_id in (deleting, creating):
        assert db.snapshot_get(ctx, snap_id, include_deleted=True)["status"] == "deleted"
        assert not _snap_dir(snap_id).exists()
    # a fresh one is left alone: its API worker may still be on it
    fresh = "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
    db.snapshot_create(ctx, {"id": fresh, "project_id": "p", "sandbox_id": sb["id"], "template_id": "t",
                             "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 512, "disk_gb": 1,
                             "status": "creating"})
    assert stack["conductor"].reconcile(ctx)["snapshots_fixed"] == 0
    assert db.snapshot_get(ctx, fresh)["status"] == "creating"


# -- 4 -------------------------------------------------------------------------------------------------------------
def test_the_event_stream_is_opened_again_after_a_snapshot_and_after_the_resume_of_a_paused_one(stack, monkeypatch):
    _template(stack)
    sb = _sandbox(stack)
    shim = _shim(stack, sb["id"])
    opened = []
    monkeypatch.setattr(shim, "_start_guest_events", lambda: opened.append(shim.state))
    st, r = _snap(stack, sb["id"])
    assert st == 201, r
    assert opened == ["running"]                          # at once: the VM went on
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", {"action": "pause"})
    assert st == 200, r
    st, r = _snap(stack, sb["id"])
    assert st == 201, r
    assert opened == ["running"]                          # a paused guest answers nothing: not yet
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", {"action": "resume"})
    assert st == 200, r
    assert opened == ["running", "running"]               # at its resume


def test_a_snapshot_is_refused_while_a_call_holds_a_guest_connection(stack):
    _template(stack)
    sb = _sandbox(stack)
    shim = _shim(stack, sb["id"])
    g = shim._acquire()
    try:
        with pytest.raises(InvalidState):
            shim.take_snapshot(str(_snap_dir("2d3e4f5a-6b7c-4d8e-9fa0-b1c2d3e4f5a6")))
    finally:
        shim._release(g)
    assert shim._guest_calls_in_flight() == 0


# -- 2 and 5 -------------------------------------------------------------------------------------------------------
def test_move_and_copy_refuse_a_link_the_vmm_put_in_its_jail(tmp_path):
    victim = tmp_path / "another-projects-mem"
    victim.write_bytes(b"ANOTHER PROJECT'S GUEST MEMORY")
    jail = tmp_path / "jail"
    jail.mkdir()
    out = tmp_path / "snap"
    out.mkdir()
    (jail / "scratch.ext4").symlink_to(victim)
    (jail / "user-snap.mem").symlink_to(victim)
    with pytest.raises(OSError):                      # ELOOP: opened without following links
        fc._copy_regular(jail / "scratch.ext4", out / "scratch.ext4")
    with pytest.raises(OSError):
        fc._move(jail / "user-snap.mem", out / "mem")
    assert sorted(p.name for p in out.iterdir()) == []
    hard = jail / "user-snap.vmstate"
    os.link(victim, hard)                             # a hard link to a file the VMM could reach
    with pytest.raises(base.EngineError):
        fc._move(hard, out / "vmstate")
    assert victim.read_bytes() == b"ANOTHER PROJECT'S GUEST MEMORY"


def test_move_and_copy_carry_a_regular_file(tmp_path):
    jail = tmp_path / "jail"
    jail.mkdir()
    out = tmp_path / "snap"
    out.mkdir()
    (jail / "user-snap.mem").write_bytes(b"guest memory")
    fc._move(jail / "user-snap.mem", out / "mem")
    assert (out / "mem").read_bytes() == b"guest memory" and not (jail / "user-snap.mem").exists()
    with open(jail / "scratch.ext4", "wb") as f:
        f.write(b"head")
        f.seek(8 << 20)
        f.write(b"tail")
    fc._copy_regular(jail / "scratch.ext4", out / "scratch.ext4")
    assert (out / "scratch.ext4").read_bytes()[-4:] == b"tail"
    assert (out / "scratch.ext4").stat().st_blocks * 512 < (8 << 20)          # the hole stays a hole


class _FakeVMMApi:
    """PUT /snapshot/create as a jailed Firecracker answers it: the two files written in the jail."""

    def __init__(self, workdir: pathlib.Path):
        self.workdir = workdir
        self.puts = []

    def put(self, path, body):
        self.puts.append((path, body))
        (self.workdir / body["snapshot_path"]).write_bytes(b"vmstate")
        (self.workdir / body["mem_file_path"]).write_bytes(b"memory")


def _engine_and_handle(tmp_path, monkeypatch, scratch_is_link=False):
    eng = fc.FirecrackerEngine(use_jailer=False)
    work = tmp_path / "jail"
    work.mkdir()
    tpl = tmp_path / "tpl-snap"
    tpl.mkdir()
    (tpl / "rootfs.ext4").write_bytes(b"template rootfs")
    (work / "rootfs.ext4").write_bytes(b"what the VMM put in the jail")
    victim = tmp_path / "victim"
    victim.write_bytes(b"service configuration")
    if scratch_is_link:
        (work / "scratch.ext4").symlink_to(victim)
    else:
        (work / "scratch.ext4").write_bytes(b"scratch")
    handle = base.VMHandle(sandbox_id="sb-1", engine="firecracker", workdir=work, api_socket=tmp_path / "api.sock",
                           state="running", meta={"jailed": True, "size": {"vcpus": 1, "memory_mb": 8192}})
    api = _FakeVMMApi(work)
    timeouts = []

    def fake_api(h, timeout=None):
        timeouts.append(timeout)
        return api

    monkeypatch.setattr(eng, "_api", fake_api)
    monkeypatch.setattr(eng, "pause", lambda h: None)
    monkeypatch.setattr(eng, "resume", lambda h: None)
    monkeypatch.setattr(eng, "host_fingerprint", lambda: "fp")
    monkeypatch.setattr(eng, "version", lambda: "test")
    started = base.Snapshot(id="tpl", engine="firecracker", directory=tpl, files={"rootfs": "rootfs.ext4"},
                            host_fingerprint="fp", vcpus=1, memory_mb=8192, network=False, meta={})
    return eng, handle, started, timeouts, victim


def test_a_snapshot_links_the_rootfs_it_started_from_and_sizes_its_timeout(tmp_path, monkeypatch):
    eng, handle, started, timeouts, _ = _engine_and_handle(tmp_path, monkeypatch)
    out = tmp_path / "out"
    eng.snapshot(handle, out, snapshot_id="s1", base_snapshot=started)
    assert (out / "rootfs.ext4").read_bytes() == b"template rootfs"
    assert os.stat(out / "rootfs.ext4").st_ino == os.stat(started.path("rootfs")).st_ino
    assert (out / "vmstate").read_bytes() == b"vmstate" and (out / "mem").read_bytes() == b"memory"
    assert timeouts[0] == pytest.approx(30 + 8192 / 100)                       # 8 GiB: about 112 s, not 10


def test_a_snapshot_refuses_a_scratch_disk_the_vmm_replaced_with_a_link(tmp_path, monkeypatch):
    eng, handle, started, _, victim = _engine_and_handle(tmp_path, monkeypatch, scratch_is_link=True)
    out = tmp_path / "out"
    with pytest.raises(OSError):
        eng.snapshot(handle, out, snapshot_id="s1", base_snapshot=started)
    assert not (out / "scratch.ext4").exists()
    assert victim.read_bytes() == b"service configuration"


def test_a_failing_snapshot_pass_stops_neither_the_reconcile_nor_a_hosts_report(stack, monkeypatch):
    ctx = context.get_admin_context()

    def broken(*a, **kw):
        raise RuntimeError("(1054, \"Unknown column 'snapshots.fork'\")")      # new code before its schema

    monkeypatch.setattr(db, "snapshot_stale", broken)
    monkeypatch.setattr(db, "snapshot_list", broken)
    pruned = []
    monkeypatch.setattr(stack["conductor"].agent, "prune_templates", lambda *a, **kw: pruned.append(a), raising=False)
    assert stack["conductor"].reconcile(ctx)["snapshots_fixed"] == 0
    assert pruned                                         # the passes after it ran
    stack["conductor"].report_host(ctx, {"name": "node1", "user_snapshots": ["9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"],
                                         "live": []})

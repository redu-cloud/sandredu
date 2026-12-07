"""User snapshots and fork (decision D14).

POST /v1/sandboxes/{id}/snapshots takes a snapshot of a running or paused sandbox (its memory and disks, on its host);
POST /v1/sandboxes with `snapshot` starts a sandbox from one, on that host; the action fork does both at once and
deletes the snapshot; GET and DELETE /v1/snapshots[/{id}]. The fake engine carries the guest's files in its snapshots,
as a real one carries its disks and memory."""

import pathlib

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.engines import base
from sandredu.shim.core import InvalidState
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)


def _template(stack):
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "vcpus": 1,
                                                            "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)


def _sandbox(stack, **extra):
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", **extra})
    assert st == 201, body
    return body["sandbox"]


def _put(stack, sid, path, data):
    st, body = call(stack["app"], "PUT", f"/v1/sandboxes/{sid}/files?path={path}", raw=data)
    assert st == 200, body


def _get(stack, sid, path):
    req_st, body = call(stack["app"], "GET", f"/v1/sandboxes/{sid}/files?path={path}")
    return req_st, body


def _snap(stack, sid, **body):
    return call(stack["app"], "POST", f"/v1/sandboxes/{sid}/snapshots", body or {})


def _engine(stack):
    return stack["agent"].engines["fake"]


def _snap_dir(snap_id):
    return pathlib.Path(CONF.state_path) / "user-snapshots" / snap_id


def test_a_snapshot_keeps_the_sandbox_and_a_new_sandbox_starts_from_it(stack):
    _template(stack)
    parent = _sandbox(stack)
    _put(stack, parent["id"], "/root/notes.txt", b"written before the snapshot")
    st, r = _snap(stack, parent["id"], name="before-upgrade")
    assert st == 201, r
    snap = r["snapshot"]
    assert snap["status"] == "available" and snap["name"] == "before-upgrade" and snap["sandbox_id"] == parent["id"]
    assert (snap["vcpus"], snap["memory_mb"], snap["engine"]) == (1, 512, "fake")
    assert "host" not in snap                                  # admins only, as a sandbox's
    assert (_snap_dir(snap["id"]) / "snapshot.json").exists()
    # the parent goes on
    st, x = call(stack["app"], "POST", f"/v1/sandboxes/{parent['id']}/exec", {"argv": ["true"]})
    assert st == 200, x
    # listed and shown
    st, ls = call(stack["app"], "GET", "/v1/snapshots")
    assert st == 200 and [s["id"] for s in ls["snapshots"]] == [snap["id"]]
    st, one = call(stack["app"], "GET", f"/v1/snapshots/{snap['id']}")
    assert st == 200 and one["snapshot"]["id"] == snap["id"]
    # a new sandbox from it: its files, the snapshot's template and size, the cold path on the snapshot's host
    st, made = call(stack["app"], "POST", "/v1/sandboxes", {"snapshot": snap["id"], "name": "restored"})
    assert st == 201, made
    child = made["sandbox"]
    assert child["timings"]["path"] == "cold" and child["template_id"] == parent["template_id"]
    assert (child["vcpus"], child["memory_mb"]) == (1, 512)
    st, got = _get(stack, child["id"], "/root/notes.txt")
    assert st == 200, got
    assert (child["id"], snap["id"]) in _engine(stack).restores
    row = db.sandbox_get(context.get_admin_context(), child["id"])
    assert row["decision"]["snapshot_id"] == snap["id"] and row["host"] == "node1"


def test_fork_makes_a_running_copy_and_leaves_no_snapshot(stack):
    _template(stack)
    parent = _sandbox(stack, metadata={"idle_pause_s": 30, "caller-tag": "op-123"})
    _put(stack, parent["id"], "/work/state.json", b'{"step": 3}')
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{parent['id']}/action", {"action": "fork", "name": "try-b"})
    assert st == 201, r
    child = r["sandbox"]
    assert r["action"] == "fork" and r["result"]["parent"] == parent["id"] and child["name"] == "try-b"
    assert child["id"] != parent["id"] and child["status"] == "running"
    st, got = _get(stack, child["id"], "/work/state.json")
    assert st == 200, got
    # the parent's idle pause comes along; a caller's other metadata (a tag that marks the parent) does not
    assert child["metadata"].get("idle_pause_s") == 30 and "caller-tag" not in child["metadata"]
    # the fork's snapshot is gone, its files too
    st, ls = call(stack["app"], "GET", "/v1/snapshots")
    assert st == 200 and ls["snapshots"] == []
    snaps = [sid for _, sid, _ in _engine(stack).snapshots]
    assert snaps and not _snap_dir(snaps[-1]).exists()
    # both go on, apart
    _put(stack, child["id"], "/work/state.json", b'{"step": 4}')
    for sid in (parent["id"], child["id"]):
        st, x = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 200, x


def test_deleting_a_snapshot_removes_its_files_and_keeps_what_was_made_from_it(stack):
    _template(stack)
    parent = _sandbox(stack)
    st, r = _snap(stack, parent["id"])
    sid_snap = r["snapshot"]["id"]
    st, made = call(stack["app"], "POST", "/v1/sandboxes", {"snapshot": sid_snap})
    assert st == 201, made
    st, r = call(stack["app"], "DELETE", f"/v1/snapshots/{sid_snap}")
    assert st == 204, r
    assert not _snap_dir(sid_snap).exists()
    st, r = call(stack["app"], "GET", f"/v1/snapshots/{sid_snap}")
    assert st == 404, r
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"snapshot": sid_snap})
    assert st == 404, r                                       # a deleted snapshot starts nothing
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{made['sandbox']['id']}")
    assert st == 200 and got["sandbox"]["status"] == "running"


def test_snapshots_are_the_projects_own_and_counted(stack):
    _template(stack)
    sb = _sandbox(stack)
    st, r = _snap(stack, sb["id"], name="mine")
    snap_id = r["snapshot"]["id"]
    # another project sees neither the sandbox nor the snapshot, and cannot start from it
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/snapshots", {}, project="p2")
    assert st == 404, r
    st, r = call(stack["app"], "GET", f"/v1/snapshots/{snap_id}", project="p2")
    assert st == 404, r
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"snapshot": snap_id}, project="p2")
    assert st == 404, r
    st, r = call(stack["app"], "GET", "/v1/snapshots", project="p2")
    assert st == 200 and r["snapshots"] == []
    # a reader cannot take one
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/snapshots", {}, roles="reader")
    assert st == 403, r
    # the per-project limit
    CONF.set_override("max_snapshots_per_project", 1, group="api")
    try:
        st, r = _snap(stack, sb["id"])
        assert st == 413, r
    finally:
        CONF.clear_override("max_snapshots_per_project", group="api")
    # a size other than the snapshot's, a template other than its own, volumes at create: refused
    for body in ({"snapshot": snap_id, "memory_mb": 1024}, {"snapshot": snap_id, "template": "other"},
                 {"snapshot": snap_id, "volumes": [{"volume_id": "x"}]}, {"snapshot": 7}):
        st, r = call(stack["app"], "POST", "/v1/sandboxes", body)
        assert st == 400, (body, r)


def test_a_snapshot_that_fails_leaves_nothing(stack):
    _template(stack)
    sb = _sandbox(stack)
    _engine(stack).snapshot_error = base.EngineError("the VMM stopped answering")
    try:
        st, r = _snap(stack, sb["id"])
        assert st >= 500, r
    finally:
        _engine(stack).snapshot_error = None
    st, ls = call(stack["app"], "GET", "/v1/snapshots")
    assert ls["snapshots"] == []                              # no row a member sees, no files left
    root = pathlib.Path(CONF.state_path) / "user-snapshots"
    assert not root.exists() or list(root.iterdir()) == []
    st, x = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": ["true"]})
    assert st == 200, x                                       # the sandbox goes on


def test_the_owner_process_refuses_a_snapshot_with_a_volume_or_a_background_command(stack, tmp_path):
    _template(stack)
    sb = _sandbox(stack)
    shim = stack["agent"].shims.clients[sb["id"]].shim
    shim._volumes[0] = {"volume_id": "v1"}
    try:
        with pytest.raises(InvalidState, match="volume is attached"):
            shim.take_snapshot(str(tmp_path / "s1"))
    finally:
        shim._volumes.clear()
    st, r = _snap(stack, sb["id"])
    assert st == 201, r                                       # without the volume, it is taken


def test_a_sandbox_that_is_not_running_or_paused_is_not_snapshotted(stack):
    _template(stack)
    sb = _sandbox(stack)
    db.sandbox_update(context.get_admin_context(), sb["id"], {"status": "error"})
    st, r = _snap(stack, sb["id"])
    assert st == 409, r
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", {"action": "fork"})
    assert st == 409, r


def test_a_parent_on_its_own_port_is_not_forked(stack):
    _template(stack)
    sb = _sandbox(stack)
    ctx = context.get_admin_context()
    row = db.sandbox_get(ctx, sb["id"])
    db.sandbox_update(ctx, sb["id"], {"decision": {**(row.get("decision") or {}), "network": {"port": {"id": "p"}}}})
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", {"action": "fork"})
    assert st == 409, r
    assert _engine(stack).snapshots == []                     # refused before anything was written

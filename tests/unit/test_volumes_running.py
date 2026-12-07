"""Cinder volumes attached to and detached from running sandboxes (docs/volumes.md): the API's checks and its record
of them (the sandbox row's `volumes`, changed under the row's lock), the agent's free slot and its one operation at a
time per sandbox, a delete during an attach, the owner process's unmount (busy, force), and failures half way."""

import json
import re
import subprocess
import threading

import pytest

from sandredu import guest_client
from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.db import api as db
from sandredu.shim import core
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_volumes import VOL, VOL2, cloud  # noqa: F401  (fixture reused)

VOL3 = "0b5c3f00-0000-4000-8000-000000000003"


def _running(cloud, warm=False) -> str:
    if warm:
        cloud["conductor"].plan_warm()
        wait_warm(1)
    st, body = call(cloud["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201, body
    assert body["sandbox"]["timings"]["path"] == ("warm" if warm else "cold")
    return body["sandbox"]["id"]


def _records(cloud, sid):
    p = cloud["records"] / f"{sid}.json"
    return json.loads(p.read_text()) if p.exists() else []


# what of this host's env these tests keep (review of 90dd26f: a list of names to drop missed many secrets' names)
_ENV_KEEP = {"PATH", "HOME", "LANG", "LANGUAGE", "TERM", "TMPDIR", "TMP", "TEMP", "USER", "LOGNAME", "SHELL", "PWD",
             "VIRTUAL_ENV", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONHASHSEED", "PYTHONUNBUFFERED"}


@pytest.fixture(autouse=True)
def _no_secrets_for_what_runs(monkeypatch):
    """What these tests start (sh, busybox, awk, the scripts' tools) gets only the env they need: a process that
    crashes leaves a core dump with its env in it, which apport keeps and whoopsie sends on (a scratch test of the
    tenth review crashed busybox, and whoopsie tried to send the report; RUNLOG 2026-11-14)."""
    import os

    for k in list(os.environ):
        if k not in _ENV_KEEP and not k.startswith(("LC_", "PYTEST_", "COV_", "COVERAGE_")):
            monkeypatch.delenv(k)


def _vol(argv) -> tuple:
    """(the volume script, its $1 and on) when `argv` runs one of them, else (None, []). Since the review of a7bf08c
    the shim runs them through `env -i` (core.volume_script), so the script is no longer argv[2]."""
    for script in (core.VOLUME_MOUNT, core.VOLUME_UNMOUNT):
        if script in argv:
            return script, list(argv[argv.index(script) + 2:])
    return None, []


def _guest(monkeypatch, unmount=None, mount=None):
    """The guest's answers to the volume scripts: `unmount(force) -> (exit, stdout, stderr)`, likewise `mount`."""
    real = guest_client.GuestClient.exec

    def exec_(self, argv, *a, **kw):
        script, args = _vol(argv)
        if script == core.VOLUME_UNMOUNT and unmount is not None:
            code, out, err = unmount(args[1] == "1")
            if code == 0:                       # the script's last line once the volume is out
                out += f"{core.VOLUME_OUT}\n".encode()
            return {"exit_code": code, "stdout": out, "stderr": err}
        if script == core.VOLUME_MOUNT and mount is not None:
            code, out, err = mount()
            if code == 0:                       # its last line, and whether it formatted
                out = f"{core.VOLUME_MOUNTED} {out.strip().decode() or '0'}\n".encode()
            return {"exit_code": code, "stdout": out, "stderr": err}
        return real(self, argv, *a, **kw)

    monkeypatch.setattr(guest_client.GuestClient, "exec", exec_)


def test_a_volume_attaches_to_a_running_sandbox_and_detaches_again(cloud):
    app, cinder = cloud["app"], cloud["cinder"]
    sid = _running(cloud, warm=True)                     # a warm VM's snapshot has the slots too
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})
    assert st == 200, body
    want = {"volume_id": VOL, "mount_path": "/work", "guest_device": "vdc", "formatted": False, "status": "attached"}
    assert body["volume"] == want
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == [want]
    assert call(app, "GET", f"/v1/sandboxes/{sid}/volumes", roles="reader")[1]["volumes"] == [want]
    assert cinder.calls == [("create", VOL, sid, "node1", "rw"), ("complete", "att-1")]
    recs = _records(cloud, sid)
    assert [(r["slot"], r["mount_path"], r["state"]) for r in recs] == [(0, "/work", "attached")]
    # the agent's list says what it holds, without the connection's details (they may hold a CHAP secret)
    listed = cloud["agent"].volume_list(None, sid)["volumes"]
    assert listed == [{"volume_id": VOL, "attachment_id": "att-1", "slot": 0, "mount_path": "/work",
                       "state": "attached", "connected": True}]

    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL2})
    assert st == 200 and body["volume"]["guest_device"] == "vdd", body       # the next free slot
    st, _ = call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")
    assert st == 204
    assert ("delete", "att-1") in cinder.calls and ("disconnect", 1, "/dev/sdb") in cloud["brick"].calls
    assert [r["volume_id"] for r in _records(cloud, sid)] == [VOL2]
    assert [v["volume_id"] for v in call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]] == [VOL2]
    events = call(app, "GET", f"/v1/sandboxes/{sid}/events")[1]["events"]
    detached = [e["data"] for e in events if e["kind"] == "volume.detached"]
    assert detached and detached[0]["volume_id"] == VOL and detached[0]["in_vm"] and detached[0]["unmounted"]
    # its slot is free again
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st == 200 and body["volume"]["guest_device"] == "vdc", body
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    app.drain()
    cloud["agent"].drain()
    made = {f"att-{i}" for i in range(1, cinder.n + 1)}
    assert {c[1] for c in cinder.calls if c[0] == "delete"} == made == {"att-1", "att-2", "att-3"}
    assert not _records(cloud, sid)


def test_attach_and_detach_refusals_ask_nothing_of_cinder(cloud, monkeypatch):
    app, seen = cloud["app"], cloud["volumes"]
    seen[VOL3] = {"id": VOL3, "status": "available", "size": 1, "encrypted": False}
    # as Cinder finds a volume: by its id in capitals too (measured, RUNLOG 2026-11-12)
    monkeypatch.setattr(api_app, "_cinder_volume_as_caller", lambda ctx, vid: seen.get(vid.lower()))
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})[0] == 200
    n = len(cloud["cinder"].calls)
    cases = [({"id": VOL}, 409, "attached in sandbox"),                       # once per sandbox
             ({"id": VOL.upper()}, 409, "attached in sandbox"),               # under any spelling
             ({"id": VOL2, "mount_path": "/work"}, 409, "at /work"),          # one volume per path
             ({"id": VOL2, "mount_path": "/work\\x"}, 400, "backslashes"),
             ({"id": "nope"}, 404, "volume nope not found"),
             ({"mount_path": "/x"}, 400, "needs its Cinder volume's id")]
    for body, want, msg in cases:
        st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", body)
        assert st == want and msg in json.dumps(out), (body, st, out)
    seen[VOL2]["status"] = "in-use"
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL2})
    assert st == 409 and "only an available volume" in json.dumps(out), out
    seen[VOL2]["status"] = "available"
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL2})[0] == 200
    n = len(cloud["cinder"].calls)
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL3})
    assert st == 409 and "as many as its host has volume slots (2)" in json.dumps(out), out
    # a reader may list but not attach; another project sees no sandbox
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL3}, roles="reader")[0] == 403
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL3}, project="p2")[0] == 404
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL3}")[0] == 404
    # paused by its owner: resume first (an idle pause is woken instead)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})[0] == 200
    st, out = call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")
    assert st == 409 and "resume it to detach" in json.dumps(out), out
    assert call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})[0] == 200
    assert len(cloud["cinder"].calls) == n                   # none of these reached Cinder
    # an engine without slots on the sandbox's host
    monkeypatch.setattr(type(cloud["agent"].engines["fake"]), "volume_slots", 0)
    cloud["agent"].report()
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL3})
    # the host and its option go to the API's log only (P30; tests/unit/test_error_hosts.py)
    assert st == 400 and "cannot have volumes on the host this sandbox runs on" in json.dumps(out), out


def test_the_agent_refuses_a_paused_vm_and_a_full_one_before_cinder(cloud):
    """Checked again on the host: the API's view of the status and of the slots can be behind the VM's."""
    agent = cloud["agent"]
    sid = _running(cloud)
    shim = agent.shims.client(sid).shim
    shim.pause(reason="api")
    try:
        agent.volume_attach(None, sid, VOL, "/work")
        raise AssertionError("attached to a paused VM")
    except Exception as e:  # noqa: BLE001
        assert "resume it" in str(e), e
    shim.resume()
    shim._volumes = {0: {"volume_id": "x", "guest_device": "vdc"}, 1: {"volume_id": "y", "guest_device": "vdd"}}
    try:
        agent.volume_attach(None, sid, VOL, "/work")
        raise AssertionError("attached with no free slot")
    except Exception as e:  # noqa: BLE001
        assert "no free volume slot (its VM has 2)" in str(e), e
    shim._volumes = {}
    assert not cloud["cinder"].calls


def test_a_busy_volume_is_detached_only_with_force(cloud, monkeypatch):
    app = cloud["app"]
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})[0] == 200
    _guest(monkeypatch, unmount=lambda force: (0, b"killed 4242 sleep\n", b"") if force else
           (10, b"", b"it is in use in the sandbox: umount: /work: target is busy.; held by: 4242(sleep)"))
    st, out = call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")
    assert st == 409 and "held by: 4242(sleep)" in json.dumps(out) and "force" in json.dumps(out), out
    # nothing let go of: still mounted, attached, recorded
    assert [v["status"] for v in call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]] == ["attached"]
    assert not [c for c in cloud["cinder"].calls if c[0] == "delete"] and len(_records(cloud, sid)) == 1
    assert cloud["agent"].engines["fake"].attached.get((sid, 0))
    st, _ = call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}?force=true")
    assert st == 204
    events = call(app, "GET", f"/v1/sandboxes/{sid}/events")[1]["events"]
    det = [e["data"] for e in events if e["kind"] == "volume.detached"]
    assert det[-1]["killed"] == ["4242 sleep"] and det[-1]["forced"] is True, det
    assert ("delete", "att-1") in cloud["cinder"].calls and not _records(cloud, sid)


def test_a_failed_attach_leaves_nothing_and_its_slot_free(cloud, monkeypatch):
    app, cinder = cloud["app"], cloud["cinder"]
    sid = _running(cloud)
    cloud["brick"].fail_connect = True
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st >= 500, out
    assert [c[0] for c in cinder.calls] == ["create", "delete"]
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []
    cloud["brick"].fail_connect = False
    # a blank volume and format false: the guest refuses to mount it; the slot goes back, the host lets go
    _guest(monkeypatch, mount=lambda: (4, b"", b"the volume holds no filesystem (format was not asked for)"))
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "format": False})
    assert st == 502 and "holds no filesystem" in json.dumps(out), out
    assert [c[0] for c in cinder.calls] == ["create", "delete", "create", "delete"]
    assert not cloud["agent"].engines["fake"].attached.get((sid, 0)) and not _records(cloud, sid)
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []
    _guest(monkeypatch, mount=lambda: (0, b"0\n", b""))
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st == 200 and out["volume"]["guest_device"] == "vdc", out


def test_a_volume_cinder_does_not_complete_is_unmounted_and_let_go(cloud, monkeypatch):
    """As Nova when attachment_complete fails: out of the guest and the slot, the host disconnects, the attachment
    goes."""
    app, cinder = cloud["app"], cloud["cinder"]
    sid = _running(cloud)
    forced = []
    _guest(monkeypatch, unmount=lambda force: forced.append(force) or (0, b"", b""))

    def complete(attachment_id):
        raise RuntimeError("Cinder POST /attachments/att-1/action: 500")

    cinder.attachment_complete = complete
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st >= 500, out
    assert forced == [True] and ("delete", "att-1") in cinder.calls and not _records(cloud, sid)
    assert not cloud["agent"].engines["fake"].attached.get((sid, 0))
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []


def test_a_volume_that_cannot_be_let_go_of_is_error_and_a_detach_finishes_it(cloud, monkeypatch):
    app, cinder = cloud["app"], cloud["cinder"]
    sid = _running(cloud)
    _guest(monkeypatch, mount=lambda: (5, b"", b"mkfs.ext4: I/O error"))
    real_delete = cinder.attachment_delete

    def delete(attachment_id):
        raise RuntimeError("Cinder DELETE /attachments/att-1: 503")

    cinder.attachment_delete = delete
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st == 502, out
    vols = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    assert [v["status"] for v in vols] == ["error"] and "I/O error" in vols[0]["fault"], vols
    assert len(_records(cloud, sid)) == 1                    # the host still holds it: the record says so
    cinder.attachment_delete = real_delete
    st, _ = call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")
    assert st == 204
    assert ("delete", "att-1") in cinder.calls and not _records(cloud, sid)
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []


def test_a_detach_of_a_volume_the_host_let_go_of_already_answers_204(cloud):
    """A detach whose answer was lost: the host has no record, so the API's entry goes."""
    app = cloud["app"]
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})[0] == 200
    cloud["agent"].volume_detach(None, sid, VOL)              # done on the host, the API never heard
    assert [v["status"] for v in call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]] == ["attached"]
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL.upper()}")[0] == 204
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []


def test_a_delete_during_an_attach_waits_for_it_and_lets_go_of_everything(cloud):
    app, agent, cinder = cloud["app"], cloud["agent"], cloud["cinder"]
    sid = _running(cloud)
    real_create = cinder.attachment_create
    answers = []

    def create(volume_id, instance_uuid, connector, mode="rw"):
        answers.append(agent.destroy(None, instance_uuid, reason="api"))     # the delete comes now
        return real_create(volume_id, instance_uuid, connector, mode)

    cinder.attachment_create = create
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert answers == [{"destroyed": sid, "deferred": True}]
    assert st == 409 and "destroyed during the volume attach" in json.dumps(out), (st, out)
    app.drain()
    agent.drain()
    assert [c[0] for c in cinder.calls] == ["create", "complete", "delete"]   # attached, then let go with the VM
    assert not _records(cloud, sid) and sid not in agent.shims.clients
    # and a later attach or detach finds it gone, before Cinder
    try:
        agent.volume_attach(None, sid, VOL2, "/x")
        raise AssertionError("attached to a destroyed sandbox")
    except Exception as e:  # noqa: BLE001
        assert "destroyed before the volume attach" in str(e), e
    assert len(cinder.calls) == 3


def test_two_attaches_at_once_take_different_slots(cloud):
    app = cloud["app"]
    sid = _running(cloud)
    got = []

    def attach(vid):
        got.append(call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": vid}))

    ts = [threading.Thread(target=attach, args=(v,)) for v in (VOL, VOL2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert sorted(st for st, _ in got) == [200, 200], got
    assert sorted(b["volume"]["guest_device"] for _, b in got) == ["vdc", "vdd"]
    vols = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    assert sorted(v["volume_id"] for v in vols) == [VOL, VOL2] and {v["status"] for v in vols} == {"attached"}


def test_an_api_pause_waits_for_no_volume_operation(cloud):
    """A pause under the guest's mount or unmount left it waiting in a paused VM until its timeout."""
    sid = _running(cloud)
    shim = cloud["agent"].shims.client(sid).shim
    with shim._held_awake():
        try:
            shim.pause(reason="api")
            raise AssertionError("paused during a volume operation")
        except core.InvalidState as e:
            assert "pause the sandbox after that" in str(e)
    assert shim.pause(reason="api")["state"] == "paused"


def test_the_unmount_script_parses_and_lets_an_unmounted_device_be(tmp_path):
    """The guest's script under the host's /bin/sh: a device that is not there, and one that is but has nothing
    mounted (the whole script runs: the scans, then the flush), end with nothing said."""
    assert subprocess.run(["sh", "-n", "-c", core.VOLUME_UNMOUNT]).returncode == 0
    r = subprocess.run(["sh", "-c", NO_KILL + core.VOLUME_UNMOUNT, "sandredu-volume", "vdzz-none", "0"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout == f"{core.VOLUME_OUT}\n" and r.stderr == "", r
    script = _script_on(tmp_path, "20 1 254:0 / / rw - ext4 /dev/vda rw\n", "/dev/vda / ext4 rw 0 0\n")
    r = subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", "1"], capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 0 and r.stdout == f"{core.VOLUME_OUT}\n" and r.stderr == "", r


def test_the_create_volumes_move_to_their_own_column_in_0008(tmp_path):
    """A database at 0007 keeps the create's volumes in `decision`; db sync puts them in `volumes`, which an attach
    to the running sandbox then changes."""
    import sys

    import sqlalchemy as sa

    url = f"sqlite:///{tmp_path}/m.db"
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = {url}\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db"]
    assert subprocess.run(run + ["sync"], capture_output=True, text=True).returncode == 0
    engine = sa.create_engine(url)
    vol = {"volume_id": VOL, "mount_path": "/data", "guest_device": "vdc", "formatted": True, "attachment_id": "a"}
    with engine.begin() as c:                                  # as a 0007 database looks
        c.execute(sa.text("ALTER TABLE sandboxes DROP COLUMN volumes"))
        c.execute(sa.text("UPDATE alembic_version SET version_num = '0007_sandbox_claimed_idx'"))
        for sid, status, decision in (("with", "running", {"path": "cold", "volumes_attached": [vol]}),
                                      ("without", "running", {"path": "warm"}),
                                      ("gone", "deleted", {"path": "cold", "volumes_attached": [vol]})):
            c.execute(sa.text("INSERT INTO sandboxes (id, template_id, engine, vcpus, memory_mb, disk_gb, status, "
                              "decision, created_at) VALUES (:i, 't', 'fake', 1, 512, 4, :s, :d, "
                              "'2026-11-13 10:00:00')"), {"i": sid, "s": status, "d": json.dumps(decision)})
    r = subprocess.run(run + ["sync"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    with engine.begin() as c:
        got = {i: (json.loads(v) if v else None) for i, v in c.execute(sa.text("SELECT id, volumes FROM sandboxes"))}
    assert got == {"with": [{"volume_id": VOL, "mount_path": "/data", "guest_device": "vdc", "formatted": True,
                             "status": "attached"}], "without": None, "gone": None}, got


def test_a_volumes_change_sees_the_others_entries():
    """Two changes of one sandbox's volumes in a row each keep the other's entry (the list is changed under the
    row's lock, never written back from an earlier read)."""
    ctx = context.get_admin_context()
    db.template_create(ctx, {"id": "t", "name": "t", "project_id": "p1", "engine": "fake", "status": "active"})
    db.sandbox_create(ctx, {"id": "s", "template_id": "t", "engine": "fake", "vcpus": 1, "memory_mb": 512,
                            "disk_gb": 4, "status": "running"})
    db.sandbox_volumes_change(ctx, "s", lambda row: (row.get("volumes") or []) + [{"volume_id": "a"}])
    db.sandbox_volumes_change(ctx, "s", lambda row: (row.get("volumes") or []) + [{"volume_id": "b"}])
    db.sandbox_update(ctx, "s", {"decision": {"post_claim_at": "x"}})       # another writer's whole `decision`
    assert [v["volume_id"] for v in db.sandbox_get(ctx, "s")["volumes"]] == ["a", "b"]


def test_the_client_cli_and_sdk_attach_list_and_detach(cloud):
    import pytest

    from sandredu import sdk
    from sandredu.client import APIError
    from tests.unit.test_client import _client

    c = _client(cloud["app"])
    sid = _running(cloud)
    v = c.volume_attach(sid, VOL, mount_path="/work", format=False)
    assert v == {"volume_id": VOL, "mount_path": "/work", "guest_device": "vdc", "formatted": False,
                 "status": "attached"}
    assert c.volume_list(sid) == [v] and c.sandbox_get(sid)["volumes"] == [v]
    with pytest.raises(APIError) as e:
        c.volume_attach(sid, VOL)
    assert e.value.status == 409
    c.volume_detach(sid, VOL, force=True)
    assert c.volume_list(sid) == []

    from unittest import mock

    from tests.unit.test_osc import run
    from sandredu.osc.v1 import sandboxes

    m = mock.Mock()
    m.volume_attach.return_value = v
    cols, row = run(sandboxes.AttachSandboxVolume, ["s1", VOL, "--mount-path", "/work", "--no-format"], m)
    assert m.volume_attach.call_args == mock.call("s1", VOL, mount_path="/work", format=False)
    assert dict(zip(cols, row))["guest_device"] == "vdc"
    run(sandboxes.DetachSandboxVolume, ["s1", VOL, "--force"], m)
    assert m.volume_detach.call_args == mock.call("s1", VOL, force=True)
    m.volume_list.return_value = [v]
    cols, rows = run(sandboxes.ListSandboxVolume, ["s1"], m)
    assert [dict(zip(cols, r))["mount_path"] for r in rows] == ["/work"]

    class Session:
        calls = []

        def post(self, url, json=None, **kw):
            self.calls.append(("POST", url, json))
            from tests.unit.test_sdk import _resp
            return _resp(200, {"volume": v})

        def delete(self, url, params=None, **kw):
            self.calls.append(("DELETE", url, params))
            from tests.unit.test_sdk import _resp
            return _resp(204, {})

    s = Session()
    sb = sdk.Sandbox.existing(id="s1")
    assert sb.attach_volume(s, VOL, mount_path="/work", format=None) == v
    sb.detach_volume(s, VOL, force=True)
    assert s.calls == [("POST", "sandboxes/s1/volumes", {"id": VOL, "mount_path": "/work"}),
                       ("DELETE", f"sandboxes/s1/volumes/{VOL}", {"force": "true"})]
    assert callable(sdk.Proxy.attach_volume) and callable(sdk.Proxy.detach_volume)


def test_a_detach_refused_by_a_vm_paused_meanwhile_leaves_the_volume_attached(cloud):
    """The row said running, the owner process had paused the VM: the detach is refused before it began, so the
    volume is still attached, not in error."""
    app = cloud["app"]
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})[0] == 200
    cloud["agent"].shims.client(sid).shim.pause(reason="api")              # behind the API's back
    st, out = call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")
    assert st == 409 and "volume_detach in state paused" in json.dumps(out), out
    vols = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    assert [v["status"] for v in vols] == ["attached"] and "fault" not in vols[0], vols
    assert len(_records(cloud, sid)) == 1 and not [c for c in cloud["cinder"].calls if c[0] == "delete"]


# -- review of 959dca9, 2026-11-13: each test failed on 959dca9 ------------------------------------------------------

def _unmount_functions(maj: int, mn: int, mountinfo: str = "/proc/self/mountinfo") -> str:
    """VOLUME_UNMOUNT up to its work (the functions), with the device number given and the mount table read from
    `mountinfo`."""
    head = core.VOLUME_UNMOUNT.split("\nsync\n", 1)[0]
    head = head.replace('''set -- $(cat "/sys/block/$name/dev" 2>/dev/null | tr ':' ' ') 0 0''', f"set -- {maj} {mn} 0 0")
    return head.replace("/proc/self/mountinfo", mountinfo) + "\n"


def test_the_unmount_script_finds_a_process_that_holds_the_volume(tmp_path):
    """`set -f` kept /proc/[0-9]*/... from expanding, so no holder was ever found: a busy detach named none, and a
    forced one killed none and failed (and with globs on, one stat over every process overflowed its arguments)."""
    import os
    import shutil

    d = tmp_path / "vol"
    d.mkdir()
    st = os.stat(d)
    holder = subprocess.Popen(["sleep", "30"], cwd=d)
    try:
        for shell in [["sh"]] + ([["busybox", "sh"]] if shutil.which("busybox") else []):
            script = _unmount_functions(os.major(st.st_dev), os.minor(st.st_dev)) + "holders\n"
            out = subprocess.run([*shell, "-c", script, "sandredu-volume", "vdz", "1"], capture_output=True,
                                 text=True, timeout=120).stdout.split()
            assert str(holder.pid) in out, (shell, out[:10])
    finally:
        holder.kill()
        holder.wait()


# prepended to every full run of the script on this host: kill, umount, mount, swapoff and blockdev only say what
# they would do (a function is found before a builtin or a program), so a test never signals a process or unmounts a
# real mount here, also as root (review of 8c5c302)
NO_KILL = ('kill() { echo "would-kill $*"; }\n'
           'umount() { echo "would-umount $*" >&2; return 1; }\n'
           'mount() { echo "would-mount $*" >&2; return 1; }\n'
           'swapoff() { echo "would-swapoff $*"; }\n'
           'blockdev() { return 0; }\n')


# the script's one read of /proc by pid that is not a fake's: its own ancestry (the guest agent and PID 1, which it
# never names); the guard in _script_on knows this text and drops only it
ANCESTORS = ('ancestors() {\n  p=$$\n  while [ -n "$p" ] && [ "$p" != 0 ]; do\n    echo "$p"\n'
             '    s=$(cat "/proc/$p/stat" 2>/dev/null) || break\n    s=${s##*") "}\n    set -- $s\n    p=$2\n'
             '  done\n}\n')


def _script_on(tmp_path, mountinfo: str, mounts: str = "", live: str = "", dev: str = "254:32",
               parts: dict | None = None, stacked: tuple = (), swaps: str = "", procs: dict | None = None,
               loops: dict | None = None) -> str:
    """The whole unmount script with a fake vdc (`dev`), mount table and /sys/fs: `mountinfo` for the script since
    the review of 3c40f7e, `mounts` (the /proc/self/mounts form) for the one before it; `live` a filesystem type
    whose /sys/fs entry for vdc exists (the filesystem still alive); `parts` vdc's partitions (name: major:minor);
    `stacked` devices built on vdc (its holders); `swaps` lines of /proc/swaps; `procs` fake processes (pid: the
    directory their cwd points at, or a dict with `cwd`, `mountinfo` and `ns`, their mount namespace); `loops` loop
    devices (name: backing file). No real process or loop device of this host is ever looked at."""
    import os

    mi, mo, sw = tmp_path / "mountinfo", tmp_path / "mounts", tmp_path / "swaps"
    mi.write_text(mountinfo)
    mo.write_text(mounts)
    sw.write_text("Filename\tType\tSize\tUsed\tPriority\n" + swaps)
    block = tmp_path / "block"
    (block / "vdc" / "holders").mkdir(parents=True, exist_ok=True)
    (block / "vdc" / "dev").write_text(dev + "\n")
    for part, num in (parts or {}).items():
        (block / "vdc" / part / "holders").mkdir(parents=True, exist_ok=True)
        (block / "vdc" / part / "dev").write_text(num + "\n")
    for h in stacked:
        (block / "vdc" / "holders" / h).mkdir(exist_ok=True)
    for loop, backing in (loops or {}).items():
        (block / loop / "loop").mkdir(parents=True, exist_ok=True)
        (block / loop / "loop" / "backing_file").write_text(backing + "\n")
    sysfs = tmp_path / "sysfs"
    sysfs.mkdir(exist_ok=True)
    if live:
        (sysfs / live / "vdc").mkdir(parents=True, exist_ok=True)
    proc = tmp_path / "procs"                  # only the fake processes: this host's own never count as holders here
    proc.mkdir(exist_ok=True)
    for pid, how in (procs or {}).items():
        how = how if isinstance(how, dict) else {"cwd": how}
        (proc / str(pid) / "ns").mkdir(parents=True, exist_ok=True)
        if how.get("ns"):                      # a file of its own: another inode than this host's namespace has
            (proc / str(pid) / "nsfile").write_text(how["ns"])
            how = {**how, "ns": str(proc / str(pid) / "nsfile")}
        for link, target in (("cwd", how.get("cwd")), ("ns/mnt", how.get("ns"))):
            if target and not (proc / str(pid) / link).is_symlink():
                os.symlink(target, proc / str(pid) / link)
        if how.get("mountinfo"):
            (proc / str(pid) / "mountinfo").write_text(how["mountinfo"])
    tmps = (tmp_path / "run", tmp_path / "tmp")  # where a remount makes its directories: the test's own
    for t in tmps:
        t.mkdir(exist_ok=True)
    script = NO_KILL + core.VOLUME_UNMOUNT.replace("/proc/self/mountinfo", str(mi)).replace(
        "/proc/self/mounts", str(mo)).replace("/proc/swaps", str(sw)).replace(
        '"/sys/block/$name', f'"{block}/$name').replace("/sys/block/loop", f"{block}/loop").replace(
        "/sys/fs/", f"{sysfs}/").replace(
        "for p in /proc/[0-9]*; do", f"for p in {proc}/[0-9]*; do").replace("pid=${p#/proc/}", f"pid=${{p#{proc}/}}").replace(
        "procs=/proc ", f"procs={proc} ").replace('tmps="/run /tmp /dev/shm /dev"', f'tmps="{tmps[0]} {tmps[1]}"')
    # a scan left on this host's processes would look at its real ones (a stub kills none, but the test lies): after
    # the replacements only the script's own ancestry (ancestors()) and its own namespace may come from /proc, by any
    # path, and no tool that lists processes may run (review of f5aade0: the guard could never fail; review of
    # 3bd4171: it keyed on the variable's name; review of e381d64: a relative proc/[0-9]* from / went through, and a
    # process's name could come from this host's /proc)
    # (review of a7bf08c: the whole body of ancestors() was dropped, so a scan put in it went through; now only the
    # text this guard knows)
    assert ANCESTORS in script, "ancestors() is not the text the guard knows: it could read this host's /proc"
    rest = script.replace(ANCESTORS, "").replace(str(proc), "FAKE").replace(str(tmp_path), "FAKE")
    rest = rest.replace("/proc/self/ns/mnt", "")
    assert "proc/" not in rest and "/proc" not in rest and not re.search(
        r"\b(ps|pgrep|pkill|pidof|fuser|lsof|killall)\b", rest), "a process scan would read this host's /proc"
    # an older script's remount made its directories in TMPDIR: the test's own too
    return script.replace(NO_KILL, NO_KILL + f"TMPDIR={tmps[0]}; export TMPDIR\n", 1)


def _awks(tmp_path):
    """Environments for each awk on this host, mawk first (the guest's: Ubuntu's default)."""
    import os
    import shutil

    out = []
    for name in ("mawk", "gawk", "busybox"):
        exe = shutil.which(name)
        if not exe:
            continue
        b = tmp_path / f"awk-{name}"
        b.mkdir(exist_ok=True)
        (b / "awk").write_text(f'#!/bin/sh\nexec {exe} {"awk " if name == "busybox" else ""}"$@"\n')
        (b / "awk").chmod(0o755)
        out.append({**os.environ, "PATH": f"{b}:{os.environ['PATH']}"})
    return out or [None]


MOUNTINFO_COVERED = """20 1 254:0 / / rw - ext4 /dev/vda rw
30 20 254:32 / /work rw - ext4 /dev/vdc rw
31 30 0:50 / /work/cache rw - tmpfs tmpfs rw
32 20 0:51 / /workshop rw - tmpfs tmpfs rw
"""


def test_a_detach_refuses_to_unmount_a_filesystem_mounted_on_the_volume(tmp_path):
    """A tmpfs over the volume's mount point (or under it) went with the detach's unmount, and its files with it:
    the detach now says so (exit 12) and leaves both as they are; the sandbox's delete detaches both."""
    script = _script_on(tmp_path, MOUNTINFO_COVERED, "/dev/vda / ext4 rw 0 0\n/dev/vdc /work ext4 rw 0 0\n"
                                                     "tmpfs /work/cache tmpfs rw 0 0\ntmpfs /workshop tmpfs rw 0 0\n")
    mi = tmp_path / "mountinfo"
    for mode in ("0", "1"):
        r = subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", mode], capture_output=True, text=True,
                           timeout=120)
        assert r.returncode == 12 and "/work/cache" in r.stderr and "/workshop" not in r.stderr, (mode, r)
    out = subprocess.run(["sh", "-c", _unmount_functions(254, 32, str(mi)) + "others\n", "x", "vdc", "0"],
                         capture_output=True, text=True, timeout=60).stdout.split()
    assert out == ["/work/cache"], out


def test_a_filesystem_the_volume_was_mounted_over_is_not_one_on_it(tmp_path):
    """Review of 3c40f7e: a tmpfs at /work before the volume was mounted over it counted as one on the volume, so
    every detach answered 409, also with force, and told the user to unmount /work, which takes the volume off."""
    script = _script_on(tmp_path, "20 1 254:0 / / rw - ext4 /dev/vda rw\n29 20 0:52 / /work rw - tmpfs tmpfs rw\n"
                                  "30 29 254:32 / /work rw - ext4 /dev/vdc rw\n"
                                  "33 30 254:32 /sub /work/b rw - ext4 /dev/vdc rw\n",
                        "/dev/vda / ext4 rw 0 0\ntmpfs /work tmpfs rw 0 0\n/dev/vdc /work ext4 rw 0 0\n"
                        "/dev/vdc /work/b ext4 rw 0 0\n")
    # the whole script, without force: not refused for "other filesystems" (it goes on to unmount, which fails
    # here without root, so it ends saying the volume is in use)
    r = subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", "0"], capture_output=True, text=True,
                       timeout=120)
    assert r.returncode != 12, (r.returncode, r.stderr)
    mi = tmp_path / "mountinfo"
    funcs = _unmount_functions(254, 32, str(mi))
    out = subprocess.run(["sh", "-c", funcs + "others\n", "x", "vdc", "0"], capture_output=True, text=True,
                         timeout=60).stdout.split()
    assert out == [], out
    # the volume's own mounts (a bind mount of it too), the newest first
    out = subprocess.run(["sh", "-c", funcs + "mounts\n", "x", "vdc", "0"], capture_output=True, text=True,
                         timeout=60).stdout.split()
    assert out == ["/work/b", "/work"], out


def test_the_unmount_script_never_names_its_own_ancestors(tmp_path):
    """Review of 3c40f7e: the guest agent runs the script and is its parent (PID 1 is init); a forced unmount killed
    the agent when it held a file of the volume (a read_file under way). The script's shells are not named either;
    started in /root, a volume mounted there was held by the script itself."""
    import os
    import sys

    d = tmp_path / "vol"
    d.mkdir()
    st = os.stat(d)
    script = _unmount_functions(os.major(st.st_dev), os.minor(st.st_dev)) + 'echo "ME $$ $PPID"\nholders\n'
    helper = (
        "import os, subprocess, sys\n"
        f"fd = os.open({str(d)!r}, os.O_RDONLY)\n"                  # the 'agent' holds the volume
        "r = subprocess.run(['sh', '-c', sys.argv[1], 'x', 'vdz', '1'], cwd=sys.argv[2], capture_output=True,\n"
        "                   text=True, timeout=120)\n"
        "print('AGENT', os.getpid()); print(r.stdout)\n")
    other = subprocess.Popen(["sleep", "30"], cwd=d)                  # a user's process on the volume
    try:
        r = subprocess.run([sys.executable, "-c", helper, script, str(d)], capture_output=True, text=True,
                           timeout=180)
        words = r.stdout.split()
        agent, me = words[words.index("AGENT") + 1], words[words.index("ME") + 1]
        named = [w for w in r.stdout.split("ME", 1)[1].split()[2:] if w.isdigit()]
        assert str(other.pid) in named and agent not in named and me not in named, (r.stdout, r.stderr)
    finally:
        other.kill()
        other.wait()


def test_an_attach_the_api_stopped_waiting_for_stays_error_and_a_detach_lets_go(cloud, monkeypatch):
    """The API's call timed out while the agent still waited on Cinder; asked at once, the agent had no record yet,
    so the entry went, and then the agent attached the volume: in use in Cinder, mounted, and no detach could
    find it (404)."""
    import oslo_messaging as messaging

    app, agent, cinder = cloud["app"], cloud["agent"], cloud["cinder"]
    sid = _running(cloud)
    gate = threading.Event()
    real_create = cinder.attachment_create

    def create(*a, **kw):
        gate.wait(10)                                   # Cinder slow to export the volume
        return real_create(*a, **kw)

    cinder.attachment_create = create
    real_attach = agent.volume_attach
    th = []

    def attach(ctx, host, *a, **kw):
        kw.pop("timeout", None)
        t = threading.Thread(target=real_attach, args=(ctx, *a), kwargs=kw, daemon=True)
        t.start()
        th.append(t)
        t.join(0.3)
        raise messaging.MessagingTimeout("Timed out waiting for a reply")

    app.agent.volume_attach = attach
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})
    assert st == 504, (st, out)
    vols = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    assert [v["status"] for v in vols] == ["error"] and "a detach lets go of it" in vols[0]["fault"], vols
    gate.set()
    th[0].join(10)
    assert [r["state"] for r in _records(cloud, sid)] == ["attached"]          # the agent finished the attach
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204
    assert ("delete", "att-1") in cinder.calls and not _records(cloud, sid)
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []


def test_the_agent_never_lets_go_while_the_owner_process_still_attaches(cloud, monkeypatch):
    """The agent's call to the owner process gave up (120 s) while the guest still formatted (up to 180 s): the
    agent disconnected the host and deleted the attachment, and the owner process then mounted the disconnected
    device. Now the agent takes the volume out through the owner process first (which waits for the attach there),
    and only then lets go."""
    from sandredu.agent.shims import InlineShimClient

    app, agent, cinder, brick = cloud["app"], cloud["agent"], cloud["cinder"], cloud["brick"]
    sid = _running(cloud)
    slow = threading.Event()
    _guest(monkeypatch, mount=lambda: (slow.wait(2), (0, b"1\n", b""))[1])
    real_call = InlineShimClient.call
    pending = []

    def call_(self, op, **args):
        if op != "volume_attach":
            return real_call(self, op, **args)
        t = threading.Thread(target=real_call, args=(self, op), kwargs=args, daemon=True)
        t.start()
        pending.append(t)
        t.join(0.3)
        if t.is_alive():
            raise TimeoutError("timed out")         # what ShimClient's socket raises when it gives up
        return None

    monkeypatch.setattr(InlineShimClient, "call", call_)
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})
    assert st >= 500, (st, out)
    pending[0].join(10)
    shim = agent.shims.client(sid).shim
    disconnects = [c for c in brick.calls if c[0] == "disconnect"]
    # out of the VM before the host let go, and nothing left anywhere
    assert not shim._volumes and not agent.engines["fake"].attached.get((sid, 0)), shim._volumes
    assert disconnects and ("delete", "att-1") in cinder.calls and not _records(cloud, sid)
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []
    events = call(app, "GET", f"/v1/sandboxes/{sid}/events")[1]["events"]
    kinds = [e["kind"] for e in events if e["kind"].startswith("volume.")]
    assert kinds == ["volume.attached", "volume.detached"], kinds          # mounted, then out, in that order


def test_an_attach_the_agent_cancelled_never_runs(cloud):
    """A cancelled attach that was still waiting in the owner process would put the device in after the host let
    go of it, by then perhaps another volume's device under the same name."""
    sid = _running(cloud)
    shim = cloud["agent"].shims.client(sid).shim
    assert shim.volume_detach(VOL, slot=0, force=True, cancel="att-9")["in_vm"] is False
    try:
        shim.volume_attach(0, "/dev/sdb", "/work", VOL, attachment_id="att-9")
        raise AssertionError("a cancelled attach ran")
    except core.InvalidState as e:
        assert "was cancelled" in str(e)
    assert not shim._volumes and not cloud["agent"].engines["fake"].attached.get((sid, 0))
    assert shim.volume_attach(0, "/dev/sdb", "/work", VOL, attachment_id="att-10")["guest_device"] == "vdc"


def test_a_failed_complete_whose_unmount_fails_keeps_the_volume_attached(cloud, monkeypatch):
    """Cinder's os-complete failed, then the guest would not unmount: the agent let go all the same, so the host
    pulled a device the guest still had mounted in a slot that still pointed at it."""
    app, agent, cinder, brick = cloud["app"], cloud["agent"], cloud["cinder"], cloud["brick"]
    sid = _running(cloud)
    _guest(monkeypatch, unmount=lambda force: (11, b"", b"it is still mounted after its users were killed: busy"))
    real_complete = cinder.attachment_complete

    def complete(attachment_id):
        raise RuntimeError("Cinder POST /attachments/att-1/action: 500")

    cinder.attachment_complete = complete
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})
    assert st >= 500, (st, out)
    shim = agent.shims.client(sid).shim
    assert not [c for c in brick.calls if c[0] == "disconnect"] and shim._volumes
    assert agent.engines["fake"].attached.get((sid, 0)) and len(_records(cloud, sid)) == 1
    assert [v["status"] for v in call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]] == ["error"]
    # once the guest lets go, a detach finishes it
    cinder.attachment_complete = real_complete
    _guest(monkeypatch, unmount=lambda force: (0, b"", b""))
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204
    assert not shim._volumes and ("delete", "att-1") in cinder.calls and not _records(cloud, sid)


def test_an_entry_left_attaching_is_taken_over_by_a_detach_once_stale(cloud):
    """An API process that stopped between its reserve and its last write left `attaching` for good: every
    attach and detach of the volume answered 409, and it took a slot."""
    import time

    app = cloud["app"]
    sid = _running(cloud)
    ctx = context.get_admin_context()

    def put(since):
        db.sandbox_volumes_change(ctx, sid, lambda row: [
            {"volume_id": VOL, "mount_path": "/work", "status": "attaching", "guest_device": None,
             "formatted": None, "since": since}])
    put(time.time())                                         # fresh: its call may still run
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 409
    assert api_app.API.VOLUME_STALE_S < 3600 if hasattr(api_app.API, "VOLUME_STALE_S") else True
    put(time.time() - 3600)                                  # an hour old: stale, taken over
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"] == []
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})[0] == 200


def test_a_fault_says_no_more_than_the_answer(cloud, monkeypatch):
    """The answer to a ConnectFailure hides the internal URL in its message (a bare 503); the fault written into
    the sandbox's volumes showed it to the owner."""
    from keystoneauth1 import exceptions as ks_exc

    app, cinder = cloud["app"], cloud["cinder"]
    sid = _running(cloud)
    _guest(monkeypatch, unmount=lambda force: (0, b"", b""))
    url = "http://10.20.0.5:8776/v3/attachments/att-1/action"

    def down(*a, **kw):
        raise ks_exc.ConnectFailure(f"Unable to establish connection to {url}: [Errno 111] refused")

    cinder.attachment_complete = down
    cinder.attachment_delete = down
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    vols = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    assert st == 503 and url not in str(out), (st, out)
    assert vols and vols[0]["status"] == "error" and url not in str(vols), vols


def test_a_volume_fault_carries_no_remote_traceback(cloud, monkeypatch):
    """Checked with P28, which fixed the sandbox's own fault: a volume's fault is written from the answer's detail
    (`_error_parts`), the first line of an error that crossed RPC, without the traceback oslo.messaging appends.
    Passes on the code before P28 too."""
    from tests.unit.test_faults import over_rpc

    app, cinder = cloud["app"], cloud["cinder"]
    sid = _running(cloud)
    _guest(monkeypatch, mount=lambda: (5, b"", b"mkfs.ext4: I/O error"))

    def delete(attachment_id):
        raise RuntimeError("Cinder DELETE /attachments/att-1: 503")

    cinder.attachment_delete = delete
    inner = app.agent

    class OverRPC:                         # the API's agent calls, each error as the AMQP driver hands it back
        def __getattr__(self, name):
            fn = getattr(inner, name)

            def through(*a, **kw):
                try:
                    return fn(*a, **kw)
                except Exception as e:  # noqa: BLE001
                    raise over_rpc(e) from None
            return through

    monkeypatch.setattr(app, "agent", OverRPC())
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st == 502 and "Traceback" not in str(out), out
    for roles in ("member,reader", "admin,member,reader"):
        vols = call(app, "GET", f"/v1/sandboxes/{sid}", roles=roles)[1]["sandbox"]["volumes"]
        assert [v["status"] for v in vols] == ["error"] and "I/O error" in vols[0]["fault"], vols
        assert "Traceback" not in vols[0]["fault"] and "test_faults.py" not in vols[0]["fault"], vols


def test_a_refused_detach_of_an_error_volume_keeps_it_error(cloud, monkeypatch):
    app, cinder = cloud["app"], cloud["cinder"]
    sid = _running(cloud)
    _guest(monkeypatch, mount=lambda: (5, b"", b"mkfs.ext4: I/O error"))

    def delete(attachment_id):
        raise RuntimeError("Cinder DELETE: 503")

    cinder.attachment_delete = delete
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})[0] == 502
    before = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    cloud["agent"].shims.client(sid).shim.pause(reason="api")              # behind the API's back
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 409
    after = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    assert after == before and after[0]["status"] == "error", (before, after)


def test_mount_paths_are_checked_as_the_guest_resolves_them(cloud, monkeypatch):
    """`//work` beside `/work` stacked two volumes on one directory, and `/./proc` passed the check for the
    system's directories; a volume inside another's mount path makes the outer one's detach take the inner."""
    app, seen = cloud["app"], cloud["volumes"]
    vol3 = "0b5c3f00-0000-4000-8000-000000000003"
    seen[vol3] = {"id": vol3, "status": "available", "size": 1, "encrypted": False}
    sid = _running(cloud)
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work/"})
    assert st == 200 and out["volume"]["mount_path"] == "/work", out
    for mp in ("//work", "/work/sub", "/"):
        st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL2, "mount_path": mp})
        assert st in (400, 409), (mp, st, out)
    for mp in ("/./proc", "//etc/x", "/a/../proc"):
        st, out = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL2, "mount_path": mp}]})
        assert st == 400, (mp, st, out)
    st, out = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [
        {"id": VOL2, "mount_path": "/a"}, {"id": vol3, "mount_path": "/a/b"}]})
    assert st == 400 and "inside another" in json.dumps(out), (st, out)
    # the agent checks too, with the same rule
    try:
        cloud["agent"].volume_attach(None, sid, VOL2, "/work/sub")
        raise AssertionError("attached inside another volume")
    except Exception as e:  # noqa: BLE001
        assert "is it, in it or around it" in str(e) or "is or is in or holds" in str(e) or "/work" in str(e), e


def test_a_row_from_before_0008_keeps_its_volumes_through_an_attach(cloud):
    """A row whose create's volumes are only in decision.volumes_attached (a conductor from before 0008): the view
    showed them, but the first attach wrote its own entry alone, and the create's volume could no longer be
    detached (404)."""
    app = cloud["app"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL, "mount_path": "/data"}]})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    ctx = context.get_admin_context()
    row = db.sandbox_get(ctx, sid)
    db.sandbox_update(ctx, sid, {"volumes": None, "decision": {**row["decision"], "volumes_attached": [
        {"volume_id": VOL, "mount_path": "/data", "guest_device": "vdc", "formatted": False}]}})
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL2, "mount_path": "/data2"})[0] == 200
    shown = [v["volume_id"] for v in call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]]
    assert shown == [VOL, VOL2], shown
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204


# -- review of 3c40f7e, 2026-11-13: each test failed on 3c40f7e ------------------------------------------------------

def test_the_guest_scripts_run_from_the_root_directory(cloud, monkeypatch):
    """The guest agent starts commands in /root, an allowed mount path: the unmount script then held the volume
    it was to unmount (its own working directory)."""
    from sandredu import guest_client

    app = cloud["app"]
    sid = _running(cloud)
    seen = []
    real = guest_client.GuestClient.exec

    def exec_(self, argv, *a, **kw):
        if _vol(argv)[0]:
            seen.append(kw.get("cwd"))
        return real(self, argv, *a, **kw)

    monkeypatch.setattr(guest_client.GuestClient, "exec", exec_)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/root"})[0] == 200
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204
    assert seen == ["/", "/"], seen


def _another_volume_operation_runs(agent, sid):
    """As an attach or detach of another volume of the sandbox marks itself (3c40f7e had only the lock)."""
    agent.VOLUME_OP_WAIT_S = 0.2
    if hasattr(agent, "VOLUME_LIST_WAIT_S"):
        agent.VOLUME_LIST_WAIT_S = 0.2
    lock = agent._volume_locks.setdefault(sid, threading.Lock())
    lock.acquire()
    getattr(agent, "_volume_running", {})[sid] = "another-volume"
    return lock


def test_refusals_while_another_volumes_operation_runs_keep_the_volume_as_it_was(cloud):
    """Review of 3c40f7e: the agent's list said busy while any volume operation of the sandbox ran, so a detach
    refused before it began made an attached volume `error`, and a refused attach left an `error` entry for a
    volume Cinder never saw."""
    app, agent, cinder = cloud["app"], cloud["agent"], cloud["cinder"]
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})[0] == 200
    n = len(cinder.calls)
    lock = _another_volume_operation_runs(agent, sid)
    try:
        assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 409
        assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL2, "mount_path": "/data"})[0] == 409
        vols = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    finally:
        getattr(agent, "_volume_running", {}).pop(sid, None)
        lock.release()
    assert [(v["volume_id"], v["status"]) for v in vols] == [(VOL, "attached")], vols
    assert len(cinder.calls) == n


def test_an_in_use_refusal_followed_by_another_operation_stays_attached(cloud, monkeypatch):
    app, agent = cloud["app"], cloud["agent"]
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})[0] == 200

    if hasattr(agent, "VOLUME_LIST_WAIT_S"):
        agent.VOLUME_LIST_WAIT_S = 0.2
    lock = agent._volume_locks[sid]
    done = threading.Event()

    def next_op():                    # queued behind the detach: begins as it ends, and runs a second
        with lock:
            getattr(agent, "_volume_running", {})[sid] = "another-volume"
            done.wait(1.0)
            getattr(agent, "_volume_running", {}).pop(sid, None)

    def unmount(force):
        threading.Thread(target=next_op, daemon=True).start()
        return 10, b"", b"it is in use in the sandbox: umount: /work: target is busy.; held by: 4242(sleep)"

    _guest(monkeypatch, unmount=unmount)
    try:
        assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 409
    finally:
        done.set()
    vols = call(app, "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["volumes"]
    assert vols[0]["status"] == "attached", vols


def test_a_cancel_counts_while_the_detach_still_waits(cloud):
    """Review of 3c40f7e: the token was added only once the detach had the owner process's lock, so an attach
    waiting for the same lock could run first."""
    import time

    sid = _running(cloud)
    shim = cloud["agent"].shims.client(sid).shim
    shim._vol_lock.acquire()                                  # an earlier volume operation still runs
    t = threading.Thread(target=shim.volume_detach, args=(VOL,), kwargs={"slot": 0, "force": True,
                                                                         "cancel": "att-7"}, daemon=True)
    t.start()
    time.sleep(0.3)
    try:
        assert "att-7" in shim._cancelled, shim._cancelled
    finally:
        shim._vol_lock.release()
        t.join(5)


def test_a_users_detach_cancels_an_attach_still_waiting(cloud, monkeypatch):
    """The detach a user asks for names the attachment too: an attach of it the agent gave up on never runs."""
    from sandredu.agent.shims import InlineShimClient

    app, agent = cloud["app"], cloud["agent"]
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})[0] == 200
    seen = []
    real = InlineShimClient.call

    def call_(self, op, **args):
        if op == "volume_detach":
            seen.append(args.get("cancel"))
        return real(self, op, **args)

    monkeypatch.setattr(InlineShimClient, "call", call_)
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204
    assert seen == ["att-1"], seen


# -- review of 8c5c302, 2026-11-13: each test failed on 8c5c302 ------------------------------------------------------

def test_a_filesystem_with_an_anonymous_device_number_is_still_unmounted(tmp_path):
    """btrfs (and the like) show an anonymous number in mountinfo's field 3, the device only as the source: the
    script found no mount of the volume and said it was out (exit 0) without trying to unmount it, so the slot went
    back to its placeholder under a mounted filesystem."""
    mi = ("20 1 254:0 / / rw - ext4 /dev/vda rw\n"
          "30 20 0:1048000 / /work rw,relatime shared:5 - btrfs /dev/vdc rw,space_cache=v2,subvolid=5,subvol=/\n"
          "31 30 0:50 / /work/cache rw - tmpfs tmpfs rw\n")
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, mi.replace("31 30 0:50 / /work/cache rw - tmpfs tmpfs rw\n", ""))
        r = subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", "0"], capture_output=True, text=True,
                           timeout=120, env=env)
        assert r.returncode == 10 and "would-umount /work" in r.stderr, r
        # a filesystem on it is found by the same rule
        script = _script_on(tmp_path, mi)
        r = subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", "1"], capture_output=True, text=True,
                           timeout=120, env=env)
        assert r.returncode == 12 and "/work/cache" in r.stderr, r


def test_the_script_says_out_only_once_the_filesystem_is_gone(tmp_path):
    """Review of 8c5c302: a delete's lazy detach of another filesystem can take a bind mount of the volume along,
    after which no mount of it is listed while it is still in use: the script ended with 0. Now it ends with 0 only
    once the volume's filesystem has no /sys/fs entry left."""
    for env in _awks(tmp_path):
        for fs in ("ext4", "xfs"):
            script = _script_on(tmp_path / fs, "20 1 254:0 / / rw - ext4 /dev/vda rw\n", live=fs) \
                if (tmp_path / fs).mkdir(exist_ok=True) is None else ""
            r = subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", "2"], capture_output=True, text=True,
                               timeout=120, env=env)
            assert r.returncode == 11 and "still in use" in r.stderr, (fs, r)
        script = _script_on(tmp_path / "gone", "20 1 254:0 / / rw - ext4 /dev/vda rw\n") \
            if (tmp_path / "gone").mkdir(exist_ok=True) is None else ""
        r = subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", "2"], capture_output=True, text=True,
                           timeout=120, env=env)
        assert r.returncode == 0, r


# -- review of 64c0019, 2026-11-13: each test failed on 64c0019 ------------------------------------------------------

ROOT_ONLY = "20 1 254:0 / / rw - ext4 /dev/vda rw\n"


def _run(script, mode, env=None):
    return subprocess.run(["sh", "-c", script, "sandredu-volume", "vdc", mode], capture_output=True, text=True,
                          timeout=120, env=env)


def test_a_mounted_partition_of_the_volume_is_unmounted_too(tmp_path):
    """The user partitioned the volume and mounted vdc1: no mount of vdc was listed, so the script said the volume
    was out (exit 0) while vdc1 was mounted, and the device left the VM under it."""
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, ROOT_ONLY + "31 20 254:33 / /data rw - ext4 /dev/vdc1 rw\n",
                            "/dev/vda / ext4 rw 0 0\n/dev/vdc1 /data ext4 rw 0 0\n", parts={"vdc1": "254:33"})
        r = _run(script, "0", env)
        assert r.returncode == 10 and "would-umount /data" in r.stderr, r


def test_a_device_or_swap_built_on_the_volume_refuses_the_detach(tmp_path):
    """A device-mapper or md device over the volume, or swap on one of its partitions, holds it with nothing mounted:
    the script said out (exit 0). Now 12 naming them (without force and with); a sandbox that goes turns swap off
    and ends 11 while a device is still built on it."""
    (tmp_path / "dm").mkdir()
    (tmp_path / "sw").mkdir()
    for env in _awks(tmp_path):
        script = _script_on(tmp_path / "dm", ROOT_ONLY, stacked=("dm-0",))
        for mode in ("0", "1"):
            r = _run(script, mode, env)
            assert r.returncode == 12 and "dm-0" in r.stderr, (mode, r)
        r = _run(script, "2", env)
        assert r.returncode == 11, r
        script = _script_on(tmp_path / "sw", ROOT_ONLY, parts={"vdc1": "254:33"},
                            swaps="/dev/vdc1\tpartition\t1048572\t0\t-2\n")
        r = _run(script, "1", env)
        assert r.returncode == 12 and "/dev/vdc1(swap)" in r.stderr, r


def test_what_holds_a_filesystem_no_mount_lists_is_named_or_killed(tmp_path):
    """Review of 64c0019: with the volume's filesystem alive where no mount of it is listed (a namespace no process is
    in, a mount a delete's lazy detach took along), the script ended 11 without looking for what held it: mode 0
    answered 502 instead of 409 naming it, and force killed nothing."""
    import os

    held = tmp_path / "held"
    held.mkdir()
    st = os.stat(held)
    num = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, ROOT_ONLY, live="ext4", dev=num, procs={4242: str(held)})
        r = _run(script, "0", env)
        assert r.returncode == 10 and "4242(" in r.stderr and "no mount of it is listed" in r.stderr, r
        r = _run(script, "1", env)
        # killed (here a stub, so it stays): 502 naming it (review of 3bd4171), nothing to mount again
        assert r.returncode == 11 and "would-kill -9 4242" in r.stdout and "after its users were killed" in r.stderr, r
        assert "4242(" in r.stderr and "mounted again" not in r.stderr, r


def test_a_holder_on_a_btrfs_volume_is_found_by_its_mount_point(tmp_path):
    """btrfs gives each subvolume a device number of its own, not the one mountinfo shows: no holder of a busy btrfs
    volume was ever named (or, with force, killed). The volume's mount points' own numbers count too."""
    import os

    mp = tmp_path / "work"
    mp.mkdir()
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, ROOT_ONLY + f"30 20 0:1048000 / {mp} rw - btrfs /dev/vdc rw,subvol=/\n",
                            procs={4242: str(mp)})
        r = _run(script, "0", env)
        # named before anything is unmounted (review of d0df88d)
        assert r.returncode == 10 and "4242(" in r.stderr and "would-umount" not in r.stderr, r
    assert os.stat(mp).st_dev != os.makedev(0, 1048000)


def test_a_loop_device_over_the_volume_or_swap_in_a_file_on_it_refuses_the_detach(tmp_path):
    """Found when the fix above was read again: a loop device registers no holder, so one set up over the volume (the
    guest's kernel has loop, not device-mapper or md) was not seen and the script said out (exit 0); and swap in a
    file on a mount point with a space in it was missed (awk -v turned mountinfo's \\040 into a space, /proc/swaps
    keeps it), so the detach ended 11 (502) instead of 12 naming it. A sandbox that goes ends 11 at once while a
    device is still built on it, and turns the swap off."""
    (tmp_path / "loop").mkdir()
    (tmp_path / "sw").mkdir()
    for env in _awks(tmp_path):
        script = _script_on(tmp_path / "loop", ROOT_ONLY, loops={"loop3": "/dev/vdc", "loop0": "/var/x.img"})
        for mode in ("0", "1"):
            r = _run(script, mode, env)
            assert r.returncode == 12 and "loop3" in r.stderr and "loop0" not in r.stderr, (mode, r)
        r = _run(script, "2", env)
        assert r.returncode == 11 and "devices or swap on it stay: loop3" in r.stderr, r
        assert "would-kill" not in r.stdout, r
        mi = ROOT_ONLY + "30 20 254:32 / /my\\040dir rw - ext4 /dev/vdc rw\n"
        script = _script_on(tmp_path / "sw", mi, swaps="/my\\040dir/swapfile\tfile\t1048572\t0\t-2\n")
        r = _run(script, "1", env)
        assert r.returncode == 12 and "/my dir/swapfile(swap)" in r.stderr, r
        r = _run(script, "2", env)
        assert "would-swapoff /my dir/swapfile" in r.stdout, r


def test_a_filesystem_still_alive_on_a_partition_or_of_another_type_keeps_the_volume(tmp_path):
    """Review of 64c0019: the script's last word looked for /sys/fs entries of vdc only, and only for ext4, xfs and
    btrfs: a filesystem still alive on vdc1, or an f2fs, nilfs2 or erofs one, let it say out (exit 0)."""
    cases = {"part": ("ext4", "vdc1"), "f2fs": ("f2fs", "vdc"), "nilfs2": ("nilfs2", "vdc"),
             "erofs": ("erofs", "vdc"), "btrfs": ("btrfs/0f5c-uuid/devices", "vdc")}
    for case, (fs, dev) in cases.items():
        (tmp_path / case).mkdir()
        script = _script_on(tmp_path / case, ROOT_ONLY, parts={"vdc1": "254:33"})
        (tmp_path / case / "sysfs" / fs / dev).mkdir(parents=True)
        for env in _awks(tmp_path / case):
            r = _run(script, "2", env)
            assert r.returncode == 11 and "still in use" in r.stderr, (case, r)


def test_a_btrfs_volume_mounted_only_in_another_namespace_is_found_by_its_source(tmp_path):
    """Review of 64c0019: other namespaces' mounts were matched by the device's number only, and btrfs shows an
    anonymous one: a btrfs volume mounted only in another namespace was not found (the detach ended 11, 502). Its
    source counts now: 409 naming the process in that namespace."""
    other = ROOT_ONLY + "40 20 0:1048000 / /work rw - btrfs /dev/vdc rw,subvol=/\n"
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, ROOT_ONLY, live="btrfs/0f5c-uuid/devices",
                            procs={4243: {"ns": "mnt:[4026539999]", "mountinfo": other}})
        r = _run(script, "0", env)
        assert r.returncode == 10 and "another mount namespace" in r.stderr and "4243(" in r.stderr, r


# -- review of d0df88d, 2026-11-13: each test failed on d0df88d ------------------------------------------------------

def _real_umount(d, decoded: str, escaped: str, sysfs_entry=None) -> str:
    """An umount that does to the fakes what a real one would (from the fifth review's scratch tests): `decoded` goes
    from the fake mountinfo, and the filesystem's /sys/fs entry with it when given; anything else fails."""
    mi = d / "mountinfo"
    rm = f'rmdir "{sysfs_entry}" 2>/dev/null; ' if sysfs_entry else ""
    return (f'umount() {{ case "$1" in -l) shift ;; esac\n'
            f'  if [ "$1" = \'{decoded}\' ]; then grep -vF \' {escaped} \' "{mi}" > "{mi}.n"; mv "{mi}.n" "{mi}"; '
            f'{rm}echo "unmounted $1" >> "{d}/umount.log"; return 0; fi\n'
            f'  echo "would-umount $*" >&2; return 1; }}\n')


def _with(script: str, stub: str) -> str:
    """A function defined after NO_KILL wins over its stub."""
    assert script.startswith(NO_KILL)
    return NO_KILL + stub + script[len(NO_KILL):]


def _held(tmp_path):
    """A directory of this host and its device number, which a fake device of the volume takes as its own."""
    import os

    held = tmp_path / "held"
    held.mkdir(exist_ok=True)
    st = os.stat(held)
    return held, f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"


def test_a_mount_path_with_a_space_before_a_digit_is_unmounted_by_its_name(tmp_path):
    """mountinfo shows `/data 1` as `/data\0401`, and printf %b took the 1 into the escape (dash and bash: byte 1):
    the umount named a path that does not exist, so the volume never went (409, force 502). The same for a swap
    file's name: named garbled, and a delete's swapoff missed it."""
    for k, env in enumerate(_awks(tmp_path)):
        d = tmp_path / f"m{k}"
        d.mkdir()
        script = _script_on(d, ROOT_ONLY + "30 20 254:32 / /data\\0401 rw - ext4 /dev/vdc rw\n", live="ext4")
        script = _with(script, _real_umount(d, "/data 1", "/data\\0401", d / "sysfs" / "ext4" / "vdc"))
        r = _run(script, "0", env)
        assert r.returncode == 0 and (d / "umount.log").read_text() == "unmounted /data 1\n", r
        d = tmp_path / f"s{k}"
        d.mkdir()
        script = _script_on(d, ROOT_ONLY + "30 20 254:32 / /work rw - ext4 /dev/vdc rw\n",
                            swaps="/work/swap\\0401\tfile\t16380\t0\t-2\n")
        r = _run(script, "1", env)
        assert r.returncode == 12 and "/work/swap 1(swap)" in r.stderr, r
        r = _run(script, "2", env)
        assert "would-swapoff /work/swap 1\n" in r.stdout, r


def test_a_plain_detach_names_what_holds_it_before_it_unmounts_anything(tmp_path):
    """Without force the holders were looked for only once an unmount failed or the filesystem outlived its mounts
    here: /work was unmounted first, then the 409 said the volume was in use with /work no longer it. Now the holders
    are named first and nothing is unmounted. A filesystem that outlives its mounts with nothing to name (a namespace
    no process is in) fails (502), not 409: force would kill nothing either."""
    held, num = _held(tmp_path)
    for k, env in enumerate(_awks(tmp_path)):
        d = tmp_path / f"h{k}"
        d.mkdir()
        script = _script_on(d, ROOT_ONLY + f"30 20 {num} / /work rw - ext4 /dev/vdc rw\n", live="ext4", dev=num,
                            procs={4242: str(held)})
        script = _with(script, _real_umount(d, "/work", "/work"))
        r = _run(script, "0", env)
        assert r.returncode == 10 and "4242(" in r.stderr and not (d / "umount.log").exists(), r
        assert " /work " in (d / "mountinfo").read_text()
        d = tmp_path / f"n{k}"
        d.mkdir()
        r = _run(_script_on(d, ROOT_ONLY, live="ext4"), "0", env)
        # since the review of f5aade0: 409 (nothing was unmounted here, so nothing to mount again)
        assert r.returncode == 12 and "no scan of its processes can name" in r.stderr, r


def test_a_delete_does_not_say_out_while_swap_stays_on_the_volume(tmp_path):
    """A sandbox that goes turns swap on the volume off; when that fails (here: the stub leaves /proc/swaps as it
    was), the script said out (exit 0, `unmounted: true`) with swap still on a partition. Now 11."""
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, ROOT_ONLY, parts={"vdc1": "254:33"},
                            swaps="/dev/vdc1\tpartition\t1048572\t0\t-2\n")
        r = _run(script, "2", env)
        assert "would-swapoff /dev/vdc1" in r.stdout and r.returncode == 11 and "/dev/vdc1" in r.stderr, r


def test_only_a_mount_of_an_anonymous_number_is_read_through_its_path(tmp_path):
    """Every mount point's st_dev was added to what holders must show, also for ext4, whose number mountinfo shows
    already: through a path a mount over a directory above it hides, another filesystem's number came in, and its
    users were named, or with force killed (here a directory of this host stands for that filesystem)."""
    mp = tmp_path / "mnt" / "volumes" / "x"
    mp.mkdir(parents=True)
    other = tmp_path / "elsewhere"
    other.mkdir()
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, ROOT_ONLY + f"34 20 254:32 / {mp} rw - ext4 /dev/vdc rw\n",
                            procs={4242: str(other)})
        for mode in ("0", "1"):
            r = _run(script, mode, env)
            assert "4242" not in r.stdout + r.stderr, (mode, r)


def test_a_namespace_with_the_device_node_bound_in_does_not_hold_the_volume(tmp_path):
    """The device's path was matched anywhere in another namespace's mountinfo line: a container given the device
    node (`0:5 /vdc /dev/vdc ... - devtmpfs`, its mount point) counted as having the volume mounted, and its
    processes were named, or with force killed. Only field 3 and the source count now."""
    other = ROOT_ONLY + "610 600 0:5 /vdc /dev/vdc rw,nosuid - devtmpfs udev rw,size=200k,mode=755\n"
    procs = {4243: {"ns": "mnt:[4026539999]", "mountinfo": other}}
    for env in _awks(tmp_path):
        script = _script_on(tmp_path, ROOT_ONLY + "30 20 254:32 / /work rw - ext4 /dev/vdc rw\n", procs=procs)
        for mode in ("0", "1"):
            r = _run(script, mode, env)
            assert "another mount namespace" not in r.stderr and "4243" not in r.stdout + r.stderr, (mode, r)


def test_a_holder_of_one_partition_is_found_while_another_is_mounted(tmp_path):
    """The volume's numbers came from its mounts when any was listed, from its devices only when none was: with vdc1
    mounted, a holder of vdc2's filesystem (alive where no mount of it is listed) was never named. Now all count."""
    held, num2 = _held(tmp_path)
    for k, env in enumerate(_awks(tmp_path)):
        d = tmp_path / f"p{k}"
        d.mkdir()
        script = _script_on(d, ROOT_ONLY + "34 20 254:33 / /data rw - ext4 /dev/vdc1 rw\n",
                            parts={"vdc1": "254:33", "vdc2": num2}, procs={4242: str(held)})
        (d / "sysfs" / "ext4" / "vdc2").mkdir(parents=True)
        script = _with(script, _real_umount(d, "/data", "/data"))
        r = _run(script, "0", env)
        assert r.returncode == 10 and "4242(" in r.stderr and not (d / "umount.log").exists(), r


# -- review of fd14a43, 2026-11-13: each test failed on fd14a43 ------------------------------------------------------

def _log_umount(d) -> str:
    """An umount that only notes what it was asked to unmount (one line per call, the path between brackets) and
    fails."""
    return (f'umount() {{ case "$1" in -l) shift ;; esac; printf \'umount[%s]\\n\' "$1" >> "{d}/umount.log"; '
            f'echo "would-umount $*" >&2; return 1; }}\n')


def test_a_mount_path_ending_in_a_newline_is_unmounted_by_its_own_name(tmp_path):
    """The volume bound at "/data<newline>" in the guest (mountinfo: /data\\012), another volume at /data: the decoded
    path came back through $(...), which drops a trailing newline, so the script unmounted /data, the other volume's
    mount, and never the bind mount."""
    mi = (ROOT_ONLY + "40 20 254:48 / /data rw - ext4 /dev/vdd rw\n"
          "30 20 254:32 / /work rw - ext4 /dev/vdc rw\n"
          "41 20 254:32 / /data\\012 rw - ext4 /dev/vdc rw\n")
    for mode in ("0", "1"):
        d = tmp_path / f"m{mode}"
        d.mkdir()
        r = _run(_with(_script_on(d, mi), _log_umount(d)), mode)
        log = (d / "umount.log").read_text()
        assert "umount[/data]\n" not in log and "umount[/data\n]\n" in log, (mode, log, r)


def test_a_message_with_a_backslash_in_a_path_is_printed_whole(tmp_path):
    """The 409's message went through echo, and dash's echo decodes backslashes once more: a tmpfs at /work/a\\cb
    (mountinfo /work/a\\134cb) cut the message off at \\c."""
    mi = ROOT_ONLY + "30 20 254:32 / /work rw - ext4 /dev/vdc rw\n31 30 0:50 / /work/a\\134cb rw - tmpfs tmpfs rw\n"
    r = _run(_script_on(tmp_path, mi), "0")
    assert r.returncode == 12 and "/work/a\\cb; unmount them first" in r.stderr, r


# -- review of f5aade0, 2026-11-13: each test failed on f5aade0 ------------------------------------------------------

def _umount_lines(d) -> str:
    """An umount that does to the fake mountinfo what a real one would: the line of the mount point it is given goes;
    the filesystem's /sys/fs entry stays (something else keeps it alive). Anything not mounted fails."""
    mi = d / "mountinfo"
    return (f'umount() {{ case "$1" in -l) shift ;; esac\n'
            f'  if awk -v m="$1" \'$5 == m {{ f = 1 }} END {{ exit !f }}\' "{mi}"; then\n'
            f'    awk -v m="$1" \'$5 != m\' "{mi}" > "{mi}.n"; mv "{mi}.n" "{mi}"\n'
            f'    printf \'unmounted %s\\n\' "$1" >> "{d}/umount.log"; return 0; fi\n'
            f'  echo "would-umount $*" >&2; return 1; }}\n')


def _log_mount(d) -> str:
    """A mount that only notes its arguments (one line per call) and succeeds."""
    return f'mount() {{ printf \'mount[%s]\\n\' "$*" >> "{d}/mount.log"; return 0; }}\n'


def _mounts_made(d) -> list:
    """What the remount did, from _log_mount's notes: (type, ro or rw, device, root, mount point, read-only bind)
    for each mount put back: a whole one its device mounted there (root /), a part its device mounted in a directory
    of its own and the part bound from there (an older script did that for a whole too)."""
    lines = (d / "mount.log").read_text().splitlines() if (d / "mount.log").exists() else []
    out, dev = [], None
    for line in lines:
        m = re.fullmatch(r"mount\[-t (\S+) -o (ro|rw)\S* (\S+) (\S+/sandredu-volume\.\w+)\]", line)
        if m:
            dev = m.groups()
            continue
        m = re.fullmatch(r"mount\[--bind (\S+/sandredu-volume\.\w+)(/\S*) (.+)\]", line)
        if m and dev and m.group(1) == dev[3]:
            out.append([dev[0], dev[1], dev[2], m.group(2), m.group(3), False])
            continue
        m = re.fullmatch(r"mount\[-t (\S+) -o (ro|rw)\S* (\S+) (.+)\]", line)
        if m:
            out.append([m.group(1), m.group(2), m.group(3), "/", m.group(4), False])
            continue
        m = re.fullmatch(r"mount\[-o remount,bind,ro (.+)\]", line)
        if m and out and out[-1][4] == m.group(1):
            out[-1][5] = True
            continue
        out.append(["?", line])
    return [tuple(x) for x in out]


WORK_MOUNT = "30 20 254:32 / /work rw - ext4 /dev/vdc rw\n"


def test_an_overlay_named_in_any_way_leaves_the_volume_mounted_with_a_409(tmp_path):
    """An overlay with relative layer paths (cd /work && mount -t overlay -o lowerdir=lower,...: the kernel shows them
    as typed) was not matched by f5aade0's text compare: the volume's own unmount went, the overlay kept its filesystem
    alive, and the detach ended 502 with it half out. Now the mounts this run took away are mounted again where they
    were, and the answer is 409, also with force. A sandbox that goes mounts nothing again."""
    ov = "50 20 0:60 / /merged rw - overlay overlay rw,lowerdir=lower:l2,upperdir=upper,workdir=work\n"
    for mode in ("0", "1", "2"):
        d = tmp_path / f"m{mode}"
        d.mkdir()
        script = _with(_script_on(d, ROOT_ONLY + WORK_MOUNT + ov, live="ext4"), _umount_lines(d) + _log_mount(d))
        r = _run(script, mode)
        mounted = (d / "mount.log").read_text() if (d / "mount.log").exists() else ""
        assert (d / "umount.log").read_text() == "unmounted /work\n", (mode, r)
        if mode == "2":
            assert r.returncode == 11 and mounted == "", (mode, r, mounted)
        else:
            assert r.returncode == 12 and "it is mounted again at: /work" in r.stderr, (mode, r)
            assert _mounts_made(d) == [("ext4", "rw", "/dev/vdc", "/", "/work", False)], (mode, mounted)


def test_a_bind_mount_of_a_part_of_the_volume_is_mounted_again_too(tmp_path):
    """What the run unmounted goes back in its order: the whole filesystem from its device, a part of it bound from
    there."""
    mi = ROOT_ONLY + WORK_MOUNT + "31 20 254:32 /sub /b rw - ext4 /dev/vdc rw\n"
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_lines(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12 and "it is mounted again at: /work /b" in r.stderr, r
    assert _mounts_made(tmp_path) == [("ext4", "rw", "/dev/vdc", "/", "/work", False),
                                      ("ext4", "rw", "/dev/vdc", "/sub", "/b", False)], r


def test_a_volume_that_cannot_be_mounted_again_fails_saying_where(tmp_path):
    """If a part cannot be mounted again, the detach fails (502) and says where, rather than answer 409 as if the
    volume were as it was."""
    script = _with(_script_on(tmp_path, ROOT_ONLY + WORK_MOUNT, live="ext4"), _umount_lines(tmp_path))
    r = _run(script, "0")                      # NO_KILL's mount fails
    assert r.returncode == 11 and "could not be mounted again at: /work" in r.stderr, r


def test_an_overlay_whose_layers_the_volume_only_covers_does_not_refuse(tmp_path):
    """An overlay older than the volume's mount, its layers in /work on the root filesystem the volume was later
    mounted over: it does not use the volume, but f5aade0 matched its layer paths and refused every detach (409, also
    with force). Now the detach goes (its filesystem dies with the unmount)."""
    older = "25 20 0:60 / /merged rw - overlay overlay rw,lowerdir=/work/lower,upperdir=/work/up,workdir=/work/wd\n"
    for mode in ("0", "1"):
        d = tmp_path / f"m{mode}"
        d.mkdir()
        script = _with(_script_on(d, ROOT_ONLY + older + WORK_MOUNT, live="ext4"),
                       _real_umount(d, "/work", "/work", d / "sysfs" / "ext4" / "vdc"))
        r = _run(script, mode)
        assert r.returncode == 0 and (d / "umount.log").read_text() == "unmounted /work\n", (mode, r)


def test_a_tmpfs_named_after_the_device_is_not_the_volume(tmp_path):
    """The device as the source counted for every filesystem: a tmpfs the user named /dev/vdc was taken for one of the
    volume's mounts, and a plain detach unmounted it with its files (with force its users were killed). Only btrfs,
    whose mountinfo shows an anonymous number, is found by its source now."""
    mi = ROOT_ONLY + WORK_MOUNT + "40 20 0:70 / /scratch rw - tmpfs /dev/vdc rw\n"
    for mode in ("0", "1"):
        d = tmp_path / f"m{mode}"
        d.mkdir()
        r = _run(_with(_script_on(d, mi), _log_umount(d)), mode)
        assert "umount[/scratch]" not in (d / "umount.log").read_text(), (mode, r)


def test_the_harness_fails_when_a_scan_would_read_this_hosts_proc(tmp_path, monkeypatch):
    """The harness's own guard (review of f5aade0: it asserted the absence of what it had just replaced): a script whose
    process directory the harness does not recognize must not run against this host's processes."""
    import pytest

    real = core.VOLUME_UNMOUNT
    for changed in (real.replace("procs=/proc ", 'procs="/proc" '),
                    real.replace("procs=/proc ", "pdir=/proc ").replace("$procs", "$pdir"),   # review of 3bd4171
                    real.replace('"$procs"/[0-9]*', "proc/[0-9]*"),     # review of e381d64: relative, from /
                    real.replace('"$procs/$p/comm"', '"/proc/$p/comm"'),
                    real.replace("holders() {", "holders() { pgrep -x sleep; ")):
        assert changed != real
        monkeypatch.setattr(core, "VOLUME_UNMOUNT", changed)
        with pytest.raises(AssertionError, match="this host's /proc"):
            _script_on(tmp_path, ROOT_ONLY)


# -- review of 3bd4171, 2026-11-13: each test failed on 3bd4171 ------------------------------------------------------

# the awk part of _umount_top: mountinfo's newest line whose mount point (decoded from its \ooo escapes) is $M goes
_UMOUNT_AWK = r"""
function dec(s,   o, i, c) {
  o = ""
  for (i = 1; i <= length(s); i++) {
    c = substr(s, i, 1)
    if (c == "\\" && substr(s, i + 1, 3) ~ /^[0-7][0-7][0-7]$/) {
      o = o sprintf("%c", (index("01234567", substr(s, i + 1, 1)) - 1) * 64 + \
                          (index("01234567", substr(s, i + 2, 1)) - 1) * 8 + index("01234567", substr(s, i + 3, 1)) - 1)
      i += 3
    } else o = o c
  }
  return o
}
BEGIN { m = ENVIRON["M"] }
{ line[NR] = $0; if (dec($5) == m) last = NR }
END { for (k = 1; k <= NR; k++) if (k != last) print line[k]; exit (last ? 0 : 1) }
"""


def _umount_top(d, once: bool = False) -> str:
    """An umount like the kernel's on the fakes: the topmost mount at the path it is given goes (the newest line with
    that mount point, compared decoded); the filesystem's /sys/fs entry stays (something else keeps it alive).
    Anything not mounted fails; with `once`, every unmount after the first fails as busy."""
    (d / "umount.awk").write_text(_UMOUNT_AWK)
    mi = d / "mountinfo"
    gate = f'[ -e "{d}/once" ] && {{ echo "would-umount $*" >&2; return 1; }}; ' if once else ""
    mark = f'touch "{d}/once"; ' if once else ""
    return (f'umount() {{ case "$1" in -l) shift ;; esac; {gate}\n'
            f'  if M="$1" awk -f "{d}/umount.awk" "{mi}" > "{mi}.n"; then mv "{mi}.n" "{mi}"; {mark}'
            f'printf \'unmounted %s\\n\' "$1" >> "{d}/umount.log"; return 0; fi\n'
            f'  rm -f "{mi}.n"; echo "would-umount $*" >&2; return 1; }}\n')


def test_a_part_whose_mount_id_is_older_goes_back_after_what_it_is_on(tmp_path):
    """Mount ids are reused, lowest free first: a bind made after /work can carry an older id. The remount went in id
    order and needed a whole mount already back as its base: /b (id 25) came first, found none, and the detach failed
    (502) with /work mounted again but /b not; a part nested in /work was bound before /work and hidden under it.
    Now each part comes from a mount of its own device, a mount before those on it (by the recorded parents)."""
    mi = ROOT_ONLY + "25 20 254:32 /sub /b rw - ext4 /dev/vdc rw\n" + WORK_MOUNT + \
        "26 30 254:32 /sub2 /work/n rw - ext4 /dev/vdc rw\n"
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_top(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12 and "could not" not in r.stderr, r
    made = _mounts_made(tmp_path)
    assert sorted(made) == sorted([("ext4", "rw", "/dev/vdc", "/sub", "/b", False),
                                   ("ext4", "rw", "/dev/vdc", "/", "/work", False),
                                   ("ext4", "rw", "/dev/vdc", "/sub2", "/work/n", False)]), made
    assert [m[4] for m in made].index("/work") < [m[4] for m in made].index("/work/n"), made


def test_a_part_of_one_partition_is_bound_from_that_partition(tmp_path):
    """The base was the first whole mount back, whichever device: /logs/app (of vdc2) was bound from /data (vdc1)."""
    mi = ROOT_ONLY + ("30 20 254:33 / /data rw - ext4 /dev/vdc1 rw\n31 20 254:34 / /logs rw - ext4 /dev/vdc2 rw\n"
                      "32 20 254:34 /app /var/log/app rw - ext4 /dev/vdc2 rw\n")
    script = _with(_script_on(tmp_path, mi, live="ext4", parts={"vdc1": "254:33", "vdc2": "254:34"}),
                   _umount_top(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12, r
    assert ("ext4", "rw", "/dev/vdc2", "/app", "/var/log/app", False) in _mounts_made(tmp_path), _mounts_made(tmp_path)


def test_a_part_stacked_on_the_whole_at_one_path_goes_back_too(tmp_path):
    """/sub bound over /work (the whole below it): the first unmount at /work takes the part, the whole stays busy.
    'Already mounted' compared mount points only, so the part was never put back and the 409 said nothing; /work
    showed the volume's root instead of /sub. Now a mount is the same only by number, root and mount point."""
    mi = ROOT_ONLY + WORK_MOUNT + "31 30 254:32 /sub /work rw - ext4 /dev/vdc rw\n"
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_top(tmp_path, once=True) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 10 and "it is mounted again at: /work" in r.stderr, r
    assert _mounts_made(tmp_path) == [("ext4", "rw", "/dev/vdc", "/sub", "/work", False)], _mounts_made(tmp_path)


def test_a_read_only_volume_goes_back_read_only(tmp_path):
    """The remount passed no options: a live read-only superblock is not mounted read-write (the kernel refuses), so
    the detach failed half out, and a read-only bind came back writable."""
    mi = ROOT_ONLY + "30 20 254:32 / /work ro,relatime - ext4 /dev/vdc ro,errors=continue\n"
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_top(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12, r
    assert _mounts_made(tmp_path) == [("ext4", "ro", "/dev/vdc", "/", "/work", True)], _mounts_made(tmp_path)


def test_a_mount_point_with_a_newline_does_not_fake_a_failed_remount(tmp_path):
    """The remount printed decoded paths one per line: a mount point "/a<newline>no /x" read back as a part it could
    not mount again (502). Paths stay escaped until the message."""
    mi = ROOT_ONLY + "30 20 254:32 / /a\\012no\\040/x rw - ext4 /dev/vdc rw\n"
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_top(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12 and "could not be mounted again" not in r.stderr, r
    assert "it is mounted again at: /a\nno /x" in r.stderr, r


def test_an_attach_that_failed_does_not_mount_the_volume_again(cloud, monkeypatch):
    """An attach that failed takes the volume out best effort and points its slot back at the placeholder whatever
    happened. It ran the unmount as a forced detach, which now mounts the volume again when the unmount fails: the
    filesystem would stay mounted on the placeholder. It runs as for a sandbox that goes."""
    app = cloud["app"]
    sid = _running(cloud)
    modes = []
    real = guest_client.GuestClient.exec

    def exec_(self, argv, *a, **kw):
        script, args = _vol(argv)
        if script == core.VOLUME_MOUNT:
            raise guest_client.GuestError("the guest's answer timed out")
        if script == core.VOLUME_UNMOUNT:
            modes.append(args[1])
            return {"exit_code": 0, "stdout": b"", "stderr": b""}
        return real(self, argv, *a, **kw)

    monkeypatch.setattr(guest_client.GuestClient, "exec", exec_)
    st, out = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st >= 500 and modes == ["2"], (st, out, modes)


# -- review of e381d64, 2026-11-13: each test failed on e381d64 ------------------------------------------------------

OVERLAY = "50 20 0:60 / /merged rw - overlay overlay rw,lowerdir=lower,upperdir=upper,workdir=work\n"


def _made_in(d) -> list:
    """The directories the remount mounted a device in, from _log_mount's notes."""
    lines = (d / "mount.log").read_text().splitlines() if (d / "mount.log").exists() else []
    found = (re.fullmatch(r"mount\[-t \S+ -o \S+ \S+ (\S+)/sandredu-volume\.\w+\]", line) for line in lines)
    return [m.group(1) for m in found if m]


def test_the_volume_scripts_run_with_the_guests_own_path_tmpdir_and_locale(cloud, monkeypatch):
    """The env a sandbox is created with reaches every exec in it, these scripts too (guest/src/main.rs:459-470): a
    PATH without the sbin directories hid blkid from the mount script, and a TMPDIR on the volume broke the remount.
    The shim gives both scripts the guest agent's own PATH, /tmp and the C locale (and, since the review of a7bf08c,
    nothing else: the next section)."""
    app = cloud["app"]
    sid = _running(cloud)
    seen = []
    real = guest_client.GuestClient.exec

    def exec_(self, argv, *a, **kw):
        script = _vol(argv)[0]
        if script:
            seen.append((script == core.VOLUME_MOUNT, kw.get("env")))
        return real(self, argv, *a, **kw)

    monkeypatch.setattr(guest_client.GuestClient, "exec", exec_)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})[0] == 200
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204
    want = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "TMPDIR": "/tmp", "LC_ALL": "C"}
    assert seen == [(True, want), (False, want)], seen


def test_the_sandboxs_tmpdir_does_not_decide_where_the_remount_works(tmp_path):
    """The remount made its directory in TMPDIR, which comes from the sandbox's env: with TMPDIR on the volume
    (/work/tmp, gone with /work) mktemp failed for every mount and the detach failed (502) with the volume out, where
    3bd4171 answered 409 with it back. The script now takes its directories from a list of its own whatever TMPDIR
    is, and a whole filesystem goes back by its device mounted there, without one."""
    for mode in ("0", "1"):
        d = tmp_path / f"m{mode}"
        d.mkdir()
        mi = ROOT_ONLY + WORK_MOUNT + "31 20 254:32 /sub /b rw - ext4 /dev/vdc rw\n" + OVERLAY
        script = _with(_script_on(d, mi, live="ext4"), _umount_lines(d) + _log_mount(d))
        script = script.replace(f"TMPDIR={d}/run; export TMPDIR\n", f"TMPDIR={d}/work/tmp; export TMPDIR\n")
        r = _run(script, mode)
        assert r.returncode == 12 and "it is mounted again at: /work /b" in r.stderr, (mode, r)
        assert _mounts_made(d) == [("ext4", "rw", "/dev/vdc", "/", "/work", False),
                                   ("ext4", "rw", "/dev/vdc", "/sub", "/b", False)], (mode, _mounts_made(d))


def test_a_mount_put_back_over_the_remounts_directory_does_not_cover_it(tmp_path):
    """A part of the volume bound over the place the remount made its directory in (TMPDIR, or /tmp): put back there,
    it covered the device's mount in that directory, so neither the mount nor the directory could be removed (measured
    in a user namespace by the review). The remount now takes the first place of its list that no mount point of the
    volume is at or above."""
    first = tmp_path / "run"                   # the harness's first place (and an older script's TMPDIR)
    mi = ROOT_ONLY + WORK_MOUNT + f"31 20 254:32 /sub {first} rw - ext4 /dev/vdc rw\n" + OVERLAY
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_lines(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12 and f"it is mounted again at: /work {first}" in r.stderr, r
    assert _made_in(tmp_path) == [str(tmp_path / "tmp")], _made_in(tmp_path)


def test_a_mount_covered_later_goes_back_before_what_covers_it(tmp_path):
    """/data/n bound first and a part bound in it, then /data mounted over both, with an id the kernel reused (lower;
    mountinfo lists mounts as they were made: measured on this host's kernel, RUNLOG). The remount went by how many
    of a mount's parents were out, then by id: /data came back first and /data/n was bound into /data's filesystem (on
    top of it, or 502 where the volume has no n). Now a mount goes back before one whose mount point is its own or
    above it and which is not its parent."""
    mi = ROOT_ONLY + ("40 20 254:32 /sub /data/n rw - ext4 /dev/vdc rw\n"
                      "41 40 254:32 /sub2 /data/n/w rw - ext4 /dev/vdc rw\n"
                      "32 20 254:32 / /data rw - ext4 /dev/vdc rw\n") + OVERLAY
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_top(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12, r
    assert [m[4] for m in _mounts_made(tmp_path)] == ["/data/n", "/data/n/w", "/data"], _mounts_made(tmp_path)


def test_the_remount_mounts_the_volumes_device_by_its_number(tmp_path):
    """A mount shows the source path it was made with: a device node of the user's (removed since: 502), a link that
    may lead elsewhere by now, a relative path. The remount mounted that path; now the device its number names."""
    mi = ROOT_ONLY + ("30 20 254:32 / /work rw - ext4 /root/mydev rw\n"
                      "31 20 254:34 /app /var/log/app rw - ext4 /dev/disk/by-label/logs rw\n") + OVERLAY
    script = _with(_script_on(tmp_path, mi, live="ext4", parts={"vdc1": "254:33", "vdc2": "254:34"}),
                   _umount_lines(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12, r
    assert _mounts_made(tmp_path) == [("ext4", "rw", "/dev/vdc", "/", "/work", False),
                                      ("ext4", "rw", "/dev/vdc2", "/app", "/var/log/app", False)], _mounts_made(tmp_path)


def test_a_bind_of_something_removed_since_fails_saying_so(tmp_path):
    """A file bound from the volume and then replaced there (an editor saves by renaming a new file over it):
    mountinfo shows its root as /cfg//deleted, and nothing can bind it again (measured by the review). The remount
    bound "<dir>/cfg//deleted" and said ok whatever it got (here a mount that never fails); now it is not tried, and
    the 502 says why."""
    mi = ROOT_ONLY + WORK_MOUNT + "31 20 254:32 /cfg//deleted /etc/app.cfg rw - ext4 /dev/vdc rw\n" + OVERLAY
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_lines(tmp_path) + _log_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 11 and ("could not be mounted again at: /etc/app.cfg (what was bound there was removed or "
                                   "replaced since)") in r.stderr, r
    assert _mounts_made(tmp_path) == [("ext4", "rw", "/dev/vdc", "/", "/work", False)], _mounts_made(tmp_path)


def test_a_read_only_mount_that_cannot_be_made_read_only_again_is_not_left_writable(tmp_path):
    """A read-only mount of a read-write volume goes back, then is made read-only: when that failed, the answer
    still said it was mounted again (409), writable now. Now it is unmounted again and the detach fails (502) saying
    where."""
    mi = ROOT_ONLY + "30 20 254:32 / /work ro,relatime - ext4 /dev/vdc rw\n" + OVERLAY
    top = _umount_top(tmp_path).replace("umount() {", "umount_top() {", 1)
    stub = (top + f'umount() {{ printf \'umount[%s]\\n\' "$*" >> "{tmp_path}/calls.log"; umount_top "$@"; }}\n'
            f'mount() {{ case "$*" in *remount*) return 1 ;; esac; '
            f'printf \'mount[%s]\\n\' "$*" >> "{tmp_path}/mount.log"; '
            f'echo "77 20 254:32 / $6 rw - ext4 /dev/vdc rw" >> "{tmp_path}/mountinfo"; return 0; }}\n')
    r = _run(_with(_script_on(tmp_path, mi, live="ext4"), stub), "0")
    # (the stub's mount is listed since the review of a7bf08c: unlisted, its unmount failed, which the script now
    # answers with a lazy unmount and, failing that too, "back, but writable")
    assert r.returncode == 11 and r.stderr.rstrip().endswith("could not be mounted again at: /work"), r
    assert (tmp_path / "calls.log").read_text() == "umount[/work]\numount[/work]\n", r


def test_a_holder_seen_only_by_the_last_scan_is_answered_as_in_use(tmp_path):
    """Without force the last check looked for holders twice: one that came between the two scans was answered as
    killed (502), though nothing is killed without force. One scan now: in use (409) naming it. The volume stays
    alive here as btrfs (the check's ls), and the second ls brings the process."""
    held, num = _held(tmp_path)
    script = _script_on(tmp_path, ROOT_ONLY, dev=num)
    (tmp_path / "sysfs" / "btrfs" / "fsid" / "devices" / "vdc").mkdir(parents=True)
    proc = tmp_path / "procs" / "4242"
    stub = (f'ls() {{ k_=$(( $(cat "{tmp_path}/ls.n" 2>/dev/null || echo 0) + 1 )); echo $k_ > "{tmp_path}/ls.n"; '
            f'[ $k_ -lt 2 ] || {{ mkdir -p "{proc}"; ln -sfn "{held}" "{proc}/cwd"; }}; command ls "$@"; }}\n')
    r = _run(_with(script, stub), "0")
    assert r.returncode == 10 and "4242(" in r.stderr and "killed" not in r.stderr, r


def _shells(d) -> dict:
    """The host's sh with each awk it has, and busybox's sh with busybox's own tools first in PATH (from the ninth
    review's scratch tests): the guest has dash and mawk; busybox and gawk must give the same."""
    import os
    import shutil

    out = {}
    for name in ("mawk", "gawk"):
        exe = shutil.which(name)
        if exe:
            b = d / f"bin-{name}"
            b.mkdir()
            os.symlink(exe, b / "awk")
            out[name] = (["sh"], {**os.environ, "PATH": f"{b}:{os.environ['PATH']}"})
    bb = shutil.which("busybox")
    if bb:
        b = d / "bin-busybox"
        b.mkdir()
        for a in ("sh awk sort cut sed tr stat xargs cat ls sleep mktemp rmdir mv touch rm grep sync head tail uniq "
                  "printf echo test [").split():
            os.symlink(bb, b / a)
        out["busybox"] = ([str(b / "sh")], {**os.environ, "PATH": f"{b}:/usr/bin:/bin"})
    return out


def test_the_remount_is_the_same_under_each_shell_and_awk(tmp_path):
    """The order (a mount covered later, one on it), a part through a directory of its own, a read-only mount, a
    path with a space, and a bind of something removed since, under each shell and awk; no directory is left."""
    mi = ROOT_ONLY + ("40 20 254:32 /sub /data/n rw - ext4 /dev/vdc rw\n"
                      "41 40 254:32 /sub2 /data/n/w rw - ext4 /dev/vdc rw\n"
                      "32 20 254:32 / /data rw - ext4 /dev/vdc rw\n"
                      "33 20 254:32 / /work/x\\040y ro,relatime - ext4 /dev/vdc rw\n"
                      "34 20 254:32 /cfg//deleted /etc/app.cfg rw - ext4 /dev/vdc rw\n") + OVERLAY
    shells = _shells(tmp_path)
    assert "mawk" in shells or "gawk" in shells, shells
    results = {}
    for label, (shell, env) in shells.items():
        d = tmp_path / label
        d.mkdir()
        script = _with(_script_on(d, mi, live="ext4"), _umount_top(d) + _log_mount(d))
        r = subprocess.run([*shell, "-c", script, "sandredu-volume", "vdc", "0"], capture_output=True, text=True,
                           timeout=120, env=env)
        results[label] = (r.returncode, r.stderr.strip().splitlines()[-1:], _mounts_made(d))
        assert not [p for t in ("run", "tmp") for p in (d / t).iterdir()], (label, r)
    first = next(iter(results.values()))
    assert all(v == first for v in results.values()), results
    assert first[0] == 11 and "/etc/app.cfg (what was bound there was removed or replaced since)" in first[1][0], first
    assert first[2] == [("ext4", "rw", "/dev/vdc", "/sub", "/data/n", False),
                        ("ext4", "rw", "/dev/vdc", "/sub2", "/data/n/w", False),
                        ("ext4", "rw", "/dev/vdc", "/", "/data", False),
                        ("ext4", "rw", "/dev/vdc", "/", "/work/x y", True)], first


# --- review of a7bf08c


def test_the_volume_scripts_get_nothing_of_the_sandboxs_env(cloud, monkeypatch):
    """The guest agent gives every exec the env the sandbox was created with, and a request's env only wins per key
    (guest/src/main.rs:459-470): with PATH, TMPDIR and LC_ALL set over it, LD_PRELOAD or LD_LIBRARY_PATH into the
    volume still kept it busy for umount (409 with nothing to stop, 502 with force), LIBMOUNT_DEBUG made a 409's reason
    20 KB of debug lines, MKE2FS_CONFIG changed the format, and IFS crashed busybox's awk. Run here as the guest agent
    runs them (its defaults, the sandbox's env, the request's), with each script swapped for `env`: both see only
    their own three variables."""
    app = cloud["app"]
    sid = _running(cloud)
    seen = []
    real = guest_client.GuestClient.exec

    def exec_(self, argv, *a, **kw):
        if _vol(argv)[0]:
            seen.append((list(argv), kw.get("env") or {}))
        return real(self, argv, *a, **kw)

    monkeypatch.setattr(guest_client.GuestClient, "exec", exec_)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})[0] == 200
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")[0] == 204
    assert [_vol(argv)[0] for argv, _ in seen] == [core.VOLUME_MOUNT, core.VOLUME_UNMOUNT], seen
    agent = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root",
             "LANG": "C.UTF-8", "TERM": "xterm"}
    sandbox = {"LD_PRELOAD": "/work/lib/libpre.so", "LD_LIBRARY_PATH": "/work/lib", "LIBMOUNT_DEBUG": "all",
               "MKE2FS_CONFIG": "/work/mke2fs.conf", "IFS": ":", "PATH": "/usr/local/bin:/usr/bin:/bin",
               "TMPDIR": "/work/tmp", "LANG": "de_DE.UTF-8", "LC_ALL": "de_DE.UTF-8"}
    for argv, env in seen:
        script = _vol(argv)[0]
        probe = ["env" if a == script else a for a in argv]
        r = subprocess.run(probe, env={**agent, **sandbox, **env}, cwd="/", capture_output=True, text=True,
                           timeout=30)
        got = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        assert r.returncode == 0, (probe[:7], r)
        assert {k: got.get(k) for k in core.VOLUME_SCRIPT_ENV} == core.VOLUME_SCRIPT_ENV, (probe[:7], got)
        assert not set(got) & {"LD_PRELOAD", "LD_LIBRARY_PATH", "LIBMOUNT_DEBUG", "MKE2FS_CONFIG", "IFS", "LANG",
                               "HOME", "TERM"}, (probe[:7], got)


def _kernel_mount(d) -> str:
    """A mount like the kernel's on the fakes (from the tenth review's scratch test): a new mount (-t) of the volume's
    device fails (EBUSY) where the topmost mount at that path is of the volume, a bind there works, and each mount
    made is added to the fake mountinfo, so a later one sees it."""
    mi = d / "mountinfo"
    return (f'mount() {{ printf \'mount[%s]\\n\' "$*" >> "{d}/mount.log"\n'
            f'  case "$1" in -o) return 0 ;; esac\n'
            f'  if [ "$1" = --bind ]; then tgt=$3; else tgt=$6\n'
            f'    top=$(awk -v m="$tgt" \'$5 == m {{ l = $3 }} END {{ print l }}\' "{mi}")\n'
            f'    case "$5" in /dev/vdc*) [ "$top" != 254:32 ] || '
            f'{{ echo "mount: $tgt: already mounted" >&2; return 32; }} ;; esac\n'
            f'  fi\n'
            f'  n=$(( $(wc -l < "{mi}") + 70 )); echo "$n 20 254:32 / $tgt rw - ext4 /dev/vdc rw" >> "{mi}"; '
            f'return 0; }}\n')


def test_a_whole_goes_back_where_the_same_filesystem_is_on_top_already(tmp_path):
    """A whole went back only as a new mount of its device, and the kernel refuses a new mount of a filesystem where
    the same filesystem is on top at that path (EBUSY; a bind there works; measured by the review in a user
    namespace): a self-bind of the volume (mount --bind /work /work) could not go back after a refused detach (502,
    the volume in error), where e381d64 bound it and answered 409. A whole now goes back as a part where its own
    mount fails."""
    mi = ROOT_ONLY + WORK_MOUNT + "31 30 254:32 / /work rw - ext4 /dev/vdc rw\n" + OVERLAY
    script = _with(_script_on(tmp_path, mi, live="ext4"), _umount_top(tmp_path) + _kernel_mount(tmp_path))
    r = _run(script, "0")
    assert r.returncode == 12 and "it is mounted again at: /work /work" in r.stderr, r
    log = (tmp_path / "mount.log").read_text()
    assert re.search(r"(?m)^mount\[--bind \S+/sandredu-volume\.\w+/ /work\]$", log), log
    assert _made_in(tmp_path) == [str(tmp_path / "run")] and not list((tmp_path / "run").iterdir()), log
    assert [line.split()[4] for line in (tmp_path / "mountinfo").read_text().splitlines()].count("/work") == 2


@pytest.mark.parametrize("scan", ['  for q in /proc/[0-9]*; do cat "$q/comm"; done >/dev/null 2>&1\n',
                                  "  pgrep -x sleep >/dev/null\n"])
def test_a_scan_put_in_ancestors_fails_the_guard(scan, tmp_path, monkeypatch):
    """The guard dropped the whole body of ancestors() before it looked, so a scan of this host's processes put there
    went through (the same scan anywhere else failed it). It drops only the text it knows."""
    head = "ancestors() {\n  p=$$\n"
    assert head in core.VOLUME_UNMOUNT
    monkeypatch.setattr(core, "VOLUME_UNMOUNT", core.VOLUME_UNMOUNT.replace(head, head + scan, 1))
    with pytest.raises(AssertionError, match="this host's /proc"):
        _script_on(tmp_path, ROOT_ONLY)


@pytest.mark.parametrize("lazy", [True, False])
def test_a_read_only_mount_used_at_once_goes_lazily_or_is_named_writable(lazy, tmp_path):
    """When the read-only remount failed, the plain unmount meant to take the mount away again could fail too (in use
    at once), and the mount stayed writable while the answer said it was not back. Now it goes lazily; where even that
    fails, the 502 says it is back writable."""
    mi = ROOT_ONLY + "30 20 254:32 / /work ro,relatime - ext4 /dev/vdc rw\n" + OVERLAY
    top = _umount_top(tmp_path).replace("umount() {", "umount_top() {", 1)
    back = tmp_path / "back"                   # the remount has run: from then on /work is in use
    stub = (top + f'umount() {{ case "$1" in -l) shift; {"" if lazy else "return 1; "}umount_top "$@"; return ;; '
                  f'esac; [ -e "{back}" ] && return 1; umount_top "$@"; }}\n'
                  f'mount() {{ case "$*" in *remount*) return 1 ;; esac; touch "{back}"; '
                  f'echo "77 20 254:32 / $6 rw - ext4 /dev/vdc rw" >> "{tmp_path}/mountinfo"; return 0; }}\n')
    r = _run(_with(_script_on(tmp_path, mi, live="ext4"), stub), "0")
    listed = [line.split()[4] for line in (tmp_path / "mountinfo").read_text().splitlines()]
    if lazy:
        assert r.returncode == 11 and r.stderr.rstrip().endswith("could not be mounted again at: /work"), r
        assert "/work" not in listed, listed
    else:
        assert r.returncode == 11 and "/work (it is back, but writable where it was read-only)" in r.stderr, r
        assert "/work" in listed, listed


# --- review of 90dd26f


def test_what_these_tests_start_gets_only_the_env_they_keep():
    import os
    assert {k for k in os.environ if k not in _ENV_KEEP and not k.startswith(("LC_", "PYTEST_", "COV_",
                                                                           "COVERAGE_"))} == set()


def test_the_volume_scripts_hold_nothing_the_loader_opened(tmp_path):
    """/usr/bin/env is dynamically linked, so its loader acts on the sandbox's env before `env -i` clears it: with
    LD_DEBUG and LD_DEBUG_OUTPUT into the volume it opens a file there, not close-on-exec, which the script and its
    umount then held (409, 502 with force, a delete left it mounted; measured by the review in a user namespace, and
    again here). Both scripts close 3 to 9 first. Run here through volume_script()'s argv with that env."""
    d = tmp_path
    top = _umount_top(d).replace("umount() {", "umount_top() {", 1)
    # what the script's shell holds when it unmounts (fd 3 there is the pipe of the $(...) the umount runs in)
    # (no glob: the unmount loop runs under set -f)
    stub = top + f'umount() {{ ls -l /proc/$$/fd > "{d}/fds"; umount_top "$@"; }}\n'
    script = _with(_script_on(d, ROOT_ONLY + WORK_MOUNT), stub)
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LD_DEBUG": "files",
           "LD_DEBUG_OUTPUT": str(d / "ld")}
    r = subprocess.run(core.volume_script(script, "vdc", "0"), env=env, capture_output=True, text=True, timeout=60)
    assert list((d).glob("ld.*")), "the loader wrote no debug file: the test proves nothing"
    held = (d / "fds").read_text()
    assert held and str(d / "ld") not in held, held
    assert r.returncode == 0 and r.stdout.strip().splitlines()[-1:] == [core.VOLUME_OUT], r
    for script in (core.VOLUME_MOUNT, core.VOLUME_UNMOUNT):       # the mount script too, first thing
        assert script.lstrip("\n").split("\n", 1)[0] == core.VOLUME_FDS


def test_a_script_that_did_not_run_is_not_taken_for_done(cloud, monkeypatch):
    """With LD_TRACE_LOADED_OBJECTS in the sandbox's env (any value: the name is enough), the loader of /usr/bin/env
    lists its libraries and exits 0, and the script never runs: a detach answered done with the volume mounted, and
    the device then left the VM under it; an attach answered attached with nothing mounted. The scripts end with a
    line of their own now, and exit 0 without it is a failure."""
    app = cloud["app"]
    sid = _running(cloud)
    assert call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL, "mount_path": "/work"})[0] == 200
    trace = {"exit_code": 0, "stdout": b"\tlinux-vdso.so.1 (0x00007ffc)\n\tlibc.so.6 => /lib/libc.so.6\n",
             "stderr": b""}
    real = guest_client.GuestClient.exec
    monkeypatch.setattr(guest_client.GuestClient, "exec",
                        lambda self, argv, *a, **kw: trace if _vol(argv)[0] else real(self, argv, *a, **kw))
    st, body = call(app, "DELETE", f"/v1/sandboxes/{sid}/volumes/{VOL}")
    assert st == 502 and "did not run" in json.dumps(body), (st, body)
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/volumes")
    assert [v["volume_id"] for v in body["volumes"]] == [VOL], body          # still there, in error
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL2, "mount_path": "/data"})
    assert st >= 500 and "did not run" in json.dumps(body), (st, body)
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/volumes")
    assert VOL2 not in [v["volume_id"] for v in body["volumes"]], body


def test_a_lazy_undo_only_where_a_later_check_sees_the_mount(tmp_path):
    """A read-only mount that could not be made read-only again went lazily, which leaves a live mount no listing
    shows; for a filesystem live() cannot see (vfat: no /sys/fs entry) a later detach would then answer done with a
    writer still on it. There it stays, and the 502 says it is back writable."""
    mi = ROOT_ONLY + ("30 20 254:32 / /work rw - vfat /dev/vdc rw\n"
                      "31 20 254:32 / /w2 ro,relatime - vfat /dev/vdc rw\n")
    top = _umount_top(tmp_path).replace("umount() {", "umount_top() {", 1)
    back = tmp_path / "back"
    stub = (top + f'umount() {{ printf \'umount[%s]\\n\' "$*" >> "{tmp_path}/calls.log"; '
                  f'case "$1" in -l) shift; umount_top "$@"; return ;; esac; '
                  f'[ "$1" = /work ] && return 1; [ -e "{back}" ] && return 1; umount_top "$@"; }}\n'
                  f'mount() {{ case "$*" in *remount*) return 1 ;; esac; touch "{back}"; '
                  f'echo "77 20 254:32 / $6 rw - vfat /dev/vdc rw" >> "{tmp_path}/mountinfo"; return 0; }}\n')
    r = _run(_with(_script_on(tmp_path, mi), stub), "0")
    assert r.returncode == 11 and "/w2 (it is back, but writable where it was read-only)" in r.stderr, r
    assert "umount[-l /w2]" not in (tmp_path / "calls.log").read_text(), (tmp_path / "calls.log").read_text()


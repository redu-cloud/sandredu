"""Cinder volumes for sandboxes (docs/volumes.md): the API's checks (as the caller, the hosts' slots, the cold path),
the agent's attachment, connection, records and release, the owner process's slots, and Firecracker's placeholder
drives."""

import hashlib
import json
import pathlib

import pytest

from sandredu.agent import volumes as vol_mod
from sandredu.api import app as api_app
from sandredu.common import context, exception
from sandredu.db import api as db
from sandredu.engines import firecracker as fc
from sandredu.shim import core
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)

VOL = "0b5c3f00-0000-4000-8000-000000000001"
VOL2 = "0b5c3f00-0000-4000-8000-000000000002"


class FakeCinder:
    def __init__(self):
        self.calls, self.n = [], 0

    def attachment_create(self, volume_id, instance_uuid, connector, mode="rw"):
        self.n += 1
        self.calls.append(("create", volume_id, instance_uuid, connector.get("host"), mode))
        # flat, as Cinder's attachments API answers (the driver's data beside driver_volume_type)
        return {"id": f"att-{self.n}", "connection_info": {"driver_volume_type": "iscsi", "target_lun": self.n,
                                                           "attachment_id": f"att-{self.n}"}}

    def attachment_complete(self, attachment_id):
        self.calls.append(("complete", attachment_id))

    def attachment_delete(self, attachment_id):
        self.calls.append(("delete", attachment_id))


class FakeBrick:
    def __init__(self, fail_connect=False):
        self.fail_connect, self.calls = fail_connect, []

    def get_connector_properties(self, root_helper, my_ip, multipath, enforce_multipath, host=None):
        return {"host": host, "initiator": "iqn.2026-11.test:node1", "ip": my_ip}

    @property
    def InitiatorConnector(self):  # noqa: N802 - os-brick's name
        brick = self

        class Factory:
            @staticmethod
            def factory(protocol, root_helper, **kw):
                class Conn:
                    def connect_volume(self, data):
                        brick.calls.append(("connect", protocol, data["target_lun"]))
                        if brick.fail_connect:
                            raise RuntimeError("iscsiadm: no portal")
                        return {"path": f"/dev/sd{chr(ord('a') + data['target_lun'])}", "type": "block"}

                    def disconnect_volume(self, data, device_info, force=False, ignore_errors=False):
                        brick.calls.append(("disconnect", data["target_lun"], (device_info or {}).get("path")))

                return Conn()

        return Factory


@pytest.fixture
def cloud(stack, monkeypatch, tmp_path):  # noqa: F811
    """The stack with fake Cinder volumes as the caller sees them, a fake Cinder and os-brick on the agent."""
    seen = {VOL: {"id": VOL, "status": "available", "size": 1, "encrypted": False},
            VOL2: {"id": VOL2, "status": "available", "size": 2, "encrypted": False}}
    monkeypatch.setattr(api_app, "_cinder_volume_as_caller", lambda ctx, vid: seen.get(vid))
    cinder, brick = FakeCinder(), FakeBrick()
    stack["agent"].volumes = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)
    stack["agent"].report()                               # the host reports its engines' volume slots
    call(stack["app"], "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "visibility": "public"}, roles="admin,member,reader")
    return {**stack, "volumes": seen, "cinder": cinder, "brick": brick, "records": tmp_path / "volumes"}


def test_a_sandbox_with_volumes_attaches_mounts_and_lets_go(cloud):
    app = cloud["app"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [
        {"id": VOL, "mount_path": "/data"}, {"id": VOL2}]})
    assert st == 201, body
    sb = body["sandbox"]
    assert sb["volumes"] == [
        {"volume_id": VOL, "mount_path": "/data", "guest_device": "vdc", "formatted": False, "status": "attached"},
        {"volume_id": VOL2, "mount_path": f"/mnt/volumes/{VOL2}", "guest_device": "vdd", "formatted": False,
         "status": "attached"}]
    assert db.sandbox_get(context.get_admin_context(), sb["id"])["decision"]["path"] == "cold"   # never a warm VM
    assert [c[0] for c in cloud["cinder"].calls] == ["create", "complete", "create", "complete"]
    assert cloud["cinder"].calls[0][1:] == (VOL, sb["id"], "node1", "rw")
    assert len(json.loads((cloud["records"] / f"{sb['id']}.json").read_text())) == 2
    st, body = call(app, "GET", f"/v1/sandboxes/{sb['id']}/events")
    assert sum(1 for e in body["events"] if e["kind"] == "volume.attached") == 2
    st, _ = call(app, "DELETE", f"/v1/sandboxes/{sb['id']}")
    assert st == 204
    cloud["app"].drain()
    cloud["agent"].drain()
    assert sorted(c[0] for c in cloud["brick"].calls) == ["connect", "connect", "disconnect", "disconnect"]
    assert [c for c in cloud["cinder"].calls if c[0] == "delete"] == [("delete", "att-1"), ("delete", "att-2")]
    assert not (cloud["records"] / f"{sb['id']}.json").exists()


def test_volumes_are_checked_before_anything_is_claimed(cloud, monkeypatch):
    app = cloud["app"]
    cases = [([{"id": "nope"}], 404, "volume nope not found"),
             ([{"id": VOL, "mount_path": "/etc/x"}], 400, "outside the system's own directories"),
             ([{"id": VOL, "mount_path": "relative"}], 400, "must be an absolute path"),
             ([{"id": VOL}, {"id": VOL}], 400, "may come once"),
             ([{"id": VOL, "format": "yes"}], 400, "format must be true or false"),
             ([{"id": VOL}, {"id": VOL2}, {"id": VOL}], 400, "may come once"),
             ("x", 400, "non-empty list")]
    for vols, want, msg in cases:
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": vols})
        assert st == want and msg in json.dumps(body), (vols, st, body)
    cloud["volumes"][VOL]["status"] = "in-use"
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 409 and "only an available volume" in json.dumps(body)
    cloud["volumes"][VOL].update(status="available", encrypted=True)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 400 and "encrypted" in json.dumps(body)
    cloud["volumes"][VOL]["encrypted"] = False
    monkeypatch.setattr(type(cloud["agent"].engines["fake"]), "volume_slots", 1)
    cloud["agent"].report()
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}, {"id": VOL2}]})
    assert st == 400 and "can have 1 volume(s) on this cloud" in json.dumps(body)
    assert not cloud["cinder"].calls                    # nothing was attached for any of these


def test_a_volume_that_does_not_connect_leaves_nothing_behind(cloud):
    cloud["brick"].fail_connect = True
    st, body = call(cloud["app"], "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st >= 500, body
    assert [c[0] for c in cloud["cinder"].calls] == ["create", "delete"]       # the attachment went again
    # and the host disconnected: a connect that failed half way may have logged in (review of the volume commits)
    assert cloud["brick"].calls == [("connect", "iscsi", 1), ("disconnect", 1, None)]
    assert not list(cloud["records"].glob("*.json"))


def test_the_garbage_collection_releases_volumes_of_sandboxes_that_are_gone(tmp_path):
    cinder, brick = FakeCinder(), FakeBrick()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)
    v.attach("sb-live", VOL)
    v.attach("sb-gone", VOL2)
    assert v.garbage_collect({"sb-live"}) == 1
    assert ("delete", "att-2") in cinder.calls and ("delete", "att-1") not in cinder.calls
    assert [p.name for p in (tmp_path / "volumes").glob("*.json")] == ["sb-live.json"]
    assert oct((tmp_path / "volumes" / "sb-live.json").stat().st_mode & 0o777) == "0o600"


def test_firecracker_snapshots_carry_placeholder_slots_a_volume_takes_over(tmp_path, monkeypatch):
    e = fc.FirecrackerEngine(volume_slots=2)
    assert e.capabilities().volumes == 2 and e.layout() == "vol2wb" and fc.FirecrackerEngine().layout() == ""
    more = fc.FirecrackerEngine(volume_slots=2, guest_boot_args=" mitigations=off  quiet ")     # templates built anew
    assert more.layout() == "vol2wb-args" + hashlib.sha256(b"mitigations=off quiet").hexdigest()[:8]
    assert len({fc.FirecrackerEngine(guest_boot_args=a).layout() for a in ("", "mitigations=off", "mitigations=auto")}) == 3
    # Writeback: the guest's flushes reach the volume (Firecracker's default, Unsafe, offers the guest no flush)
    assert fc.volume_drive(1) == {"drive_id": "vol1", "path_on_host": "vol1.img", "is_root_device": False,
                                  "is_read_only": False, "cache_type": "Writeback"}
    e._make_placeholders(tmp_path, owned=False)
    assert [(p.name, p.stat().st_size) for p in sorted(tmp_path.glob("vol*.img"))] == [("vol0.img", 4096),
                                                                                    ("vol1.img", 4096)]
    patched, nodes = [], []

    class API:
        def patch(self, path, body):
            patched.append((path, body["path_on_host"]))

    monkeypatch.setattr(e, "_api", lambda h: API())
    monkeypatch.setattr(fc.os, "mknod", lambda path, mode, dev: nodes.append((pathlib.Path(path).name, dev)))
    monkeypatch.setattr(fc.stat, "S_ISBLK", lambda mode: True)
    h = type("H", (), {"workdir": tmp_path, "meta": {"volume_slots": 2}})()
    assert e.attach_volume(h, 1, "/dev/null") == "vdd"
    assert patched == [("/drives/vol1", "vol1.dev")] and nodes[0][0] == "vol1.dev"
    e.detach_volume(h, 1)
    assert patched[-1] == ("/drives/vol1", "vol1.img")
    h.meta["volume_slots"] = 0                            # a VM from a snapshot made before volume slots
    with pytest.raises(fc.base.EngineError, match="has 0 volume slot"):
        e.attach_volume(h, 0, "/dev/null")


def test_snapshots_with_slots_have_their_own_key():
    from sandredu.agent.templates import TemplateStore

    key = TemplateStore.snapshot_key
    t = {"id": "a" * 36}
    assert key(None, t, 1, 512, True, "fp") != key(None, t, 1, 512, True, "fp", layout="vol2wb")
    assert key(None, t, 1, 512, True, "fp", layout="vol2") != key(None, t, 1, 512, True, "fp", layout="vol2wb")
    assert key(None, t, 1, 512, True, "fp") == key(None, t, 1, 512, True, "fp", layout="")      # as before


def test_cinder_errors_say_what_was_asked():
    class Adapter:
        def request(self, path, method, **kw):
            assert kw["headers"]["OpenStack-API-Version"] == vol_mod.CINDER_VERSION
            return type("R", (), {"status_code": 400, "text": "Invalid volume: is attached", "content": b"x"})()

    with pytest.raises(exception.SandreduException, match="Cinder POST /attachments: 400 Invalid volume"):
        vol_mod.Cinder(adapter=Adapter()).attachment_create(VOL, "sb", {}, "rw")


def test_os_brick_is_set_up_before_its_first_connector(monkeypatch, tmp_path):
    """os_brick.setup(CONF) before the first connector, so os-brick's locks take the service's lock path (measured
    live: os-brick 7.1 warned on every attach without it); a host with no lock path at all gets the state
    directory's; as root, os-brick's privileged calls run in the agent (no privsep daemon through sudo)."""
    import sys
    import types

    from oslo_config import cfg

    seen = []
    os_brick = types.ModuleType("os_brick")

    def setup(conf):                                    # what os-brick's setup does (opts.set_defaults)
        seen.append("setup")
        conf.register_opts([cfg.StrOpt("lock_path")], group="os_brick")
        conf.set_default("lock_path", conf.oslo_concurrency.lock_path, "os_brick")

    os_brick.setup = setup
    initiator = types.ModuleType("os_brick.initiator")
    os_brick.initiator = initiator
    initiator.connector = connector = types.ModuleType("os_brick.initiator.connector")
    os_brick.privileged = privileged = types.ModuleType("os_brick.privileged")
    privileged.default = types.SimpleNamespace(set_client_mode=lambda on: seen.append(("client_mode", on)))
    for mod in (os_brick, initiator, connector, privileged):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setattr(vol_mod.os, "geteuid", lambda: 0)
    for lock_path, want in (("/var/lib/sandredu/tmp", "/var/lib/sandredu/tmp"), (None, str(tmp_path / "lock"))):
        conf = cfg.ConfigOpts()
        conf.register_opts([cfg.StrOpt("state_path", default=str(tmp_path))])
        conf.register_opts([cfg.StrOpt("lock_path", default=lock_path)], group="oslo_concurrency")
        monkeypatch.setattr(vol_mod, "CONF", conf)
        seen.clear()
        assert vol_mod.Volumes("node1", tmp_path).brick() is connector
        assert seen == ["setup", ("client_mode", False)]
        assert conf.os_brick.lock_path == want
    assert (tmp_path / "lock").is_dir()


def test_cinders_flat_connection_info_is_given_to_os_brick_in_its_shape():
    flat = {"driver_volume_type": "iscsi", "target_portal": "10.0.0.1:3260", "target_lun": 1, "attachment_id": "a"}
    assert vol_mod.old_style(flat) == {"driver_volume_type": "iscsi",
                                       "data": {"target_portal": "10.0.0.1:3260", "target_lun": 1}}
    assert vol_mod.old_style(None) == {"driver_volume_type": None, "data": {}}


# -- review of the volume commits (69fe0eb..2269661), 2026-11-12: each test failed on 2269661 ----------------------

def test_a_host_short_of_volume_slots_is_not_chosen(cloud, monkeypatch):
    """The API checks that some host can take the volumes, so the host chosen must have the slots too: a disabled
    host's slots let a create through to a host without any, where it failed after Cinder's attachment."""
    from tests.unit.fakes import FakeEngine

    monkeypatch.setattr(FakeEngine, "volume_slots", 0)          # node1, the only host Placement offers
    cloud["agent"].report()
    ctx = context.get_admin_context()
    db.host_upsert(ctx, "node2", {"engines": ["fake"], "capacity": {"volume_slots": {"fake": 2}}})
    db.host_update(ctx, "node2", {"disabled": True})
    st, body = call(cloud["app"], "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 503 and "fewer than 1 volume slot(s) for fake" in json.dumps(body), (st, body)
    assert not cloud["cinder"].calls and not cloud["brick"].calls


class _Net:
    """The agent's network part, as far as a cleanup calls it."""
    pool = None
    work = None

    def __init__(self):
        self.cleaned = []

    def cleanup(self, sandbox_id, port_id, **kw):
        self.cleaned.append(sandbox_id)

    def retry_failed_deletes(self):
        pass

    def moves_due(self):
        return []


def test_a_cinder_error_on_delete_still_cleans_the_network(cloud):
    """Raised before the network part, a failed volume release left the port, the OVS port and the namespace (the
    owner process's error is raised after it). The cleanup is recorded as failed, and a retry lets go."""
    app, agent = cloud["app"], cloud["agent"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    net = agent.network = _Net()
    real_delete = cloud["cinder"].attachment_delete

    def delete(attachment_id):
        raise exception.SandreduException(f"Cinder DELETE /attachments/{attachment_id}: 503 Service Unavailable")

    cloud["cinder"].attachment_delete = delete
    call(app, "DELETE", f"/v1/sandboxes/{sid}")
    app.drain()
    agent.drain()
    assert net.cleaned == [sid], "the network cleanup did not run"
    assert sid in agent._cleanup_failed and (cloud["records"] / f"{sid}.json").exists()
    cloud["cinder"].attachment_delete = real_delete
    agent._cleanup(sid, "a failed cleanup tried again")
    assert not (cloud["records"] / f"{sid}.json").exists() and sid not in agent._cleanup_failed


def test_a_cleanup_asked_for_during_the_attach_runs_after_it(cloud):
    """The report loop's cleanup (an owner process gone) did not wait for a start: run beside the attach, it let go
    of volume 1 while the start then attached volume 2, which nothing let go of until the agent restarted."""
    agent, cinder = cloud["agent"], cloud["cinder"]
    real_create = cinder.attachment_create

    def create(volume_id, instance_uuid, connector, mode="rw"):
        if cinder.n == 1:                                   # volume 1 is in: the report loop's cleanup comes now
            agent._cleanup(instance_uuid, "owner process gone", wait=False)
        return real_create(volume_id, instance_uuid, connector, mode)

    cinder.attachment_create = create
    st, body = call(cloud["app"], "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}, {"id": VOL2}]})
    assert st != 201 and "went while it started" in json.dumps(body), (st, body)
    cloud["app"].drain()
    agent.drain()
    made = {f"att-{i}" for i in range(1, cinder.n + 1)}
    deleted = {c[1] for c in cinder.calls if c[0] == "delete"}
    assert made == deleted == {"att-1", "att-2"}, (made, deleted)
    assert not list(cloud["records"].glob("*.json"))
    assert sorted(c[0] for c in cloud["brick"].calls) == ["connect", "connect", "disconnect", "disconnect"]


class _Killed(BaseException):
    """The agent process dies (a container restart, an OOM kill): nothing after this point runs."""


class _SessionBrick(FakeBrick):
    """os-brick as far as sessions go: a connect logs in, a disconnect logs out (found from the connection
    properties, as os-brick 7.1.1's iSCSI connector does)."""

    def __init__(self, die_in_connect=False):
        super().__init__()
        self.sessions, self.die_in_connect = set(), die_in_connect

    @property
    def InitiatorConnector(self):  # noqa: N802 - os-brick's name
        brick = self

        class Factory:
            @staticmethod
            def factory(protocol, root_helper, **kw):
                class Conn:
                    def connect_volume(self, data):
                        brick.sessions.add(data["target_lun"])
                        if brick.die_in_connect:
                            raise _Killed("the agent died while os-brick waited for the device")
                        return {"path": "/dev/sdb", "type": "block"}

                    def disconnect_volume(self, data, device_info, force=False, ignore_errors=False):
                        brick.sessions.discard(data["target_lun"])

                return Conn()

        return Factory


def test_a_record_without_device_info_is_still_disconnected(tmp_path, monkeypatch):
    """device_info is saved after connect_volume returns: an agent that died during the connect (logged in, the
    device scan still going) or right after it left a record without it, and the release after the restart deleted
    the attachment but never logged the host out."""
    cinder, brick = FakeCinder(), _SessionBrick(die_in_connect=True)
    with pytest.raises(_Killed):
        vol_mod.Volumes("node1", tmp_path / "a", cinder=cinder, brick=brick).attach("sb-1", VOL)
    assert vol_mod.Volumes("node1", tmp_path / "a", cinder=cinder, brick=brick).garbage_collect(set()) == 1
    assert ("delete", "att-1") in cinder.calls and brick.sessions == set()

    cinder, brick = FakeCinder(), _SessionBrick()
    v = vol_mod.Volumes("node1", tmp_path / "b", cinder=cinder, brick=brick)
    real_save = v._save

    def save(sid, records):
        if any(r.get("device_info") for r in records):
            raise _Killed("the agent died before the record got device_info")
        real_save(sid, records)

    monkeypatch.setattr(v, "_save", save)
    with pytest.raises(_Killed):
        v.attach("sb-1", VOL)
    assert vol_mod.Volumes("node1", tmp_path / "b", cinder=cinder, brick=brick).garbage_collect(set()) == 1
    assert ("delete", "att-1") in cinder.calls and brick.sessions == set()


def test_attach_volume_does_not_chown_through_a_link(tmp_path, monkeypatch):
    """The jail root is the running VMM's to write: a link it puts in the device node's place before root chowns
    the node must not be followed (security review finding 9, docs/admin/operator-guide.md)."""
    import os

    e = fc.FirecrackerEngine(volume_slots=1, use_jailer=True, jailer_uid=42500, jailer_gid=42500)
    victim = tmp_path / "a-file-of-the-hosts"
    victim.write_text("x")
    jail = tmp_path / "jail"
    jail.mkdir()
    chowned = []

    class API:
        def patch(self, path, body):
            pass

    monkeypatch.setattr(fc.os, "mknod", lambda path, mode, dev: os.symlink(victim, path))   # swapped by the VMM
    monkeypatch.setattr(fc.os, "chown", lambda path, uid, gid, *, dir_fd=None, follow_symlinks=True: chowned.append(
        os.path.realpath(path) if follow_symlinks else os.path.abspath(path)))
    monkeypatch.setattr(fc.stat, "S_ISBLK", lambda mode: True)
    monkeypatch.setattr(e, "_api", lambda h: API())
    e.attach_volume(type("H", (), {"workdir": jail, "meta": {"volume_slots": 1}})(), 0, "/dev/null")
    assert chowned == [str(jail / "vol0.dev")], chowned


def test_one_volume_under_two_spellings_and_multiattach_volumes_are_refused(cloud, monkeypatch):
    """Cinder finds a volume by its id in capitals too (measured) and takes a second attachment for the same
    instance (cinder 29.1.1 _attachment_reserve): one volume under two spellings was attached and mounted twice. A
    multiattach volume can be attached again while in use: two sandboxes would mount one filesystem."""
    seen = cloud["volumes"]
    monkeypatch.setattr(api_app, "_cinder_volume_as_caller", lambda ctx, vid: seen.get(vid.lower()))   # as Cinder
    app = cloud["app"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}, {"id": VOL.upper()}]})
    assert st == 400 and "may come once" in json.dumps(body), (st, body)
    assert not cloud["cinder"].calls
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL.upper()}]})
    assert st == 201, body                                  # Cinder's own spelling from here on
    assert body["sandbox"]["volumes"][0]["volume_id"] == VOL
    assert body["sandbox"]["volumes"][0]["mount_path"] == f"/mnt/volumes/{VOL}"
    assert cloud["cinder"].calls[0][1] == VOL
    seen[VOL2]["multiattach"] = True
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL2}]})
    assert st == 400 and "is multiattach" in json.dumps(body), (st, body)


def test_idle_pause_does_not_stop_a_volume_release(cloud, monkeypatch):
    """A VM its owner paused is resumed to sync and unmount its volumes. Nothing marked that as activity, so with
    idle pause on, the idle loop paused it again under the guest's sync, which then waited out its timeout."""
    import threading
    import time

    from sandredu import guest_client

    app = cloud["app"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    shim = cloud["agent"].shims.client(sid).shim
    shim.pause(reason="api")
    shim.idle_pause_s = 1
    shim._last_busy = time.monotonic() - 60                 # paused by its owner a minute ago
    seen = []
    real_exec = guest_client.GuestClient.exec

    def exec_(self, argv, *a, **kw):
        if "umount" in " ".join(argv):
            time.sleep(1.5)                                 # a sync that waits on I/O, at no CPU
            seen.append(shim.state)
            return {"exit_code": 0, "stdout": f"{core.VOLUME_OUT}\n".encode(), "stderr": b""}  # its last line
        return real_exec(self, argv, *a, **kw)

    monkeypatch.setattr(guest_client.GuestClient, "exec", exec_)
    threading.Thread(target=shim._idle_loop, daemon=True).start()    # checks once a second
    out = shim.volume_release_all()
    assert seen == ["running"] and out[0]["unmounted"] is True, (seen, out)
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}")[0] == 204


# -- second review (of 49f7b30), 2026-11-13: each test failed on 49f7b30 ----------------------------------------------

class _NoConnectorBrick(FakeBrick):
    """os-brick that cannot build a connector for the volume's protocol (its factory raises)."""

    @property
    def InitiatorConnector(self):  # noqa: N802 - os-brick's name
        class Factory:
            @staticmethod
            def factory(protocol, root_helper, **kw):
                raise ValueError(f"{protocol}_mount_point_base required")

        return Factory


def test_a_volume_that_never_connected_still_lets_go_of_its_attachment(cloud, tmp_path):
    """The disconnect that now runs also for a record without device_info raised before the attachment delete: the
    attachment stayed in Cinder for good, and every cleanup and garbage collection failed the same way."""
    import time

    cinder = FakeCinder()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=_NoConnectorBrick())
    with pytest.raises(ValueError):
        v.attach("sb-1", VOL)
    assert ("delete", "att-1") in cinder.calls and v.records("sb-1") == []

    agent, app = cloud["agent"], cloud["app"]
    agent.volumes = vol_mod.Volumes("node1", agent.volumes.dir.parent, cinder=cloud["cinder"],
                                    brick=_NoConnectorBrick())
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st >= 500, body
    app.drain()
    agent.drain()
    deadline = time.monotonic() + 5                     # the conductor's destroy of the failed build: its own thread
    while time.monotonic() < deadline and not agent._cleanups and not agent._cleanup_failed:
        time.sleep(0.05)
    assert [c for c in cloud["cinder"].calls if c[0] == "delete"] == [("delete", "att-1")]
    assert not list(cloud["records"].glob("*.json")) and not agent._cleanup_failed


def test_a_volume_release_that_begins_during_an_idle_pause_resumes_the_vm(cloud, monkeypatch):
    """A hold counted under a lock of its own could begin while the idle loop was inside its pause: it saw the VM
    running and not marked paused, did not resume it, and the guest's sync and unmount ran in a paused VM.
    Deterministic: the fake engine's pause, called from the idle loop, waits until the release's command began."""
    import threading
    import time

    from sandredu import guest_client

    st, body = call(cloud["app"], "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    shim = cloud["agent"].shims.client(sid).shim
    eng = shim.engine
    guest = eng.guests[sid]
    in_pause, go = threading.Event(), threading.Event()
    real_pause = eng.pause

    def pause(h):
        if threading.current_thread().name == "idle-under-test":
            in_pause.set()                                  # past the locked hold check, not yet marked paused
            go.wait(3)
        real_pause(h)

    monkeypatch.setattr(eng, "pause", pause)
    seen = []
    real_exec = guest_client.GuestClient.exec

    def exec_(self, argv, *a, **kw):
        if "umount" in " ".join(argv):
            go.set()                                        # the pause under way ends
            deadline = time.monotonic() + 2
            while not guest.paused and time.monotonic() < deadline:
                time.sleep(0.01)
            seen.append("paused" if guest.paused else "running")
            return {"exit_code": 0, "stdout": f"{core.VOLUME_OUT}\n".encode(), "stderr": b""}  # its last line
        return real_exec(self, argv, *a, **kw)

    monkeypatch.setattr(guest_client.GuestClient, "exec", exec_)
    shim.idle_pause_s = 1
    shim._last_busy = time.monotonic() - 60                 # idle for a minute: the next pass pauses
    threading.Thread(target=shim._idle_loop, daemon=True, name="idle-under-test").start()
    assert in_pause.wait(5), "the idle loop did not pause"
    threading.Timer(0.3, go.set).start()                    # the pause ends on its own, as a VMM's does
    out = shim.volume_release_all()
    go.set()
    assert seen == ["running"] and out[0]["unmounted"] is True, (seen, out)
    assert call(cloud["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204      # its idle loop ends with it


# -- third review (of 44eb938), 2026-11-13: each test failed on 44eb938 -----------------------------------------------

class _FlakyDisconnectBrick(_SessionBrick):
    """Sessions as _SessionBrick; the first disconnect fails (a transient iscsiadm or lock error)."""

    def __init__(self):
        super().__init__()
        self.fail_disconnects = 1

    @property
    def InitiatorConnector(self):  # noqa: N802 - os-brick's name
        brick = self
        inner = _SessionBrick.InitiatorConnector.fget(self)

        class Factory:
            @staticmethod
            def factory(protocol, root_helper, **kw):
                conn = inner.factory(protocol, root_helper, **kw)
                real = conn.disconnect_volume

                def disconnect_volume(data, device_info, force=False, ignore_errors=False):
                    if brick.fail_disconnects:
                        brick.fail_disconnects -= 1
                        raise RuntimeError("iscsiadm: exit 15, session busy")
                    return real(data, device_info, force=force, ignore_errors=ignore_errors)

                conn.disconnect_volume = disconnect_volume
                return conn

        return Factory


def test_a_connected_record_without_device_info_keeps_its_attachment_when_the_disconnect_fails(tmp_path,
                                                                                                monkeypatch):
    """No device_info does not mean never connected: an agent that died right after connect_volume returned left the
    host logged in. When the disconnect after the restart failed, 44eb938 deleted the attachment and dropped the
    record, and nothing ever tried the logout again."""
    cinder, brick = FakeCinder(), _FlakyDisconnectBrick()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)
    real_save = v._save

    def save(sid, records):
        if any(r.get("device_info") for r in records):
            raise _Killed("the agent died right after connect_volume returned")
        real_save(sid, records)

    monkeypatch.setattr(v, "_save", save)
    with pytest.raises(_Killed):
        v.attach("sb-1", VOL)
    assert brick.sessions == {1} and "device_info" not in v.records("sb-1")[0]
    after = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)    # the agent started again
    after.garbage_collect(set())                            # its disconnect fails once
    assert brick.sessions == {1} and ("delete", "att-1") not in cinder.calls and after.records("sb-1")
    after.garbage_collect(set())                            # the next try logs out, then deletes
    assert brick.sessions == set() and ("delete", "att-1") in cinder.calls and not after.records("sb-1")


def test_an_attachment_that_cannot_be_recorded_goes_at_once(tmp_path, monkeypatch):
    """The record is what lets go of an attachment later: when it cannot be written (a full disk), nothing would."""
    cinder = FakeCinder()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=FakeBrick())

    def save(sid, records):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(v, "_save", save)
    with pytest.raises(OSError):
        v.attach("sb-1", VOL)
    assert [c[0] for c in cinder.calls] == ["create", "delete"] and cinder.calls[1] == ("delete", "att-1")


# -- fourth review (of 0a875c3), 2026-11-13: each test failed on 0a875c3 ----------------------------------------------

class _ChainingISCSI(FakeBrick):
    """os-brick's iSCSI disconnect as its code does it (os-brick 7.1.1 iscsi.py, _cleanup_connection): with force a
    failed step is collected and the others still run; at the end the failures are raised unless ignore_errors (then
    only logged). A connect logs in; the first logout fails (iscsid restarting)."""

    def __init__(self):
        super().__init__()
        self.sessions, self.fail_logouts = set(), 1

    @property
    def InitiatorConnector(self):  # noqa: N802 - os-brick's name
        brick = self

        class Factory:
            @staticmethod
            def factory(protocol, root_helper, **kw):
                class Conn:
                    def connect_volume(self, data):
                        brick.sessions.add(data["target_lun"])
                        return {"path": "/dev/sdb", "type": "block"}

                    def disconnect_volume(self, data, device_info, force=False, ignore_errors=False):
                        chained = []
                        try:
                            if brick.fail_logouts:
                                brick.fail_logouts -= 1
                                raise RuntimeError("iscsiadm --logout: exit 20, could not connect to iscsid")
                            brick.sessions.discard(data["target_lun"])
                        except Exception as e:  # noqa: BLE001
                            if not force:
                                raise
                            chained.append(e)
                        if chained and not ignore_errors:
                            raise chained[0]

                return Conn()

        return Factory


def test_a_failed_logout_keeps_the_attachment_and_the_record(cloud, tmp_path):
    """The disconnect passed ignore_errors, so os-brick only logged a failed logout: the attachment and the record
    went with the host still logged in, and nothing tried the logout again."""
    cinder, brick = FakeCinder(), _ChainingISCSI()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)
    v.attach("sb-1", VOL)
    with pytest.raises(RuntimeError):
        v.release("sb-1")
    assert brick.sessions == {1} and ("delete", "att-1") not in cinder.calls and v.records("sb-1")

    agent, app = cloud["agent"], cloud["app"]                # through the agent: a failed cleanup, tried again
    brick = _ChainingISCSI()
    agent.volumes = vol_mod.Volumes("node1", agent.volumes.dir.parent, cinder=cloud["cinder"], brick=brick)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    app.drain()
    agent.drain()
    assert brick.sessions == {1} and sid in agent._cleanup_failed
    assert not [c for c in cloud["cinder"].calls if c[0] == "delete"]
    agent._cleanup(sid, "a failed cleanup tried again")
    assert brick.sessions == set() and [c for c in cloud["cinder"].calls if c[0] == "delete"] == [("delete", "att-1")]
    assert not agent.volumes.records(sid) and sid not in agent._cleanup_failed


def test_a_failed_record_save_whose_delete_fails_raises_the_save_error(tmp_path, monkeypatch):
    """Cinder's error replaced the disk's: the row's fault named Cinder."""
    import errno

    cinder = FakeCinder()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=FakeBrick())

    def save(sid, records):
        raise OSError(errno.ENOSPC, "No space left on device")

    def delete(attachment_id):
        raise exception.SandreduException(f"Cinder DELETE /attachments/{attachment_id}: 503 Service Unavailable")

    monkeypatch.setattr(v, "_save", save)
    cinder.attachment_delete = delete
    with pytest.raises(OSError) as e:
        v.attach("sb-1", VOL)
    assert e.value.errno == errno.ENOSPC


def test_a_failed_startup_garbage_collection_is_tried_again(cloud, monkeypatch):
    """A record the garbage collection at agent start could not let go of (Cinder not up yet after a reboot) waited
    for the next agent start, its volume held in Cinder meanwhile: now it is a failed cleanup, tried again."""
    agent = cloud["agent"]
    state = agent.volumes.dir.parent
    cinder = FakeCinder()
    vol_mod.Volumes("node1", state, cinder=cinder, brick=FakeBrick()).attach("sb-gone", VOL)    # before a crash
    down = {"n": 1}
    real_delete = cinder.attachment_delete

    def delete(attachment_id):
        if down["n"]:
            down["n"] -= 1
            raise exception.SandreduException("Cinder DELETE: Unable to establish connection (Cinder not up yet)")
        real_delete(attachment_id)

    cinder.attachment_delete = delete
    agent.volumes = vol_mod.Volumes("node1", state, cinder=cinder, brick=FakeBrick())   # the agent started again
    agent.startup()
    assert agent.volumes.records("sb-gone") and "sb-gone" in agent._cleanup_failed
    monkeypatch.setattr(type(agent), "CLEANUP_RETRY_S", 0.0)
    agent.report()                                          # the report loop tries failed cleanups again
    agent.drain()
    assert not agent.volumes.records("sb-gone") and ("delete", "att-1") in cinder.calls
    assert "sb-gone" not in agent._cleanup_failed


def test_os_brick_that_does_not_load_is_not_taken_for_a_missing_connector(tmp_path, monkeypatch):
    """Only a connector that cannot be built for the volume's protocol lets the attachment of a record without
    device_info go: os-brick failing to load says nothing about what this host connected, so the record stays."""
    cinder = FakeCinder()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=_SessionBrick())
    real_save = v._save

    def save(sid, records):
        if any(r.get("device_info") for r in records):
            raise _Killed("the agent died right after connect_volume returned")
        real_save(sid, records)

    monkeypatch.setattr(v, "_save", save)
    with pytest.raises(_Killed):
        v.attach("sb-1", VOL)
    after = vol_mod.Volumes("node1", tmp_path, cinder=cinder)
    monkeypatch.setattr(after, "brick", lambda: (_ for _ in ()).throw(ImportError("No module named 'os_brick'")))
    assert after.garbage_collect(set()) == 0
    assert ("delete", "att-1") not in cinder.calls and after.records("sb-1")


# -- fifth review (of ad6639a), 2026-11-13: an older weakness it named; the test failed on ad6639a -------------------

def test_records_are_on_disk_before_they_count_and_never_readable_by_others(tmp_path, monkeypatch):
    """A record written without fsync could come back empty after a power loss, and its attachment was never
    released; its .tmp file was written before its chmod to 0600 (connection_info may hold a CHAP secret)."""
    import os

    calls = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        calls.append("fsync")
        real_fsync(fd)

    def replace(src, dst):
        calls.append(("replace", oct(os.stat(src).st_mode & 0o777)))
        real_replace(src, dst)

    monkeypatch.setattr(vol_mod.os, "fsync", fsync)
    monkeypatch.setattr(vol_mod.os, "replace", replace)
    (tmp_path / "volumes").mkdir()
    leftover = tmp_path / "volumes" / "sb-1.tmp"            # from a write a crash cut short
    leftover.write_text("{}")
    leftover.chmod(0o644)
    vol_mod.Volumes("node1", tmp_path, cinder=FakeCinder(), brick=FakeBrick()).attach("sb-1", VOL)
    assert calls[:3] == ["fsync", ("replace", "0o600"), "fsync"], calls     # the file, the rename, the directory
    assert oct((tmp_path / "volumes" / "sb-1.json").stat().st_mode & 0o777) == "0o600"

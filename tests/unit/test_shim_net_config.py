"""The owner process sets the guest's MTU to the sandbox network's MTU at warm fill (not fatal if it fails)."""

import pathlib
import uuid

from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim.core import Shim

from tests.unit.fakes import FakeEngine


def _snapshot(engine):
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", network=True)
    return engine.build_snapshot(tpl, root / "snap")


def _shim(engine, mtu):
    sid = str(uuid.uuid4())
    return Shim(sid, pathlib.Path(CONF.state_path) / sid[:8], _snapshot(engine), engine, guest_mtu=mtu)


def test_guest_mtu_written_at_warm_fill():
    engine = FakeEngine()
    shim = _shim(engine, 1442)
    st = shim.start(warm=True)
    assert st["state"] == "warm"
    guest = engine.guests[shim.sandbox_id]
    assert guest.files["/sys/class/net/eth0/mtu"] == b"1442"
    ev = [e for e in shim.events() if e["kind"] == "vm.net_config"]
    assert ev and ev[0]["data"]["mtu"] == 1442 and ev[0]["data"]["ok"] is True
    shim.destroy()


def test_guest_mtu_failure_is_logged_not_fatal(monkeypatch):
    engine = FakeEngine()
    shim = _shim(engine, 1442)
    real_restore = engine.restore

    def restore(snapshot, spec, resume=True):
        h = real_restore(snapshot, spec, resume)
        g = engine.guests[spec.sandbox_id]
        orig = g.handle

        def handle(req):
            if req["op"] == "write_file" and req["path"].startswith("/sys/class/net/"):
                return {"id": req["id"], "type": "error", "ok": False, "error": "No such device (os error 19)"}
            return orig(req)

        g.handle = handle
        return h

    monkeypatch.setattr(engine, "restore", restore)
    assert shim.start(warm=True)["state"] == "warm"
    ev = [e for e in shim.events() if e["kind"] == "vm.net_config"]
    assert ev[0]["data"]["ok"] is False and "No such device" in ev[0]["data"]["error"]
    shim.destroy()


def test_no_mtu_no_write():
    engine = FakeEngine()
    shim = _shim(engine, None)
    shim.start(warm=True)
    assert not any(p.startswith("/sys/") for p in engine.guests[shim.sandbox_id].files)
    assert not [e for e in shim.events() if e["kind"] == "vm.net_config"]
    shim.destroy()

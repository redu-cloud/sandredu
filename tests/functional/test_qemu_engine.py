"""The QEMU engine for real, under TCG (software emulation), on this host: no root, no network, no KVM used (accel
tcg even where /dev/kvm exists). Skipped unless QEMU, /dev/vhost-vsock and a built template are here.

Build the template with: scripts/build-template.sh (it needs the guest agent: see CONTRIBUTING.md)
"""

import os
import pathlib
import uuid

import pytest

from sandredu.engines import base
from sandredu.engines import qemu as qemu_engine
from sandredu.engines.qemu import QemuEngine
from sandredu.shim.core import Denied, Shim

ROOT = pathlib.Path(__file__).resolve().parents[2]
TPL = ROOT / ".cache/templates/ubuntu-24.04-node"

pytestmark = [pytest.mark.qemu, pytest.mark.skipif(
    not (qemu_engine.available() and os.access("/dev/vhost-vsock", os.R_OK | os.W_OK)
         and (TPL / "template.json").exists()),
    reason="needs qemu-system-x86_64, a usable /dev/vhost-vsock and the template in .cache/templates")]


def _template() -> base.TemplateArtifacts:
    import json

    t = json.loads((TPL / "template.json").read_text())
    return base.TemplateArtifacts(name="qemu-test", kernel=TPL / t["kernel"], rootfs=TPL / t["rootfs"],
                                  scratch=TPL / t["scratch"], boot_args=t["boot_args"], vcpus=1, memory_mb=512,
                                  network=False)


def test_build_restore_claim_exec_files_pause_resize_under_tcg(short_tmp):
    eng = QemuEngine(accel="tcg", boot_timeout=120)
    assert eng.accel() == "tcg" and eng.host_fingerprint().endswith("-tcg")
    wd = short_tmp("sr-qemu-")
    warmed = []
    snap = eng.build_snapshot(_template(), wd / "snap",
                              warmup=lambda g: warmed.append(g.exec(["node", "-v"])["exit_code"]))
    assert warmed == [0] and snap.meta["boot"] is True and snap.meta["accel"] == "tcg"
    assert not (wd / "snap" / "boot").exists()                    # the validation boot's files are gone
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, base.load_snapshot(wd / "snap"), eng,
                rules=[{"id": "no-reboot", "kind": "exec.request", "match": {"cmdline": "^reboot"},
                        "action": "deny"}])
    try:
        st = shim.start(warm=True)
        assert st["state"] == "warm"
        assert str(shim.handle.guest_socket).startswith("vsock:")   # vhost-vsock under TCG
        shim.claim({"project_id": "p", "user_id": "u"})
        r = shim.exec(["sh", "-c", "cat /proc/1/comm; uname -r"])
        assert r["exit_code"] == 0 and b"sandredu-guest" in r["stdout"], r
        shim.write_file("/root/x/y.txt", b"data")
        assert shim.read_file("/root/x/y.txt") == b"data"
        with pytest.raises(Denied):
            shim.exec(["reboot"])
        shim.pause()
        assert shim.handle.state == "paused"
        shim.resume()
        assert shim.read_file("/root/x/y.txt") == b"data"
        before = eng.disk_bytes(shim.handle, "scratch")
        eng.resize_disk(shim.handle, "scratch", before + 256 * 1024 * 1024)
        assert eng.disk_bytes(shim.handle, "scratch") == before + 256 * 1024 * 1024
        r = shim.exec(["sh", "-c", "cat /sys/block/vdb/size"])
        assert int(r["stdout"]) * 512 == before + 256 * 1024 * 1024, r      # the guest sees the new size
    finally:
        shim.destroy()
    assert not (wd / sid).exists()


@pytest.mark.skipif(not os.access("/dev/kvm", os.R_OK | os.W_OK), reason="needs a usable /dev/kvm")
def test_accel_kvm_where_there_is_kvm(short_tmp):
    # the same engine with KVM ([qemu] accel = kvm, or auto where /dev/kvm opens): the guest sees the host's CPU
    eng = QemuEngine(accel="kvm", boot_timeout=60)
    assert eng.host_fingerprint().endswith("-kvm")
    wd = short_tmp("sr-qemuk-")
    snap = eng.build_snapshot(_template(), wd / "snap")
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, base.load_snapshot(wd / "snap"), eng)
    try:
        shim.start(warm=True)
        shim.claim({"project_id": "p", "user_id": "u"})
        r = shim.exec(["sh", "-c", "grep -m1 'model name' /proc/cpuinfo"])
        assert r["exit_code"] == 0 and b"QEMU TCG" not in r["stdout"], r
    finally:
        shim.destroy()


def test_two_vms_get_different_vsock_ids(short_tmp):
    eng = QemuEngine(accel="tcg", boot_timeout=120)
    wd = short_tmp("sr-qemu2-")
    snap = eng.build_snapshot(_template(), wd / "snap")
    handles = []
    try:
        for _ in range(2):
            sid = str(uuid.uuid4())
            handles.append(eng.restore(snap, base.VMSpec(sandbox_id=sid, workdir=wd / sid)))
        assert handles[0].meta["cid"] != handles[1].meta["cid"]
    finally:
        for h in handles:
            eng.destroy(h)


def test_background_commands_on_a_real_guest(short_tmp):
    # exec with wait false (P17) against the real guest agent: output streamed in parts, the exit code and stderr
    # without the wrapper's pid line, and a kill that takes the command's own background children with it
    import base64
    import time

    eng = QemuEngine(accel="tcg", boot_timeout=120)
    wd = short_tmp("sr-qemub-")
    eng.build_snapshot(_template(), wd / "snap")
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, base.load_snapshot(wd / "snap"), eng)
    try:
        shim.start(warm=True)
        shim.claim({"project_id": "p", "user_id": "u"})
        x = shim.exec_start(["sh", "-c", "for i in 1 2 3; do echo $i; sleep 0.3; done; echo err >&2; exit 3"])
        got = {"stdout": b"", "stderr": b""}
        parts = 0
        for _ in range(60):
            r = shim.exec_get(x["id"], stdout_offset=len(got["stdout"]), stderr_offset=len(got["stderr"]),
                              wait_ms=5000)
            for kind in got:
                data = base64.b64decode(r[f"{kind}_b64"])
                parts += bool(data)
                got[kind] += data
            if r["status"] != "running" and not r["stdout_more"] and not r["stderr_more"]:
                break
        assert got == {"stdout": b"1\n2\n3\n", "stderr": b"err\n"} and r["exit_code"] == 3 and r["pid"], r
        assert parts >= 2                                     # it came in parts, as it was written
        k = shim.exec_start(["sh", "-c", "sleep 300 & sleep 300"])
        t0 = time.monotonic()
        shim.exec_kill(k["id"])
        while shim.exec_get(k["id"])["status"] == "running" and time.monotonic() - t0 < 30:
            time.sleep(0.1)
        r = shim.exec_get(k["id"])
        assert r["status"] == "exited" and r["signal"] == 9, r
        left = shim.exec(["sh", "-c", "pgrep -c -x sleep || true"])
        assert left["stdout"].strip() == b"0", left                # the group's other sleep went too
    finally:
        shim.destroy()

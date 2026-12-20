"""Real Firecracker on this host (no root, no network). Skipped unless the binary and a built template exist.

Build them with: scripts/build-template.sh and tools/fc_host_bench.py --iterations 1
"""

import pathlib
import uuid

import pytest

from sandredu.engines import base
from sandredu.engines.firecracker import FirecrackerEngine
from sandredu.guest_client import GuestError
from sandredu.shim.core import Denied, PastEnd, Shim

ROOT = pathlib.Path(__file__).resolve().parents[2]
FC = ROOT / ".cache/bin/firecracker"
SNAP = ROOT / ".cache/snapshots/ubuntu-24.04-node-1c512m-nonet"

pytestmark = [pytest.mark.kvm, pytest.mark.skipif(
    not (FC.exists() and (SNAP / "snapshot.json").exists() and pathlib.Path("/dev/kvm").exists()),
    reason="needs /dev/kvm, .cache/bin/firecracker and a built snapshot")]


def test_restore_claim_exec_files_fork(tmp_path, short_tmp):
    eng = FirecrackerEngine(firecracker_bin=str(FC))
    snap = base.load_snapshot(SNAP)
    wd = short_tmp("sr-fc-")
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, snap, eng, rules=[{"id": "no-reboot", "kind": "exec.request",
                                                   "match": {"cmdline": "^reboot"}, "action": "deny"}])
    try:
        st = shim.start(warm=True)
        assert st["state"] == "warm"
        shim.claim({"project_id": "p", "user_id": "u"})
        r = shim.exec(["node", "-e", "console.log(require('crypto').randomUUID())"])
        assert r["exit_code"] == 0 and len(r["stdout"].strip()) == 36
        r = shim.exec(["sh", "-c", "echo $HOSTNAME; cat /proc/1/comm; uname -r"])
        assert r["exit_code"] == 0 and b"sandredu-guest" in r["stdout"], r
        shim.write_file("/root/x/y.txt", b"data")
        assert shim.read_file("/root/x/y.txt") == b"data"
        with pytest.raises(Denied):
            shim.exec(["reboot"])
        # pause/resume keeps state
        shim.pause()
        shim.resume()
        assert shim.read_file("/root/x/y.txt") == b"data"
        # fork: snapshot the running sandbox and restore a copy that sees the same file (Shim.fork became
        # take_snapshot in d3b45e6, which writes the snapshot's snapshot.json; this test skipped without a built
        # snapshot, so it kept calling fork until 19 Dec 2026)
        fork_dir = wd / "fork"
        shim.take_snapshot(str(fork_dir))
        child_id = str(uuid.uuid4())
        child = Shim(child_id, wd / child_id, base.load_snapshot(fork_dir), eng)
        child.start(warm=False)
        child.state = "running"
        assert child.read_file("/root/x/y.txt") == b"data"
        child.destroy()
    finally:
        shim.destroy()


def test_guest_process_events_reach_the_log(short_tmp):
    import time as _t
    eng = FirecrackerEngine(firecracker_bin=str(FC))
    snap = base.load_snapshot(SNAP)
    wd = short_tmp("sr-fc-")
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, snap, eng, rules=[{"id": "audit-curl", "source": "guest", "kind": "proc.exec",
                                                   "match": {"cmdline": "^curl"}, "action": "log"}])
    try:
        shim.start(warm=False)
        shim.state = "running"
        shim.exec(["sh", "-c", "ls / > /dev/null; true"])
        for _ in range(100):
            ev = [e for e in shim.events() if e["source"] == "guest"]
            if any(e["kind"] == "proc.exec" and e["data"].get("argv", [""])[0] == "ls" for e in ev):
                break
            _t.sleep(0.02)
        execs = [e["data"]["argv"][0] for e in ev if e["kind"] == "proc.exec" and e["data"].get("argv")]
        assert "sh" in execs and "ls" in execs, execs
        assert all(e["trust"] == "guest" for e in ev)
        assert any(e["kind"] == "proc.exit" for e in ev)
    finally:
        shim.destroy()


def test_idle_pause_and_auto_resume(short_tmp):
    import time as _t
    eng = FirecrackerEngine(firecracker_bin=str(FC))
    snap = base.load_snapshot(SNAP)
    wd = short_tmp("sr-fc-")
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, snap, eng, idle_pause_s=2)
    try:
        shim.start(warm=True)
        shim.claim({"project_id": "p"})
        for _ in range(60):
            if shim.state == "paused":
                break
            _t.sleep(0.1)
        assert shim.state == "paused", "idle sandbox was not paused"
        r = shim.exec(["echo", "awake"])          # auto-resume on the next API call
        assert r["exit_code"] == 0 and r["stdout"] == b"awake\n" and shim.state == "running"
        kinds = [(e["kind"], e["data"].get("reason")) for e in shim.events()]
        assert ("vm.paused", "idle") in kinds and any(k == "vm.resumed" and str(r).startswith("auto") for k, r in kinds)
    finally:
        shim.destroy()


CH = ROOT / ".cache/bin/cloud-hypervisor"
CH_SNAP = ROOT / ".cache/snapshots/ubuntu-24.04-node-1c512m-nonet-ch"


@pytest.mark.skipif(not (CH.exists() and (CH_SNAP / "snapshot.json").exists()),
                    reason="needs .cache/bin/cloud-hypervisor and a CH snapshot (fc_host_bench.py --engine cloud-hypervisor)")
def test_cloud_hypervisor_through_the_same_owner_process(short_tmp):
    from sandredu.engines.cloud_hypervisor import CloudHypervisorEngine
    eng = CloudHypervisorEngine(ch_bin=str(CH))
    snap = base.load_snapshot(CH_SNAP)
    wd = short_tmp("sr-ch-")
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, snap, eng)
    try:
        assert shim.start(warm=True)["state"] == "warm"
        shim.claim({"project_id": "p"})
        r = shim.exec(["node", "-v"])
        assert r["exit_code"] == 0 and r["stdout"].startswith(b"v26")
        shim.write_file("/root/ch.txt", b"ch")
        assert shim.read_file("/root/ch.txt") == b"ch"
        assert any(e["source"] == "guest" and e["kind"] == "proc.exec" for e in shim.events())
    finally:
        shim.destroy()


@pytest.mark.skipif(not (CH.exists() and (CH_SNAP / "snapshot.json").exists()),
                    reason="needs .cache/bin/cloud-hypervisor and a CH snapshot (fc_host_bench.py --engine cloud-hypervisor)")
def test_cloud_hypervisor_landlock_confines_the_vmm(short_tmp):
    """With landlock on, the restored VMM can no longer open a file outside its sandbox directory (a disk hot-add
    is refused), while the sandbox itself works; without landlock the same hot-add is accepted."""
    import subprocess

    from sandredu.engines.cloud_hypervisor import CloudHypervisorEngine
    from sandredu.engines.uds_http import APIError, UnixHTTPClient

    outside = short_tmp("sr-out-") / "extra.img"
    subprocess.run(["truncate", "-s", "16M", str(outside)], check=True)
    results = {}
    for landlock in (True, False):
        eng = CloudHypervisorEngine(ch_bin=str(CH), landlock=landlock)
        snap = base.load_snapshot(CH_SNAP)
        wd = short_tmp("sr-ll-")
        sid = str(uuid.uuid4())
        shim = Shim(sid, wd / sid, snap, eng)
        try:
            shim.start(warm=False)
            shim.claim({"project_id": "p"})
            assert shim.exec(["node", "-v"])["exit_code"] == 0
            shim.write_file("/root/ll.txt", b"ok")             # the scratch disk inside its directory works
            assert shim.read_file("/root/ll.txt") == b"ok"
            api = UnixHTTPClient(str(shim.handle.api_socket), timeout=10)
            try:
                api.put("/api/v1/vm.add-disk", {"path": str(outside), "image_type": "Raw", "id": "extra"})
                results[landlock] = "added"
            except APIError as e:
                results[landlock] = f"refused: {e}"
        finally:
            shim.destroy()
    print("landlock results:", results)
    assert results[False] == "added", results
    assert results[True].startswith("refused"), results


def test_an_owner_process_from_the_vmm_standby_pool_runs_a_vm(short_tmp):
    # sandredu-vmm --standby (issue #16): the owner process was started ahead of need and got the sandbox's config on
    # its stdin; the agent's side is the same as for any owner process
    import threading
    import time

    from sandredu.agent.shims import ShimSupervisor
    from sandredu.conf import CONF
    from sandredu.vmm.server import Registry, VMMServer

    work = short_tmp("sr-vs-")
    reg = Registry(str(work), standby=1)
    srv = VMMServer(str(work / "vmm.sock"), reg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for opt, value in (("shim_mode", "process"), ("shim_launcher", "vmm"), ("vmm_socket", str(work / "vmm.sock"))):
        CONF.set_override(opt, value, group="agent")
    sid = str(uuid.uuid4())
    sup = None
    try:
        deadline = time.monotonic() + 30
        while reg.standby_count() < 1:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        time.sleep(2.0)            # alive is not ready: it imports sandredu first (about 50 ms here, more when loaded)
        waiting = reg._standby[0].pid
        sup = ShimSupervisor(work, {"firecracker": FirecrackerEngine(firecracker_bin=str(FC))},
                             {"firecracker": {"firecracker_bin": str(FC)}})
        st = sup.start(sid, "firecracker", base.load_snapshot(SNAP), warm=True)
        assert st["state"] == "warm" and reg.procs[sid].pid == waiting
        assert st["timings"]["socket_ready_ms"] < 50, st["timings"]          # no interpreter start, no imports
        assert sup.client(sid).call("status")["state"] == "warm"
    finally:
        if sup is not None:
            sup.destroy(sid, reason="test")
        srv.shutdown()
        srv.server_close()
        for p in [*reg.procs.values(), *reg._standby]:
            if p.poll() is None:
                p.kill()
        for opt in ("shim_mode", "shim_launcher", "vmm_socket"):
            CONF.clear_override(opt, group="agent")


def test_a_file_in_parts_in_a_real_guest(short_tmp):
    """Decision D27 in a real guest agent (protocol 2): parts written in place at their offsets, an offset past the end
    refused with the file's size, no file made by a part, a rule on file.write holding for parts, and a file of three
    full parts (a frame each near the 16 MiB limit) whose sha256 in the guest is the host's."""
    import hashlib
    import os

    eng = FirecrackerEngine(firecracker_bin=str(FC))
    snap = base.load_snapshot(SNAP)
    wd = short_tmp("sr-fp-")
    sid = str(uuid.uuid4())
    shim = Shim(sid, wd / sid, snap, eng, rules=[{"id": "no-etc", "kind": "file.write", "match": {"path": "^/etc/"},
                                                   "action": "deny"}])
    try:
        shim.start(warm=True)
        shim.claim({"project_id": "p", "user_id": "u"})
        shim.write_file("/root/f", b"0123456789")
        r = shim.write_file_part("/root/f", b"abc", 10)
        assert (r["bytes"], r["offset"], r["size"]) == (3, 10, 13), r
        shim.write_file_part("/root/f", b"XY", 2)
        assert shim.read_file("/root/f") == b"01XY456789abc"
        with pytest.raises(PastEnd) as e:
            shim.write_file_part("/root/f", b"Z", 14)
        assert e.value.size == 13 and shim.read_file("/root/f") == b"01XY456789abc"
        with pytest.raises(GuestError):
            shim.write_file_part("/root/none", b"x", 0)
        assert shim.exec(["test", "-e", "/root/none"])["exit_code"] == 1
        with pytest.raises(Denied):
            shim.write_file_part("/etc/hostname", b"x", 0)
        part = 12 * 1024 * 1024 - 64 * 1024                      # the API's MAX_FILE_BYTES
        data = os.urandom(3 * part)
        shim.write_file("/root/big", data[:part])
        shim.write_file_part("/root/big", data[part:2 * part], part)
        r = shim.write_file_part("/root/big", data[2 * part:], 2 * part)
        assert r["size"] == len(data)
        out = shim.exec(["sha256sum", "/root/big"])["stdout"].split()[0].decode()
        assert out == hashlib.sha256(data).hexdigest()
    finally:
        shim.destroy()

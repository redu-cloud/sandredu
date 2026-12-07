import os
import threading
import time

from sandredu.vmm.server import Registry, VMMClient, VMMServer


def test_vmm_spawn_list_kill(monkeypatch, short_tmp):
    d = str(short_tmp("sr-vmm-"))
    sock = os.path.join(d, "vmm.sock")
    reg = Registry(d)
    # stand-in for the owner process: a sleeping python, so the test needs no VM
    import subprocess, sys
    real_popen = subprocess.Popen

    def fake_popen(cmd, **kw):
        return real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    srv = VMMServer(sock, reg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = VMMClient(sock)
    assert c.call("ping")["shims"] == 0
    pid = c.call("spawn", sandbox_id="s1", config="/dev/null")["pid"]
    assert pid > 0 and c.call("spawn", sandbox_id="s1", config="/dev/null")["pid"] == pid   # idempotent
    assert [x["alive"] for x in c.call("list")["shims"]] == [True]
    assert c.call("kill", sandbox_id="s1", signal=9)["killed"]
    for _ in range(50):
        shims = c.call("list")["shims"]
        if not shims or not shims[0]["alive"]:
            break
        time.sleep(0.05)
    assert not shims or not shims[0]["alive"]
    srv.shutdown()


def test_supervisor_prunes_old_files(tmp_path):
    import os
    import time

    from sandredu.agent.shims import ShimSupervisor

    tmp_path = tmp_path / "sandboxes"   # tmp_path itself holds the test database
    tmp_path.mkdir()
    sup = ShimSupervisor.__new__(ShimSupervisor)
    sup.dir = tmp_path
    old = time.time() - 10 * 3600
    (tmp_path / "live-1").mkdir()
    files = {"a.events.jsonl": old, "b.events.jsonl": time.time(), "gone-1.shim.json": old, "gone-1.shim.log": old,
             "live-1.shim.json": old, "fresh-1.shim.json": time.time()}
    for name, mtime in files.items():
        (tmp_path / name).write_text("x")
        os.utime(tmp_path / name, (mtime, mtime))
    removed = sup.prune(events_retention_s=3600)
    assert removed == {"events": 1, "leftovers": 2}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b.events.jsonl", "fresh-1.shim.json", "live-1",
                                                          "live-1.shim.json"]


def test_vmm_exits_on_sigterm(tmp_path):
    # the SIGTERM handler runs on the serve_forever() thread: calling shutdown() there directly deadlocked, and
    # systemd/podman had to SIGKILL the vmm after their stop timeout
    import signal
    import subprocess
    import sys

    sock = tmp_path / "vmm.sock"
    code = ("import sys; import sandredu.cmd.vmm as v; v.prepare_cgroups = lambda *a, **k: 'skipped (test)'; "
            f"sys.exit(v.main(['--socket', {str(sock)!r}, '--log-dir', {str(tmp_path / 'logs')!r}]))")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            if sock.exists():
                break
            time.sleep(0.05)
        assert sock.exists(), p.stderr.read() if p.poll() is not None else "socket not created"
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=10) == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


def test_kill_leftovers_kills_only_that_sandboxes_vmm():
    # an owner process starts its VMM in its own session, so the VMM outlived a dead owner process (issue #3)
    import subprocess
    import sys

    from sandredu.vmm.server import kill_leftovers

    sid, other = "a1b2c3d4-0000-4000-8000-000000000001", "a1b2c3d4-0000-4000-8000-000000000002"
    code = "import time; time.sleep(30)"
    mine = subprocess.Popen(["bash", "-c", f'exec -a firecracker {sys.executable} -c "{code}" --id {sid}'])
    theirs = subprocess.Popen(["bash", "-c", f'exec -a firecracker {sys.executable} -c "{code}" --id {other}'])
    not_a_vmm = subprocess.Popen(["bash", "-c", f'exec -a sleeper {sys.executable} -c "{code}" {sid}'])
    try:
        for _ in range(100):                      # until exec -a has renamed them
            if all(open(f"/proc/{p.pid}/cmdline", "rb").read().split(b"\0")[0] in (b"firecracker", b"sleeper")
                   for p in (mine, theirs, not_a_vmm)):
                break
            time.sleep(0.02)
        assert kill_leftovers(sid) == [mine.pid]
        assert mine.wait(timeout=5) == -9
        assert theirs.poll() is None and not_a_vmm.poll() is None
    finally:
        for p in (mine, theirs, not_a_vmm):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_owner_process_liveness_needs_a_refusal_twice(short_tmp, monkeypatch):
    # one connect that failed under load made the agent destroy a running sandbox during an exec (RUNLOG 08:11)
    import socket

    from sandredu.agent.shims import ShimSupervisor
    from sandredu.common import uds

    d = short_tmp("sr-live-")
    sup = ShimSupervisor(d, engines={}, engine_options={})
    for sid in ("stale", "listening", "busy"):
        (d / sid).mkdir()
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(d / "stale" / "shim.sock"))
    stale.close()                                    # the socket file stays, nobody listens: refused
    listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listening.bind(str(d / "listening" / "shim.sock"))
    listening.listen(8)
    (d / "busy" / "shim.sock").write_text("")        # a socket whose connect only times out
    real_connect = uds.connect

    def connect(s, path):
        if path.endswith("busy/shim.sock"):
            raise TimeoutError("timed out")
        return real_connect(s, path)

    monkeypatch.setattr(uds, "connect", connect)
    try:
        assert sorted(sup.live(check=True)) == ["busy", "listening"]
        assert sup.dead() == []                       # first refusal: only a suspect
        assert sup.dead() == ["stale"]                # second one in a row: dead
    finally:
        listening.close()

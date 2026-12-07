"""Owner processes started ahead of need (sandredu-vmm --standby, issue #16): the vmm hands a waiting one a sandbox's
config and log instead of starting Python, and starts another."""

import json
import os
import subprocess
import sys
import time

from sandredu.vmm.server import Registry

# stands in for `python -m sandredu.cmd.shim`: in standby it writes the line it got next to its log; with --config
# it writes the config path to its log, so the test can tell how it was started
STAND_IN = """
import json, os, sys, time
args = sys.argv[1:]
if args == ["--standby"]:
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    work = json.loads(line)
    with open(work["log"], "a") as f:
        f.write(json.dumps({"how": "standby", **work}) + "\\n")
else:
    log = os.environ["STAND_IN_LOG"]
    with open(log, "a") as f:
        f.write(json.dumps({"how": "direct", "config": args[1]}) + "\\n")
time.sleep(30)
"""


def _wait(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _registry(monkeypatch, d, standby):
    monkeypatch.setattr(Registry, "command", staticmethod(lambda *args: [sys.executable, "-c", STAND_IN, *args]))
    return Registry(str(d), standby=standby)


def test_a_spawn_goes_to_a_waiting_owner_process_and_another_is_started(monkeypatch, short_tmp):
    d = short_tmp("sr-sb-")
    reg = _registry(monkeypatch, d, standby=1)
    try:
        _wait(lambda: reg.standby_count() == 1)
        waiting = reg._standby[0].pid
        pid = reg.spawn("sb-1", "/state/sandboxes/sb-1.shim.json")
        assert pid == waiting
        log = d / "sb-1.shim.log"
        _wait(log.exists)
        _wait(lambda: log.read_text().strip() != "")
        got = json.loads(log.read_text().splitlines()[0])
        assert got == {"how": "standby", "config": "/state/sandboxes/sb-1.shim.json", "log": str(log)}
        _wait(lambda: reg.standby_count() == 1 and reg._standby[0].pid != waiting)   # refilled
        assert reg.spawn("sb-1", "/again") == pid                                    # idempotent per sandbox
    finally:
        for p in [*reg.procs.values(), *reg._standby]:
            p.kill()


def test_without_standby_a_spawn_starts_python(monkeypatch, short_tmp):
    d = short_tmp("sr-sb-")
    monkeypatch.setenv("STAND_IN_LOG", str(d / "direct.log"))
    reg = _registry(monkeypatch, d, standby=0)
    try:
        reg.spawn("sb-2", "/cfg-2.json")
        _wait(lambda: (d / "direct.log").exists() and (d / "direct.log").read_text().strip() != "")
        assert json.loads((d / "direct.log").read_text()) == {"how": "direct", "config": "/cfg-2.json"}
        assert reg.standby_count() == 0
    finally:
        for p in reg.procs.values():
            p.kill()


def test_the_owner_process_standby_protocol(short_tmp):
    # the real `python -m sandredu.cmd.shim --standby`: it takes its config and log from one line on stdin, and its
    # output goes to that log (here the error of a snapshot that does not exist)
    d = short_tmp("sr-sb-")
    log = d / "sb-3.shim.log"
    cfg = d / "sb-3.shim.json"
    cfg.write_text(json.dumps({"sandbox_id": "sb-3", "workdir": str(d / "sb-3"), "snapshot_dir": str(d / "nothing"),
                               "engine": "firecracker", "control_socket": str(d / "s.sock")}))
    env = {**os.environ, "PYTHONPATH": os.getcwd()}
    p = subprocess.Popen([sys.executable, "-m", "sandredu.cmd.shim", "--standby"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    out, err = p.communicate((json.dumps({"config": str(cfg), "log": str(log)}) + "\n").encode(), timeout=60)
    assert p.returncode != 0 and out == b"" and err == b"", (out, err[-500:])
    assert "nothing" in log.read_text() and "Error" in log.read_text(), log.read_text()[-1500:]


def test_an_owner_process_in_standby_ends_when_the_vmm_goes(short_tmp):
    env = {**os.environ, "PYTHONPATH": os.getcwd()}
    p = subprocess.Popen([sys.executable, "-m", "sandredu.cmd.shim", "--standby"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    out, err = p.communicate(b"", timeout=60)          # stdin closes without a line
    assert p.returncode == 0, err[-1000:]


def test_the_agent_sets_how_many_wait_and_extra_ones_end(monkeypatch, short_tmp):
    d = short_tmp("sr-sb-")
    reg = _registry(monkeypatch, d, standby=0)
    try:
        assert reg.set_standby(3) == 3
        _wait(lambda: reg.standby_count() == 3)
        before = list(reg._standby)
        assert reg.set_standby(1) == 1
        _wait(lambda: reg.standby_count() == 1)
        ended = [p for p in before if p not in reg._standby]
        for p in ended:
            p.wait(10)                                  # their stdin closed: they exit without a sandbox
        assert len(ended) == 2 and all(p.returncode == 0 for p in ended)
    finally:
        for p in [*reg.procs.values(), *reg._standby]:
            p.kill()


def test_a_waiting_owner_process_survives_usr1_and_usr2(short_tmp):
    # their handlers were installed only after the hand-over: a USR2 to every owner process ended the waiting ones
    import signal

    env = {**os.environ, "PYTHONPATH": os.getcwd()}
    p = subprocess.Popen([sys.executable, "-m", "sandredu.cmd.shim", "--standby"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    time.sleep(3.0)                                     # imported and waiting
    p.send_signal(signal.SIGUSR2)
    p.send_signal(signal.SIGUSR1)
    time.sleep(1.0)
    assert p.poll() is None, p.stderr.read()[-1000:]
    out, err = p.communicate(b"", timeout=60)
    assert p.returncode == 0, err[-1000:]


def test_a_shrink_while_a_refill_starts_processes_leaves_no_more_than_the_size(monkeypatch, short_tmp):
    # the refill added what it had started after the shrink: two waited with a size of 0 until the next report
    import threading

    import sandredu.vmm.server as server

    d = short_tmp("sr-sb-")
    reg = _registry(monkeypatch, d, standby=0)
    reg.standby_size = 2
    gate, in_popen = threading.Event(), threading.Event()
    real_popen = server.subprocess.Popen

    def slow_popen(*a, **kw):
        in_popen.set()
        gate.wait(10)
        return real_popen(*a, **kw)

    monkeypatch.setattr(server.subprocess, "Popen", slow_popen)
    t = threading.Thread(target=reg.refill)
    t.start()
    try:
        assert in_popen.wait(5)
        reg.set_standby(0)
        gate.set()
        t.join(10)
        assert reg.standby_count() == 0 and not reg._standby
    finally:
        gate.set()
        for p in [*reg.procs.values(), *reg._standby]:
            p.kill()


def test_owner_processes_in_standby_that_are_let_go_are_reaped(monkeypatch, short_tmp):
    # they stayed zombies until the vmm next started a process
    d = short_tmp("sr-sb-")
    reg = _registry(monkeypatch, d, standby=0)
    try:
        reg.set_standby(2)
        _wait(lambda: reg.standby_count() == 2)
        before = list(reg._standby)
        reg.set_standby(0)
        _wait(lambda: all(p.returncode is not None for p in before))      # waited for by the vmm, not by us
    finally:
        for p in [*reg.procs.values(), *reg._standby]:
            p.kill()


def test_a_trim_keeps_a_live_owner_process_over_one_that_ended(monkeypatch, short_tmp):
    # it took the newest off first, so a live one went and an ended one stayed (none waited until the next report)
    d = short_tmp("sr-sb-")
    reg = _registry(monkeypatch, d, standby=0)
    ended = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE)
    ended.wait(10)
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.PIPE)
    try:
        with reg.lock:
            reg.standby_size = 1
            reg._standby = [ended, live]
            extra = reg._trim_locked()
        assert extra == [] and reg._standby == [live]
    finally:
        live.kill()
        live.wait(10)


def test_dismissed_owner_processes_end_also_when_no_reaper_can_start(monkeypatch, short_tmp):
    # a reaper that could not start kept the stdin of the rest open, and they waited until the vmm exited
    import threading

    d = short_tmp("sr-sb-")
    reg = _registry(monkeypatch, d, standby=0)
    procs = [subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
             for _ in range(2)]
    real_start = threading.Thread.start
    monkeypatch.setattr(threading.Thread, "start",
                        lambda self: (_ for _ in ()).throw(RuntimeError("no threads"))
                        if self.name == "standby-reap" else real_start(self))
    try:
        reg._dismiss(procs)
        for p in procs:
            assert p.wait(10) == 0                # stdin closed: they read EOF and exit
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()

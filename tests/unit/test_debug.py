"""kill -USR2 dumps every thread's stack (faulthandler), as OpenStack services answer the same signal; kill -USR1
writes a memory report that compares with the one before it."""

import os
import signal
import subprocess
import sys
import textwrap


def test_usr2_dumps_every_thread():
    code = textwrap.dedent("""
        import os, signal, threading, time
        from sandredu.common.debug import enable_thread_dumps
        assert enable_thread_dumps()
        ev = threading.Event()
        def parked_worker():
            ev.wait(10)
        threading.Thread(target=parked_worker, daemon=True).start()
        time.sleep(0.1)
        os.kill(os.getpid(), signal.SIGUSR2)
        time.sleep(0.1)
        print("alive", flush=True)
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "PYTHONPATH": os.getcwd()})
    assert r.returncode == 0 and "alive" in r.stdout, r.stderr[-2000:]
    assert "parked_worker" in r.stderr and "Current thread 0x" in r.stderr, r.stderr[-2000:]   # both threads


def test_the_services_install_it():
    import pathlib

    for name in ("agent", "conductor", "vmm", "shim"):
        text = pathlib.Path(f"sandredu/cmd/{name}.py").read_text()
        assert "enable_thread_dumps()" in text, name
        assert "enable_memory_reports(" in text, name
    assert signal.SIGUSR2


class _Grown:
    pass


def test_memory_report_shows_what_grew_since_the_last_one():
    from sandredu.common.debug import MemoryReporter

    r = MemoryReporter()
    first = r.report()
    assert first[0].startswith("rss "), first
    assert any(line.startswith("python objects tracked by gc") and "most common" in line for line in first), first
    keep = [_Grown() for _ in range(3000)]
    second = r.report()
    assert "after the last report" in second[0], second
    grown = [line for line in second if "_Grown (now 3000)" in line]
    assert grown and grown[0].split()[0] == "+3000", second
    assert len(keep) == 3000


def test_memory_report_names_the_allocating_line_under_tracemalloc():
    import tracemalloc

    from sandredu.common.debug import MemoryReporter

    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start(1)
    try:
        r = MemoryReporter()
        r.report()
        keep = [bytearray(1000) for _ in range(2000)]          # about 2 MB from this line
        lines = r.report()
    finally:
        if started:
            tracemalloc.stop()
    i = lines.index("allocation sites grown most since the last report:")
    assert "test_debug.py:" in lines[i + 1] and float(lines[i + 1].split()[0]) > 1900, lines[i:i + 4]
    assert len(keep) == 2000


def _run_in_child(body: str) -> subprocess.CompletedProcess:
    code = textwrap.dedent("""
        import os, signal, sys, threading, time
        from sandredu.common.debug import enable_memory_reports, stderr_sink
    """) + textwrap.dedent(body) + textwrap.dedent("""
        os.kill(os.getpid(), signal.SIGUSR1)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            t = [t for t in threading.enumerate() if t.name == "memory-report"]
            if t:
                t[0].join(20)
                break
            time.sleep(0.01)
        print("alive", flush=True)
    """)
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": os.getcwd()})


def test_usr1_writes_a_memory_report_and_the_process_lives_on():
    r = _run_in_child("assert enable_memory_reports(stderr_sink)\n")     # as the vmm and owner processes do
    assert r.returncode == 0 and "alive" in r.stdout, r.stderr[-2000:]
    assert "memory report: rss " in r.stderr and "memory report: python objects tracked by gc" in r.stderr, r.stderr


def test_a_failing_report_says_so_instead_of_raising():
    r = _run_in_child("""
        from sandredu.common import debug
        class Broken(debug.MemoryReporter):
            def report(self):
                raise RuntimeError("boom")
        assert enable_memory_reports(stderr_sink, Broken())
    """)
    assert r.returncode == 0 and "alive" in r.stdout, r.stderr[-2000:]
    assert "memory report: failed: RuntimeError: boom" in r.stderr, r.stderr


def test_malloc_arenas_capped_only_when_asked():
    # issue #17: the conductor's and agent's growth was memory freed but kept in per-thread arenas
    from sandredu.common.debug import M_ARENA_MAX, limit_malloc_arenas

    calls = []

    class Libc:
        def mallopt(self, param, value):
            calls.append((param, value))
            return 1
    assert limit_malloc_arenas(0, libc=Libc()) is False and calls == []
    assert limit_malloc_arenas(2, libc=Libc()) is True and calls == [(M_ARENA_MAX, 2)]

    class NoMallopt:
        pass
    assert limit_malloc_arenas(2, libc=NoMallopt()) is False


def test_malloc_arenas_with_this_c_library():
    # glibc accepts the call (the test VM's images and this host are glibc)
    from sandredu.common.debug import limit_malloc_arenas

    assert limit_malloc_arenas(64) is True

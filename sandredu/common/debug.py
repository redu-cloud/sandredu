"""Thread dumps and memory reports on a signal, for a service that seems stuck or keeps growing."""

from __future__ import annotations

import collections
import faulthandler
import gc
import os
import signal
import sys
import threading
import time
from collections.abc import Callable

# ctypes and tracemalloc are imported when a report runs: every owner process imports this module on its start, and
# the two add about 3 ms to it (measured with python -X importtime, 2026-11-07).

TOP_TYPES = 25           # object types listed per report
TOP_LINES = 20           # allocation sites listed per report (with tracemalloc)


def enable_thread_dumps() -> bool:
    """`kill -USR2 <pid>` writes the stack of every thread to the process's stderr (the journal under systemd, the
    container's log under Kolla), on the signal Nova's Guru Meditation report uses. Python's own faulthandler: no
    extra dependency. False where the platform has no such signal."""
    try:
        faulthandler.register(signal.SIGUSR2, all_threads=True, chain=False)
    except (AttributeError, ValueError, RuntimeError):
        return False
    return True


M_ARENA_MAX = -8          # glibc's malloc.h


def limit_malloc_arenas(count: int, libc=None) -> bool:
    """Cap glibc malloc's arenas at `count` ([DEFAULT] malloc_arena_max) with mallopt(M_ARENA_MAX), as the
    MALLOC_ARENA_MAX environment variable does at a process's start; call it before the service starts its threads.
    False when `count` is 0 or the C library has no mallopt (not glibc)."""
    if count <= 0:
        return False
    import ctypes

    try:
        lib = libc or ctypes.CDLL(None)
        ok = bool(lib.mallopt(M_ARENA_MAX, int(count)))
    except (OSError, AttributeError):
        return False
    if ok:
        from oslo_log import log as logging

        logging.getLogger(__name__).info("malloc arenas capped at %d", count)
    return ok


def _malloc_info() -> dict[str, int] | None:
    """glibc's mallinfo2(), summed over all arenas: bytes handed out, bytes free inside the arenas (RSS still counts
    them: fragmentation) and bytes in separate mmaps. None without glibc 2.33 or later."""
    import ctypes

    class Mallinfo2(ctypes.Structure):
        _fields_ = [(name, ctypes.c_size_t) for name in
                    ("arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks",
                     "keepcost")]

    try:
        fn = ctypes.CDLL(None).mallinfo2
    except (OSError, AttributeError):
        return None
    fn.restype = Mallinfo2
    m = fn()
    return {"in_use": m.uordblks, "free": m.fordblks, "mmapped": m.hblkhd}


def _proc_status() -> dict[str, int]:
    """VmRSS (KiB) and Threads from /proc/self/status; empty off Linux."""
    out: dict[str, int] = {}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("VmRSS", "Threads"):
                    out[key] = int(value.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return out


def _open_fds() -> int | None:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


def _type_name(t: type) -> str:
    return t.__qualname__ if t.__module__ == "builtins" else f"{t.__module__}.{t.__qualname__}"


class MemoryReporter:
    """One process's memory reports. Each report compares with the one before it, so two reports an hour apart show
    what grew in that hour: Python objects by type always, and the source lines that allocated the growth when
    tracemalloc runs (`PYTHONTRACEMALLOC=1` in the service's environment; it costs CPU and memory, so only while
    looking for a leak). RSS that grows while Python's objects and traced bytes stay flat points at the allocator
    (free bytes kept inside malloc's arenas), not at sandredu's code."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: collections.Counter[str] | None = None
        self._snapshot = None                   # tracemalloc.Snapshot of the last report, when tracing
        self._at: float | None = None

    def report(self) -> list[str]:
        with self._lock:
            return self._report()

    def _report(self) -> list[str]:
        import tracemalloc

        now = time.monotonic()
        st = _proc_status()
        since = f"; {now - self._at:.0f} s after the last report" if self._at is not None else ""
        rss = f"{st['VmRSS'] / 1024:.1f} MiB" if "VmRSS" in st else "unknown"
        lines = [f"rss {rss}, threads {st.get('Threads', threading.active_count())}, open fds {_open_fds()}{since}"]
        mi = _malloc_info()
        if mi is not None:
            lines.append(f"malloc: {mi['in_use'] / 2**20:.1f} MiB in use, {mi['free'] / 2**20:.1f} MiB free inside "
                         f"its arenas, {mi['mmapped'] / 2**20:.1f} MiB in separate mmaps")
        unreachable = gc.collect()                  # count live objects, not garbage the collector has not reached
        counts: collections.Counter[str] = collections.Counter()
        objects = gc.get_objects()
        for o in objects:
            counts[_type_name(type(o))] += 1
        del objects
        total = sum(counts.values())
        if self._counts is None:
            lines.append(f"python objects tracked by gc: {total} ({unreachable} unreachable collected first); "
                         "most common:")
            lines += [f"  {n:>9} {name}" for name, n in counts.most_common(TOP_TYPES)]
        else:
            delta = counts.copy()
            delta.subtract(self._counts)
            lines.append(f"python objects tracked by gc: {total} ({total - sum(self._counts.values()):+d}; "
                         f"{unreachable} unreachable collected first); grown most:")
            lines += [f"  {d:>+9} {name} (now {counts[name]})" for name, d in delta.most_common(TOP_TYPES) if d > 0]
        self._counts = counts
        if tracemalloc.is_tracing():
            snap = tracemalloc.take_snapshot().filter_traces([tracemalloc.Filter(False, tracemalloc.__file__)])
            current, peak = tracemalloc.get_traced_memory()
            lines.append(f"tracemalloc: {current / 2**20:.1f} MiB traced, peak {peak / 2**20:.1f} MiB")
            if self._snapshot is not None:
                grown = [s for s in snap.compare_to(self._snapshot, "lineno") if s.size_diff > 0][:TOP_LINES]
                lines.append("allocation sites grown most since the last report:")
                for s in grown:
                    frame = s.traceback[0]
                    lines.append(f"  {s.size_diff / 1024:>+10.1f} KiB {s.count_diff:>+7d} blocks "
                                 f"{frame.filename}:{frame.lineno}")
            self._snapshot = snap
        self._at = now
        return lines


REPORTER = MemoryReporter()


def stderr_sink(lines: list[str]) -> None:
    """For the processes without oslo.log (the vmm, owner processes): the report on stderr, which is their log."""
    sys.stderr.write("".join(f"memory report: {line}\n" for line in lines))
    sys.stderr.flush()


def _log_lines(lines: list[str]) -> None:
    from oslo_log import log as logging

    log = logging.getLogger(__name__)
    for line in lines:
        log.info("memory report: %s", line)


def enable_memory_reports(sink: Callable[[list[str]], None] | None = None,
                          reporter: MemoryReporter | None = None) -> bool:
    """`kill -USR1 <pid>` logs a memory report (MemoryReporter) at INFO, each line starting with "memory report:".
    The report runs on a thread of its own; while it counts objects it holds the interpreter for up to a second in a
    large process. False where the platform has no such signal or this is not the main thread."""
    out = sink or _log_lines
    rep = reporter or REPORTER

    def run() -> None:
        try:
            out(rep.report())
        except Exception as e:  # noqa: BLE001 - a diagnostic must not take the service down
            out([f"failed: {type(e).__name__}: {e}"])

    def handler(signum, frame) -> None:
        threading.Thread(target=run, name="memory-report", daemon=True).start()

    try:
        signal.signal(signal.SIGUSR1, handler)
    except (AttributeError, ValueError, OSError):
        return False
    return True

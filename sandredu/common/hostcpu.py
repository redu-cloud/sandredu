"""How busy a host's CPUs are, and on which host a new sandbox gets the CPU it asks for (docs/placement.md, "Where a
sandbox gets its CPU").

Where a sandbox books no CPU ([placement] book_vcpus = false), memory alone says nothing about how fast one will run: eight
sandboxes from one snapshot shared one host's CPUs while another host had nothing to do."""

from __future__ import annotations

import collections
import os
import time
from typing import Any, Callable, Optional

WINDOW_S = 60.0          # what a host says it uses is the average over this long
NEW_S = 90.0             # a sandbox this young counts with all its vCPUs: what it uses does not show yet
IDLE_SHARE = 0.25        # and one that uses nothing still counts with this part of them
FULL = 0.9               # sandboxes that use this part of what they can have there are held back, or nearly
CORE_EACH = 0.5          # of a host's threads: while no more are at work, each has a core of its own (two threads to a core)
LACKS = 0.25             # its sandboxes want this much more than they can have: each gets four fifths of what it asks for or less


def busy_seconds(stat: str = "/proc/stat") -> Optional[float]:
    """The CPU time everything on this host has used since its start, in seconds; None where it cannot be read."""
    try:
        with open(stat) as f:
            v = [int(x) for x in f.readline().split()[1:9]]        # user nice system idle iowait irq softirq steal
        return (v[0] + v[1] + v[2] + sum(v[5:8])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


class Meter:
    """What a host's report says of its CPUs, from the counters it read at its last reports."""

    def __init__(self, threads: Optional[int] = None, clock: Callable[[], float] = time.monotonic):
        self.threads = threads or os.cpu_count() or 1
        self._clock = clock
        self._seen: collections.deque[tuple[float, float, dict[str, int]]] = collections.deque()

    def read(self, busy_s: Optional[float], vms: Optional[dict[str, int]]) -> Optional[dict[str, Any]]:
        """`vms`: common/cgroups.py vms_cpu. None until two reads can be compared, and when either cannot be read:
        nobody then places by this host's CPU."""
        if busy_s is None or not vms:
            self._seen.clear()
            return None
        now = self._clock()
        if self._seen and (vms["usage_usec"] < self._seen[-1][2]["usage_usec"] or busy_s < self._seen[-1][1]):
            self._seen.clear()                                     # counters that began again: the vmm was restarted
        self._seen.append((now, busy_s, dict(vms)))
        while len(self._seen) > 2 and now - self._seen[1][0] >= WINDOW_S:
            self._seen.popleft()
        t0, busy0, vms0 = self._seen[0]
        if now - t0 < 1.0:
            return None
        mine = (vms["usage_usec"] - vms0["usage_usec"]) / 1e6 / (now - t0)
        waiting = None                                             # the kernel does not count it (psi=0)
        if "waiting_usec" in vms and "waiting_usec" in vms0:
            waiting = round(min(max((vms["waiting_usec"] - vms0["waiting_usec"]) / 1e6 / (now - t0), 0.0), 1.0), 3)
        return {"threads": self.threads, "busy": round(max((busy_s - busy0) / (now - t0), mine), 2),
                "sandboxes": round(mine, 2), "waiting": waiting}


def _cap(host: dict[str, Any], threads: float) -> float:
    """The CPUs all the host's sandboxes together may use ([agent] sandboxes_cpu_share), as in effect there."""
    try:
        quota, period = str((host.get("capacity") or {}).get("sandboxes_cpu_max") or "max 1").split()
        return threads if quota == "max" else int(quota) / int(period)
    except (ValueError, ZeroDivisionError):
        return threads


def after(host: dict[str, Any], load: Optional[tuple[int, int]], vcpus: int) -> Optional[tuple[float, float]]:
    """How it would be on this host with one more sandbox of `vcpus`: (by how much its sandboxes would want more CPU than
    they can have there, 0.0: each gets all it asks for; the part of the host's threads in use). `load`: the vCPUs of the
    sandboxes running there and of those among them started in the last NEW_S; None: only what the host says counts.
    The answer is None where the host does not say."""
    cpu = (host.get("capacity") or {}).get("cpu")
    try:
        threads, busy, mine = float(cpu["threads"]), float(cpu["busy"]), float(cpu["sandboxes"])
    except (TypeError, KeyError, ValueError):
        return None
    if threads <= 0:
        return None
    running, new = load if load is not None else (mine, 0)
    others = max(busy - mine, 0.0)
    can = max(min(_cap(host, threads), threads - others), 0.5)
    want = max(min(mine + new, running), running * IDLE_SHARE) + vcpus
    if want > can and mine >= FULL * can:
        # full: what its sandboxes use is what they get, not what they want, and says nothing of how many share it
        want = max(running, mine) + vcpus
    return max(want / can - 1.0, 0.0), (others + want) / threads


def rank(host: dict[str, Any], load: Optional[tuple[int, int]], vcpus: int, whole_copy: bool = False,
         ready: bool = False) -> Optional[tuple[float, bool, float, bool, float]]:
    """How good a host is for one more sandbox of `vcpus`: the smaller, the better, and alike to a hundredth. In this order:
    the CPU it would lack there; whether its whole disk is copied first; how far beyond a core for each thread at work the
    host then is; whether its template is not ready there; how busy the host then is. None where the host does not say."""
    got = after(host, load, vcpus)
    if got is None:
        return None
    over, busy = round(got[0], 2), round(got[1], 2)
    return over, whole_copy, max(busy, CORE_EACH), not ready, busy


def known(host: dict[str, Any]) -> bool:
    return after(host, None, 1) is not None

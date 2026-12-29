"""What an API or conductor process knows about each host's agent, from the hosts table: the data path URL it
advertises and when it last reported. Rows are cached per process for TTL_S, so a call to a sandbox costs no database
read; an answer that a host is down is always confirmed with a fresh read."""

from __future__ import annotations

import datetime
import random
import threading
import time
from typing import Any, Optional

from sandredu.common import exception, hostcpu, later
from sandredu.conf import CONF

TTL_S = 30.0
_ROWS: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}


def _age_s(host: dict[str, Any], now: Optional[datetime.datetime] = None) -> Optional[float]:
    """Seconds since the host's agent last reported (hosts.last_seen, naive UTC); None when it never did."""
    seen = host.get("last_seen")
    if seen is None:
        return None
    if isinstance(seen, str):
        seen = datetime.datetime.fromisoformat(seen)
    now = now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return (now - seen).total_seconds()


def host_is_up(host: dict[str, Any], now: Optional[datetime.datetime] = None) -> bool:
    """True while the host's agent reported within [conductor] host_down_after_s (hosts.last_seen, naive UTC)."""
    limit = CONF.conductor.host_down_after_s
    age = _age_s(host, now)
    if not limit or age is None:
        return True
    return age <= limit


def volume_slots(host: dict[str, Any], engine: str) -> int:
    """Cinder volumes a sandbox of `engine` can have on the host, as its agent last reported (docs/volumes.md)."""
    return int(((host.get("capacity") or {}).get("volume_slots") or {}).get(engine) or 0)


def has_template(host: dict[str, Any], template_id: str, vcpus: int, memory_mb: int) -> bool:
    """Whether the host, as its agent last reported, has the template ready to start from at this size: a snapshot of its
    booted guest (agent/templates.py, snapshot_key, whose names these are)."""
    return any(name.startswith(f"{template_id[:8]}-{vcpus}c{memory_mb}m-") for name in host.get("snapshots") or {})


def get(ctx: Any, name: str, max_age_s: float = TTL_S) -> Optional[dict[str, Any]]:
    """The host's row as this process last read it, at most `max_age_s` old; None for a host with no row."""
    hit = _ROWS.get(name)
    now = time.monotonic()
    if hit is not None and now - hit[0] < max_age_s:
        return hit[1]
    from sandredu.db import api as db

    try:
        row: Optional[dict[str, Any]] = db.host_get(ctx, name)
    except exception.NotFound:
        row = None
    _ROWS[name] = (now, row)
    return row


_UP: list = [0.0, None]       # (when read, names of the hosts that counted as up)
_ATTACH: list = [0.0, None]   # (when read, those of them whose agents report network_attach)
_PREPLUG: list = [0.0, None]  # (when read, those of them whose agents report warm_on_networks)


_CPU: dict[str, dict[str, Any]] = {}   # name -> the host as read then, for by_cpu()
_GEN = [0]                    # forget_up() calls so far: a read that began before one is not kept
_LIST_LOCK = threading.Lock()

# While creates ask for the lists, one thread reads them again every max_age_s / 2 (2 Dec 2026): a create found them
# older than max_age_s whenever the process's previous create was more than 5 s before, and read the hosts on the
# request, every row's JSON decoded (0.81 ms of wall time and 0.56 ms of CPU on this PC for 4 hosts, against MariaDB
# 11.4; inferred 2 to 3 ms on slower server CPUs). The lists are never older than before (a request still reads them
# itself when they are); they are read earlier. The thread stops KEEP_FRESH_S after the last create's ask. 0: off.
KEEP_FRESH_S = 60.0
_FRESH: dict = {"used": 0.0, "thread": None, "every_s": 2.5}


def _read_up(ctx: Any) -> bool:
    """Read the hosts into _UP, _ATTACH and _PREPLUG; False when they could not be read. A read that a forget_up()
    overtook is read again: it may have seen the host as it was before the change forget_up() stands for."""
    from sandredu.db import api as db

    for _ in range(3):
        gen = _GEN[0]
        try:
            rows = db.host_list(ctx)
        except Exception:  # noqa: BLE001 - the callers decide what no answer means
            return False
        now = time.monotonic()
        up = [h for h in rows if host_is_up(h) and not h.get("disabled")]
        with _LIST_LOCK:
            if gen != _GEN[0]:
                continue
            _UP[0], _UP[1] = now, [h["name"] for h in up]
            _CPU.clear()
            _CPU.update({h["name"]: h for h in up})
            _ATTACH[0], _ATTACH[1] = now, [h["name"] for h in up
                                           if (h.get("capacity") or {}).get("network_attach") is True]
            _PREPLUG[0], _PREPLUG[1] = now, [h["name"] for h in up
                                             if (h.get("capacity") or {}).get("warm_on_networks") is True]
        return True
    return False


def _asked(max_age_s: float) -> None:
    """A create asked for a list: keep them fresh in one background thread for KEEP_FRESH_S."""
    if KEEP_FRESH_S <= 0:
        return
    _FRESH["used"] = time.monotonic()
    _FRESH["every_s"] = min(_FRESH["every_s"], max_age_s / 2)
    if _fresh_running():
        return
    with _LIST_LOCK:
        if _fresh_running():
            return
        t = threading.Thread(target=_keep_fresh, name="hosts-keep-fresh", daemon=True)
        _FRESH["thread"], _FRESH["made"] = t, time.monotonic()

    def unmade() -> None:          # no thread: the next ask makes one
        with _LIST_LOCK:
            if _FRESH["thread"] is t:
                _FRESH["thread"] = None
    # started once this request's answer is written (common/later.py), not while it runs
    later.soon(t.start, unmade)


STARTING_S = 5.0          # a keep-fresh thread made for a request's later work counts as starting this long


def _fresh_running() -> bool:
    """A keep-fresh thread runs, or was made by a request whose answer is still being written (it starts then)."""
    t = _FRESH["thread"]
    if t is None:
        return False
    if t.is_alive():
        return True
    return t.ident is None and time.monotonic() - _FRESH.get("made", 0.0) < STARTING_S


def _keep_fresh() -> None:
    from sandredu.common import context as sctx

    ctx = sctx.get_admin_context()
    while KEEP_FRESH_S > 0 and time.monotonic() - _FRESH["used"] < KEEP_FRESH_S:
        time.sleep(_FRESH["every_s"])
        _read_up(ctx)


def up_hosts(ctx: Any, max_age_s: float = 5.0) -> Optional[list[str]]:
    """Names of the hosts whose agents count as up and that are not disabled, as this process last read them, at most
    `max_age_s` old; None when the hosts could not be read, and then callers do not filter. Warm claims use it: a host
    that stopped reporting kept its warm VMs claimable, and each such claim cost a create 2 to 7 s before it went cold
    (review for issue #14, 2026-11-12); a disabled host's warm VMs were claimed until the warm planning trimmed them
    (two creates of two, 1 s after a disable, on the course cloud, 2026-11-14). An API worker forgets its list when it
    disables or enables a host (forget_up); the others see it within `max_age_s`."""
    _asked(max_age_s)
    now = time.monotonic()
    if _UP[1] is not None and now - _UP[0] < max_age_s:
        return _UP[1]
    return _UP[1] if _read_up(ctx) else None      # no filter is the old behaviour


def attach_hosts(ctx: Any, max_age_s: float = 5.0) -> list[str]:
    """Those of up_hosts() whose agents report `network_attach` in their capacity: they move a warm VM's namespace
    onto a network of its owner's at its claim ([api] warm_network_attach, docs/warm-networks.md). Empty, never None,
    when the hosts could not be read: an agent from before that change must never be sent a VM to move."""
    _asked(max_age_s)
    now = time.monotonic()
    if _ATTACH[1] is not None and now - _ATTACH[0] < max_age_s:
        return _ATTACH[1]
    return _ATTACH[1] if _read_up(ctx) else []


def preplug_hosts(ctx: Any, max_age_s: float = 5.0) -> list[str]:
    """Those of up_hosts() whose agents report `warm_on_networks` in their capacity: they hold warm VMs already on
    projects' networks and hand one only to a claim of its project that asks for it ([seam] warm_on_networks,
    docs/warm-networks.md section 11). Empty, never None, when the hosts could not be read: such a claim goes only to an
    agent known to check it."""
    _asked(max_age_s)
    now = time.monotonic()
    if _PREPLUG[1] is not None and now - _PREPLUG[0] < max_age_s:
        return _PREPLUG[1]
    return _PREPLUG[1] if _read_up(ctx) else []


class ByCpu:
    """In what order a warm claim for `vcpus` tries the hosts (db.sandbox_claim_warm's `order`): first where the sandbox gets
    most of the CPU it asks for, then the least busy one, and between equal ones by chance, so that claims of the same moment
    do not all go to one. A warm VM on a host that lacks the CPU (hostcpu.LACKS) is left there while another host has it: a
    cold start on that one takes a moment longer, and the sandbox then has its CPU for as long as it lives. `anywhere`: not
    left (the create found no room for a cold start)."""

    def __init__(self, rows: dict[str, dict[str, Any]], vcpus: int, anywhere: bool = False):
        self.rows, self.vcpus, self.anywhere = rows, vcpus, anywhere
        self.left: set[str] = set()                  # hosts whose warm VM the last claim left there

    def __call__(self, load: dict[str, tuple[int, int]], have: set[str], any_that_does: bool = False) -> list[str]:
        """`load`: host_vcpus as the claim reads it; `have`: the hosts with a warm VM for it, the only ones returned.
        `any_that_does`: those that give it its CPU in any order."""
        how = {n: hostcpu.after(h, load.get(n, (0, 0)), self.vcpus) or (0.0, 0.0) for n, h in self.rows.items()}
        lacking = {n for n, (over, _) in how.items() if over >= hostcpu.LACKS}
        self.left = set() if self.anywhere or len(lacking) == len(how) else lacking & have
        return sorted((have & set(how)) - self.left, key=lambda n: (
            round(how[n][0], 2), 0.0 if any_that_does else round(how[n][1], 2), random.random()))


def by_cpu(names: Optional[list[str]], vcpus: int, anywhere: bool = False) -> Optional[ByCpu]:
    """The order of a warm claim on one of these hosts ([seam] place_by_cpu). None when there is nothing to choose or a host
    does not say what its CPUs do."""
    if not names or len(names) < 2 or not CONF.seam.place_by_cpu:
        return None
    with _LIST_LOCK:
        rows = {n: _CPU.get(n) or {} for n in names}
    return ByCpu(rows, vcpus, anywhere) if all(hostcpu.known(h) for h in rows.values()) else None


def forget_up() -> None:
    """The next up_hosts(), attach_hosts() or preplug_hosts() reads the hosts again (after this process disabled or
    enabled one). A read under way then is not kept (_read_up)."""
    with _LIST_LOCK:
        _GEN[0] += 1
        _UP[0], _UP[1] = 0.0, None
        _ATTACH[0], _ATTACH[1] = 0.0, None
        _PREPLUG[0], _PREPLUG[1] = 0.0, None


def down_for(ctx: Any, name: str) -> Optional[float]:
    """Seconds since a host that counts as down last reported, or None while it counts as up. A host without a row
    or without a report is not called down: there is nothing to go by."""
    row = get(ctx, name)
    if row is None or host_is_up(row):
        return None
    row = get(ctx, name, max_age_s=0)              # a report may have come in since the cached read
    if row is None or host_is_up(row):
        return None
    return _age_s(row)

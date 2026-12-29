"""Where a create that chooses its host by its CPU goes ([seam] place_by_cpu; docs/placement.md, "Where a sandbox gets its
CPU")."""

from __future__ import annotations

import datetime
import random
from typing import Any, Optional

from sandredu.common import hostcpu
from sandredu.db import api as db
from sandredu.seam import base as seam_base


class Record:
    """The sandbox's row, written before anything is booked in Placement and with the chosen host's row locked, so that
    creates of the same moment see each other. Eight at once from one snapshot had all chosen by the same count: seven of
    them stayed on one of two hosts, which had threads for all, two to a core. A create that finds others
    there goes where it is better by then. Each asks Placement once and books once, whatever comes between (once more only
    when a host with a copy of its snapshot says that it cannot start it)."""

    ROUNDS = 20                 # then it goes where it is, however many came before it
    EXACT = 3                   # after so many looks one sandbox more than on the best host will do: 48 at once choose in half
                                # the time, 8 at once are spread as evenly as before (docs/placement.md)

    def __init__(self, ctx, view: seam_base.CloudView, values: dict[str, Any]):
        self.ctx, self.view, self.values = ctx, view, values
        self.row: Optional[dict[str, Any]] = None
        self.by_cpu = False     # what the seam said of its order (PlaceDecision.by_cpu)
        self._hosts = {h["name"]: h for h in view.hosts}
        self._since = datetime.datetime.min

    def look(self) -> None:
        """What the seam goes by, read when it is about to choose."""
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        self._since = now - datetime.timedelta(seconds=hostcpu.NEW_S)
        self.view.load = db.host_vcpus(self.ctx, self._since, but=self.values["id"])

    def _has_cpu(self, host: str) -> bool:
        """Whether it does not lack its CPU there (hostcpu.LACKS), as a warm claim judges it."""
        got = hostcpu.after(self._hosts[host], self.view.load.get(host, (0, 0)), self.values["vcpus"])
        return got is None or got[0] < hostcpu.LACKS

    def _how(self, host: str, more: int = 0) -> tuple:
        """How good a host is, as the default seam orders them, with `more` others like this one there."""
        size, (running, new) = self.values["vcpus"], self.view.load.get(host, (0, 0))
        return hostcpu.rank(self._hosts[host], (running + more * size, new + more * size), size,
                            host in self.view.whole_copy, host in self.view.template_on) or (0.0, False, 0.0, False, 0.0)

    def _instead(self, host: str, best: str, counted: bool) -> bool:
        """Whether to go to `host` rather than wait for `best`, whose row another create holds: when it is no worse than that
        one with one more there. Never to one that lacks the CPU, copies the whole disk or has the template not ready while
        `best` does not (or, for the last, while a core each is left there with the one that holds it, `counted`: in the load
        already): that costs more than the few milliseconds of a wait."""
        now, more = self._how(best), self._how(best, 1)
        over, whole, _, unready, _ = now
        if host == best:
            return True
        if host in self.view.whole_copy and not whole or host not in self.view.template_on and not unready and \
                (now if counted else more)[2] <= hostcpu.CORE_EACH:
            return False
        return self._how(host) <= (more if over else (over, whole, *more[2:]))

    def on(self, order: list[str], with_cpu: bool = False) -> Optional[str]:
        """Record it on one of these hosts and say which: the first, or one that is better by the time it is written.
        `with_cpu`: only where it does not lack its CPU by then either; None when it does on all of them.

        Another create that is being recorded on a host at this very moment is not waited for: it counts as one like this, and
        the next host that will do instead is tried. Only when all of these are held it waits, at any of them, so that not all
        wait at the same."""
        if with_cpu:
            if len(order) == 1:                         # with more the scheduler has just looked
                self.look()
            if not self.by_cpu:                         # the seam's own order, not ours to change
                order = [h for h in order if self._has_cpu(h)][:1]
        elif len(order) == 1 or not self.by_cpu:        # nothing to compare, so nobody to wait for
            return self._write(order[:1])["host"]
        load, held = self.view.load, set()

        def one_more(hosts: list[str]) -> None:
            for h in hosts:
                load[h] = tuple(n + self.values["vcpus"] for n in load.get(h, (0, 0)))
        for left in range(self.ROUNDS, -1, -1):
            if with_cpu:                                # where another is being recorded, its lock says how many there are
                order = [h for h in order if h in held or self._has_cpu(h)]
                if not order:
                    return None
            near = [h for h in order if self._instead(h, order[0], order[0] in held)]
            free = [h for h in near if h not in held] if left else []
            tried, before, came = free or [random.choice(near)], dict(load), []

            def fits(host: str, now: dict[str, tuple[int, int]]) -> bool:
                came[:] = [host]
                load.clear()
                load.update(now)
                one_more(tried[:tried.index(host)])
                more = int(self.ROUNDS - left >= self.EXACT)
                if with_cpu and not self._has_cpu(host):
                    return False
                return not left or now.get(host, (0, 0)) == before.get(host, (0, 0)) or all(
                    self._how(host) <= self._how(h, more) for h in order)
            row = self._write(tried, fits, wait=not free)
            if row is not None:
                return row["host"]
            if came:                                    # and one of the rest is better now
                held = set(tried[:tried.index(came[0])])
            else:
                held.update(tried)
                one_more(tried)
            order = sorted(order, key=self._how)
        if with_cpu:
            return None
        raise AssertionError("the last round takes the host it waited for")

    def _write(self, hosts: list[str], fits=None, wait: bool = False) -> Optional[dict[str, Any]]:
        row = db.sandbox_place(self.ctx, self.values, hosts, self._since, fits, move=self.row is not None, wait=wait)
        self.row = row or self.row
        return row

    def drop(self) -> None:
        """No host after all: as if it had never been."""
        if self.row is not None:
            db.sandbox_unplace(self.ctx, self.values["id"])

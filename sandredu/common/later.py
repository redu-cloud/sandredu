"""Work an API request starts for later, run once its answer is written (redu's speed plan of 4 Dec 2026, S3;
analysis-start-time.json engine-web-checks E7, its skeptic's correction: about 0.3 ms on the mean from the template
refresh thread alone, which 27 of 73 creates started on their path in run 26, and the cold creates' quota phase from
3.6 to 6.0 ms down to about 0.1).

A request's cache refreshes (its template, its project's limits, the quota enforcer, a stale network check, the hosts'
keep-fresh thread) and its after-answer casts and writes used to start their threads, or wake their pools, while the
request still ran, so their Python competed with it for the interpreter's lock while it built its answer and while the
server wrote it. Now the API's dispatch (API.__call__) opens a list for its thread (begin), these calls add to it
(soon), and the dispatch hands the list to its answer's body (ThenClose), which runs it once the server has written the
body: only then does anything start. Nothing changes in what runs, only when: a few hundred microseconds later, after
the answer. Outside a request (the conductor, the agent, a background thread, a test calling a handler) soon() runs the
work at once, as before. A job's failure is logged, and its `failed` callback undoes what its caller marked (a flag
that says a refresh is under way), so a refresh that could not start is tried again by the next request.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

LOG = logging.getLogger(__name__)

_local = threading.local()


def begin() -> None:
    """This thread's request starts: its jobs are kept until its answer is written."""
    _local.jobs = []


def end() -> list[tuple[Callable[[], Any], Optional[Callable[[], Any]]]]:
    """This thread's request has its answer: the jobs it kept (to run once that answer is written), and no list."""
    jobs = getattr(_local, "jobs", None)
    _local.jobs = None
    return jobs or []


def active() -> bool:
    return getattr(_local, "jobs", None) is not None


def soon(fn: Callable[[], Any], failed: Optional[Callable[[], Any]] = None) -> None:
    """`fn` once this thread's request has its answer written; at once outside a request. `failed`: run when `fn`
    raises, at once or later (the caller's mark undone)."""
    jobs = getattr(_local, "jobs", None)
    if jobs is None:
        run([(fn, failed)])
        return
    jobs.append((fn, failed))


def run(jobs: list[tuple[Callable[[], Any], Optional[Callable[[], Any]]]]) -> None:
    for fn, failed in jobs:
        try:
            fn()
        except Exception:  # noqa: BLE001 - the answer is written; a job that cannot start is logged, its mark undone
            LOG.warning("work after an answer could not start", exc_info=True)
            if failed is not None:
                try:
                    failed()
                except Exception:  # noqa: BLE001
                    LOG.debug("undoing a job's mark failed", exc_info=True)


class ThenClose:
    """An answer's body that runs `then` once its server has written it, once: when the server asks for the chunk after
    the last (it writes each chunk before it asks for the next) or when it closes the body (PEP 3333: close() comes
    after the last byte, and also when a client went away), whichever comes first. What `then` raises is logged, never
    the answer's."""

    def __init__(self, body: list, then: Callable[[], Any]):
        self._body, self._then = body, then

    def __iter__(self):
        for chunk in self._body:
            yield chunk
        self._fire()

    def close(self) -> None:
        self._fire()

    def _fire(self) -> None:
        then, self._then = self._then, None
        if then is not None:
            try:
                then()
            except Exception:  # noqa: BLE001
                LOG.debug("work after an answer failed", exc_info=True)

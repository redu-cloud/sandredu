"""Nothing is kept per sandbox: the API, conductor and agent of the test stack (fakes, owner processes inline) over
many creates, commands and deletes. A leak keeps at least one object per sandbox of some type (the fill threads the
2025.1 soak's agent kept, issue #17); bounded caches stay below that."""

import collections
import gc
import threading
import time

from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)

CYCLES = 40
# caches the standard library bounds itself: urllib.parse's urlsplit keeps the last 128 URLs (each sandbox's paths)
BOUNDED = {"urllib.parse.SplitResult"}


def _deliver_usage(stack) -> None:
    """The record_usage casts the agent's sender thread sent (one final reading per deleted sandbox): the test stack's
    conductor API holds them as a broker holds a cast (tests/unit/fakes.py DirectConductorAPI) until they are delivered.
    Delivered here, so what is counted is what the conductor keeps, not the fake broker's queue (19 Nov 2026: counted
    undelivered, they were one RequestContext and its report per sandbox)."""
    deadline = time.monotonic() + 10
    while not stack["agent"]._notify_q.empty():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    time.sleep(0.05)                    # the last one taken off the queue is sent
    stack["agent"].conductor.deliver()


def _counts() -> collections.Counter:
    gc.collect()
    c: collections.Counter = collections.Counter()
    for o in gc.get_objects():
        t = type(o)
        c[f"{t.__module__}.{t.__qualname__}"] += 1
    return c


def test_creates_commands_and_deletes_keep_nothing_per_sandbox(stack):  # noqa: F811
    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)

    def cycle():
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 201, body
        sid = body["sandbox"]["id"]
        assert call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})[0] == 200
        assert call(app, "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
        c.plan_warm()                   # the refill a claim's kick starts
        wait_warm(2)

    for _ in range(20):                 # caches, pools and lazily made objects first
        cycle()
    stack["agent"].drain()
    _deliver_usage(stack)
    before = _counts()
    for _ in range(CYCLES):
        cycle()
    # not drain(), which drops finished fills itself: the agent's report loop never calls it, and the fills the 2025.1
    # soak's agent kept were finished ones
    deadline = time.monotonic() + 10
    while any(t.name.startswith("fill-") for t in threading.enumerate()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    _deliver_usage(stack)
    grown = {name: n for name, n in (_counts() - before).items() if n >= CYCLES and name not in BOUNDED}
    assert grown == {}, grown

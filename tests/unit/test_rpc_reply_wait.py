"""oslo.messaging 14.8.0 to 18.1.x poll for an RPC reply every 0.5 s (measured: 504.9 ms per call on 2025.1);
sandredu waits on the reply queue instead, as oslo.messaging 18.2.0 does again (commit 40eb4af)."""

import queue
import threading
import time

import oslo_messaging
from oslo_messaging._drivers import amqpdriver
from oslo_utils import eventletutils, timeutils

from sandredu.common import rpc


class PollingReplyWaiters:
    """ReplyWaiters as oslo.messaging 16.1.2 has it (the 2025.1 release), trimmed to what the test needs."""

    def __init__(self):
        self._queues = {}

    def get(self, msg_id, timeout):
        watch = timeutils.StopWatch(duration=timeout)
        watch.start()
        while not watch.expired():
            try:
                return self._queues[msg_id].get(block=False)
            except queue.Empty:
                time.sleep(0.5)
        raise oslo_messaging.MessagingTimeout("Timed out waiting for a reply to message ID %s" % msg_id)

    def put(self, msg_id, message_data):
        self._queues[msg_id].put(message_data)

    def add(self, msg_id):
        self._queues[msg_id] = queue.Queue()


def _reply_after(waiters, delay_s=0.02):
    waiters.add("m1")
    threading.Timer(delay_s, waiters.put, args=("m1", {"result": "pong"})).start()
    t = time.perf_counter()
    got = waiters.get("m1", timeout=5)
    return got, time.perf_counter() - t


def test_a_polling_reply_wait_is_replaced(monkeypatch):
    cls = type("ReplyWaiters", (PollingReplyWaiters,), {"get": PollingReplyWaiters.get})
    monkeypatch.setattr(amqpdriver, "ReplyWaiters", cls)
    got, took = _reply_after(cls())
    assert got == {"result": "pong"} and took >= 0.45          # the poll: half a second for a 20 ms reply
    assert rpc.fix_reply_wait() is True
    got, took = _reply_after(cls())
    assert got == {"result": "pong"} and took < 0.2, took      # woken by the reply itself
    assert rpc.fix_reply_wait() is False                       # once is enough


def test_a_blocking_reply_wait_is_left_alone(monkeypatch):
    # oslo.messaging 18.2.0 and later (2026.2) block on the queue already
    cls = type("ReplyWaiters", (PollingReplyWaiters,), {})

    def get(self, msg_id, timeout):
        return self._queues[msg_id].get(block=True, timeout=timeout)

    cls.get = get
    monkeypatch.setattr(amqpdriver, "ReplyWaiters", cls)
    assert rpc.fix_reply_wait() is False and cls.get is get


def test_nothing_changes_under_eventlet_thread_patching(monkeypatch):
    cls = type("ReplyWaiters", (PollingReplyWaiters,), {"get": PollingReplyWaiters.get})
    monkeypatch.setattr(amqpdriver, "ReplyWaiters", cls)
    monkeypatch.setattr(eventletutils, "is_monkey_patched", lambda name: True)
    assert rpc.fix_reply_wait() is False and cls.get is PollingReplyWaiters.get


def test_timeouts_still_raise_messaging_timeout(monkeypatch):
    cls = type("ReplyWaiters", (PollingReplyWaiters,), {"get": PollingReplyWaiters.get})
    monkeypatch.setattr(amqpdriver, "ReplyWaiters", cls)
    assert rpc.fix_reply_wait() is True
    w = cls()
    w.add("m2")
    t = time.perf_counter()
    try:
        w.get("m2", timeout=0.1)
        raise AssertionError("no timeout")
    except oslo_messaging.MessagingTimeout:
        pass
    assert time.perf_counter() - t < 0.5

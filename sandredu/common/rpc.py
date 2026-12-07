"""oslo.messaging plumbing. Threading executor everywhere: sandredu does not use eventlet."""

from __future__ import annotations

import inspect
import logging
import queue
from typing import Any, Optional

import oslo_messaging as messaging
from oslo_messaging.rpc import dispatcher

from sandredu.common import context as sctx
from sandredu.conf import CONF

LOG = logging.getLogger(__name__)

TRANSPORT = None
NOTIFIER = None
CONDUCTOR_TOPIC = "sandredu-conductor"
AGENT_TOPIC = "sandredu-agent"
# exceptions re-raised with their own class on the RPC caller side
ALLOWED_EXMODS = ["sandredu.shim.client", "sandredu.common.exception"]


class ContextSerializer(messaging.Serializer):
    def serialize_entity(self, ctxt, entity):
        return entity

    def deserialize_entity(self, ctxt, entity):
        return entity

    def serialize_context(self, ctxt):
        return ctxt.to_wire() if hasattr(ctxt, "to_wire") else ctxt.to_dict()

    def deserialize_context(self, ctxt):
        return sctx.RequestContext.from_dict(ctxt)


def fix_reply_wait() -> bool:
    """Wait for an RPC reply by blocking on its queue, as oslo.messaging 18.2.0 and later do again.

    oslo.messaging 14.8.0 to 18.1.x (the OpenStack 2024.1 to 2026.1 releases) poll the reply queue and sleep 0.5 s
    between tries (oslo.messaging commit b62208a, a workaround for eventlet with heartbeat_in_pthread), so every
    RPC call takes at least half a second: 504.9 ms median per call on the 2025.1 test cloud (oslo.messaging
    16.1.2) against 10 to 12 ms on 2026.2 (RUNLOG 2026-11-07 11:20 to 11:24). Upstream reverted it in 18.2.0
    (commit 40eb4af, bug 2147539); the 2024.1 to 2026.1 branches still poll. sandredu runs native threads, never
    eventlet, so the blocking wait is safe here; with eventlet's thread patching active nothing is changed.
    Returns whether the wait was replaced."""
    try:
        from oslo_messaging._drivers import amqpdriver
        from oslo_utils import eventletutils
    except ImportError:  # pragma: no cover - a driver layout this code does not know
        return False
    waiters = getattr(amqpdriver, "ReplyWaiters", None)
    current = getattr(waiters, "get", None)
    if current is None or getattr(current, "_sandredu_blocking", False):
        return False
    try:
        polls = "sleep(" in inspect.getsource(current)
    except (OSError, TypeError):
        return False
    if not polls or eventletutils.is_monkey_patched("thread"):
        return False

    def get(self, msg_id, timeout):
        try:
            return self._queues[msg_id].get(block=True, timeout=timeout)
        except queue.Empty:
            raise messaging.MessagingTimeout(f"Timed out waiting for a reply to message ID {msg_id}")

    get._sandredu_blocking = True
    waiters.get = get
    LOG.info("oslo.messaging waits for RPC replies in 0.5 s steps (bug 2147539); using a blocking wait instead")
    return True


def init(conf=CONF) -> None:
    global TRANSPORT, NOTIFIER
    if TRANSPORT is None:
        fix_reply_wait()
        TRANSPORT = messaging.get_rpc_transport(conf, allowed_remote_exmods=ALLOWED_EXMODS)
        notif_transport = messaging.get_notification_transport(conf)
        NOTIFIER = messaging.Notifier(notif_transport, publisher_id=f"sandredu.{conf.host}",
                                      serializer=ContextSerializer())


def set_transport_for_tests(transport) -> None:
    global TRANSPORT, NOTIFIER
    TRANSPORT = transport
    NOTIFIER = messaging.Notifier(transport, publisher_id="sandredu.test", driver="noop",
                                  serializer=ContextSerializer())


def get_client(topic: str, server: Optional[str] = None, timeout: Optional[int] = None,
               retry: Optional[int] = None) -> messaging.RPCClient:
    """`retry`: how often to retry sending when the broker cannot be reached (None: until it can, 0: never)."""
    assert TRANSPORT is not None, "rpc.init() first"
    target = messaging.Target(topic=topic, server=server, version="1.0")
    return messaging.get_rpc_client(TRANSPORT, target, serializer=ContextSerializer(),
                                    timeout=timeout or CONF.api.rpc_timeout, retry=retry)


def get_server(topic: str, server: str, endpoints: list[Any]) -> messaging.MessageHandlingServer:
    assert TRANSPORT is not None, "rpc.init() first"
    target = messaging.Target(topic=topic, server=server, version="1.0")
    access = dispatcher.DefaultRPCAccessPolicy
    return messaging.get_rpc_server(TRANSPORT, target, endpoints, executor="threading",
                                    serializer=ContextSerializer(), access_policy=access)


def notify(ctx, event_type: str, payload: dict[str, Any]) -> None:
    """Billing and audit notifications: sandbox.create.end, sandbox.delete.end, sandbox.resize.end, and
    sandbox.usage (CPU, paused, suspended and wall seconds since the claim, periodic and final: decision D14)."""
    if NOTIFIER is not None:
        NOTIFIER.info(ctx, f"sandbox.{event_type}", payload)

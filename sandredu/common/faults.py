"""What a sandbox's `fault` says, and to whom (proposal P28, docs/decisions.md).

The row keeps one text: a summary line, which everyone who can see the sandbox reads (`fault`), then, when the error
said more, its whole text with the remote traceback, which only admins get (`fault_details`). An error that crossed
oslo.messaging RPC carries the remote traceback: a RemoteError (a class oslo.messaging may not rebuild) keeps it as a
list beside the message, a rebuilt `<Class>_Remote` or builtin after its message (code: oslo.messaging 18.3.1,
oslo_messaging/_drivers/common.py:201-250). A failed build kept that text whole, so members read the agent's
traceback, its file paths and code lines, in `fault` (seen on 2026-11-14 in the test VM).
"""

from __future__ import annotations

from typing import Optional

import oslo_messaging as messaging

from sandredu.common import exception

SUMMARY_MAX = 255       # as Nova keeps a fault's message (nova@stable/2026.2:nova/compute/utils.py:121-124)
DETAILS_MAX = 2000      # what the row kept of an error before P28

# keystoneauth's connection and gateway errors, requests' and oslo.db's: names, so that errors rebuilt by
# oslo.messaging (RemoteError carries only the class name) map the same way
DEPENDENCY_DOWN = frozenset({"ConnectFailure", "ConnectTimeout", "ConnectionError", "ServiceUnavailable",
                             "GatewayTimeout", "EndpointNotFound", "DiscoveryFailure", "DBConnectionError",
                             "PlacementUnavailable"})
DEPENDENCY_DOWN_TEXT = ("a service sandredu depends on (Placement, Neutron, Glance, Keystone or the database) did not "
                        "answer; try again later")
TIMEOUT_TEXT = "a sandredu service (conductor or host agent) did not answer in time"

# sandredu's own errors outside common/exception.py (whose classes all count), which say in its words what failed:
# their message is shown. By name, as a RemoteError carries only its class's name
OWN_ERRORS = frozenset({"ShimError", "EngineError", "Unsupported", "GuestError", "GuestUnavailable"})

_TRACEBACK = "\nTraceback (most recent call last):"


def _str(e: BaseException) -> str:
    try:
        return str(e)
    except Exception:  # noqa: BLE001 - a fault is never the reason a failure's cleanup stops
        return ""


def remote_parts(e: BaseException) -> tuple[str, str]:
    """(class name, message) of `e` as it was raised: for an error that crossed RPC, the remote class without the
    `_Remote` suffix and the remote message without the traceback oslo.messaging appended."""
    name = getattr(e, "exc_type", None)
    if name:                                  # oslo.messaging's RemoteError, or the data path's shaped like it
        value = getattr(e, "value", None)
        message = "" if value is None else str(value)
    else:
        text = _str(e)
        cut = text.find(_TRACEBACK)
        name, message = type(e).__name__, (text if cut < 0 else text[:cut])
    name = str(name)
    return (name[: -len("_Remote")] if name.endswith("_Remote") else name), message


def _own(e: BaseException, name: str) -> bool:
    return isinstance(e, exception.SandreduException) or name in OWN_ERRORS or \
        any(c.__name__ in OWN_ERRORS for c in type(e).__mro__)


def summary(e: BaseException) -> str:
    """The line everyone who can see the sandbox reads, at most SUMMARY_MAX characters: the error's class and the
    first line of its message for an error sandredu raises in its own words; for a dependency that did not answer or
    an RPC timeout the words the API answers with (their messages name internal URLs and message ids); else the class
    and "unexpected error", as Nova shows the class alone: the messages of Python's and other libraries' errors can
    name paths, URLs, SQL or command lines."""
    name, message = remote_parts(e)
    if isinstance(e, messaging.MessagingTimeout) or name == "MessagingTimeout":
        text = TIMEOUT_TEXT
    elif name in DEPENDENCY_DOWN:
        text = DEPENDENCY_DOWN_TEXT
    elif _own(e, name):
        text = message.split("\n", 1)[0].strip()
    else:
        text = "unexpected error"
    return (f"{name}: {text}" if text else name)[:SUMMARY_MAX]


def details(e: BaseException) -> str:
    """The error's whole text, a RemoteError's traceback as lines (it keeps them as a list, which its str()
    printed)."""
    tb = getattr(e, "traceback", None)
    name = getattr(e, "exc_type", None)
    if name and isinstance(tb, list):
        return f"{name}: {getattr(e, 'value', None)}\n" + "".join(str(line) for line in tb)
    return _str(e)


def for_error(e: BaseException) -> str:
    """What the row keeps of error `e`: its summary line, then its whole text when that says more. A whole text
    longer than DETAILS_MAX keeps its start (the message) and its end (the innermost frames). Never raises."""
    try:
        line, full = summary(e), details(e).strip()
    except Exception:  # noqa: BLE001 - a fault is never the reason a failure's cleanup stops
        return type(e).__name__
    if not full or line.endswith(full):
        return line
    if len(full) > DETAILS_MAX:
        half = DETAILS_MAX // 2
        full = f"{full[:half]}\n[...]\n{full[-half:]}"
    return f"{line}\n{full}"


def split(text: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(fault, fault_details) of what a row keeps: its first line, at most SUMMARY_MAX characters, and the rest (the
    whole text when the first line was cut). A row from before P28 keeps the error's whole text, whose first line
    never holds the traceback: oslo.messaging puts it after the message."""
    if not text:
        return None, None
    first, _, rest = text.partition("\n")
    if len(first) > SUMMARY_MAX:
        return first[:SUMMARY_MAX], text
    return first, rest.strip() or None

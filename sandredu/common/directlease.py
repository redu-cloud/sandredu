"""The lease channel's message (docs/direct-pause-resume.md, section 7): one definition of its shape, its limits and
its clock window, checked at each hop it crosses (the API, the host's agent, the sandbox's owner process).

A message: {"epoch", "sent_at_ms", "items": [...]}. An item: {"sandbox_id", "seq", "kind": "lease", "ops",
"valid_ms", "calls_from_n", "calls"} or {"sandbox_id", "seq", "kind": "withdraw", "reason"} (with "retry_after_ms"
for the reason "rate"). A field this module does not know makes its item, or the whole message, invalid (rule I10:
any doubt is a refusal). Revocation is not on this channel: it has a route of its own (7.6)."""

from __future__ import annotations

from typing import Any, Optional

MAX_VALID_MS = 6000            # a lease lives at most this long after it was sent (7.4); a longer valid_ms is cut to it
MAX_CALLS = 10                 # a grant's calls at most (section 8); more are cut to it
AHEAD_MS = 1000                # sent_at_ms at most this far ahead of the hop's own clock (7.3)
BEHIND_MS = 3000               # and at most this far behind it
MAX_ITEMS = 2000               # items in one message
MAX_BYTES = 1024 * 1024        # one message's body
MAX_RETRY_AFTER_MS = 3600000   # a rate withdrawal's wait at most (redu's windows are a minute)
OPS = ("pause", "resume")      # what a lease can allow; a token's exec needs none on a running sandbox
REASONS = ("account", "feed", "key", "deleting", "ended", "rate", "inactive", "leader")
MESSAGE_KEYS = frozenset({"epoch", "sent_at_ms", "items"})
LEASE_KEYS = frozenset({"sandbox_id", "seq", "kind", "ops", "valid_ms", "calls_from_n", "calls"})
WITHDRAW_KEYS = frozenset({"sandbox_id", "seq", "kind", "reason"})
MAX_ID = 64


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def message_error(body: Any) -> Optional[str]:
    """None when the message's own fields are well formed; else why not (the whole message is invalid then). Its
    items are checked one by one (item_error)."""
    if not isinstance(body, dict):
        return "the message must be an object"
    unknown = sorted(set(body) - MESSAGE_KEYS)
    if unknown:
        return f"unknown fields {unknown}"
    if not (_int(body.get("epoch")) and body["epoch"] > 0):
        return "epoch must be a positive integer"
    if not (_int(body.get("sent_at_ms")) and body["sent_at_ms"] > 0):
        return "sent_at_ms must be a positive integer (Unix ms)"
    items = body.get("items")
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        return f"items must be a list of at most {MAX_ITEMS}"
    return None


def item_error(item: Any) -> Optional[str]:
    """None when one item is well formed; else why not (that item is invalid and changes nothing)."""
    if not isinstance(item, dict):
        return "an item must be an object"
    sid = item.get("sandbox_id")
    if not (isinstance(sid, str) and 0 < len(sid) <= MAX_ID):
        return "sandbox_id must be a sandbox's id"
    if not (_int(item.get("seq")) and item["seq"] >= 0):
        return "seq must be an integer of 0 or more"
    kind = item.get("kind")
    if kind == "lease":
        if set(item) != LEASE_KEYS:
            return f"a lease has exactly the fields {sorted(LEASE_KEYS)}"
        ops = item["ops"]
        if not (isinstance(ops, list) and ops and all(o in OPS for o in ops) and len(set(ops)) == len(ops)):
            return f"ops must be a list of {list(OPS)}, each at most once"
        if not (_int(item["valid_ms"]) and item["valid_ms"] >= 1):
            return "valid_ms must be a positive integer"
        if not (_int(item["calls_from_n"]) and item["calls_from_n"] >= 0):
            return "calls_from_n must be an integer of 0 or more"
        if not (_int(item["calls"]) and item["calls"] >= 0):
            return "calls must be an integer of 0 or more"
        return None
    if kind == "withdraw":
        rate = item.get("reason") == "rate"
        if set(item) != (WITHDRAW_KEYS | {"retry_after_ms"} if rate else WITHDRAW_KEYS):
            return "a withdrawal has sandbox_id, seq, kind and reason, and retry_after_ms only for the reason rate"
        if item["reason"] not in REASONS:
            return f"reason must be one of {list(REASONS)}"
        if rate and not (_int(item["retry_after_ms"]) and 0 <= item["retry_after_ms"] <= MAX_RETRY_AFTER_MS):
            return f"retry_after_ms must be an integer from 0 to {MAX_RETRY_AFTER_MS}"
        return None
    return "kind must be lease or withdraw"


def clock_ok(sent_at_ms: int, now_ms: float) -> bool:
    """Whether a message sent at `sent_at_ms` (the front service's clock) is within the window of a hop whose clock
    reads `now_ms`: at most AHEAD_MS ahead and BEHIND_MS behind (7.3). A hop whose clock is further off refuses every
    lease, so a clock problem shows as direct calls going to the API, never as a lease living longer (I10)."""
    return -BEHIND_MS <= sent_at_ms - now_ms <= AHEAD_MS

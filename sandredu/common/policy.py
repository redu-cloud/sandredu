"""Policy enforcement (oslo.policy)."""

from __future__ import annotations

import inspect
import threading
import time

from oslo_policy import _checks
from oslo_policy import policy

from sandredu.common import exception, policies
from sandredu.conf import CONF

_ENFORCER = None

# How often an API process looks at its policy files (2 Dec 2026). oslo.policy's Enforcer.enforce() calls load_rules()
# on every check, and load_rules() searches every configuration directory for the policy file and for each
# [oslo_policy] policy_dirs entry (a dozen stat calls when there is none, as in Kolla without an operator's file), then
# walks every registered rule: measured on this PC, 49 us of a create check's 145 us and of is_admin's 76 us, and a
# create makes both (3 to 4 times that on a live cloud's CPUs, inferred from its request CPU against this PC's). A file
# changed on disk now takes effect within this many seconds instead of on the next request.
RULES_CHECK_S = 1.0


class _Enforcer(policy.Enforcer):
    """oslo.policy's Enforcer, its policy files looked at no more than once per RULES_CHECK_S."""

    _checked_at: float | None = None

    def load_rules(self, force_reload: bool = False) -> None:
        now = time.monotonic()
        if not force_reload and self._checked_at is not None and now - self._checked_at < RULES_CHECK_S \
                and self.rules:
            return
        super().load_rules(force_reload)
        self._checked_at = time.monotonic()

    def clear(self) -> None:
        super().clear()
        self._checked_at = None


def get_enforcer():
    global _ENFORCER
    if _ENFORCER is None:
        _install_check_cache()
        _ENFORCER = _Enforcer(CONF)
        _ENFORCER.register_defaults(policies.list_rules())
    return _ENFORCER


def reset() -> None:
    global _ENFORCER
    _ENFORCER = None


# oslo.policy evaluates every node of a rule through _checks._check, which calls inspect.getfullargspec on the node's
# __call__ each time to decide whether to pass the rule's name (measured on this PC: about 10 us a call, 3 to 4 nodes in
# a create's check). The answer depends only on the function, so it is kept per function. Installed only over the
# function as known (its parameters, and getfullargspec in its code): any other version of oslo.policy keeps its own.
_ARG_COUNTS: dict = {}
_ARG_COUNTS_LOCK = threading.Lock()


def _cached_check(rule, target, creds, enforcer, current_rule):
    fn = getattr(rule.__call__, "__func__", None)
    n = _ARG_COUNTS.get(fn) if fn is not None else None
    if n is None:
        n = len(inspect.getfullargspec(rule.__call__).args)
        if fn is not None:
            with _ARG_COUNTS_LOCK:
                _ARG_COUNTS[fn] = n
    if n > 4:
        return rule(target, creds, enforcer, current_rule)
    return rule(target, creds, enforcer)       # oslo.policy's legacy path, as its own _check


_cached_check.__name__ = "_check"


def _install_check_cache() -> bool:
    current = getattr(_checks, "_check", None)
    if current is _cached_check:
        return True
    code = getattr(current, "__code__", None)
    if code is None or code.co_varnames[:5] != ("rule", "target", "creds", "enforcer", "current_rule") \
            or "getfullargspec" not in code.co_names:
        return False
    _cached_check.__wrapped__ = current
    _checks._check = _cached_check
    return True


def is_admin(ctx) -> bool:
    """The context_is_admin rule (overridable in policy.yaml), not a role name compared in code."""
    return bool(get_enforcer().enforce("context_is_admin", {}, ctx.to_policy_values(), do_raise=False))


def authorize(ctx, rule: str, target: dict | None = None) -> None:
    target = dict(target or {})
    target.setdefault("project_id", ctx.project_id)
    if not get_enforcer().enforce(rule, target, ctx.to_policy_values(), do_raise=False):
        raise exception.Forbidden(reason=f"policy {rule}")

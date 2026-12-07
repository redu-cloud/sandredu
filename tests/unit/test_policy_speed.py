"""Policy checks made cheaper without changing a single answer (2 Dec 2026): the policy files looked at no more than once
per RULES_CHECK_S, and oslo.policy's per-node getfullargspec kept per function."""

import itertools

import pytest
from oslo_policy import _checks

from sandredu.common import context, exception, policies, policy
from sandredu.conf import CONF

CREDS = [
    dict(project_id="p1", user_id="u1", roles=["member", "reader"]),
    dict(project_id="p1", user_id="u1", roles=["reader"]),
    dict(project_id="p2", user_id="u2", roles=["member"]),
    dict(project_id="p1", user_id="u3", roles=["admin", "member", "reader"]),
    dict(project_id="p1", user_id="u4", roles=[]),
    dict(project_id=None, user_id="u5", roles=["admin"], system_scope="all"),
    dict(project_id="p1", user_id="u6", roles=["manager", "member"]),
]
TARGETS = [{"project_id": "p1"}, {"project_id": "p2"}, {}]


def _answers():
    e = policy.get_enforcer()
    out = {}
    for rule, (i, creds), target in itertools.product([r.name for r in policies.list_rules()], enumerate(CREDS),
                                                      TARGETS):
        ctx = context.RequestContext(**creds)
        out[(rule, i, str(target))] = bool(e.enforce(rule, dict(target), ctx.to_policy_values(), do_raise=False))
    return out


def test_every_rule_answers_as_oslo_policys_own_check(monkeypatch):
    policy.get_enforcer()
    assert _checks._check is policy._cached_check
    fast = _answers()
    monkeypatch.setattr(_checks, "_check", policy._cached_check.__wrapped__)
    policy.reset()
    slow = _answers()
    assert fast == slow and len(fast) == len(policies.list_rules()) * len(CREDS) * len(TARGETS)
    assert any(fast.values()) and not all(fast.values())


def test_a_legacy_check_with_three_arguments_still_gets_three():
    class Legacy(_checks.BaseCheck):
        def __str__(self):
            return "legacy"

        def __call__(self, target, cred, enforcer):
            return target.get("ok") is True

    class Current(_checks.BaseCheck):
        def __str__(self):
            return "current"

        def __call__(self, target, cred, enforcer, current_rule=None):
            return current_rule == "r"

    for _ in range(2):                              # the second time from the kept count
        assert policy._cached_check(Legacy(), {"ok": True}, {}, None, "r") is True
        assert policy._cached_check(Current(), {}, {}, None, "r") is True


def test_the_cache_goes_only_over_the_function_as_known(monkeypatch):
    def other(rule, target, creds, enforcer):        # another version's: left alone
        return True

    monkeypatch.setattr(_checks, "_check", other)
    assert policy._install_check_cache() is False and _checks._check is other

    def same_names(rule, target, creds, enforcer, current_rule):    # no getfullargspec in it: left alone too
        return rule(target, creds, enforcer, current_rule)

    monkeypatch.setattr(_checks, "_check", same_names)
    assert policy._install_check_cache() is False and _checks._check is same_names


def test_policy_files_are_looked_at_once_per_interval_and_a_change_follows(tmp_path, monkeypatch):
    rules = tmp_path / "policy.yaml"
    rules.write_text('"sandredu:sandbox:create": "role:member"\n')
    policy.get_enforcer()                                # registers the [oslo_policy] options
    CONF.set_override("policy_file", str(rules), group="oslo_policy")
    policy.reset()
    now = [1000.0]
    monkeypatch.setattr(policy.time, "monotonic", lambda: now[0])
    looked = []
    real = policy.policy.Enforcer.load_rules
    monkeypatch.setattr(policy.policy.Enforcer, "load_rules",
                        lambda self, force_reload=False: looked.append(1) or real(self, force_reload))
    member = context.RequestContext(project_id="p1", user_id="u", roles=["member"])
    try:
        for _ in range(5):
            policy.authorize(member, "sandredu:sandbox:create")
        assert len(looked) == 1                          # one look for five checks in the interval
        rules.write_text('"sandredu:sandbox:create": "role:nobody"\n')
        now[0] += policy.RULES_CHECK_S / 2
        policy.authorize(member, "sandredu:sandbox:create")      # inside the interval: the file as it was
        assert len(looked) == 1
        now[0] += policy.RULES_CHECK_S
        with pytest.raises(exception.Forbidden):
            policy.authorize(member, "sandredu:sandbox:create")  # the next look sees the change
        assert len(looked) == 2
        policy.get_enforcer().load_rules(force_reload=True)
        assert len(looked) == 3                          # a forced reload is never skipped
    finally:
        CONF.clear_override("policy_file", group="oslo_policy")
        policy.reset()

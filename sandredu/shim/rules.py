"""Inline rules, evaluated in the owner process before a crossing proceeds (proposal P2).

A rule matches on an event's `source` and `kind` (shell-style globs) and on fields of its `data` (regular
expressions), and names an action:

    allow   let it through (stop evaluating)
    deny    refuse the crossing (exec is not run, egress connection is closed)
    log     record a `rule.match` event and keep evaluating
    pause   let it through, then pause the sandbox
    kill    refuse it and destroy the sandbox

First `allow`/`deny`/`pause`/`kill` match wins; no match means allow. Example:

    [{"id": "no-curl-pipe-sh", "source": "api", "kind": "exec.request",
      "match": {"cmdline": "curl .*\\\\| *(ba)?sh"}, "action": "deny", "message": "piping downloads to a shell"},
     {"id": "egress-allowlist", "source": "net", "kind": "egress.connect",
      "match": {"host": "^(?!(pypi\\\\.org|files\\\\.pythonhosted\\\\.org)$)"}, "action": "deny"}]

A sandbox gets its rules at create (`metadata.rules`). The action `egress_rules` replaces its egress rules while it runs
or is paused (`Shim.set_egress_rules`): the rules whose source is exactly `net` and kind exactly `egress.connect`.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import hashlib
import json
import re
from typing import Any, Optional

ACTIONS = ("allow", "deny", "log", "pause", "kill")
TERMINAL = ("allow", "deny", "pause", "kill")
# An egress rule, as the action egress_rules takes and replaces them: these two exactly, no glob
EGRESS_SOURCE, EGRESS_KIND = "net", "egress.connect"


@dataclasses.dataclass
class Rule:
    id: str
    action: str
    source: str = "*"
    kind: str = "*"
    match: dict[str, str] = dataclasses.field(default_factory=dict)
    message: str = ""

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(f"rule {self.id}: unknown action {self.action!r}")
        # checked where every list is loaded (the API before a create or a change of egress rules, the owner process):
        # a source or kind that was not a string loaded, then raised on every crossing it was asked about (an egress
        # connection's decision among them), and a match that was not an object failed the create with a 500
        if not isinstance(self.source, str) or not isinstance(self.kind, str):
            raise TypeError(f"rule {self.id}: source and kind must be strings (globs)")
        if not isinstance(self.match, dict) or \
                not all(isinstance(k, str) and isinstance(v, str) for k, v in self.match.items()):
            raise TypeError(f"rule {self.id}: match must be an object of field names to regular expressions")
        self._res = {k: re.compile(v) for k, v in self.match.items()}

    def matches(self, source: str, kind: str, data: dict[str, Any]) -> bool:
        if not fnmatch.fnmatchcase(source, self.source) or not fnmatch.fnmatchcase(kind, self.kind):
            return False
        for field, rx in self._res.items():
            value = data.get(field)
            if value is None or not rx.search(str(value)):
                return False
        return True


@dataclasses.dataclass
class Decision:
    action: str
    rule_id: Optional[str] = None
    message: str = ""
    logged: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.action in ("allow", "pause")


class RuleSet:
    def __init__(self, rules: Optional[list[dict[str, Any]]] = None):
        self.spec = [dict(r) for r in (rules or [])]     # the list as given: what a change of egress rules rewrites
        self.rules = [Rule(**r) for r in self.spec]

    def evaluate(self, source: str, kind: str, data: dict[str, Any]) -> Decision:
        logged = []
        for r in self.rules:
            if not r.matches(source, kind, data):
                continue
            if r.action == "log":
                logged.append(r.id)
                continue
            return Decision(r.action, r.id, r.message, tuple(logged))
        return Decision("allow", None, "", tuple(logged))


def is_egress_rule(rule: dict[str, Any]) -> bool:
    """Whether a rule (as given) is an egress rule: source `net` and kind `egress.connect`, both written out."""
    return rule.get("source") == EGRESS_SOURCE and rule.get("kind") == EGRESS_KIND


def check_egress_rules(rules: Any) -> list[dict[str, Any]]:
    """The list the action egress_rules takes: loaded as a create's metadata.rules is (RuleSet), and every rule an
    egress rule (is_egress_rule). TypeError or ValueError naming the first that is not, re.error for a bad pattern."""
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise TypeError("rules must be a list of objects")
    RuleSet(rules)
    for r in rules:
        if not is_egress_rule(r):
            raise ValueError(f"rule {r.get('id')!r} is not an egress rule: each needs \"source\": \"{EGRESS_SOURCE}\" "
                             f"and \"kind\": \"{EGRESS_KIND}\"")
    return [dict(r) for r in rules]


def with_egress_rules(spec: list[dict[str, Any]], egress: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A sandbox's whole rule list with its egress rules replaced by `egress`: its other rules stay, in their order,
    and the new egress rules take the place of the first egress rule it had (the end, when it had none). An egress
    rule decides only egress connections and the others keep their order, so a rule whose globs also match
    connections (source "*") stays before or after the egress rules as it was."""
    out: list[dict[str, Any]] = []
    placed = False
    for r in spec:
        if is_egress_rule(r):
            if not placed:
                out.extend(dict(x) for x in egress)
                placed = True
            continue
        out.append(dict(r))
    if not placed:
        out.extend(dict(x) for x in egress)
    return out


def describe(rules: list[dict[str, Any]], max_bytes: int) -> dict[str, Any]:
    """What an event log record says of a rule list: the ids, the count and the sha256 of its canonical JSON (sorted
    keys, no spaces), and the list itself when that JSON is at most max_bytes (else its size, `definition_bytes`)."""
    text = json.dumps(rules, sort_keys=True, separators=(",", ":"), default=str).encode()
    out: dict[str, Any] = {"rules": [r.get("id") for r in rules], "count": len(rules),
                           "sha256": hashlib.sha256(text).hexdigest()}
    if len(text) <= max_bytes:
        out["definition"] = rules
    else:
        out["definition_bytes"] = len(text)
    return out

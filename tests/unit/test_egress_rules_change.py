"""The egress rules of a running or paused sandbox, changed (20 Nov 2026).

POST /v1/sandboxes/{id}/action {"action": "egress_rules", "rules": [...]} replaces the sandbox's egress rules (source
`net`, kind `egress.connect`) in its owner process and its row: checked as a create checks metadata.rules, owner-scoped,
recorded in its event log (`api egress.rules`), atomic in its egress proxy (each connection decided on one list, the
open ones decided again), and refused with a code when it has no egress proxy (`no_egress_proxy`) or is not running or
paused (`invalid_state`)."""

import socket
import threading
import types

import pytest

from sandredu.common import context
from sandredu.db import api as db
from sandredu.shim import egress
from sandredu.shim import rules as rules_mod
from sandredu.shim.egress import EgressProxy
from sandredu.shim.rules import RuleSet
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

ACTION = "/v1/sandboxes/{}/action"


def _egress(rid, action="deny", host="^evil\\.example$"):
    return {"id": rid, "source": "net", "kind": "egress.connect", "action": action, "match": {"host": host}}


EXEC_RULE = {"id": "no-rm", "source": "api", "kind": "exec.request", "match": {"cmdline": "rm -rf"},
             "action": "deny"}


# -- the rule lists -----------------------------------------------------------------------------------------------

def test_only_the_egress_rules_are_replaced_and_in_their_place():
    star = {"id": "log-all", "action": "log"}                    # source and kind "*": it also sees connections
    spec = [star, _egress("a"), EXEC_RULE, _egress("b")]
    out = rules_mod.with_egress_rules(spec, [_egress("x"), _egress("y")])
    assert [r["id"] for r in out] == ["log-all", "x", "y", "no-rm"]
    assert [r["id"] for r in rules_mod.with_egress_rules([EXEC_RULE], [_egress("x")])] == ["no-rm", "x"]
    assert [r["id"] for r in rules_mod.with_egress_rules(spec, [])] == ["log-all", "no-rm"]
    assert spec[1]["id"] == "a"                                   # the list given is not changed


def test_an_egress_rules_list_is_checked_as_a_create_checks_rules_and_holds_egress_rules_only():
    assert rules_mod.check_egress_rules([_egress("a")]) == [_egress("a")]
    assert rules_mod.check_egress_rules([]) == []
    for bad in ({"rules": "x"}, ["x"], [EXEC_RULE], [{**_egress("a"), "source": "*"}],
                [{**_egress("a"), "kind": "egress.*"}], [{"id": "a", "action": "deny"}]):
        with pytest.raises((TypeError, ValueError)):
            rules_mod.check_egress_rules(bad)
    with pytest.raises(Exception):                               # re.error
        rules_mod.check_egress_rules([_egress("a", host="(")])
    with pytest.raises(ValueError):
        rules_mod.check_egress_rules([_egress("a", action="explode")])


def test_rule_fields_of_the_wrong_type_are_refused_when_the_list_loads():
    # a match that was not an object failed a create with a 500; a source that was not a string loaded, then raised
    # on every crossing it was asked about
    for bad in ({"id": "a", "action": "deny", "match": "evil"}, {"id": "a", "action": "deny", "source": 5},
                {"id": "a", "action": "deny", "match": {"host": 5}}):
        with pytest.raises(TypeError):
            RuleSet([bad])


def test_a_record_describes_a_list_and_carries_it_up_to_a_size():
    d = rules_mod.describe([_egress("a")], 4096)
    assert d["rules"] == ["a"] and d["count"] == 1 and len(d["sha256"]) == 64 and d["definition"] == [_egress("a")]
    big = rules_mod.describe([_egress("a")], 10)
    assert "definition" not in big and big["definition_bytes"] > 10 and big["sha256"] == d["sha256"]


# -- the egress proxy -----------------------------------------------------------------------------------------------

def _proxy(rules):
    log = []
    holder = {"rules": RuleSet(rules)}

    def log_event(src, kind, data):
        log.append((src, kind, dict(data)))
        return {"seq": len(log)}

    p = EgressProxy("ns-test", log_event=log_event,
                    decide=lambda data: holder["rules"].evaluate("net", "egress.connect", data), peek_timeout=0.05)
    return p, log, holder


def _through_proxy(monkeypatch, p, host_header=b"evil.example"):
    """A guest connection through the proxy to a local server: (guest socket, upstream socket, handler thread)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    monkeypatch.setattr(egress, "original_dst", lambda conn: ("127.0.0.1", port))
    monkeypatch.setattr(p, "_local", lambda ip, port: False)
    monkeypatch.setattr(p, "_check_name", lambda host, dst_ip, data: dst_ip)
    guest, inner = socket.socketpair()
    guest.sendall(b"GET / HTTP/1.1\r\nHost: " + host_header + b"\r\n\r\n")
    p._open = 1
    t = threading.Thread(target=p._handle_counted, args=(inner,), daemon=True)
    t.start()
    upstream, _ = srv.accept()
    srv.close()
    return guest, upstream, t


def test_a_change_closes_the_open_connections_the_new_rules_refuse(monkeypatch):
    p, log, holder = _proxy([])
    guest, upstream, t = _through_proxy(monkeypatch, p)
    try:
        assert upstream.recv(100).startswith(b"GET /")           # let through on the list before
        with p.decide_lock:
            holder["rules"] = RuleSet([_egress("no-evil")])
            out = p.recheck(41)
        assert out == {"open": 1, "closed": 1}
        t.join(5)
        assert not t.is_alive() and p._open == 0 and p._conns == {}
        assert guest.recv(10) == b""                             # the guest's side is closed
        deny = [d for s, k, d in log if k == "rule.deny"]
        assert deny and deny[0]["rule"] == "no-evil" and deny[0]["rules_seq"] == 41 and deny[0]["open"] is True
        assert deny[0]["seq"] == 1                               # its egress.connect
        assert [k for s, k, d in log][-1] == "egress.close"
    finally:
        guest.close()
        upstream.close()


def test_a_change_keeps_the_open_connections_the_new_rules_let_through(monkeypatch):
    p, log, holder = _proxy([_egress("no-evil")])
    guest, upstream, t = _through_proxy(monkeypatch, p, host_header=b"good.example")
    try:
        with p.decide_lock:
            holder["rules"] = RuleSet([_egress("no-evil"), _egress("no-other", host="^other$")])
            assert p.recheck(7) == {"open": 1, "closed": 0}
        guest.sendall(b"more")
        assert upstream.recv(100)
        assert not [k for s, k, d in log if k == "rule.deny"]
    finally:
        guest.close()
        upstream.close()
        t.join(5)


def test_a_connection_refused_while_it_connected_upstream_is_not_spliced(monkeypatch):
    p, log, holder = _proxy([])
    real = socket.create_connection

    def create_connection(*a, **kw):
        up = real(*a, **kw)
        with p.decide_lock:                                     # a change lands while the proxy connects
            holder["rules"] = RuleSet([_egress("no-evil")])
            p.recheck(9)
        return up

    monkeypatch.setattr(egress.socket, "create_connection", create_connection)
    guest, upstream, t = _through_proxy(monkeypatch, p)
    try:
        t.join(5)
        assert not t.is_alive()
        assert upstream.recv(100) == b""                         # nothing reached the server
        kinds = [k for s, k, d in log]
        assert "rule.deny" in kinds and "egress.close" not in kinds
    finally:
        guest.close()
        upstream.close()


def test_each_connection_is_logged_and_decided_under_the_lock_a_change_takes(monkeypatch):
    held = []
    p, log, holder = _proxy([])

    def decide(data):
        got = []
        th = threading.Thread(target=lambda: got.append(p.decide_lock.acquire(blocking=False)))
        th.start()
        th.join()
        held.append(not got[0])
        return types.SimpleNamespace(allowed=False, action="deny", rule_id="r")

    p.decide = decide
    guest, inner = socket.socketpair()
    monkeypatch.setattr(egress, "original_dst", lambda conn: ("203.0.113.9", 443))
    monkeypatch.setattr(p, "_local", lambda ip, port: False)
    p._open = 1
    p._handle_counted(inner)
    guest.close()
    assert held == [True]


# -- the API action ---------------------------------------------------------------------------------------------------

def _template(stack):
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "vcpus": 1,
                                                            "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)


def _sandbox(stack, rules=None, proxy=True):
    st, body = call(stack["app"], "POST", "/v1/sandboxes",
                    {"template": "node", **({"metadata": {"rules": rules, "tag": "t1"}} if rules else {})})
    assert st == 201, body
    stack["app"].drain()
    sid = body["sandbox"]["id"]
    shim = stack["agent"].shims.clients[sid].shim
    if proxy:
        # what a sandbox on a network gets (Shim.start): a proxy deciding on the owner process's rules, not started
        shim.egress = EgressProxy("ns-test", log_event=lambda s, k, d: shim.log.append(s, k, d),
                                  decide=lambda data: shim.rules.evaluate("net", "egress.connect", data))
    return sid, shim


def _set(stack, sid, rules, **kw):
    return call(stack["app"], "POST", ACTION.format(sid), {"action": "egress_rules", "rules": rules}, **kw)


def _row(sid):
    return db.sandbox_get(context.get_admin_context(), sid)


def test_the_egress_rules_of_a_running_sandbox_are_replaced_in_its_owner_process_row_and_log(stack):
    _template(stack)
    sid, shim = _sandbox(stack, rules=[EXEC_RULE, _egress("old")])
    # the record and the swap under the proxy's decision lock, then the open connections decided again
    seen = {"held": None, "recheck": []}
    real_append, real_recheck = shim.log.append, shim.egress.recheck

    def append(source, kind, data=None, trust="host"):
        if kind == "egress.rules":
            got = []
            th = threading.Thread(target=lambda: got.append(shim.egress.decide_lock.acquire(blocking=False)))
            th.start()
            th.join()
            seen["held"] = not got[0]
        return real_append(source, kind, data, trust)

    shim.log.append = append
    shim.egress.recheck = lambda seq: seen["recheck"].append((seq, shim.rules.spec[-1]["id"])) or real_recheck(seq)
    st, body = _set(stack, sid, [_egress("new-1"), _egress("new-2", action="allow", host="^ok$")])
    assert st == 200, body
    r = body["result"]
    assert seen == {"held": True, "recheck": [(r["seq"], "new-2")]}
    assert r["egress_rules"] == ["new-1", "new-2"] and r["count"] == 2 and len(r["sha256"]) == 64
    assert r["connections"] == {"open": 0, "closed": 0} and "rules" not in r
    whole = [EXEC_RULE, _egress("new-1"), _egress("new-2", action="allow", host="^ok$")]
    assert body["sandbox"]["metadata"]["rules"] == whole and body["sandbox"]["metadata"]["tag"] == "t1"
    assert _row(sid)["metadata"]["rules"] == whole and _row(sid).get("resizing_at") is None
    assert shim.rules.spec == whole
    assert shim.rules.evaluate("net", "egress.connect", {"host": "evil.example"}).rule_id == "new-1"
    assert shim.rules.evaluate("api", "exec.request", {"cmdline": "rm -rf /"}).rule_id == "no-rm"
    rec = [e for e in shim.events() if e["kind"] == "egress.rules"]
    assert len(rec) == 1 and rec[0]["source"] == "api" and rec[0]["seq"] == r["seq"]
    d = rec[0]["data"]
    assert d["rules"] == ["new-1", "new-2"] and d["definition"][0]["id"] == "new-1"
    assert d["previous"]["rules"] == ["old"] and d["by"] == {"user_id": "alice", "project_id": "p1"}
    # an empty list removes them, the other rules stay
    st, body = _set(stack, sid, [])
    assert st == 200 and body["sandbox"]["metadata"]["rules"] == [EXEC_RULE] and shim.rules.spec == [EXEC_RULE]


def test_a_paused_sandbox_takes_them_and_stays_paused(stack):
    _template(stack)
    sid, shim = _sandbox(stack)
    assert call(stack["app"], "POST", ACTION.format(sid), {"action": "pause"})[0] == 200
    st, body = _set(stack, sid, [_egress("a")])
    assert st == 200, body
    assert shim.state == "paused" and _row(sid)["status"] == "paused"
    assert _row(sid)["metadata"]["rules"] == [_egress("a")]


def test_a_sandbox_without_an_egress_proxy_is_refused_with_its_code_and_nothing_changes(stack):
    _template(stack)
    sid, shim = _sandbox(stack, rules=[_egress("old")], proxy=False)
    st, body = _set(stack, sid, [_egress("new")])
    assert st == 409 and body["errors"][0]["code"] == "no_egress_proxy", body
    assert _row(sid)["metadata"]["rules"] == [_egress("old")] and shim.rules.spec == [_egress("old")]
    assert _row(sid).get("resizing_at") is None                  # the take is given back
    assert not [e for e in shim.events() if e["kind"] == "egress.rules"]


def test_a_sandbox_that_is_not_running_or_paused_is_refused_with_its_code(stack):
    _template(stack)
    sid, shim = _sandbox(stack)
    db.sandbox_update(context.get_admin_context(), sid, {"status": "suspended"})
    st, body = _set(stack, sid, [_egress("a")])
    assert st == 409 and body["errors"][0]["code"] == "invalid_state", body
    # its owner process says so as well, when the row lags behind it
    db.sandbox_update(context.get_admin_context(), sid, {"status": "running"})
    shim.state = "suspended"
    st, body = _set(stack, sid, [_egress("a")])
    assert st == 409 and body["errors"][0]["code"] == "invalid_state", body
    shim.state = "running"
    assert shim.rules.spec == []


def test_another_change_under_way_is_refused_with_its_code(stack):
    _template(stack)
    sid, _shim = _sandbox(stack)
    import datetime
    taken = db.sandbox_take_resize(context.get_admin_context(), sid,
                                   stale_before=datetime.datetime(2000, 1, 1), statuses=("running",))
    assert taken is not None
    st, body = _set(stack, sid, [_egress("a")])
    assert st == 409 and body["errors"][0]["code"] == "in_progress", body


def test_the_list_is_checked_as_a_create_checks_rules_before_anything_changes(stack):
    _template(stack)
    sid, shim = _sandbox(stack, rules=[_egress("old")])
    for bad in (None, "x", ["x"], [EXEC_RULE], [_egress("a", host="(")], [{**_egress("a"), "match": "evil"}],
                [{**_egress("a"), "source": "*"}], [_egress("a", action="explode")]):
        body = {"action": "egress_rules"} if bad is None else {"action": "egress_rules", "rules": bad}
        st, out = call(stack["app"], "POST", ACTION.format(sid), body)
        assert st == 400, (bad, out)
    assert shim.rules.spec == [_egress("old")] and _row(sid)["metadata"]["rules"] == [_egress("old")]
    # the create's own check: a match that is not an object is a 400 there too (it was a 500)
    st, out = call(stack["app"], "POST", "/v1/sandboxes",
                   {"template": "node", "metadata": {"rules": [{"id": "a", "action": "deny", "match": "x"}]}})
    assert st == 400, out


def test_it_is_owner_scoped(stack):
    _template(stack)
    sid, shim = _sandbox(stack)
    assert _set(stack, sid, [_egress("a")], project="p2")[0] == 404
    assert _set(stack, sid, [_egress("a")], roles="reader")[0] == 403
    assert shim.rules.spec == []


def test_an_owner_process_or_agent_from_before_it_answers_409_unsupported(stack, monkeypatch):
    _template(stack)
    sid, shim = _sandbox(stack)
    from sandredu.shim import server as shim_server
    real = shim_server.dispatch

    def old_dispatch(s, req, on_destroy):
        if req.get("op") == "egress_rules":
            raise ValueError("unknown op 'egress_rules'")
        return real(s, req, on_destroy)

    monkeypatch.setattr(shim_server, "dispatch", old_dispatch)
    st, body = _set(stack, sid, [_egress("a")])
    assert st == 409 and body["errors"][0]["code"] == "unsupported", body
    monkeypatch.setattr(shim_server, "dispatch", real)
    agent = stack["agent"]
    real_action = agent.action

    def old_action(ctx, sandbox_id, action, **kw):
        if action not in ("pause", "resume", "suspend", "status"):
            raise ValueError(action)
        return real_action(ctx, sandbox_id, action, **kw)

    monkeypatch.setattr(agent, "action", old_action)
    st, body = _set(stack, sid, [_egress("a")])
    assert st == 409 and body["errors"][0]["code"] == "unsupported", body
    assert _row(sid).get("resizing_at") is None and shim.rules.spec == []

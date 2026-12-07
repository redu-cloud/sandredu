"""The direct command endpoint (docs/direct.md, 2 Dec 2026): a sandbox's owner process serves POST /exec to the holder
of its token, on a network of its owner's, so that a command runs without the API.

What is checked here:
  - only the token's holder runs anything, and the token is checked from the request's head before any body is read;
  - the body is the API's (argv or command, stdin, cwd, env, timeout_ms), checked as the API checks it;
  - the answer is the API's; a kept connection serves request after request;
  - the owner process's refusals become answers a client can act on;
  - the security review of 2 Dec 2026: bounded heads, a deadline per request, connections capped per client, every
    connection ended when the endpoint stops, a replaced endpoint refusing, nothing on stderr, never outside a
    namespace, the guest refused its own endpoint by the egress proxy, endpoints stopped when the setting changes;
  - the namespace's rule delivers the port to the owner process before the guest's DNAT, only when it is set;
  - the agent makes a token only when the API asks, for a VM whose namespace has the rule, never on the cloud's
    sandbox network; the API asks only on the project's own network and only for a caller that may run commands.
"""
import http.client
import json
import socket
import threading
import time
import types

import pytest

from sandredu.agent import manager as agent_manager
from sandredu.agent import network
from sandredu.conf import CONF
from sandredu.shim import core
from sandredu.shim import direct

TOKEN = "t" * 43


class FakeShim:
    def __init__(self):
        self.calls = []
        self.changes = []
        self.fail = None
        self.block = None
        self.out = b"hello\n"

    def exec(self, argv, env=None, cwd=None, stdin=None, timeout_ms=None, request_id=None, via=None, endpoint=None):
        self.calls.append({"argv": argv, "env": env, "cwd": cwd, "stdin": stdin, "timeout_ms": timeout_ms,
                           "request_id": request_id, "via": via, "endpoint": endpoint})
        if self.block is not None:
            self.block.wait(5)
        if self.fail is not None:
            raise self.fail
        return {"exit_code": 0, "signal": None, "stdout": self.out, "stderr": b"", "duration_us": 1500,
                "host_round_trip_ms": 0.9}

    def direct_change(self, op, client, endpoint):
        self.changes.append((op, client))
        return {"state": "paused" if op == "pause" else "running", "already": False, "direct_n": len(self.changes),
                "timings": {"lock_ms": 0.01}}


def _start(shim, **kw):
    return direct.DirectEndpoint(shim, None, 0, TOKEN, max_output_bytes=8, default_timeout_ms=30000,
                                 max_timeout_ms=60000, **kw).start("127.0.0.1", allow_here=True)


@pytest.fixture
def ep():
    shim = FakeShim()
    e = _start(shim)
    yield e, shim
    e.stop()


def _post(conn, body, token=TOKEN, path="/exec", scheme="Bearer", extra=None):
    data = json.dumps(body).encode() if not isinstance(body, bytes) else body
    headers = {"Content-Type": "application/json", "Content-Length": str(len(data)), **(extra or {})}
    if token is not None:
        headers["Authorization"] = f"{scheme} {token}"
    conn.request("POST", path, body=data, headers=headers)
    r = conn.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def _conn(e):
    host, port = e.address
    return http.client.HTTPConnection(host, port, timeout=5)


def _raw(e):
    s = socket.create_connection(e.address, timeout=5)
    return s


def _read_all(s, limit_s=3.0):
    """Everything the server sends until it closes (b"" if it closed with nothing)."""
    s.settimeout(limit_s)
    out = b""
    try:
        while True:
            d = s.recv(65536)
            if not d:
                return out
            out += d
    except (socket.timeout, ConnectionResetError):
        return out + b"<no close>"


def test_only_the_tokens_holder_runs_anything(ep):
    e, shim = ep
    for token, scheme in ((None, "Bearer"), ("wrong" * 9, "Bearer"), (TOKEN[:-1], "Bearer"), (TOKEN, "Basic")):
        status, body = _post(_conn(e), {"argv": ["true"]}, token=token, scheme=scheme)
        assert status == 401 and body["error"]["code"] == "unauthorized"
    assert shim.calls == []
    status, body = _post(_conn(e), {"argv": ["true"]})                 # POSITIVE CONTROL
    assert status == 200 and len(shim.calls) == 1
    assert shim.calls[0]["via"] == {"via": "direct", "client": "127.0.0.1"}   # the event log names the client


def test_a_wrong_token_is_answered_before_any_body_is_read(ep):
    e, shim = ep
    s = _raw(e)
    # a head promising 1 MiB of body, and no body at all: the answer comes, and the connection closes
    s.sendall(b"POST /exec HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + b"w" * 43
              + b"\r\nContent-Length: 1048576\r\n\r\n")
    got = _read_all(s)
    assert got.startswith(b"HTTP/1.1 401 ") and b"Connection: close" in got and not got.endswith(b"<no close>")
    assert shim.calls == []


def test_the_body_and_the_answer_are_the_apis(ep):
    e, shim = ep
    c = _conn(e)
    status, body = _post(c, {"argv": ["echo", "hello"], "cwd": "/tmp", "env": {"A": "1"}, "stdin": "in",
                             "timeout_ms": 5000})
    assert status == 200
    call = shim.calls[-1]
    assert (call["argv"], call["env"], call["cwd"], call["stdin"], call["timeout_ms"]) == \
        (["echo", "hello"], {"A": "1"}, "/tmp", b"in", 5000)
    assert call["request_id"].startswith("direct-")
    assert body["exit_code"] == 0 and body["signal"] is None and body["stderr"] == ""
    assert body["stdout"] == "hello\n" and body["stdout_truncated"] is False and body["duration_ms"] == 1.5
    shim.out = b"0123456789abcdef"                                     # past max_output_bytes (8)
    status, body = _post(c, {"command": "echo x"})
    assert shim.calls[-1]["argv"] == ["/bin/sh", "-c", "echo x"] and shim.calls[-1]["timeout_ms"] == 30000
    assert body["stdout"] == "01234567" and body["stdout_truncated"] is True


@pytest.mark.parametrize("bad", [{}, {"argv": []}, {"argv": "true"}, {"argv": [1]}, {"command": ""},
                                 {"argv": ["a\x00b"]}, {"command": "x\x00"},
                                 {"argv": ["true"], "stdin": 5}, {"argv": ["true"], "cwd": 1},
                                 {"argv": ["true"], "cwd": "/a\x00"},
                                 {"argv": ["true"], "env": {"1A": "x"}}, {"argv": ["true"], "env": {"A": 1}},
                                 {"argv": ["true"], "env": {"A": "x\x00y"}},
                                 {"argv": ["true"], "env": {"A": "x" * (64 * 1024)}},
                                 {"argv": ["true"], "timeout_ms": 0}, {"argv": ["true"], "timeout_ms": 60001},
                                 {"argv": ["true"], "timeout_ms": True}, b"not json", b"[1]"])
def test_a_body_the_api_would_refuse_is_refused_and_nothing_runs(ep, bad):
    e, shim = ep
    status, body = _post(_conn(e), bad)
    assert status == 400 and body["error"]["code"] == "invalid_request"
    assert shim.calls == []


def test_one_kept_connection_serves_request_after_request(ep):
    e, shim = ep
    c = _conn(e)
    for _ in range(5):
        assert _post(c, {"argv": ["true"]})[0] == 200
        sock = c.sock
    assert sock is not None and c.sock is sock     # http.client reconnects only when the server closed
    assert len(shim.calls) == 5


def test_expect_100_continue_is_answered_after_the_token(ep):
    e, shim = ep
    s = _raw(e)
    body = json.dumps({"argv": ["true"]}).encode()
    s.sendall(b"POST /exec HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + TOKEN.encode()
              + b"\r\nExpect: 100-continue\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n")
    s.settimeout(3)
    assert s.recv(64).startswith(b"HTTP/1.1 100 Continue")
    s.sendall(body)
    assert s.recv(4096).startswith(b"HTTP/1.1 200 ")
    s.close()


@pytest.mark.parametrize("err,status,code", [
    (core.Suspended("x"), 409, "sandbox_suspended"),
    (core.Saved("x"), 503, "sandbox_saved"),
    (core.InvalidState("x"), 409, "sandbox_not_running"),
    (core.Denied("r1", "no curl here"), 403, "denied_by_rule"),
    (core.Busy("x"), 429, "busy"),
    (RuntimeError("secret detail"), 500, "internal"),
])
def test_the_owner_processs_refusals_become_answers(ep, err, status, code):
    e, shim = ep
    shim.fail = err
    got, body = _post(_conn(e), {"argv": ["true"]})
    assert (got, body["error"]["code"]) == (status, code)
    assert "secret detail" not in json.dumps(body)
    if code == "denied_by_rule":
        assert body["error"]["message"] == "no curl here"


def test_more_commands_than_its_slots_answer_busy(ep):
    e, shim = ep
    e.slots = threading.BoundedSemaphore(1)
    shim.block = threading.Event()
    first = threading.Thread(target=lambda: _post(_conn(e), {"argv": ["sleep"]}), daemon=True)
    first.start()
    deadline = time.time() + 5
    while not shim.calls and time.time() < deadline:
        time.sleep(0.01)
    status, body = _post(_conn(e), {"argv": ["true"]})
    shim.block.set()
    first.join(5)
    assert status == 429 and body["error"]["code"] == "busy"
    assert len(shim.calls) == 1


def test_only_post_exec_is_served(ep):
    e, shim = ep
    assert _post(_conn(e), {"argv": ["true"]}, path="/run")[0] == 404
    c = _conn(e)
    c.request("GET", "/exec")
    r = c.getresponse()
    assert r.status == 405 and json.loads(r.read())["error"]["code"] == "method_not_allowed"
    assert shim.calls == []


# -- the security review of 2 Dec 2026 --------------------------------------------------------------------------------
def test_a_head_too_large_or_with_too_many_lines_is_refused(ep):
    e, shim = ep
    s = _raw(e)
    s.sendall(b"POST /exec HTTP/1.1\r\nX: " + b"a" * (direct.MAX_HEAD_BYTES + 10))
    got = _read_all(s)
    assert got.startswith(b"HTTP/1.1 431 ") and not got.endswith(b"<no close>")
    s = _raw(e)
    many = b"".join(b"X-%d: 1\r\n" % i for i in range(direct.MAX_HEADERS + 1))
    s.sendall(b"POST /exec HTTP/1.1\r\n" + many + b"\r\n")
    assert _read_all(s).startswith(b"HTTP/1.1 431 ")
    assert shim.calls == []


def test_a_request_trickled_past_its_deadline_is_dropped(ep, monkeypatch):
    e, shim = ep
    monkeypatch.setattr(direct, "REQUEST_S", 0.3)
    s = _raw(e)
    s.sendall(b"POST /exec HTTP/1.1\r\n")            # the head's first bytes, and nothing more
    t0 = time.monotonic()
    got = _read_all(s, limit_s=3)
    assert not got.endswith(b"<no close>") and time.monotonic() - t0 < 2      # closed by the server, soon
    assert shim.calls == []


def test_one_client_holds_at_most_its_share_of_connections(ep):
    e, shim = ep
    held = [_raw(e) for _ in range(direct.MAX_PER_CLIENT)]
    time.sleep(0.2)
    extra = _raw(e)
    assert _read_all(extra, limit_s=2) == b""                          # closed at once, with nothing said
    for s in held:
        s.close()
    time.sleep(0.2)
    assert _post(_conn(e), {"argv": ["true"]})[0] == 200               # POSITIVE CONTROL: room again


def test_stopping_ends_every_open_connection(ep):
    e, shim = ep
    c = _conn(e)
    assert _post(c, {"argv": ["true"]})[0] == 200
    e.stop()
    with pytest.raises((ConnectionError, OSError, http.client.HTTPException)):
        _post(c, {"argv": ["true"]})
    assert len(shim.calls) == 1


def test_an_endpoint_that_is_no_longer_current_refuses():
    shim = FakeShim()
    current = [True]
    e = _start(shim, current=lambda: current[0])
    try:
        c = _conn(e)
        assert _post(c, {"argv": ["true"]})[0] == 200
        current[0] = False
        assert _post(_conn(e), {"argv": ["true"]})[0] == 401
        assert len(shim.calls) == 1
    finally:
        e.stop()


def test_nothing_reaches_stderr_when_clients_misbehave(ep, capfd, monkeypatch):
    """An exception that left a connection's thread would print its traceback to the owner process's stderr, its log
    file with no cap (review finding 2): none may, whatever the client does."""
    e, shim = ep
    escaped = []
    monkeypatch.setattr(threading, "excepthook", lambda args: escaped.append(args.exc_type))
    for _ in range(5):
        s = _raw(e)
        s.sendall(b"POST /exec HTTP/1.1\r\nContent-Length: 10\r\n")
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")   # reset on close
        s.close()
    for raw in (b"GARBAGE\r\n\r\n", b"POST /exec HTTP/1.1\r\nbad header\r\n\r\n"):
        s = _raw(e)
        s.sendall(raw)
        _read_all(s)
    time.sleep(0.3)
    assert escaped == [] and capfd.readouterr().err == ""


def test_an_endpoint_is_never_made_outside_a_namespace():
    with pytest.raises(ValueError):
        direct.DirectEndpoint(FakeShim(), None, 0, TOKEN).start("127.0.0.1")
    with pytest.raises(ValueError):
        direct.DirectEndpoint(FakeShim(), "sbx-x", 0, "short")


def test_the_egress_proxy_refuses_the_guest_its_own_endpoint():
    from sandredu.shim.egress import EgressProxy

    p = EgressProxy("sbx-test", lambda *a, **k: {}, lambda d: None)
    assert p._local("10.1.1.23", 49983) is False or p._on_host(__import__("ipaddress").ip_address("10.1.1.23"))
    p.refuse_pair("10.1.1.23", 49983)
    assert p._local("10.1.1.23", 49983) is True
    p.unrefuse_port(49983)
    assert ("10.1.1.23", 49983) not in p._refused_pairs


def test_a_new_egress_proxy_refuses_the_guest_its_own_endpoint_again(monkeypatch):
    """A failed save restarts the egress proxy (Shim._start_egress) while the endpoint runs on: the new proxy keeps the
    refusal (review of f388f72, new item 2). The endpoint stands on a project address (a loopback one is refused
    anyway, which would hide a missing refusal)."""
    import ipaddress

    from sandredu.shim import egress as egress_mod

    monkeypatch.setattr(egress_mod.EgressProxy, "start", lambda self: None)
    ep = types.SimpleNamespace(address=("10.1.1.23", 49983), port=49983)
    owner = types.SimpleNamespace(netns="sbx-test", egress_port=15001, _log_net=lambda *a, **k: {},
                                  rules=types.SimpleNamespace(evaluate=lambda *a: None), _end_itself=lambda r: None,
                                  egress_deny=[], egress_own=[], egress_host_allow=[], direct=ep, egress=None)
    core.Shim._start_egress(owner)
    assert not owner.egress._on_host(ipaddress.ip_address("10.1.1.23"))   # not one of this machine's own addresses
    assert owner.egress._local("10.1.1.23", 49983) is True
    owner.direct = None                                                     # POSITIVE CONTROL: no endpoint, no refusal
    core.Shim._start_egress(owner)
    assert owner.egress._local("10.1.1.23", 49983) is False


def test_a_stop_that_comes_while_the_socket_is_made_leaves_nothing_open():
    e = direct.DirectEndpoint(FakeShim(), None, 0, TOKEN)
    e.stopped.set()
    e.start("127.0.0.1", allow_here=True)
    assert e._sock is None and e.address == ("", 0)


def test_a_claim_or_the_agents_op_stops_the_endpoint_and_lifts_the_proxys_refusal():
    from sandredu.shim.egress import EgressProxy

    shim = FakeShim()
    e = _start(shim)
    p = EgressProxy("sbx-test", lambda *a, **k: {}, lambda d: None)
    p.refuse_pair("10.1.1.23", e.port)
    logged = []
    owner = types.SimpleNamespace(direct=e, egress=p, log=types.SimpleNamespace(append=lambda *a: logged.append(a)),
                                  _lock=threading.RLock(), _prebound=None)
    owner._direct_stop = lambda: core.Shim._direct_stop(owner)
    owner._prebound_drop = lambda: core.Shim._prebound_drop(owner)
    assert core.Shim.direct_stop(owner, reason="setting") == {"stopped": True}
    assert owner.direct is None and e.stopped.is_set() and not p._refused_pairs
    assert logged == [("engine", "direct.stopped", {"reason": "setting"})]
    assert core.Shim.direct_stop(owner) == {"stopped": False}           # nothing left to stop


# -- the namespace's rule ---------------------------------------------------------------------------------------------
def test_the_port_reaches_the_owner_process_before_the_guests_dnat_only_when_set():
    rules = network.nft_rules("sb123", "10.1.1.23", None, direct_port=49983)
    accept = rules.index('  iifname "sb123" ip daddr 10.1.1.23 tcp dport 49983 accept')
    dnat = rules.index(f'  iifname "sb123" ip daddr 10.1.1.23 dnat to {network.GUEST_IP}')
    assert accept < dnat
    off = network.nft_rules("sb123", "10.1.1.23", None)                # POSITIVE CONTROL: unset, no such rule
    assert not any("dport 49983" in r for r in off) and off.count(rules[dnat]) == 1


def test_a_peers_endpoint_on_the_own_subnet_is_forwarded_and_the_guests_own_dropped():
    """3 Dec 2026: through the egress proxy a new connection to another sandbox's endpoint cost 5 to 9 ms and every
    command a relay each way; with the port and the subnet, the guest's TCP to that port on its own subnet is forwarded
    (before the proxy's redirect), and to its own endpoint dropped."""
    rules = network.nft_rules("sb123", "10.1.1.23", None, direct_port=49983, own_cidr="10.1.1.0/24")
    fwd = rules.index(f'  iifname "{network.TAP}" ip daddr 10.1.1.0/24 tcp dport 49983 accept')
    redirect = next(i for i, r in enumerate(rules) if "redirect to :" in r)
    assert fwd < redirect
    assert f'  iifname "{network.TAP}" oifname "sb123" ip daddr 10.1.1.0/24 tcp dport 49983 accept' in rules
    assert f'  iifname "{network.TAP}" tcp dport 49983 drop' in rules
    for other in (network.nft_rules("sb123", "10.1.1.23", None, direct_port=49983),           # no subnet given
                  network.nft_rules("sb123", "10.1.1.23", None, own_cidr="10.1.1.0/24")):    # no port
        assert not any("10.1.1.0/24 tcp dport" in r for r in other)
        assert f'  iifname "{network.TAP}" tcp dport 49983 drop' not in other and " chain input {" not in "".join(other)


# -- the agent's token, its sweep and the claim's answer ---------------------------------------------------------------
ASKED = {"max_output_bytes": 4096, "default_timeout_ms": 1000, "max_timeout_ms": 2000}


def _agent(handle):
    a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
    a.netinfo = {"sb-1": handle}
    return a


def _handle(**kw):
    base = dict(ip="10.1.1.23", network_id="net-own", project_id="p1", direct_port=49983)
    base.update(kw)
    return types.SimpleNamespace(**base)


@pytest.fixture
def port_on():
    CONF.set_override("direct_port", 49983, group="agent")
    CONF.set_override("sandbox_network_id", "net-shared", group="neutron")
    yield
    CONF.clear_override("direct_port", group="agent")
    CONF.clear_override("sandbox_network_id", group="neutron")


def test_the_agent_makes_a_token_only_when_asked_for_a_namespace_with_the_ports_rule(port_on):
    got = _agent(_handle())._direct_for("sb-1", ASKED)
    assert got["port"] == 49983 and len(got["token"]) >= 32 and got["address"] == "10.1.1.23"
    assert (got["max_output_bytes"], got["default_timeout_ms"], got["max_timeout_ms"]) == (4096, 1000, 2000)
    assert got["token"] != _agent(_handle())._direct_for("sb-1", ASKED)["token"]   # a new one each claim
    assert _agent(_handle())._direct_for("sb-1", None) is None                     # the API did not ask
    assert _agent(_handle(direct_port=0))._direct_for("sb-1", ASKED) is None        # made before the setting
    assert _agent(_handle(network_id="net-shared"))._direct_for("sb-1", ASKED) is None
    assert _agent(_handle(ip=None))._direct_for("sb-1", ASKED) is None
    assert _agent(None)._direct_for("sb-1", ASKED) is None
    CONF.set_override("direct_port", CONF.agent.egress_port, group="agent")       # never the egress proxy's port
    assert _agent(_handle(direct_port=CONF.agent.egress_port))._direct_for("sb-1", ASKED) is None
    CONF.set_override("direct_port", 0, group="agent")
    assert _agent(_handle(direct_port=0))._direct_for("sb-1", ASKED) is None        # off


def test_the_agent_hands_on_an_address_and_token_only_when_the_endpoint_started():
    a = _agent(_handle())
    want = {"port": 49983, "token": TOKEN}
    started = a._direct_answer("sb-1", {"state": "running", "direct": {"port": 49983}}, want)
    assert started["direct"] == {"address": "10.1.1.23:49983", "token": TOKEN, "ops": ["exec"]}
    for answer in ({"state": "running"}, {"state": "running", "direct": {"port": 1}}):
        assert "direct" not in a._direct_answer("sb-1", answer, want)
    assert "direct" not in a._direct_answer("sb-1", {"state": "running", "direct": {"port": 49983}}, None)


def test_the_agents_start_stops_endpoints_the_setting_no_longer_names(port_on):
    asked = []

    class Client:
        def __init__(self, sid):
            self.sid = sid

        def call(self, op, **kw):
            asked.append((self.sid, op))
            if op == "status":
                return {"direct_port": {"a": 49983, "b": 1234, "c": 0}[self.sid]}
            return {"stopped": True}
    a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
    a.shims = types.SimpleNamespace(live=lambda: ["a", "b", "c"])
    a._shim = Client
    assert a._direct_sweep() == 1                                       # b: another port
    assert ("b", "direct_stop") in asked and ("a", "direct_stop") not in asked
    asked.clear()
    CONF.set_override("direct_port", 0, group="agent")                 # switched off: every endpoint goes
    assert a._direct_sweep() == 2
    assert {s for s, op in asked if op == "direct_stop"} == {"a", "b"}


# -- the whole create path: the API's answer carries the endpoint, and only that answer ------------------------------
from tests.unit.test_api_flow import call, stack  # noqa: E402,F401  (fixture reused)
from tests.unit.test_network_integration import NET, neutron  # noqa: E402,F401  (fixture reused)
from tests.unit.test_warm_networks_claim import wstack  # noqa: E402,F401  (fixture reused)
from tests.unit.test_warm_networks_preplugged import _wait_preplugged, pstack  # noqa: E402,F401


def _quiet(timeout=10.0):
    """No warm VM still being built (the planner's and the refills' writes): the test database is SQLite, whose one
    writer at a time otherwise fails a create under the full suite's load ("database is locked")."""
    from sandredu.common import context
    from sandredu.db import api as db

    t0 = time.time()
    while time.time() - t0 < timeout:
        if not db.sandbox_list(context.get_admin_context(), statuses=["building"], include_warm=True):
            time.sleep(0.05)
            return
        time.sleep(0.02)


def test_a_create_on_its_owners_network_hands_out_the_endpoint_once(pstack, neutron, monkeypatch, tmp_path):  # noqa: F811
    from sandredu.common import context, hoststate, policy
    from sandredu.db import api as db

    app, agent = pstack["app"], pstack["agent"]
    CONF.set_override("direct_port", 49983, group="agent")
    agent.report()                                    # the host now reports its direct port
    hoststate._ROWS.clear()
    neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": False}
    # the fake network marks a namespace as NetworkManager does: the port's rule on a network of the owner's
    for name in ("prepare", "attach"):
        made = getattr(agent.network, name)

        def marked(*a, _made=made, **kw):
            h = _made(*a, **kw)
            h.direct_port = CONF.agent.direct_port if h.network_id != "shared-net" else 0
            return h
        monkeypatch.setattr(agent.network, name, marked)
    bound = []

    def listen_here(netns, port, host):              # no namespaces here: the test's own, an unused port
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(16)
        bound.append(s.getsockname())
        return s
    monkeypatch.setattr(direct, "listen_in", listen_here)
    prebound = []

    def bind_here(netns, port, host):                # bound ahead at a warm start (S3 M1): not listening
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        prebound.append((port, host, s.getsockname()))
        return s
    monkeypatch.setattr(direct, "bind_in", bind_here)
    try:
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"],
                                                       "direct": True})
        assert st == 201, body
        sb = body["sandbox"]
        d = sb["direct"]
        assert d["address"] == "203.0.113.9:49983" and len(d["token"]) >= 32
        # a VM moved onto the network (attach_network) makes its socket at the claim: nothing was bound ahead for it,
        # nor for any warm VM on the cloud's sandbox network
        assert "direct_prebound" not in sb["timings"]["shim"] and prebound == []
        # the token handed out is the one the endpoint takes, and a command runs through it
        c = http.client.HTTPConnection(*bound[-1], timeout=5)
        assert _post(c, {"argv": ["true"]}, token="x" * 43)[0] == 401
        status, out = _post(http.client.HTTPConnection(*bound[-1], timeout=5), {"argv": ["true"]}, token=d["token"])
        assert status == 200 and "exit_code" in out
        # never stored, never in a later read
        row = db.sandbox_get(context.get_admin_context(), sb["id"])
        assert d["token"] not in json.dumps(row, default=str)
        st, got = call(app, "GET", f"/v1/sandboxes/{sb['id']}")
        assert st == 200 and "direct" not in got["sandbox"] and d["token"] not in json.dumps(got)
        # a VM already on the network (the planner's, [seam] warm_on_networks) carries it too
        assert pstack["conductor"].plan_warm()["created"] >= 2
        _wait_preplugged(2)
        _quiet()
        st, pre = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"],
                                                      "direct": True})
        assert st == 201 and pre["sandbox"]["timings"]["preplugged"] is True
        assert pre["sandbox"]["direct"]["address"].endswith(":49983") and pre["sandbox"]["direct"]["token"] != d["token"]
        # its owner process bound the socket when the VM started, on its address and the port, and the claim listened
        # on that socket with the claim's own token (S3 M1)
        assert pre["sandbox"]["timings"]["shim"]["direct_prebound"] is True
        host = pre["sandbox"]["direct"]["address"].rsplit(":", 1)[0]
        at = agent.shims.client(pre["sandbox"]["id"]).shim.direct.address
        assert (49983, host, at) in prebound and all(p == 49983 for p, _, _ in prebound)
        status, out = _post(http.client.HTTPConnection(*at, timeout=5), {"argv": ["true"]},
                            token=pre["sandbox"]["direct"]["token"])
        assert status == 200 and "exit_code" in out
        assert _post(http.client.HTTPConnection(*at, timeout=5), {"argv": ["true"]}, token=d["token"])[0] == 401
        # the same path, a create that did not ask: none (no endpoint runs for a caller that never uses it)
        _wait_preplugged(1)
        _quiet()
        st, unasked = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET,
                                                          "security_groups": ["web"]})
        assert st == 201 and unasked["sandbox"]["timings"]["preplugged"] is True
        assert "direct" not in unasked["sandbox"]
        assert pstack["conductor"].plan_warm() is not None
        # the same path, on a network the project shares with others: none (its addresses are not the project's)
        neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": True}
        _wait_preplugged(1)
        _quiet()
        st, shared = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET,
                                                         "security_groups": ["web"], "direct": True})
        assert st == 201 and shared["sandbox"]["timings"]["preplugged"] is True
        assert "direct" not in shared["sandbox"]
        neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": False}
        # a caller that may not run commands gets none on that same path, though its create succeeds
        assert pstack["conductor"].plan_warm() is not None
        _wait_preplugged(1)
        rules = tmp_path / "policy.yaml"
        rules.write_text('"sandredu:sandbox:exec": "!"\n')
        policy.get_enforcer()
        CONF.set_override("policy_file", str(rules), group="oslo_policy")
        policy.reset()
        try:
            _quiet()
            st, denied = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET,
                                                             "security_groups": ["web"], "direct": True})
            assert st == 201, denied
            assert denied["sandbox"]["timings"]["preplugged"] is True     # the same path as the one above
            assert "direct" not in denied["sandbox"]
        finally:
            CONF.clear_override("policy_file", group="oslo_policy")
            policy.reset()
        # on the cloud's sandbox network: none
        _quiet()
        st, plain = call(app, "POST", "/v1/sandboxes", {"template": "g", "direct": True})
        assert st == 201 and "direct" not in plain["sandbox"]
    finally:
        CONF.clear_override("direct_port", group="agent")


# -- the address announced (gratuitous ARP), 3 Dec 2026 -----------------------------------------------------------------
def test_the_announcement_is_an_arp_request_for_its_own_address_to_everyone():
    f = network.garp_frame("10.1.1.35", "fa:16:3e:c8:1f:3f")
    mac = bytes.fromhex("fa163ec81f3f")
    ip = bytes([10, 1, 1, 35])
    assert len(f) == 60
    assert f[0:6] == b"\xff" * 6 and f[6:12] == mac and f[12:14] == b"\x08\x06"
    assert f[14:22] == bytes([0, 1, 8, 0, 6, 4, 0, 1])                  # Ethernet, IPv4, 6, 4, request
    assert f[22:28] == mac and f[28:32] == ip and f[32:38] == b"\x00" * 6 and f[38:42] == ip
    with pytest.raises(ValueError):
        network.garp_frame("10.1.1.35", "fa:16:3e")


def test_a_claimed_vm_on_its_owners_network_announces_its_address(port_on, monkeypatch):
    said = []
    monkeypatch.setattr(network, "announce", lambda ns, dev, ip, mac: said.append((ns, dev, ip, mac)))
    a = _agent(types.SimpleNamespace(netns="sbx-x", ovs_port="sp1", ip="10.1.1.35", mac="fa:16:3e:c8:1f:3f",
                                     network_id="net-own"))
    a._announce_claimed("sb-1")
    assert said == [("sbx-x", "sp1", "10.1.1.35", "fa:16:3e:c8:1f:3f")]
    said.clear()
    for h in (types.SimpleNamespace(netns="sbx-x", ovs_port="sp1", ip="10.1.1.35", mac="m", network_id="net-shared"),
              types.SimpleNamespace(netns="sbx-x", ovs_port=None, ip="10.1.1.35", mac="m", network_id="net-own"), None):
        _agent(h)._announce_claimed("sb-1")
    assert said == []                                       # the cloud's sandbox network, no port, no handle: none


# -- POST /pause and POST /resume at the endpoint (docs/direct-pause-resume.md, section 5) ---------------------------
def test_the_endpoint_serves_exec_pause_and_resume_and_nothing_else(ep):
    e, shim = ep
    for path in ("/pause", "/resume"):
        st, body = _post(_conn(e), b"", path=path)
        assert st == 200 and body["direct_n"] >= 1 and "direct_total_ms" in body["timings"]
    assert [op for op, _ in shim.changes] == ["pause", "resume"] and shim.changes[0][1] == "127.0.0.1"
    for path in ("/suspend", "/pause/", "/resume?x=1", "/v1/pause"):
        s = _raw(e)
        s.sendall(f"POST {path} HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: 0\r\n\r\n".encode())
        got = _read_all(s)
        assert got.startswith(b"HTTP/1.1 404 ") and b"Connection: close" in got and not got.endswith(b"<no close>")
    s = _raw(e)
    s.sendall(f"GET /pause HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: 0\r\n\r\n".encode())
    assert _read_all(s).startswith(b"HTTP/1.1 405 ")
    assert len(shim.changes) == 2


def test_a_pause_or_resume_without_a_length_or_too_large_is_refused_from_the_head(ep):
    e, shim = ep
    s = _raw(e)
    s.sendall(f"POST /pause HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\n\r\n".encode())
    assert _read_all(s).startswith(b"HTTP/1.1 411 ")
    s = _raw(e)
    s.sendall(f"POST /resume HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: 2000000\r\n\r\n"
              .encode())
    assert _read_all(s).startswith(b"HTTP/1.1 413 ")
    assert shim.changes == []


def test_a_pause_takes_none_of_the_command_slots(ep):
    e, shim = ep
    shim.block = threading.Event()
    host, port = e.address

    def one(i):                                    # from addresses of their own: at most 4 connections per address
        c = http.client.HTTPConnection(host, port, timeout=5, source_address=(f"127.0.0.{10 + i}", 0))
        _post(c, {"argv": ["sleep"]})
    threads = [threading.Thread(target=one, args=(i,)) for i in range(direct.MAX_EXECS)]
    try:
        for t in threads:
            t.start()
        for _ in range(100):
            if len(shim.calls) >= direct.MAX_EXECS:
                break
            time.sleep(0.02)
        assert len(shim.calls) == direct.MAX_EXECS
        st, body = _post(_conn(e), {"argv": ["true"]})            # every slot held: a command waits for none
        assert st == 429 and body["error"]["code"] == "busy"
        st, body = _post(_conn(e), b"", path="/pause")
        assert st == 200 and body["state"] == "paused"
    finally:
        shim.block.set()
        for t in threads:
            t.join(5)


def test_the_owners_refusals_of_a_pause_become_answers_with_retry_after(ep):
    from sandredu.shim.core import DirectRefused

    e, shim = ep
    answers = iter([DirectRefused(429, "rate_limited", "too many calls at once; use the API", retry_after=1),
                    DirectRefused(401, "unauthorized", "revoked", close=True), RuntimeError("boom")])

    def refuse(op, client, endpoint):
        raise next(answers)
    shim.direct_change = refuse
    c = _conn(e)
    c.request("POST", "/pause", body=b"", headers={"Authorization": f"Bearer {TOKEN}", "Content-Length": "0"})
    r = c.getresponse()
    assert r.status == 429 and r.getheader("Retry-After") == "1" and r.getheader("Connection") == "keep-alive"
    assert json.loads(r.read())["error"]["code"] == "rate_limited"
    st, body = _post(c, b"", path="/pause")                       # the same kept connection
    assert st == 401 and body["error"]["code"] == "unauthorized"
    st, body = _post(_conn(e), b"", path="/resume")
    assert st == 500 and body["error"]["code"] == "internal" and "boom" not in json.dumps(body)


def test_the_endpoint_keeps_the_tokens_operations_and_always_exec():
    shim = FakeShim()
    assert direct.DirectEndpoint(shim, None, 0, TOKEN).ops == ("exec",)
    assert direct.DirectEndpoint(shim, None, 0, TOKEN, ops=("resume", "pause", "exec", "stop")).ops == \
        ("exec", "pause", "resume")

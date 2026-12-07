"""Direct data path (P14): signatures, the agent's HTTP server, the API's client, and the whole stack over it."""

import socket
import threading
import time
import types

import oslo_messaging as messaging
import pytest

from sandredu.agent import datapath_client as dpc
from sandredu.agent.datapath import DataPathServer
from sandredu.agent.rpcapi import AgentAPI
from sandredu.common import context, exception, hoststate
from sandredu.common.datapath import Verifier, derive_host_key, sign
from sandredu.conf import CONF
from sandredu.shim.client import ShimError

SECRET = "s3cret"


# -- signatures ------------------------------------------------------------------------------------------------
def test_signature_accepts_once_and_rejects_tampering():
    v = Verifier(SECRET, 60)
    h = sign(SECRET, "POST", "/v1/call/exec", b'{"a":1}')
    assert v.verify(h, "POST", "/v1/call/exec", b'{"a":1}') is None
    assert v.verify(h, "POST", "/v1/call/exec", b'{"a":1}') == "replayed request"
    h2 = sign(SECRET, "POST", "/v1/call/exec", b'{"a":1}')
    assert v.verify(h2, "POST", "/v1/call/exec", b'{"a":2}') == "bad signature"
    assert v.verify(h2, "POST", "/v1/call/claim", b'{"a":1}') == "bad signature"
    assert v.verify(sign("other", "POST", "/p", b""), "POST", "/p", b"") == "bad signature"
    old = sign(SECRET, "POST", "/p", b"", ts=int(time.time()) - 600)
    assert v.verify(old, "POST", "/p", b"") == "clock skew too large"
    assert v.verify(None, "POST", "/p", b"") == "missing or malformed signature"
    assert Verifier("", 60).verify(h2, "POST", "/p", b"") == "no secret configured"


# -- server and client -------------------------------------------------------------------------------------------
class FakeManager:
    def __init__(self):
        self.calls = []

    def claim(self, ctx, sandbox_id, owner, env=None, request_id=None, rules=None):
        self.calls.append(("claim", sandbox_id, ctx.request_id))
        return {"state": "running", "timings": {"claim_total_ms": 1.0}}

    def exec(self, ctx, sandbox_id, argv, **kw):
        self.calls.append(("exec", sandbox_id, argv))
        if argv == ["denied"]:
            raise ShimError("denied", "rule no-x denied exec", "no-x")
        if argv == ["missing"]:
            raise exception.NotFound("sandbox x not found")
        if argv == ["boom"]:
            raise ValueError("bad value")
        if argv == ["slow"]:
            time.sleep(1.5)
        return {"exit_code": 0, "stdout_b64": "aGk=", "stderr_b64": ""}

    def events(self, ctx, sandbox_id, since_seq=0, limit=1000):
        return [{"seq": 1, "kind": "x"}]


@pytest.fixture
def server():
    # an agent for host "node1" that still holds the shared secret: its own key, and the secret for older APIs
    mgr = FakeManager()
    srv = DataPathServer(mgr, "127.0.0.1", 0, derive_host_key(SECRET, "node1"), 60, accepted=[SECRET])
    srv.start()
    url = "http://127.0.0.1:%d" % srv.server_address[1]
    yield mgr, srv, url
    srv.shutdown()
    srv.server_close()


def ctx():
    return context.RequestContext(project_id="p1", user_id="u1", request_id="req-123")


def test_round_trip_keepalive_and_errors(server):
    mgr, srv, url = server
    c = dpc.DataPathClient(SECRET)
    r = c.call(url, "claim", ctx(), {"sandbox_id": "sb1", "owner": {"project_id": "p1"}})
    assert r["state"] == "running" and mgr.calls[-1] == ("claim", "sb1", "req-123")
    conn1 = c._pool()[url][-1][0]
    assert c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})["exit_code"] == 0
    assert c._pool()[url][-1][0] is conn1          # the connection was reused
    with pytest.raises(ShimError) as e:
        c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["denied"]})
    assert e.value.code == "denied" and e.value.rule == "no-x"
    with pytest.raises(exception.NotFound):
        c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["missing"]})
    with pytest.raises(dpc.RemoteError) as e:
        c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["boom"]})
    assert e.value.exc_type == "ValueError"
    with pytest.raises(messaging.MessagingTimeout):
        c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["slow"]}, timeout=0.5)
    assert c.call(url, "events", ctx(), {"sandbox_id": "sb1"}) == [{"seq": 1, "kind": "x"}]


def test_keepalive_calls_do_not_wait_for_delayed_acks(server):
    # The agent wrote a response's headers and body in two sends without TCP_NODELAY: Nagle held the body until
    # the client's delayed ACK, so every call on a reused connection took 40 ms (measured 41 ms on loopback).
    _, _, url = server
    c = dpc.DataPathClient(SECRET)
    took = []
    for _ in range(20):
        t = time.perf_counter()
        c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
        took.append((time.perf_counter() - t) * 1000)
    took.sort()
    assert took[len(took) // 2] < 25, took


def test_wrong_secret_and_unknown_method(server):
    mgr, srv, url = server
    with pytest.raises(dpc.RemoteError) as e:
        dpc.DataPathClient("wrong").call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
    assert e.value.exc_type == "Unauthorized"
    with pytest.raises(exception.NotFound):
        dpc.DataPathClient(SECRET).call(url, "destroy", ctx(), {"sandbox_id": "sb1"})
    assert not [c for c in mgr.calls if c[0] in ("exec", "destroy")]


def _raw_post(url, headers, body=b"", timeout=2.0):
    """Send a POST by hand; answer (status line, whether the server closed the connection)."""
    host, port = url.split("//")[1].split(":")
    s = socket.create_connection((host, int(port)), timeout=timeout)
    try:
        lines = [f"POST /v1/call/exec HTTP/1.1", f"Host: {host}"] + [f"{k}: {v}" for k, v in headers.items()]
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        status = data.split(b"\r\n", 1)[0].decode()
        closed = b"connection: close" in data.lower()
        return status, closed
    finally:
        s.close()


def test_body_length_is_checked_before_reading(server):
    # Content-Length -1 passed the size check and rfile.read(-1) held whatever came until the peer closed, before
    # any signature check (security review, finding 1). The answers below come while the client keeps its socket
    # open and sends no body: none of them waits for one.
    mgr, srv, url = server
    good = sign(SECRET, "POST", "/v1/call/exec", b"x" * 10)
    for length, want in (("-1", "400"), ("+5", "400"), ("1e3", "400"), ("²", "400"),
                         (str(64 * 1024 * 1024 + 1), "413")):
        status, closed = _raw_post(url, {"Content-Length": length, "X-Sandredu-Auth": good})
        assert want in status and closed, (length, status)
    status, closed = _raw_post(url, {"X-Sandredu-Auth": good})
    assert "411" in status and closed
    # an unsigned or stale request of the largest size is refused on its headers alone
    status, closed = _raw_post(url, {"Content-Length": str(64 * 1024 * 1024), "X-Sandredu-Auth": "v1 x y z"})
    assert "401" in status and closed
    stale = sign(SECRET, "POST", "/v1/call/exec", b"", ts=int(time.time()) - 600)
    status, closed = _raw_post(url, {"Content-Length": "1000000", "X-Sandredu-Auth": stale})
    assert "401" in status and closed
    assert mgr.calls == [] and srv.budget.used == 0


def test_unverified_bodies_have_a_budget(server):
    mgr, srv, url = server
    srv.budget.limit = 100
    status, _ = _raw_post(url, {"Content-Length": "101",
                                "X-Sandredu-Auth": sign(SECRET, "POST", "/v1/call/exec", b"x" * 101)})
    assert "503" in status and srv.budget.used == 0
    srv.budget.limit = 1000
    r = dpc.DataPathClient(SECRET).call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
    assert r["exit_code"] == 0 and srv.budget.used == 0


def test_connections_are_capped():
    mgr = FakeManager()
    srv = DataPathServer(mgr, "127.0.0.1", 0, SECRET, 60, max_connections=2)
    srv.start()
    url = "http://127.0.0.1:%d" % srv.server_address[1]
    idle = [socket.create_connection(("127.0.0.1", srv.server_address[1])) for _ in range(2)]
    try:
        t0 = time.time()
        while len(srv._conns) < 2 and time.time() - t0 < 2:
            time.sleep(0.01)
        third = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=2)
        assert third.recv(1) == b""                  # closed at once, no thread for it
        third.close()
        for s in idle:
            s.close()
        t0 = time.time()
        while srv._conns and time.time() - t0 < 2:
            time.sleep(0.01)
        r = dpc.DataPathClient(SECRET).call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
        assert r["exit_code"] == 0                   # room again once those closed
    finally:
        srv.shutdown()
        srv.server_close()


def test_reconnects_after_agent_restart(server):
    mgr, srv, url = server
    c = dpc.DataPathClient(SECRET)
    c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
    conn1 = c._pool()[url][-1][0]
    port = srv.server_address[1]
    srv.shutdown()          # closes the kept-alive connection, as a stopping agent does
    srv.server_close()
    srv2 = DataPathServer(mgr, "127.0.0.1", port, SECRET, 60)
    srv2.start()
    try:
        time.sleep(0.05)    # the FIN reaches the client socket
        n = len(mgr.calls)
        assert c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})["exit_code"] == 0
        assert c._pool()[url][-1][0] is not conn1     # the dropped connection was detected and replaced
        assert len(mgr.calls) == n + 1                 # and the request ran exactly once
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_connect_failure_is_distinct():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(dpc.ConnectFailed):
        dpc.DataPathClient(SECRET).call(f"http://127.0.0.1:{port}", "exec", ctx(), {})


def _self_signed(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("openssl"):
        pytest.skip("openssl CLI not available")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    return str(cert), str(key)


def test_tls_data_path(tmp_path):
    import ssl

    cert, key = _self_signed(tmp_path)
    mgr = FakeManager()
    srv = DataPathServer(mgr, "127.0.0.1", 0, SECRET, 60, cert_file=cert, key_file=key)
    srv.start()
    url = "https://127.0.0.1:%d" % srv.server_address[1]
    try:
        c = dpc.DataPathClient(SECRET, ca_file=cert)
        assert c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})["exit_code"] == 0
        conn1 = c._pool()[url][-1][0]
        time.sleep(0.05)
        assert c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})["exit_code"] == 0
        assert c._pool()[url][-1][0] is conn1          # kept alive over TLS (no session ticket makes it look closed)
        with pytest.raises(ssl.SSLError):          # an untrusted certificate is an error, never a silent RPC fallback
            dpc.DataPathClient(SECRET).call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
        with pytest.raises((ConnectionError, OSError, http_client_errors())):   # plain HTTP to a TLS port fails
            dpc.DataPathClient(SECRET).call(url.replace("https", "http"), "exec", ctx(), {"sandbox_id": "sb1",
                                                                                         "argv": ["true"]})
    finally:
        srv.shutdown()
        srv.server_close()


def http_client_errors():
    import http.client
    return http.client.HTTPException


# -- AgentAPI routing ----------------------------------------------------------------------------------------------
class RecordingRPC:
    def __init__(self):
        self.calls = []

    def call(self, ctx, method, **kw):
        self.calls.append(method)
        return {"via": "rpc"}


def test_agent_api_routes_direct_and_falls_back(server, monkeypatch):
    mgr, srv, url = server
    CONF.set_override("data_path", "direct", group="api")
    CONF.set_override("secret", SECRET, group="data_path")
    rpc = RecordingRPC()
    api = AgentAPI()
    monkeypatch.setattr(api, "_c", lambda host, timeout=None, **kw: rpc)
    monkeypatch.setattr(hoststate, "_ROWS", {"node1": (time.monotonic(), {"data_url": url}),
                                             "node2": (time.monotonic(), {"data_url": None})})
    try:
        assert api.exec(ctx(), "node1", "sb1", argv=["true"])["exit_code"] == 0
        assert rpc.calls == []                                  # went direct
        assert api.exec(ctx(), "node2", "sb1", argv=["true"]) == {"via": "rpc"}   # no data path advertised
        srv.shutdown()
        srv.server_close()
        hoststate._ROWS["node1"] = (time.monotonic(), {"data_url": url})
        api._dp = dpc.DataPathClient(SECRET)                    # no pooled connection: a fresh connect fails
        assert api.exec(ctx(), "node1", "sb1", argv=["true"]) == {"via": "rpc"}   # unreachable: RPC
        CONF.set_override("data_path", "rpc", group="api")
        assert api.claim(ctx(), "node1", "sb1", owner={}) == {"via": "rpc"}
        assert rpc.calls == ["exec", "exec", "claim"]
    finally:
        CONF.clear_override("data_path", group="api")
        CONF.clear_override("secret", group="data_path")


# -- the whole stack with the API reaching the agent over the data path -----------------------------------------
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: E402,F401  (fixture reused)


class LocalRPC:
    def __init__(self, mgr):
        self.mgr = mgr
        self.calls = []

    def call(self, ctx, method, **kw):
        self.calls.append(method)
        return getattr(self.mgr, method)(ctx, **kw)


def test_whole_stack_over_data_path(stack, monkeypatch):  # noqa: F811
    from sandredu.api import app as api_app
    from tests.unit.fakes import DirectConductorAPI

    from sandredu.agent.datapath import agent_keys

    agent = stack["agent"]
    CONF.set_override("data_path", "direct", group="api")
    CONF.set_override("secret", SECRET, group="data_path")
    CONF.set_override("host_key", derive_host_key(SECRET, "node1"), group="data_path")   # as Kolla writes it
    own, accepted = agent_keys("node1")
    assert accepted == [own]                             # an agent with its own key does not take the secret
    srv = DataPathServer(agent, "127.0.0.1", 0, own, 60, accepted=accepted[1:])
    srv.start()
    CONF.set_override("data_path_port", srv.server_address[1], group="agent")
    try:
        agent.report()                                   # the host row now advertises the data path
        from sandredu.db import api as db
        assert db.host_get(context.get_admin_context(), "node1")["data_url"] == \
            f"http://127.0.0.1:{srv.server_address[1]}"
        monkeypatch.setattr(hoststate, "_ROWS", {})
        rpc = LocalRPC(agent)
        agent_api = AgentAPI()
        monkeypatch.setattr(agent_api, "_c", lambda host, timeout=None, **kw: rpc)
        app = api_app.API(conductor=DirectConductorAPI(stack["conductor"]), agent=agent_api)

        st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                        "local_path": str(stack["tdir"]), "warmup": "node -v",
                                                        "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                        roles="admin,member,reader")
        assert st == 201, body
        assert stack["conductor"].plan_warm()["created"] == 2
        wait_warm(2)
        st, body = call(app, "POST", "/v1/sandboxes",
                        {"template": "node", "metadata": {"rules": [{"id": "no-rm", "kind": "exec.request",
                                                                     "match": {"cmdline": "rm -rf"},
                                                                     "action": "deny"}]}})
        assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
        sid = body["sandbox"]["id"]
        st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["node", "-v"]})
        assert st == 200 and r["stdout"] == "v26.13.0\n", r
        st, r = call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/a.txt", raw=b"hello")
        assert st == 200 and r["bytes"] == 5
        st, r = call(app, "GET", f"/v1/sandboxes/{sid}/files?path=/root/a.txt")
        assert st == 200 and r == b"hello"
        st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["rm", "-rf", "/"]})
        assert st == 403, r                              # ShimError(denied) crossed HTTP as itself
        st, r = call(app, "GET", f"/v1/sandboxes/{sid}/events")
        assert st == 200 and "exec.result" in [e["kind"] for e in r["events"]]
        assert rpc.calls == []                           # nothing on the critical path used RPC
    finally:
        srv.shutdown()
        srv.server_close()
        CONF.clear_override("data_path", group="api")
        CONF.clear_override("secret", group="data_path")
        CONF.clear_override("host_key", group="data_path")
        CONF.clear_override("data_path_port", group="agent")


def test_secret_rotation_accepts_the_previous_secret():
    # one secret only meant failed calls while API hosts and agents changed it (issue #7)
    old, new = "old-secret-0123456789", "new-secret-0123456789"
    v = Verifier(new, 60, previous_secrets=[old])
    assert v.verify(sign(old, "POST", "/p", b"x"), "POST", "/p", b"x") is None       # an API host not yet changed
    assert v.verify(sign(new, "POST", "/p", b"x"), "POST", "/p", b"x") is None       # one already changed
    assert v.verify(sign("other-secret-0123", "POST", "/p", b"x"), "POST", "/p", b"x") == "bad signature"
    assert Verifier(new, 60).verify(sign(old, "POST", "/p", b"x"), "POST", "/p", b"x") == "bad signature"


def test_user_tokens_stay_at_the_api(server):
    # security review, finding 8: the user's Keystone token travelled to agents (plain HTTP unless TLS is on), in
    # every RPC message and in every notification; nothing behind the API uses it
    from sandredu.common import rpc

    mgr, srv, url = server
    seen = []
    real_exec = mgr.exec

    def exec_(ctx, sandbox_id, argv, **kw):
        seen.append(ctx)
        return real_exec(ctx, sandbox_id, argv, **kw)

    mgr.exec = exec_
    c = context.RequestContext(project_id="p1", user_id="u1", auth_token="gAAAA-user-token", request_id="req-9")
    dpc.DataPathClient(SECRET).call(url, "exec", c, {"sandbox_id": "sb1", "argv": ["true"]})
    assert seen and seen[0].auth_token is None and seen[0].project_id == "p1" and seen[0].request_id == "req-9"
    wire = rpc.ContextSerializer().serialize_context(c)
    assert "auth_token" not in wire and wire["project_id"] == "p1"
    assert "gAAAA-user-token" not in str(wire)


def test_each_agent_holds_only_its_own_key(monkeypatch):
    # issue #11: with one shared secret any agent could sign requests every other agent accepted
    from sandredu.agent.datapath import agent_keys

    k1, k2 = derive_host_key(SECRET, "node1"), derive_host_key(SECRET, "node2")
    assert k1 != k2 and len(k1) == 64 and derive_host_key(SECRET, "node1") == k1
    with pytest.raises(ValueError):
        derive_host_key(SECRET, "node1\x80\x00evil")
    CONF.set_override("host_key", k1, group="data_path")
    try:
        own, accepted = agent_keys("node1")
        assert own == k1 and accepted == [k1]
        v = Verifier(own, 60, accepted[1:])
        assert v.verify(sign(k1, "POST", "/p", b"x"), "POST", "/p", b"x") is None
        assert v.verify(sign(k2, "POST", "/p", b"x"), "POST", "/p", b"x") == "bad signature"   # node2's key
        assert v.verify(sign(SECRET, "POST", "/p", b"x"), "POST", "/p", b"x") == "bad signature"  # the secret
    finally:
        CONF.clear_override("host_key", group="data_path")
    # an agent still configured with the secret derives its key and also takes the secret (older APIs)
    CONF.set_override("secret", SECRET, group="data_path")
    try:
        own, accepted = agent_keys("node1")
        assert own == k1 and SECRET in accepted and k2 not in accepted
    finally:
        CONF.clear_override("secret", group="data_path")


def test_expect_100_continue_is_sent_at_once(server):
    # the buffered response writer held "100 Continue" until the response (found by review, 2026-11-07)
    from sandredu.common.datapath import HEADER

    _, srv, url = server
    port = srv.server_address[1]
    body = b'{"context": {}, "args": {"sandbox_id": "sb1", "argv": ["true"]}}'
    sig = sign(SECRET, "POST", "/v1/call/exec", body)
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        # a signed request: the server reads the body before answering, so it must send 100 first
        s.sendall(b"POST /v1/call/exec HTTP/1.1\r\nHost: x\r\nContent-Length: " + str(len(body)).encode()
                  + b"\r\n" + HEADER.encode() + b": " + sig.encode() + b"\r\nExpect: 100-continue\r\n\r\n")
        s.settimeout(1.0)
        first = s.recv(64)
        assert first.startswith(b"HTTP/1.1 100"), first
        s.sendall(body)
        s.settimeout(5)
        rest = s.recv(4096)
        assert b" 200 " in first + rest, first + rest
    finally:
        s.close()


def test_a_claim_waits_briefly_for_rpc_when_the_data_path_refuses(server, monkeypatch):
    # a host that just died answers neither: the claim's RPC fallback waited the whole RPC timeout (review for
    # issue #14); other calls keep theirs
    mgr, srv, url = server
    CONF.set_override("data_path", "direct", group="api")
    CONF.set_override("secret", SECRET, group="data_path")
    rpc, timeouts = RecordingRPC(), []
    api = AgentAPI()
    monkeypatch.setattr(api, "_c", lambda host, timeout=None, **kw: (timeouts.append(timeout), rpc)[1])
    monkeypatch.setattr(hoststate, "_ROWS", {"node1": (time.monotonic(), {"data_url": url})})
    try:
        srv.shutdown()
        srv.server_close()
        api._dp = dpc.DataPathClient(SECRET)                    # a fresh connect fails
        assert api.claim(ctx(), "node1", "sb1", owner={}) == {"via": "rpc"}
        assert api.exec(ctx(), "node1", "sb1", argv=["true"]) == {"via": "rpc"}
        assert timeouts == [min(AgentAPI.CLAIM_RPC_FALLBACK_S, CONF.api.warm_claim_timeout_s), None]
    finally:
        CONF.clear_override("data_path", group="api")
        CONF.clear_override("secret", group="data_path")


def test_a_stuck_warm_claim_gives_up_after_warm_claim_timeout_s(server, monkeypatch):
    # a claim that did not answer held the create for [api] rpc_timeout (60 s) before it went cold (speed analysis of
    # 2026-11-20); now [api] warm_claim_timeout_s, on the data path and over RPC. Other calls keep rpc_timeout.
    mgr, srv, url = server
    CONF.set_override("data_path", "direct", group="api")
    CONF.set_override("secret", SECRET, group="data_path")
    CONF.set_override("warm_claim_timeout_s", 0.5, group="api")
    real_claim = mgr.claim
    monkeypatch.setattr(mgr, "claim", lambda *a, **kw: time.sleep(3) or real_claim(*a, **kw))
    monkeypatch.setattr(hoststate, "_ROWS", {"node1": (time.monotonic(), {"data_url": url})})
    api = AgentAPI()
    try:
        t0 = time.monotonic()
        with pytest.raises(messaging.MessagingTimeout):
            api.claim(ctx(), "node1", "sb1", owner={})
        assert time.monotonic() - t0 < 2.0
        # over RPC (no data path): the RPC client gets the same bound, exec keeps the default
        CONF.set_override("data_path", "rpc", group="api")
        timeouts = []
        monkeypatch.setattr(api, "_c", lambda host, timeout=None, **kw: (timeouts.append(timeout), RecordingRPC())[1])
        api.claim(ctx(), "node1", "sb1", owner={})
        api.exec(ctx(), "node1", "sb1", argv=["true"])
        assert timeouts == [0.5, None]
    finally:
        CONF.clear_override("data_path", group="api")
        CONF.clear_override("secret", group="data_path")
        CONF.clear_override("warm_claim_timeout_s", group="api")


# -- one pool of kept connections per API process (3 Dec 2026: per thread, 203 of 578 calls opened a new one) ----------
def test_calls_from_different_threads_share_one_kept_connection(server):
    _, _, url = server
    c = dpc.DataPathClient(SECRET)
    seen = []

    def one():
        c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
        seen.append(c._pool()[url][-1][0])
    for _ in range(3):
        t = threading.Thread(target=one)
        t.start()
        t.join()
    assert len(set(map(id, seen))) == 1 and len(c._pool()[url]) == 1


def test_concurrent_calls_use_their_own_connections_and_all_are_kept_up_to_the_cap(server, monkeypatch):
    mgr, _, url = server
    monkeypatch.setattr(dpc, "IDLE_PER_HOST", 3)
    c = dpc.DataPathClient(SECRET)
    start = threading.Barrier(5)

    def one():
        start.wait()
        c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["slow-ish"]})
    monkeypatch.setattr(mgr, "exec", lambda ctx, sandbox_id, argv, **kw: (time.sleep(0.2), {"exit_code": 0})[1])
    threads = [threading.Thread(target=one) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    kept = c._pool()[url]
    assert len(kept) == 3                                           # the cap: the oldest two closed
    assert len({id(conn) for conn, _ in kept}) == 3                 # five calls at once had five connections


def test_an_idle_connection_past_its_time_is_not_used(server, monkeypatch):
    _, _, url = server
    c = dpc.DataPathClient(SECRET)
    c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
    old = c._pool()[url][-1][0]
    monkeypatch.setattr(dpc, "IDLE_MAX_S", 0.0)
    c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})
    assert c._pool()[url][-1][0] is not old and old.sock is None    # closed, and a new one kept instead


def test_the_most_recently_used_connection_is_taken_first(server):
    _, _, url = server
    c = dpc.DataPathClient(SECRET)
    key = url
    older, newer = types.SimpleNamespace(sock=object(), close=lambda: None), types.SimpleNamespace(sock=object(), close=lambda: None)
    c._idle[key] = [(older, time.monotonic()), (newer, time.monotonic())]
    original = dpc._dropped
    try:
        dpc._dropped = lambda conn: False
        assert c._take(key) is newer and c._take(key) is older and c._take(key) is None
    finally:
        dpc._dropped = original


def test_a_kept_connection_above_descriptor_1024_is_still_reused(server):
    # select() refuses descriptors above FD_SETSIZE (1024): every idle connection then read as dropped, and nothing was
    # reused (3 Dec 2026, the keep-alive tests failed at descriptor 1055). poll() takes any descriptor
    import os
    import resource
    if resource.getrlimit(resource.RLIMIT_NOFILE)[0] < 1300:
        pytest.skip("this process may not open descriptors above 1024")
    _, srv, url = server
    filler = []
    try:
        while not filler or filler[-1] < 1100:
            filler.append(os.open(os.devnull, os.O_RDONLY))
        c = dpc.DataPathClient(SECRET)
        assert c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})["exit_code"] == 0
        conn = c._pool()[url][-1][0]
        assert conn.sock.fileno() > 1024
        assert dpc._dropped(conn) is False
        assert c.call(url, "exec", ctx(), {"sandbox_id": "sb1", "argv": ["true"]})["exit_code"] == 0
        assert c._pool()[url][-1][0] is conn                       # reused
        srv.shutdown()
        srv.server_close()
        deadline = time.monotonic() + 5
        while not dpc._dropped(conn) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert dpc._dropped(conn) is True                          # and a closed one is still seen as closed
    finally:
        for fd in filler:
            os.close(fd)


# -- work after the answer (redu's speed plan of 4 Dec 2026, S3 M4) -----------------------------------------------------

def test_work_after_an_answer_runs_once_the_answer_is_written_also_after_an_error(server):
    from sandredu.agent import datapath as dp

    mgr, srv, url = server
    answered, seen = threading.Event(), []

    order = []

    def later():
        dp.after_answer(lambda: order.append("inner"))         # the call is over: at once
        order.append("outer")

    def fails():
        raise RuntimeError("a work item that fails")             # logged; the others still run

    def claim(ctx, sandbox_id, owner, **kw):
        dp.after_answer(fails)
        dp.after_answer(lambda: seen.append(answered.wait(3)))
        dp.after_answer(later)
        if sandbox_id == "fails":
            raise exception.Conflict(reason="refused")
        return {"state": "running"}

    mgr.claim = claim
    c = dpc.DataPathClient(SECRET)
    t0 = time.monotonic()
    assert c.call(url, "claim", ctx(), {"sandbox_id": "sb1", "owner": {}})["state"] == "running"
    assert time.monotonic() - t0 < 2                               # the answer did not wait for the work
    answered.set()
    for _ in range(300):
        if seen:
            break
        time.sleep(0.01)
    assert seen == [True]                                          # it ran, after the caller had the answer
    for _ in range(300):
        if len(order) == 2:
            break
        time.sleep(0.01)
    assert order == ["inner", "outer"]
    answered.clear()
    t0 = time.monotonic()
    with pytest.raises(exception.Conflict):
        c.call(url, "claim", ctx(), {"sandbox_id": "fails", "owner": {}})
    assert time.monotonic() - t0 < 2
    answered.set()
    for _ in range(300):
        if len(seen) == 2:
            break
        time.sleep(0.01)
    assert seen == [True, True]
    # outside a data path call (RPC): at once
    ran = []
    dp.after_answer(lambda: ran.append(1))
    assert ran == [1]


def test_a_claims_announcement_and_ready_port_wait_for_its_answer_on_the_data_path(stack, monkeypatch):  # noqa: F811
    from sandredu.agent import datapath as dp

    call(stack["app"], "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "visibility": "public"}, roles="admin,member,reader")
    assert stack["conductor"].plan_warm()["created"] == 2
    wait_warm(2)
    agent, done = stack["agent"], []
    monkeypatch.setattr(agent, "_announce_claimed", lambda sid: done.append(("announce", sid)))
    monkeypatch.setattr(agent, "_ready_after", lambda sid: done.append(("ready", sid)))
    hooks: list = []
    dp._AFTER.hooks = hooks                                        # as inside a data path call
    try:
        st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "g"})
    finally:
        dp._AFTER.hooks = None
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    sid = body["sandbox"]["id"]
    assert done == [] and len(hooks) == 2                          # not before the answer
    for fn in hooks:
        fn()
    assert done == [("announce", sid), ("ready", sid)]
    # over RPC (no hook after the answer): before the claim returns, as before
    done.clear()
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201 and [k for k, _ in done] == ["announce", "ready"], (body, done)

"""Terminals (docs/terminal.md): a one-time token from the API, the websocket at sandredu-wsproxy, the stream over the
agent's signed data path to the owner process and the guest's PTY. The whole path runs here: the real API, agent
data path server, owner process (inline) and proxy, with the fake guest's `pty` (it echoes input)."""

import asyncio
import concurrent.futures
import datetime
import json
import socket
import ssl
import threading
import time

import pytest

from sandredu.common import streams, wstoken
from sandredu.common.datapath import derive_host_key
from sandredu.conf import CONF
from sandredu.wsclient import PROTOCOL, Refused, WSClient
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

SECRET = "terminal-test-secret"


@pytest.fixture
def term(stack, monkeypatch):  # noqa: F811
    from sandredu.agent import datapath_client as dpc
    from sandredu.agent.datapath import DataPathServer
    from sandredu.wsproxy.server import Proxy, serve

    CONF.set_override("data_path", "direct", group="api")
    CONF.set_override("secret", SECRET, group="data_path")
    CONF.set_override("allow_plain_agents", True, group="wsproxy")      # the test's data path is plain HTTP
    dp = DataPathServer(stack["agent"], "127.0.0.1", 0, derive_host_key(SECRET, "node1"))
    dp.start()
    url = f"http://127.0.0.1:{dp.server_address[1]}"
    monkeypatch.setattr(dpc, "agent_url", lambda ctx, host: url)
    loop = asyncio.new_event_loop()
    proxy = Proxy([wstoken.token_key(SECRET)], allow_plain_agents=True, ping_interval_s=30)
    port: concurrent.futures.Future = concurrent.futures.Future()

    async def main():
        ready = loop.create_future()
        task = asyncio.ensure_future(serve(proxy, "127.0.0.1", 0, ready))
        port.set_result(await ready)
        try:
            await task
        except asyncio.CancelledError:
            pass

    t = threading.Thread(target=loop.run_until_complete, args=(main(),), daemon=True)
    t.start()
    base = f"ws://127.0.0.1:{port.result(timeout=10)}"
    CONF.set_override("base_url", base, group="wsproxy")
    call(stack["app"], "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    yield {**stack, "proxy": proxy, "base": base, "dp": dp, "dp_url": url, "loop": loop}
    loop.call_soon_threadsafe(lambda: [x.cancel() for x in asyncio.all_tasks(loop)])
    t.join(timeout=10)
    dp.shutdown()
    dp.server_close()


def _sandbox(term, metadata=None):
    body = {"template": "t"}
    if metadata:
        body["metadata"] = metadata
    st, r = call(term["app"], "POST", "/v1/sandboxes", body)
    assert st == 201, r
    term["app"].drain()
    return r["sandbox"]["id"]


def _terminal(term, sid, body=None, project="p1", roles="member,reader"):
    return call(term["app"], "POST", f"/v1/sandboxes/{sid}/terminal", body or {}, project=project, roles=roles)


def _guest(term, sid):
    return term["agent"].engines["fake"].guests[sid]


def _shim(term, sid):
    return term["agent"].shims.clients[sid].shim


def _events(term, sid):
    st, r = call(term["app"], "GET", f"/v1/sandboxes/{sid}/events")
    assert st == 200, r
    return r["events"]


def _open(term, sid, body=None, **kw):
    st, r = _terminal(term, sid, body)
    assert st == 201, r
    t = r["terminal"]
    return WSClient.connect(t["url"], t["token"], **kw), t


def _until(c, want: bytes, timeout=5.0):
    out = b""
    t0 = time.monotonic()
    while want not in out:
        kind, data = c.recv(timeout=max(0.1, timeout - (time.monotonic() - t0)))
        assert kind == "bytes", (kind, data, out)
        out += data
    return out


def _closed(c, timeout=10.0):
    """The close code and reason, after any messages before it."""
    t0 = time.monotonic()
    while True:
        kind, data = c.recv(timeout=max(0.1, timeout - (time.monotonic() - t0)))
        if kind == "close":
            return data


def _wait(pred, timeout=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.01)
    return False


# -- the token -------------------------------------------------------------------------------------------------------

def test_a_token_opens_with_its_key_until_it_expires_and_is_for_one_kind():
    k, other = wstoken.token_key("s"), wstoken.token_key("other")
    assert len(k) == 64 and k != other
    tok, claims = wstoken.mint(k, {"k": "terminal", "sid": "x", "p": {"env": {"SECRET": "value"}}}, 60, now=1000)
    assert tok.startswith("v1.") and "value" not in tok and "SECRET" not in tok
    assert all(c.isalnum() or c in "-_." for c in tok)            # allowed in a websocket subprotocol
    got = wstoken.open_token(tok, [k], kind="terminal", now=1059)
    assert got["sid"] == "x" and got["exp"] == 1060 and got["n"] == claims["n"] and len(got["n"]) == 32
    with pytest.raises(wstoken.TokenError, match="expired"):
        wstoken.open_token(tok, [k], now=1061)
    with pytest.raises(wstoken.TokenError, match="any key"):
        wstoken.open_token(tok, [other], now=1000)
    assert wstoken.open_token(tok, [other, k], now=1000)["sid"] == "x"        # a rotation's previous key
    with pytest.raises(wstoken.TokenError, match="not 'ssh'"):
        wstoken.open_token(tok, [k], kind="ssh", now=1000)
    flipped = tok[:-3] + ("A" if tok[-3] != "A" else "B") + tok[-2:]
    for bad in (flipped, "v1.", "v1.!!!", "v2." + tok[3:], "", "v1." + "A" * 11000):
        with pytest.raises(wstoken.TokenError):
            wstoken.open_token(bad, [k], now=1000)
    with pytest.raises(ValueError):
        wstoken.mint(k, {"k": "terminal", "p": {"env": {"A": "x" * 8000}}}, 60)


def test_a_nonce_is_used_once_and_forgotten_after_its_token_expired():
    n = wstoken.UsedNonces(slack_s=10)
    assert n.use("a" * 32, exp=100, now=50) and not n.use("a" * 32, exp=100, now=60)
    assert n.use("a" * 32, exp=200, now=111)            # 100 + 10 s of slack have passed: forgotten
    full = wstoken.UsedNonces(limit=2)
    assert full.use("1", 100, now=0) and full.use("2", 100, now=0) and not full.use("3", 100, now=0)


def test_one_project_filling_the_nonces_refuses_only_itself():
    # review of the terminals, finding 6: 100k tokens of one project refused every other project's
    n = wstoken.UsedNonces(limit=100, group_limit=3)
    for i in range(3):
        assert n.use(f"a{i}", 100, now=0, group="greedy")
    assert not n.use("a3", 100, now=0, group="greedy")
    assert n.use("b0", 100, now=0, group="other") and len(n) == 4
    assert n.use("a4", 200, now=200, group="greedy")    # the first three expired: room again


def test_frames_over_the_limit_are_refused_and_frames_split_anywhere_are_read():
    r = streams.FrameReader()
    wire = streams.pack(streams.DATA, b"abc") + streams.resize(80, 24) + streams.pack(streams.EXIT, b"{}")
    got = []
    for i in range(len(wire)):
        got += r.feed(wire[i:i + 1])
    assert got == [(1, b"abc"), (2, b"\x00\x50\x00\x18"), (3, b"{}")] and not r.partial
    with pytest.raises(streams.FrameError):
        streams.FrameReader().feed(b"\x01" + (streams.MAX_FRAME + 1).to_bytes(4, "big"))
    assert len(streams.data_frames(b"x" * (streams.MAX_FRAME * 2 + 1))) == 3 * 5 + streams.MAX_FRAME * 2 + 1


# -- the relay -------------------------------------------------------------------------------------------------------

def _relay_pair(idle_s=None, stop=None, wrap=None):
    """client <-> a ==relay== b <-> server; returns (client, server, the relay's result future)."""
    client, a = socket.socketpair()
    b, server = socket.socketpair()
    if wrap is not None:
        client, a = wrap(client, a)
    out: concurrent.futures.Future = concurrent.futures.Future()
    threading.Thread(target=lambda: out.set_result(streams.relay(a, b, idle_s=idle_s, stop=stop, tick_s=0.05)),
                     daemon=True).start()
    return client, server, out


def test_the_relay_copies_both_ways_and_ends_when_a_side_closes():
    client, server, out = _relay_pair()
    client.sendall(b"x" * 300000)
    got = b""
    while len(got) < 300000:
        got += server.recv(65536)
    server.sendall(b"pong")
    assert client.recv(10) == b"pong"
    server.sendall(b"last words")
    server.close()
    assert client.recv(100) == b"last words"
    why, counts = out.result(timeout=5)
    assert why == "b_closed" and counts == {"a2b": 300000, "b2a": 14}


def test_the_relay_ends_after_its_idle_time_and_on_stop():
    client, server, out = _relay_pair(idle_s=0.3)
    t0 = time.monotonic()
    assert out.result(timeout=5)[0] == "idle" and 0.25 < time.monotonic() - t0 < 2
    stop = threading.Event()
    client, server, out = _relay_pair(stop=stop)
    stop.set()
    assert out.result(timeout=5)[0] == "stopped"


def _self_signed():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "agent.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(minutes=1))
            .not_valid_after(now + datetime.timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("agent.test")]), critical=False)
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()))


def test_the_relay_carries_tls_both_ways_in_one_thread(tmp_path):
    cert, key = _self_signed()
    (tmp_path / "c.pem").write_bytes(cert)
    (tmp_path / "k.pem").write_bytes(key)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    cctx = ssl.create_default_context(cafile=str(tmp_path / "c.pem"))

    def wrap(client, a):
        box = {}
        t = threading.Thread(target=lambda: box.update(a=sctx.wrap_socket(a, server_side=True)))
        t.start()
        c = cctx.wrap_socket(client, server_hostname="agent.test")
        t.join()
        return c, box["a"]

    client, server, out = _relay_pair(wrap=wrap)
    for size in (1, 5000, 70000, 200000):
        client.sendall(b"i" * size)
        got = b""
        while len(got) < size:
            got += server.recv(65536)
        assert got == b"i" * size
        server.sendall(b"o" * size)
        got = b""
        while len(got) < size:
            got += client.recv(65536)
        assert got == b"o" * size
    server.close()
    why, counts = out.result(timeout=5)
    assert why == "b_closed" and counts["a2b"] == counts["b2a"] == 275001


# -- the whole path --------------------------------------------------------------------------------------------------

def test_a_terminal_carries_input_output_resize_and_exit_and_logs_no_bytes(term):
    sid = _sandbox(term)
    st, r = _terminal(term, sid, {"cols": 100, "rows": 30, "env": {"API_KEY": "secret-value"}, "cwd": "/srv",
                                  "term": "xterm"})
    assert st == 201, r
    t = r["terminal"]
    assert t["url"] == f"{term['base']}/v1/sandboxes/{sid}/terminal" and t["protocol"] == PROTOCOL
    assert t["idle_timeout_s"] == 900 and t["id"] and t["expires_at"].endswith("Z")
    assert "secret-value" not in json.dumps(r)
    c = WSClient.connect(t["url"], t["token"])
    assert c.subprotocol == PROTOCOL
    kind, ready = c.recv(timeout=5)
    assert kind == "text" and json.loads(ready) == {"type": "ready", "id": t["id"], "pid": 7000}
    c.send_bytes(b"hello there\n")
    assert _until(c, b"hello there\n") == b"hello there\n"
    c.resize(120, 40)
    assert _until(c, b"resized 120 40") == b"resized 120 40\r\n"
    c.send_bytes(b"exit 3\n")
    assert _until(c, b"exit 3\n")
    kind, ex = c.recv(timeout=5)
    assert kind == "text" and json.loads(ex) == {"type": "exit", "exit_code": 3, "signal": None}
    assert _closed(c) == (1000, "the command ended")
    req = _guest(term, sid).pty_requests[-1]
    assert (req["argv"], req["env"], req["cwd"], req["cols"], req["rows"], req["term"]) == \
        ([], {"API_KEY": "secret-value"}, "/srv", 100, 30, "xterm")
    assert _wait(lambda: any(e["kind"] == "terminal.close" for e in _events(term, sid)))
    ev = _events(term, sid)
    opened = [e for e in ev if e["kind"] == "terminal.open"][-1]["data"]
    assert opened["session_id"] == t["id"] and opened["env_names"] == ["API_KEY"] and opened["user_id"] == "alice"
    assert opened["cmdline"] == "/bin/bash -l" and opened["login_shell"] is True and opened["cols"] == 100
    closed = [e for e in ev if e["kind"] == "terminal.close"][-1]["data"]
    assert closed["reason"] == "ended" and closed["in_bytes"] > 0 and closed["out_bytes"] > 0
    text = json.dumps(ev)
    assert "hello there" not in text and "secret-value" not in text and "resized" not in text
    assert term["agent"]._streams_open == 0 and _shim(term, sid).streams_open() == 0


def test_a_browser_gives_the_token_as_a_subprotocol_and_a_command_runs_as_asked(term):
    sid = _sandbox(term)
    c, t = _open(term, sid, {"command": "/bin/bash -c 'top -b'"}, token_in="subprotocol")
    assert c.subprotocol == PROTOCOL and c.recv(timeout=5)[0] == "text"
    assert _guest(term, sid).pty_requests[-1]["argv"] == ["/bin/bash", "-c", "top -b"]
    c.close()
    assert _wait(lambda: getattr(_guest(term, sid), "pty_hangups", 0) == 1)     # the guest saw the host leave
    assert _wait(lambda: [e["data"]["reason"] for e in _events(term, sid) if e["kind"] == "terminal.close"]
                 == ["client"])


def test_a_token_opens_one_session_of_its_own_sandbox_only(term):
    sid = _sandbox(term)
    other = _sandbox(term)
    st, r = _terminal(term, sid)
    t = r["terminal"]
    c = WSClient.connect(t["url"], t["token"])
    assert c.recv(timeout=5)[0] == "text"
    with pytest.raises(Refused) as e:                                   # once only
        WSClient.connect(t["url"], t["token"])
    assert e.value.status == 401 and b"refused" in e.value.body
    c.close()
    st, r = _terminal(term, sid)
    with pytest.raises(Refused) as e:                                   # not on another sandbox's path
        WSClient.connect(f"{term['base']}/v1/sandboxes/{other}/terminal", r["terminal"]["token"])
    assert e.value.status == 401
    for bad in ("x", "v1.nothing", r["terminal"]["token"][:-4] + "AAAA"):
        with pytest.raises(Refused) as e:
            WSClient.connect(f"{term['base']}/v1/sandboxes/{sid}/terminal", bad)
        assert e.value.status == 401
    with pytest.raises(Refused) as e:
        WSClient.connect(f"{term['base']}/v1/other", r["terminal"]["token"])
    assert e.value.status == 404
    # a token minted with another key (another cloud, or one rotated out) does not open
    tok, _ = wstoken.mint(wstoken.token_key("another-secret"), {"k": "terminal", "sid": sid}, 60)
    with pytest.raises(Refused) as e:
        WSClient.connect(f"{term['base']}/v1/sandboxes/{sid}/terminal", tok)
    assert e.value.status == 401


def test_an_expired_token_is_refused(term, monkeypatch):
    sid = _sandbox(term)
    st, r = _terminal(term, sid)
    real = time.time
    monkeypatch.setattr(wstoken.time, "time", lambda: real() + CONF.wsproxy.token_ttl_s + 1)
    with pytest.raises(Refused) as e:
        WSClient.connect(r["terminal"]["url"], r["terminal"]["token"])
    assert e.value.status == 401


def test_the_route_is_scoped_and_authorised_as_every_sandbox_route(term):
    sid = _sandbox(term)
    assert _terminal(term, sid, project="p2")[0] == 404                 # another project's sandbox: not found
    assert _terminal(term, sid, roles="reader")[0] == 403               # readers may not
    assert _terminal(term, sid, project="p2", roles="admin,member,reader")[0] == 201   # admins may
    assert _terminal(term, "no-such-sandbox")[0] == 404
    for body in ({"cols": 0}, {"rows": 1001}, {"command": 5}, {"command": "a 'b"}, {"env": {"A": 1}},
                 {"cwd": ""}, {"term": "x y"}, {"idle_timeout_s": 59},
                 {"idle_timeout_s": CONF.terminal.max_idle_timeout_s + 1}, {"command": ["x"] * 257}):
        st, r = _terminal(term, sid, body)
        assert st == 400, (body, r)
    st, r = _terminal(term, sid, {"env": {"K": "v" * 7500}})
    assert st == 400 and "too large" in r["errors"][0]["detail"]
    st, r = call(term["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    assert _terminal(term, sid)[0] in (404, 409)


def test_without_a_proxy_url_or_the_data_path_the_cloud_offers_no_terminals(term):
    sid = _sandbox(term)
    CONF.set_override("base_url", "", group="wsproxy")
    st, r = _terminal(term, sid)
    assert st == 501 and "no terminals" in r["errors"][0]["detail"]
    CONF.set_override("base_url", term["base"], group="wsproxy")
    CONF.set_override("data_path", "rpc", group="api")
    assert _terminal(term, sid)[0] == 501


def test_a_template_without_terminal_support_closes_with_4501(term):
    sid = _sandbox(term)
    _guest(term, sid).no_pty = True
    c, _ = _open(term, sid)
    assert _closed(c) == (4501, "this sandbox's template has no terminal support")
    assert term["agent"]._streams_open == 0 and _shim(term, sid).streams_open() == 0


def test_a_paused_sandbox_takes_no_terminal_until_resumed(term):
    sid = _sandbox(term)
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})[0] == 200
    c, _ = _open(term, sid)
    assert _closed(c) == (4409, "the sandbox cannot take a terminal now")
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})[0] == 200
    c, _ = _open(term, sid)
    assert c.recv(timeout=5)[0] == "text"
    c.close()


def test_snapshot_and_suspend_are_refused_while_a_terminal_is_open(term):
    sid = _sandbox(term)
    c, _ = _open(term, sid)
    assert c.recv(timeout=5)[0] == "text"
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/snapshots", {})
    assert st == 409 and "terminal is open" in r["errors"][0]["detail"], r
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})
    assert st == 409 and "terminal is open" in r["errors"][0]["detail"], r
    c.close()
    assert _wait(lambda: _shim(term, sid).streams_open() == 0)
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200


def test_a_suspended_sandbox_wakes_for_a_terminal(term):
    sid = _sandbox(term)
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200
    assert _shim(term, sid).state == "suspended"
    c, _ = _open(term, sid)
    assert _shim(term, sid).state == "running" and c.recv(timeout=5)[0] == "text"
    c.close()


def test_a_delete_ends_its_terminals(term):
    sid = _sandbox(term)
    c, _ = _open(term, sid)
    assert c.recv(timeout=5)[0] == "text"
    st, r = call(term["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    assert _closed(c) == (4410, "the session was ended by its host")
    assert _wait(lambda: term["agent"]._streams_open == 0)


def test_a_rule_that_denies_the_command_denies_the_terminal(term):
    rules = [{"id": "no-bash", "source": "api", "kind": "exec.request", "match": {"cmdline": "bash"},
              "action": "deny", "message": "no shells"}]
    sid = _sandbox(term, metadata={"rules": rules})
    c, _ = _open(term, sid, {"command": ["/bin/bash"]})
    assert _closed(c) == (4403, "a rule of the sandbox denied it")
    assert any(e["kind"] == "rule.deny" for e in _events(term, sid))
    assert not getattr(_guest(term, sid), "pty_requests", [])           # nothing started in the guest


def test_terminals_are_limited_per_sandbox_and_per_host(term):
    CONF.set_override("max_streams_per_sandbox", 1, group="agent")
    sid = _sandbox(term)
    c1, _ = _open(term, sid)
    assert c1.recv(timeout=5)[0] == "text"
    c2, _ = _open(term, sid)
    assert _closed(c2) == (4429, "too many terminals in this sandbox")
    c1.close()
    assert _wait(lambda: term["agent"]._streams_open == 0)
    CONF.set_override("max_streams", 0, group="agent")
    c3, _ = _open(term, sid)
    assert _closed(c3) == (4429, "too many terminals on the sandbox's host")


def test_the_proxy_limits_sessions_per_project(term):
    term["proxy"].max_per_project = 1
    sid = _sandbox(term)
    c1, _ = _open(term, sid)
    assert c1.recv(timeout=5)[0] == "text"
    c2, _ = _open(term, sid)
    assert _closed(c2) == (4429, "too many terminals")
    c1.close()


def _direct_token(term, sid, idle, url=None, argv=None):
    """A token as the API mints it (the agent's request signed and sealed in it), with an idle timeout below the
    API's 60 s floor (for the test's time)."""
    from sandredu.common.datapath import sign

    nonce = __import__("uuid").uuid4().hex
    exp = int(time.time()) + 40
    args = {"sandbox_id": sid, "nonce": nonce, "expires": exp, "session_id": "s-idle", "argv": argv or [], "env": {},
            "cwd": None, "cols": 80, "rows": 24, "term": None, "idle_timeout_s": idle, "user_id": "alice",
            "request_id": "req-x"}
    body = json.dumps({"context": {"request_id": "req-x", "user_id": "alice", "project_id": "p1"}, "args": args})
    auth = sign(derive_host_key(SECRET, "node1"), "POST", "/v1/stream/terminal", body.encode())
    tok, _ = wstoken.mint(wstoken.token_key(SECRET), {"k": "terminal", "sid": sid, "prj": "p1", "usr": "alice",
                                                      "sess": "s-idle", "url": url or term["dp_url"], "idle": idle,
                                                      "body": body, "auth": auth}, 40, nonce=nonce)
    return tok


def test_an_idle_terminal_closes_with_4408_and_says_so(term):
    sid = _sandbox(term)
    c = WSClient.connect(f"{term['base']}/v1/sandboxes/{sid}/terminal", _direct_token(term, sid, 1))
    assert c.recv(timeout=5)[0] == "text"
    t0 = time.monotonic()
    assert _closed(c) == (4408, "idle timeout")
    assert time.monotonic() - t0 < 8
    assert _wait(lambda: [e["data"]["reason"] for e in _events(term, sid) if e["kind"] == "terminal.close"]
                 in (["idle"], ["client"]))


def test_input_wakes_an_idle_paused_vm_and_counts_as_activity(term):
    sid = _sandbox(term)
    c, _ = _open(term, sid)
    assert c.recv(timeout=5)[0] == "text"
    shim = _shim(term, sid)
    with shim._lock:                     # what the idle loop does
        shim.engine.pause(shim.handle)
        shim.state = "paused"
        shim._auto_paused = True
    before = shim._last_busy
    c.send_bytes(b"wake up\n")
    assert _until(c, b"wake up\n")
    assert shim.state == "running" and not shim._auto_paused and shim._last_busy > before
    assert any(e["kind"] == "vm.resumed" and e["data"].get("reason") == "auto: terminal input"
               for e in _events(term, sid))
    c.close()


def test_a_large_output_arrives_whole(term):
    sid = _sandbox(term)
    c, _ = _open(term, sid)
    assert c.recv(timeout=5)[0] == "text"
    c.send_bytes(b"flood 500000\n")
    got = _until(c, b"flood 500000\n")
    while got.count(b"x") < 500000:
        kind, data = c.recv(timeout=5)
        assert kind == "bytes"
        got += data
    assert got.count(b"x") == 500000
    c.close()


def test_the_proxy_answers_its_health_check(term):
    port = int(term["base"].rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b"GET /healthcheck HTTP/1.1\r\nHost: x\r\n\r\n")
        assert s.recv(200).startswith(b"HTTP/1.1 200 OK")


def test_a_stream_request_with_a_bad_signature_is_refused_by_the_agent(term):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", term["dp"].server_address[1], timeout=5)
    body = json.dumps({"args": {"sandbox_id": "x"}}).encode()
    from sandredu.common.datapath import sign
    conn.request("POST", "/v1/stream/terminal", body=body,
                 headers={"X-Sandredu-Auth": sign("wrong-key", "POST", "/v1/stream/terminal", body)})
    assert conn.getresponse().status == 401


def test_the_agent_refuses_a_nonce_it_has_seen(term):
    sid = _sandbox(term)
    agent = term["agent"]
    from sandredu.common import context

    n = "b" * 32
    s, _ = agent.stream_open(context.get_admin_context(), "terminal", sid, n, int(time.time()) + 60,
                             session_id="s1")
    with pytest.raises(Exception, match="used already"):
        agent.stream_open(context.get_admin_context(), "terminal", sid, n, int(time.time()) + 60, session_id="s2")
    with pytest.raises(Exception, match="expired"):
        agent.stream_open(context.get_admin_context(), "terminal", sid, "c" * 32, int(time.time()) - 3600,
                          session_id="s3")
    s.close()
    agent.stream_closed("")


# -- the review's findings (security review of 9c11d51) ---------------------------------------------------------------

def test_f1_a_client_that_leaves_before_ready_leaves_no_stream_behind(term):
    sid = _sandbox(term)
    for _ in range(3):
        st, r = _terminal(term, sid)
        c = WSClient.connect(r["terminal"]["url"], r["terminal"]["token"])
        c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, __import__("struct").pack("ii", 1, 0))
        c.sock.close()                                       # a reset, right after the 101
    assert _wait(lambda: term["agent"]._streams_open == 0 and _shim(term, sid).streams_open() == 0, 10), \
        (term["agent"]._streams_open, _shim(term, sid).streams_open())
    assert _wait(lambda: term["proxy"].sessions == 0, 10)    # its own threads end a moment after the agent's
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/snapshots", {})
    assert st != 409 or "terminal" not in json.dumps(r)


def test_f2_terminals_need_tls_to_the_agents_unless_an_operator_allows_plain(term):
    sid = _sandbox(term)
    CONF.set_override("allow_plain_agents", False, group="wsproxy")
    st, r = _terminal(term, sid)
    assert st == 501 and "TLS" in r["errors"][0]["detail"] and "127.0.0.1" not in json.dumps(r), r
    term["proxy"].allow_plain_agents = False
    c = WSClient.connect(f"{term['base']}/v1/sandboxes/{sid}/terminal", _direct_token(term, sid, 60))
    assert _closed(c) == (4501, "terminals need TLS to the sandbox's host on this cloud")
    assert term["agent"]._streams_open == 0


def test_f2_a_terminal_goes_to_an_agent_over_tls(term, tmp_path):
    from sandredu.agent.datapath import DataPathServer
    from tests.unit.test_terminal import _self_signed

    cert, key = _self_signed()
    (tmp_path / "c.pem").write_bytes(cert)
    (tmp_path / "k.pem").write_bytes(key)
    dp = DataPathServer(term["agent"], "127.0.0.1", 0, derive_host_key(SECRET, "node1"),
                        cert_file=str(tmp_path / "c.pem"), key_file=str(tmp_path / "k.pem"))
    dp.start()
    try:
        term["proxy"].allow_plain_agents = False
        term["proxy"].ca_file = str(tmp_path / "c.pem")
        sid = _sandbox(term)
        # agent.test is the certificate's name; it resolves here as 127.0.0.1 only through the URL's host
        url = f"https://localhost:{dp.server_address[1]}"
        import ssl as _ssl
        ctx = _ssl.create_default_context(cafile=str(tmp_path / "c.pem"))
        ctx.check_hostname = False                           # the test certificate names agent.test, not localhost
        term["proxy"]._ssl = ctx
        c = WSClient.connect(f"{term['base']}/v1/sandboxes/{sid}/terminal", _direct_token(term, sid, 60, url=url))
        assert c.recv(timeout=5)[0] == "text"
        c.send_bytes(b"over tls\n")
        assert _until(c, b"over tls\n")
        c.close()
    finally:
        dp.shutdown()
        dp.server_close()


def test_f3_the_proxy_holds_only_the_token_key_and_cannot_sign_for_an_agent(term):
    from sandredu.cmd import wsproxy as cmd

    CONF.set_override("token_key", wstoken.token_key(SECRET), group="wsproxy")
    CONF.set_override("secret", "", group="data_path")
    assert cmd.token_keys() == [wstoken.token_key(SECRET)]
    # the agent's key cannot be had from the token key: a request signed with the token key is refused
    import http.client

    from sandredu.common.datapath import sign
    conn = http.client.HTTPConnection("127.0.0.1", term["dp"].server_address[1], timeout=5)
    body = b'{"args": {}}'
    conn.request("POST", "/v1/stream/terminal", body=body,
                 headers={"X-Sandredu-Auth": sign(wstoken.token_key(SECRET), "POST", "/v1/stream/terminal", body)})
    assert conn.getresponse().status == 401


def test_f4_a_client_that_stops_reading_is_closed(term):
    term["proxy"].ping_interval_s = 5
    sid = _sandbox(term)
    st, r = _terminal(term, sid)
    c = WSClient.connect(r["terminal"]["url"], r["terminal"]["token"])
    c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    assert c.recv(timeout=5)[0] == "text"
    c.send_bytes(b"flood 50000000\n")                         # far more than the buffers hold; never read
    assert _wait(lambda: term["proxy"].sessions == 0, 30), term["proxy"].sessions
    c.sock.close()
    assert _wait(lambda: term["agent"]._streams_open == 0, 20)


def test_f5_a_guest_that_never_answers_the_open_gives_its_slot_back(term, monkeypatch):
    from sandredu.shim import core

    monkeypatch.setattr(core.Shim, "STREAM_OPEN_S", 1.0)
    sid = _sandbox(term)
    guest = _guest(term, sid)
    real = guest._pty

    def silent(c, req):
        from sandredu.common.framing import send_frame
        for _ in range(6):                                   # frames of another request, never the answer
            send_frame(c, {"id": 999999, "type": "noise", "ok": True})
            time.sleep(0.3)

    guest._pty = silent
    c, _ = _open(term, sid)
    code, _reason = _closed(c)
    assert code == 1011
    assert _wait(lambda: _shim(term, sid).streams_open() == 0 and _shim(term, sid)._calls == 0, 5)
    guest._pty = real
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/snapshots", {})
    assert st != 409 or "terminal" not in json.dumps(r), r


def test_f7_a_rule_on_shells_denies_the_default_terminal(term):
    rules = [{"id": "no-bash", "source": "api", "kind": "exec.request", "match": {"cmdline": "bash"},
              "action": "deny", "message": "no shells"}]
    sid = _sandbox(term, metadata={"rules": rules})
    c, _ = _open(term, sid)
    assert _closed(c) == (4403, "a rule of the sandbox denied it")
    opened = [e for e in _events(term, sid) if e["kind"] == "terminal.open"][-1]["data"]
    assert opened["argv"] == ["/bin/bash", "-l"] and opened["login_shell"] is True
    sid2 = _sandbox(term, metadata={"rules": [{"id": "no-terminals", "source": "api", "kind": "exec.request",
                                               "match": {"terminal": "True"}, "action": "deny"}]})
    c, _ = _open(term, sid2, {"command": ["/usr/bin/top"]})
    assert _closed(c)[0] == 4403


def test_f8_the_agent_caps_streams_per_project(term):
    CONF.set_override("max_streams_per_project", 1, group="agent")
    sid = _sandbox(term)
    c1, _ = _open(term, sid)
    assert c1.recv(timeout=5)[0] == "text"
    c2, _ = _open(term, sid)
    assert _closed(c2) == (4429, "too many terminals on the sandbox's host")
    c1.close()
    assert _wait(lambda: term["agent"]._streams_by_project == {}, 10)


def test_f9_the_guests_pid_reaches_the_client_only_as_a_number(term):
    sid = _sandbox(term)
    guest = _guest(term, sid)
    real = guest._pty

    def odd_pid(c, req):
        from sandredu.common.framing import send_frame
        send_frame(c, {"id": req["id"], "type": "pty_opened", "ok": True, "pid": "<img src=x onerror=alert(1)>"})
        c.recv(10)

    guest._pty = odd_pid
    c, _ = _open(term, sid)
    kind, ready = c.recv(timeout=5)
    assert kind == "text" and json.loads(ready)["pid"] is None
    c.close()
    guest._pty = real


def test_f11_a_garbled_handshake_does_not_disturb_the_proxy(term):
    port = int(term["base"].rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b"GET /v1/sandboxes/x/terminal HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
                  b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                  b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: \xff\xfe\r\n\r\n")
        s.settimeout(5)
        try:
            s.recv(100)
        except OSError:
            pass
    sid = _sandbox(term)                                     # the next session works
    c, _ = _open(term, sid)
    assert c.recv(timeout=5)[0] == "text"
    c.close()


def test_a_message_in_one_packet_with_the_answer_to_the_upgrade_is_read_at_once():
    """A refusal after the upgrade (too many terminals) is sent right behind the 101, so both often come in one packet:
    its reason was lost ("connection lost"), and any other first message waited for the next one."""
    from wsproto import ConnectionType, WSConnection
    from wsproto.events import AcceptConnection, CloseConnection, Request, TextMessage

    def serve(listener, *events):
        sock, _ = listener.accept()
        ws, asked = WSConnection(ConnectionType.SERVER), False
        while not asked:
            ws.receive_data(sock.recv(65536))
            asked = any(isinstance(e, Request) for e in ws.events())
        sock.sendall(b"".join(ws.send(e) for e in (AcceptConnection(), *events)))
        return sock

    def first(*events, hang_up):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            got = []
            t = threading.Thread(target=lambda: got.append(serve(listener, *events)), daemon=True)
            t.start()
            c = WSClient.connect(f"ws://127.0.0.1:{listener.getsockname()[1]}/x", "tok")
            t.join(5)
            if hang_up:
                got[0].close()
            try:
                return c.recv(timeout=2)
            finally:
                c.sock.close()
                got[0].close()

    assert first(CloseConnection(code=4429, reason="too many terminals"), hang_up=True) == ("close", (4429, "too many terminals"))
    assert first(TextMessage(data="ready"), hang_up=False) == ("text", "ready")

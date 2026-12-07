"""Secrets bound to hosts (docs/secrets.md): their checks, the sandbox's CA, the request rewriter, the egress proxy's
interception (real TLS both ways on localhost), the owner process's guest files and the API."""

import datetime
import json
import socket
import ssl
import threading
import types

import pytest

from sandredu.shim import egress
from sandredu.shim import secrets as sec
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)

PH = "sandredu-ph-" + "a" * 32
PH2 = "sandredu-ph-" + "b" * 32
VALUE = "sk-live-0123456789abcdef"


# -- checks ----------------------------------------------------------------------------------------------------------

def test_secrets_are_checked_and_errors_never_name_a_value():
    ok = sec.validate([{"name": "API_KEY", "value": VALUE, "hosts": ["API.Example.com.", "api.example.com"]}])
    assert ok == [{"name": "API_KEY", "value": VALUE, "hosts": ["api.example.com"]}]
    bad = [
        "x", [{"name": "lower", "value": "v", "hosts": ["a.b"]}],
        [{"name": "K", "value": "line\r\nX-Injected: 1", "hosts": ["a.b"]}],
        [{"name": "K", "value": "v\x00", "hosts": ["a.b"]}], [{"name": "K", "value": "é", "hosts": ["a.b"]}],
        [{"name": "K", "value": "", "hosts": ["a.b"]}], [{"name": "K", "value": "v" * 8193, "hosts": ["a.b"]}],
        [{"name": "K", "value": "v", "hosts": []}], [{"name": "K", "value": "v", "hosts": ["*.b.com"]}],
        [{"name": "K", "value": "v", "hosts": ["1.2.3.4"]}], [{"name": "K", "value": "v", "hosts": ["localhost"]}],
        [{"name": "K", "value": "v", "hosts": ["a.b"], "extra": 1}],
        [{"name": "K", "value": "v", "hosts": ["a.b"]}, {"name": "K", "value": "w", "hosts": ["a.b"]}],
        [{"name": f"K{i}", "value": "v", "hosts": ["a.b"]} for i in range(17)],
    ]
    for b in bad:
        with pytest.raises(sec.SecretError) as e:
            sec.validate(b)
        assert "X-Injected" not in str(e.value) and "\x00" not in str(e.value)
    assert sec.PLACEHOLDER_RE.fullmatch(sec.new_placeholder())


# -- the CA ----------------------------------------------------------------------------------------------------------

def _handshake(server_ctx, client_ctx, name):
    a, b = socket.socketpair()
    out = {}

    def serve():
        try:
            s = server_ctx.wrap_socket(a, server_side=True)
            out["alpn"] = s.selected_alpn_protocol()
            s.close()
        except (ssl.SSLError, OSError) as e:
            out["server_error"] = e

    t = threading.Thread(target=serve)
    t.start()
    try:
        c = client_ctx.wrap_socket(b, server_hostname=name)
        c.close()
        return out
    finally:
        b.close()
        t.join(5)
        a.close()


def _client_trusting(pem: bytes, tmp_path):
    p = tmp_path / "ca.pem"
    p.write_bytes(pem)
    ctx = ssl.create_default_context(cafile=str(p))
    ctx.set_alpn_protocols(["h2", "http/1.1"])
    return ctx


def test_the_sandbox_ca_signs_only_for_its_bound_hosts(tmp_path):
    from cryptography import x509

    a = sec.Authority(["api.example.com", "git.example.org"], tmp_path)
    cert = x509.load_pem_x509_certificate(a.pem)
    nc = cert.extensions.get_extension_for_class(x509.NameConstraints)
    assert nc.critical and sorted(n.value for n in nc.value.permitted_subtrees) == ["api.example.com",
                                                                                    "git.example.org"]
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    client = _client_trusting(a.pem, tmp_path)
    out = _handshake(a.server_context("api.example.com"), client, "api.example.com")
    assert out.get("alpn") == "http/1.1"                       # HTTP/2 is never offered on an intercepted connection
    with pytest.raises(sec.SecretError):
        a.server_context("other.example.com")
    assert not list((tmp_path / "tls").iterdir())             # the leaf's key file is gone once loaded


def test_even_the_cas_own_key_signs_nothing_a_client_accepts_outside_the_bound_hosts(tmp_path):
    """The name constraints hold in OpenSSL: a leaf for another name, signed with the CA's key, is refused."""
    a = sec.Authority(["api.example.com"], tmp_path)
    a.hosts = ["api.example.com", "evil.example.net"]          # past the guard, as a stolen key would be
    rogue = a._leaf_context("evil.example.net")
    with pytest.raises(ssl.SSLCertVerificationError, match="(?i)name constraint|permitted|excluded"):
        _handshake(rogue, _client_trusting(a.pem, tmp_path), "evil.example.net")


# -- the request rewriter --------------------------------------------------------------------------------------------

def _rw(host="api.example.com"):
    return sec.RequestRewriter(host, [("KEY", PH, VALUE)])


def _feed_bytewise(rw, data: bytes) -> bytes:
    return b"".join(rw.feed(data[i:i + 1]) for i in range(len(data)))


def test_placeholders_in_header_values_are_replaced_and_nothing_else_is():
    body = f"payload with {PH}".encode()
    req = (f"POST /v1/{PH}?q={PH} HTTP/1.1\r\nHost: api.example.com\r\nAuthorization: Bearer {PH}\r\n"
           f"X-Other: {PH2}\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
    req2 = f"GET /x HTTP/1.1\r\nhost: API.example.com:443\r\nx-api-key: {PH}{PH}\r\n\r\n".encode()
    rw = _rw()
    out = _feed_bytewise(rw, req + req2)
    assert out == (req + req2).replace(f"Bearer {PH}".encode(), f"Bearer {VALUE}".encode()).replace(
        f"x-api-key: {PH}{PH}".encode(), f"x-api-key: {VALUE}{VALUE}".encode())
    assert f"/v1/{PH}?q={PH}".encode() in out and body in out and PH2.encode() in out     # path, body, others kept
    assert (rw.requests, rw.replaced, rw.used) == (2, 3, {"KEY"})


def test_a_chunked_body_and_its_trailers_pass_and_the_next_request_is_rewritten():
    req = (f"POST /u HTTP/1.1\r\nHost: api.example.com\r\nTransfer-Encoding: chunked\r\n\r\n"
           f"5\r\nhello\r\n{len(PH):x};ext=1\r\n{PH}\r\n0\r\nX-Trailer: {PH}\r\n\r\n"
           f"GET / HTTP/1.1\r\nHost: api.example.com\r\nAuthorization: {PH}\r\n\r\n").encode()
    out = _feed_bytewise(_rw(), req)
    assert out.count(PH.encode()) == 2 and out.endswith(f"Authorization: {VALUE}\r\n\r\n".encode())


@pytest.mark.parametrize("req,why", [
    (b"GET / HTTP/1.1\r\nHost: evil.example.net\r\n\r\n", "Host"),
    (b"GET / HTTP/1.1\r\nHost: api.example.com\r\nHost: evil.example.net\r\n\r\n", "Host"),
    (b"GET / HTTP/1.1\r\n\r\n", "Host"),
    (b"GET https://evil.example.net/ HTTP/1.1\r\nHost: api.example.com\r\n\r\n", "origin-form"),
    (b"CONNECT evil.example.net:443 HTTP/1.1\r\nHost: api.example.com\r\n\r\n", "CONNECT"),
    (b"POST / HTTP/1.1\r\nHost: api.example.com\r\nContent-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n",
     "both"),
    (b"POST / HTTP/1.1\r\nHost: api.example.com\r\nContent-Length: 3\r\nContent-Length: 4\r\n\r\n", "Content-Length"),
    (b"POST / HTTP/1.1\r\nHost: api.example.com\r\nTransfer-Encoding: gzip, chunked\r\n\r\n", "chunked"),
    (b"GET / HTTP/1.1\r\nHost: api.example.com\r\nX-A: 1\r\n folded\r\n\r\n", "folded"),
    (b"GET / HTTP/1.1\r\nHost: api.example.com\r\nBad Name: 1\r\n\r\n", "header name"),
    (b"GET / HTTP/2.0\r\nHost: api.example.com\r\n\r\n", "HTTP/1.1"),
    (b"POST / HTTP/1.1\r\nHost: api.example.com\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", "chunk size"),
    # security review of 118efbb, finding 1: bare LF and CR, which a lenient upstream takes as line ends
    (b"POST /echo HTTP/1.1\r\nHost: api.example.com\r\nContent-Length: 120\r\nX: a\n\nleak=\r\n"
     b"Authorization: Bearer " + PH.encode() + b"\r\n\r\n", "bare CR or LF"),
    (b"POST /echo HTTP/1.1\nHost: api.example.com\r\nAuthorization: " + PH.encode() + b"\r\n\r\n", "bare CR or LF"),
    (b"GET / HTTP/1.1\r\nHost: api.example.com\r\nX: a\rb\r\n\r\n", "bare CR or LF"),
    (b"GET / HTTP/1.0\r\nHost: api.example.com\r\n\r\n", "HTTP/1.1"),
    (b"POST / HTTP/1.1\r\nHost: api.example.com\r\nTransfer-Encoding: chunked\r\n\r\n0\r\nX: a\n\nGET / HTTP/1.1\r\n",
     "bare CR or LF"),
    (b"POST / HTTP/1.1\r\nHost: api.example.com\r\nTransfer-Encoding: chunked\r\n\r\n5\n\r\n", "bare CR or LF"),
])
def test_requests_that_could_send_the_secret_elsewhere_or_smuggle_are_refused(req, why):
    with pytest.raises(sec.Refused, match=why):
        _feed_bytewise(_rw(), req)


def test_oversized_headers_are_refused_and_an_upgrade_passes_the_rest_untouched():
    with pytest.raises(sec.Refused, match="64 KiB"):
        _rw().feed(b"GET / HTTP/1.1\r\nHost: api.example.com\r\nX: " + b"a" * 70000)
    rw = _rw()
    up = f"GET /ws HTTP/1.1\r\nHost: api.example.com\r\nUpgrade: websocket\r\nAuthorization: {PH}\r\n\r\n".encode()
    out = rw.feed(up) + rw.feed(f"anything {PH} goes".encode())
    assert out.endswith(f"anything {PH} goes".encode()) and f"Authorization: {VALUE}".encode() in out


# -- the egress proxy's interception --------------------------------------------------------------------------------

def _test_ca(tmp_path, name):
    """An upstream server's CA and certificate for `name`, as a public one would be (the proxy is told to trust it)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test public CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(1).not_valid_before(now - datetime.timedelta(hours=1))
          .not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(2)
            .not_valid_before(now - datetime.timedelta(hours=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    (tmp_path / "up-ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "up.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(tmp_path / "up-ca.pem"), str(tmp_path / "up.pem")


class Upstream:
    """A TLS server on localhost that answers each HTTP/1.1 request with 200 and records what it got."""

    def __init__(self, certfile):
        self.got = []
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]

        def serve():
            while True:
                try:
                    c, _ = self.sock.accept()
                except OSError:
                    return
                try:
                    s = ctx.wrap_socket(c, server_side=True)
                    data = b""
                    while b"\r\n\r\n" not in data:
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    self.got.append(data)
                    s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                    s.close()
                except (ssl.SSLError, OSError):
                    c.close()

        threading.Thread(target=serve, daemon=True).start()


@pytest.fixture
def intercepting(tmp_path, monkeypatch):
    up_ca, up_cert = _test_ca(tmp_path, "api.example.com")
    upstream = Upstream(up_cert)
    log = []
    p = egress.EgressProxy("ns-test", log_event=lambda src, kind, data: log.append((kind, dict(data))) or
                           {"seq": len(log)}, decide=lambda data: types.SimpleNamespace(allowed=True),
                           peek_timeout=0.5)
    clean = sec.validate([{"name": "KEY", "value": VALUE, "hosts": ["api.example.com"]}])
    clean[0]["placeholder"] = PH
    ic = sec.Interceptor(clean, tmp_path, upstream_ca_file=up_ca)
    p.set_interceptor(ic)
    real_connect = socket.create_connection
    tried = []

    def connect(addr, timeout=None):
        tried.append(addr)
        return real_connect(("127.0.0.1", upstream.port), timeout=timeout)     # the "public" address, here

    monkeypatch.setattr(egress, "original_dst", lambda conn: ("93.184.216.34", 443))
    monkeypatch.setattr(egress.socket, "create_connection", connect)
    monkeypatch.setattr(p, "_addresses", lambda host: ["93.184.216.34"])
    return {"proxy": p, "log": log, "upstream": upstream, "ca": ic.authority.pem, "tried": tried, "tmp": tmp_path}


def _guest_request(env, request: bytes, sni="api.example.com"):
    p = env["proxy"]
    guest, inner = socket.socketpair()
    p._open = 1
    t = threading.Thread(target=p._handle_counted, args=(inner,), daemon=True)
    t.start()
    ctx = _client_trusting(env["ca"], env["tmp"])
    answer = b""
    try:
        g = ctx.wrap_socket(guest, server_hostname=sni)
        g.sendall(request)
        while True:
            chunk = g.recv(65536)
            if not chunk:
                break
            answer += chunk
        g.close()
    except (ssl.SSLError, OSError) as e:
        answer = repr(e).encode()
    t.join(10)
    return answer


def test_a_request_to_a_bound_host_gets_the_secret_and_the_guest_never_sees_it(intercepting):
    env = intercepting
    answer = _guest_request(env, f"GET /v1/models HTTP/1.1\r\nHost: api.example.com\r\nx-api-key: {PH}\r\n\r\n"
                            .encode())
    assert answer.startswith(b"HTTP/1.1 200 OK") and VALUE.encode() not in answer
    got = env["upstream"].got[-1]
    assert f"x-api-key: {VALUE}".encode() in got and PH.encode() not in got
    kinds = {k: d for k, d in env["log"]}
    assert kinds["egress.connect"]["intercepted"] is True and kinds["egress.connect"]["secrets"] == ["KEY"]
    close = kinds["egress.close"]
    assert (close["requests"], close["replaced"], close["secrets_used"]) == (1, 1, ["KEY"])
    assert VALUE not in json.dumps(env["log"])                       # never in the event log


def test_a_request_with_another_host_header_is_refused_and_nothing_is_sent(intercepting):
    env = intercepting
    _guest_request(env, f"GET / HTTP/1.1\r\nHost: evil.example.net\r\nAuthorization: {PH}\r\n\r\n".encode())
    assert env["upstream"].got == [] or all(VALUE.encode() not in g for g in env["upstream"].got)
    errs = [d for k, d in env["log"] if k == "egress.error"]
    assert errs and "Host is not the bound host" in errs[0]["error"] and VALUE not in json.dumps(env["log"])


def test_an_upstream_that_does_not_verify_gets_nothing(intercepting, tmp_path):
    env = intercepting
    other_ca, _ = _test_ca(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, "api.example.com")
    env["proxy"].interceptor.client_context = ssl.create_default_context(cafile=other_ca)   # a different trust
    _guest_request(env, f"GET / HTTP/1.1\r\nHost: api.example.com\r\nAuthorization: {PH}\r\n\r\n".encode())
    errs = [d for k, d in env["log"] if k == "egress.error"]
    assert errs and "did not verify" in errs[0]["error"] and env["upstream"].got == []


def test_a_host_no_secret_is_bound_to_is_spliced_untouched(intercepting, monkeypatch):
    env = intercepting
    spliced = []
    monkeypatch.setattr(env["proxy"], "_connect_and_splice",
                        lambda conn, ip, port, rec, entry, t0: spliced.append((ip, port)) or conn.close())
    _guest_request(env, b"GET / HTTP/1.1\r\nHost: other.example.com\r\n\r\n", sni="other.example.com")
    assert spliced == [("93.184.216.34", 443)]
    assert not any(d.get("intercepted") for k, d in env["log"])


def test_a_name_that_does_not_resolve_to_the_destination_is_never_intercepted(intercepting, monkeypatch):
    env = intercepting
    monkeypatch.setattr(env["proxy"], "_addresses", lambda host: [])       # the sandbox's resolver does not know it
    spliced = []
    monkeypatch.setattr(env["proxy"], "_connect_and_splice",
                        lambda conn, ip, port, rec, entry, t0: spliced.append((ip, port)) or conn.close())
    _guest_request(env, f"GET / HTTP/1.1\r\nHost: api.example.com\r\nAuthorization: {PH}\r\n\r\n".encode())
    assert spliced and not any(d.get("intercepted") for k, d in env["log"])


# -- the owner process -----------------------------------------------------------------------------------------------

def _sandbox(stack, env=None):  # noqa: F811
    call(stack["app"], "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "t", **({"env": env} if env else {})})
    assert st == 201, r
    stack["app"].drain()
    return r["sandbox"]["id"]


class _Proxy:
    def __init__(self):
        self.interceptors = []

    def set_interceptor(self, i):
        self.interceptors.append(i)


def test_the_owner_process_gives_the_guest_placeholders_and_its_ca_and_keeps_values_to_itself(stack):  # noqa: F811
    sid = _sandbox(stack, env={"FOO": "bar"})
    shim = stack["agent"].shims.clients[sid].shim
    guest = stack["agent"].engines["fake"].guests[sid]
    guest.files["/etc/ssl/certs/ca-certificates.crt"] = b"-----BEGIN CERTIFICATE-----\nsystem\n-----END CERTIFICATE-----"
    with pytest.raises(Exception, match="no egress proxy"):
        shim.set_secrets([{"name": "KEY", "value": VALUE, "hosts": ["api.example.com"]}])
    shim.egress = _Proxy()
    r = shim.set_secrets([{"name": "KEY", "value": VALUE, "hosts": ["api.example.com"]}])
    assert r == {"secrets": [{"name": "KEY", "hosts": ["api.example.com"]}],
                 "ca_bundles": ["/etc/ssl/certs/ca-certificates.crt"]}
    env_file = guest.files["/run/sandredu-env"].decode()
    ph = [line.split("=", 1)[1] for line in env_file.splitlines() if line.startswith("KEY=")][0]
    assert sec.PLACEHOLDER_RE.fullmatch(ph) and "FOO=bar\n" in env_file
    assert "NODE_EXTRA_CA_CERTS=/etc/sandredu/secrets-ca.pem" in env_file
    assert "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt" in env_file
    bundle = guest.files["/etc/ssl/certs/ca-certificates.crt"]
    assert bundle.startswith(b"-----BEGIN CERTIFICATE-----\nsystem") and bundle.count(sec.Authority.__name__.encode()) == 0
    assert bundle.count(b"sandredu sandbox secrets CA: begin") == 1
    assert guest.files["/etc/sandredu/secrets-ca.pem"] == shim.egress.interceptors[-1].authority.pem
    for f in guest.files.values():                                   # nowhere in the guest
        assert VALUE.encode() not in f
    # replaced: the placeholder stays, the CA is new, the bundle keeps one block
    shim.set_secrets([{"name": "KEY", "value": "sk-rotated-1", "hosts": ["api.example.com", "x.example.org"]}])
    env2 = guest.files["/run/sandredu-env"].decode()
    assert f"KEY={ph}\n" in env2
    assert guest.files["/etc/ssl/certs/ca-certificates.crt"].count(b"sandredu sandbox secrets CA: begin") == 1
    shim.set_secrets([])
    assert b"sandredu sandbox secrets CA" not in guest.files["/etc/ssl/certs/ca-certificates.crt"]
    assert "KEY=" not in guest.files["/run/sandredu-env"].decode() and shim.egress.interceptors[-1] is None
    ev = json.dumps(shim.events())
    assert VALUE not in ev and "sk-rotated-1" not in ev and '"secrets.set"' in ev
    assert not any(e["kind"] == "file.write" for e in shim.events())     # no file.write records of its own writes
    with pytest.raises(ValueError, match="FOO"):
        shim.set_secrets([{"name": "FOO", "value": VALUE, "hosts": ["api.example.com"]}])


# -- the API ---------------------------------------------------------------------------------------------------------

@pytest.fixture
def with_proxy(monkeypatch):
    from sandredu.shim import core

    real = core.Shim.set_secrets

    def set_secrets(self, secrets, request_id=None):
        if self.egress is None:
            self.egress = _Proxy()
        return real(self, secrets, request_id=request_id)

    monkeypatch.setattr(core.Shim, "set_secrets", set_secrets)


def test_a_create_with_secrets_shows_their_names_and_hosts_and_stores_no_value(stack, with_proxy):  # noqa: F811
    call(stack["app"], "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "t", "secrets": [
        {"name": "KEY", "value": VALUE, "hosts": ["api.example.com"]}]})
    assert st == 201, r
    sb = r["sandbox"]
    assert sb["secrets"] == [{"name": "KEY", "hosts": ["api.example.com"]}] and "secrets_ms" in sb["timings"]
    from sandredu.common import context
    from sandredu.db import api as db
    row = db.sandbox_get(context.get_admin_context(), sb["id"])
    assert VALUE not in json.dumps(row, default=str)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action",
                 {"action": "secrets", "secrets": [{"name": "OTHER", "value": "v2", "hosts": ["b.example.com"]}]})
    assert st == 200 and r["sandbox"]["secrets"] == [{"name": "OTHER", "hosts": ["b.example.com"]}], r
    assert "v2" not in json.dumps(db.sandbox_get(context.get_admin_context(), sb["id"]), default=str)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action", {"action": "secrets", "secrets": []})
    assert st == 200 and r["sandbox"]["secrets"] == []
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action",
                {"action": "secrets", "secrets": []}, project="p2")[0] == 404
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sb['id']}/action",
                {"action": "secrets", "secrets": []}, roles="reader")[0] == 403


def test_bad_secrets_are_refused_before_anything_is_made_and_a_sandbox_without_a_proxy_is_deleted(stack):  # noqa: F811
    call(stack["app"], "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    for secrets, env in (([{"name": "K", "value": "a\nb", "hosts": ["a.example.com"]}], None),
                         ([{"name": "K", "value": "v", "hosts": ["a.example.com"]}], {"K": "x"})):
        st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "t", "secrets": secrets,
                                                             **({"env": env} if env else {})})
        assert st == 400 and "a\nb" not in json.dumps(r), r
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "t", "secrets": [
        {"name": "K", "value": VALUE, "hosts": ["a.example.com"]}]})
    assert st == 409 and "egress proxy" in r["errors"][0]["detail"] and VALUE not in json.dumps(r), r
    st, lst = call(stack["app"], "GET", "/v1/sandboxes")
    assert [s for s in lst["sandboxes"] if s["status"] not in ("deleted", "deleting")] == []


def test_f1_a_bare_lf_desync_never_puts_the_value_where_the_guest_reads_it(intercepting):
    """The review's reproduction, as it ran through the proxy: one request the rewriter would have taken whole, which
    a lenient upstream ends at the bare LF pair and reads the rewritten Authorization line as its body."""
    env = intercepting
    req = (b"POST /echo HTTP/1.1\r\nHost: api.example.com\r\nContent-Length: 120\r\nX: a\n\nleak=\r\n"
           b"Authorization: Bearer " + PH.encode() + b"\r\n\r\n" + b"p" * 120)
    answer = _guest_request(env, req)
    assert VALUE.encode() not in answer and all(VALUE.encode() not in g for g in env["upstream"].got)
    errs = [d for k, d in env["log"] if k == "egress.error"]
    assert errs and "bare CR or LF" in errs[0]["error"]


def test_a_suspended_sandbox_wakes_for_its_secrets(stack, with_proxy, monkeypatch):  # noqa: F811
    """Review of 792338a, finding 5 (the same code as SSH keys): the wake ran under this request's own take of the
    row, waited WAKE_WAIT_S for it and answered 409, and the sandbox stayed suspended."""
    import time as _t

    from sandredu.api.app import API

    monkeypatch.setattr(API, "WAKE_WAIT_S", 3.0)
    sid = _sandbox(stack)
    assert call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200
    t0 = _t.monotonic()
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action",
                 {"action": "secrets", "secrets": [{"name": "KEY", "value": VALUE, "hosts": ["api.example.com"]}]})
    assert st == 200, r
    assert _t.monotonic() - t0 < 2.5
    assert r["sandbox"]["status"] == "running" and r["sandbox"]["secrets"] == [{"name": "KEY",
                                                                               "hosts": ["api.example.com"]}]

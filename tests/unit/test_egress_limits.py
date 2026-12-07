"""Egress proxy limits (security review, finding 5): connections per sandbox, a connect rate, local targets refused,
idle connections closed. The proxy runs inside a network namespace in production; these drive its parts directly."""

import socket
import threading
import time
import types

from sandredu.shim import egress
from sandredu.shim.egress import EgressProxy


def _proxy(**kw):
    log = []
    p = EgressProxy("ns-test", log_event=lambda src, kind, data: log.append((kind, data)) or {"seq": len(log)},
                    decide=lambda data: types.SimpleNamespace(allowed=True), **kw)
    return p, log


def test_open_connections_and_rate_are_capped():
    p, _ = _proxy(max_connections=2, connect_rate=1.0)
    assert p._admit() is None and p._admit() is None
    assert p._admit() == "busy"
    p._open = 0
    p._tokens = 0.0
    assert p._admit() == "rate"


def test_refusals_are_counted_and_noted_once_a_minute(monkeypatch):
    p, log = _proxy()
    clock = [100.0]
    monkeypatch.setattr(egress.time, "monotonic", lambda: clock[0])
    for reason in ("busy", "busy", "rate", "local"):
        a, b = socket.socketpair()
        p._refuse(b, reason)
        a.close()
    clock[0] += 61
    a, b = socket.socketpair()
    p._refuse(b, "busy")
    a.close()
    notes = [d for k, d in log if k == "egress.refused"]
    assert len(notes) == 2
    assert notes[0]["refused"] == {"busy": 1, "rate": 0, "local": 0}
    assert notes[1]["refused"] == {"busy": 2, "rate": 1, "local": 1}


def test_local_targets_are_refused():
    p, _ = _proxy(port=15001)
    assert p._local("10.250.0.9", 15001)            # the proxy's own port: it would connect to itself
    assert p._local("127.0.0.1", 80) and p._local("0.0.0.0", 443) and p._local("224.0.0.251", 5353)
    assert not p._local("93.184.216.34", 443) and not p._local("10.250.0.1", 53)
    # link-local: the metadata service and the sandbox's own addresses are refused, DNS to the resolver is not
    assert p._local("169.254.169.254", 80) and p._local("169.254.0.2", 22) and p._local("169.254.0.1", 80)
    assert not p._local(egress.RESOLVER, 53)
    assert p._local("fe80::1", 80)


def test_upstream_connections_send_small_writes_at_once(monkeypatch):
    # Nagle on the proxy's upstream socket would hold a guest's small write until the server's delayed ACK
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    monkeypatch.setattr(egress, "original_dst", lambda conn: ("127.0.0.1", port))
    made = []
    real = socket.create_connection

    def create_connection(*a, **kw):
        made.append(real(*a, **kw))
        return made[-1]

    monkeypatch.setattr(egress.socket, "create_connection", create_connection)
    p, _ = _proxy(peek_timeout=0.05)
    monkeypatch.setattr(p, "_local", lambda ip, port: False)
    guest, inner = socket.socketpair()
    p._open = 1
    t = threading.Thread(target=p._handle_counted, args=(inner,), daemon=True)
    t.start()
    upstream, _ = srv.accept()
    try:
        guest.sendall(b"hello")
        assert upstream.recv(5) == b"hello"
        assert made and made[0].getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0
    finally:
        guest.close()
        upstream.close()
        t.join(5)
        srv.close()


def test_idle_connections_are_closed(monkeypatch):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    monkeypatch.setattr(egress, "original_dst", lambda conn: ("127.0.0.1", port))
    p, log = _proxy(idle_timeout_s=0.3, peek_timeout=0.05)
    monkeypatch.setattr(p, "_local", lambda ip, port: False)
    guest, inner = socket.socketpair()
    p._open = 1
    t = threading.Thread(target=p._handle_counted, args=(inner,), daemon=True)
    t.start()
    upstream, _ = srv.accept()
    try:
        guest.sendall(b"hello")
        assert upstream.recv(5) == b"hello"
        t0 = time.monotonic()
        t.join(5)
        assert not t.is_alive() and time.monotonic() - t0 < 3
        assert p._open == 0
        closes = [d for k, d in log if k == "egress.close"]
        assert closes and closes[0]["bytes_up"] == 5
    finally:
        guest.close()
        upstream.close()
        srv.close()


def test_a_name_that_resolves_to_a_link_local_address_is_refused(monkeypatch):
    # the link-local check saw only the address the guest connected to; the name in Host (or SNI) then sent the
    # connection to whatever that name resolves to, the metadata address included (found by review, 2026-11-07)
    tried = []

    def create_connection(addr, timeout=None):
        tried.append(addr)
        raise OSError("no network here")

    monkeypatch.setattr(egress, "original_dst", lambda conn: ("203.0.113.9", 80))
    monkeypatch.setattr(egress.socket, "create_connection", create_connection)
    p, log = _proxy(peek_timeout=0.5, resolver="169.254.0.1")
    monkeypatch.setattr(p, "_addresses",
                        lambda host: ["169.254.169.254"] if host == "meta.attacker.example" else [])
    guest, inner = socket.socketpair()
    guest.sendall(b"GET /latest/meta-data/ HTTP/1.1\r\nHost: meta.attacker.example\r\n\r\n")
    p._open = 1
    t = threading.Thread(target=p._handle_counted, args=(inner,), daemon=True)
    t.start()
    t.join(5)
    guest.close()
    assert ("169.254.169.254", 80) not in tried and tried == []
    refused = [d for k, d in log if k == "egress.refused"]
    assert refused and refused[0]["refused"]["local"] == 1

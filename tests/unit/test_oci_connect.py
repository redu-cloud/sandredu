"""How a template build connects to a registry (sandredu/templates/oci.py, Fetcher._tcp_connect): every address the
name resolves to is checked first, as before; then both address families in turn, a new attempt every quarter second
while none has connected, each with a short connect timeout of its own. Measured on production (27 Nov 2026): IPv6 TCP
from the controllers got no answer at all, Docker Hub resolves IPv6 first, and with one 60 s connect per address a
build sat in "pulling" for minutes before it reached an IPv4 address."""

import http.server
import select
import socket
import threading
import time

import pytest

from sandredu.templates import oci


def test_the_families_take_turns_starting_with_the_first_address():
    assert oci.interleave(["2a00::1", "2a00::2", "2a00::3", "192.0.2.10", "192.0.2.11"]) == \
        ["2a00::1", "192.0.2.10", "2a00::2", "192.0.2.11", "2a00::3"]
    assert oci.interleave(["192.0.2.10", "2a00::1", "2a00::2"]) == ["192.0.2.10", "2a00::1", "2a00::2"]
    assert oci.interleave(["2a00::1"]) == ["2a00::1"] and oci.interleave([]) == []


class _Ok(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):  # noqa: N802
        type(self).seen.append(self.path)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def addresses():
    """A port P with: on 127.0.0.2 a listener whose accept queue is full, so Linux drops each new SYN and a connect
    gets no answer (as production's IPv6 did); on 127.0.0.1 a registry that answers 200."""
    for _ in range(20):
        tarpit = socket.socket()
        tarpit.bind(("127.0.0.2", 0))
        port = tarpit.getsockname()[1]
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Ok)
            break
        except OSError:
            tarpit.close()
    else:
        pytest.skip("no port free on both 127.0.0.1 and 127.0.0.2")
    tarpit.listen(0)
    filler = socket.create_connection(("127.0.0.2", port), timeout=2)      # the queue's one place, never accepted
    probe = socket.socket()
    probe.setblocking(False)
    probe.connect_ex(("127.0.0.2", port))
    try:
        poll = select.poll()                     # not select(): the full suite's process holds more than 1024 fds
        poll.register(probe, select.POLLOUT)
        hangs = not poll.poll(1000)                                     # not connected, not refused, in 1 s
    finally:
        probe.close()
    if not hangs:
        tarpit.close()
        filler.close()
        server.server_close()
        pytest.skip("this kernel answers a SYN to a full accept queue: no address that hangs here")
    _Ok.seen = []
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield port
    server.shutdown()
    server.server_close()
    filler.close()
    tarpit.close()


def test_an_address_that_never_answers_costs_a_stagger_not_a_timeout(addresses):
    port = addresses
    f = oci.Fetcher(address_ok=lambda ip: True, allow_http=True,
                    resolve_override={"registry.test": ["127.0.0.2", "127.0.0.1"]})
    t0 = time.monotonic()
    conn, resp, _ = f.get(f"http://registry.test:{port}/v2/")
    took = time.monotonic() - t0
    assert resp.status == 200 and resp.read() == b"ok"
    conn.close()
    # before: socket.create_connection(timeout=60) on 127.0.0.2 first, a minute before the second address
    assert took < 2.0, took
    assert _Ok.seen == ["/v2/"]


def test_every_address_is_checked_before_any_is_tried(addresses):
    port = addresses
    f = oci.Fetcher(address_ok=lambda ip: ip != "127.0.0.2", allow_http=True,
                    resolve_override={"registry.test": ["127.0.0.1", "127.0.0.2"]})
    with pytest.raises(oci.BuildError, match="not a host this cloud can reach"):
        f.get(f"http://registry.test:{port}/v2/")
    assert _Ok.seen == []                    # the allowed one was not tried either


def test_when_no_address_answers_the_build_fails_in_seconds_naming_each(addresses):
    port = addresses
    f = oci.Fetcher(address_ok=lambda ip: True, allow_http=True, connect_timeout=1.0,
                    resolve_override={"registry.test": ["127.0.0.2", "127.0.0.3"]})
    t0 = time.monotonic()
    with pytest.raises(oci.BuildError, match="could not be connected to") as e:
        f.get(f"http://registry.test:{port}/v2/")
    assert time.monotonic() - t0 < 3.0
    assert "127.0.0.2: no answer in 1 s" in e.value.detail
    assert "127.0.0.3" in e.value.detail                 # nothing listens there: refused at once


def test_through_the_resolver_too(addresses, monkeypatch):
    # the production path: getaddrinfo's order (an address that never answers first), no override
    port = addresses
    real = socket.getaddrinfo

    def getaddrinfo(host, p, *a, **kw):
        if host != "registry.test":
            return real(host, p, *a, **kw)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p)) for ip in ("127.0.0.2", "127.0.0.1")]
    monkeypatch.setattr(oci.socket, "getaddrinfo", getaddrinfo)
    f = oci.Fetcher(address_ok=lambda ip: True, allow_http=True, timeout=10.0)
    t0 = time.monotonic()
    conn, resp, _ = f.get(f"http://registry.test:{port}/v2/")
    took = time.monotonic() - t0
    assert resp.status == 200 and resp.read() == b"ok"
    conn.close()
    assert took < 2.0, took                  # before: the read timeout (here 10 s) spent on 127.0.0.2 first


# -- the review of 27 Nov ----------------------------------------------------------------------------------------------
class _NoIPv6(oci.Fetcher):
    """A kernel without IPv6 (ipv6.disable=1): making the socket fails, while the resolver still gives AAAA answers."""

    def _socket(self, family):
        import errno

        if family == socket.AF_INET6:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
        return super()._socket(family)


def test_a_family_the_kernel_cannot_open_is_skipped(addresses):
    # finding 1: the failed socket() left the loop, and the IPv4 attempt under way was closed with it
    port = addresses
    for order in (["::1", "127.0.0.1"], ["127.0.0.2", "::1", "127.0.0.1"]):
        f = _NoIPv6(address_ok=lambda ip: True, allow_http=True, resolve_override={"registry.test": order})
        t0 = time.monotonic()
        conn, resp, _ = f.get(f"http://registry.test:{port}/v2/")
        assert resp.status == 200 and time.monotonic() - t0 < 2.0, order
        conn.close()


class _Again(oci.Fetcher):
    """A connect that returns EAGAIN (a TCP connect does that only when it failed): its socket must never be used."""

    def _socket(self, family):
        real = super()._socket(family)

        class Proxy:
            def __getattr__(self, name):
                return getattr(real, name)

            def connect_ex(self, addr):
                import errno

                if addr[0] == "127.0.0.3":
                    return errno.EAGAIN
                return real.connect_ex(addr)
        return Proxy()


def test_a_connect_that_returns_eagain_is_a_failure(addresses):
    # finding 3: taken for "under way", such a socket polled writable, counted as connected, and TLS was never done
    port = addresses
    f = _Again(address_ok=lambda ip: True, allow_http=True,
               resolve_override={"registry.test": ["127.0.0.3", "127.0.0.1"]})
    conn, resp, _ = f.get(f"http://registry.test:{port}/v2/")
    assert resp.status == 200 and _Ok.seen == ["/v2/"]
    conn.close()


def _tarpit(ip, port):
    s = socket.socket()
    s.bind((ip, port))
    s.listen(0)
    filler = socket.create_connection((ip, port), timeout=2)
    return s, filler


def test_at_most_two_attempts_are_under_way(addresses):
    # finding 2: with every attempt under way at once, a registry name resolving to other hosts' addresses had the
    # control plane probe 16 silent ports in 4 s. Two at a time: the fourth address waits for one to time out
    port = addresses
    held = [_tarpit(ip, port) for ip in ("127.0.0.3", "127.0.0.4")]
    try:
        f = oci.Fetcher(address_ok=lambda ip: True, allow_http=True, connect_timeout=1.0,
                        resolve_override={"registry.test": ["127.0.0.2", "127.0.0.3", "127.0.0.4", "127.0.0.1"]})
        t0 = time.monotonic()
        conn, resp, _ = f.get(f"http://registry.test:{port}/v2/")
        took = time.monotonic() - t0
        assert resp.status == 200
        conn.close()
        # all at once: 0.75 s (3 staggers); two at a time: the 4th starts when the 2nd times out, at 0.25 + 1 s
        assert 1.15 < took < 2.5, took
    finally:
        for s, filler in held:
            filler.close()
            s.close()

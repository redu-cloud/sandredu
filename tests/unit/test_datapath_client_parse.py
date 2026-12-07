"""The API's side of the data path sends its request and reads the agent's answer without http.client's machinery
(redu's speed plan of 4 Dec 2026, S3 M3; datapath_client._post), with the same bytes on the wire. Pinned against a
scripted agent:
- the request is byte for byte what http.client sent;
- an answer read by its Content-Length whatever pieces it comes in; Connection: close and HTTP/1.0 close;
- every answer this exchange does not take raises as http.client would, and the connection is not kept."""

import http.client
import socket
import threading
import time

import pytest

from sandredu.agent import datapath_client as dpc
from sandredu.common import context

OK = b"HTTP/1.1 200 OK\r\nServer: BaseHTTP/0.6 Python/3.12.3\r\nContent-Type: application/json\r\nContent-Length: 15\r\n\r\n"


def _read_request(conn):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            length = int(v)
    while len(body) < length:
        body += conn.recv(65536)
    return head + b"\r\n\r\n" + body


def _agent(answers):
    """A scripted agent on one connection: for each request, the next answer's pieces, sent apart (None closes it)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = []

    def run():
        conn, _ = srv.accept()
        with conn:
            for pieces in answers:
                req = _read_request(conn)
                if req is None:
                    return
                got.append(req)
                for piece in pieces:
                    if piece is None:
                        conn.shutdown(socket.SHUT_RDWR)
                        return
                    conn.sendall(piece)
                    time.sleep(0.003)
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1], got


def _conn(port):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.connect()
    return c


def test_the_request_is_byte_for_byte_what_http_client_sent():
    body = b'{"context": {}, "args": {"sandbox_id": "s1"}}'
    headers = {"Content-Type": "application/json", "X-Sandredu-Signature": "v1:abc"}
    port, got = _agent([[OK + b'{"result": "x"}'], [OK + b'{"result": "x"}']])
    c = _conn(port)
    c.request("POST", "/v1/call/claim", body=body, headers=headers)
    assert c.getresponse().read() == b'{"result": "x"}'
    status, data, close = dpc._post(c, f"127.0.0.1:{port}", "/v1/call/claim", headers, body)
    assert (status, data, close) == (200, b'{"result": "x"}', False)
    assert got[0] == got[1], got


def test_an_answer_in_pieces_is_read_by_its_length_and_the_connection_kept():
    answer = OK + b'{"result": "x"}'
    pieces = [answer[i:i + 1] for i in range(len(OK) + 3)] + [answer[len(OK) + 3:]]
    port, _ = _agent([pieces, [answer]])
    c = _conn(port)
    assert dpc._post(c, "h", "/v1/call/x", {}, b"{}") == (200, b'{"result": "x"}', False)
    assert dpc._post(c, "h", "/v1/call/x", {}, b"{}") == (200, b'{"result": "x"}', False)    # the same connection


@pytest.mark.parametrize("head, close", [
    (b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\n", True),
    (b"HTTP/1.1 200 OK\r\nconnection: Keep-Alive, Close\r\nContent-Length: 2\r\n\r\n", True),
    (b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n", True),
    (b"HTTP/1.0 200 OK\r\nConnection: keep-alive\r\nContent-Length: 2\r\n\r\n", False),
    (b"HTTP/1.1 500 Internal Server Error\r\ncontent-length: 2\r\n\r\n", False),
])
def test_what_closes_the_connection(head, close):
    port, _ = _agent([[head + b"{}"]])
    status, data, closes = dpc._post(_conn(port), "h", "/v1/call/x", {}, b"{}")
    assert data == b"{}" and closes is close and status in (200, 500)


@pytest.mark.parametrize("pieces, error", [
    ([None], http.client.RemoteDisconnected),                                          # closed before any byte
    ([b"HTTP/1.1 200 OK\r\nContent-Le", None], http.client.IncompleteRead),            # in the head
    ([OK + b'{"res', None], http.client.IncompleteRead),                               # in the body
    ([b"HTTP/1.1 200 OK\r\n\r\n{}"], http.client.HTTPException),                       # no Content-Length
    ([b"HTTP/1.1 200 OK\r\n\r\n"], http.client.HTTPException),                         # nor a body after it
    ([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}"], http.client.HTTPException),
    ([b"HTTP/1.1 200 OK\r\nContent-Length: two\r\n\r\n{}"], http.client.HTTPException),
    ([b"HTTP/1.1 200 OK\r\nContent-Length: -2\r\n\r\n{}"], http.client.HTTPException),
    ([b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{}"], http.client.HTTPException),
    ([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}{}"], http.client.HTTPException),   # more than announced
    ([b"HTTP/1.1 200 OK\r\nno colon here\r\nContent-Length: 2\r\n\r\n{}"], http.client.HTTPException),
    ([b"ICY 200 OK\r\nContent-Length: 2\r\n\r\n{}"], http.client.BadStatusLine),
    ([b"HTTP/1.1 2000 OK\r\nContent-Length: 2\r\n\r\n{}"], http.client.BadStatusLine),
    ([b"HTTP/1.1 2x0 OK\r\nContent-Length: 2\r\n\r\n{}"], http.client.BadStatusLine),
    # digits outside ASCII (latin-1 decodes 0xb2 to a superscript two): isdigit() takes them, int() does not
    ([b"HTTP/1.1 2\xb20 OK\r\nContent-Length: 2\r\n\r\n{}"], http.client.BadStatusLine),
    ([b"HTTP/1.1 200 OK\r\nContent-Length: \xb2\r\n\r\n{}"], http.client.HTTPException),
    ([b"HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"], http.client.BadStatusLine),
    ([b"HTTP/1.1 200 OK\r\nX: " + b"a" * (dpc.MAX_HEAD + 10) + b"\r\nContent-Length: 2\r\n\r\n{}"],
     http.client.LineTooLong),
])
def test_an_answer_this_exchange_does_not_take_raises_as_http_client_would(pieces, error):
    port, _ = _agent([pieces])
    with pytest.raises(error):
        dpc._post(_conn(port), "h", "/v1/call/x", {}, b"{}")


def test_through_the_client_a_bad_answer_is_raised_and_its_connection_not_kept():
    port, _ = _agent([[OK + b'{"res', None]])
    c = dpc.DataPathClient("secret")
    url = f"http://127.0.0.1:{port}"
    with pytest.raises(http.client.IncompleteRead):
        c.call(url, "claim", context.RequestContext(project_id="p1"), {"sandbox_id": "s1"}, timeout=5)
    assert not c._pool().get(url)
    # and an answer that closes is not kept either, one that keeps is
    port, _ = _agent([[b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 15\r\n\r\n" + b'{"result": "x"}']])
    url = f"http://127.0.0.1:{port}"
    assert c.call(url, "claim", context.RequestContext(project_id="p1"), {}, timeout=5) == "x"
    assert not c._pool().get(url)
    port, _ = _agent([[OK + b'{"result": "x"}']])
    url = f"http://127.0.0.1:{port}"
    assert c.call(url, "claim", context.RequestContext(project_id="p1"), {}, timeout=5) == "x"
    assert len(c._pool()[url]) == 1


def test_a_head_that_never_ends_is_refused_once_past_its_bound():
    """A broken agent sending header bytes without end: refused once the head passes MAX_HEAD, not read on."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def run():
        conn, _ = srv.accept()
        with conn:
            _read_request(conn)
            try:
                # past the bound, then quiet: read on without the bound, the call would wait out its timeout
                conn.sendall(b"HTTP/1.1 200 OK\r\nX: " + b"a" * (dpc.MAX_HEAD + 65536))
            except OSError:
                pass
            stop.wait(10)
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    try:
        c = _conn(srv.getsockname()[1])
        c.sock.settimeout(2)
        with pytest.raises(http.client.LineTooLong):
            dpc._post(c, "h", "/v1/call/x", {}, b"{}")
    finally:
        stop.set()

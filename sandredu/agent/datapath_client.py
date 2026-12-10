"""The API's end of the direct data path (P14): signed HTTP calls to an agent, with keep-alive connections.

Errors come back as the same exception classes the RPC path raises (ShimError, sandredu exceptions, a timeout that
the API maps to 504), so callers do not care which path carried the call. Only a failure to connect falls back to
RPC (nothing was sent, so nothing can run twice).
"""

from __future__ import annotations

import http.client
import json
import select
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any, Optional

import oslo_messaging as messaging

from sandredu.common import exception
from sandredu.common.datapath import HEADER, sign
from sandredu.shim.client import ShimError

IDLE_MAX_S = 50.0   # below the agent's 120 s keep-alive timeout
# Idle connections kept per agent in an API process. One pool per process, shared by its threads (3 Dec 2026: with a
# pool per thread, 203 of 578 calls on a live cloud opened a new connection, about 0.5 ms each, the API having 8 threads
# in each of its processes); the agent's [data_path] max_connections bounds every process's together.
IDLE_PER_HOST = 8


class ConnectFailed(Exception):
    """Could not open a connection to the agent: the request was not sent."""


class RemoteError(Exception):
    """Any other error raised by the agent; shaped like oslo.messaging's RemoteError for the API's mapping."""

    def __init__(self, exc_type: str, value: str):
        super().__init__(f"{exc_type}: {value}")
        self.exc_type = exc_type
        self.value = value


def _rebuild(err: dict[str, Any]) -> Exception:
    name, msg = err.get("type") or "Exception", err.get("message") or ""
    if name == "ShimError":
        kw = err.get("kwargs") or {}
        return ShimError(kw.get("code") or "internal", kw.get("message") or msg, kw.get("rule"))
    cls = getattr(exception, name, None)
    if isinstance(cls, type) and issubclass(cls, exception.SandreduException):
        e = cls.__new__(cls)
        Exception.__init__(e, msg)
        e.kwargs = err.get("kwargs") or {}
        return e
    return RemoteError(name, msg)


def _dropped(conn: http.client.HTTPConnection) -> bool:
    """True if the server closed this idle keep-alive connection (readable at EOF), as urllib3 checks: with poll(),
    which takes any descriptor. select() refuses one above FD_SETSIZE (1024) with ValueError, read here as dropped, so
    a process holding more than 1024 descriptors reused no connection at all (measured 3 Dec 2026: the data path's
    keep-alive tests failed at descriptor 1055 after a few hundred test stacks in one process)."""
    if conn.sock is None:
        return True
    try:
        p = select.poll()
        p.register(conn.sock, select.POLLIN)
        return bool(p.poll(0))
    except (OSError, ValueError):
        return True


# an answer's head (status line and headers) is at most this long; the agent's are about 150 bytes
MAX_HEAD = 65536


def _post(conn: http.client.HTTPConnection, host: str, path: str, headers: dict[str, str],
          body: bytes) -> tuple[int, bytes, bool]:
    """One POST on `conn`'s socket and its answer, without http.client's request and response machinery (redu's speed
    plan of 4 Dec 2026, S3 M3: http.client parses an answer's headers through the email package, about 0.2 ms a call
    on this side). The same bytes on the wire as http.client's request (Host, Accept-Encoding: identity,
    Content-Length, then `headers`), and the answer read by its Content-Length, the only framing the agent's data path
    answers with (datapath._Handler._send). Returns (status, body, whether the agent closes the connection). Raises
    as http.client would: RemoteDisconnected for a connection closed before any answer, IncompleteRead for one closed
    in the middle, another HTTPException for an answer that is not one this exchange takes (no or two
    Content-Lengths, chunked, a head longer than MAX_HEAD, more bytes than announced, a bad status line)."""
    sock = conn.sock
    head = [f"POST {path} HTTP/1.1", f"Host: {host}", "Accept-Encoding: identity", f"Content-Length: {len(body)}"]
    head += [f"{k}: {v}" for k, v in headers.items()]
    sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
    buf = bytearray()
    while True:
        end = buf.find(b"\r\n\r\n")
        if end >= 0:
            break
        if len(buf) > MAX_HEAD:
            raise http.client.LineTooLong("the answer's head")
        chunk = sock.recv(65536)
        if not chunk:
            if not buf:
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            raise http.client.IncompleteRead(bytes(buf))
        buf += chunk
    if end > MAX_HEAD:
        raise http.client.LineTooLong("the answer's head")
    lines = bytes(buf[:end]).decode("latin-1").split("\r\n")
    first = lines[0].split(None, 2)
    if len(first) < 2 or first[0] not in ("HTTP/1.1", "HTTP/1.0") or len(first[1]) != 3 \
            or not (first[1].isascii() and first[1].isdigit()):     # int() refuses other digits, past the handler
        raise http.client.BadStatusLine(lines[0])
    status, close, length = int(first[1]), first[0] == "HTTP/1.0", None
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep:
            raise http.client.HTTPException(f"a header line without a colon: {line[:80]!r}")
        name, value = name.strip().lower(), value.strip()
        if name == "content-length":
            if length is not None or not (value.isascii() and value.isdigit()):
                raise http.client.HTTPException("the answer's Content-Length is missing a number or given twice")
            length = int(value)
        elif name == "connection":
            tokens = {t.strip().lower() for t in value.split(",")}
            if "close" in tokens:
                close = True
            elif "keep-alive" in tokens:
                close = False
        elif name == "transfer-encoding":
            raise http.client.HTTPException("a chunked answer, which the data path never sends")
    if length is None:
        raise http.client.HTTPException("an answer without Content-Length")
    out = bytearray(buf[end + 4:])
    if len(out) > length:
        raise http.client.HTTPException("more bytes than the answer's Content-Length")
    while len(out) < length:
        chunk = sock.recv(min(length - len(out), 1 << 20))
        if not chunk:
            raise http.client.IncompleteRead(bytes(out), length - len(out))
        out += chunk
    return status, bytes(out), close


class DataPathClient:
    def __init__(self, secret: str, connect_timeout: float = 2.0, ca_file: Optional[str] = None):
        self.secret = secret
        self.connect_timeout = connect_timeout
        self.ca_file = ca_file
        self._ssl: Optional[ssl.SSLContext] = None
        self._lock = threading.Lock()
        self._idle: dict[str, list[tuple[http.client.HTTPConnection, float]]] = {}

    def _ssl_context(self) -> ssl.SSLContext:
        if self._ssl is None:
            self._ssl = ssl.create_default_context(cafile=self.ca_file)
        return self._ssl

    def _pool(self) -> dict[str, list[tuple[http.client.HTTPConnection, float]]]:
        """This process's idle connections per agent, each with when it was last used, the most recent last. A
        connection is in it only while no call uses it (_take takes it out, _give puts it back), so the threads share
        them without ever sharing one at the same time."""
        return self._idle

    def _take(self, key: str) -> Optional[http.client.HTTPConnection]:
        """An idle connection to `key` still open and used within IDLE_MAX_S, the most recent first (the likeliest to
        be open); one too old or closed by the agent is closed and the next tried. None when there is none."""
        while True:
            with self._lock:
                idle = self._idle.get(key)
                if not idle:
                    return None
                conn, used_at = idle.pop()
            if time.monotonic() - used_at < IDLE_MAX_S and not _dropped(conn):
                return conn
            conn.close()

    def _give(self, key: str, conn: http.client.HTTPConnection) -> None:
        """A connection back after its call; beyond IDLE_PER_HOST idle ones to that agent, the oldest are closed."""
        with self._lock:
            idle = self._idle.setdefault(key, [])
            idle.append((conn, time.monotonic()))
            extra = idle[:-IDLE_PER_HOST]
            del idle[:-IDLE_PER_HOST]
        for old, _ in extra:
            old.close()

    def _conn(self, scheme: str, netloc: str, timeout: float) -> http.client.HTTPConnection:
        key = f"{scheme}://{netloc}"
        conn = self._take(key)
        if conn is not None:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            return conn
        if scheme == "https":
            conn = http.client.HTTPSConnection(netloc, timeout=self.connect_timeout, context=self._ssl_context())
        else:
            conn = http.client.HTTPConnection(netloc, timeout=self.connect_timeout)
        try:
            conn.connect()
        except ssl.SSLError:
            conn.close()
            raise                        # a certificate problem is an error, not a reason to use RPC
        except OSError as e:
            conn.close()
            raise ConnectFailed(f"{netloc}: {e}") from e
        conn.sock.settimeout(timeout)
        # small requests go out at once (http.client sends a bytes body with its headers; this covers the rest)
        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return conn

    def call(self, base_url: str, method: str, ctx: Any, args: dict[str, Any], timeout: float = 60.0,
             secret: Optional[str] = None) -> Any:
        """`secret`: the key to sign with (the target host's own key); default the client's."""
        u = urllib.parse.urlsplit(base_url)
        path = f"/v1/call/{method}"
        wire = ctx.to_wire() if hasattr(ctx, "to_wire") else (ctx.to_dict() if hasattr(ctx, "to_dict") else (ctx or {}))
        body = json.dumps({"context": wire,
                           "args": args}).encode()
        conn = self._conn(u.scheme or "http", u.netloc, timeout)
        try:
            status, data, will_close = _post(conn, u.netloc, path, {
                "Content-Type": "application/json", HEADER: sign(secret or self.secret, "POST", path, body)}, body)
        except TimeoutError as e:
            conn.close()
            raise messaging.MessagingTimeout(f"data path {method} to {u.netloc} timed out") from e
        except (OSError, http.client.HTTPException):
            conn.close()
            raise
        if will_close:
            conn.close()
        else:
            self._give(f"{u.scheme or 'http'}://{u.netloc}", conn)
        payload = json.loads(data or b"{}")
        if status == 200:
            return payload.get("result")
        err = payload.get("error") or {"type": "Exception", "message": f"HTTP {status}"}
        if status == 401:
            raise RemoteError("Unauthorized", f"agent refused the data path request: {err.get('message')}")
        raise _rebuild(err)


def agent_url(ctx: Any, host: str) -> Optional[str]:
    """The agent's advertised data path URL (from its host report), cached for 30 s (`sandredu.common.hoststate`)."""
    from sandredu.common import hoststate

    return (hoststate.get(ctx, host) or {}).get("data_url")

"""Minimal HTTP/1.1 client over a Unix socket, for VMM APIs (Firecracker, Cloud Hypervisor).

No dependencies beyond the standard library, and not http.client either: every owner process talks to its VMM at
start, and importing http.client (with the email package it pulls in) took 8.7 ms of each owner start on the bare
host (measured 2026-11-07, `python -X importtime`; issue #16). Both VMMs answer with a status line, headers, and a
body only with a Content-Length (their HTTP server is the same Rust crate, micro_http); a response without one is read
to the end of the connection, which this client asks the server to close.

One connection per request: the API server is local and cheap to connect to, and a fresh connection never inherits a
broken keep-alive state.
"""

from __future__ import annotations

import json
import socket
from typing import Any, Optional

from sandredu.common import uds

MAX_HEAD = 64 * 1024          # status line and headers
MAX_BODY = 16 * 1024 * 1024   # VMM API answers are small JSON documents


class APIError(Exception):
    def __init__(self, method: str, path: str, status: int, body: str):
        super().__init__(f"{method} {path} -> {status}: {body}")
        self.status = status
        self.body = body


def _request_bytes(method: str, path: str, payload: Optional[bytes]) -> bytes:
    lines = [f"{method} {path} HTTP/1.1", "Host: localhost", "Accept: application/json", "Connection: close"]
    if payload is not None:
        lines.append("Content-Type: application/json")
    lines.append(f"Content-Length: {len(payload or b'')}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + (payload or b"")


def _read_head(s: socket.socket, buf: bytes) -> tuple[int, dict[str, str], bytes]:
    """The next response head in `buf` and what follows it: (status, headers, rest)."""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            raise ConnectionError("the VMM closed the connection before a whole response head")
        buf += chunk
        if len(buf) > MAX_HEAD and b"\r\n\r\n" not in buf[:MAX_HEAD + 4]:
            raise ConnectionError("response head too long")
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
        raise ConnectionError(f"not an HTTP status line: {lines[0][:100]!r}")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return int(parts[1]), headers, rest


def _read_response(s: socket.socket) -> tuple[int, bytes]:
    """(status, body) of one HTTP/1.1 response; interim 1xx answers before it are skipped."""
    status, headers, rest = _read_head(s, b"")
    while 100 <= status < 200 and status != 101:
        status, headers, rest = _read_head(s, rest)
    if status in (101, 204, 304):
        return status, b""
    if "chunked" in headers.get("transfer-encoding", "").lower():
        return status, _read_chunked(s, rest)
    if "content-length" in headers:
        try:
            n = int(headers["content-length"])
        except ValueError:
            raise ConnectionError(f"bad Content-Length {headers['content-length'][:40]!r}") from None
        if n < 0 or n > MAX_BODY:
            raise ConnectionError(f"bad Content-Length {n}")
        while len(rest) < n:
            chunk = s.recv(min(65536, n - len(rest)))
            if not chunk:
                raise ConnectionError("the VMM closed the connection before the whole body")
            rest += chunk
        return status, rest[:n]
    while len(rest) <= MAX_BODY:                      # no length: the body ends with the connection
        chunk = s.recv(65536)
        if not chunk:
            return status, rest
        rest += chunk
    raise ConnectionError("response body too long")


def _read_chunked(s: socket.socket, buf: bytes) -> bytes:
    body = b""
    while True:
        while b"\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("the VMM closed the connection inside a chunked body")
            buf += chunk
        size_line, _, buf = buf.partition(b"\r\n")
        try:
            size = int(size_line.split(b";")[0].strip() or b"0", 16)
        except ValueError:
            raise ConnectionError(f"bad chunk size {size_line[:40]!r}") from None
        if size == 0:
            return body
        if size < 0 or len(body) + size > MAX_BODY:          # before reading it, not after
            raise ConnectionError("response body too long")
        while len(buf) < size + 2:
            chunk = s.recv(65536)
            if not chunk:
                raise ConnectionError("the VMM closed the connection inside a chunk")
            buf += chunk
        body += buf[:size]
        buf = buf[size + 2:]
        if len(body) > MAX_BODY:
            raise ConnectionError("response body too long")


class UnixHTTPClient:
    def __init__(self, socket_path: str, timeout: float = 30.0):
        self.socket_path = str(socket_path)
        self.timeout = timeout

    def call(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> Any:
        payload = json.dumps(body).encode() if body is not None else None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(self.timeout)
            uds.connect(s, self.socket_path)
            s.sendall(_request_bytes(method, path, payload))
            status, raw = _read_response(s)
        finally:
            s.close()
        data = raw.decode(errors="replace")
        if status >= 300:
            raise APIError(method, path, status, data)
        if data:
            try:
                return json.loads(data)
            except ValueError:
                return data
        return None

    def put(self, path: str, body: Optional[dict[str, Any]] = None) -> Any:
        return self.call("PUT", path, body)

    def patch(self, path: str, body: Optional[dict[str, Any]] = None) -> Any:
        return self.call("PATCH", path, body)

    def get(self, path: str) -> Any:
        return self.call("GET", path)

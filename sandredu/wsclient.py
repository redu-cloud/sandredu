"""A small blocking websocket client for sandredu-wsproxy (docs/terminal.md): the tests' client, and the CLI's.

    c = WSClient.connect(url, token)            # Authorization: Bearer <token>, subprotocol sandredu.terminal.v1
    c.send_bytes(b"ls\\n"); c.resize(120, 40)
    kind, data = c.recv()                       # ("bytes", b"..."), ("text", "{...}") or ("close", (code, reason))
"""

from __future__ import annotations

import socket
import ssl
import urllib.parse
from typing import Any, Optional

from wsproto import ConnectionType, WSConnection
from wsproto.events import (AcceptConnection, BytesMessage, CloseConnection, Ping, RejectConnection, RejectData,
                            Request, TextMessage)

PROTOCOL = "sandredu.terminal.v1"


class Refused(Exception):
    """The proxy refused the upgrade (an HTTP status, before any websocket)."""

    def __init__(self, status: int, body: bytes):
        super().__init__(f"HTTP {status}: {body[:200]!r}")
        self.status = status
        self.body = body


class WSClient:
    """One thread may send while another receives (the SSH pipe does): the websocket state and every write are taken
    under a lock; only the blocking read of the socket is not."""

    def __init__(self, sock: socket.socket, ws: WSConnection, subprotocol: Optional[str]):
        import threading

        self._lock = threading.Lock()
        self.sock = sock
        self.ws = ws
        self.subprotocol = subprotocol
        self._pending: list[tuple[str, Any]] = []
        self._text = ""
        self._bytes = bytearray()
        self.closed: Optional[tuple[int, str]] = None

    @classmethod
    def connect(cls, url: str, token: str, protocol: str = PROTOCOL, timeout: float = 10.0,
                token_in: str = "header", ssl_context: Optional[ssl.SSLContext] = None) -> "WSClient":
        """`token_in`: "header" (Authorization: Bearer) or "subprotocol" (sandredu.token.<token>, as a browser)."""
        u = urllib.parse.urlsplit(url)
        tls = u.scheme in ("wss", "https")
        port = u.port or (443 if tls else 80)
        sock = socket.create_connection((u.hostname, port), timeout=timeout)
        if tls:
            sock = (ssl_context or ssl.create_default_context()).wrap_socket(sock, server_hostname=u.hostname)
        ws = WSConnection(ConnectionType.CLIENT)
        protocols = [protocol]
        headers = []
        if token_in == "header":
            headers.append((b"authorization", f"Bearer {token}".encode()))
        else:
            protocols.append("sandredu.token." + token)
        target = u.path + (f"?{u.query}" if u.query else "")
        sock.sendall(ws.send(Request(host=u.netloc, target=target, subprotocols=protocols, extra_headers=headers)))
        status, body = None, bytearray()
        while True:
            data = sock.recv(65536)
            if not data:
                raise Refused(status or 0, bytes(body))
            ws.receive_data(data)
            for ev in ws.events():
                if isinstance(ev, AcceptConnection):
                    c = cls(sock, ws, ev.subprotocol)
                    return c
                if isinstance(ev, RejectConnection):
                    status = ev.status_code
                    if not ev.has_body:
                        raise Refused(status, b"")
                elif isinstance(ev, RejectData):
                    body += ev.data
                    if ev.body_finished:
                        raise Refused(status or 0, bytes(body))

    def _send(self, event) -> None:
        with self._lock:
            self.sock.sendall(self.ws.send(event))

    def send_bytes(self, data: bytes) -> None:
        self._send(BytesMessage(data=data))

    def send_text(self, text: str) -> None:
        self._send(TextMessage(data=text))

    def resize(self, cols: int, rows: int) -> None:
        import json

        self.send_text(json.dumps({"type": "resize", "cols": cols, "rows": rows}))

    def recv(self, timeout: Optional[float] = None) -> tuple[str, Any]:
        """The next message: ("bytes", data), ("text", str) or ("close", (code, reason)); a socket timeout raises."""
        if timeout is not None:
            self.sock.settimeout(timeout)
        while not self._pending:
            if self.closed is not None:
                return "close", self.closed
            with self._lock:
                events = list(self.ws.events())     # what came in one packet with the answer to the upgrade
            if not events:
                data = self.sock.recv(65536)
                if not data:
                    self.closed = (1006, "connection lost")
                    return "close", self.closed
                with self._lock:
                    self.ws.receive_data(data)
                    events = list(self.ws.events())
            for ev in events:
                if isinstance(ev, BytesMessage):
                    self._bytes += ev.data
                    if ev.message_finished:
                        self._pending.append(("bytes", bytes(self._bytes)))
                        self._bytes.clear()
                elif isinstance(ev, TextMessage):
                    self._text += ev.data
                    if ev.message_finished:
                        self._pending.append(("text", self._text))
                        self._text = ""
                elif isinstance(ev, Ping):
                    self._send(ev.response())
                elif isinstance(ev, CloseConnection):
                    self.closed = (ev.code, ev.reason or "")
                    try:
                        self._send(ev.response())
                    except Exception:  # noqa: BLE001
                        pass
                    self._pending.append(("close", self.closed))
        return self._pending.pop(0)

    def send_close(self, code: int = 1000) -> None:
        """Say the client is done, and keep reading until the server closes (what a pipe does at its input's end)."""
        try:
            if self.closed is None:
                self._send(CloseConnection(code=code))
        except Exception:  # noqa: BLE001
            pass

    def close(self, code: int = 1000) -> None:
        try:
            if self.closed is None:
                self._send(CloseConnection(code=code))
        except Exception:  # noqa: BLE001
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def pipe(client: WSClient, stdin: Any, stdout: Any) -> int:
    """An SSH ProxyCommand's job (docs/ssh.md): bytes from `stdin` to the websocket, the websocket's binary messages
    to `stdout` (a text message is never SSH's: skipped), until either ends. Returns 0 when the connection ended
    normally."""
    import threading

    def up() -> None:
        try:
            while True:
                chunk = stdin.read1(65536) if hasattr(stdin, "read1") else stdin.read(65536)
                if not chunk:
                    break
                client.send_bytes(chunk)
        except OSError:
            pass
        client.send_close()

    threading.Thread(target=up, daemon=True).start()
    try:
        while True:
            kind, data = client.recv()
            if kind == "bytes":
                stdout.write(data)
                stdout.flush()
            elif kind == "close":
                return 0 if data[0] in (1000, 1005) else 1
    finally:
        try:
            client.sock.close()
        except OSError:
            pass

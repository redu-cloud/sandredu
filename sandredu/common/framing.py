"""Length-prefixed JSON frames over a stream socket: 4-byte big-endian length, then UTF-8 JSON.

Used between sandredu-agent and sandredu-shim (Unix socket). The guest protocol uses the same framing.
"""

from __future__ import annotations

import json
import socket
import struct
from typing import Any, Optional

MAX_FRAME = 64 * 1024 * 1024


class FramingError(Exception):
    pass


def recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            if not buf:
                return None
            raise FramingError("connection closed mid-frame")
        buf += chunk
    return bytes(buf)


def recv_frame(sock: socket.socket) -> Optional[dict[str, Any]]:
    head = recv_exact(sock, 4)
    if head is None:
        return None
    (n,) = struct.unpack(">I", head)
    if n > MAX_FRAME:
        raise FramingError("frame too large")
    body = recv_exact(sock, n)
    if body is None:
        raise FramingError("connection closed mid-frame")
    return json.loads(body)


def send_frame(sock: socket.socket, obj: dict[str, Any]) -> None:
    data = json.dumps(obj, separators=(",", ":"), default=str).encode()
    if len(data) > MAX_FRAME:
        raise FramingError("frame too large")
    sock.sendall(struct.pack(">I", len(data)) + data)

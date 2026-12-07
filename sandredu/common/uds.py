"""Unix socket paths longer than sun_path (108 bytes) are common under deep state directories. Connect and bind
through /proc/self/fd/<directory fd>/<name>, which keeps the path short (Linux only)."""

from __future__ import annotations

import os
import socket

_LIMIT = 100


def _short(path: str):
    if len(os.fsencode(path)) < _LIMIT:
        return path, None
    d, name = os.path.split(path)
    fd = os.open(d or ".", os.O_PATH | os.O_DIRECTORY)
    return f"/proc/self/fd/{fd}/{name}", fd


def connect(sock: socket.socket, path: str) -> None:
    p, fd = _short(str(path))
    try:
        sock.connect(p)
    finally:
        if fd is not None:
            os.close(fd)


def bind(sock: socket.socket, path: str) -> None:
    p, fd = _short(str(path))
    try:
        sock.bind(p)
    finally:
        if fd is not None:
            os.close(fd)

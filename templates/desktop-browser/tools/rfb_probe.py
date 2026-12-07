#!/usr/bin/env python3
"""Log in to the desktop the way a noVNC browser tab does, and optionally save a screenshot.

Path: a WebSocket to websockify (noVNC's port, 6080), which carries RFB (the VNC protocol) to the VNC server. The
probe reads the server's greeting, asks for VNC authentication, answers the challenge with the password, reads the
server's init (desktop size and name) and, with --screenshot, one full frame in raw encoding, written as a PNG.

Python standard library only, plus the `openssl` command for the DES step of VNC authentication (Python has no
DES). Exit status: 0 logged in, 2 the server refused the password, 1 anything else. One JSON line on stdout.

    rfb_probe.py --url ws://127.0.0.1:16080/websockify --password abcd1234 --screenshot desktop.png
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import urllib.parse
import zlib


class Refused(Exception):
    pass


class WebSocketStream:
    """A minimal RFC 6455 client: binary frames in, masked binary frames out, read as one byte stream."""

    def __init__(self, url: str, timeout: float) -> None:
        u = urllib.parse.urlparse(url)
        if u.scheme != "ws":
            raise ValueError("only ws:// URLs (the probe runs next to the server)")
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path or "/"
        req = (f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port or 80}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
               f"Sec-WebSocket-Protocol: binary\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed during the WebSocket handshake")
            head += chunk
        head, self._pending = head.split(b"\r\n\r\n", 1)    # bytes after the handshake: the first frames
        self._stream = b""
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in status + " ":
            raise ConnectionError(f"WebSocket handshake answered: {status}")
        self.status = status

    def _recv_exact(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("connection closed")
            out += chunk
        return out

    def _frame(self) -> bytes:
        b1, b2 = self._take(2)
        opcode, masked, n = b1 & 0x0F, b2 & 0x80, b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._take(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._take(8))[0]
        mask = self._take(4) if masked else None
        data = self._take(n)
        if mask:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        if opcode == 8:
            raise ConnectionError("server closed the WebSocket")
        if opcode in (9, 10):           # ping, pong: nothing to deliver
            return b""
        return data

    def _take(self, n: int) -> bytes:
        if len(self._pending) >= n:
            out, self._pending = self._pending[:n], self._pending[n:]
            return out
        out = self._pending + self._recv_exact(n - len(self._pending))
        self._pending = b""
        return out

    def read(self, n: int) -> bytes:
        while len(self._stream) < n:
            self._stream += self._frame()
        out, self._stream = self._stream[:n], self._stream[n:]
        return out

    def write(self, data: bytes) -> None:
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x82])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def vnc_auth_response(password: str, challenge: bytes) -> bytes:
    """DES-ECB of the challenge with the password (8 bytes, zero padded) as key, each key byte's bits reversed."""
    key = password.encode("latin-1")[:8].ljust(8, b"\0")
    key = bytes(int(f"{b:08b}"[::-1], 2) for b in key)
    r = subprocess.run(["openssl", "enc", "-des-ecb", "-nopad", "-K", key.hex(),
                        "-provider", "legacy", "-provider", "default"],
                       input=challenge, capture_output=True, check=True)
    return r.stdout[:16]


def write_png(path: str, width: int, height: int, rgb: bytes) -> None:
    rows = b"".join(b"\0" + rgb[y * width * 3:(y + 1) * width * 3] for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def probe(url: str, password: str, screenshot: str | None, timeout: float) -> dict:
    ws = WebSocketStream(url, timeout)
    out: dict = {"websocket": ws.status}
    try:
        banner = ws.read(12)
        out["banner"] = banner.decode(errors="replace").strip()
        if not banner.startswith(b"RFB 003."):
            raise ConnectionError(f"not an RFB greeting: {banner!r}")
        ws.write(b"RFB 003.008\n")
        count = ws.read(1)[0]
        if count == 0:
            reason = ws.read(struct.unpack(">I", ws.read(4))[0])
            raise ConnectionError(f"server offered no security type: {reason.decode(errors='replace')}")
        types = list(ws.read(count))
        out["security_types"] = types
        if 2 not in types:
            raise ConnectionError(f"no VNC authentication (type 2) offered: {types}")
        ws.write(b"\x02")
        ws.write(vnc_auth_response(password, ws.read(16)))
        result = struct.unpack(">I", ws.read(4))[0]
        if result != 0:
            reason = ws.read(struct.unpack(">I", ws.read(4))[0]).decode(errors="replace")
            out["auth"] = "refused"
            out["reason"] = reason
            raise Refused(reason)
        out["auth"] = "ok"
        ws.write(b"\x01")                                   # ClientInit: shared
        w, h = struct.unpack(">HH", ws.read(4))
        ws.read(16)                                         # the server's pixel format, replaced below
        name = ws.read(struct.unpack(">I", ws.read(4))[0]).decode(errors="replace")
        out.update(width=w, height=h, desktop_name=name)
        if screenshot:
            # 32 bits per pixel, true colour, little endian, red at bit 16: bytes arrive as B, G, R, X
            ws.write(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
            ws.write(struct.pack(">BxHi", 2, 1, 0))         # SetEncodings: raw only
            ws.write(struct.pack(">BBHHHH", 3, 0, 0, 0, w, h))
            fb = bytearray(w * h * 3)
            got = 0
            while got < w * h:
                kind = ws.read(1)[0]
                if kind == 2:                               # bell
                    continue
                if kind == 3:                               # server cut text
                    ws.read(3)
                    ws.read(struct.unpack(">I", ws.read(4))[0])
                    continue
                if kind != 0:
                    raise ConnectionError(f"unexpected server message {kind}")
                ws.read(1)
                for _ in range(struct.unpack(">H", ws.read(2))[0]):
                    x, y, rw, rh, enc = struct.unpack(">HHHHi", ws.read(12))
                    if enc != 0:                            # pseudo-encodings carry no pixels we asked for
                        raise ConnectionError(f"unexpected encoding {enc}")
                    px = ws.read(rw * rh * 4)
                    for row in range(rh):
                        for col in range(rw):
                            i = (row * rw + col) * 4
                            j = ((y + row) * w + (x + col)) * 3
                            fb[j:j + 3] = bytes((px[i + 2], px[i + 1], px[i]))
                    got += rw * rh
            write_png(screenshot, w, h, bytes(fb))
            colours = len(set(bytes(fb[i:i + 3]) for i in range(0, len(fb), 3 * 97)))
            out.update(screenshot=screenshot, sampled_colours=colours)
        return out
    finally:
        ws.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", required=True, help="ws://host:port/websockify")
    ap.add_argument("--password", required=True)
    ap.add_argument("--screenshot", help="write one full frame to this PNG")
    ap.add_argument("--timeout", type=float, default=20.0)
    a = ap.parse_args()
    try:
        print(json.dumps(probe(a.url, a.password, a.screenshot, a.timeout)))
        return 0
    except Refused as e:
        print(json.dumps({"auth": "refused", "reason": str(e)}))
        return 2
    except Exception as e:                                  # noqa: BLE001 - one line for the smoke test's log
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 1


if __name__ == "__main__":
    sys.exit(main())

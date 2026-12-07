"""Byte streams between a client and a guest (docs/terminal.md): the frames the ends speak, and the relay each hop runs.

After a stream is opened, the agent and the owner process only copy bytes; the ends (sandredu-wsproxy and the guest
agent) read the frames. A frame is one byte kind, four bytes length (big-endian), the payload, at most MAX_FRAME
bytes (guest/src/pty.rs has the same constants).
"""

from __future__ import annotations

import selectors
import socket
import ssl
import struct
import threading
import time
from typing import Callable, Optional

DATA = 1
RESIZE = 2
EXIT = 3
MAX_FRAME = 64 * 1024
_HDR = struct.Struct(">BI")


class FrameError(Exception):
    """The peer sent something that is not a stream frame (a length over MAX_FRAME)."""


def pack(kind: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_FRAME:
        raise FrameError(f"frame of {len(payload)} bytes; at most {MAX_FRAME}")
    return _HDR.pack(kind, len(payload)) + payload


def data_frames(data: bytes) -> bytes:
    """`data` as DATA frames of at most MAX_FRAME bytes each."""
    return b"".join(pack(DATA, data[i:i + MAX_FRAME]) for i in range(0, len(data), MAX_FRAME)) if data else b""


def resize(cols: int, rows: int) -> bytes:
    return pack(RESIZE, struct.pack(">HH", max(1, min(int(cols), 65535)), max(1, min(int(rows), 65535))))


class FrameReader:
    """Frames out of bytes as they arrive, in any pieces. A length over MAX_FRAME raises FrameError (the peer is
    untrusted: a guest)."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buf += data
        out = []
        while len(self._buf) >= _HDR.size:
            kind, n = _HDR.unpack_from(self._buf)
            if n > MAX_FRAME:
                raise FrameError(f"a frame of {n} bytes; at most {MAX_FRAME}")
            if len(self._buf) < _HDR.size + n:
                break
            out.append((kind, bytes(self._buf[_HDR.size:_HDR.size + n])))
            del self._buf[:_HDR.size + n]
        return out

    @property
    def partial(self) -> bool:
        return bool(self._buf)


# -- the relay -------------------------------------------------------------------------------------------------------

class _Refused(Exception):
    pass


class _End:
    def __init__(self, sock: socket.socket, name: str):
        self.sock = sock
        self.name = name
        self.out = bytearray()        # bytes waiting to be written to this end
        self.eof = False              # nothing more will be read from it
        self.read_wants_write = False  # an SSL read that needs the socket writable first
        self.write_wants_read = False  # an SSL write that needs the socket readable first
        self.is_ssl = isinstance(sock, ssl.SSLSocket)

    def recv(self, n: int) -> Optional[bytes]:
        """Bytes, b"" at the end, None when nothing is there yet."""
        self.read_wants_write = False
        try:
            return self.sock.recv(n)
        except ssl.SSLWantReadError:
            return None
        except ssl.SSLWantWriteError:
            self.read_wants_write = True
            return None
        except (BlockingIOError, InterruptedError):
            return None
        except ssl.SSLZeroReturnError:
            return b""

    def send(self) -> None:
        self.write_wants_read = False
        while self.out:
            try:
                n = self.sock.send(self.out)
            except ssl.SSLWantWriteError:
                return
            except ssl.SSLWantReadError:
                self.write_wants_read = True
                return
            except (BlockingIOError, InterruptedError):
                return
            if n <= 0:
                return
            del self.out[:n]

    def pending(self) -> int:
        return self.sock.pending() if self.is_ssl else 0


def relay(a: socket.socket, b: socket.socket, *, idle_s: Optional[float] = None,
          on_bytes: Optional[Callable[[str, int], None]] = None, stop: Optional[threading.Event] = None,
          max_buffer: int = 1024 * 1024, tick_s: float = 0.5, flush_s: float = 2.0,
          transform: Optional[Callable[[bytes], bytes]] = None,
          errors: Optional[list] = None) -> tuple[str, dict[str, int]]:
    """Copy bytes both ways between `a` and `b` in this one thread until one end closes, an error, `idle_s` seconds
    without a byte either way, or `stop` is set. SSL sockets work: both are made non-blocking, a read that needs a
    write (and the reverse) is waited for, and decrypted bytes waiting in the SSL object are read without a select.
    An end that closes ends the relay once the bytes it sent were written to the other end (at most `flush_s`).

    `on_bytes(direction, n)`: called for each chunk, direction "a2b" or "b2a", with the bytes read (before a transform,
    as the counts returned): activity for idle accounting, the egress proxy's totals; it must not block. `transform(data)`: what goes to `b` for bytes read from `a` (the egress proxy's request rewriter); an
    exception from it ends the relay with "refused" (the exception appended to `errors`). Returns (why it ended:
    "a_closed", "b_closed", "idle", "stopped", "refused", "error"), and the bytes each way (read, before a transform).
    The sockets are left open (the caller closes them)."""
    ends = (_End(a, "a"), _End(b, "b"))
    other = {id(ends[0]): ends[1], id(ends[1]): ends[0]}
    counts = {"a2b": 0, "b2a": 0}
    for e in ends:
        e.sock.setblocking(False)
    sel = selectors.DefaultSelector()
    registered: dict[int, int] = {}       # id(end) -> the events it is registered for (absent: not registered)
    last = time.monotonic()
    reason = "error"
    closing_at: Optional[float] = None
    closed_by: Optional[str] = None

    def read_from(e: _End) -> None:
        nonlocal last
        peer = other[id(e)]
        while not e.eof and len(peer.out) < max_buffer:
            data = e.recv(65536)
            if data is None:
                return
            if not data:
                e.eof = True
                return
            direction = "a2b" if e is ends[0] else "b2a"
            n = len(data)
            counts[direction] += n
            if transform is not None and direction == "a2b":
                try:
                    data = transform(data)
                except Exception as ex:  # noqa: BLE001 - the rewriter refused the request
                    if errors is not None:
                        errors.append(ex)
                    raise _Refused() from ex
            peer.out += data
            last = time.monotonic()
            if on_bytes is not None:
                on_bytes(direction, n)          # as read, before a transform, as `counts`
            if not e.pending() and not e.is_ssl:
                # a plain socket that gave less than asked has nothing more now; an SSL one may have a record left
                if len(data) < 65536:
                    return

    try:
        while True:
            if stop is not None and stop.is_set():
                reason = "stopped"
                break
            for e in ends:
                if e.pending() and not e.eof and len(other[id(e)].out) < max_buffer:
                    read_from(e)
            for e in ends:
                if e.out:
                    e.send()
            done = [e for e in ends if e.eof]
            if done:
                e = done[0]
                if closing_at is None:
                    closing_at = time.monotonic() + flush_s
                    closed_by = f"{e.name}_closed"
                if not other[id(e)].out or time.monotonic() >= closing_at:
                    reason = closed_by or "error"
                    break
            for e in ends:
                mask = 0
                peer = other[id(e)]
                if (not e.eof and len(peer.out) < max_buffer) or e.write_wants_read:
                    mask |= selectors.EVENT_READ
                if e.out or e.read_wants_write:
                    mask |= selectors.EVENT_WRITE
                # an end with nothing to do is not watched: an end at EOF stays readable and would spin the loop
                had = registered.get(id(e))
                if mask and had is None:
                    sel.register(e.sock, mask, e)
                elif mask and had != mask:
                    sel.modify(e.sock, mask, e)
                elif not mask and had is not None:
                    sel.unregister(e.sock)
                if mask:
                    registered[id(e)] = mask
                else:
                    registered.pop(id(e), None)
            timeout = tick_s
            if closing_at is not None:
                timeout = min(timeout, max(0.0, closing_at - time.monotonic()))
            if idle_s is not None:
                timeout = min(timeout, max(0.0, last + idle_s - time.monotonic()))
            ready = sel.select(timeout) if registered else (time.sleep(timeout) or [])
            if idle_s is not None and time.monotonic() - last >= idle_s and closing_at is None:
                reason = "idle"
                break
            for key, mask in ready:
                e = key.data
                if mask & selectors.EVENT_READ:
                    if e.write_wants_read:
                        e.send()
                    if not e.eof and len(other[id(e)].out) < max_buffer:
                        read_from(e)
                if mask & selectors.EVENT_WRITE:
                    if e.read_wants_write:
                        read_from(e)
                    if e.out:
                        e.send()
    except _Refused:
        reason = "refused"
    except (OSError, ValueError):
        # a reset, a socket closed under us (a destroy closes the guest's), an SSL error
        reason = "stopped" if stop is not None and stop.is_set() else "error"
    finally:
        sel.close()
    return reason, counts

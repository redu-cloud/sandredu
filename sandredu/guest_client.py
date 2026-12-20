"""Host-side client for the in-guest agent (sandredu-guest), over Firecracker's hybrid vsock.

Firecracker exposes the guest's vsock as a Unix socket on the host. The host connects, sends ``CONNECT <port>\\n``,
reads ``OK <host port>\\n`` and then has a byte stream to the guest listener
(code: firecracker@v1.17.0:docs/vsock.md:57-73). Cloud Hypervisor uses the same hybrid vsock scheme, so this client
serves both engines. The QEMU engine uses the kernel's vhost-vsock instead: its address is ``vsock:<cid>``, and the
client connects with AF_VSOCK to that context id and the port, with no handshake.

Framing (shared with guest/src/proto.rs): 4-byte big-endian length, then JSON. Each request has an ``id``; every
response frame echoes it.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import socket
import struct
import threading
import time
from typing import Any, Callable, Optional

from sandredu.common import uds

DEFAULT_GUEST_PORT = 1024
MAX_FRAME = 16 * 1024 * 1024


class GuestError(Exception):
    """An error the guest agent answered (or the connection failed). `frame`: the guest's error frame, with the fields
    some errors carry (`write_file_part` past a file's end: `past_end` and `size`); empty for a failed connection."""

    def __init__(self, *args: Any, frame: Optional[dict[str, Any]] = None):
        super().__init__(*args)
        self.frame = frame or {}


class GuestUnavailable(GuestError):
    pass


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise GuestUnavailable("guest connection closed")
        buf += chunk
    return bytes(buf)


class GuestClient:
    """One persistent connection to the guest agent. Thread-safe for sequential requests."""

    def __init__(self, uds_path: str, port: int = DEFAULT_GUEST_PORT, timeout: float = 30.0):
        self.uds_path = str(uds_path)
        self.port = port
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._ids = itertools.count(1)

    # -- connection -----------------------------------------------------------------------------------------
    def vsock_cid(self) -> Optional[int]:
        """The context id of a ``vsock:<cid>`` address (vhost-vsock), or None for a hybrid vsock socket path."""
        if not self.uds_path.startswith("vsock:"):
            return None
        try:
            cid = int(self.uds_path[len("vsock:"):])
        except ValueError:
            raise GuestUnavailable(f"bad vsock address {self.uds_path!r}") from None
        if cid < 3:
            raise GuestUnavailable(f"vsock context id {cid} is reserved")
        return cid

    def connect(self, deadline_s: float = 10.0, retry_interval_s: float = 0.002) -> float:
        """Connect, retrying until the guest listener is up. Returns seconds spent."""
        t0 = time.monotonic()
        last_err: Optional[Exception] = None
        while time.monotonic() - t0 < deadline_s:
            cid = self.vsock_cid()
            s = socket.socket(socket.AF_VSOCK if cid is not None else socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            try:
                if cid is not None:
                    s.connect((cid, self.port))         # vhost-vsock (QEMU engine): no handshake
                else:
                    uds.connect(s, self.uds_path)
                    s.sendall(b"CONNECT %d\n" % self.port)
                    line = self._readline(s)
                    if not line.startswith(b"OK "):
                        raise GuestUnavailable(f"unexpected handshake reply {line!r}")
                self._sock = s
                return time.monotonic() - t0
            except (OSError, GuestUnavailable) as e:
                last_err = e
                s.close()
                time.sleep(retry_interval_s)
        raise GuestUnavailable(f"guest agent not reachable on {self.uds_path} port {self.port}: {last_err}")

    @staticmethod
    def _readline(s: socket.socket) -> bytes:
        out = bytearray()
        while not out.endswith(b"\n"):
            c = s.recv(1)
            if not c:
                raise GuestUnavailable("closed during handshake")
            out += c
            if len(out) > 64:
                raise GuestUnavailable("handshake line too long")
        return bytes(out)

    def close(self) -> None:
        sock = self._sock
        if sock is not None:
            self._sock = None
            try:
                sock.shutdown(socket.SHUT_RDWR)     # wakes a reader blocked on it (a close alone does not)
            except OSError:
                pass
            sock.close()

    @property
    def connected(self) -> bool:
        return self._sock is not None

    # -- framing --------------------------------------------------------------------------------------------
    def _send(self, obj: dict[str, Any]) -> None:
        data = json.dumps(obj, separators=(",", ":")).encode()
        if len(data) > MAX_FRAME:
            raise GuestError("request too large")
        sock = self._sock
        if sock is None:
            raise GuestUnavailable("the connection to the guest is closed")
        sock.sendall(struct.pack(">I", len(data)) + data)

    def _recv(self) -> dict[str, Any]:
        # the socket is read once: close() may run in another thread (a destroy while the event stream's reader
        # waits), and an assert here ended that reader with a traceback in the owner process's log, which then was
        # kept after the destroy (measured on the host, 2026-11-07)
        sock = self._sock
        if sock is None:
            raise GuestUnavailable("the connection to the guest is closed")
        (n,) = struct.unpack(">I", _recv_exact(sock, 4))
        if n > MAX_FRAME:
            raise GuestError("response frame too large")
        return json.loads(_recv_exact(sock, n))

    def request(self, op: str, on_frame: Optional[Callable[[dict[str, Any]], None]] = None,
                final_types: tuple[str, ...] = (), **fields: Any) -> dict[str, Any]:
        """Send one request and return its final response frame.

        For streaming exec, intermediate frames (stdout/stderr) go to ``on_frame``.
        """
        if self._sock is None:
            raise GuestUnavailable("not connected")
        with self._lock:
            rid = next(self._ids)
            req = {"id": rid, "op": op}
            req.update({k: v for k, v in fields.items() if v is not None})
            try:
                self._send(req)
                while True:
                    frame = self._recv()
                    if frame.get("id") not in (rid, 0):
                        continue
                    kind = frame.get("type")
                    if kind in ("stdout", "stderr") and on_frame is not None:
                        on_frame(frame)
                        continue
                    if not frame.get("ok", False):
                        raise GuestError(frame.get("error") or f"guest error on {op}", frame=frame)
                    if final_types and kind not in final_types:
                        continue
                    return frame
            except (OSError, struct.error) as e:
                self.close()
                raise GuestUnavailable(str(e)) from e

    # -- operations -----------------------------------------------------------------------------------------
    def ping(self) -> dict[str, Any]:
        return self.request("ping")

    def grow_scratch(self, min_bytes: int) -> dict[str, Any]:
        """Grow the scratch filesystem online once the guest sees at least min_bytes on /dev/vdb."""
        return self.request("grow_scratch", min_bytes=min_bytes)

    def claim(self, sandbox_id: str, entropy: Optional[bytes] = None, hostname: Optional[str] = None,
              env: Optional[dict[str, str]] = None, unix_ns: Optional[int] = None) -> dict[str, Any]:
        return self.request(
            "claim",
            sandbox_id=sandbox_id,
            unix_ns=unix_ns if unix_ns is not None else time.time_ns(),
            entropy_b64=base64.b64encode(entropy if entropy is not None else os.urandom(64)).decode(),
            hostname=hostname,
            env=env or {},
        )

    def exec(self, argv: list[str], env: Optional[dict[str, str]] = None, cwd: Optional[str] = None,
             stdin: Optional[bytes] = None, timeout_ms: Optional[int] = None,
             on_output: Optional[Callable[[str, bytes], None]] = None, wait_forever: bool = False) -> dict[str, Any]:
        """Run a process in the guest. Returns exit_code, stdout, stderr (bytes) and guest timings. `wait_forever`
        (a background command without a deadline, on a connection of its own): no socket timeout, the call ends
        with the process or with the connection."""
        stream = on_output is not None
        if self._sock is not None:
            # wait for the process a little longer than the guest-side kill deadline
            self._sock.settimeout((timeout_ms / 1000.0 + 5.0) if timeout_ms
                                  else None if wait_forever else self.timeout)

        def _frame(f: dict[str, Any]) -> None:
            assert on_output is not None
            on_output(f["type"], base64.b64decode(f.get("data_b64", "")))

        resp = self.request(
            "exec",
            on_frame=_frame if stream else None,
            final_types=("exit",),
            argv=list(argv),
            env=env or {},
            cwd=cwd,
            stdin_b64=base64.b64encode(stdin).decode() if stdin is not None else None,
            timeout_ms=timeout_ms,
            stream=stream,
        )
        out = dict(resp)
        out["stdout"] = base64.b64decode(resp.get("stdout_b64", "")) if not stream else b""
        out["stderr"] = base64.b64decode(resp.get("stderr_b64", "")) if not stream else b""
        out.pop("stdout_b64", None)
        out.pop("stderr_b64", None)
        return out

    def write_file(self, path: str, data: bytes, mode: Optional[int] = None, mkdirs: bool = True) -> dict[str, Any]:
        return self.request("write_file", path=path, data_b64=base64.b64encode(data).decode(), mode=mode,
                            mkdirs=mkdirs)

    def write_file_part(self, path: str, data: bytes, offset: int) -> dict[str, Any]:
        """`data` written at `offset` into an existing regular file, in place (guest protocol 2, decision D27): never
        creates or truncates it. An offset past its end writes nothing: GuestError whose `frame` has `past_end` and
        the file's `size`. A guest agent of protocol 1 refuses the op as a bad request ("unknown variant"), and
        writes nothing."""
        return self.request("write_file_part", path=path, data_b64=base64.b64encode(data).decode(),
                            offset=int(offset))

    def read_file(self, path: str, max_bytes: Optional[int] = None) -> bytes:
        return self.read_file_part(path, max_bytes=max_bytes)["data"]

    def read_file_part(self, path: str, offset: int = 0, max_bytes: Optional[int] = None) -> dict[str, Any]:
        """Up to `max_bytes` from `offset`: {data, more, size, offset}. `more` (there is more after this part),
        `size` and `offset` come from guest agents that know them (2026-11-07 and later). Older ones answer None
        for all three and read from the start whatever the offset: callers check `offset` (the API answers 501)."""
        kw: dict[str, Any] = {"path": path, "max_bytes": max_bytes}
        if offset:
            kw["offset"] = offset
        resp = self.request("read_file", **kw)
        return {"data": base64.b64decode(resp.get("data_b64", "")), "more": resp.get("more"),
                "size": resp.get("size"), "offset": resp.get("offset")}

    def stream_events(self, on_event: Callable[[dict[str, Any]], None]) -> threading.Thread:
        """Turn this connection into the guest's event stream; `on_event` gets each event frame (in a thread).

        Use a dedicated GuestClient for this: the connection carries nothing else afterwards.
        """
        if self._sock is None:
            raise GuestUnavailable("not connected")
        rid = next(self._ids)
        self._send({"id": rid, "op": "subscribe_events"})
        ack = self._recv()
        if not ack.get("ok"):
            raise GuestError(ack.get("error") or "subscribe_events refused")
        self._sock.settimeout(None)

        def reader() -> None:
            while True:
                try:
                    frame = self._recv()
                except (GuestError, OSError, struct.error, ValueError):
                    # ValueError: a frame that is not JSON or not UTF-8. The guest's output is untrusted, and a
                    # traceback per sandbox in the owner process's log is not the way to end the stream
                    return
                if not isinstance(frame, dict):
                    return
                if frame.get("type") == "event":
                    try:
                        on_event(frame)
                    except Exception:  # noqa: BLE001 - a bad handler must not kill the stream
                        pass

        t = threading.Thread(target=reader, daemon=True, name="guest-events")
        t.start()
        return t

    def shutdown(self) -> None:
        try:
            self.request("shutdown")
        except GuestError:
            pass

"""A sandbox's direct command endpoint (docs/direct.md).

For a sandbox on a network of its owner's, with [agent] direct_port set, its owner process serves POST /exec on that
port of the sandbox's own address, inside the sandbox's network namespace, to whoever holds the sandbox's token. The
agent makes the token at the claim, only when the API asks for it (a caller that may run commands, on the project's own
network), and the API hands it out once, in the create's answer. A client on that network (another sandbox of the
project, a VM there) then runs a command in about the owner process's own round trip to the guest.

The body and the answer are the API's (POST /v1/sandboxes/{id}/exec): `argv` or `command`, `stdin`, `cwd`, `env`,
`timeout_ms`; `exit_code`, `signal`, `stdout`, `stderr`, `stdout_truncated`, `stderr_truncated`, `duration_ms`. The
command runs through `Shim.exec`, as the API's do: it wakes an idle-paused VM, applies the sandbox's rules, and logs
`exec.request` (with the client's address) and `exec.result` in the sandbox's event log.

POST /pause and POST /resume (docs/direct-pause-resume.md): the same token, when it carries that operation, with an
empty body or `{}`; the owner process decides under its lock with the front service's lease (Shim.direct_change),
writes the call's record before it changes anything, and answers {"state", "already", "direct_n", "timings"}. They
take none of the command slots. A command that would wake an idle-paused VM needs a lease that allows `resume`
(rule I11), else 409 `sandbox_paused`.

The server is small on purpose (security review of 2 Dec 2026, findings 1, 2, 6, 8 and 9): a request's head is at
most MAX_HEAD_BYTES and MAX_HEADERS lines, read within REQUEST_S of its first byte; the path and the token are checked
from the head alone, and a request that fails them is answered and its connection closed before any of its body is
read; at most MAX_CONNECTIONS connections, MAX_PER_CLIENT from one address; a connection idle for IDLE_S is closed;
stopping closes every connection, and a connection of an endpoint that was replaced is refused; nothing is ever written
to stderr (the owner process's log file has no cap). Plain HTTP/1.1 with kept connections on the owner's own network;
the token is the only credential, compared in constant time.

A warm VM on a network of an owner's has its socket bound when it starts, not listening (Prebound; redu's speed plan of
4 Dec 2026, S3 M1): the claim that asks for the endpoint only listens on it, with the token and limits that claim
brings. Until then the kernel refuses every connection to that port, as when nothing is bound.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import socket
import threading
import time
import uuid
from typing import Any, Callable, Optional

MAX_HEAD_BYTES = 16 * 1024       # a request's line and headers together
MAX_HEADERS = 32
MAX_BODY_BYTES = 1024 * 1024     # argv, env and stdin together
MAX_ENV_BYTES = 64 * 1024        # as the API's _env
BACKLOG = 32                     # connections the kernel completes before the endpoint accepts them
MAX_EXECS = 8                    # commands running at once through the endpoint; more answer 429
MAX_CONNECTIONS = 16             # open connections; more are closed at once
MAX_PER_CLIENT = 4               # open connections from one address
IDLE_S = 30.0                    # a kept connection with no new request for this long is closed
REQUEST_S = 5.0                  # from a request's first byte to the end of its body
SEND_RATE = 256 * 1024           # bytes a second an answer may be read at, at least, after REQUEST_S
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PATHS = ("/exec", "/pause", "/resume")
_STATUS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
           405: "Method Not Allowed", 408: "Request Timeout", 409: "Conflict", 411: "Length Required",
           413: "Content Too Large", 429: "Too Many Requests", 431: "Request Header Fields Too Large",
           500: "Internal Server Error", 502: "Bad Gateway", 503: "Service Unavailable"}


class Invalid(ValueError):
    pass


class _Closed(Exception):
    """The connection ends: the peer went, a deadline passed, or the request was answered with close."""


def listen_in(netns: Optional[str], port: int, host: str) -> socket.socket:
    """A listening TCP socket on `host`:`port`, made inside the network namespace `netns` (None: this one) by a thread of
    its own, so that no other thread of the owner process enters the sandbox's namespace. The socket stays in the
    namespace it was made in, whichever thread accepts on it."""
    return _made_in(netns, port, host, listen=True)


def bind_in(netns: Optional[str], port: int, host: str) -> socket.socket:
    """As listen_in, but bound only: a TCP socket that does not listen, which the kernel treats as if nothing were bound
    there (every connection to it is refused: no handshake completes and nothing waits in a queue). Prebound's."""
    return _made_in(netns, port, host, listen=False)


def _made_in(netns: Optional[str], port: int, host: str, listen: bool) -> socket.socket:
    out: dict[str, Any] = {}

    def make() -> None:
        try:
            if netns:
                fd = os.open(f"/run/netns/{netns}", os.O_RDONLY)
                try:
                    os.setns(fd, os.CLONE_NEWNET)
                finally:
                    os.close(fd)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((host, port))
                if listen:
                    s.listen(BACKLOG)
            except BaseException:
                s.close()
                raise
            out["sock"] = s
        except Exception as e:  # noqa: BLE001 - raised in the caller's thread below
            out["error"] = e

    t = threading.Thread(target=make, name=f"direct-listen-{netns or 'here'}", daemon=True)
    t.start()
    t.join(10)
    if "error" in out:
        raise out["error"]
    if "sock" not in out:
        raise RuntimeError("the direct endpoint's socket was not made in time")
    return out["sock"]


class Prebound:
    """A direct endpoint's socket made ahead (redu's speed plan of 4 Dec 2026, S3 M1): when a warm VM starts on a
    network of an owner's, in a namespace with the port's rule, its owner process binds the sandbox's own address and
    the port there (bind_in), without listening, and starts the thread that will accept on it, waiting. Until a claim's
    endpoint listens on it the kernel refuses every connection to it, as if nothing were bound. The claim's endpoint
    (DirectEndpoint.start) takes it, listens and wakes that thread: no thread is made, entered or joined on the claim's
    path (a claim with an endpoint spent 1.7 to 1.9 ms p50 on a live cloud making them, run 26 of 4 Dec 2026). No token,
    no limits and no owner here: a claim brings them, as before. It serves one endpoint at most (listen() takes its
    socket), only for the namespace, address and port it was made for (fits); close() ends it unused."""

    def __init__(self, netns: Optional[str], port: int, host: str, allow_here: bool = False):
        if not netns and not allow_here:
            raise ValueError("a direct endpoint is only made inside a sandbox's namespace")
        self.netns, self.port, self.host = netns, int(port), str(host)
        self._lock = threading.Lock()
        self._done = False                 # go() or close() was called: the waiting thread has its answer
        self._run: Optional[Callable[[], None]] = None
        self._go = threading.Event()
        self._sock: Optional[socket.socket] = bind_in(netns, self.port, self.host)
        try:
            threading.Thread(target=self._wait, name=f"direct-{netns or 'here'}", daemon=True).start()
        except BaseException:
            self.close()
            raise

    def fits(self, netns: Optional[str], port: int, host: str) -> bool:
        return (netns, int(port), str(host)) == (self.netns, self.port, self.host)

    def listen(self) -> socket.socket:
        """Its socket, listening from now on; once only. Raises when it was taken or closed, or when listen() fails
        (then closed)."""
        with self._lock:
            s, self._sock = self._sock, None
        if s is None:
            raise RuntimeError("this socket was taken or closed")
        try:
            s.listen(BACKLOG)
        except BaseException:
            s.close()
            self.close()
            raise
        return s

    def go(self, run: Callable[[], None]) -> bool:
        """The waiting thread runs `run` (the endpoint's accept loop). False when close() came first."""
        with self._lock:
            if self._done:
                return False
            self._done = True
            self._run = run
        self._go.set()
        return True

    def close(self) -> None:
        """Ends it unused: its socket closed if it still holds it, its thread ended. Idempotent; after go() it leaves
        the running loop alone."""
        with self._lock:
            s, self._sock = self._sock, None
            self._done = True
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
        self._go.set()

    @property
    def held(self) -> bool:
        """Whether it still holds its socket (not taken by an endpoint, not closed)."""
        return self._sock is not None

    def _wait(self) -> None:
        self._go.wait()
        run = self._run
        if run is not None:
            try:
                run()
            except Exception:  # noqa: BLE001 - nothing ever reaches the owner process's stderr
                pass


def _body(raw: bytes, default_timeout_ms: int, max_timeout_ms: int) -> dict[str, Any]:
    """The API's checks of an exec body (api/app.py sandbox_exec and _env), as plain values for Shim.exec."""
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise Invalid("the body must be a JSON object")
    if not isinstance(body, dict):
        raise Invalid("the body must be a JSON object")
    if body.get("argv") is not None:
        argv = body["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and "\x00" not in a for a in argv):
            raise Invalid("'argv' must be a non-empty list of strings")
    elif isinstance(body.get("command"), str) and body["command"] and "\x00" not in body["command"]:
        argv = ["/bin/sh", "-c", body["command"]]
    else:
        raise Invalid("'argv' (list) or 'command' (string) is required")
    stdin = body.get("stdin")
    if stdin is not None and not isinstance(stdin, str):
        raise Invalid("stdin must be a string")
    cwd = body.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or "\x00" in cwd):
        raise Invalid("cwd must be a string")
    env = body.get("env")
    if env is not None:
        if not isinstance(env, dict) or not all(
                isinstance(k, str) and _ENV_NAME.match(k) and isinstance(v, str) and "\x00" not in v
                for k, v in env.items()):
            raise Invalid("env must be an object of names to strings without NUL bytes")
        if sum(len(k.encode()) + len(v.encode()) + 2 for k, v in env.items()) > MAX_ENV_BYTES:
            raise Invalid(f"env is at most {MAX_ENV_BYTES} bytes")
    t = body.get("timeout_ms")
    if t is None:
        timeout_ms = default_timeout_ms
    elif isinstance(t, bool) or not isinstance(t, int) or not 1 <= t <= max_timeout_ms:
        raise Invalid(f"timeout_ms must be an integer from 1 to {max_timeout_ms}")
    else:
        timeout_ms = t
    return {"argv": argv, "env": env, "cwd": cwd, "stdin": stdin.encode() if stdin is not None else None,
            "timeout_ms": timeout_ms}


class _Conn:
    """One client connection: requests one after another, each head bounded and read within REQUEST_S."""

    def __init__(self, ep: "DirectEndpoint", sock: socket.socket, client: str):
        self.ep = ep
        self.sock = sock
        self.client = client
        self.buf = bytearray()

    def run(self) -> None:
        try:
            while self._one():
                pass
        except Exception:  # noqa: BLE001 - every failure ends the connection quietly: nothing reaches stderr
            pass

    # -- reading ------------------------------------------------------------------------------------------------------
    def _recv(self, deadline: Optional[float]) -> None:
        if deadline is None:
            self.sock.settimeout(IDLE_S)
        else:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _Closed("deadline")
            self.sock.settimeout(left)
        try:
            data = self.sock.recv(65536)
        except (socket.timeout, OSError):
            raise _Closed("timeout or reset")
        if not data:
            raise _Closed("peer closed")
        self.buf += data

    def _head(self) -> tuple[Optional[bytes], float]:
        """The next request's head (without its blank line) and its deadline; None when the connection ends cleanly
        between requests."""
        deadline: Optional[float] = None
        while True:
            end = self.buf.find(b"\r\n\r\n")
            if end >= 0:
                if end > MAX_HEAD_BYTES:
                    self._answer(431, "too_large", "the request's head is too large", close=True)
                head = bytes(self.buf[:end])
                del self.buf[: end + 4]
                return head, deadline or (time.monotonic() + REQUEST_S)
            if len(self.buf) > MAX_HEAD_BYTES:
                self._answer(431, "too_large", "the request's head is too large", close=True)
            try:
                self._recv(deadline)
            except _Closed:
                if deadline is None and not self.buf:
                    return None, 0.0
                raise
            if deadline is None:
                deadline = time.monotonic() + REQUEST_S   # from the request's first byte

    def _read_body(self, n: int, deadline: float) -> bytes:
        while len(self.buf) < n:
            self._recv(deadline)
        body = bytes(self.buf[:n])
        del self.buf[:n]
        return body

    # -- answering ----------------------------------------------------------------------------------------------------
    def _answer(self, status: int, code: str, message: str, close: bool, retry_after: Optional[int] = None) -> None:
        self._send(status, {"error": {"code": code, "message": message}}, close,
                   headers={"Retry-After": str(int(retry_after))} if retry_after is not None else None)

    def _send(self, status: int, payload: dict[str, Any], close: bool,
              headers: Optional[dict[str, str]] = None) -> None:
        data = json.dumps(payload, separators=(",", ":")).encode()
        more = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        head = (f"HTTP/1.1 {status} {_STATUS.get(status, 'Error')}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(data)}\r\n{more}Connection: {'close' if close else 'keep-alive'}\r\n\r\n"
                ).encode()
        try:
            # at least SEND_RATE bytes a second after REQUEST_S: a reader slower than that loses the answer of a command
            # that ran (review of f388f72, new item 3), and a client never re-runs one after its body was sent
            self.sock.settimeout(REQUEST_S + (len(head) + len(data)) / SEND_RATE)
            self.sock.sendall(head + data)
        except OSError:
            raise _Closed("send failed")
        if close:
            raise _Closed("answered with close")

    # -- one request ----------------------------------------------------------------------------------------------------
    def _one(self) -> bool:
        head, deadline = self._head()
        if head is None:
            return False
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            self._answer(400, "invalid_request", "not an HTTP/1.1 request", close=True)
        method, target, version = parts
        if len(lines) - 1 > MAX_HEADERS:
            self._answer(431, "too_large", f"at most {MAX_HEADERS} header lines", close=True)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if not sep or not name or name != name.strip():
                self._answer(400, "invalid_request", "a malformed header line", close=True)
            key = name.lower()
            if key in headers and key in ("content-length", "authorization", "transfer-encoding", "expect"):
                self._answer(400, "invalid_request", f"{name} given twice", close=True)
            headers[key] = value.strip()
        if "transfer-encoding" in headers:
            self._answer(411, "length_required", "send the body with a Content-Length", close=True)
        if target not in PATHS:
            self._answer(404, "not_found", "the direct endpoint serves POST /exec, /pause and /resume", close=True)
        if method != "POST":
            self._answer(405, "method_not_allowed", "the direct endpoint serves POST /exec, /pause and /resume",
                         close=True)
        auth = headers.get("authorization", "")
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not given or not hmac.compare_digest(given.encode(), self.ep.token.encode()) or not self.ep.current():
            self._answer(401, "unauthorized", "this sandbox's token is required (Authorization: Bearer)", close=True)
        n = headers.get("content-length")
        if n is None or not n.isdigit():
            self._answer(411, "length_required", "send the body with a Content-Length", close=True)
        length = int(n)
        if length > MAX_BODY_BYTES:
            self._answer(413, "too_large", f"the body is at most {MAX_BODY_BYTES} bytes", close=True)
        if headers.get("expect", "").lower() == "100-continue":
            try:
                self.sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            except OSError:
                raise _Closed("send failed")
        raw = self._read_body(length, deadline)
        close = version == "HTTP/1.0" or headers.get("connection", "").lower() == "close"
        t0 = time.perf_counter()
        if target != "/exec":
            return self._change(target[1:], raw, close, t0)
        try:
            req = _body(raw, self.ep.default_timeout_ms, self.ep.max_timeout_ms)
        except Invalid as e:
            self._answer(400, "invalid_request", str(e), close=close)
            return True
        if not self.ep.slots.acquire(blocking=False):
            self._answer(429, "busy", f"{MAX_EXECS} commands are running through this endpoint", close=close)
            return True
        try:
            r = self.ep.run(req, self.client)
        except Exception as e:  # noqa: BLE001 - every failure gets an answer the client can act on
            status, code, message = self.ep.refusal(e)
            self._answer(status, code, message, close=close)
            return True
        finally:
            self.ep.slots.release()
        out_all, err_all = r.get("stdout", b"") or b"", r.get("stderr", b"") or b""
        out, err = out_all[: self.ep.max_output_bytes], err_all[: self.ep.max_output_bytes]
        self._send(200, {"exit_code": r.get("exit_code"), "signal": r.get("signal"),
                         "stdout": out.decode("utf-8", "replace"), "stderr": err.decode("utf-8", "replace"),
                         "stdout_truncated": len(out_all) > len(out), "stderr_truncated": len(err_all) > len(err),
                         "duration_ms": round((r.get("duration_us") or 0) / 1000, 3),
                         "timings": {"direct_total_ms": round((time.perf_counter() - t0) * 1000, 2),
                                     "shim_round_trip_ms": r.get("host_round_trip_ms")}}, close)
        return True

    def _change(self, op: str, raw: bytes, close: bool, t0: float) -> bool:
        """POST /pause or POST /resume: no body, or `{}` (anything else 400, the connection kept); then the owner
        process's decision (Shim.direct_change), which takes none of the command slots."""
        from sandredu.shim.core import DirectRefused

        try:
            empty = not raw.strip() or json.loads(raw.decode("utf-8")) == {}
        except (UnicodeDecodeError, ValueError):
            empty = False
        if not empty:
            self._answer(400, "invalid_request", f"POST /{op} takes no body (or {{}})", close=close)
            return True
        try:
            r = self.ep.change(op, self.client)
        except DirectRefused as e:
            self._answer(e.status, e.code, e.message, close=close or e.close, retry_after=e.retry_after)
            return True
        except Exception:  # noqa: BLE001 - every failure gets an answer the client can act on (the API)
            self._answer(500, "internal", f"the {op} could not be done; use the API", close=close)
            return True
        timings = dict(r.get("timings") or {})
        timings["direct_total_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        self._send(200, {"state": r.get("state"), "already": bool(r.get("already")), "direct_n": r.get("direct_n"),
                         "timings": timings}, close)
        return True


class DirectEndpoint:
    """One sandbox's endpoint. `run` is the owner process's exec (Shim.exec), `change` its direct pause or resume
    (Shim.direct_change), `refusal` maps exec's failures to answers, `current` says whether this endpoint is still the
    sandbox's and its token not revoked (a replaced or revoked one refuses every request). `ops`: the token's
    operations, "exec" and those of "pause" and "resume" the claim gave it (docs/direct-pause-resume.md, section 6)."""

    def __init__(self, shim: Any, netns: Optional[str], port: int, token: str, max_output_bytes: int = 1024 * 1024,
                 default_timeout_ms: int = 30000, max_timeout_ms: int = 3600000,
                 current: Optional[Callable[[], bool]] = None, ops: tuple[str, ...] = ("exec",)):
        if not token or len(token) < 32:
            raise ValueError("a direct endpoint needs a token of at least 32 characters")
        self.shim = shim
        self.netns = netns
        self.port = int(port)
        self.token = token
        self.max_output_bytes = int(max_output_bytes)
        self.default_timeout_ms = int(default_timeout_ms)
        self.max_timeout_ms = int(max_timeout_ms)
        self.current = current or (lambda: True)
        self.ops = ("exec",) + tuple(o for o in ("pause", "resume") if o in (ops or ()))
        self.slots = threading.BoundedSemaphore(MAX_EXECS)
        self.stopped = threading.Event()
        self.prebound_used = False         # it listens on the socket its warm VM's start bound (Prebound)
        self._sock: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._conns: set[socket.socket] = set()
        self._per: dict[str, int] = {}

    def start(self, host: str, allow_here: bool = False, prebound: Optional[Prebound] = None) -> "DirectEndpoint":
        """Listens on `host` (the sandbox's own address) inside its namespace; without a namespace only with
        `allow_here` (tests), so that a mistake never opens the port in the owner process's own namespace.

        `prebound`: the socket its warm VM's start bound for this namespace, address and port (Prebound): it listens
        from now on and its waiting thread accepts, so nothing is made on this path. One made for another namespace,
        address or port, or already used, is closed, and the socket made here as before; so is one whose listen()
        fails."""
        if not self.netns and not allow_here:
            raise ValueError("a direct endpoint is only made inside a sandbox's namespace")
        sock: Optional[socket.socket] = None
        if prebound is not None:
            if prebound.fits(self.netns, self.port, host):
                try:
                    sock = prebound.listen()
                except Exception:  # noqa: BLE001 - made here instead, as before
                    sock = None
            if sock is None:
                prebound.close()
                prebound = None
        if sock is None:
            sock = listen_in(self.netns, self.port, host)
        self.prebound_used = prebound is not None
        with self._lock:
            if self.stopped.is_set():                  # stopped while its socket was being made: nothing is left open
                sock.close()
                if prebound is not None:
                    prebound.close()
                return self
            self._sock = sock
        if prebound is None or not prebound.go(self._accept):
            threading.Thread(target=self._accept, name=f"direct-{self.netns or 'here'}", daemon=True).start()
        return self

    @property
    def address(self) -> tuple[str, int]:
        return self._sock.getsockname()[:2] if self._sock else ("", 0)

    def _accept(self) -> None:
        s = self._sock
        while s is not None and not self.stopped.is_set():
            try:
                c, peer = s.accept()
            except OSError:
                return
            ip = peer[0]
            with self._lock:
                if self.stopped.is_set() or len(self._conns) >= MAX_CONNECTIONS \
                        or self._per.get(ip, 0) >= MAX_PER_CLIENT:
                    try:
                        c.close()
                    except OSError:
                        pass
                    continue
                self._conns.add(c)
                self._per[ip] = self._per.get(ip, 0) + 1
            try:
                threading.Thread(target=self._serve, args=(c, ip), daemon=True, name="direct-conn").start()
            except Exception:  # noqa: BLE001 - no thread to be had: that connection goes, the endpoint stays
                self._forget(c, ip)

    def _serve(self, c: socket.socket, ip: str) -> None:
        try:
            try:
                c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            _Conn(self, c, ip).run()
        finally:
            self._forget(c, ip)

    def _forget(self, c: socket.socket, ip: str) -> None:
        with self._lock:
            if c not in self._conns:
                return
            self._conns.discard(c)
            left = self._per.get(ip, 1) - 1
            if left > 0:
                self._per[ip] = left
            else:
                self._per.pop(ip, None)
        try:
            c.close()
        except OSError:
            pass

    def stop(self) -> None:
        """No new connection, and every open one ended (a kept connection never outlives its endpoint)."""
        with self._lock:
            self.stopped.set()
            s, self._sock = self._sock, None
            open_now = list(self._conns)
        for x in ([s] if s is not None else []) + open_now:
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                x.close()
            except OSError:
                pass

    def run(self, req: dict[str, Any], client: str) -> dict[str, Any]:
        return self.shim.exec(req["argv"], env=req["env"], cwd=req["cwd"], stdin=req["stdin"],
                              timeout_ms=req["timeout_ms"], request_id=f"direct-{uuid.uuid4().hex[:16]}",
                              via={"via": "direct", "client": client}, endpoint=self)

    def change(self, op: str, client: str) -> dict[str, Any]:
        return self.shim.direct_change(op, client, self)

    @staticmethod
    def refusal(e: Exception) -> tuple[int, str, str]:
        from sandredu.guest_client import GuestError
        from sandredu.shim.core import Busy, Denied, InvalidState, Saved, SandboxPaused, Suspended

        if isinstance(e, SandboxPaused):
            return 409, "sandbox_paused", "the sandbox is paused; send the command through the API"
        if isinstance(e, Saved):
            return 503, "sandbox_saved", "the sandbox is saved for its host's maintenance; use the API"
        if isinstance(e, Suspended):
            return 409, "sandbox_suspended", "the sandbox is suspended; the API wakes it"
        if isinstance(e, InvalidState):
            return 409, "sandbox_not_running", "the sandbox is not running"
        if isinstance(e, Denied):
            return 403, "denied_by_rule", e.message or f"denied by rule {e.rule_id}"
        if isinstance(e, Busy):
            return 429, "busy", "the sandbox is busy"
        if isinstance(e, GuestError):
            return 502, "guest_error", "the sandbox's guest did not answer"
        return 500, "internal", "the command could not be run"

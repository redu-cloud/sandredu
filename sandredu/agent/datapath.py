"""The agent's end of the direct data path (P14): a small threaded HTTP server on the internal network.

POST /v1/call/<method> with JSON {"context": {...}, "args": {...}} runs the same AgentManager method the RPC server
runs, and answers {"result": ...} or {"error": {"type", "module", "message", "kwargs"}}. Only the methods on a
sandbox's critical path are exposed. GET /healthcheck answers without authentication.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import logging
import re
import socket
import ssl
import threading
import time
from typing import Any, Callable, Optional

from sandredu.agent import copies
from sandredu.common import context as sctx
from sandredu.common.datapath import HEADER, Verifier, derive_host_key
from sandredu.conf import CONF


# Work an agent method asks to run once its answer is written (after_answer): a list per request thread while a data
# path call runs, None otherwise
_AFTER = threading.local()


def after_answer(fn: Callable[[], Any]) -> None:
    """Run `fn` once this call's answer has been written to the API when the call came through the data path (redu's
    speed plan of 4 Dec 2026, S3 M4: a claim's ready port and the address's announcement are not that create's to
    wait for); at once otherwise (RPC: oslo.messaging writes the answer after the method returns, with no hook). What
    `fn` raises is logged, never the call's."""
    hooks = getattr(_AFTER, "hooks", None)
    if hooks is None:
        fn()
    else:
        hooks.append(fn)


def _note_request_time(result: Any, t_begin: float) -> None:
    """A call whose answer carries `timings` (a claim's): this agent's time on the request, from its headers read to
    its answer built, as `agent_request_ms` (3 Dec 2026: about 3 to 4 ms of a claim were in no timer). The rest of the
    API's time on the call is the connection, the body's transfer and the answer's."""
    t = result.get("timings") if isinstance(result, dict) else None
    if isinstance(t, dict):
        t["agent_request_ms"] = round((time.perf_counter() - t_begin) * 1000, 3)


def agent_keys(host: str) -> tuple[str, list[str]]:
    """This agent host's signing key and every key a request to it may be signed with ([data_path] host_key and
    previous_host_keys). An agent configured with the shared secret instead derives its key, and also accepts the
    keys derived from previous secrets and requests signed with the secrets themselves (APIs older than per-host
    keys, issue #11)."""
    c = CONF.data_path
    own = c.host_key or (derive_host_key(c.secret, host) if c.secret else "")
    accepted = [own, *c.previous_host_keys]
    if not c.host_key and c.secret:
        accepted += [derive_host_key(p, host) for p in c.previous_secrets] + [c.secret, *c.previous_secrets]
    seen: list[str] = []
    for k in accepted:
        if k and k not in seen:
            seen.append(k)
    return own, seen

LOG = logging.getLogger(__name__)

METHODS = frozenset({"claim", "attach_network", "exec", "exec_start", "exec_get", "exec_list", "exec_kill",
                     "write_file", "read_file", "action", "events", "status",
                     # the lease channel of direct pause and resume (docs/direct-pause-resume.md, 7.1)
                     "direct_leases"})
STREAM_PREFIX = "/v1/stream/"
STREAM_UPGRADE = "sandredu-stream/1"
MAX_BODY = 64 * 1024 * 1024
# Bodies are read before their signature can be checked. Over all connections together, at most this many bytes of
# not yet verified bodies are held; a request that would go over it waits for none and gets 503.
UNVERIFIED_BUDGET = 4 * MAX_BODY
_LENGTH = re.compile(r"[0-9]{1,12}")


class _Budget:
    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self._lock = threading.Lock()

    def take(self, n: int) -> bool:
        with self._lock:
            if self.used + n > self.limit:
                return False
            self.used += n
            return True

    def give(self, n: int) -> None:
        with self._lock:
            self.used -= n


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"     # keep-alive: the API reuses connections
    timeout = 120                     # idle keep-alive connections are closed after this
    # A response leaves in one write, at once. With the unbuffered default, the headers and the body were two
    # sends, and Nagle held the body until the client's delayed ACK of the headers: 40 ms on Linux (measured
    # 2026-11-07 on loopback: 199 of 200 keep-alive calls took 41 ms; in the 2025.1 test cloud every 4th exec
    # took 45 ms). handle_one_request() flushes the buffer after each request.
    disable_nagle_algorithm = True
    wbufsize = -1
    server: "DataPathServer"

    def log_message(self, fmt: str, *args: Any) -> None:  # route to oslo.log instead of stderr
        LOG.debug("data path %s: " + fmt, self.client_address[0], *args)

    def handle_expect_100(self) -> bool:
        # with the buffered writer "100 Continue" would wait for the response, and a client that waits for it
        # before sending its body would stall (found by review, 2026-11-07; sandredu's own client never asks)
        ok = super().handle_expect_100()
        self.wfile.flush()
        return ok

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthcheck":
            self._send(200, {"ok": True})
        elif self.path.startswith(copies.ROUTE) and isinstance(self.connection, ssl.SSLSocket):
            self._copy_get(self.path[len(copies.ROUTE):])
        else:
            self._send(404, {"error": {"type": "NotFound", "message": "no such path"}})

    _RANGE = re.compile(r"bytes=([0-9]{1,15})-([0-9]{1,15})")

    def _copy_get(self, rest: str) -> None:
        """A snapshot's manifest, or a part of one of its files, for the host that makes a copy of it (copies.py), under
        that copy's token. An unknown snapshot, a wrong token and an expired one get the same 404 as any other path."""
        offers = getattr(self.server.manager, "offers", None)
        auth = self.headers.get("Authorization") or ""
        snapshot_id, _, what = rest.partition("/")
        offer = offers.find(snapshot_id, auth.removeprefix("Bearer ").strip()) if offers is not None else None
        m = self._RANGE.fullmatch(self.headers.get("Range") or "")
        if offer is not None and what == "manifest":
            return self._send(200, offer["manifest"])
        try:
            if offer is None or m is None:
                raise ValueError("no such path")
            start, end = int(m.group(1)), int(m.group(2))
            parts = copies.read_part(offer, what, start, end)
            first = next(parts)
        except (ValueError, OSError):
            return self._send(404, {"error": {"type": "NotFound", "message": "no such path"}})
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            self.wfile.write(first)
            for chunk in parts:
                self.wfile.write(chunk)
        except OSError:
            self.close_connection = True          # a short body: the other host sees it and gives this copy up

    def _refuse(self, status: int, kind: str, message: str) -> None:
        # the body was not read: the connection cannot carry another request
        self.close_connection = True
        self._send(status, {"error": {"type": kind, "message": message}})

    def do_POST(self) -> None:  # noqa: N802
        t_begin = time.perf_counter()
        # Everything that needs no body is checked before reading it. A Content-Length of -1 used to pass the size
        # check, and rfile.read(-1) then held whatever the peer sent until it closed, before any signature check.
        raw = self.headers.get("Content-Length")
        if raw is None:
            return self._refuse(411, "Invalid", "Content-Length required")
        if not _LENGTH.fullmatch(raw.strip()):
            return self._refuse(400, "Invalid", "bad Content-Length")
        n = int(raw)
        if n > MAX_BODY:
            return self._refuse(413, "Invalid", "request too large")
        reason = self.server.verifier.precheck(self.headers.get(HEADER))
        if reason is not None:
            LOG.warning("data path: rejected %s from %s: %s", self.path, self.client_address[0], reason)
            return self._refuse(401, "Unauthorized", reason)
        if not self.server.budget.take(n):
            LOG.warning("data path: %s from %s refused, %d bytes of unverified requests in flight", self.path,
                        self.client_address[0], self.server.budget.used)
            return self._refuse(503, "Busy", "too many large requests in flight")
        try:
            body = self.rfile.read(n) if n else b""
            reason = self.server.verifier.verify(self.headers.get(HEADER), "POST", self.path, body)
        finally:
            self.server.budget.give(n)
        if reason is not None:
            LOG.warning("data path: rejected %s from %s: %s", self.path, self.client_address[0], reason)
            self._send(401, {"error": {"type": "Unauthorized", "message": reason}})
            return
        if self.path.startswith(STREAM_PREFIX):
            return self._stream(self.path[len(STREAM_PREFIX):], body)
        prefix = "/v1/call/"
        method = self.path[len(prefix):] if self.path.startswith(prefix) else ""
        if method not in METHODS:
            self._send(404, {"error": {"type": "NotFound", "message": f"no method {method!r}"}})
            return
        hooks: list[Callable[[], Any]] = []
        _AFTER.hooks = hooks
        failed: Optional[Exception] = None
        try:
            req = json.loads(body or b"{}")
            ctx = sctx.RequestContext.from_dict(req.get("context") or {})
            result = getattr(self.server.manager, method)(ctx, **(req.get("args") or {}))
        except Exception as e:  # noqa: BLE001
            failed = e
        finally:
            _AFTER.hooks = None
        if failed is not None:
            if type(failed).__name__ not in ("ShimError", "NotFound", "Conflict", "Invalid"):
                LOG.error("data path %s failed", method, exc_info=failed)
            self._send(500, {"error": {"type": type(failed).__name__, "module": type(failed).__module__,
                                       "message": str(failed), "kwargs": getattr(failed, "kwargs", None)}})
        else:
            _note_request_time(result, t_begin)
            self._send(200, {"result": result})
        self._after(hooks)

    def _after(self, hooks: list[Callable[[], Any]]) -> None:
        """The call's after_answer work, once its answer is out (wfile is buffered: flushed first)."""
        if not hooks:
            return
        try:
            self.wfile.flush()
        except OSError:
            pass                    # the API went away: the work still runs, as it did before the answer
        for fn in hooks:
            try:
                fn()
            except Exception:  # noqa: BLE001
                LOG.exception("data path: work after an answer failed")


    def _error(self, e: Exception) -> None:
        if type(e).__name__ not in ("ShimError", "NotFound", "Conflict", "Invalid", "Forbidden", "TooManyRequests"):
            LOG.exception("data path stream failed")
        self._send(500, {"error": {"type": type(e).__name__, "module": type(e).__module__,
                                   "message": str(e), "kwargs": getattr(e, "kwargs", None)}})

    def _stream(self, kind: str, body: bytes) -> None:
        """POST /v1/stream/<kind> (docs/terminal.md): the stream opened in the owner process, then `101 Switching
        Protocols` and bytes copied both ways on this connection until either side closes. The client sends nothing
        after its request until it has read the 101. A refusal is answered as a call's error."""
        from sandredu.common.streams import relay

        try:
            req = json.loads(body or b"{}")
            ctx = sctx.RequestContext.from_dict(req.get("context") or {})
            args = req.get("args") or {}
            if not isinstance(args, dict):
                raise ValueError("args must be an object")
            sock, result = self.server.manager.stream_open(ctx, kind, **args)
        except Exception as e:  # noqa: BLE001
            self.close_connection = True
            self._error(e)
            return
        try:
            self.close_connection = True
            self.send_response(101)
            self.send_header("Upgrade", STREAM_UPGRADE)
            self.send_header("Connection", "Upgrade")
            self.send_header("X-Sandredu-Stream", json.dumps(result or {}, separators=(",", ":")))
            self.end_headers()
            self.wfile.flush()
            LOG.info("data path stream %s for sandbox %s opened", kind, args.get("sandbox_id"))
            why, counts = relay(self.connection, sock)
            LOG.info("data path stream %s for sandbox %s closed (%s; %d bytes in, %d out)", kind,
                     args.get("sandbox_id"), why, counts["a2b"], counts["b2a"])
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass
            self.server.manager.stream_closed(str(getattr(ctx, "project_id", None) or ""))


class DataPathServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, manager: Any, bind: str, port: int, secret: str, max_skew_s: int = 60,
                 cert_file: Optional[str] = None, key_file: Optional[str] = None,
                 max_connections: Optional[int] = None, accepted: Optional[list[str]] = None):
        self.manager = manager
        # `secret` is the key requests are verified with (this host's key); `accepted` adds the others it takes
        self.verifier = Verifier(secret, max_skew_s,
                                 CONF.data_path.previous_secrets if accepted is None else accepted)
        self.budget = _Budget(UNVERIFIED_BUDGET)
        # one thread per connection: without a cap, anyone who can reach the port starts threads without limit
        self.max_connections = max_connections or CONF.data_path.max_connections
        self._refused_logged_at = 0.0
        self._conns: set[socket.socket] = set()
        self._conns_lock = threading.Lock()
        self.ssl_context: Optional[ssl.SSLContext] = None
        if cert_file and key_file:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(cert_file, key_file)
            # no TLS 1.3 session tickets: an idle keep-alive connection then carries no unread bytes, so the
            # client can treat "readable" as "closed by the agent"
            ctx.num_tickets = 0
            self.ssl_context = ctx
        # copies of snapshots go over TLS even where nothing else on this port does: with the agent's own certificate,
        # for a connection that begins with a TLS handshake (copies.py)
        self.copies_context: Optional[ssl.SSLContext] = None
        super().__init__((bind, port), _Handler)

    def certificate(self, cert_file: Optional[str], host: str) -> str:
        """The sha256 of the certificate a host that fetches a snapshot's files will see here: the listener's, else one
        made now for that alone."""
        if self.ssl_context is not None and cert_file:
            with open(cert_file) as f:
                pem = f.read()
            end = "-----END CERTIFICATE-----"
            first = pem[pem.index("-----BEGIN CERTIFICATE-----"):pem.index(end) + len(end)]
            return hashlib.sha256(ssl.PEM_cert_to_DER_cert(first)).hexdigest()
        self.copies_context, sha256 = copies.own_certificate(host)
        return sha256

    def finish_request(self, request, client_address):  # noqa: ANN001
        # the TLS handshake runs in the connection's own thread, not in the accept loop
        ctx = self.ssl_context
        try:
            if ctx is None and self.copies_context is not None:
                request.settimeout(_Handler.timeout)
                if request.recv(1, socket.MSG_PEEK) == b"\x16":              # a TLS record: a handshake
                    ctx = self.copies_context
        except OSError:
            return
        if ctx is not None:
            try:
                request = ctx.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError) as e:
                LOG.warning("data path: TLS handshake with %s failed: %s", client_address[0], e)
                return
        super().finish_request(request, client_address)

    # keep-alive connections are tracked so that stopping the agent closes them (clients then reconnect)
    def process_request(self, request, client_address):  # noqa: ANN001
        with self._conns_lock:
            full = len(self._conns) >= self.max_connections
            if not full:
                self._conns.add(request)
        if full:
            now = time.monotonic()
            if now - self._refused_logged_at > 60:          # at most one line a minute under a flood
                self._refused_logged_at = now
                LOG.warning("data path: %d connections open ([data_path] max_connections); refusing %s",
                            self.max_connections, client_address[0])
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def shutdown_request(self, request):  # noqa: ANN001
        with self._conns_lock:
            self._conns.discard(request)
        super().shutdown_request(request)

    def shutdown(self) -> None:
        super().shutdown()
        with self._conns_lock:
            conns = list(self._conns)
        for s in conns:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, name="data-path", daemon=True)
        t.start()
        LOG.info("data path listening on %s:%s (%s)", *self.server_address[:2],
                 "TLS" if self.ssl_context is not None else "plain HTTP, HMAC-signed")
        return t

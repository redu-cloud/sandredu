"""sandredu-wsproxy: a terminal's websocket, carried to the agent on the sandbox's host (docs/terminal.md).

A client opens `GET /v1/sandboxes/<id>/terminal` with `Upgrade: websocket` and the one-time token the API answered
(`Authorization: Bearer <token>`, or the subprotocol `sandredu.token.<token>`). The proxy opens the token with the
token key (it holds no other secret of the cloud's), accepts the websocket, and sends the agent the stream request
the API signed and sealed in the token (`POST /v1/stream/terminal`, over TLS unless `[wsproxy] allow_plain_agents`).
Then it carries messages both ways:

- client binary messages are the terminal's input (data frames to the guest), client text messages are JSON control
  (`{"type": "resize", "cols", "rows"}`; other types are ignored);
- the guest's data frames go to the client as binary messages; first `{"type": "ready", ...}`, and its exit as
  `{"type": "exit", ...}` and a close 1000.

An SSH stream (`/v1/sandboxes/<id>/ssh`, docs/ssh.md) carries the TCP connection's bytes as binary messages both ways
and nothing else: no ready or exit message (its end is the close), client text messages ignored.

Nothing of a session's bytes and never the token is logged: one line when a session opens and one when it closes.
Whatever the guest or the agent says goes to the client only as these messages, and to the log only as a code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import time
import urllib.parse
from typing import Any, Optional

from wsproto import ConnectionType, WSConnection
from wsproto.connection import ConnectionState
from wsproto.events import (AcceptConnection, BytesMessage, CloseConnection, Ping, Pong, RejectConnection,
                            RejectData, Request, TextMessage)

from sandredu.common import streams, wstoken
from sandredu.common.datapath import HEADER

LOG = logging.getLogger(__name__)

PROTOCOL = "sandredu.terminal.v1"
PROTOCOLS = {"terminal": "sandredu.terminal.v1", "ssh": "sandredu.ssh.v1"}
TOKEN_PROTOCOL = "sandredu.token."
PATH_RE = re.compile(r"/v1/sandboxes/([0-9A-Za-z-]{1,64})/(terminal|ssh)")
HANDSHAKE_MAX = 32 * 1024          # bytes of the upgrade request (the token is at most 10 KiB)
HANDSHAKE_S = 10.0
AGENT_HEAD_MAX = 64 * 1024
AGENT_OPEN_S = 30.0                # the owner process gives the guest 15 s; the agent adds its connect
CONTROL_MAX = 4096                 # bytes of one text message from the client

# close codes (docs/terminal.md, "The websocket")
NORMAL, GOING_AWAY, POLICY, TOO_BIG, INTERNAL = 1000, 1001, 1008, 1009, 1011
GONE, IDLE, CONFLICT, ENDED, TOO_MANY, UNSUPPORTED, DENIED = 4404, 4408, 4409, 4410, 4429, 4501, 4403


class Refused(Exception):
    """The agent did not open the stream: a close code and fixed words for the client; `detail` only for the log
    (codes and types, never what a guest or a host wrote)."""

    def __init__(self, code: int, reason: str, detail: str = ""):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.detail = detail


# the words of each kind's close reasons (an SSH stream's said "terminal": review of 792338a)
WORDS = {"terminal": {"name": "terminal", "a": "a terminal", "the": "the terminal", "many": "terminals"},
         "ssh": {"name": "SSH", "a": "an SSH connection", "the": "the SSH connection", "many": "SSH connections"}}


def _words(kind: Any) -> dict[str, str]:
    return WORDS.get(kind if isinstance(kind, str) else "", WORDS["terminal"])


def _refusal(status: int, payload: Any, stream: str = "terminal") -> Refused:
    """The agent's error answer (a call's error shape) as a close code with fixed words."""
    w = _words(stream)
    err = (payload or {}).get("error") if isinstance(payload, dict) else None
    err = err if isinstance(err, dict) else {}
    kind = str(err.get("type") or "")[:40]
    code = str(((err.get("kwargs") or {}) if isinstance(err.get("kwargs"), dict) else {}).get("code") or "")[:40]
    detail = f"{status} {kind} {code}".strip()
    if kind == "ShimError":
        return {
            "unsupported": Refused(UNSUPPORTED, f"this sandbox's template has no {w['name']} support", detail),
            "suspended": Refused(CONFLICT, "the sandbox is suspended", detail),
            "invalid_state": Refused(CONFLICT, f"the sandbox cannot take {w['a']} now", detail),
            "busy": Refused(TOO_MANY, f"too many {w['many']} in this sandbox", detail),
            "denied": Refused(DENIED, "a rule of the sandbox denied it", detail),
            "gone": Refused(GONE, "the sandbox is gone", detail),
        }.get(code, Refused(INTERNAL, f"{w['the']} could not be opened", detail))
    if kind == "TooManyRequests":
        return Refused(TOO_MANY, f"too many {w['many']} on the sandbox's host", detail)
    if kind == "Forbidden":
        return Refused(POLICY, "the token was refused", detail)
    if kind in ("NotFound", "SandboxNotFound"):
        return Refused(GONE, "the sandbox is gone", detail)
    return Refused(INTERNAL, f"{w['the']} could not be opened", detail)


class Proxy:
    def __init__(self, token_keys: list[str], ca_file: Optional[str] = None, allow_plain_agents: bool = False,
                 max_sessions: int = 1000, max_per_project: int = 50, ping_interval_s: float = 30.0,
                 connect_timeout_s: float = 5.0):
        self.keys = [k for k in token_keys if k]
        if not self.keys:
            raise ValueError("sandredu-wsproxy needs a token key ([wsproxy] token_key)")
        self.ca_file = ca_file
        self.allow_plain_agents = allow_plain_agents
        self.max_sessions = max_sessions
        self.max_per_project = max_per_project
        self.ping_interval_s = ping_interval_s
        self.connect_timeout_s = connect_timeout_s
        self.nonces = wstoken.UsedNonces(group_limit=max(10 * max_per_project, 100))
        self.sessions = 0
        self.per_project: dict[str, int] = {}
        self._ssl: Optional[ssl.SSLContext] = None

    # -- the handshake -------------------------------------------------------------------------------------------
    @staticmethod
    def _token(req: Request) -> Optional[str]:
        for name, value in req.extra_headers or []:
            if name.lower() == b"authorization":
                parts = value.decode("latin-1").split(None, 1)
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    return parts[1].strip()
        for p in req.subprotocols or []:
            if p.startswith(TOKEN_PROTOCOL):
                return p[len(TOKEN_PROTOCOL):]
        return None

    @staticmethod
    def _peer(req: Request, writer) -> str:
        for name, value in req.extra_headers or []:
            if name.lower() == b"x-forwarded-for":          # HAProxy's (option forwardfor): the client's address
                return value.decode("latin-1").split(",")[0].strip()[:64]
        return str((writer.get_extra_info("peername") or ("?",))[0])

    async def _read_request(self, reader: asyncio.StreamReader, ws: WSConnection, writer) -> Optional[Request]:
        got = 0
        deadline = time.monotonic() + HANDSHAKE_S
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            data = await asyncio.wait_for(reader.read(8192), left)
            if not data:
                return None
            if got == 0 and data.startswith(b"GET /healthcheck "):
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 3\r\n"
                             b"Connection: close\r\n\r\nok\n")
                await asyncio.wait_for(writer.drain(), 5)
                return None
            got += len(data)
            if got > HANDSHAKE_MAX:
                return None
            ws.receive_data(data)
            for event in ws.events():
                if isinstance(event, Request):
                    return event

    @staticmethod
    def _reject(ws: WSConnection, status: int, message: str) -> bytes:
        body = json.dumps({"error": message}).encode()
        return ws.send(RejectConnection(status_code=status, headers=[(b"content-type", b"application/json"),
                                                                     (b"content-length", str(len(body)).encode())],
                                        has_body=True)) + ws.send(RejectData(data=body))

    # -- the agent ----------------------------------------------------------------------------------------------
    def _ssl_context(self) -> ssl.SSLContext:
        if self._ssl is None:
            self._ssl = ssl.create_default_context(cafile=self.ca_file or None)
        return self._ssl

    async def _open_agent(self, claims: dict[str, Any]) -> tuple[asyncio.StreamReader, Any, dict[str, Any]]:
        w = _words(claims.get("k"))
        u = urllib.parse.urlsplit(str(claims.get("url") or ""))
        if u.scheme not in ("http", "https") or not u.hostname:
            raise Refused(INTERNAL, f"{w['the']} could not be opened", "no data path URL in the token")
        tls = u.scheme == "https"
        if not tls and not self.allow_plain_agents:
            raise Refused(UNSUPPORTED, f"{w['many']} need TLS to the sandbox's host on this cloud", "plain agent URL")
        body, auth = claims.get("body"), claims.get("auth")
        if not isinstance(body, str) or not isinstance(auth, str) or "\r" in auth or "\n" in auth:
            raise Refused(INTERNAL, f"{w['the']} could not be opened", "no signed request in the token")
        kind = claims.get("k")
        if kind not in PROTOCOLS:
            raise Refused(INTERNAL, f"{w['the']} could not be opened", "unknown stream kind")
        port = u.port or (443 if tls else 80)
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(u.hostname, port, ssl=self._ssl_context() if tls else None,
                                        server_hostname=u.hostname if tls else None, limit=AGENT_HEAD_MAX),
                self.connect_timeout_s)
        except (OSError, asyncio.TimeoutError, ssl.SSLError) as e:
            raise Refused(INTERNAL, "the sandbox's host did not answer", f"{u.netloc}: {type(e).__name__}")
        try:
            raw = body.encode()
            path = f"/v1/stream/{kind}"
            head = (f"POST {path} HTTP/1.1\r\nHost: {u.netloc}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(raw)}\r\nConnection: Upgrade\r\nUpgrade: sandredu-stream/1\r\n"
                    f"{HEADER}: {auth}\r\n\r\n").encode()
            writer.write(head + raw)
            await asyncio.wait_for(writer.drain(), AGENT_OPEN_S)
            try:
                got = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), AGENT_OPEN_S)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as e:
                raise Refused(INTERNAL, "the sandbox's host did not answer", type(e).__name__)
            lines = got.decode("latin-1").split("\r\n")
            try:
                status = int(lines[0].split()[1])
            except (IndexError, ValueError):
                raise Refused(INTERNAL, f"{w['the']} could not be opened", "bad status line")
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            if status == 101:
                try:
                    result = json.loads(headers.get("x-sandredu-stream") or "{}")
                except ValueError:
                    result = {}
                return reader, writer, result if isinstance(result, dict) else {}
            payload: Any = None
            try:
                n = min(int(headers.get("content-length") or 0), AGENT_HEAD_MAX)
                payload = json.loads(await asyncio.wait_for(reader.readexactly(n), 10)) if n else None
            except (ValueError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                payload = None
            raise _refusal(status, payload, kind)
        except BaseException:
            # whatever ends the open (a refusal, a timeout, the client's session cancelled): the agent's connection
            # goes with it, so no stream is left running without its client (review, finding 1)
            writer.close()
            raise

    # -- a session ----------------------------------------------------------------------------------------------
    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ws = WSConnection(ConnectionType.SERVER)
        try:
            req = await self._read_request(reader, ws, writer)
        except Exception as e:  # noqa: BLE001 - before any token: a bad request ends here, quietly
            hint = getattr(e, "event_hint", None)
            if isinstance(hint, RejectConnection):
                try:
                    writer.write(ws.send(hint))
                    await asyncio.wait_for(writer.drain(), 5)
                except Exception:  # noqa: BLE001
                    pass
            writer.close()
            return
        if req is None:
            writer.close()
            return
        peer = self._peer(req, writer)
        path = urllib.parse.urlsplit(req.target).path
        m = PATH_RE.fullmatch(path)
        claims = None
        if m:
            try:
                claims = wstoken.open_token(self._token(req) or "", self.keys, kind=m.group(2))
            except wstoken.TokenError as e:
                LOG.info("%s refused from %s: token %s", m.group(2), peer, e)
        if m is None or claims is None or claims.get("sid") != m.group(1) or \
                not self.nonces.use(claims["n"], claims["exp"], group=str(claims.get("prj") or "")):
            try:
                writer.write(self._reject(ws, 404 if m is None else 401,
                                          "no such path" if m is None else "the token was refused"))
                await asyncio.wait_for(writer.drain(), 5)
            except Exception:  # noqa: BLE001
                pass
            writer.close()
            return
        project = str(claims.get("prj") or "")
        kind = m.group(2)
        try:
            proto = PROTOCOLS[kind]
            writer.write(ws.send(AcceptConnection(subprotocol=proto if proto in (req.subprotocols or []) else None)))
            await asyncio.wait_for(writer.drain(), 5)
        except Exception:  # noqa: BLE001 - the client left during the upgrade: its token is used, nothing opened
            writer.close()
            return
        w = _words(kind)
        if self.sessions >= self.max_sessions or self.per_project.get(project, 0) >= self.max_per_project:
            await self._close(ws, writer, TOO_MANY, f"too many {w['many']}")
            return
        self.sessions += 1
        self.per_project[project] = self.per_project.get(project, 0) + 1
        t0 = time.monotonic()
        counts = {"in": 0, "out": 0}
        code, reason = INTERNAL, f"{w['the']} ended"
        LOG.info("%s %s of sandbox %s (project %s, user %s) opening from %s", kind, claims.get("sess"),
                 claims.get("sid"), project, claims.get("usr"), peer)
        try:
            code, reason = await self._session(ws, reader, writer, claims, counts)
        except Exception:  # noqa: BLE001
            LOG.warning("%s %s of sandbox %s failed", kind, claims.get("sess"), claims.get("sid"), exc_info=True)
            code, reason = INTERNAL, f"{w['the']} failed"
        finally:
            self.sessions -= 1
            left = self.per_project.get(project, 1) - 1
            if left > 0:
                self.per_project[project] = left
            else:
                self.per_project.pop(project, None)
            await self._close(ws, writer, code, reason)
            LOG.info("%s %s of sandbox %s closed: %s %s after %.1f s, %d bytes in, %d out", kind, claims.get("sess"),
                     claims.get("sid"), code, reason, time.monotonic() - t0, counts["in"], counts["out"])

    @staticmethod
    async def _close(ws: WSConnection, writer, code: int, reason: str) -> None:
        try:
            if ws.state in (ConnectionState.OPEN, ConnectionState.REMOTE_CLOSING):
                writer.write(ws.send(CloseConnection(code=code, reason=reason)))
            await asyncio.wait_for(writer.drain(), 5)
        except Exception:  # noqa: BLE001 - the client is gone, or does not read
            pass
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass

    async def _session(self, ws: WSConnection, reader, writer, claims: dict[str, Any],
                       counts: dict[str, int]) -> tuple[int, str]:
        try:
            a_reader, a_writer, result = await self._open_agent(claims)
        except Refused as e:
            LOG.info("%s %s of sandbox %s refused by its host: %s", claims.get("k"), claims.get("sess"),
                     claims.get("sid"), e.detail)
            return e.code, e.reason
        # from here the agent's connection is closed whatever happens (review, finding 1)
        try:
            return await self._carry(ws, reader, writer, a_reader, a_writer, claims, counts, result)
        finally:
            try:
                a_writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _carry(self, ws, reader, writer, a_reader, a_writer, claims, counts, result) -> tuple[int, str]:
        idle_s = float(claims.get("idle") or 900)
        bound = max(5.0, float(self.ping_interval_s))
        last = [time.monotonic()]
        pong = [time.monotonic()]
        done: asyncio.Future = asyncio.get_running_loop().create_future()

        def finish(code: int, reason: str) -> None:
            if not done.done():
                done.set_result((code, reason))

        async def to_client(data: bytes) -> None:
            """Every write to the client is bounded: one that does not read is closed (review, finding 4)."""
            writer.write(data)
            try:
                await asyncio.wait_for(writer.drain(), bound)
            except asyncio.TimeoutError:
                finish(GOING_AWAY, "the client does not read")
                raise

        async def to_agent(data: bytes) -> None:
            a_writer.write(data)
            try:
                await asyncio.wait_for(a_writer.drain(), bound)
            except asyncio.TimeoutError:
                finish(INTERNAL, "the sandbox does not read")
                raise

        # a terminal's JSON says it is ready; an SSH stream carries the connection's bytes and nothing else, so a
        # ProxyCommand that writes every message out (websocat --binary, as redu hands it out) gets only SSH: the
        # ready message was sent on SSH streams too until 27 Nov 2026, and ssh failed "banner exchange: ... invalid
        # format" (measured on a live cloud with websocat 1.13.0). Its exit has no message either (below), and what
        # else the proxy says is a close code or a websocket ping, never a message
        if claims.get("k") == "terminal":
            pid = result.get("pid")
            await to_client(ws.send(TextMessage(data=json.dumps({"type": "ready", "id": claims.get("sess"),
                                                                 "pid": pid if isinstance(pid, int) else None}))))

        async def client_to_agent() -> None:
            text = bytearray()
            while not done.done():
                data = await reader.read(65536)
                if not data:
                    finish(GOING_AWAY, "the client left")
                    return
                try:
                    ws.receive_data(data)
                    events = list(ws.events())
                except Exception:  # noqa: BLE001 - not a websocket frame, bad UTF-8, too large
                    finish(POLICY, "not a websocket message")
                    return
                out = bytearray()
                for ev in events:
                    if isinstance(ev, BytesMessage):
                        if ev.data:
                            counts["in"] += len(ev.data)
                            last[0] = time.monotonic()
                            out += streams.data_frames(bytes(ev.data))
                    elif isinstance(ev, TextMessage):
                        text += ev.data.encode()
                        if len(text) > CONTROL_MAX:
                            finish(TOO_BIG, "a control message is too large")
                            return
                        if ev.message_finished:
                            if claims.get("k") == "terminal":     # an SSH stream has no control messages
                                out += self._control(bytes(text), last)
                            text.clear()
                    elif isinstance(ev, Ping):
                        await to_client(ws.send(ev.response()))
                    elif isinstance(ev, Pong):
                        pong[0] = time.monotonic()
                    elif isinstance(ev, CloseConnection):
                        finish(NORMAL, "closed by the client")
                        return
                if out:
                    await to_agent(bytes(out))

        async def agent_to_client() -> None:
            frames = streams.FrameReader()
            while not done.done():
                data = await a_reader.read(65536)
                if not data:
                    quiet = time.monotonic() - last[0]
                    finish(IDLE, "idle timeout") if quiet >= idle_s - 5 else \
                        finish(ENDED, "the session was ended by its host")
                    return
                try:
                    got = frames.feed(data)
                except streams.FrameError:
                    finish(INTERNAL, "the sandbox sent something that is not a frame")
                    return
                for kind, payload in got:
                    if kind == streams.DATA:
                        counts["out"] += len(payload)
                        last[0] = time.monotonic()
                        await to_client(ws.send(BytesMessage(data=payload)))
                    elif kind == streams.EXIT:
                        if claims.get("k") == "ssh":
                            finish(NORMAL, "the connection ended")
                            return
                        try:
                            ex = json.loads(payload)
                        except ValueError:
                            ex = {}
                        ex = ex if isinstance(ex, dict) else {}
                        code, sig = ex.get("exit_code"), ex.get("signal")
                        msg = {"type": "exit", "exit_code": code if isinstance(code, int) else None,
                               "signal": sig if isinstance(sig, int) else None}
                        await to_client(ws.send(TextMessage(data=json.dumps(msg))))
                        finish(NORMAL, "the command ended")
                        return

        async def keepalive() -> None:
            """Idle and ping deadlines, in a task of their own whose only write is bounded."""
            sent = 0.0
            while not done.done():
                await asyncio.sleep(1.0)
                now = time.monotonic()
                if now - last[0] >= idle_s:
                    finish(IDLE, "idle timeout")
                    return
                if now - pong[0] > 2 * self.ping_interval_s:
                    finish(GOING_AWAY, "the client does not answer")
                    return
                if now - sent >= self.ping_interval_s:
                    sent = now
                    writer.write(ws.send(Ping(payload=b"sandredu")))   # not awaited: a full buffer ends above

        tasks = [asyncio.create_task(t()) for t in (client_to_agent, agent_to_client, keepalive)]

        def on_task_end(t: asyncio.Task) -> None:
            if t.cancelled():
                return
            ex = t.exception()
            if ex is not None:
                finish(GOING_AWAY if isinstance(ex, (ConnectionError, OSError, asyncio.TimeoutError)) else INTERNAL,
                       "the connection failed")
            elif not done.done() and t is not tasks[2]:
                finish(INTERNAL, f"{_words(claims.get('k'))['the']} ended")

        for t in tasks:
            t.add_done_callback(on_task_end)
        try:
            return await done
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _control(raw: bytes, last: list) -> bytes:
        try:
            msg = json.loads(raw)
        except ValueError:
            return b""
        if isinstance(msg, dict) and msg.get("type") == "resize":
            cols, rows = msg.get("cols"), msg.get("rows")
            if isinstance(cols, int) and isinstance(rows, int) and 0 < cols <= 1000 and 0 < rows <= 1000:
                last[0] = time.monotonic()
                return streams.resize(cols, rows)
        return b""


async def serve(proxy: Proxy, host: str, port: int, ready: Optional[asyncio.Future] = None,
                ssl_context: Optional[ssl.SSLContext] = None) -> None:
    server = await asyncio.start_server(proxy.handle, host, port, limit=AGENT_HEAD_MAX, ssl=ssl_context)
    LOG.info("sandredu-wsproxy listening on %s (%s)", ", ".join(str(s.getsockname()) for s in server.sockets),
             "TLS" if ssl_context else "plain")
    if ready is not None and not ready.done():
        ready.set_result(server.sockets[0].getsockname()[1])
    async with server:
        await server.serve_forever()

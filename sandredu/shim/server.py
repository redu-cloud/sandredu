"""Control socket of the owner process: framed JSON requests from sandredu-agent over a Unix socket.

Request: {"id": n, "op": "<name>", ...args}. Response: {"id": n, "ok": true, "result": {...}} or
{"id": n, "ok": false, "error": "...",
 "code": "denied|invalid_state|suspended|saved|not_found|busy|in_use|no_egress_proxy|guest|internal"}.
Binary payloads (stdin, file data, stdout/stderr) travel base64-encoded under *_b64 keys.
"""

from __future__ import annotations

import base64
import os
import socket
import socketserver
import threading
import time
import traceback
from typing import Any, Callable

from sandredu.common import uds
from sandredu.common.framing import recv_frame, send_frame
from sandredu.guest_client import GuestError
from sandredu.shim.core import (Busy, Denied, InUse, InvalidState, NoEgressProxy, PastEnd, Saved, Shim,
                                Suspended, UnknownExec, Unsupported)


def _b(d: dict[str, Any], key: str):
    v = d.get(key)
    return base64.b64decode(v) if v is not None else None


def dispatch(shim: Shim, req: dict[str, Any], on_destroy: Callable[[], None]) -> dict[str, Any]:
    op = req.get("op")
    if op == "status":
        return shim.status()
    if op == "net_bytes":                 # bytes through its NIC (docs/net-rate.md), for GET /v1/sandboxes/{id}
        return {"traffic": shim.net_bytes()}
    if op == "start":
        return shim.start(warm=req.get("warm", True))
    if op == "claim":
        out = shim.claim(req.get("owner") or {}, env=req.get("env"), request_id=req.get("request_id"),
                         rules=req.get("rules"), idle_pause_s=req.get("idle_pause_s"), disk_gb=req.get("disk_gb"),
                         net=req.get("net"), user_snapshot=bool(req.get("user_snapshot")),
                         net_rate_mbit=req.get("net_rate_mbit"), direct=req.get("direct"))
        first = req.get("first_exec")
        if isinstance(first, dict) and isinstance(out, dict):
            # a create's first command in its claim's own call (redu's speed plan of 4 Dec 2026, S3 M2), run as the
            # exec op runs one, right after the claim: the same rules, the event log's order (the claim's records,
            # then exec.request and exec.result), and its error answered as the agent's exec after the claim was
            # (firstexec.error); one call of the agent's to this process fewer. Only after a claim that succeeded
            t0 = time.perf_counter()
            out = {**out, "exec": _first_exec(shim, first, req.get("request_id"))}
            if isinstance(out.get("timings"), dict):
                out["timings"]["first_exec_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        return out
    if op == "direct_stop":
        return shim.direct_stop(reason=req.get("reason") or "api")
    # direct pause and resume (docs/direct-pause-resume.md): the front service's leases for this sandbox, as its host's
    # agent hands them on (7.1), the token's revocation (7.6), and an operator's close of a gap in the records (9)
    if op == "direct_lease":
        return shim.direct_lease(req.get("epoch"), req.get("sent_at_ms"), req.get("items"))
    if op == "direct_revoke":
        return shim.direct_revoke(reason=req.get("reason") or "api")
    if op == "direct_gap_close":
        return shim.direct_gap_close(req.get("from_n"), req.get("to_n"), req.get("reason"), by=req.get("by"))
    if op == "set_egress_own":
        return shim.set_egress_own(req.get("cidrs") or [])
    if op == "exec":
        return _exec(shim, req)
    if op == "exec_start":
        return shim.exec_start(req["argv"], env=req.get("env"), cwd=req.get("cwd"), stdin=_b(req, "stdin_b64"),
                               timeout_ms=req.get("timeout_ms"), request_id=req.get("request_id"),
                               limit=req.get("limit") or 0)
    if op == "exec_get":
        return shim.exec_get(req["exec_id"], stdout_offset=req.get("stdout_offset") or 0,
                             stderr_offset=req.get("stderr_offset") or 0, wait_ms=req.get("wait_ms") or 0,
                             max_bytes=req.get("max_bytes") or 1024 * 1024)
    if op == "exec_list":
        return {"execs": shim.exec_list()}
    if op == "exec_kill":
        return shim.exec_kill(req["exec_id"], signal=req.get("signal") or "KILL")
    if op == "volume_attach":
        return shim.volume_attach(int(req["slot"]), req["device_path"], req["mount_path"], req["volume_id"],
                                  format_blank=bool(req.get("format_blank", True)),
                                  attachment_id=req.get("attachment_id"))
    if op == "volume_slots":
        return shim.volume_slots()
    if op == "resize":
        return shim.resize(int(req["vcpus"]), int(req["memory_mb"]))
    if op == "volume_detach":
        slot = req.get("slot")
        return shim.volume_detach(req["volume_id"], slot=int(slot) if slot is not None else None,
                                  force=bool(req.get("force")), cancel=req.get("cancel"))
    if op == "volume_release_all":
        return {"volumes": shim.volume_release_all()}
    if op == "write_file":
        return shim.write_file(req["path"], _b(req, "data_b64") or b"", mode=req.get("mode"))
    if op == "write_file_part":
        # a part of a larger file, in place at its offset (decision D27)
        return shim.write_file_part(req["path"], _b(req, "data_b64") or b"", int(req["offset"]))
    if op == "read_file":
        r = shim.read_file_part(req["path"], offset=req.get("offset") or 0, max_bytes=req.get("max_bytes"))
        return {"data_b64": base64.b64encode(r["data"]).decode(), "more": r.get("more"), "size": r.get("size"),
                "offset": r.get("offset")}
    if op == "pause":
        return shim.pause()
    if op == "end_sessions":
        # terminals and SSH through the engine ended on demand (redu's review of 892a71a, item 2)
        return shim.end_sessions(kind=req.get("kind"), session_id=req.get("session_id"),
                                 request_id=req.get("request_id"), user_id=req.get("user_id"))
    if op == "resume":
        # the conductor's wake for inbound traffic only while the traffic still waits (docs/wake-on-traffic.md)
        return shim.resume(reason=req.get("reason"), if_wake_requested=bool(req.get("if_wake_requested")))
    if op == "suspend":
        # an idle suspend ([agent] idle_suspend_s) only of a sandbox still paused that long
        kw = {"if_paused_s": req["if_paused_s"]} if req.get("if_paused_s") is not None else {}
        return shim.suspend(reason=req.get("reason") or "api", **kw)
    if op == "live_log":
        # a sandbox with no end: its live log in day parts, aged (P39)
        return shim.set_live_log(req.get("full_days"), req.get("keep_days"))
    if op == "idle_pause":
        return shim.set_idle_pause(req.get("idle_pause_s"), request_id=req.get("request_id"))
    if op == "ssh_keys":
        return shim.set_ssh_keys(req.get("keys") or [], request_id=req.get("request_id"), user_id=req.get("user_id"))
    if op == "secrets":
        # values only in this call and the owner process's memory; validated there (docs/secrets.md)
        return shim.set_secrets(req.get("secrets") or [], request_id=req.get("request_id"))
    if op == "egress_rules":
        return shim.set_egress_rules(req.get("rules"), request_id=req.get("request_id"), by=req.get("by"))
    if op == "snapshot":
        return shim.take_snapshot(req["directory"], snapshot_id=req.get("snapshot_id"))
    if op == "events":
        # with the direct calls' counters, read before the records (section 9), and only `kinds` when asked
        kinds = req.get("kinds")
        return shim.direct_events(req.get("since_seq", 0), req.get("limit", 1000),
                                  kinds=[str(k) for k in kinds] if isinstance(kinds, list) else None)
    if op == "usage":
        return shim.usage()
    if op == "save":
        # saved for the host's maintenance (decision D20): once saved, this process ends; a new one restores it
        r = shim.save(reason=req.get("reason") or "maintenance", wait_s=float(req.get("wait_s", 30.0)))
        if shim.state == "saved":
            on_destroy()
        return r
    if op == "destroy":
        r = shim.destroy(reason=req.get("reason", "api"))
        on_destroy()
        return r
    raise ValueError(f"unknown op {op!r}")


def _exec(shim: Shim, req: dict[str, Any]) -> dict[str, Any]:
    """The exec op: the command's result with its output as base64."""
    r = shim.exec(req["argv"], env=req.get("env"), cwd=req.get("cwd"), stdin=_b(req, "stdin_b64"),
                  timeout_ms=req.get("timeout_ms"), request_id=req.get("request_id"))
    r = dict(r)
    r["stdout_b64"] = base64.b64encode(r.pop("stdout", b"")).decode()
    r["stderr_b64"] = base64.b64encode(r.pop("stderr", b"")).decode()
    return r


def _first_exec(shim: Shim, first: dict[str, Any], request_id: Any) -> dict[str, Any]:
    """A claim's first command: its result as the exec op gives it, or the error the agent's exec would have raised,
    as firstexec.error answers it. Never raises: the claim has handed the VM over."""
    try:
        return _exec(shim, {**first, "argv": list(first.get("argv") or []), "request_id": request_id})
    except Exception as e:  # noqa: BLE001
        from sandredu.common import firstexec
        from sandredu.shim.client import ShimError

        frame = error_response(None, e)
        return firstexec.error(ShimError(frame["code"], frame["error"], frame.get("rule")))


def error_response(rid: Any, e: BaseException) -> dict[str, Any]:
    """The answer frame of a call that raised `e`: its code, and its message."""
    if isinstance(e, Denied):
        return {"id": rid, "ok": False, "code": "denied", "error": e.message or str(e), "rule": e.rule_id}
    # Suspended before InvalidState, of which it is one: the API wakes the sandbox on this code (decision D14)
    for cls, code in ((Saved, "saved"), (Suspended, "suspended"), (InvalidState, "invalid_state"),
                      (UnknownExec, "not_found"),
                      (Busy, "busy"), (InUse, "in_use"), (NoEgressProxy, "no_egress_proxy"),
                      (Unsupported, "unsupported"), (PastEnd, "past_end"), (GuestError, "guest")):
        if isinstance(e, cls):
            return {"id": rid, "ok": False, "code": code, "error": str(e)}
    return {"id": rid, "ok": False, "code": "internal", "error": f"{type(e).__name__}: {e}",
            "trace": traceback.format_exc(limit=5)}


def serve_stream(shim: Shim, sock: socket.socket, req: dict[str, Any]) -> None:
    """A `stream_open` request on `sock`: answered once the stream runs (or with its error), then the connection is the
    stream's until it ends (docs/terminal.md). The caller closes `sock` after."""
    rid = req.get("id", 0)
    replied = []

    def reply(result: dict[str, Any]) -> None:
        send_frame(sock, {"id": rid, "ok": True, "result": result})
        replied.append(True)

    try:
        shim.stream_serve(sock, req, reply)
    except Exception as e:  # noqa: BLE001
        if not replied:
            try:
                send_frame(sock, error_response(rid, e))
            except OSError:
                pass


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        srv: "ShimServer" = self.server  # type: ignore[assignment]
        sock: socket.socket = self.request
        while True:
            try:
                req = recv_frame(sock)
            except Exception:
                return
            if req is None:
                return
            rid = req.get("id", 0)
            if req.get("op") == "stream_open":
                # the connection is the stream's from here on: nothing else is served on it
                serve_stream(srv.shim, sock, req)
                return
            try:
                result = dispatch(srv.shim, req, srv.request_shutdown)
                resp = {"id": rid, "ok": True, "result": result}
            except Exception as e:  # noqa: BLE001
                resp = error_response(rid, e)
            try:
                send_frame(sock, resp)
            except OSError:
                return


class ShimServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, path: str, shim: Shim):
        if os.path.exists(path):
            os.unlink(path)
        self.shim = shim
        self._path = path
        super().__init__(path, _Handler, bind_and_activate=False)
        uds.bind(self.socket, path)
        self.server_address = path
        self.server_activate()
        os.chmod(path, 0o600)

    def request_shutdown(self) -> None:
        threading.Thread(target=self.shutdown, daemon=True).start()

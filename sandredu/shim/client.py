"""Agent-side client of one owner process (sandredu-shim) control socket."""

from __future__ import annotations

import base64
import itertools
import socket
import threading
import time
from typing import Any, Optional

from sandredu.common import uds
from sandredu.common.framing import recv_frame, send_frame


class ShimError(Exception):
    """Error from an owner process. Rebuilt from `kwargs` when it crosses oslo.messaging RPC."""

    def __init__(self, code: str = "internal", message: str = "", rule: Optional[str] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.rule = rule
        self.kwargs = {"code": code, "message": message, "rule": rule}
        self.args = ()

    def __str__(self) -> str:
        return self.message


# How long the agent waits for an owner process's volume calls: longer than the owner process's own worst case (an
# attach waits for another volume operation there, mounts and formats within VOLUME_MOUNT_MS and unmounts again on
# failure within VOLUME_UNMOUNT_MS; sandredu/shim/core.py), so the agent never lets go of a volume the owner process
# is still putting into the VM (review of 959dca9: at 120 s it did, while a format went on)
VOLUME_WAIT_S = {"volume_attach": 480.0, "volume_detach": 480.0, "volume_release_all": 600.0}

# How long the agent waits for an owner process's snapshot (decision D14): the VM's memory is written and its scratch
# disk copied (holes and reflinks skipped, the used blocks copied), which for a large VM with a full disk is minutes
# (review of d3b45e6, finding 3). The API's call waits longer than this (agent/rpcapi.py SNAPSHOT_RPC_S), so the API
# does not give up on a snapshot the agent still takes. A suspend writes the same (decision D14, item 4), and a wake from
# it waits for a suspend under way to end first.
SNAPSHOT_WAIT_S = 540.0
LONG_OPS = ("snapshot", "suspend", "resume")


class ShimClient:
    """A small pool of persistent connections to one shim (requests on one connection are sequential)."""

    def __init__(self, path: str, timeout: float = 120.0):
        self.path = path
        self.timeout = timeout
        self._idle: list[socket.socket] = []
        self._lock = threading.Lock()
        self._ids = itertools.count(1)

    def _connect(self, deadline_s: float = 0.0) -> socket.socket:
        t0 = time.monotonic()
        while True:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            try:
                uds.connect(s, self.path)
                return s
            except OSError:
                s.close()
                if time.monotonic() - t0 >= deadline_s:
                    raise
                time.sleep(0.005)

    def wait_ready(self, deadline_s: float = 30.0) -> None:
        s = self._connect(deadline_s=deadline_s)
        with self._lock:
            self._idle.append(s)

    def call(self, op: str, bound_s: Optional[float] = None, **args: Any) -> Any:
        """One request and its answer. `bound_s`: the answer waited for at most this long (the lease channel's 1 s per
        owner process, docs/direct-pause-resume.md S3), else the socket's timeout raises; a connection that timed out is
        closed, never kept, so a late answer never meets the next call."""
        with self._lock:
            s = self._idle.pop() if self._idle else None
        if s is None:
            s = self._connect()
        req = {"id": next(self._ids), "op": op}
        req.update({k: v for k, v in args.items() if v is not None})
        wait = float(bound_s) if bound_s is not None else self.wait_s(op, args)
        try:
            s.settimeout(wait)
            send_frame(s, req)
            resp = recv_frame(s)
        except Exception:
            s.close()
            raise
        if resp is None:
            s.close()
            raise ShimError("gone", "shim closed the connection")
        with self._lock:
            self._idle.append(s)
        if not resp.get("ok"):
            raise ShimError(resp.get("code", "internal"), resp.get("error", ""), resp.get("rule"))
        return resp.get("result")

    def wait_s(self, op: str, args: dict[str, Any]) -> float:
        """How long a call of `op` waits for the owner process's answer. An exec waits as long as its own deadline (the
        guest kills it then) plus a margin, not a fixed 120 s; so does a claim that carries a create's first command
        (c44c8d9: the command runs inside the claim's call), which the base wait cut off after 120 s (release review of
        5 Dec 2026, M1): the waits of the API, this agent and the owner process nest for both as for exec."""
        wait = max(self.timeout, VOLUME_WAIT_S.get(op, 0.0), SNAPSHOT_WAIT_S if op in LONG_OPS else 0.0)
        if op == "save":                  # its wait for running calls, then a suspend's write (decision D20)
            wait = max(wait, SNAPSHOT_WAIT_S + float(args.get("wait_s") or 0))
        if op == "exec" and args.get("timeout_ms"):
            wait = max(self.timeout, args["timeout_ms"] / 1000 + 30)
        first = args.get("first_exec")
        if op == "claim" and isinstance(first, dict) and first.get("timeout_ms"):
            wait = max(wait, first["timeout_ms"] / 1000 + 30)
        return wait

    def close(self) -> None:
        with self._lock:
            for s in self._idle:
                s.close()
            self._idle.clear()

    def open_stream(self, timeout: float = 30.0, **args: Any) -> tuple[socket.socket, Any]:
        """A stream (docs/terminal.md) on a connection of its own: `stream_open` sent and answered, then the connection
        (blocking, no timeout) and the owner process's answer. A refusal raises ShimError as a call's does."""
        s = self._connect()
        try:
            s.settimeout(timeout)
            req = {"id": next(self._ids), "op": "stream_open"}
            req.update({k: v for k, v in args.items() if v is not None})
            send_frame(s, req)
            resp = recv_frame(s)
        except Exception:
            s.close()
            raise
        if resp is None:
            s.close()
            raise ShimError("gone", "shim closed the connection")
        if not resp.get("ok"):
            s.close()
            raise ShimError(resp.get("code", "internal"), resp.get("error", ""), resp.get("rule"))
        s.settimeout(None)
        return s, resp.get("result")

    # convenience wrappers ----------------------------------------------------------------------------------
    def exec(self, argv: list[str], env: Optional[dict[str, str]] = None, cwd: Optional[str] = None,
             stdin: Optional[bytes] = None, timeout_ms: Optional[int] = None,
             request_id: Optional[str] = None) -> dict[str, Any]:
        r = self.call("exec", argv=argv, env=env, cwd=cwd,
                      stdin_b64=base64.b64encode(stdin).decode() if stdin is not None else None,
                      timeout_ms=timeout_ms, request_id=request_id)
        r["stdout"] = base64.b64decode(r.pop("stdout_b64", ""))
        r["stderr"] = base64.b64decode(r.pop("stderr_b64", ""))
        return r

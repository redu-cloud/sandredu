"""Fakes for running the real API, conductor, agent and shim code in one process."""

from __future__ import annotations

import base64
import json
import os
import socket
import threading
import time
from typing import Optional

from sandredu.common.framing import recv_frame, send_frame
from sandredu.engines import base


class FakeGuest:
    """Speaks Firecracker's hybrid vsock handshake and sandredu-guest's protocol on a Unix socket."""

    def __init__(self, path: str):
        self.path = path
        self.files: dict[str, bytes] = {}
        self.subscribers: list = []
        self.paused = False
        self.claimed = None
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if os.path.exists(path):
            os.unlink(path)
        self.sock.bind(path)
        self.sock.listen(16)
        self._stop = False
        self.conns: list = []                       # every connection, closed with the VM (as a real one's are)
        self.procs: dict[int, list] = {}            # background commands: pid -> [ended event, signal]
        self.cpus_online: Optional[int] = None      # set by base.GUEST_CPUS (elastic sandboxes)
        self.cpus_fail = False                      # GUEST_CPUS exits 1
        self.cpus_trace = False                     # it does not run: the loader lists libraries and exits 0
        self.cpus_refuse: Optional[int] = None      # asked for this count: the guest gets there, then exits 1
        self._pid = 5000
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        line = b""
        while not line.endswith(b"\n"):
            ch = c.recv(1)
            if not ch:
                return
            line += ch
        assert line == b"CONNECT 1024\n", line
        c.sendall(b"OK 1073741824\n")
        while True:
            try:
                req = recv_frame(c)
            except Exception:
                return
            if req is None:
                return
            while self.paused:          # a paused VM does not answer
                time.sleep(0.001)
            if req.get("op") == "subscribe_events":
                send_frame(c, {"id": req["id"], "type": "subscribed", "ok": True})
                self.subscribers.append(c)
                return                  # the connection is now an event stream
            if req.get("op") == "exec" and req.get("stream"):
                send_frame(c, self._exec_stream(c, req))
                continue
            if req.get("op") == "connect":
                self._connect(c, req)
                return                  # the connection was the stream's
            if req.get("op") == "pty":
                if getattr(self, "no_pty", False):
                    # what a guest agent from before terminals answers (serde's error, under id 0)
                    send_frame(c, {"id": 0, "type": "error", "ok": False,
                                   "error": "bad request: unknown variant `pty`, expected one of `ping`, `claim`"})
                    continue
                self._pty(c, req)
                return                  # the connection was the session's
            send_frame(c, self.handle(req))

    def _connect(self, c, req):
        """A guest's `connect` to 127.0.0.1:<port> (docs/ssh.md): refused unless the fake's sshd runs; then it sends an
        SSH banner, echoes what it gets (recording it), and ends on `quit`."""
        from sandredu.common import streams

        self.connect_requests = getattr(self, "connect_requests", []) + [req]
        if not getattr(self, "sshd_running", False) or req.get("port") != 22:
            send_frame(c, {"id": req["id"], "type": "error", "ok": False,
                           "error": f"127.0.0.1:{req.get('port')}: Connection refused (os error 111)"})
            return
        send_frame(c, {"id": req["id"], "type": "connected", "ok": True, "port": req["port"]})
        c.sendall(streams.data_frames(b"SSH-2.0-fake\r\n"))
        frames = streams.FrameReader()
        self.ssh_received = b""
        try:
            while True:
                data = c.recv(65536)
                if not data:
                    return
                for kind, payload in frames.feed(data):
                    if kind == streams.DATA:
                        self.ssh_received += payload
                        if payload.strip() == b"quit":
                            c.sendall(streams.pack(streams.EXIT, b"{}"))
                            c.close()
                            return
                        c.sendall(streams.data_frames(payload))
        except OSError:
            return

    def _pty(self, c, req):
        """A terminal as the guest agent serves it (guest/src/pty.rs): `pty_opened`, then stream frames. The fake
        echoes input as output; `exit N` ends with exit code N; a resize answers `resized C R`; `flood N` writes N
        bytes of output."""
        import struct

        from sandredu.common import streams

        self.pty_requests = getattr(self, "pty_requests", []) + [req]
        send_frame(c, {"id": req["id"], "type": "pty_opened", "ok": True, "pid": 7000})
        frames = streams.FrameReader()
        self.pty_open = getattr(self, "pty_open", 0) + 1
        try:
            while True:
                data = c.recv(65536)
                if not data:
                    self.pty_hangups = getattr(self, "pty_hangups", 0) + 1
                    return
                while self.paused:
                    time.sleep(0.001)
                for kind, payload in frames.feed(data):
                    if kind == streams.DATA:
                        c.sendall(streams.data_frames(payload))
                        text = payload.decode(errors="replace").strip()
                        if text.startswith("exit "):
                            c.sendall(streams.pack(streams.EXIT, json.dumps(
                                {"exit_code": int(text.split()[1]), "signal": None}).encode()))
                            c.close()
                            return
                        if text.startswith("flood "):
                            c.sendall(streams.data_frames(b"x" * int(text.split()[1])))
                    elif kind == streams.RESIZE:
                        cols, rows = struct.unpack(">HH", payload)
                        c.sendall(streams.data_frames(f"resized {cols} {rows}\r\n".encode()))
        except OSError:
            self.pty_hangups = getattr(self, "pty_hangups", 0) + 1
        finally:
            self.pty_open -= 1

    def _exec_stream(self, c, req):
        """A streamed exec as the guest runs it: output frames as it comes, then `exit`. Under sandredu's background
        wrapper the shell's pid line comes first. Fake commands: `fake-ticker N SECONDS` writes N lines, one per
        SECONDS; `sleep S` waits (a kill ends it with the signal); `echo` writes its words; `fake-utf8` writes a
        character split over two frames."""
        import base64

        from sandredu.shim.core import BG_WRAPPER

        def out(kind, data):
            send_frame(c, {"id": req["id"], "type": kind, "ok": True, "data_b64": base64.b64encode(data).decode()})

        argv = req["argv"]
        self._pid += 1
        pid = self._pid
        if argv[:len(BG_WRAPPER)] == BG_WRAPPER:
            argv = argv[len(BG_WRAPPER):]
            out("stderr", f"sandredu-exec-pid {pid}\n".encode())
        proc = self.procs[pid] = [threading.Event(), None]
        code, signal = 0, None
        if argv[:1] == ["fake-ticker"]:
            for i in range(int(argv[1])):
                if proc[0].wait(float(argv[2])):
                    break
                out("stdout", f"tick {i + 1}\n".encode())
        elif argv[:1] == ["sleep"]:
            proc[0].wait(float(argv[1]))
        elif argv[:1] == ["echo"]:
            out("stdout", (" ".join(argv[1:]) + "\n").encode())
        elif argv[:1] == ["fake-utf8"]:
            data = "naïve ✓\n".encode()
            out("stdout", data[:3])
            out("stdout", data[3:])
        if proc[1] is not None:
            code, signal = None, proc[1]
        self.procs.pop(pid, None)
        return {"id": req["id"], "type": "exit", "ok": True, "exit_code": code, "signal": signal, "pid": pid,
                "duration_us": 100}

    def handle(self, req):
        import base64
        rid, op = req["id"], req["op"]
        if op == "ping":
            return {"id": rid, "type": "pong", "ok": True, "boot_id": "fake"}
        if op == "claim":
            self.claimed = req["sandbox_id"]
            return {"id": rid, "type": "claimed", "ok": True, "took_us": 5}
        if op == "set_time":
            return {"id": rid, "type": "time_set", "ok": True}
        if op == "exec":
            argv = req["argv"]
            for sub in list(self.subscribers):   # what the real guest's process connector reports
                try:
                    send_frame(sub, {"id": 0, "type": "event", "ok": True, "kind": "proc.exec", "pid": 4242,
                                     "ppid": 1, "argv": argv, "t_ns": time.time_ns()})
                except OSError:
                    self.subscribers.remove(sub)
            if argv[:1] == ["node"]:
                out, code = b"v26.13.0\n", 0
            elif argv[:1] == ["echo"]:
                out, code = (" ".join(argv[1:]) + "\n").encode(), 0
            elif argv[:3] == ["/bin/sh", "-c", 'kill -s "$0" -- "-$1"']:
                # the shim's kill of a background command's process group
                proc = self.procs.get(int(argv[4]))
                if proc is None:
                    out, code = b"", 1
                else:
                    proc[1] = {"KILL": 9, "TERM": 15, "INT": 2, "HUP": 1}.get(argv[3], 9)
                    proc[0].set()
                    out, code = b"", 0
            elif argv[:2] == ["/bin/sh", "-c"] and argv[2].startswith("exit "):
                out, code = b"", int(argv[2].split()[1])
            elif "sandredu-ssh" in argv:
                # the SSH keys script (sandredu/shim/sshkeys.py): $1 set or clear, $2 1 to end sessions; set moves
                # the staged files from /etc/sandredu/ssh/new into place, only when the template has sshd
                i = argv.index("sandredu-ssh")
                mode, end = argv[i + 1], argv[i + 2]
                self.ssh_script_runs = getattr(self, "ssh_script_runs", []) + [(mode, end)]
                d, n = "/etc/sandredu/ssh", "/etc/sandredu/ssh/new"
                staged = {k: v for k, v in self.files.items() if k.startswith(n + "/")}
                for k in staged:
                    del self.files[k]
                running = getattr(self, "sshd_running", False)
                if getattr(self, "no_sshd", False) and mode == "set":
                    out, code = b"sandredu-ssh: no-sshd\n", 3
                elif mode == "clear":
                    for k in [k for k in self.files if k.startswith(d + "/")]:
                        del self.files[k]
                    self.sshd_running = False
                    self.ssh_ended = getattr(self, "ssh_ended", 0) + (1 if running else 0)
                    out, code = (b"sandredu-ssh: ended\n" if running else b"") + b"sandredu-ssh: stopped\n", 0
                else:
                    # the host keys come on stdin ("sandredu-hostkey <file>" before each private key)
                    f = None
                    for line in base64.b64decode(req.get("stdin_b64") or "").decode().splitlines(keepends=True):
                        if line.startswith("sandredu-hostkey "):
                            f = n + "/" + line.split()[1]
                            staged[f] = b""
                        elif f:
                            staged[f] += line.encode()
                    self.ssh_stdin = getattr(self, "ssh_stdin", []) + [req.get("stdin_b64")]
                    old_keys = self.files.get(d + "/authorized_keys", b"").decode().splitlines()
                    new_keys = staged.get(n + "/authorized_keys", b"").decode().splitlines()
                    ended = running and (end == "1" or any(k not in new_keys for k in old_keys))
                    for k, v in staged.items():
                        self.files[d + k[len(n):]] = v
                    self.sshd_running = True
                    self.ssh_ended = getattr(self, "ssh_ended", 0) + (1 if ended else 0)
                    out = (b"sandredu-ssh: ended\n" if ended else b"") + b"sandredu-ssh: ok\n"
                    code = 0
            elif any(a.startswith("\nexec 3>&- 4>&-") for a in argv[:8] if isinstance(a, str)):
                # the volume scripts (shim/core.py): done, with their last lines
                from sandredu.shim import core
                out = f"{core.VOLUME_MOUNTED} 0\n".encode() if core.VOLUME_MOUNT in argv else \
                    f"{core.VOLUME_OUT}\n".encode()
                code = 0
            elif base.GUEST_CPUS in argv:
                # elastic sandboxes: the vCPUs below the count online, as the guest's kernel lists them
                if self.cpus_fail:
                    out, code = b"", 1
                elif self.cpus_trace:
                    out, code = b"\tlinux-vdso.so.1 (0x00007ffc)\n", 0
                elif self.cpus_refuse is not None and int(argv[-1]) == self.cpus_refuse:
                    self.cpus_online = self.cpus_refuse  # the writes it got through before one failed
                    out, code = b"", 1
                else:
                    self.cpus_online = int(argv[-1])
                    n = self.cpus_online
                    out, code = (b"0\n" if n == 1 else f"0-{n - 1}\n".encode()), 0
            else:
                out, code = b"", 0
            return {"id": rid, "type": "exit", "ok": True, "exit_code": code, "duration_us": 100,
                    "stdout_b64": base64.b64encode(out).decode(), "stderr_b64": ""}
        if op == "write_file":
            self.files[req["path"]] = base64.b64decode(req["data_b64"])
            return {"id": rid, "type": "written", "ok": True, "bytes": len(self.files[req["path"]])}
        if op == "write_file_part":
            if getattr(self, "old_parts", False):
                # a guest agent of protocol 1: serde refuses the op before any handler runs, with id 0 (guest/src/
                # main.rs serve_conn), and nothing is written
                return {"id": 0, "type": "error", "ok": False,
                        "error": "bad request: unknown variant `write_file_part`, expected one of `ping`, `claim`"}
            path, off = req["path"], int(req["offset"])
            if path not in self.files:
                return {"id": rid, "type": "error", "ok": False, "error": "No such file or directory (os error 2)"}
            cur, data = self.files[path], base64.b64decode(req["data_b64"])
            if off > len(cur):
                return {"id": rid, "type": "error", "ok": False, "past_end": True, "size": len(cur),
                        "error": f"offset {off} is past the end of {path} ({len(cur)} bytes)"}
            self.files[path] = cur[:off] + data + cur[off + len(data):]
            return {"id": rid, "type": "written", "ok": True, "bytes": len(data), "offset": off,
                    "size": len(self.files[path])}
        if op == "read_file":
            if req["path"] not in self.files:
                return {"id": rid, "type": "error", "ok": False, "error": "No such file or directory (os error 2)"}
            data = self.files[req["path"]]
            limit = req.get("max_bytes") or (8 << 20)
            if getattr(self, "old_reads", False):        # a guest agent from before ranged reads ignores offset
                return {"id": rid, "type": "file", "ok": True, "data_b64": base64.b64encode(data[:limit]).decode()}
            off = req.get("offset") or 0
            part = data[off:off + limit]
            size = 0 if req["path"].startswith("/proc/") else len(data)   # /proc files stat as 0 bytes
            return {"id": rid, "type": "file", "ok": True, "data_b64": base64.b64encode(part).decode(),
                    "bytes": len(part), "offset": off, "more": off + limit < len(data), "size": size}
        if op == "grow_scratch" and getattr(self, "can_grow", True):
            return {"id": rid, "type": "grown", "ok": True, "old_bytes": 4 << 30, "new_bytes": req.get("min_bytes")}
        return {"id": rid, "type": "error", "ok": False, "error": f"unknown op {op}"}

    def close(self):
        """The VM ends: its listener and every connection close, so host-side readers see the end (the event stream's
        reader waited on this fake for good, keeping its owner process's objects)."""
        self._stop = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)     # wakes the accept() its thread waits in (a close alone does not)
        except OSError:
            pass
        self.sock.close()
        for c in list(self.conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()


class FakeEngine(base.Engine):
    name = "fake"
    resizable = True
    suspends = True                # its destroy keeps the sandbox directory, so it stops as it destroys
    net_rate_limits = True         # bandwidth caps (docs/net-rate.md), held per VM as Firecracker's limiters are

    def stop(self, h):
        self.destroy(h)

    def __init__(self):
        self.guests: dict[str, FakeGuest] = {}
        self.scratch: dict[str, int] = {}          # sandbox id -> scratch disk bytes
        self.resized: list[tuple[str, int]] = []
        # elastic sandboxes: the resizes asked for (sandbox id, vcpus, memory_mb), the memory a guest stops at (a
        # shrink it cannot finish or a growth it cannot plug), and an error to raise instead
        self.resizes: list[tuple[str, int, int]] = []
        self.memory_reach: Optional[int] = None
        self.resize_error: Optional[Exception] = None       # raised before anything changed
        self.resize_partial: Optional[dict] = None          # the size it left, then an error (a real VMM's failure)
        # user snapshots (decision D14): those taken (sandbox id, snapshot id, resumed after), restores (sandbox id,
        # snapshot id), and an error to raise instead of taking one
        self.snapshots: list[tuple[str, str, bool]] = []
        self.restores: list[tuple[str, str]] = []
        self.snapshot_error: Optional[Exception] = None
        # bandwidth caps as applied (sandbox id, Mbit/s or None, "restore" or "set", whether the guest was paused
        # then), and an error to raise instead of applying one
        self.net_rates: list[tuple[str, Optional[int], str, bool]] = []
        self.net_rate_error: Optional[Exception] = None

    def set_net_rate(self, h, mbit):
        if self.net_rate_error is not None:
            raise self.net_rate_error
        self.net_rates.append((h.sandbox_id, mbit, "set", bool(self.guests[h.sandbox_id].paused)))
        h.meta["net_rate_mbit"] = mbit

    def capabilities(self):
        return base.Capabilities(snapshot_restore=True, pause=True, fork=True, volumes=self.volume_slots,
                                 resize=True)

    def resize(self, h, vcpus, memory_mb, timeout=30.0):
        if not h.meta.get("elastic"):
            raise base.Unsupported("not elastic")
        self.resizes.append((h.sandbox_id, vcpus, memory_mb))
        if self.resize_error is not None:
            raise self.resize_error
        if self.resize_partial is not None:
            h.meta["size"] = dict(self.resize_partial)
            raise base.EngineError("the VMM stopped answering half way")
        reached = memory_mb if self.memory_reach is None else self.memory_reach
        h.meta["size"] = {"vcpus": vcpus, "memory_mb": reached}
        return {"vcpus": vcpus, "memory_mb": reached}

    volume_slots = 2
    attached: dict = {}             # (sandbox id, slot) -> device path, as Firecracker's slots would hold them

    def attach_volume(self, h, slot, device_path):
        if slot >= self.volume_slots:
            raise base.EngineError(f"no slot {slot}")
        self.attached[(h.sandbox_id, slot)] = device_path
        return "vd" + chr(ord("c") + slot)

    def detach_volume(self, h, slot):
        self.attached.pop((h.sandbox_id, slot), None)

    def volume_slot_count(self, h):
        return self.volume_slots

    def disk_bytes(self, handle, name):
        return self.scratch.setdefault(handle.sandbox_id, 4 << 30)

    def resize_disk(self, handle, name, size_bytes):
        self.resized.append((handle.sandbox_id, size_bytes))
        self.scratch[handle.sandbox_id] = size_bytes

    def host_fingerprint(self):
        return "fake-1"

    def build_snapshot(self, template, directory, warmup=None):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "vmstate").write_text("x")
        snap = {"id": f"{template.name}@fake-1", "engine": "fake", "files": {"vmstate": "vmstate"},
                "host_fingerprint": "fake-1", "vcpus": template.vcpus, "memory_mb": template.memory_mb,
                "network": template.network, "meta": {"elastic": template.extra.get("elastic")}}
        (directory / "snapshot.json").write_text(json.dumps(snap))
        return base.load_snapshot(directory)

    def restore(self, snapshot, spec, resume=True):
        spec.workdir.mkdir(parents=True, exist_ok=True)
        g = FakeGuest(str(spec.workdir / "v.sock"))
        g.paused = not resume
        # a user snapshot (decision D14) carries its guest's files, as a real one carries its disk and memory
        saved = snapshot.directory / "guest-files.json"
        if snapshot.meta.get("kind") == "user" and saved.exists():
            g.files = {k: base64.b64decode(v) for k, v in json.loads(saved.read_text()).items()}
            # and its memory: an sshd the parent ran runs in the child (docs/ssh.md)
            mem = snapshot.directory / "guest-memory.json"
            if mem.exists():
                g.sshd_running = bool(json.loads(mem.read_text()).get("sshd_running"))
        if spec.net_rate_mbit is not None or snapshot.meta.get("net_rate_mbit") is not None:
            # as Firecracker's restore: set (or removed) on the loaded VM before it runs, or the restore fails
            if self.net_rate_error is not None:
                g.close()
                raise self.net_rate_error
            self.net_rates.append((spec.sandbox_id, spec.net_rate_mbit, "restore", True))
        self.restores.append((spec.sandbox_id, snapshot.id))
        self.guests[spec.sandbox_id] = g
        return base.VMHandle(engine="fake", sandbox_id=spec.sandbox_id, workdir=spec.workdir,
                             guest_socket=spec.workdir / "v.sock", state="running" if resume else "paused",
                             meta={"elastic": snapshot.meta.get("elastic"), "net_rate_mbit": spec.net_rate_mbit,
                                   "size": {"vcpus": snapshot.vcpus, "memory_mb": snapshot.memory_mb}})

    def snapshot(self, h, directory, snapshot_id=None, base_snapshot=None, resume=True):
        if self.snapshot_error is not None:
            raise self.snapshot_error
        directory.mkdir(parents=True, exist_ok=True)
        g = self.guests[h.sandbox_id]
        (directory / "vmstate").write_text("x")
        (directory / "guest-files.json").write_text(json.dumps(
            {k: base64.b64encode(v).decode() for k, v in g.files.items()}))
        (directory / "guest-memory.json").write_text(json.dumps({"sshd_running": getattr(g, "sshd_running", False)}))
        size = h.meta.get("size") or {}
        snap = {"id": snapshot_id or f"snap-{h.sandbox_id}", "engine": "fake", "files": {"vmstate": "vmstate"},
                "host_fingerprint": "fake-1", "vcpus": size.get("vcpus") or 1, "memory_mb": size.get("memory_mb") or 512,
                "network": bool(base_snapshot.network) if base_snapshot else False,
                "meta": {"parent": h.sandbox_id, "kind": "user", "elastic": h.meta.get("elastic"),
                         "net_rate_mbit": h.meta.get("net_rate_mbit")}}
        (directory / "snapshot.json").write_text(json.dumps(snap))
        self.snapshots.append((h.sandbox_id, snap["id"], resume))
        if not resume:
            g.paused = True
            h.state = "paused"
        return base.load_snapshot(directory)

    def pause(self, h):
        self.guests[h.sandbox_id].paused = True
        h.state = "paused"

    def resume(self, h):
        self.guests[h.sandbox_id].paused = False
        h.state = "running"

    def destroy(self, h):
        g = self.guests.pop(h.sandbox_id, None)
        if g:
            g.close()
        h.state = "stopped"


class DirectAgentAPI:
    """AgentAPI with direct calls into AgentManager objects instead of oslo.messaging."""

    def __init__(self, agents):
        self.agents = agents   # host -> AgentManager

    def __getattr__(self, name):
        def call(ctx, host, *args, **kw):
            kw.pop("timeout", None)          # an RPC option, not an argument of the manager method
            return getattr(self.agents[host], name)(ctx, *args, **kw)
        return call

    def delete_snapshot_async(self, ctx, host, snapshot_id):
        # a cast to the agent's delete_snapshot (agent/rpcapi.py): what it answers goes nowhere
        self.agents[host].delete_snapshot(ctx, snapshot_id)


class DirectConductorAPI:
    def __init__(self, manager):
        self.m = manager
        # record_usage casts sent from another thread than the test's (the agent's usage run and sender thread):
        # held as a broker holds a cast, until the test's thread sends one or deliver() runs them. Run there, their
        # database writes raced the report's on SQLite ("database is locked")
        self.usage_in_flight: list = []
        self._usage_lock = threading.Lock()

    def create_sandbox(self, ctx, request, timeout=None):
        return self.m.create_sandbox(ctx, request)

    def post_claim(self, ctx, sandbox_id):
        self.m.post_claim(ctx, sandbox_id)

    def grow_disk_allocation(self, ctx, sandbox_id, disk_gb):
        return self.m.grow_disk_allocation(ctx, sandbox_id, disk_gb)

    def resize_allocation(self, ctx, sandbox_id, vcpus, memory_mb):
        return self.m.resize_allocation(ctx, sandbox_id, vcpus, memory_mb)

    def suspend_allocation(self, ctx, sandbox_id, taken_at=None):
        return self.m.suspend_allocation(ctx, sandbox_id, taken_at=taken_at)

    def resume_allocation(self, ctx, sandbox_id):
        return self.m.resume_allocation(ctx, sandbox_id)

    def idle_suspend(self, ctx, request):
        self.m.idle_suspend(ctx, request)

    def traffic_wake(self, ctx, request):
        self.m.traffic_wake(ctx, request)

    def sandbox_ended(self, ctx, request):
        self.m.sandbox_ended(ctx, request)

    def kick_warm_plan(self, ctx):
        self.m.kick_warm_plan(ctx)

    def move_sandbox(self, ctx, sandbox_id, host=None):
        return self.m.move_sandbox(ctx, sandbox_id, host=host)

    def delete_sandbox(self, ctx, sandbox_id):
        return self.m.delete_sandbox(ctx, sandbox_id)

    def report_host(self, ctx, host):
        self.m.report_host(ctx, host)

    def record_usage(self, ctx, usage):
        with self._usage_lock:
            self.usage_in_flight.append((ctx, usage))
        if threading.current_thread() is threading.main_thread():
            self.deliver()

    def deliver(self) -> int:
        """Run the record_usage casts held so far, in the order sent. Returns how many."""
        with self._usage_lock:
            held, self.usage_in_flight = self.usage_in_flight, []
        for ctx, usage in held:
            self.m.record_usage(ctx, usage)
        return len(held)

    def build_template(self, ctx, build_id, auth=None):
        return self.m.build_template(ctx, build_id, auth=auth)

    def warm_ready(self, ctx, sandbox_id, result):
        self.m.warm_ready(ctx, sandbox_id, result)

    def warm_failed(self, ctx, sandbox_id, error):
        self.m.warm_failed(ctx, sandbox_id, error)

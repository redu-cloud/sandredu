#!/usr/bin/env python3
"""Live check of a built template on this host (no root, no network, Firecracker under KVM), before it goes to Glance:

1. its rootfs.ext4 against template.json's rootfs_sha256;
2. Firecracker boots it at the template's size and runs its warm-up (the engine's build_snapshot), a clone is restored
   and claimed (the owner process, as on a host);
3. commands: the OS, the guest agent, sshd's version, and the template's own checks (Docker, the desktop, the agents);
4. a PTY session through Shim.stream_serve with real frames;
5. SSH (docs/ssh.md): a key set through the owner process (Shim.set_ssh_keys, which starts the image's sshd with
   sandredu's configuration and host keys), then the system `ssh` client logs in through the guest's `connect`
   operation (a local TCP listener relays each connection into a stream, as the agent does after its upgrade), with the
   host key pinned from the owner process's answer;
6. a session kept open while the key is removed from authorized_keys behind sshd's back (sshd ends nothing), then
   sandredu's revoke of all keys (the DELETE route: the guest's script ends the sessions and stops sshd);
Prints one JSON line per step; exits 1 when a check fails.

Usage:
  tools/check_live_template.py <worktree> <main checkout with .cache> <empty work directory> <template directory>"""

import hashlib
import json
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

REPO = pathlib.Path(sys.argv[1])
MAIN = pathlib.Path(sys.argv[2])
WORK = pathlib.Path(sys.argv[3])
TPL = pathlib.Path(sys.argv[4])
sys.path.insert(0, str(REPO))

from sandredu.common import streams  # noqa: E402
from sandredu.engines import base  # noqa: E402
from sandredu.engines.firecracker import FirecrackerEngine  # noqa: E402
from sandredu.shim.core import Shim  # noqa: E402

KERNEL = MAIN / ".cache/downloads/fc-ci-20261105-6ea6634994fa-0/vmlinux-6.18.56"
FC = MAIN / ".cache/bin/firecracker"
FAILED: list = []

# a template's own checks, by name: (label, argv, what its output must hold)
CHECKS = {
    "docker": [("docker", ["/bin/sh", "-c", "docker version --format '{{.Server.Version}}' && "
                                            "docker run --rm local/busybox:latest echo busybox-ok"], "busybox-ok")],
    "desktop-browser": [("desktop", ["/bin/sh", "-c", "pgrep -a Xtigervnc || pgrep -a Xvnc; pgrep -af websockify; "
                                                      "curl -fsS -o /dev/null -w 'novnc %{http_code}\\n' "
                                                      "http://127.0.0.1:6080/vnc.html; firefox --version"],
                         "novnc 200")],
    "agents": [("agents", ["/bin/sh", "-lc", "claude --version; codex --version; opencode --version"], "Claude Code")],
}


def say(step, ok=True, **kw):
    if not ok:
        FAILED.append(step)
    print(json.dumps({"step": step, "ok": ok, **kw}), flush=True)


meta = json.loads((TPL / "template.json").read_text())
name = meta.get("name", TPL.name)
rootfs = TPL / "rootfs.ext4"
h = hashlib.sha256()
with open(rootfs, "rb") as f:
    for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
want = meta.get("rootfs_sha256")
say("rootfs", ok=want is None or h.hexdigest() == want, sha256=h.hexdigest(), template_json=want,
    bytes=rootfs.stat().st_size)

WORK.mkdir(parents=True, exist_ok=True)
scratch = WORK / "scratch.ext4"
subprocess.run(["truncate", "-s", "2G", str(scratch)], check=True)
subprocess.run(["mkfs.ext4", "-q", "-F", "-L", "sandredu-scratch", str(scratch)], check=True)
# the template's size, or MEMORY_MB (production's [seam] min_memory_mb raises a smaller one: 1024)
import os  # noqa: E402
vcpus = int(meta.get("vcpus") or 1)
memory_mb = max(int(meta.get("memory_mb") or 512), int(os.environ.get("MEMORY_MB") or 0))
warmup = [list(w) for w in (meta.get("warmup") or [])]
boot = meta.get("boot_args") or "console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 " \
                                 "init=/sbin/sandredu-guest quiet"

eng = FirecrackerEngine(firecracker_bin=str(FC))
tpl = base.TemplateArtifacts(name=f"live-{name}", kernel=KERNEL, rootfs=rootfs, scratch=scratch, boot_args=boot,
                             vcpus=vcpus, memory_mb=memory_mb, network=False)
warm_out = []


def run_warmup(g):
    for argv in warmup:
        r = g.exec(argv, timeout_ms=240000)
        warm_out.append({"argv": argv, "exit_code": r.get("exit_code"),
                         "tail": (r.get("stdout") or b"").decode(errors="replace")[-300:]})
        if r.get("exit_code") != 0:
            raise RuntimeError(f"warm-up {argv} exited {r.get('exit_code')}")
    if not warmup:
        g.exec(["true"], timeout_ms=30000)


snapdir = WORK / "snap"
t0 = time.monotonic()
try:
    snap_ok = True
    eng.build_snapshot(tpl, snapdir, warmup=run_warmup)
except Exception as e:  # noqa: BLE001
    snap_ok = False
    say("snapshot", ok=False, error=f"{type(e).__name__}: {e}", warmup=warm_out)
    sys.exit(1)
say("snapshot", seconds=round(time.monotonic() - t0, 2), vcpus=vcpus, memory_mb=memory_mb, warmup=warm_out)

wd = pathlib.Path(tempfile.mkdtemp(prefix="sr-tpl-"))     # a vsock socket path must stay under 108 bytes
sid = str(uuid.uuid4())
shim = Shim(sid, wd / sid, eng.load_snapshot(snapdir), eng)
listener = None
try:
    t0 = time.monotonic()
    shim.start(warm=True)
    shim.claim({"project_id": "p", "user_id": "u"}, env={"FROM_CLAIM": "1"})
    say("restore-claim", ms=round((time.monotonic() - t0) * 1000, 1))
    r = shim.exec(["/bin/sh", "-c", ". /etc/os-release; echo $PRETTY_NAME; cat /proc/1/comm; "
                   "sha256sum /sbin/sandredu-guest | cut -c1-64; /usr/sbin/sshd -V 2>&1 | head -1; "
                   "ls /etc/ssh/ssh_host_* 2>/dev/null | wc -l"])
    lines = r["stdout"].decode(errors="replace").strip().splitlines()
    say("exec", ok=r["exit_code"] == 0 and len(lines) >= 5 and lines[1] == "sandredu-guest" and lines[-1] == "0",
        stdout=lines)
    for label, argv, must in CHECKS.get(name, []):
        r = shim.exec(argv, timeout_ms=120000)
        out = (r["stdout"] + r["stderr"]).decode(errors="replace").strip()
        say(label, ok=r["exit_code"] == 0 and must in out, exit_code=r["exit_code"], output=out.splitlines()[-8:])

    # PTY
    agent_end, shim_end = socket.socketpair()
    replies = []
    serve = threading.Thread(target=lambda: replies.append(shim.stream_serve(
        shim_end, {"kind": "terminal", "session_id": "live-pty", "cols": 90, "rows": 30, "idle_timeout_s": 60},
        lambda res: None)), daemon=True)
    serve.start()
    reader = streams.FrameReader()
    text = ""

    def until(want, limit=15.0):
        global text
        agent_end.settimeout(limit)
        t = time.monotonic()
        while want not in text and time.monotonic() - t < limit:
            for kind, data in reader.feed(agent_end.recv(65536)):
                if kind == streams.DATA:
                    text += data.decode(errors="replace")
                elif kind == streams.EXIT:
                    return json.loads(data)
        return None

    t0 = time.monotonic()
    agent_end.sendall(streams.data_frames(b"tty; echo answer-$((6*7))\n"))
    until("answer-42")
    first_ms = round((time.monotonic() - t0) * 1000, 1)
    agent_end.sendall(streams.data_frames(b"exit 3\n"))
    ex = until("\x00never")
    serve.join(10)
    say("pty", ok="answer-42" in text and "/dev/pts/" in text and (ex or {}).get("exit_code") == 3,
        first_output_ms=first_ms, exit=ex)
    agent_end.close()

    # SSH: a key, the image's sshd under sandredu's configuration, a login through the guest's connect operation
    key = WORK / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "live-check", "-f", str(key)], check=True)
    view = shim.set_ssh_keys([(WORK / "id_ed25519.pub").read_text().strip()])
    host_keys = [k["key"] for k in view.get("host_keys") or []]
    say("ssh-keys", ok=view.get("server") == "running" and len(host_keys) == 2, server=view.get("server"),
        host_keys=[k["fingerprint"] for k in view.get("host_keys") or []])
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]

    def relay_loop():
        n = 0
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            n += 1
            threading.Thread(target=serve_one, args=(conn, n), daemon=True).start()

    def serve_one(conn, n):
        """One SSH connection: the owner process's end of a stream speaks sandredu's frames (streams.DATA), as the
        agent's connection does, so this unframes towards the client and frames towards the owner process, as the
        websocket proxy does with binary messages."""
        owner_end, ours = socket.socketpair()

        def to_owner():
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    ours.sendall(streams.data_frames(chunk))
            except OSError:
                pass
            finally:
                try:
                    ours.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        def to_client():
            reader = streams.FrameReader()
            try:
                while True:
                    chunk = ours.recv(65536)
                    if not chunk:
                        break
                    for kind, data in reader.feed(chunk):
                        if kind == streams.DATA:
                            conn.sendall(data)
            except OSError:
                pass
            finally:
                # shutdown first: a close while the other thread is blocked reading this socket sends nothing
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()

        threading.Thread(target=to_owner, daemon=True).start()
        threading.Thread(target=to_client, daemon=True).start()
        try:
            shim.stream_serve(owner_end, {"kind": "ssh", "session_id": f"live-ssh-{n}", "idle_timeout_s": 120},
                              lambda res: None)
        except Exception as e:  # noqa: BLE001 - refused once sshd is stopped: the client sees its connection close
            print(json.dumps({"relay_error": f"{type(e).__name__}: {e}"}), file=sys.stderr, flush=True)
        finally:
            for s_ in (owner_end, ours):
                try:
                    s_.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s_.close()

    threading.Thread(target=relay_loop, daemon=True).start()
    kh = WORK / "known_hosts"
    kh.write_text("".join(f"[127.0.0.1]:{port} {k}\n" for k in host_keys))
    ssh = ["ssh", "-F", "/dev/null", "-i", str(key), "-p", str(port), "-o", f"UserKnownHostsFile={kh}",
           "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
           "-o", "ConnectTimeout=20", "-o", "LogLevel=VERBOSE", "root@127.0.0.1"]
    t0 = time.monotonic()
    p = subprocess.run(ssh + ["echo ssh-ok; id -un"], capture_output=True, text=True, timeout=60)
    say("ssh-login", ok=p.returncode == 0 and p.stdout.split() == ["ssh-ok", "root"], exit=p.returncode,
        seconds=round(time.monotonic() - t0, 2), stdout=p.stdout.split(), stderr=p.stderr.strip()[-300:])

    # a session kept open; the key removed behind sshd's back; then sandredu's revoke of all keys
    live = subprocess.Popen(ssh + ["echo started; exec sleep 300"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    started = live.stdout.readline().strip()
    shim.exec(["/bin/sh", "-c", ": > /etc/sandredu/ssh/authorized_keys"])
    time.sleep(3)
    behind = live.poll() is None
    sleeping = shim.exec(["/bin/sh", "-c", "pgrep -fc '^sleep 300$' || true"])["stdout"].decode().strip()
    say("ssh-key-removed-behind-sshd", ok=started == "started" and behind and sleeping not in ("", "0"),
        session_still_open=behind, sleep_processes=sleeping)
    t0 = time.monotonic()
    view = shim.set_ssh_keys([])
    try:
        live.wait(15)
    except subprocess.TimeoutExpired:
        live.kill()
    ended_s = round(time.monotonic() - t0, 2)
    left = shim.exec(["/bin/sh", "-c", "pgrep -fc '^sleep 300$' || true"])["stdout"].decode().strip()
    tree = shim.exec(["/bin/sh", "-c", "ps -eo pid,ppid,sid,comm,args | grep -E 'sshd|sleep 300' | grep -v grep "
                      "|| true"])["stdout"].decode(errors="replace").strip().splitlines()
    again = subprocess.run(ssh + ["true"], capture_output=True, text=True, timeout=60)
    say("ssh-revoked", ok=live.returncode is not None and left in ("", "0") and again.returncode != 0
        and view.get("server") == "stopped", client_ended_after_s=ended_s, client_exit=live.returncode,
        sleep_processes_left=left, new_login_exit=again.returncode, server=view.get("server"), processes=tree)
    say("events", kinds=sorted({e["kind"] for e in shim.events() if e["kind"].startswith(("terminal.", "ssh."))}))
finally:
    if listener is not None:
        listener.close()
    shim.destroy()
    shutil.rmtree(wd, ignore_errors=True)
    shutil.rmtree(snapdir, ignore_errors=True)
    scratch.unlink(missing_ok=True)
    say("destroyed", left=wd.exists() or snapdir.exists())
sys.exit(1 if FAILED else 0)

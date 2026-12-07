#!/usr/bin/env python3
"""Live check on this host (no root, no network, Firecracker under KVM, 512 MiB), of docs/oci-templates.md and
docs/terminal.md:
1. an OCI archive whose one layer is the cached Ubuntu 24.04.5 base tarball (sha256 checked against Ubuntu's SHA256SUMS);
2. sandredu-manage's build-oci (the service's builder) makes rootfs.ext4 with the new guest agent;
3. Firecracker boots it and snapshots it (the engine's build_snapshot), a clone is restored and claimed;
4. a command reads /etc/os-release and the image env; a PTY session runs through Shim.stream_serve with real frames;
5. a connect stream to 127.0.0.1:22 (nothing listens there: refused cleanly).
Prints one JSON line per step with timings.

Usage: tools/check_live_oci_terminal.py <worktree> <main checkout with .cache> <empty work directory>"""

import hashlib
import io
import json
import os
import pathlib
import socket
import subprocess
import sys
import tarfile
import threading
import time
import uuid

REPO = pathlib.Path(sys.argv[1])
MAIN = pathlib.Path(sys.argv[2])
WORK = pathlib.Path(sys.argv[3])
sys.path.insert(0, str(REPO))

from sandredu.common import streams  # noqa: E402
from sandredu.engines import base  # noqa: E402
from sandredu.engines.firecracker import FirecrackerEngine  # noqa: E402
from sandredu.shim.core import Shim  # noqa: E402

BASE = MAIN / ".cache/downloads/ubuntu-base-noble/ubuntu-base-24.04.5-base-amd64.tar.gz"
KERNEL = MAIN / ".cache/downloads/fc-ci-20261105-6ea6634994fa-0/vmlinux-6.18.56"
FC = MAIN / ".cache/bin/firecracker"
GUEST = REPO / "guest/target/x86_64-unknown-linux-musl/release/sandredu-guest"
BOOT = "console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet"


def say(step, **kw):
    print(json.dumps({"step": step, **kw}), flush=True)


def digest(b):
    return "sha256:" + hashlib.sha256(b).hexdigest()


# 1. the OCI archive
layer = BASE.read_bytes()
config = json.dumps({"architecture": "amd64", "os": "linux", "config": {
    "Env": ["PATH=/opt/live/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LIVE_CHECK=yes"]},
    "rootfs": {"type": "layers", "diff_ids": []}}).encode()
manifest = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                       "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": digest(config),
                                  "size": len(config)},
                       "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": digest(layer),
                                   "size": len(layer)}]}).encode()
index = json.dumps({"schemaVersion": 2, "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json",
                                                       "digest": digest(manifest), "size": len(manifest)}]}).encode()
WORK.mkdir(parents=True, exist_ok=True)
arch = WORK / "ubuntu-base.oci.tar"
with tarfile.open(arch, "w") as tf:
    for name, data in [("oci-layout", b'{"imageLayoutVersion": "1.0.0"}'), ("index.json", index)] + [
            (f"blobs/sha256/{digest(b).split(':')[1]}", b) for b in (layer, config, manifest)]:
        ti = tarfile.TarInfo(name)
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
say("oci-archive", bytes=arch.stat().st_size, layer=digest(layer))

# 2. the builder (the same code as the service's builds), through the operator command
out = WORK / "tpl"
t0 = time.monotonic()
p = subprocess.run([sys.executable, "-m", "sandredu.cmd.manage", "template", "build-oci", f"oci-archive:{arch}",
                    "--out", str(out), "--guest-agent", str(GUEST)], cwd=WORK, capture_output=True, text=True,
                   env={**os.environ, "PYTHONPATH": str(REPO)})
build_s = round(time.monotonic() - t0, 2)
if p.returncode != 0:
    say("build-oci", ok=False, stderr=p.stderr[-2000:])
    sys.exit(1)
info = json.loads((out / "build.json").read_text())
say("build-oci", ok=True, seconds=build_s, rootfs_bytes=info["rootfs_bytes"], files=info["files"],
    unpacked=info["unpacked_bytes"], skipped=info["skipped"], env=info["image_env"])
scratch = out / "scratch.ext4"
subprocess.run(["truncate", "-s", "1G", str(scratch)], check=True)
subprocess.run(["mkfs.ext4", "-q", "-F", "-L", "sandredu-scratch", str(scratch)], check=True)

# 3. Firecracker: the template's snapshot, then a clone
eng = FirecrackerEngine(firecracker_bin=str(FC))
tpl = base.TemplateArtifacts(name="live-oci", kernel=KERNEL, rootfs=out / "rootfs.ext4", scratch=scratch,
                             boot_args=BOOT, vcpus=1, memory_mb=512, network=False)
snapdir = WORK / "snap"
t0 = time.monotonic()
snap = eng.build_snapshot(tpl, snapdir, warmup=lambda g: g.exec(["true"], timeout_ms=30000))
say("snapshot", seconds=round(time.monotonic() - t0, 2))
import tempfile
wd = pathlib.Path(tempfile.mkdtemp(prefix="sr-live-"))   # a vsock socket path must stay under 108 bytes
sid = str(uuid.uuid4())
shim = Shim(sid, wd / sid, eng.load_snapshot(snapdir), eng)
try:
    t0 = time.monotonic()
    shim.start(warm=True)
    shim.claim({"project_id": "p", "user_id": "u"}, env={"FROM_CLAIM": "1"})
    say("restore-claim", ms=round((time.monotonic() - t0) * 1000, 1))
    r = shim.exec(["/bin/sh", "-c", ". /etc/os-release; echo $PRETTY_NAME; echo PATH=$PATH; echo LIVE=$LIVE_CHECK "
                   "CLAIM=$FROM_CLAIM; cat /proc/1/comm; ls -l /sbin/sandredu-guest; stat -c '%U %a' /usr/bin/passwd"])
    say("exec", exit_code=r["exit_code"], stdout=r["stdout"].decode(errors="replace").strip().splitlines())

    # 4. a PTY session through the owner process (the agent's end is this socket pair)
    agent_end, shim_end = socket.socketpair()
    replies = []
    serve = threading.Thread(target=lambda: replies.append(shim.stream_serve(
        shim_end, {"kind": "terminal", "session_id": "live-1", "cols": 90, "rows": 30, "idle_timeout_s": 60},
        lambda res: agent_end.sendall(b"")) or True), daemon=True)
    t0 = time.monotonic()
    serve.start()
    reader = streams.FrameReader()
    out_text = ""

    def until(want, limit=10.0):
        global out_text
        agent_end.settimeout(limit)
        t = time.monotonic()
        while want not in out_text and time.monotonic() - t < limit:
            for kind, data in reader.feed(agent_end.recv(65536)):
                if kind == streams.DATA:
                    out_text += data.decode(errors="replace")
                elif kind == streams.EXIT:
                    return json.loads(data)
        return None

    agent_end.sendall(streams.data_frames(b"tty; echo answer-$((6*7)); echo $TERM\n"))
    until("answer-42")
    first_ms = round((time.monotonic() - t0) * 1000, 1)
    agent_end.sendall(streams.resize(120, 40))
    agent_end.sendall(streams.data_frames(b"stty size\n"))
    until("40 120")
    agent_end.sendall(streams.data_frames(b"exit 5\n"))
    ex = until("\x00never", limit=10)
    serve.join(10)
    say("pty", first_output_ms=first_ms, tty="/dev/pts/" in out_text, answer="answer-42" in out_text,
        term="xterm-256color" in out_text, resized="40 120" in out_text, exit=ex, result=replies[-1] if replies else None)
    agent_end.close()

    # 5. connect to 127.0.0.1:22, where nothing listens in this image
    agent_end, shim_end = socket.socketpair()
    err = []
    try:
        shim.stream_serve(shim_end, {"kind": "ssh", "session_id": "live-2", "idle_timeout_s": 60}, lambda res: None)
    except Exception as e:  # noqa: BLE001
        err.append(f"{type(e).__name__}: {e}")
    say("connect-22", refused=err)
    ev = [e["kind"] for e in shim.events()]
    say("events", kinds=[k for k in ev if k.startswith(("terminal.", "ssh."))])
finally:
    shim.destroy()
    import shutil
    shutil.rmtree(wd, ignore_errors=True)
    say("destroyed", left=wd.exists())

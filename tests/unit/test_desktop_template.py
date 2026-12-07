"""The desktop-browser template recipe (templates/desktop-browser): what can be checked without podman or a VM.

The recipe's behaviour (the desktop starting the way a warm-up runs it, logins through noVNC, the host name change of
a claim) is checked by its smoke test, which needs podman (templates/desktop-browser/smoke-test.sh, results in its
README). Here: the scripts parse, the security-relevant settings stay as the README describes them, the sizes and the
warm-up agree between the build and the operator steps, and the probe's WebSocket and PNG code works.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import threading
import zlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
T = ROOT / "templates" / "desktop-browser"
BIN = T / "rootfs" / "usr" / "local" / "bin"
HOOK = T / "rootfs" / "etc" / "sandredu" / "boot.d" / "50-desktop"
SCRIPTS = [T / "build.sh", T / "smoke-test.sh", BIN / "desktop-start", BIN / "desktop-stop", BIN / "desktop-password",
           HOOK]


def _read(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_scripts_parse_and_are_executable(script):
    assert script.stat().st_mode & 0o111, f"{script} is not executable"
    subprocess.run(["sh" if _read(script).startswith("#!/bin/sh") else "bash", "-n", str(script)], check=True)


def test_the_desktop_starts_at_every_boot_through_the_guests_boot_hook():
    assert _read(HOOK).splitlines()[-1] == "exec /usr/local/bin/desktop-start"
    assert re.fullmatch(r"[A-Za-z0-9_-]+", HOOK.name)            # a name the guest's init runs (run-parts names)
    main = _read(ROOT / "guest" / "src" / "main.rs")
    assert 'const BOOT_HOOK_DIR: &str = "/etc/sandredu/boot.d";' in main
    build = _read(T / "build.sh")
    assert 'grep -q /etc/sandredu/boot.d "$GUEST_BIN"' in build and "etc/sandredu/boot.d/50-desktop" in build
    assert "/etc/sandredu/boot.d/50-desktop" in _read(T / "Containerfile")


def test_desktop_stop_returns_only_once_every_process_is_gone():
    # a process still exiting keeps port 6080 and the display; desktop-start right after would take it as running
    s = _read(BIN / "desktop-stop")
    kill = s.index('pkill -KILL -u "$uid"')
    after = s[kill:]
    assert re.search(r'for _ in \$\(seq 1 \d+\); do\n    pgrep -u "\$uid" >/dev/null \|\| break', after)
    assert "exit 1" in after[:after.index('echo "desktop-stop: stopped"')]


def test_port_6080_opens_only_once_the_desktop_is_ready():
    # websockify (the one listener on 6080) starts after the X display answers, the VNC server greets and Xfce's
    # window manager has taken the screen; nothing before it listens on that port
    s = _read(BIN / "desktop-start")
    websockify = s.index("    spawn websockify websockify")
    for wait in ('wait_for "the X display" as_user xset q', 'wait_for "the VNC server" vnc_greets',
                 "wait_for \"Xfce's window manager\" wm_ready"):
        assert s.index(wait) < websockify, wait
    assert "xprop -root _NET_SUPPORTING_WM_CHECK" in s[:websockify]
    assert s.count("WEB_PORT") >= 2 and len(re.findall(r'"0\.0\.0\.0:\$WEB_PORT"', s)) == 1


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_scripts_pass_shellcheck_warnings():
    subprocess.run(["shellcheck", "-S", "warning", *map(str, SCRIPTS)], check=True)


def test_vnc_only_on_localhost_password_from_a_file():
    s = _read(BIN / "desktop-start")
    xvnc = s[s.index("spawn xvnc"):s.index("-desktop sandbox")]
    for flag in ("-localhost", "-nolisten tcp", "-SecurityTypes VncAuth", '-PasswordFile "$passwd_file"'):
        assert flag in xvnc, flag
    # websockify is the one listener on all addresses, and it proxies to the local VNC port
    assert '"0.0.0.0:$WEB_PORT" "127.0.0.1:$VNC_PORT"' in s
    assert "WEB_PORT=${DESKTOP_WEB_PORT:-6080}" in s


def test_vnc_blacklist_off_so_strangers_cannot_lock_the_owner_out():
    # every login reaches the VNC server from websockify on 127.0.0.1: a per-address blacklist is shared by the owner
    # and a stranger, so it is off; the random 8-character password is what stops guessing (README, smoke test)
    s = _read(BIN / "desktop-start")
    xvnc = s[s.index("spawn xvnc"):s.index("-desktop sandbox")]
    assert "-UseBlacklist=0" in xvnc
    assert "BlacklistThreshold" not in xvnc and "BlacklistTimeout" not in xvnc


def test_firefox_never_in_the_memory_snapshot():
    # the warm-up (template boot, warm clones) runs with no password; Firefox starts only once one is set, so no
    # Firefox process (with its own random generator state) is in the snapshot every sandbox is restored from
    s = _read(BIN / "desktop-start")
    gate = s.index('\nif [ -s "$passwd_file" ]; then\n')
    end = s.index("\nfi\n", gate)
    spawns = [m.start() for m in re.finditer(r"^\s+spawn firefox ", s, re.M)]
    assert len(spawns) == 1 and gate < spawns[0] < end
    # the warm run is headless with a throwaway profile that is removed, and a running Firefox without a password
    # fails the warm-up
    rest = s[end:]
    assert "--headless" in rest and '--profile "$profile"' in rest and 'rm -rf "$profile"' in rest
    assert "running 'firefox(-bin)?' && fail" in rest
    # desktop-password starts it, detached from its own output (the password is printed at once)
    p = _read(BIN / "desktop-password")
    assert re.search(r"setsid -f /usr/local/bin/desktop-start >>\S+ 2>&1 </dev/null", p)
    assert p.index("setsid -f /usr/local/bin/desktop-start") > p.index('mv -f "$tmp" "$file"')


def test_one_run_at_a_time_and_the_lock_is_not_inherited():
    s = _read(BIN / "desktop-start")
    assert "flock 9" in s
    body = s[s.index("spawn() {"):]
    body = body[:body.index("\n}\n")]
    assert "</dev/null 9>&-" in body


def test_no_password_in_the_template():
    # desktop-start never makes a password; only desktop-password writes the file, from stdin or random bytes
    s = _read(BIN / "desktop-start")
    assert "vncpasswd" not in s
    p = _read(BIN / "desktop-password")
    assert "/dev/urandom" in p and '-gt 8' in p
    for f in (T / "Containerfile", T / "build.sh"):
        assert ".vnc/passwd" not in _read(f), f


def test_children_are_detached_from_the_warmup_pipes():
    # the guest agent's exec answers once the command's stdout and stderr close (guest/src/main.rs, exec)
    s = _read(BIN / "desktop-start")
    assert re.search(r'setsid -f "\$\{AS_USER\[@\]\}" "\$@" >>"\$LOG_DIR/\$name.log" 2>&1 </dev/null', s)
    assert len(re.findall(r"^\s+spawn \w+ ", s, re.M)) == 5
    # nothing runs as root: every spawn goes through AS_USER (setpriv to the desktop user)
    assert 'AS_USER=(setpriv --reuid="$uid"' in s


def test_firefox_comes_from_mozilla_not_the_snap():
    c = _read(T / "Containerfile")
    assert "packages.mozilla.org.asc" in c and "! test -e /usr/bin/snap" in c
    assert "Pin: origin packages.mozilla.org" in _read(T / "apt" / "mozilla.pref")
    assert "Pin-Priority: 1000" in _read(T / "apt" / "mozilla.pref")
    fpr = re.search(r'MOZILLA_FPR="([0-9A-F]{40})"', _read(T / "build.sh")).group(1)
    assert fpr in _read(T / "apt" / "mozilla.sources")
    policies = json.loads(_read(T / "rootfs" / "etc" / "firefox" / "policies" / "policies.json"))["policies"]
    assert policies["DisableAppUpdate"] is True     # the root filesystem is read-only; updates come with a rebuild


def test_base_tarball_is_the_one_build_checks():
    base = re.search(r'UBUNTU_BASE="([^"]+)"', _read(T / "build.sh")).group(1)
    assert re.search(r"^ARG UBUNTU_BASE=" + re.escape(base) + "$", _read(T / "Containerfile"), re.M)


def test_operator_steps_match_the_build():
    build = _read(T / "build.sh")
    readme = _read(T / "README.md")
    assert '"vcpus": 2' in build and '"memory_mb": 2048' in build
    assert '"warmup": [["/usr/local/bin/desktop-start"]]' in build
    step = readme[readme.index("openstack sandbox template create desktop-browser"):]
    step = step[:step.index("```")]
    for part in ("--vcpus 2", "--memory 2048", "--warmup /usr/local/bin/desktop-start", "--public"):
        assert part in step, part
    boot = re.search(r'BOOT_ARGS="([^"]+)"', build).group(1)
    assert "init=/sbin/sandredu-guest" in boot and "root=/dev/vda ro" in boot


def test_no_em_or_en_dashes():
    for p in [*SCRIPTS, T / "README.md", T / "Containerfile", T / "tools" / "rfb_probe.py",
              ROOT / "guest" / "src" / "main.rs",
              *(T / "apt").iterdir(), T / "rootfs" / "usr" / "local" / "share" / "desktop-web" / "index.html"]:
        assert not re.search("[\u2013\u2014]", _read(p)), p


# the probe (tools/rfb_probe.py) -------------------------------------------------------------------------------------

def _probe_module():
    spec = importlib.util.spec_from_file_location("rfb_probe", T / "tools" / "rfb_probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _server_frame(payload: bytes, opcode: int = 2) -> bytes:
    n = len(payload)
    if n < 126:
        head = bytes([0x80 | opcode, n])
    elif n < 65536:
        head = bytes([0x80 | opcode, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x80 | opcode, 127]) + struct.pack(">Q", n)
    return head + payload


def test_probe_websocket_reads_a_stream_across_frames_and_masks_its_writes():
    mod = _probe_module()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    got = {}

    def serve():
        conn, _ = srv.accept()
        req = b""
        while b"\r\n\r\n" not in req:
            req += conn.recv(4096)
        got["request"] = req
        big = bytes(range(256)) * 300                      # 76800 bytes: the 64-bit length form
        # the first frame arrives in the same packet as the handshake's answer
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n"
                     + _server_frame(b"RFB 003")
                     + _server_frame(b"", 9)                 # a ping in between carries nothing
                     + _server_frame(b".008\n")
                     + _server_frame(b"x" * 300)             # the 16-bit length form
                     + _server_frame(big))
        head = conn.recv(2)
        n = head[1] & 0x7F
        mask = conn.recv(4)
        data = conn.recv(n)
        got["masked"] = bool(head[1] & 0x80)
        got["written"] = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        conn.close()

    t = threading.Thread(target=serve)
    t.start()
    ws = mod.WebSocketStream(f"ws://127.0.0.1:{port}/websockify", timeout=5)
    assert ws.read(12) == b"RFB 003.008\n"
    assert ws.read(300) == b"x" * 300
    assert ws.read(76800) == bytes(range(256)) * 300
    ws.write(b"RFB 003.008\n")
    t.join(5)
    ws.close()
    srv.close()
    assert b"Upgrade: websocket" in got["request"] and b"GET /websockify " in got["request"]
    assert got["masked"] and got["written"] == b"RFB 003.008\n"


def test_probe_png_is_well_formed():
    mod = _probe_module()
    out = pathlib.Path(__file__).parent / ".desktop-probe-test.png"
    try:
        mod.write_png(str(out), 2, 1, bytes([255, 0, 0, 0, 0, 255]))
        b = out.read_bytes()
    finally:
        out.unlink(missing_ok=True)
    assert b[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", b[16:24]) == (2, 1)
    idat = b.index(b"IDAT")
    n = struct.unpack(">I", b[idat - 4:idat])[0]
    assert zlib.decompress(b[idat + 4:idat + 4 + n]) == b"\0" + bytes([255, 0, 0, 0, 0, 255])


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_probe_vnc_auth_reverses_each_key_byte():
    # VNC authentication: DES-ECB of the 16-byte challenge, key = the password with each byte's bits reversed.
    # Cross-checked by encrypting with the reversed key directly; the login itself was checked against TigerVNC by
    # the smoke test (README).
    mod = _probe_module()
    challenge = bytes(range(16))
    resp = mod.vnc_auth_response("ab", challenge)
    rev = bytes([0x86, 0x46, 0, 0, 0, 0, 0, 0])            # 'a' = 0x61 -> 0x86, 'b' = 0x62 -> 0x46
    direct = subprocess.run(["openssl", "enc", "-des-ecb", "-nopad", "-K", rev.hex(),
                             "-provider", "legacy", "-provider", "default"],
                            input=challenge, capture_output=True, check=True).stdout
    assert len(resp) == 16 and resp == direct[:16]

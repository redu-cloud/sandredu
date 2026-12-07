#!/usr/bin/env python3
"""Drive a logged-in shell on a serial console, one command at a time, with the standard library only.

Made for the three-machine test: each PC's console is a serial port on this PC,
someone has logged in on it, and every command goes through here so its exit code and output come back.

  run     send one command, wait for its end marker, print its output, exit with its exit code. The command runs
          in a subshell, so `exit` or `set -e` cannot log the console out; --in-shell runs it in the login shell
          (for `cd` or `export` that later commands need). After --timeout seconds Ctrl-C is sent and the exit
          code is 124.
  push    copy a local file to the PC in base64 chunks (`printf ... >> FILE.b64.part`), decode it there, compare
          its sha256 with the local one and only then move it to its name. It never overwrites: the target and
          its `.part` files must not exist (--resume continues a `.b64.part` an interrupted push left).
  prepare make the console easier to drive: a wide terminal (no wrapped input lines), no bracketed paste, TERM=dumb.

Exit codes: the command's own for run; 124 after a timeout; 3 when the console shows a login or password prompt
(nothing is typed then: this tool never types a login name or a password).

The end marker is `__SR_<nonce>_<exit code>__`, printed by `printf` after the command. The echoed command line
contains the format string, not the digits, so it never matches. Nothing here types or reads a password.

Usage: tools/serial_console.py --port /dev/ttyUSB0 [--baud 115200] run [--timeout 60] [--in-shell] -- COMMAND
       tools/serial_console.py --port /dev/ttyUSB0 push LOCAL REMOTE [--chunk 3000] [--resume]
       tools/serial_console.py --port /dev/ttyUSB0 prepare
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import secrets
import select
import sys
import termios
import time
import tty

ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[=>]")
BAUDS = {9600: termios.B9600, 19200: termios.B19200, 38400: termios.B38400, 57600: termios.B57600,
         115200: termios.B115200, 230400: termios.B230400}
MAX_LINE = 4000          # a tty in canonical mode takes at most 4095 characters per line


LOGIN_PROMPT = re.compile(rb"(?i)(login|password)[^\n]{0,40}:\s*$")


def _readable(fd: int, timeout_s: float) -> bool:
    """True when fd has data (or its other end hung up) within timeout_s. poll, not select: select takes no file
    descriptor above 1023, which a long-lived process can reach (measured: the whole test suite)."""
    p = select.poll()
    p.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    return bool(p.poll(max(0.0, timeout_s) * 1000))


class ConsoleTimeout(Exception):
    """The command did not finish in time; Ctrl-C was sent."""


class NotLoggedIn(Exception):
    """The console waits for a login or a password; nothing is sent (this tool never types either)."""


class Console:
    def __init__(self, fd: int):
        self.fd = fd
        self.buf = b""

    @classmethod
    def open(cls, path: str, baud: int = 115200) -> "Console":
        """Open a serial port raw, 8N1, no flow control."""
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(fd)
        attrs = termios.tcgetattr(fd)
        speed = BAUDS[baud]
        attrs[4] = attrs[5] = speed                                      # ispeed, ospeed
        attrs[2] = (attrs[2] & ~(termios.PARENB | termios.CSTOPB | termios.CSIZE | getattr(termios, "CRTSCTS", 0))
                    ) | termios.CS8 | termios.CLOCAL | termios.CREAD
        attrs[0] &= ~(termios.IXON | termios.IXOFF | termios.IXANY)
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        return cls(fd)

    def close(self) -> None:
        os.close(self.fd)

    def write(self, data: bytes) -> None:
        while data:
            n = os.write(self.fd, data)
            data = data[n:]

    def _read_until(self, pattern: re.Pattern, deadline: float) -> re.Match:
        while True:
            m = pattern.search(self.buf)
            if m:
                return m
            left = deadline - time.monotonic()
            if left <= 0:
                raise ConsoleTimeout
            if _readable(self.fd, min(left, 1.0)):
                try:
                    chunk = os.read(self.fd, 65536)
                except OSError:                        # the other end of a pseudo-terminal went away
                    chunk = b""
                if not chunk:
                    raise ConsoleTimeout
                self.buf += chunk

    def drain(self, quiet_s: float = 0.3) -> bytes:
        """Read whatever arrives until the line is quiet for quiet_s seconds (prompts, leftovers)."""
        out = b""
        while True:
            if not _readable(self.fd, quiet_s):
                return out
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                return out
            if not chunk:
                return out
            out += chunk

    def run(self, command: str, timeout: float = 60.0, in_shell: bool = False) -> tuple[int, str]:
        """Send one command; return (exit code, output with the echo, prompts and escape codes taken out)."""
        if "\n" in command or "\r" in command:
            raise ValueError("one line per command")
        nonce = secrets.token_hex(4)
        body = command if in_shell else f"( {command} )"
        line = f"{body} ; printf '\\n__SR_%s_%s__\\n' '{nonce}' \"$?\""
        if len(line) > MAX_LINE:
            raise ValueError(f"command too long for a console line ({len(line)} > {MAX_LINE} characters)")
        left = ANSI.sub(b"", self.buf + self.drain(0.05))[-200:]   # whatever was left: the prompt
        if LOGIN_PROMPT.search(left):
            raise NotLoggedIn("the console shows a login or password prompt: someone has to log in on it first")
        self.buf = b""
        self.write(line.encode() + b"\r")
        pattern = re.compile(rb"__SR_" + nonce.encode() + rb"_(\d+)__")
        try:
            m = self._read_until(pattern, time.monotonic() + timeout)
        except ConsoleTimeout:
            self.write(b"\x03")                         # Ctrl-C, then let the shell print its prompt
            self.drain(0.5)
            self.buf = b""
            raise
        code = int(m.group(1))
        raw = self.buf[:m.start()]
        self.buf = self.buf[m.end():]
        echo_end = raw.find(f"'{nonce}' \"$?\"".encode())   # the end of the echoed command line
        if echo_end >= 0:
            nl = raw.find(b"\n", echo_end)
            raw = raw[nl + 1:] if nl >= 0 else b""
        text = ANSI.sub(b"", raw).replace(b"\r\n", b"\n").replace(b"\r", b"").decode("utf-8", "replace")
        return code, text.rstrip("\n")                  # trailing newlines go, as with $(...) in a shell

    def prepare(self) -> None:
        """A wide terminal, no bracketed paste, TERM=dumb: long input lines echo without readline redraws. First an
        Enter, so a console waiting at a login or password prompt shows it and run() refuses."""
        self.write(b"\r")
        self.buf += self.drain(1.0)
        self.run("stty cols 4096 2>/dev/null; bind 'set enable-bracketed-paste off' 2>/dev/null; export TERM=dumb",
                 timeout=15, in_shell=True)

    def push(self, local: str, remote: str, chunk: int = 3000, resume: bool = False,
             timeout: float = 30.0, progress=None) -> str:
        """Copy `local` to `remote` on the console's machine; return the sha256 both ends agree on."""
        data = open(local, "rb").read()
        want = hashlib.sha256(data).hexdigest()
        b64 = base64.b64encode(data).decode()
        if not 64 <= chunk <= MAX_LINE - 200:
            raise ValueError(f"chunk must be 64 to {MAX_LINE - 200}")
        q, part, b64part = remote_path(remote), remote_path(remote, ".part"), remote_path(remote, ".b64.part")
        code, out = self.run(f"test ! -e {q} && test ! -e {part} && echo free", timeout=timeout)
        if code or out.strip() != "free":
            raise FileExistsError(f"{remote} or {remote}.part exists on the console's machine; not overwriting")
        start = 0
        code, out = self.run(f"test -e {b64part} && wc -c < {b64part} || echo none", timeout=timeout)
        if out.strip() != "none":
            if not resume:
                raise FileExistsError(f"{remote}.b64.part exists (an interrupted push?): use --resume or look at it")
            start = int(out.strip())
            if start > len(b64):
                raise ValueError("the remote .b64.part is longer than this file's base64")
            code, out = self.run(f"sha256sum < {b64part}", timeout=timeout)
            if code or out.split()[:1] != [hashlib.sha256(b64[:start].encode()).hexdigest()]:
                raise ValueError("the remote .b64.part is not the start of this file's base64; look at it")
        else:
            code, out = self.run(f": > {b64part}", timeout=timeout)
            if code:
                raise OSError(f"cannot create {remote}.b64.part: {out}")
        t0 = time.monotonic()
        for off in range(start, len(b64), chunk):
            piece = b64[off:off + chunk]
            code, out = self.run(f"printf '%s' '{piece}' >> {b64part}", timeout=timeout)
            if code:
                raise OSError(f"writing at offset {off} failed ({code}): {out}")
            if progress:
                progress(min(off + chunk, len(b64)), len(b64), time.monotonic() - t0)
        code, out = self.run(f"base64 -d {b64part} > {part} && sha256sum {part}", timeout=max(timeout, 120))
        got = out.split()[0] if out.split() else ""
        if code or got != want:
            raise ValueError(f"sha256 differs: local {want}, remote {got or out!r}; {remote}.part kept to look at")
        code, out = self.run(f"mv {part} {q} && rm -f {b64part}", timeout=timeout)
        if code:
            raise OSError(f"moving {remote}.part into place failed: {out}")
        return want


def shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def remote_path(path: str, suffix: str = "") -> str:
    """A path for the remote shell, quoted; a leading ~/ becomes the remote user's \"$HOME\"/."""
    if path.startswith("~/"):
        return '"$HOME"/' + shell_quote(path[2:] + suffix)
    return shell_quote(path + suffix)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", required=True, help="serial device, for example /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=115200, choices=sorted(BAUDS))
    sub = ap.add_subparsers(dest="action", required=True)
    r = sub.add_parser("run")
    r.add_argument("--timeout", type=float, default=60.0)
    r.add_argument("--in-shell", action="store_true", help="run in the login shell, not a subshell")
    r.add_argument("command", nargs=argparse.REMAINDER)
    p = sub.add_parser("push")
    p.add_argument("local")
    p.add_argument("remote")
    p.add_argument("--chunk", type=int, default=3000)
    p.add_argument("--resume", action="store_true")
    sub.add_parser("prepare")
    args = ap.parse_args(argv)
    con = Console.open(args.port, args.baud)
    try:
        return _act(ap, args, con)
    except NotLoggedIn as e:
        print(e, file=sys.stderr)
        return 3
    finally:
        con.close()


def _act(ap: argparse.ArgumentParser, args: argparse.Namespace, con: Console) -> int:
    if args.action == "prepare":
        con.prepare()
        print("prepared")
        return 0
    if args.action == "push":
        def show(done, total, secs):
            if done == total or done % (args.chunk * 50) < args.chunk:
                print(f"{done}/{total} base64 bytes, {secs:.0f} s", file=sys.stderr)
        digest = con.push(args.local, args.remote, chunk=args.chunk, resume=args.resume, progress=show)
        print(f"pushed {args.local} to {args.remote}, sha256 {digest}")
        return 0
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        ap.error("run needs a command after --")
    try:
        code, out = con.run(" ".join(cmd), timeout=args.timeout, in_shell=args.in_shell)
    except ConsoleTimeout:
        print(f"timed out after {args.timeout:g} s; sent Ctrl-C", file=sys.stderr)
        return 124
    print(out)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

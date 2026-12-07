"""tools/serial_console.py against an interactive bash on a pseudo-terminal, as a logged-in serial console would be
(the three-machine test)."""
import base64
import hashlib
import importlib.util
import os
import pathlib
import pty
import signal

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("serial_console", ROOT / "tools" / "serial_console.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)


@pytest.fixture
def console():
    pid, fd = pty.fork()
    if pid == 0:                                        # the "machine": an interactive login-like shell
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
               "TERM": "dumb", "PS1": "$ "}
        try:
            os.execvpe("bash", ["bash", "--noprofile", "--norc", "-i"], env)
        finally:
            os._exit(127)
    con = sc.Console(fd)
    con.drain(0.5)
    con.prepare()
    yield con
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    os.close(fd)


def test_run_returns_the_output_and_the_exit_code(console):
    assert console.run("echo hello; echo world") == (0, "hello\nworld")
    assert console.run("false")[0] == 1


def test_an_exit_in_the_command_does_not_log_the_console_out(console):
    assert console.run("exit 3")[0] == 3
    assert console.run("echo alive") == (0, "alive")


def test_output_that_looks_like_a_marker_is_kept(console):
    assert console.run("printf '%s\\n' __SR_0000_1__") == (0, "__SR_0000_1__")


def test_a_timeout_sends_ctrl_c_and_the_console_stays_usable(console):
    with pytest.raises(sc.ConsoleTimeout):
        console.run("sleep 30", timeout=1)
    assert console.run("echo after") == (0, "after")


def test_in_shell_keeps_the_login_shell_state(console, tmp_path):
    console.run(f"cd {tmp_path}", in_shell=True)
    assert console.run("pwd") == (0, str(tmp_path))


def test_a_line_too_long_for_a_console_is_refused(console):
    with pytest.raises(ValueError):
        console.run("echo " + "x" * 5000)


def test_push_copies_a_binary_file_and_checks_it(console, tmp_path):
    data = os.urandom(20000)
    src, dst = tmp_path / "src.bin", tmp_path / "dst.bin"
    src.write_bytes(data)
    assert console.push(str(src), str(dst), chunk=2000) == hashlib.sha256(data).hexdigest()
    assert dst.read_bytes() == data
    assert not list(tmp_path.glob("dst.bin*.part"))                                 # no .part files left


def test_push_never_overwrites(console, tmp_path):
    src, dst = tmp_path / "src.bin", tmp_path / "dst.bin"
    src.write_bytes(b"new")
    dst.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        console.push(str(src), str(dst))
    assert dst.read_bytes() == b"old"


def test_push_resumes_an_interrupted_copy_only_when_asked(console, tmp_path):
    data = os.urandom(9000)
    src, dst = tmp_path / "src.bin", tmp_path / "dst.bin"
    src.write_bytes(data)
    (tmp_path / "dst.bin.b64.part").write_text(base64.b64encode(data).decode()[:4000])
    with pytest.raises(FileExistsError):
        console.push(str(src), str(dst), chunk=1000)
    console.push(str(src), str(dst), chunk=1000, resume=True)
    assert dst.read_bytes() == data


def test_push_resume_refuses_a_part_from_another_file(console, tmp_path):
    src, dst = tmp_path / "src.bin", tmp_path / "dst.bin"
    src.write_bytes(os.urandom(3000))
    (tmp_path / "dst.bin.b64.part").write_text(base64.b64encode(os.urandom(600)).decode())
    with pytest.raises(ValueError):
        console.push(str(src), str(dst), chunk=1000, resume=True)
    assert not dst.exists()


def test_a_console_at_a_password_prompt_gets_nothing_typed(tmp_path):
    pid, fd = pty.fork()
    if pid == 0:                     # a shell whose prompt looks like a password prompt
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "dumb", "PS1": "Password: "}
        try:
            os.execvpe("bash", ["bash", "--noprofile", "--norc", "-i"], env)
        finally:
            os._exit(127)
    con = sc.Console(fd)
    try:
        con.drain(0.5)
        with pytest.raises(sc.NotLoggedIn):
            con.prepare()
        with pytest.raises(sc.NotLoggedIn):
            con.run(f"touch {tmp_path}/typed")
        assert not (tmp_path / "typed").exists()
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        os.close(fd)


def test_push_to_a_path_under_the_remote_home(console, tmp_path):
    console.run(f"export HOME={tmp_path}", in_shell=True)
    src = tmp_path / "src.bin"
    src.write_bytes(b"to the home directory")
    console.push(str(src), "~/dst.bin", chunk=64)
    assert (tmp_path / "dst.bin").read_bytes() == b"to the home directory"

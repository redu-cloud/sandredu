"""The VMM API client (sandredu/engines/uds_http.py) against a Unix socket server that answers as Firecracker's and
Cloud Hypervisor's micro_http does, and in the other HTTP/1.1 shapes, sent in pieces."""

import json
import socket
import threading

import pytest

from sandredu.engines.uds_http import APIError, UnixHTTPClient


def _serve(path, answers):
    """Accept one connection per answer; send each answer in small pieces; keep what each request was."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(8)
    seen = []

    def run():
        for answer in answers:
            c, _ = srv.accept()
            with c:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += c.recv(4096)
                head, _, body = req.partition(b"\r\n\r\n")
                n = next((int(line.split(b":")[1]) for line in head.split(b"\r\n")
                          if line.lower().startswith(b"content-length:")), 0)
                while len(body) < n:
                    body += c.recv(4096)
                seen.append((head.decode(), body))
                for i in range(0, len(answer), 7):
                    c.sendall(answer[i:i + 7])
        srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, seen


def _answer(status, body=b"", headers=()):
    lines = [f"HTTP/1.1 {status} ".encode(), b"Server: Firecracker API", *headers]
    if body:
        lines.append(b"Content-Length: %d" % len(body))
    return b"\r\n".join(lines) + b"\r\n\r\n" + body


def test_the_vmm_answers_in_each_shape(short_tmp):
    path = str(short_tmp("sr-http-") / "api.sock")
    vm = json.dumps({"id": "vm", "state": "Paused"}).encode()
    fault = json.dumps({"fault_message": "bad snapshot"}).encode()
    answers = [
        _answer(204, headers=(b"Connection: keep-alive",)),                 # Firecracker's PUT /snapshot/load
        _answer(200, vm, headers=(b"Content-Type: application/json",)),    # GET /vm
        _answer(400, fault),                                                # a fault, as Firecracker sends it
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\n{\"a\"\r\n3\r\n:1}\r\n0\r\n\r\n",
        b'HTTP/1.1 200 OK\r\n\r\n{"until":"close"}',                    # no length: up to the close
    ]
    t, seen = _serve(path, answers)
    c = UnixHTTPClient(path, timeout=5)
    assert c.put("/snapshot/load", {"snapshot_path": "s", "mem_backend": {"backend_path": "m"}}) is None
    assert c.get("/vm") == {"id": "vm", "state": "Paused"}
    with pytest.raises(APIError) as e:
        c.patch("/vm", {"state": "Resumed"})
    assert e.value.status == 400 and "bad snapshot" in e.value.body
    assert c.get("/chunked") == {"a": 1}
    assert c.get("/close") == {"until": "close"}
    t.join(5)
    head, body = seen[0]
    assert head.startswith("PUT /snapshot/load HTTP/1.1\r\n") and "Content-Type: application/json" in head
    assert json.loads(body) == {"snapshot_path": "s", "mem_backend": {"backend_path": "m"}}
    assert seen[1][0].startswith("GET /vm HTTP/1.1\r\n") and "Content-Length: 0" in seen[1][0]


def test_an_interim_answer_is_skipped(short_tmp):
    # a 100 Continue before the real answer was taken for the answer
    path = str(short_tmp("sr-http-") / "api.sock")
    t, _ = _serve(path, [b"HTTP/1.1 100 Continue\r\n\r\n" + _answer(200, b'{"ok":1}')])
    assert UnixHTTPClient(path, timeout=5).get("/") == {"ok": 1}
    t.join(5)


def test_a_vmm_that_hangs_up_mid_answer_is_an_os_error(short_tmp):
    # the engines' API waits retry on OSError while the VMM comes up
    path = str(short_tmp("sr-http-") / "api.sock")
    t, _ = _serve(path, [b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{\"short\"", b"HTTP/1.1 20"])
    c = UnixHTTPClient(path, timeout=5)
    with pytest.raises(OSError):
        c.get("/")
    with pytest.raises(OSError):
        c.get("/")
    t.join(5)


def test_malformed_lengths_and_oversized_chunks_are_os_errors(short_tmp, monkeypatch):
    # a ValueError escaped the engines' API waits, which catch OSError; a chunk was buffered whole before its size
    # was checked
    from sandredu.engines import uds_http

    monkeypatch.setattr(uds_http, "MAX_BODY", 1000)
    path = str(short_tmp("sr-http-") / "api.sock")
    t, _ = _serve(path, [b"HTTP/1.1 200 OK\r\nContent-Length: ten\r\n\r\n{}",
                         b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n{}\r\n0\r\n\r\n",
                         b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nc350\r\n" + b"x" * 10])
    c = UnixHTTPClient(path, timeout=5)
    for _ in range(3):
        with pytest.raises(OSError):
            c.get("/")
    t.join(5)


def test_owner_processes_do_not_import_http_client():
    import subprocess
    import sys

    code = ("import sys; import sandredu.cmd.shim, sandredu.engines.firecracker, sandredu.engines.cloud_hypervisor; "
            "print('http.client' in sys.modules)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "False", (r.stdout, r.stderr[-1000:])

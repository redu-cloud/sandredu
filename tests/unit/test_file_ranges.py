"""File reads in parts (issue #12): Range requests answer 206 with Content-Range, a plain GET of a file longer than
one answer carries answers 413 instead of a body cut without notice, and the Python client reads in parts."""

import pytest
import webob

from sandredu.api import app as api_app
from sandredu.client import Client
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)


def _sandbox(stack):  # noqa: F811
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    return body["sandbox"]["id"]


def _get(app, sid, path, rng=None):
    req = webob.Request.blank(f"/v1/sandboxes/{sid}/files?path={path}", method="GET")
    req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "member,reader"})
    if rng is not None:
        req.headers["Range"] = rng
    return req.get_response(app)


def test_ranges_and_long_files(stack, monkeypatch):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    monkeypatch.setattr(api_app, "FILE_READ_BYTES", 10)           # one answer carries 10 bytes here
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/f", raw=b"0123456789abcdefghij")[0] == 200
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/s", raw=b"short")[0] == 200

    r = _get(app, sid, "/root/s")
    assert r.status_int == 200 and r.body == b"short" and r.headers["Accept-Ranges"] == "bytes"

    r = _get(app, sid, "/root/f")                                  # longer than one answer: no cut body
    assert r.status_int == 413 and b"20 bytes" in r.body and b"Range" in r.body, r.body

    r = _get(app, sid, "/root/f", "bytes=0-3")
    assert r.status_int == 206 and r.body == b"0123" and r.headers["Content-Range"] == "bytes 0-3/20"
    r = _get(app, sid, "/root/f", "bytes=12-")
    assert r.status_int == 206 and r.body == b"cdefghij" and r.headers["Content-Range"] == "bytes 12-19/20"
    r = _get(app, sid, "/root/f", "bytes=5-")                      # capped at one answer
    assert r.status_int == 206 and r.body == b"56789abcde" and r.headers["Content-Range"] == "bytes 5-14/20"
    r = _get(app, sid, "/root/f", "bytes=20-")
    assert r.status_int == 416 and r.headers["Content-Range"] == "bytes */20"
    for bad in ("bytes=-5", "bytes=0-1,4-5", "items=0-1", "bytes=5-2"):
        assert _get(app, sid, "/root/f", bad).status_int == 400, bad

    # the event log keeps where a part started
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/events?limit=10000")
    reads = [e["data"] for e in body["events"] if e["kind"] == "file.read"]
    assert {"path": "/root/f", "offset": 12} in reads and {"path": "/root/s"} in reads


def test_a_guest_from_before_ranges_is_refused_for_parts(stack, monkeypatch):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    monkeypatch.setattr(api_app, "FILE_READ_BYTES", 10)
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/f", raw=b"0123456789abcdefghij")[0] == 200
    for g in stack["agent"].engines["fake"].guests.values():
        g.old_reads = True
    assert _get(app, sid, "/root/f", "bytes=12-").status_int == 501     # it would answer from the start
    assert _get(app, sid, "/root/f").status_int == 413                  # a full answer may be cut: say so
    r = _get(app, sid, "/root/f", "bytes=0-3")
    assert r.status_int == 206 and r.body == b"0123"


class _Adapter:
    """keystoneauth Adapter stand-in: sends requests to the WSGI app."""

    def __init__(self, app):
        self.app = app

    def request(self, url, method, params=None, headers=None, raise_exc=False, **kw):
        import urllib.parse

        q = "?" + urllib.parse.urlencode(params) if params else ""
        req = webob.Request.blank(url + q, method=method)
        req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "member,reader"})
        req.headers.update(headers or {})
        resp = req.get_response(self.app)

        class R:
            status_code = resp.status_int
            content = resp.body
            headers = resp.headers

            @staticmethod
            def json():
                return resp.json

        return R()


@pytest.mark.parametrize("size", [0, 1, 9, 10, 11, 25])
def test_client_reads_a_file_in_parts(stack, monkeypatch, size):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    monkeypatch.setattr(api_app, "FILE_READ_BYTES", 10)
    data = bytes(range(size))
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/f", raw=data)[0] == 200
    c = Client.__new__(Client)
    c.http = _Adapter(app)
    assert c.file_get(sid, "/root/f", part_bytes=4) == data
    assert c.file_get(sid, "/root/f") == data                     # parts of 8 MiB, capped at 10 by the API
    if size > 8:                                                  # a file that goes on past the limit stops it
        with pytest.raises(ValueError):
            c.file_get(sid, "/root/f", part_bytes=4, limit_bytes=8)


def test_parts_never_claim_an_end_the_guest_did_not_report(stack, monkeypatch):  # noqa: F811
    # found by review, 2026-11-07: with an old guest (no `more`) a full part said "bytes 0-9/10" for a longer file
    # and the client returned 10 bytes; a /proc file (size 0) said ".../0" and the client stopped after one part
    app = stack["app"]
    sid = _sandbox(stack)
    monkeypatch.setattr(api_app, "FILE_READ_BYTES", 10)
    data = bytes(range(25))
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/f", raw=data)[0] == 200
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/proc/fake", raw=data)[0] == 200
    c = Client.__new__(Client)
    c.http = _Adapter(app)

    r = _get(app, sid, "/proc/fake", "bytes=0-")                   # size 0 from stat, more true: no total
    assert r.status_int == 206 and r.headers["Content-Range"] == "bytes 0-9/*"
    assert c.file_get(sid, "/proc/fake") == data                   # so the client goes on to the end

    for g in stack["agent"].engines["fake"].guests.values():
        g.old_reads = True
    r = _get(app, sid, "/root/f", "bytes=0-")                      # a full part from an old guest: maybe more
    assert r.status_int == 206 and r.headers["Content-Range"] == "bytes 0-9/*"
    with pytest.raises(Exception) as e:                            # the next part answers 501, not cut data
        c.file_get(sid, "/root/f")
    assert "501" in str(e.value)
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/s", raw=b"abc")[0] == 200
    assert c.file_get(sid, "/root/s") == b"abc"                    # a short file still reads whole


def test_an_agent_without_offset_answers_501(stack, monkeypatch):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    real = app.agent.read_file

    def old_agent(ctx, host, sandbox_id, path, max_bytes=None, offset=None):
        if offset:
            raise TypeError("read_file() got an unexpected keyword argument 'offset'")
        return real(ctx, host, sandbox_id, path, max_bytes=max_bytes)

    monkeypatch.setattr(app.agent, "read_file", old_agent)
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/f", raw=b"0123456789")[0] == 200
    assert _get(app, sid, "/root/f", "bytes=4-").status_int == 501
    assert _get(app, sid, "/root/f").status_int == 200


def test_the_client_refuses_a_whole_body_after_parts():
    from sandredu.client import APIError

    class Seq:
        def __init__(self):
            self.n = 0

        def request(self, url, method, params=None, headers=None, raise_exc=False, **kw):
            self.n += 1

            class R:
                pass

            r = R()
            if self.n == 1:
                r.status_code, r.content, r.headers = 206, b"0123", {"Content-Range": "bytes 0-3/10"}
            else:
                r.status_code, r.content, r.headers = 200, b"0123456789", {}
            return r

    c = Client.__new__(Client)
    c.http = Seq()
    with pytest.raises(APIError):
        c.file_get("sid", "/root/f", part_bytes=4)

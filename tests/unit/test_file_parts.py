"""Files written in parts (decision D27): PATCH /v1/sandboxes/{id}/files?path=&offset= writes a part in place into an
existing file, never creating or truncating it and never leaving a hole; an offset past the end answers 416 with the
file's size; a rule on `file.write` holds for every part; a guest agent, host agent, owner process or API from before
refuses without writing anything (501, or 405 from the API); the Python client and the CLI send a long file as a PUT,
then PATCH parts."""

import base64
import io

import oslo_messaging as messaging
import pytest
import webob

from sandredu import client as client_mod
from sandredu.agent import datapath, datapath_client
from sandredu.api import app as api_app
from sandredu.client import APIError, Client
from sandredu.shim import server as shim_server
from sandredu.shim.client import ShimError
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)
from tests.unit.test_file_ranges import _get, _sandbox
from tests.unit.test_shim_socket import served  # noqa: F401  (fixture reused)


def _patch(app, sid, path, offset, data, roles="member,reader"):
    q = f"path={path}" + ("" if offset is None else f"&offset={offset}")
    req = webob.Request.blank(f"/v1/sandboxes/{sid}/files?{q}", method="PATCH")
    req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": roles})
    req.body = data
    return req.get_response(app)


def _put(app, sid, path, data):
    st, body = call(app, "PUT", f"/v1/sandboxes/{sid}/files?path={path}", raw=data)
    assert st == 200, body


def _detail(resp):
    return resp.json["errors"][0]["detail"]


def test_parts_go_in_place_at_their_offsets(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    _put(app, sid, "/root/f", b"0123456789")
    r = _patch(app, sid, "/root/f", 10, b"abc")                     # at the end: the file goes on
    assert r.status_int == 200, r.body
    assert r.json == {"path": "/root/f", "bytes": 3, "offset": 10, "size": 13}
    r = _patch(app, sid, "/root/f", 2, b"XY")                       # inside it: in place, nothing cut
    assert r.status_int == 200 and r.json["size"] == 13, r.body
    r = _patch(app, sid, "/root/f", 13, b"")                        # an empty part at the end changes nothing
    assert r.status_int == 200 and r.json["size"] == 13, r.body
    assert _get(app, sid, "/root/f").body == b"01XY456789abc"
    # each part is a file.write record with its offset, as rules see it; the PUT's has none
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/events?limit=10000")
    writes = [e["data"] for e in body["events"] if e["kind"] == "file.write" and e["data"].get("path") == "/root/f"]
    assert [(w["bytes"], w.get("offset")) for w in writes] == [(10, None), (3, 10), (2, 2), (0, 13)], writes


def test_a_part_past_the_end_writes_nothing_and_gives_the_size(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    _put(app, sid, "/root/f", b"abc")
    r = _patch(app, sid, "/root/f", 4, b"Z")                        # a hole would follow: refused
    assert r.status_int == 416 and r.headers["Content-Range"] == "bytes */3", (r.status, r.headers, r.body)
    assert r.json["errors"][0]["code"] == "past_end" and "(3 bytes)" in _detail(r), r.body
    assert _get(app, sid, "/root/f").body == b"abc"


def test_a_part_needs_a_path_and_an_offset_and_fits_one_request(stack, monkeypatch):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    _put(app, sid, "/root/f", b"abc")
    r = _patch(app, sid, "/root/f", None, b"x")                     # no offset: never taken as "from the start"
    assert r.status_int == 400 and "offset" in _detail(r), r.body
    for bad in ("-1", "x", "1.5", ""):
        assert _patch(app, sid, "/root/f", bad, b"x").status_int == 400, bad
    req = webob.Request.blank(f"/v1/sandboxes/{sid}/files?offset=0", method="PATCH")
    req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "member,reader"})
    req.body = b"x"
    assert req.get_response(app).status_int == 400                  # no path
    monkeypatch.setattr(api_app, "MAX_FILE_BYTES", 4)
    r = _patch(app, sid, "/root/f", 0, b"12345")
    assert r.status_int == 413 and b"a part can be at most 4 bytes" in r.body, r.body
    assert _get(app, sid, "/root/f").body == b"abc"
    # another project's sandbox is not found, as for a PUT
    req = webob.Request.blank(f"/v1/sandboxes/{sid}/files?path=/root/f&offset=0", method="PATCH")
    req.headers.update({"X-Project-Id": "p2", "X-User-Id": "mallory", "X-Roles": "member,reader"})
    req.body = b"x"
    assert req.get_response(app).status_int == 404
    assert _get(app, sid, "/root/f").body == b"abc"


def test_a_part_never_creates_a_file(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    r = _patch(app, sid, "/root/none", 0, b"x")
    assert r.status_int == 502 and "No such file" in _detail(r), r.body
    assert _get(app, sid, "/root/none").status_int == 502             # still not there


def test_a_rule_on_a_files_writes_holds_for_its_parts(stack):  # noqa: F811
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    rules = [{"id": "no-etc", "source": "api", "kind": "file.write", "match": {"path": "^/etc/"},
              "action": "deny", "message": "not here"}]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "t", "metadata": {"rules": rules}})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    st, body = call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/etc/x", raw=b"abc")
    assert st == 403 and body["errors"][0]["code"] == "denied", body
    guests = list(stack["agent"].engines["fake"].guests.values())
    for g in guests:                                                # the file exists in the guest, made there
        g.files["/etc/x"] = b"abc"
    r = _patch(app, sid, "/etc/x", 0, b"ZZ")
    assert r.status_int == 403 and r.json["errors"][0]["code"] == "denied", r.body
    assert all(g.files["/etc/x"] == b"abc" for g in guests)
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/events?limit=10000")
    denies = [e for e in body["events"] if e["kind"] == "rule.deny" and e["data"]["rule"] == "no-etc"]
    assert len(denies) == 2, denies                                 # the PUT and the part


def test_a_guest_agent_from_before_parts_writes_nothing_and_answers_501(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    _put(app, sid, "/root/f", b"abc")
    for g in stack["agent"].engines["fake"].guests.values():
        g.old_parts = True
    r = _patch(app, sid, "/root/f", 3, b"def")
    assert r.status_int == 501 and "template" in _detail(r), r.body
    assert _get(app, sid, "/root/f").body == b"abc"
    _put(app, sid, "/root/f", b"whole")                               # a whole file still goes, as before
    assert _get(app, sid, "/root/f").body == b"whole"


@pytest.mark.parametrize("old", ["agent_data_path", "agent_rpc", "owner_process"])
def test_a_host_from_before_parts_writes_nothing_and_answers_501(stack, monkeypatch, old):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    _put(app, sid, "/root/f", b"abc")
    if old == "owner_process":
        real = shim_server.dispatch

        def old_dispatch(shim, req, on_destroy):
            if req["op"] == "write_file_part":
                raise ValueError(f"unknown op {req['op']!r}")       # what dispatch() raised for it before
            return real(shim, req, on_destroy)

        monkeypatch.setattr(shim_server, "dispatch", old_dispatch)
    else:
        # what reaches the API from an agent without the method: the data path's 404, rebuilt by its client, or
        # oslo.messaging's NoSuchMethod as a RemoteError
        err = (datapath_client._rebuild({"type": "NotFound", "message": "no method 'write_file_part'"})
               if old == "agent_data_path" else
               messaging.RemoteError("NoSuchMethod", "Endpoint does not support RPC method write_file_part", ""))

        def refuse(*args, **kw):
            raise err

        monkeypatch.setattr(stack["agent"], "write_file_part", refuse)
    r = _patch(app, sid, "/root/f", 3, b"def")
    assert r.status_int == 501 and "host" in _detail(r), r.body
    assert _get(app, sid, "/root/f").body == b"abc"


def test_a_guest_error_naming_its_file_stays_a_guest_error(stack, monkeypatch):  # noqa: F811
    # the guest's "is not a regular file" names the path: a path with the words a host from before answers is
    # still the guest's error (502), not a 501
    from sandredu.shim.client import ShimError as _ShimError

    app = stack["app"]
    sid = _sandbox(stack)
    path = "/root/write_file_part no method unknown op"

    def guest_error(*args, **kw):
        raise _ShimError("guest", f"{path} is not a regular file")

    monkeypatch.setattr(stack["agent"], "write_file_part", guest_error)
    r = _patch(app, sid, "/root/x", 0, b"x")
    assert r.status_int == 502 and r.json["errors"][0]["code"] == "guest", r.body


def test_the_agents_data_path_takes_the_new_method():
    # an agent from before answers "no method" for it (the case above): this one serves it
    assert "write_file_part" in datapath.METHODS


def test_parts_and_their_errors_over_the_owner_process_socket(served):  # noqa: F811
    shim, client, srv, _ = served
    client.call("claim", owner={"project_id": "p1", "user_id": "u1"}, request_id="req-1")
    assert client.call("write_file", path="/root/f", data_b64=base64.b64encode(b"0123").decode())["bytes"] == 4
    r = client.call("write_file_part", path="/root/f", data_b64=base64.b64encode(b"45").decode(), offset=4)
    assert r["bytes"] == 2 and r["size"] == 6 and r["offset"] == 4
    with pytest.raises(ShimError) as e:                             # past the end: its own code, the size in words
        client.call("write_file_part", path="/root/f", data_b64=base64.b64encode(b"x").decode(), offset=7)
    assert e.value.code == "past_end" and str(e.value) == "offset 7 is past the end of the file (6 bytes)"
    assert api_app._PAST_END_SIZE.search(str(e.value)).group(1) == "6"
    with pytest.raises(ShimError) as e:                             # never made: the guest's own error
        client.call("write_file_part", path="/root/none", data_b64="eA==", offset=0)
    assert e.value.code == "guest" and "No such file" in str(e.value)


class _Body:
    """A keystoneauth Adapter stand-in that sends request bodies too (tests/unit/test_file_ranges.py's does not)."""

    def __init__(self, app, patch_status=None):
        self.app = app
        self.patch_status = patch_status          # set: PATCH answers this, as an API from before answers 405

    def request(self, url, method, params=None, headers=None, raise_exc=False, data=None, **kw):
        import urllib.parse

        if method == "PATCH" and self.patch_status:
            resp = api_app._error(self.patch_status, "Method Not Allowed", f"PATCH is not allowed on {url}")
            resp.headers["Allow"] = "GET, PUT"
        else:
            q = "?" + urllib.parse.urlencode(params) if params else ""
            req = webob.Request.blank(url + q, method=method)
            req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "member,reader"})
            req.headers.update(headers or {})
            if data is not None:
                req.body = data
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
def test_the_client_sends_a_long_file_as_a_put_then_parts(stack, monkeypatch, size):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    monkeypatch.setattr(client_mod, "FILE_PART_BYTES", 10)
    c = Client.__new__(Client)
    c.http = _Body(app)
    data = bytes(range(size))
    assert c.file_upload(sid, "/root/up", io.BytesIO(data), part_bytes=4) == {"path": "/root/up", "bytes": size}
    assert c.file_get(sid, "/root/up") == data
    r = c.file_put(sid, "/root/put", data)                          # over one part, file_put goes the same way
    assert r["bytes"] == size and c.file_get(sid, "/root/put") == data
    _put(app, sid, "/root/big", bytes(40))                          # an upload replaces a longer file whole
    c.file_upload(sid, "/root/big", io.BytesIO(data))
    assert c.file_get(sid, "/root/big") == data


def test_the_client_says_what_is_left_when_the_api_takes_no_parts(stack, monkeypatch):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(stack)
    monkeypatch.setattr(client_mod, "FILE_PART_BYTES", 10)
    c = Client.__new__(Client)
    c.http = _Body(app, patch_status=405)
    with pytest.raises(APIError) as e:
        c.file_upload(sid, "/root/up", io.BytesIO(bytes(25)))
    assert e.value.status == 405 and "holds its first 10 bytes" in str(e.value), str(e.value)
    # where to go on from, as the API reference says: a one-byte read gives the size
    assert _get(app, sid, "/root/up", "bytes=0-0").headers["Content-Range"] == "bytes 0-0/10"
    _put(app, sid, "/root/empty", b"")
    r = _get(app, sid, "/root/empty", "bytes=0-0")
    assert r.status_int == 416 and r.headers["Content-Range"] == "bytes */0"
    assert c.file_put(sid, "/root/small", b"0123456789") == {"path": "/root/small", "bytes": 10}   # one PUT


def test_the_cli_streams_the_local_file_in_parts(stack, monkeypatch, tmp_path):  # noqa: F811
    pytest.importorskip("osc_lib")
    from tests.unit.test_osc import run
    from sandredu.osc.v1 import sandboxes

    app = stack["app"]
    sid = _sandbox(stack)
    monkeypatch.setattr(client_mod, "FILE_PART_BYTES", 10)
    c = Client.__new__(Client)
    c.http = _Body(app)
    src = tmp_path / "data.bin"
    src.write_bytes(bytes(range(25)))
    cols, row = run(sandboxes.PutSandboxFile, [sid, str(src), "/root/cli", "--mode", "0600"], c)
    assert dict(zip(cols, row)) == {"path": "/root/cli", "bytes": 25}
    assert c.file_get(sid, "/root/cli") == bytes(range(25))

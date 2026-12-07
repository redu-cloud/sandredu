"""sandredu.client.Client against the real API in the unit-test stack, every method, through a stand-in for the
keystoneauth Adapter that hands requests to the WSGI app."""

import json as jsonlib
import urllib.parse

import pytest
import webob

from sandredu.client import APIError, Client
from tests.unit.test_api_flow import stack, wait_warm  # noqa: F401  (fixture reused)


class _Response:
    def __init__(self, resp):
        self.status_code = resp.status_int
        self.content = resp.body
        self.headers = resp.headers
        self._resp = resp

    def json(self):
        return jsonlib.loads(self.content)


class WSGIAdapter:
    """What Client needs from keystoneauth's Adapter: request(path, method, json=, data=, params=, headers=)."""

    def __init__(self, app, roles="member,reader"):
        self.app = app
        self.roles = roles

    def request(self, url, method, json=None, data=None, params=None, headers=None, raise_exc=True):
        q = "?" + urllib.parse.urlencode(params) if params else ""
        req = webob.Request.blank(url + q, method=method)
        req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": self.roles})
        req.headers.update(headers or {})
        if json is not None:
            req.body = jsonlib.dumps(json).encode()
            req.content_type = "application/json"
        if data is not None:
            req.body = data
        return _Response(req.get_response(self.app))


def _client(app, roles="member,reader"):
    c = Client.__new__(Client)
    c.http = WSGIAdapter(app, roles)
    return c


def test_every_client_method(stack):  # noqa: F811
    app = stack["app"]
    admin = _client(app, "admin,member,reader")
    c = _client(app)

    t = admin.template_create(name="node", engine="fake", local_path=str(stack["tdir"]), vcpus=1, memory_mb=512,
                              visibility="public")
    assert c.template_get("node")["id"] == t["id"]
    assert [x["name"] for x in c.template_list()] == ["node"]
    stack["conductor"].plan_warm()
    wait_warm(2)

    sb = c.sandbox_create("node", name="demo", env={"A": "1"}, metadata={"k": "v"})
    assert sb["status"] == "running" and sb["name"] == "demo" and sb["timings"]["path"] == "warm"
    assert [x["id"] for x in c.sandbox_list()] == [sb["id"]]
    assert c.sandbox_get(sb["id"])["metadata"] == {"k": "v"}

    r = c.sandbox_exec(sb["id"], ["echo", "hello"], timeout_ms=5000)
    assert r["exit_code"] == 0 and r["stdout"] == "hello\n" and r["stdout_truncated"] is False
    assert c.file_put(sb["id"], "/root/a.txt", b"abc", mode="0644") == {"path": "/root/a.txt", "bytes": 3}
    assert c.file_get(sb["id"], "/root/a.txt") == b"abc"

    assert c.sandbox_action(sb["id"], "pause")["result"]["state"] == "paused"
    assert c.sandbox_get(sb["id"])["status"] == "paused"
    assert c.sandbox_action(sb["id"], "resume")["result"]["state"] == "running"

    first = c.sandbox_events(sb["id"], since=0, limit=3)
    assert [e["seq"] for e in first] == [1, 2, 3]
    every = list(c.sandbox_events_all(sb["id"], page=2))            # pages of two, in order, no gaps
    assert [e["seq"] for e in every] == list(range(1, len(every) + 1)) and len(every) > 3
    assert {"exec.request", "exec.result", "file.write", "file.read"} <= {e["kind"] for e in every}

    hosts = admin.host_list()
    assert hosts[0]["name"] == "node1" and hosts[0]["sandboxes"] == 1
    assert admin.host_set("node1", True)["disabled"] is True
    assert admin.host_set("node1", False)["disabled"] is False

    c.sandbox_delete(sb["id"])
    with pytest.raises(APIError) as e:
        c.sandbox_get(sb["id"])
    assert e.value.status == 404 and "SandboxNotFound" in str(e.value)
    with pytest.raises(APIError) as e:                              # members cannot list hosts
        c.host_list()
    assert e.value.status == 403
    admin.template_delete("node")
    assert c.template_list() == []

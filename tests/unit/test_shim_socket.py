"""The agent and an owner process over the real control socket (ShimClient to ShimServer), as in a deployment;
the other unit tests call the owner process in-process. Errors keep their code across the socket."""

import base64
import pathlib
import threading
import uuid

import pytest

from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim.client import ShimClient, ShimError
from sandredu.shim.core import Shim
from sandredu.shim.server import ShimServer
from tests.unit.fakes import FakeEngine


@pytest.fixture
def served():
    engine = FakeEngine()
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", network=False)
    snap = engine.build_snapshot(tpl, root / "snap")
    sid = str(uuid.uuid4())
    rules = [{"id": "no-rm", "source": "api", "kind": "exec.request", "match": {"cmdline": "^rm "},
              "action": "deny", "message": "no rm here"}]
    shim = Shim(sid, root / sid[:8], snap, engine, rules=rules)
    shim.start(warm=True)
    path = str(root / f"{sid[:8]}.sock")
    srv = ShimServer(path, shim)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    client = ShimClient(path, timeout=10)
    client.wait_ready(5)
    yield shim, client, srv, t
    client.close()
    srv.shutdown()
    srv.server_close()


def test_calls_and_errors_over_the_socket(served):
    shim, client, srv, _ = served
    r = client.call("claim", owner={"project_id": "p1", "user_id": "u1"}, request_id="req-1")
    assert r["state"] == "running"
    r = client.exec(["echo", "hi"], timeout_ms=5000, request_id="req-2")
    assert r["exit_code"] == 0 and r["stdout"] == b"hi\n"

    data = base64.b64encode(b"0123456789").decode()
    assert client.call("write_file", path="/root/f", data_b64=data)["bytes"] == 10
    part = client.call("read_file", path="/root/f", offset=4, max_bytes=3)
    assert base64.b64decode(part["data_b64"]) == b"456" and part["more"] is True and part["size"] == 10

    with pytest.raises(ShimError) as e:                      # a rule: code and rule id survive the socket
        client.exec(["rm", "-rf", "/"])
    assert e.value.code == "denied" and e.value.rule == "no-rm" and str(e.value) == "no rm here"
    with pytest.raises(ShimError) as e:                      # the guest's own error
        client.call("read_file", path="/nope")
    assert e.value.code == "guest" and "No such file" in str(e.value)
    with pytest.raises(ShimError) as e:                      # anything else is internal, with its type
        client.call("no_such_op")
    assert e.value.code == "internal" and "ValueError" in str(e.value)

    assert client.call("pause")["state"] == "paused"
    with pytest.raises(ShimError) as e:                      # exec on a paused VM: invalid_state
        client.exec(["echo", "x"])
    assert e.value.code == "invalid_state"
    assert client.call("resume")["state"] == "running"
    kinds = [ev["kind"] for ev in client.call("events", since_seq=0, limit=1000)["events"]]
    assert "sandbox.claim" in kinds and "rule.deny" in kinds and "exec.result" in kinds


def test_destroy_over_the_socket_stops_the_server(served):
    shim, client, srv, t = served
    client.call("claim", owner={"project_id": "p1"})
    client.call("destroy", reason="test")
    t.join(5)
    assert not t.is_alive()                                  # the owner process's server shut itself down
    assert shim.state in ("destroyed", "stopped")

"""Real oslo.messaging (fake:// driver): agent errors keep their class and code across RPC."""

import oslo_messaging as messaging
import pytest

from sandredu.common import context, rpc
from sandredu.conf import CONF
from sandredu.shim.client import ShimError
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)


class Endpoint:
    target = messaging.Target(version="1.0")

    def exec(self, ctx, sandbox_id, argv):
        if argv == ["boom"]:
            raise ShimError("denied", "piping a download into a shell is not allowed here", "no-pipe")
        return {"exit_code": 0, "sandbox": sandbox_id, "project": ctx.project_id}


@pytest.fixture
def transport():
    t = messaging.get_rpc_transport(CONF, url="fake:/", allowed_remote_exmods=rpc.ALLOWED_EXMODS)
    rpc.set_transport_for_tests(t)
    server = rpc.get_server(rpc.AGENT_TOPIC, "node1", [Endpoint()])
    server.start()
    yield t
    server.stop()
    server.wait()
    rpc.TRANSPORT = None


def test_call_and_context(transport):
    ctx = context.RequestContext(project_id="p1", user_id="u1")
    c = rpc.get_client(rpc.AGENT_TOPIC, server="node1", timeout=5)
    assert c.call(ctx, "exec", sandbox_id="s1", argv=["true"]) == {"exit_code": 0, "sandbox": "s1", "project": "p1"}


def test_shim_error_round_trip(transport):
    c = rpc.get_client(rpc.AGENT_TOPIC, server="node1", timeout=5)
    with pytest.raises(ShimError) as ei:
        c.call(context.get_admin_context(), "exec", sandbox_id="s1", argv=["boom"])
    assert ei.value.code == "denied" and ei.value.rule == "no-pipe"


def test_remote_sandredu_exceptions_through_the_api(stack):  # noqa: F811
    """The whole API path, with the exception passed through oslo.messaging's own serializer pair (what the AMQP
    driver does): a cold create's NoValidHost from the conductor answered 503 titled "NoValidHost_Remote" with the
    conductor's traceback in its detail, because API.__call__ caught sandredu exceptions before _remote_error."""
    import sys

    from oslo_messaging._drivers import common as driver_common

    from sandredu.common import exception

    try:
        raise exception.NoValidHost(reason="Placement returned no host")
    except exception.NoValidHost:
        wire = driver_common.serialize_remote_exception(sys.exc_info())
    remote = driver_common.deserialize_remote_exception(wire, rpc.ALLOWED_EXMODS)
    assert type(remote).__name__ == "NoValidHost_Remote" and "Traceback" in str(remote)

    class Conductor:
        def create_sandbox(self, ctx, request, timeout=None):
            raise remote

    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    app.conductor = Conductor()                     # no warm VMs were planned: the create takes the cold path
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    err = body["errors"][0]
    assert st == 503 and err["title"] == "NoValidHost", body
    assert "Traceback" not in err["detail"] and err["detail"].endswith("Placement returned no host"), body


def test_remote_exceptions_as_oslo_messaging_rebuilds_them():
    """Through the AMQP driver an allowed exception comes back as `<Name>_Remote` with the remote traceback in its
    message; the API maps it by the original name and shows only the first line."""
    import json

    from sandredu.api.app import _remote_error
    from sandredu.common import exception
    from sandredu.shim.client import ShimError

    # as oslo_messaging/_drivers/common.py: deserialize_remote_exception builds it (message + "\n" + traceback)
    text = "rule no-x denied exec\nTraceback (most recent call last):\n  File ..."
    remote = type("ShimError_Remote", (ShimError,), {"__str__": lambda self: text})("denied", "x", "no-x")
    resp = _remote_error(remote)
    body = json.loads(resp.body)["errors"][0]
    assert resp.status_int == 403 and "Traceback" not in body["detail"]
    nf = type("SandboxNotFound_Remote", (exception.SandboxNotFound,),
              {"__str__": lambda self: "Sandbox x could not be found\nTraceback ..."})(id="x")
    resp = _remote_error(nf)
    err = json.loads(resp.body)["errors"][0]
    assert resp.status_int == 404 and err["title"] == "SandboxNotFound" and "Traceback" not in err["detail"]


def test_a_dependency_that_does_not_answer_is_a_503_without_its_url():
    # a Placement outage answered 500 with "ConnectFailure: Unable to establish connection to http://...": a 503
    # tells the client to retry, and the internal URL stays in the log
    import json

    from keystoneauth1 import exceptions as ks
    from oslo_db import exception as dbe

    from sandredu.api.app import _remote_error

    for e in (ks.ConnectFailure("Unable to establish connection to http://10.0.0.5:8780/allocation_candidates"),
              ks.ConnectTimeout("timed out"), dbe.DBConnectionError("(2003, Can't connect to MySQL server)"),
              type("ConnectFailure_Remote", (Exception,), {})("Unable to establish connection to http://x")):
        resp = _remote_error(e)
        body = json.loads(resp.body)["errors"][0]
        assert resp.status_int == 503 and "http://" not in body["detail"] and "MySQL" not in body["detail"], body
    resp = _remote_error(RuntimeError("boom at /var/lib/secret/path"))
    body = json.loads(resp.body)["errors"][0]
    assert resp.status_int == 500 and "RuntimeError" in body["detail"] and "/var/lib" not in body["detail"]

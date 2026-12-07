"""A sandbox's `fault`: one line for everyone who can see the sandbox, the error's whole text for admins only
(proposal P28 in docs/decisions.md). A failed cold build kept the agent's RPC error whole, and the API returned it
to the project's members: through the AMQP driver its text carries the agent's traceback, file paths in the agent's
container and code lines (seen on 2026-11-14 in the test VM, as admin: "Remote error: EngineError qemu did not
start: ..." and its frames)."""

import subprocess
import sys

import oslo_messaging as messaging
import pytest
from keystoneauth1 import exceptions as ks_exc
from oslo_messaging._drivers import common as driver_common

from sandredu.common import context, exception, rpc
from sandredu.db import api as db
from sandredu.engines.base import EngineError
from sandredu.shim.client import ShimError
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)

ADMIN = "admin,member,reader"
QEMU = ("qemu did not start: qemu-system-x86_64: -device vhost-vsock-pci,guest-cid=7: vhost-vsock: unable to set "
        "guest cid: Address already in use\nqemu-system-x86_64: a second line of its log")
DEPENDENCY = ("a service sandredu depends on (Placement, Neutron, Glance, Keystone or the database) did not answer; "
              "try again later")


def over_rpc(exc: Exception) -> Exception:
    """`exc` as a caller gets it through the AMQP driver, from oslo.messaging's own serializer pair: a class it may
    not rebuild comes back as a RemoteError, an allowed one as `<Class>_Remote` and a builtin as itself, both with
    the traceback after their message (oslo.messaging 18.3.1, oslo_messaging/_drivers/common.py:201-250)."""
    try:
        raise exc
    except Exception:
        wire = driver_common.serialize_remote_exception(sys.exc_info())
    return driver_common.deserialize_remote_exception(wire, rpc.ALLOWED_EXMODS)


def _failed_build(stack, monkeypatch, error: Exception) -> str:  # noqa: F811
    """A cold create in project p1 whose build raised `error` in the conductor; the sandbox's id."""
    app, agent = stack["app"], stack["agent"]
    st, body = call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "visibility": "public", "extra": {"warm": 0}}, roles=ADMIN)
    assert st == 201, body

    def build(*a, **kw):
        raise error

    monkeypatch.setattr(agent, "build_sandbox", build)
    monkeypatch.setattr(agent, "destroy", lambda *a, **kw: None)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st >= 500, (st, body)
    rows = db.sandbox_list(context.get_admin_context(), project_id="p1", statuses=["error"])
    assert len(rows) == 1, rows
    return rows[0]["id"]


def _seen(stack, sid: str, roles: str = "member,reader") -> dict:  # noqa: F811
    """The sandbox as `roles` in project p1 get it from GET /v1/sandboxes/{id}, checked against the list's."""
    st, one = call(stack["app"], "GET", f"/v1/sandboxes/{sid}", roles=roles)
    assert st == 200, one
    st, listed = call(stack["app"], "GET", "/v1/sandboxes", roles=roles)
    [same] = [s for s in listed["sandboxes"] if s["id"] == sid]
    for k in ("fault", "fault_details"):
        assert same.get(k) == one["sandbox"].get(k) and (k in same) == (k in one["sandbox"]), (k, same, one)
    return one["sandbox"]


def test_members_see_one_line_of_a_failed_build_and_admins_the_traceback(stack, monkeypatch):  # noqa: F811
    err = over_rpc(EngineError(QEMU))
    # what the conductor got on 2026-11-14: EngineError's module is not one oslo.messaging may rebuild
    assert isinstance(err, messaging.RemoteError) and str(err).startswith("Remote error: EngineError qemu did")
    sid = _failed_build(stack, monkeypatch, err)
    line = "EngineError: " + QEMU.split("\n")[0]
    member = _seen(stack, sid)
    assert member["fault"] == line and "fault_details" not in member, member
    admin = _seen(stack, sid, roles=ADMIN)
    assert admin["fault"] == line, admin
    details = admin["fault_details"]
    # the frames, as lines (RemoteError keeps them as a list, and its str() printed the list)
    assert "Traceback (most recent call last):\n" in details and f'File "{__file__}"' in details, details
    assert "a second line of its log" in details and "['Traceback" not in details, details


@pytest.mark.parametrize("error,line", [
    (exception.HostMisconfigured(reason="network n1 has no IPv4 subnet"),
     "HostMisconfigured: The sandbox host is not set up for sandredu: network n1 has no IPv4 subnet"),
    (ShimError("guest", "the guest agent did not connect within 10 s"),
     "ShimError: the guest agent did not connect within 10 s"),
], ids=["sandredu", "owner-process"])
def test_a_rebuilt_error_keeps_its_message_without_the_traceback(stack, monkeypatch, error, line):  # noqa: F811
    err = over_rpc(error)
    assert type(err).__name__.endswith("_Remote") and "Traceback" in str(err)
    sid = _failed_build(stack, monkeypatch, err)
    member = _seen(stack, sid)
    assert member["fault"] == line and "fault_details" not in member, member
    assert "Traceback (most recent call last):" in _seen(stack, sid, roles=ADMIN)["fault_details"]


@pytest.mark.parametrize("error,line,hidden", [
    (over_rpc(ks_exc.ConnectFailure("Unable to establish connection to http://10.0.0.5:9696/v2.0/ports: refused")),
     "ConnectFailure: " + DEPENDENCY, "http://10.0.0.5:9696"),
    (over_rpc(RuntimeError("ip netns exec failed: /var/lib/sandredu/sandboxes/s1/netns")),
     "RuntimeError: unexpected error", "/var/lib/sandredu"),
    (over_rpc(subprocess.CalledProcessError(1, ["ip", "link", "set", "tap-s1", "netns", "s1"])),
     "CalledProcessError: unexpected error", "tap-s1"),
    (messaging.MessagingTimeout("Timed out waiting for a reply to message ID 0123abcd"),
     "MessagingTimeout: a sandredu service (conductor or host agent) did not answer in time", "0123abcd"),
], ids=["dependency", "builtin", "library", "timeout"])
def test_other_errors_show_members_no_internals(stack, monkeypatch, error, line, hidden):  # noqa: F811
    """Messages sandredu did not write can name paths, URLs, SQL or command lines: members see the class (and for a
    dependency or a timeout the words the API answers with), as Nova does; admins the whole error."""
    sid = _failed_build(stack, monkeypatch, error)
    member = _seen(stack, sid)
    assert member["fault"] == line and "fault_details" not in member, member
    assert hidden in _seen(stack, sid, roles=ADMIN)["fault_details"]


def test_a_fault_kept_before_shows_members_its_first_line(stack, monkeypatch):  # noqa: F811
    """A row written before P28 keeps the error's whole text: its first line never holds the traceback, which
    oslo.messaging puts after the message."""
    sid = _failed_build(stack, monkeypatch, RuntimeError("x"))
    old = str(over_rpc(EngineError(QEMU)))[:2000]                   # what the conductor kept before
    db.sandbox_update(context.get_admin_context(), sid, {"fault": old})
    member = _seen(stack, sid)
    assert member["fault"] == "Remote error: EngineError " + QEMU.split("\n")[0], member
    assert "fault_details" not in member, member
    details = _seen(stack, sid, roles=ADMIN)["fault_details"]
    assert "Traceback (most recent call last)" in details and "a second line of its log" in details, details


def test_the_admin_check_is_the_context_is_admin_rule(stack, monkeypatch):  # noqa: F811
    from sandredu.common import policy

    sid = _failed_build(stack, monkeypatch, over_rpc(EngineError(QEMU)))
    monkeypatch.setattr(policy, "is_admin", lambda ctx: "cloud_operator" in (ctx.roles or []))
    assert "fault_details" in _seen(stack, sid, roles="cloud_operator,member,reader")
    assert "fault_details" not in _seen(stack, sid, roles=ADMIN)


def test_the_stored_text_and_its_two_parts():
    from sandredu.common import faults

    assert faults.split(None) == (None, None) and faults.split("") == (None, None)
    assert faults.split("owner process gone on the host") == ("owner process gone on the host", None)
    long = "NoValidHost: " + "x" * 300
    # a first line longer than the summary may be: cut for everyone, whole for admins
    assert faults.split(long + "\nmore") == (long[:faults.SUMMARY_MAX], long + "\nmore")
    text = faults.for_error(exception.NoValidHost(reason="x" * 300))
    assert text == f"NoValidHost: No host can run this sandbox: {'x' * 300}"[:faults.SUMMARY_MAX] + "\n" + \
        f"No host can run this sandbox: {'x' * 300}"
    # an error that says nothing beyond its summary keeps no details
    assert faults.for_error(exception.NoValidHost(reason="no room")) == \
        "NoValidHost: No host can run this sandbox: no room"
    # details too long keep their start (the message, the outer frames) and their end (the innermost frames)
    frames = [f'  File "/agent/f{i}.py", line {i}, in f{i}\n    g()\n' for i in range(100)]
    deep = messaging.RemoteError("EngineError", "qemu did not start: short",
                                 ["Traceback (most recent call last):\n", *frames,
                                  "sandredu.engines.base.EngineError: qemu did not start: short\n"])
    fault, details = faults.split(faults.for_error(deep))
    assert fault == "EngineError: qemu did not start: short", fault
    assert len(details) <= faults.DETAILS_MAX + 10 and details.startswith("EngineError: qemu did not start: short")
    assert "/agent/f0.py" in details and "/agent/f99.py" in details and "/agent/f50.py" not in details, details
    assert details.endswith("sandredu.engines.base.EngineError: qemu did not start: short"), details[-200:]


def test_a_remote_error_s_class_and_message():
    from sandredu.common import faults

    assert faults.remote_parts(over_rpc(EngineError(QEMU))) == ("EngineError", QEMU)
    name, message = faults.remote_parts(over_rpc(exception.NoValidHost(reason="none")))
    assert (name, message) == ("NoValidHost", "No host can run this sandbox: none")
    name, message = faults.remote_parts(over_rpc(RuntimeError("a\nb")))
    assert (name, message) == ("RuntimeError", "a\nb")
    assert faults.remote_parts(ValueError("local")) == ("ValueError", "local")

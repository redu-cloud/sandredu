"""A floating IP for a sandbox on a network of the owner's (decision D14: public reach, up to the floating IP).

POST /v1/sandboxes/{id}/floating_ip makes one on the sandbox's port with the caller's token (Neutron is faked here);
asking again answers the one it has; DELETE takes it away; the sandbox's delete deletes it as the service, and the
reconciler tries again when that failed, so no address is left booked."""

import pytest

from sandredu.agent import network as network_mod
from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

NET = "6f1d6e2a-0c3b-4c7e-9a51-2b8d1e4f7a90"         # a network of the owner's
PORT = "0a4c2e6b-8d1f-4b3a-9c5e-7f2d1b6a8e40"        # the sandbox's port on it
EXT = "c3e5a7b9-1d2f-4a6c-8e0b-2f4d6a8c0e1f"         # the external network


@pytest.fixture
def neutron(monkeypatch):
    calls = []
    answers = {"POST": (201, {"floatingip": {"id": "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
                                             "floating_ip_address": "203.0.113.7"}}),
               "DELETE": (204, None),
               # the floating IPs already on the sandbox's port (none by default)
               "GET": (200, {"floatingips": []})}

    def fake(ctx, method, path, body=None):
        calls.append((method, path, body))
        a = answers[method]
        return a(ctx) if callable(a) else a

    monkeypatch.setattr(api_app, "_neutron_write_as_caller", fake)
    deleted = []
    service = {"fail": False}

    def svc_delete(self, fip_id):
        if service["fail"]:
            raise RuntimeError("Neutron answered 503")
        deleted.append(fip_id)

    monkeypatch.setattr(network_mod.Neutron, "delete_floatingip", svc_delete)
    detached = []

    def svc_detach(self, fip_id):
        if service["fail"]:
            raise RuntimeError("Neutron answered 503")
        detached.append(fip_id)

    monkeypatch.setattr(network_mod.Neutron, "disassociate_floatingip", svc_detach)
    return {"calls": calls, "answers": answers, "deleted": deleted, "detached": detached, "service": service}


def _sandbox_on_own_network(stack):
    call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    # what a create with network_id leaves (the fake engine has no network): the owner's network and a port on it
    db.sandbox_update(context.get_admin_context(), sid, {"network_id": NET, "port_id": PORT})
    return sid


def _fip(stack, sid, body=None, **kw):
    return call(stack["app"], "POST", f"/v1/sandboxes/{sid}/floating_ip", body or {}, **kw)


def test_a_floating_ip_is_made_on_the_sandboxs_port_and_a_retry_answers_it(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 201, r
    assert r["floating_ip"]["address"] == "203.0.113.7" and r["floating_ip"]["port_id"] == PORT
    posts = [c for c in neutron["calls"] if c[0] == "POST"]
    method, path, body = posts[0]
    assert (method, path) == ("POST", "/v2.0/floatingips")
    assert body["floatingip"]["floating_network_id"] == EXT and body["floatingip"]["port_id"] == PORT
    assert body["floatingip"]["description"] == f"sandredu sandbox {sid}"
    assert r["floating_ip"]["keep_on_delete"] is False
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sid}")
    assert got["sandbox"]["floating_ip_address"] == "203.0.113.7"
    st, again = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 200 and again["floating_ip"]["address"] == "203.0.113.7"
    assert len([c for c in neutron["calls"] if c[0] == "POST"]) == 1


def test_the_configured_external_network_is_the_default(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    st, r = _fip(stack, sid)
    assert st == 400, r                                           # none named, none configured
    CONF.set_override("floating_network_id", EXT, group="neutron")
    try:
        st, r = _fip(stack, sid)
        assert st == 201, r
        assert [c for c in neutron["calls"] if c[0] == "POST"][-1][2]["floatingip"]["floating_network_id"] == EXT
    finally:
        CONF.clear_override("floating_network_id", group="neutron")


def test_refusals(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    st, r = _fip(stack, sid, {"floating_network_id": EXT}, project="p2")
    assert st == 404, r                                           # another project's sandbox
    st, r = _fip(stack, sid, {"floating_network_id": EXT}, roles="reader")
    assert st == 403, r
    neutron["answers"]["POST"] = (409, {"NeutronError": {"message": "External network is not reachable from "
                                                                    "subnet; no router\nmore"}})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 409 and "not reachable" in r["errors"][0]["detail"] and "more" not in r["errors"][0]["detail"], r
    neutron["answers"]["POST"] = (404, {"NeutronError": {"message": "Network not found"}})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 400, r
    # a sandbox on the cloud's sandbox network: its port is not the owner's
    db.sandbox_update(context.get_admin_context(), sid, {"network_id": None, "port_id": None})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 409 and "network of yours" in r["errors"][0]["detail"], r


def test_delete_takes_it_away(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    fip_id = r["floating_ip"]["id"]
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}/floating_ip")
    assert st == 204, r
    assert neutron["calls"][-1][:2] == ("DELETE", f"/v2.0/floatingips/{fip_id}")
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sid}")
    assert got["sandbox"]["floating_ip_address"] is None
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}/floating_ip")
    assert st == 404, r


def test_the_sandboxs_delete_deletes_it_and_the_reconciler_tries_again(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    fip_id = r["floating_ip"]["id"]
    neutron["service"]["fail"] = True
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    ctx = context.get_admin_context()
    row = db.sandbox_get(ctx, sid, include_deleted=True)
    assert row["status"] == "deleted" and row["floating_ip_id"] == fip_id      # kept for another try
    neutron["service"]["fail"] = False
    stack["conductor"].reconcile(ctx)
    assert neutron["deleted"] == [fip_id]
    assert db.sandbox_get(ctx, sid, include_deleted=True)["floating_ip_id"] is None
    stack["conductor"].reconcile(ctx)
    assert neutron["deleted"] == [fip_id]                                       # once


def test_a_sandbox_gone_while_its_floating_ip_was_made_leaves_none_booked(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    made = neutron["answers"]["POST"]

    def racing(ctx):
        db.sandbox_update(context.get_admin_context(), sid, {"status": "error"})   # it went meanwhile
        return made

    neutron["answers"]["POST"] = racing
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 409, r
    assert neutron["calls"][-1][:2] == ("DELETE", "/v2.0/floatingips/9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d")


# -- the review of b574558 --------------------------------------------------------------------------------------------
FIP = {"id": "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d", "floating_ip_address": "203.0.113.7"}


def test_keep_on_delete_detaches_it_when_the_sandbox_goes_and_never_deletes_it(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    st, r = _fip(stack, sid, {"floating_network_id": EXT, "keep_on_delete": True})
    assert st == 201 and r["floating_ip"]["keep_on_delete"] is True, r
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sid}")
    assert got["sandbox"]["floating_ip_keep"] is True
    neutron["service"]["fail"] = True                       # the detach fails once: kept for the reconciler
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    ctx = context.get_admin_context()
    assert db.sandbox_get(ctx, sid, include_deleted=True)["floating_ip_id"] == FIP["id"]
    neutron["service"]["fail"] = False
    stack["conductor"].reconcile(ctx)
    assert neutron["detached"] == [FIP["id"]] and neutron["deleted"] == []
    assert db.sandbox_get(ctx, sid, include_deleted=True)["floating_ip_id"] is None
    st, r = _fip(stack, _sandbox_on_own_network(stack), {"floating_network_id": EXT, "keep_on_delete": "yes"})
    assert st == 400, r


def test_one_already_on_the_port_is_recorded_not_made_twice_and_a_foreign_one_is_refused(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    # a create whose answer was lost made it: it is on the port with sandredu's description
    neutron["answers"]["GET"] = (200, {"floatingips": [{**FIP, "description": f"sandredu sandbox {sid}"}]})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 200 and r["floating_ip"]["id"] == FIP["id"], r
    assert [c[0] for c in neutron["calls"]] == ["GET"]                    # no second floating IP
    sid2 = _sandbox_on_own_network(stack)
    db.sandbox_update(context.get_admin_context(), sid2, {"port_id": "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"})
    neutron["answers"]["GET"] = (200, {"floatingips": [{**FIP, "description": "mine, attached by hand"}]})
    st, r = _fip(stack, sid2, {"floating_network_id": EXT})
    assert st == 409 and "did not make" in r["errors"][0]["detail"], r


def test_a_full_quota_is_413_and_a_create_with_no_answer_is_looked_up(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    neutron["answers"]["POST"] = (409, {"NeutronError": {"type": "OverQuota", "message": "Quota exceeded for resources: "
                                                                                       "['floatingip']."}})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 413, r

    def no_answer(ctx):
        neutron["answers"]["GET"] = (200, {"floatingips": [{**FIP, "description": f"sandredu sandbox {sid}"}]})
        raise TimeoutError("read timed out")

    neutron["answers"]["POST"] = no_answer
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 201 and r["floating_ip"]["id"] == FIP["id"], r


def test_a_rollback_that_fails_leaves_the_id_on_the_row_for_the_reconciler(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    made = neutron["answers"]["POST"]

    def racing(ctx):
        db.sandbox_update(context.get_admin_context(), sid, {"status": "error"})   # it went meanwhile
        return made

    neutron["answers"]["POST"] = racing
    neutron["answers"]["DELETE"] = (503, {"NeutronError": {"message": "busy"}})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 409, r
    row = db.sandbox_get(context.get_admin_context(), sid, include_deleted=True)
    assert row["floating_ip_id"] == FIP["id"] and row["floating_ip_keep"] is False


def test_the_purge_keeps_a_deleted_row_that_still_holds_a_floating_ip(stack, neutron):
    import datetime
    sid = _sandbox_on_own_network(stack)
    ctx = context.get_admin_context()
    old = datetime.datetime(2026, 1, 1)
    db.sandbox_update(ctx, sid, {"status": "deleted", "deleted_at": old, "floating_ip_id": FIP["id"]})
    db.purge(ctx, before=datetime.datetime(2026, 6, 1))
    assert db.sandbox_get(ctx, sid, include_deleted=True)["floating_ip_id"] == FIP["id"]
    db.sandbox_update(ctx, sid, {"floating_ip_id": None})
    db.purge(ctx, before=datetime.datetime(2026, 6, 1))
    with pytest.raises(Exception):
        db.sandbox_get(ctx, sid, include_deleted=True)


# -- the review of a88dd73 --------------------------------------------------------------------------------------------
def _ours(sid):
    return {**FIP, "description": f"sandredu sandbox {sid}"}


def test_a_floating_ip_another_request_recorded_is_never_deleted_or_unkept_by_a_failed_record(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    ctx = context.get_admin_context()

    def concurrent(ctx_):
        # request A recorded it with keep_on_delete and answered it; then the sandbox went (its host reported it gone)
        db.sandbox_update(ctx, sid, {"floating_ip_id": FIP["id"], "floating_ip_address": FIP["floating_ip_address"],
                                     "floating_ip_keep": True})
        db.sandbox_update(ctx, sid, {"status": "error"})
        return (200, {"floatingips": [_ours(sid)]})

    neutron["answers"]["GET"] = concurrent
    st, r = _fip(stack, sid, {"floating_network_id": EXT})          # request B, without keep, found it
    assert st == 409, r
    assert [c[0] for c in neutron["calls"]] == ["GET"]                # no DELETE of A's floating IP
    row = db.sandbox_get(ctx, sid, include_deleted=True)
    assert row["floating_ip_id"] == FIP["id"] and row["floating_ip_keep"] is True


def test_the_request_that_made_it_never_deletes_it_once_another_recorded_and_answered_it(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    ctx = context.get_admin_context()
    made = neutron["answers"]["POST"]

    def made_then_recorded_by_another(ctx_):
        # this request's POST made X; request A found X on the port, recorded it with keep_on_delete and answered it
        # (redu named it); then the sandbox went before this request recorded
        db.sandbox_update(ctx, sid, {"floating_ip_id": FIP["id"], "floating_ip_address": FIP["floating_ip_address"],
                                     "floating_ip_keep": True})
        db.sandbox_update(ctx, sid, {"status": "error"})
        return made

    neutron["answers"]["POST"] = made_then_recorded_by_another
    st, r = _fip(stack, sid, {"floating_network_id": EXT, "keep_on_delete": True})
    assert st == 409, r
    assert "DELETE" not in [c[0] for c in neutron["calls"]]          # never deleted under A's caller
    row = db.sandbox_get(ctx, sid, include_deleted=True)
    assert row["floating_ip_id"] == FIP["id"] and row["floating_ip_keep"] is True


def test_a_request_without_keep_never_lowers_one_asked_with_it(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    ctx = context.get_admin_context()

    def concurrent(ctx_):
        db.sandbox_update(ctx, sid, {"floating_ip_id": FIP["id"], "floating_ip_address": FIP["floating_ip_address"],
                                     "floating_ip_keep": True})
        return (200, {"floatingips": [_ours(sid)]})

    neutron["answers"]["GET"] = concurrent
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 200 and r["floating_ip"]["keep_on_delete"] is True, r
    assert db.sandbox_get(ctx, sid)["floating_ip_keep"] is True


def test_a_rollback_delete_that_raises_leaves_the_id_for_the_reconciler(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    made = neutron["answers"]["POST"]

    def racing(ctx_):
        db.sandbox_update(context.get_admin_context(), sid, {"status": "error"})
        return made

    def no_answer(ctx_):
        raise TimeoutError("connect timed out")

    neutron["answers"]["POST"] = racing
    neutron["answers"]["DELETE"] = no_answer
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 409, r
    row = db.sandbox_get(context.get_admin_context(), sid, include_deleted=True)
    assert row["floating_ip_id"] == FIP["id"] and row["floating_ip_keep"] is False


def test_the_conductor_keeps_an_id_written_while_it_deleted(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"status": "deleting"})
    read_at_start = db.sandbox_get(ctx, sid, include_deleted=True)   # no floating IP yet
    db.sandbox_floating_leftover(ctx, sid, FIP["id"])                # an API rollback wrote one meanwhile
    stack["conductor"]._finish_delete(ctx, read_at_start)
    assert db.sandbox_get(ctx, sid, include_deleted=True)["floating_ip_id"] == FIP["id"]
    stack["conductor"].reconcile(ctx)
    assert neutron["deleted"] == [FIP["id"]]
    assert db.sandbox_get(ctx, sid, include_deleted=True)["floating_ip_id"] is None


def test_the_floating_ip_is_handled_before_the_sandbox_is_destroyed(stack, neutron, monkeypatch):
    sid = _sandbox_on_own_network(stack)
    st, r = _fip(stack, sid, {"floating_network_id": EXT, "keep_on_delete": True})
    order = []
    real_destroy = stack["conductor"].agent.destroy
    monkeypatch.setattr(network_mod.Neutron, "disassociate_floatingip", lambda self, f: order.append("detach"))
    monkeypatch.setattr(stack["conductor"].agent, "destroy",
                        lambda *a, **kw: (order.append("destroy"), real_destroy(*a, **kw))[1], raising=False)
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st in (202, 204), r
    assert order[:2] == ["detach", "destroy"], order


def test_overquota_or_a_5xx_with_one_made_at_the_same_moment_answers_it(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    gets = {"n": 0}

    def second_finds_it(ctx_):
        gets["n"] += 1
        return (200, {"floatingips": [_ours(sid)] if gets["n"] > 1 else []})

    neutron["answers"]["GET"] = second_finds_it
    neutron["answers"]["POST"] = (409, {"NeutronError": {"type": "OverQuota", "message": "Quota exceeded"}})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 200 and r["floating_ip"]["id"] == FIP["id"], r
    sid2 = _sandbox_on_own_network(stack)
    db.sandbox_update(context.get_admin_context(), sid2, {"port_id": "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d"})
    gets["n"] = 0
    neutron["answers"]["GET"] = lambda ctx_: (gets.__setitem__("n", gets["n"] + 1) or
                                              (200, {"floatingips": [_ours(sid2)] if gets["n"] > 1 else []}))
    neutron["answers"]["POST"] = (502, None)
    st, r = _fip(stack, sid2, {"floating_network_id": EXT})
    assert st == 201 and r["floating_ip"]["id"] == FIP["id"], r


def test_an_external_network_the_subnet_cannot_reach_is_409_with_neutrons_reason(stack, neutron):
    sid = _sandbox_on_own_network(stack)
    neutron["answers"]["POST"] = (404, {"NeutronError": {"type": "ExternalGatewayForFloatingIPNotFound",
                                                         "message": "External network x is not reachable from subnet y"}})
    st, r = _fip(stack, sid, {"floating_network_id": EXT})
    assert st == 409 and "not reachable" in r["errors"][0]["detail"], r

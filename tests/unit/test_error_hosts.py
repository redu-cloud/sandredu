"""Error texts that named sandredu's hosts to project members (proposal P30 in docs/decisions.md).

The first line of an error is what every caller reads: the API answers with it as `detail`, and a failed cold build's
`fault` is the error's class and that line (`_error_parts` in `sandredu/api/app.py`, `sandredu/common/faults.py`,
P28). Until 2026-11-14 that line named a sandredu host in these errors (found during P29's work): a call refused
because the sandbox's host stopped reporting (`AgentUnavailable`), a create no host could take (`NoValidHost`, four
texts), a resize its host had no room for (`Conflict`), a port Neutron could not bind (`HostMisconfigured`) and a
volume attach on a host without volume slots (`Invalid`). Now the host is on a later line of the message
(`SandreduException`'s `details`): the API logs it under the request id, a failed build keeps it in
`fault_details` for admins, and admins read a sandbox's `host` (P29). Admins get the same `detail` as members.

Every test here failed on 86af390, the code before (RUNLOG 2026-11-14)."""

import logging
import re

import pytest

from sandredu.agent import network
from sandredu.agent.rpcapi import AgentAPI
from sandredu.api import app as api_app
from sandredu.common import context, exception, faults
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.placement import client as pclient
from sandredu.seam import base as seam_base
from tests.unit.fakes import FakeEngine
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)
from tests.unit.test_elastic import _create, _resize, elastic  # noqa: F401  (fixture reused)
from tests.unit.test_faults import ADMIN, _failed_build, _seen, over_rpc
from tests.unit.test_host_down import _closed_port, _report_accepted, _rpc_app, _silence, _template_and_sandbox
from tests.unit.test_unsupported_setups import FakeAdapter
from tests.unit.test_volumes import VOL, cloud  # noqa: F401  (fixture reused)

HOST = "node1"          # the stack's only host


def _detail(body) -> str:
    return body["errors"][0]["detail"]


def _logged(caplog, *words) -> list:
    """The API's log records that carry every one of `words`, each on one line: oslo.log puts the request id before
    a record's first line only."""
    hits = [r for r in caplog.records if r.name == "sandredu.api.app" and all(w in r.getMessage() for w in words)]
    assert hits, [r.getMessage() for r in caplog.records]
    assert all("\n" not in r.getMessage() for r in hits), [r.getMessage() for r in hits]
    return hits


def _cold_template(stack):  # noqa: F811
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "g", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public",
                                                            "extra": {"warm": 0}}, roles=ADMIN)
    assert st == 201, body


# -- the mechanism ----------------------------------------------------------------------------------------------------

def test_the_answer_carries_the_first_line_and_the_log_the_rest(caplog):
    caplog.set_level(logging.INFO)
    e = exception.NoValidHost(reason="no room", details="host node7: full")
    assert str(e) == "No host can run this sandbox: no room\nhost node7: full"
    assert api_app._error_parts(e) == (503, "NoValidHost", "No host can run this sandbox: no room", None)
    [rec] = _logged(caplog, "No host can run this sandbox: no room", "host node7: full")
    assert rec.levelno == logging.WARNING
    caplog.clear()
    assert api_app._error_parts(exception.Conflict(reason="no room", details="host node7: full"))[2] == \
        "Conflict: no room"
    [rec] = _logged(caplog, "host node7")
    assert rec.levelno == logging.INFO                      # a 4xx: the caller's to fix or to wait for
    caplog.clear()
    assert api_app._error_parts(exception.Conflict(reason="taken"))[2] == "Conflict: taken"
    assert not caplog.records                               # one line: nothing more to log, as before


def test_later_lines_cross_rpc_and_reach_only_fault_details():
    err = over_rpc(exception.NoValidHost(reason="no room", details="host node7: full"))
    assert type(err).__name__ == "NoValidHost_Remote" and "host node7: full" in str(err)
    assert api_app._error_parts(err, log=False)[2] == "No host can run this sandbox: no room"
    fault, details = faults.split(faults.for_error(err))
    assert fault == "NoValidHost: No host can run this sandbox: no room"
    assert "host node7: full" in details and "Traceback" in details


# -- each site a member reaches ---------------------------------------------------------------------------------------

def test_a_silent_hosts_name_is_not_in_the_answer(stack, monkeypatch, caplog):  # noqa: F811
    """AgentAPI._check_up: a call to a sandbox whose host stopped reporting and whose agent does not answer."""
    CONF.set_override("data_path", "rpc", group="api")
    try:
        sid = _template_and_sandbox(stack)
        app, rpc = _rpc_app(stack, monkeypatch)
        _silence()
        rpc.dead = True
        caplog.set_level(logging.INFO)
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 503 and body["errors"][0]["title"] == "AgentUnavailable", body
        assert "has not reported for" in _detail(body) and HOST not in _detail(body), body
        assert _logged(caplog, f"host {HOST}", "host_down_after_s")
        # admins read the same answer (P30); the host is in the log and in the sandbox's `host` (P29)
        st, admin = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]}, roles=ADMIN)
        assert st == 503 and re.sub(r"\d+ s", "N s", _detail(admin)) == re.sub(r"\d+ s", "N s", _detail(body))
    finally:
        CONF.clear_override("data_path", group="api")


def test_a_silent_hosts_data_path_address_is_not_in_the_answer(stack, monkeypatch, caplog):  # noqa: F811
    """AgentAPI._check_up after the data path's refusal, which names the agent's address."""
    CONF.set_override("data_path", "direct", group="api")
    CONF.set_override("secret", "s" * 32, group="data_path")
    try:
        sid = _template_and_sandbox(stack)
        app, rpc = _rpc_app(stack, monkeypatch)
        port = _closed_port()
        _silence(data_url=f"http://127.0.0.1:{port}")
        rpc.dead = True
        caplog.set_level(logging.INFO)
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 503 and HOST not in _detail(body) and "127.0.0.1" not in _detail(body), body
        assert _logged(caplog, f"host {HOST}", "data path refused the connection", f"127.0.0.1:{port}")
    finally:
        CONF.clear_override("data_path", group="api")
        CONF.clear_override("secret", group="data_path")


def test_a_build_on_a_host_gone_silent_keeps_the_host_from_members(stack, monkeypatch):  # noqa: F811
    """The conductor's call to a host that stopped reporting after the cold create was placed on it: the fault's
    line is the error's first line; admins find the host in `fault_details`."""
    _silence()
    agent_api = AgentAPI()
    monkeypatch.setattr(agent_api, "_answers", lambda host, age: False)
    with pytest.raises(exception.AgentUnavailable) as e:
        agent_api._check_up(HOST)
    _report_accepted()                                      # placed while it still reported
    sid = _failed_build(stack, monkeypatch, e.value)
    member = _seen(stack, sid)
    assert HOST not in member["fault"] and "fault_details" not in member, member
    assert member["fault"].startswith("AgentUnavailable: The sandbox's host agent did not answer: its host has "
                                      "not reported for"), member
    assert f"host {HOST}" in _seen(stack, sid, roles=ADMIN)["fault_details"]


def test_the_hosts_placement_offered_are_not_in_the_answer(cloud, monkeypatch, caplog):  # noqa: F811
    """Scheduler.select: Placement offered only hosts with fewer volume slots than the create asks for."""
    monkeypatch.setattr(FakeEngine, "volume_slots", 0)      # node1, the only host Placement offers
    cloud["agent"].report()
    ctx = context.get_admin_context()
    db.host_upsert(ctx, "node2", {"engines": ["fake"], "capacity": {"volume_slots": {"fake": 2}}})
    db.host_update(ctx, "node2", {"disabled": True})        # its slots let the API's check through
    caplog.set_level(logging.INFO)
    st, body = call(cloud["app"], "POST", "/v1/sandboxes", {"template": "g", "volumes": [{"id": VOL}]})
    assert st == 503 and HOST not in _detail(body), body
    assert "only hosts this create cannot use (fewer than 1 volume slot(s) for fake)" in _detail(body), body
    assert _logged(caplog, f"offered: {HOST}")


def test_the_hosts_a_seam_passed_over_are_not_in_the_answer(stack, monkeypatch, caplog):  # noqa: F811
    """Scheduler.select: the decision seam chose none of the hosts Placement offered (a remote seam's reason may
    name hosts too)."""
    _cold_template(stack)
    monkeypatch.setattr(stack["conductor"].seam, "place", lambda *a, **kw: seam_base.PlaceDecision(
        hosts=["node9"], reason=f"{HOST} is too busy"))
    caplog.set_level(logging.INFO)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 503 and HOST not in _detail(body) and "node9" not in _detail(body), body
    assert "the decision seam chose none of the hosts Placement offered" in _detail(body), body
    assert _logged(caplog, f"offered: {HOST}", "node9", "too busy")


def test_the_hosts_placement_refused_are_not_in_the_answer(stack, monkeypatch, caplog):  # noqa: F811
    """ConductorManager._allocate: Placement refused the allocation on every host it offered."""
    _cold_template(stack)

    def refuse(consumer, *a, **kw):
        raise pclient.PlacementError(f'allocate {consumer}: 409 {{"errors": [{{"detail": "Unable to allocate '
                                     'inventory"}]}')

    monkeypatch.setattr(stack["conductor"].placement, "put_allocations", refuse)
    caplog.set_level(logging.INFO)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 503 and HOST not in _detail(body) and "Unable to allocate" not in _detail(body), body
    assert "Placement refused the allocation on each of the 1 host(s) it offered" in _detail(body), body
    assert _logged(caplog, f"{HOST}: allocate", "Unable to allocate")


def test_a_build_on_a_host_without_the_engine_names_no_host_to_members(stack, monkeypatch, caplog):  # noqa: F811
    """AgentManager._start_vm: a cold create placed from the host's last report, after its engines changed."""
    _cold_template(stack)
    agent = stack["agent"]
    monkeypatch.setattr(agent, "engines", {"other": agent.engines["fake"]})      # not reported yet
    monkeypatch.setattr(agent, "destroy", lambda *a, **kw: None)                 # off the conductor's thread
    caplog.set_level(logging.INFO)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 503 and HOST not in _detail(body), body
    assert "engine fake is not enabled on the host this sandbox was placed on" in _detail(body), body
    assert _logged(caplog, f"host {HOST} runs other")
    [row] = db.sandbox_list(context.get_admin_context(), project_id="p1", statuses=["error"])
    member = _seen(stack, row["id"])
    assert member["fault"] == ("NoValidHost: No host can run this sandbox: engine fake is not enabled on the host "
                               "this sandbox was placed on") and "fault_details" not in member, member
    assert f"host {HOST} runs other" in _seen(stack, row["id"], roles=ADMIN)["fault_details"]


def test_a_resize_its_host_has_no_room_for_names_no_host(elastic, caplog):  # noqa: F811
    """ConductorManager.resize_allocation: Placement has no room for the growth on the sandbox's host."""
    sid = _create(elastic)
    elastic["fp"].allocs["filler"] = {"allocations": {"root-1": {"MEMORY_MB": 7000}}, "project": "x", "user": "y",
                                      "gen": 1, "type": "INSTANCE"}
    caplog.set_level(logging.INFO)
    st, body = _resize(elastic, sid, memory_mb=2048)
    assert st == 409 and HOST not in _detail(body), body
    assert _detail(body) == f"Conflict: 1 vCPUs and 2048 MiB do not fit on the host sandbox {sid} runs on", body
    assert all(r.levelno == logging.INFO for r in _logged(caplog, f"host {HOST}: allocate"))
    st, admin = call(elastic["app"], "POST", f"/v1/sandboxes/{sid}/action",
                     {"action": "resize", "memory_mb": 2048}, roles=ADMIN)
    assert st == 409 and _detail(admin) == _detail(body), admin


@pytest.mark.parametrize("vif", ["binding_failed", "unbound"])
def test_a_port_neutron_could_not_bind_names_no_host_on_its_first_line(vif):
    """Neutron.create_port, on a cold build's path: its fault and answer carry the first line."""
    with pytest.raises(exception.HostMisconfigured) as e:
        network.Neutron(adapter=FakeAdapter(vif=vif)).create_port("net1", "proj", "sbx", "node9")
    first, _, rest = str(e.value).partition("\n")
    assert "node9" not in first, first
    assert first == ("The sandbox host is not set up for sandredu: Neutron could not bind port p1 to the sandbox's "
                     f"host (binding:vif_type {vif})")
    assert rest.startswith("host node9: it must be an OVN chassis of that name, with Neutron on ML2/OVN")


def test_the_owners_port_neutron_could_not_bind_names_no_host_on_its_first_line():
    """Neutron.bind_user_port: the owner's own port, given at create."""
    class Adapter:
        def put(self, url, json=None, raise_exc=False):
            vif = "binding_failed" if json["port"].get("binding:host_id") else None
            return type("R", (), {"status_code": 200, "text": "",
                                  "json": lambda s: {"port": {"id": "up1", "binding:vif_type": vif}}})()

    with pytest.raises(exception.HostMisconfigured) as e:
        network.Neutron(adapter=Adapter()).bind_user_port("up1", "sbx-5", "node9")
    first, _, rest = str(e.value).partition("\n")
    assert "node9" not in first, first
    assert first == ("The sandbox host is not set up for sandredu: Neutron could not bind port up1 to the sandbox's "
                     "host (binding:vif_type binding_failed)")
    assert rest.startswith("host node9: it must be an OVN chassis of that name")


def test_a_volume_attach_on_a_host_without_slots_names_no_host(cloud, monkeypatch, caplog):  # noqa: F811
    """API.volume_attach: the sandbox's host has no volume slots for its engine."""
    st, body = call(cloud["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    monkeypatch.setattr(FakeEngine, "volume_slots", 0)
    cloud["agent"].report()
    caplog.set_level(logging.INFO)
    st, out = call(cloud["app"], "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL})
    assert st == 400 and HOST not in _detail(out), out
    assert "cannot have volumes on the host this sandbox runs on" in _detail(out), out
    assert _logged(caplog, f"host {HOST}: [fake] volume_slots is 0")
    st, admin = call(cloud["app"], "POST", f"/v1/sandboxes/{sid}/volumes", {"id": VOL}, roles=ADMIN)
    assert st == 400 and _detail(admin) == _detail(out), admin


# -- a site no member reaches -------------------------------------------------------------------------------------------

def test_a_disk_growth_that_does_not_fit_names_the_host_on_a_later_line(stack, monkeypatch):  # noqa: F811
    """ConductorManager.grow_disk_allocation: the API takes the cold path on this error and logs it, so no member
    reads it (code: `API.sandbox_create`); every NoValidHost keeps hosts off its first line all the same."""
    _cold_template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201, body

    def refuse(*a, **kw):
        raise pclient.PlacementError("allocate: 409 no room")

    monkeypatch.setattr(stack["conductor"].placement, "put_allocations", refuse)
    with pytest.raises(exception.NoValidHost) as e:
        stack["conductor"].grow_disk_allocation(context.get_admin_context(), body["sandbox"]["id"], 50)
    first, _, rest = str(e.value).partition("\n")
    assert HOST not in first, first
    assert first == "No host can run this sandbox: 50 GB of disk does not fit on the sandbox's host"
    assert rest == f"host {HOST}: allocate: 409 no room"

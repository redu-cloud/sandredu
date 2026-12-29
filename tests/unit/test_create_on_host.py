"""An admin's create that names its host (`host` of a create, of a start from a snapshot and of a fork): a host is tried so
before it takes anybody's sandboxes, and a snapshot's copy is started where it is. There or nowhere, disabled or not, and
only with the policy's word."""

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call
from tests.unit.test_multi_host import two_hosts  # noqa: F401  (a fixture)
from tests.unit.test_place_by_cpu import _cpu
from tests.unit.test_snapshot_copies import ADMIN, _copy, _down, _full, _other, _rows, _snapshot, _start, hosts  # noqa: F401
from tests.unit.test_warm_networks_claim import wstack  # noqa: F401  (a fixture)
from tests.unit.test_warm_networks_preplugged import (NET, _first_on_network, _preplugged, _wait_preplugged, neutron,  # noqa: F401
                                                      pstack, stack)

MEMBER = "member,reader"


def _ctx():
    return context.get_admin_context()


def _make(h, roles=ADMIN, **body):
    """(status, answer, its row) of a create."""
    st, r = call(h["app"], "POST", "/v1/sandboxes", body, roles=roles)
    return st, r, db.sandbox_get(_ctx(), r["sandbox"]["id"]) if st == 201 else None


def _live():
    return {s["id"] for s in db.sandbox_list(_ctx(), statuses=["building", "running", "paused", "error"])}


def _warm():
    return {s["id"] for s in db.sandbox_list(_ctx(), statuses=["warm"], include_warm=True)}


def _snapshots():
    return {s["id"] for s in db.snapshot_list(_ctx(), statuses=["creating", "available", "deleting", "deleted", "error"])}


@pytest.mark.parametrize("by_cpu", [False, True])
def test_an_admin_tries_a_disabled_host_and_nobody_elses_sandbox_goes_there(hosts, by_cpu):  # noqa: F811
    CONF.set_override("place_by_cpu", by_cpu, group="seam")
    _cpu(hosts, node1={"busy": 1.0}, node2={"busy": 12.0})         # node2 lacks the CPU too
    _full(hosts, "node2")
    warm = _warm()
    st, r, sb = _make(hosts, template="node", host="node2")
    assert st == 201 and sb["host"] == "node2" and sb["status"] == "running", r
    t = r["sandbox"]["timings"]
    assert (t["path"], t["cold_reason"]) == ("cold", "host")       # no warm VM is taken for it, wherever it is
    assert _warm() == warm
    st, r, sb = _make(hosts, roles=MEMBER, template="node", vcpus=2)       # a size no warm VM has
    assert st == 201 and sb["host"] == "node1", r
    assert next(h for h in db.host_list(_ctx()) if h["name"] == "node2")["disabled"]       # as it was
    st, r, sb = _make(hosts, template="node", host="node1")        # an enabled one
    assert st == 201 and sb["host"] == "node1" and r["sandbox"]["timings"]["cold_reason"] == "host", r


def test_only_the_policy_lets_a_caller_name_a_host(hosts):  # noqa: F811
    s = _snapshot(hosts)
    parent, here = s["sandbox_id"], s["host"]
    live, warm = _live(), _warm()
    assert _make(hosts, roles=MEMBER, template="node", host="node1")[0] == 403
    assert _make(hosts, roles=MEMBER, template="node", host="no-such-host")[0] == 403      # nor learns which there are
    assert _make(hosts, roles=MEMBER, snapshot=s["id"], host=here)[0] == 403
    snaps = _snapshots()
    st, r = call(hosts["app"], "POST", f"/v1/sandboxes/{parent}/action", {"action": "fork", "host": here})
    assert st == 403, r
    assert _snapshots() == snaps                                   # refused before it took one
    assert (_live(), _warm()) == (live, warm)


@pytest.mark.parametrize("name,status", [("no-such-host", 404), (7, 400), (["node1"], 400), ("", 404)])
def test_a_host_that_is_none(hosts, name, status):  # noqa: F811
    live, warm = _live(), _warm()
    st, r, _ = _make(hosts, template="node", host=name)
    assert st == status, r
    assert (_live(), _warm()) == (live, warm)


def test_a_host_is_the_one_the_database_found(hosts, monkeypatch):  # noqa: F811
    real = db.host_get                                             # MariaDB finds node2 for NODE2 too
    monkeypatch.setattr(db, "host_get", lambda ctx, name: real(ctx, name.lower()))
    st, r, sb = _make(hosts, template="node", host="NODE2")
    assert st == 201 and sb["host"] == "node2", r


def test_a_host_that_is_down_takes_none_and_no_other_does_instead(hosts):  # noqa: F811
    live, warm = _live(), _warm()
    _down(hosts, "node2")
    st, r, _ = _make(hosts, template="node", host="node2")
    assert st == 503, r
    assert (_live(), _warm()) == (live, warm)


def test_a_snapshot_starts_on_the_named_host_when_its_files_are_there(hosts):  # noqa: F811
    CONF.set_override("place_by_cpu", False, group="seam")
    s = _snapshot(hosts)
    here, there = s["host"], _other(s["host"])
    live = _live()
    st, r, _ = _make(hosts, snapshot=s["id"], host=there)          # no copy yet
    assert st == 503 and _live() == live, r
    assert _copy(hosts) == 1
    _full(hosts, there)                                            # tried while no other start goes there
    assert _start(hosts, s["id"])[2] == here
    st, r, sb = _make(hosts, snapshot=s["id"], host=there)
    assert st == 201 and sb["host"] == there, r
    _full(hosts, there, False)
    _full(hosts, here)
    st, r, sb = _make(hosts, snapshot=s["id"], host=here)
    assert st == 201 and sb["host"] == here, r


def test_a_copy_that_does_not_start_is_said_and_no_other_host_does_it(hosts, monkeypatch):  # noqa: F811
    s = _snapshot(hosts)
    assert _copy(hosts) == 1
    there, live = _other(s["host"]), _live()
    monkeypatch.setattr(hosts["agents"][there].engines["fake"], "starts", lambda snap: False)
    for by_cpu in (False, True):
        CONF.set_override("place_by_cpu", by_cpu, group="seam")
        st, r, _ = _make(hosts, snapshot=s["id"], host=there)
        assert st == 503 and _live() == live, r
    assert _rows(s["id"])[there]["status"] in ("ready", "failed")


def test_a_fork_on_a_disabled_host_when_an_admin_names_it(hosts):  # noqa: F811
    s = _snapshot(hosts)
    parent, here = s["sandbox_id"], s["host"]
    _full(hosts, here)
    path = f"/v1/sandboxes/{parent}/action"
    assert call(hosts["app"], "POST", path, {"action": "fork"}, roles=ADMIN)[0] == 503
    st, r = call(hosts["app"], "POST", path, {"action": "fork", "host": here}, roles=ADMIN)
    assert st == 201 and db.sandbox_get(_ctx(), r["sandbox"]["id"])["host"] == here, r


def test_a_conductor_that_does_not_know_it_builds_nothing_that_stays(hosts, monkeypatch):  # noqa: F811
    conductor, live = hosts["app"].conductor, _live()
    real = conductor.create_sandbox
    monkeypatch.setattr(conductor, "create_sandbox", lambda ctx, request, **kw: real(
        ctx, {k: v for k, v in request.items() if k != "host"}, **kw))
    _full(hosts, "node2")
    st, r, _ = _make(hosts, template="node", host="node2")
    assert st >= 500 and "on the host it names" in str(r) and _live() == live, r
    assert _make(hosts, template="node", vcpus=2)[0] == 201        # one that names none is answered as before


def test_a_warm_vm_on_the_projects_network_is_not_taken_for_it(pstack):  # noqa: F811
    app = pstack["app"]
    _first_on_network(app)
    assert pstack["conductor"].plan_warm()["created"] >= 2
    there = {r["id"] for r in _wait_preplugged(2)}
    st, r = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"],
                                                "host": "node1"}, roles=ADMIN)
    assert st == 201 and r["sandbox"]["timings"]["cold_reason"] == "host", r
    assert there <= {v["id"] for v in _preplugged()}

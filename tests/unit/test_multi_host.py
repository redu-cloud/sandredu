"""Two sandbox hosts in one control plane (issue #14 until a live multi-host run): warm sets on both, a drained
host gets no new sandboxes and loses its warm VMs, cold creates are placed where Placement has room, and each
host's agent destroys its own sandboxes."""

import pytest

from sandredu.agent.manager import AgentManager
from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.conductor.manager import ConductorManager
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.placement import client as pclient
from tests.unit.fake_placement import FakePlacement
from tests.unit.fakes import DirectAgentAPI, DirectConductorAPI, FakeEngine
from tests.unit.test_api_flow import call, wait_warm


@pytest.fixture
def two_hosts(tmp_path):
    CONF.set_override("shim_mode", "inline", group="agent")
    CONF.set_override("warm_per_template", 2, group="seam")
    fp = FakePlacement()
    fp.add_root("node1", "root-1", {"VCPU": 8, "MEMORY_MB": 8192, "DISK_GB": 100})
    fp.add_root("node2", "root-2", {"VCPU": 8, "MEMORY_MB": 4096, "DISK_GB": 100})
    placement = pclient.PlacementClient(adapter=fp)
    agents = {}
    agent_api = DirectAgentAPI(agents)
    conductor = ConductorManager(host="ctl", placement=placement, agent=agent_api, service_project_id="svc",
                                 service_user_id="sandredu")
    conductor_api = DirectConductorAPI(conductor)
    short = CONF.state_path                            # the conftest's short directory: Unix socket paths
    for name in ("node1", "node2"):
        CONF.set_override("state_path", f"{short}/{name}")
        agents[name] = AgentManager(host=name, placement=placement, conductor=conductor_api,
                                    engines={"fake": FakeEngine()})
        agents[name].report()
    tdir = tmp_path / "tpl"
    tdir.mkdir()
    for f in ("rootfs.ext4", "scratch.ext4", "vmlinux"):
        (tdir / f).write_text("x")
    app = api_app.API(conductor=conductor_api, agent=agent_api)
    app._after_answer = lambda fn, *args, **kw: fn(*args)
    yield {"app": app, "conductor": conductor, "agents": agents, "tdir": tdir}
    app.drain()
    for a in agents.values():
        a.drain()


def _hosts_of(rows):
    return sorted({r["host"] for r in rows})


def _host(app, sid):
    """The sandbox's host, which the API gives admins only (P29)."""
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}", roles="admin,member,reader")
    assert st == 200, body
    return body["sandbox"]["host"]


def _settle(ctx, timeout=10):
    # warm builds run in the agents' threads; SQLite takes one writer at a time, so let them finish first
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not db.sandbox_list(ctx, statuses=["building"], include_warm=True):
            return
        time.sleep(0.01)
    raise AssertionError("warm builds did not finish")


def test_two_hosts_warm_drain_cold_and_delete(two_hosts):
    app, c, agents = two_hosts["app"], two_hosts["conductor"], two_hosts["agents"]
    ctx = context.get_admin_context()
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                   "local_path": str(two_hosts["tdir"]), "vcpus": 1,
                                                   "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    assert c.plan_warm()["created"] == 4                           # 2 per template on each host
    warm = wait_warm(4)
    assert _hosts_of(warm) == ["node1", "node2"]

    # creates take warm VMs; each sandbox's commands go to the agent of its own host
    made = []
    for _ in range(3):
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
        made.append(body["sandbox"])
        st, r = call(app, "POST", f"/v1/sandboxes/{made[-1]['id']}/exec", {"argv": ["echo", "hi"]})
        assert st == 200 and r["stdout"] == "hi\n"

    # drain node1: its warm VMs go with the next plan, and new sandboxes land on node2 only
    st, body = call(app, "PATCH", "/v1/hosts/node1", {"disabled": True}, roles="admin")
    assert st == 200
    c.plan_warm()
    _settle(ctx)
    left = db.sandbox_list(ctx, statuses=["warm"], include_warm=True)
    assert left and _hosts_of(left) == ["node2"]
    for _ in range(2):
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
        assert st == 201 and _host(app, body["sandbox"]["id"]) == "node2", body
        made.append(body["sandbox"])
        _settle(ctx)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "vcpus": 2})     # cold: another size
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    assert _host(app, body["sandbox"]["id"]) == "node2", body
    made.append(body["sandbox"])

    # node2 has 4096 MiB: cold creates past its room find no host while node1 is drained
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "memory_mb": 4096})
    assert st == 503 and body["errors"][0]["title"] == "NoValidHost", body

    # deletes reach the agent of the sandbox's host; node1's running sandboxes stayed through the drain
    for sb in made:
        host = _host(app, sb["id"])
        assert sb["id"] in agents[host].shims.clients, host                   # its host holds its owner process
    for sb in made:
        assert call(app, "DELETE", f"/v1/sandboxes/{sb['id']}")[0] == 204
    ids = {sb["id"] for sb in made}
    for name, agent in agents.items():
        assert not ids & set(agent.shims.clients), name           # each host's agent destroyed its own
    st, hosts = call(app, "GET", "/v1/hosts", roles="admin")
    by_name = {h["name"]: h for h in hosts["hosts"]}
    assert by_name["node1"]["disabled"] is True and by_name["node1"]["sandboxes"] == 0
    assert by_name["node2"]["sandboxes"] == 0

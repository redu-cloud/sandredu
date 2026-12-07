"""The agent's Neutron port pool for cold creates (no root, no Neutron: a fake client)."""

import time

from sandredu.agent.network import PortPool


class FakeNeutron:
    def __init__(self, existing=()):
        self.created = []
        self.deleted = []
        self.existing = list(existing)

    def create_port(self, network_id, project_id, sandbox_id, host, device_owner=None):
        p = {"id": f"p{len(self.created)}", "network_id": network_id, "device_owner": device_owner,
             "binding:host_id": host}
        self.created.append(p)
        return p

    def list_ports(self, **filters):
        return [p for p in self.existing if p["device_owner"] == filters["device_owner"]]

    def delete_port(self, port_id):
        self.deleted.append(port_id)

    sg_ids = []
    updated = []

    def security_group_ids(self):
        return list(self.sg_ids)

    def update_port(self, port_id, values):
        self.updated.append((port_id, values))
        return {"id": port_id, **values}


def test_fill_take_refill():
    n = FakeNeutron()
    pool = PortPool(n, "h1", 2)
    assert pool.fill("net") == 2 and pool.count("net") == 2
    assert pool.fill("net") == 0                                  # full
    p = pool.take("net")
    assert p["device_owner"] == PortPool.OWNER and pool.count("net") == 1
    assert pool.take("other") is None                             # only the network it was filled for
    pool.fill_async("net")
    deadline = time.time() + 5
    while pool.count("net") < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert pool.count("net") == 2 and len(n.created) == 3


def test_adopt_keeps_size_skips_in_use_and_deletes_extras():
    existing = [{"id": f"x{i}", "network_id": "net", "device_owner": PortPool.OWNER} for i in range(4)]
    n = FakeNeutron(existing)
    pool = PortPool(n, "h1", 2)
    out = pool.adopt(in_use={"x0"})                               # x0 was taken before a restart
    assert out == {"adopted": 2, "deleted": 1, "waiting": 0}
    assert [pool.take("net")["id"], pool.take("net")["id"]] == ["x1", "x2"] and n.deleted == ["x3"]


def test_ports_on_the_sandbox_network_get_the_configured_security_groups(monkeypatch):
    # ports sandredu creates in its own project on the shared network used the service project's default group,
    # which lets every member reach every other one (issue #5)
    from sandredu.agent.network import Neutron
    from sandredu.conf import CONF

    posted = []

    class R:
        def __init__(self, status, body):
            self.status_code, self._b = status, body

        def json(self):
            return self._b

    class A:
        class session:
            @staticmethod
            def get_project_id(auth=None):
                return "svc"
        auth = None

        @staticmethod
        def get(path, params=None, raise_exc=False):
            if path.startswith("/v2.0/subnets?"):                  # the network's IPv4 subnet, asked once
                return R(200, {"subnets": [{"id": "s4"}]})
            assert params == {"name": "sandredu-sandboxes", "project_id": "svc"}
            return R(200, {"security_groups": [{"id": "sg-1"}]})

        @staticmethod
        def post(path, json=None, raise_exc=False):
            posted.append(json["port"])
            return R(201, {"port": {"id": "p", **json["port"]}})

    CONF.set_override("security_groups", ["sandredu-sandboxes", "0b9b1f0e-0c6a-4b5f-9f43-6f1e3c2b9a10"],
                      group="neutron")
    try:
        n = Neutron(adapter=A)
        n.create_port("net", None, "s1", "h")                 # warm VM or pool port: service project
        n.create_port("net", "tenant", "s2", "h")             # a tenant's own network: its own groups
    finally:
        CONF.clear_override("security_groups", group="neutron")
    assert posted[0]["security_groups"] == ["sg-1", "0b9b1f0e-0c6a-4b5f-9f43-6f1e3c2b9a10"]
    assert "security_groups" not in posted[1]
    assert posted[0]["fixed_ips"] == posted[1]["fixed_ips"] == [{"subnet_id": "s4"}]


def test_adopted_pool_ports_get_the_configured_groups():
    n = FakeNeutron(existing=[{"id": "old", "network_id": "net", "device_owner": PortPool.OWNER,
                               "security_groups": ["default-sg"]}])
    n.sg_ids = ["sg-1"]
    pool = PortPool(n, "h1", 2)
    assert pool.adopt(set())["adopted"] == 1
    assert n.updated == [("old", {"security_groups": ["sg-1"]})]


def test_cleanup_finds_the_port_after_an_agent_restart(monkeypatch):
    # the agent keeps port ids in memory only: after a restart, a delete left the port in Neutron (issue #3)
    import sandredu.agent.network as netmod

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: None)
    n = FakeNeutron(existing=[{"id": "p-of-s1", "network_id": "net", "device_owner": "sandredu:sandbox",
                               "device_id": "s1"}])

    def list_ports(**filters):
        return [p for p in n.existing if all(p.get(k) == v for k, v in filters.items())]

    n.list_ports = list_ports
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=0)
    mgr.cleanup("s1", None)
    assert n.deleted == ["p-of-s1"]
    mgr.cleanup("s2", None)                     # a sandbox without a port: nothing to delete
    assert n.deleted == ["p-of-s1"]


def _wait(cond, timeout=5):
    deadline = time.time() + timeout
    while not cond() and time.time() < deadline:
        time.sleep(0.01)
    return cond()


def test_a_deleted_sandboxs_port_goes_back_into_the_pool(monkeypatch):
    # a Neutron delete now and a create for the next cold create cost 1.27 s median under the 2025.1 soak
    import sandredu.agent.network as netmod

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: None)
    n = FakeNeutron()
    n.updated = []
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=2)
    mgr.cleanup("s1", "port-1", recycle_network="net")          # room in the pool: renamed, then pooled
    assert _wait(lambda: mgr.pool.count("net") == 1)
    assert n.deleted == [] and n.updated[0][0] == "port-1"
    assert n.updated[0][1]["device_owner"] == netmod.PortPool.OWNER and n.updated[0][1]["device_id"] == ""
    assert mgr.pool.take("net")["id"] == "port-1"

    mgr.pool.fill("net")                                        # full again (2 new ports)
    # returned ports may take the pool to twice its size: at its size it was nearly always full when a port came
    # back (each warm fill takes one and refills at once), so ports were deleted and created again
    mgr.cleanup("s2", "port-2", recycle_network="net")
    mgr.cleanup("s3", "port-3", recycle_network="net")
    assert _wait(lambda: mgr.pool.count("net") == 4) and n.deleted == []
    assert mgr.pool.fill("net") == 0                            # above its size: no new ports
    mgr.cleanup("s4", "port-4", recycle_network="net")          # no room: deleted, off the delete's path
    assert _wait(lambda: n.deleted == ["port-4"])
    mgr.cleanup("s5", "port-5")                                 # not a shared-network port: deleted
    assert _wait(lambda: n.deleted == ["port-4", "port-5"])


def test_recycling_can_be_turned_off_and_a_failed_rename_deletes(monkeypatch):
    import sandredu.agent.network as netmod
    from sandredu.conf import CONF

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: None)
    n = FakeNeutron()
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=2)
    CONF.set_override("port_recycle", False, group="agent")
    try:
        mgr.cleanup("s1", "port-1", recycle_network="net")
    finally:
        CONF.clear_override("port_recycle", group="agent")
    assert _wait(lambda: n.deleted == ["port-1"])

    def broken_update(port_id, values):
        raise RuntimeError("neutron says no")

    n.update_port = broken_update
    mgr.cleanup("s2", "port-2", recycle_network="net")
    assert _wait(lambda: n.deleted == ["port-1", "port-2"]) and mgr.pool.count("net") == 0
    assert mgr.pool._returning.get("net") == 0


def test_cold_creates_on_the_shared_network_use_sandredus_project(monkeypatch):
    # a cold create made its port in the owner's project, whose default group lets that project's sandboxes reach
    # each other; warm and pool ports are sandredu's with [neutron] security_groups
    import sandredu.agent.network as netmod
    from sandredu.conf import CONF

    seen = []
    n = FakeNeutron()

    def create_port(network_id, project_id, sandbox_id, host, device_owner=None):
        seen.append(project_id)
        raise RuntimeError("stop here")                          # only the project matters for this test

    n.create_port = create_port
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=0)
    CONF.set_override("sandbox_network_id", "shared-net", group="neutron")
    try:
        for net in ("shared-net", "tenant-net"):
            try:
                mgr.prepare("s1", net, "tenant-project")
            except RuntimeError:
                pass
    finally:
        CONF.clear_override("sandbox_network_id", group="neutron")
    assert seen == [None, "tenant-project"]


def test_work_for_one_port_happens_in_order(monkeypatch):
    # a pool port is renamed to its sandbox in the background; a sandbox deleted at once had its port deleted before
    # that rename, which then failed with PortNotFound (22 times in the 2025.1 runs, RUNLOG 2026-11-07 13:06)
    import sandredu.agent.network as netmod

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: None)
    events = []
    n = FakeNeutron()

    def slow_update(port_id, values):
        time.sleep(0.2)
        events.append(("update", port_id, values.get("device_id")))
        return {"id": port_id, **values}

    n.update_port = slow_update
    n.delete_port = lambda pid: events.append(("delete", pid))
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=0)
    mgr.work.submit("port-1", lambda: mgr._rename_pool_port("port-1", "sb-1"))     # as prepare queues it
    t0 = time.monotonic()
    mgr.cleanup("sb-1", "port-1")                                                  # deleted right after
    assert time.monotonic() - t0 < 0.1                                             # not on the delete's path
    assert _wait(lambda: len(events) == 2)
    assert events == [("update", "port-1", "sb-1"), ("delete", "port-1")]
    assert mgr.work.pending() == 0


def test_a_failed_port_lookup_raises_so_the_agent_tries_again(monkeypatch):
    # eighth review: a lookup that failed was taken for "no port", the cleanup counted as done, and the port stayed
    # until the next agent start
    import pytest

    import sandredu.agent.network as netmod

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: None)
    n = FakeNeutron()

    def down(**filters):
        raise RuntimeError("neutron did not answer")

    n.list_ports = down
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=0)
    with pytest.raises(RuntimeError):
        mgr.cleanup("s1", None)


def test_a_failed_port_delete_is_tried_again(monkeypatch):
    # a delete off the delete's path that failed was only logged
    import sandredu.agent.network as netmod

    monkeypatch.setattr(netmod, "sh", lambda *a, **kw: None)
    n = FakeNeutron()
    fails = [1]
    real_delete = n.delete_port

    def flaky(port_id):
        if fails:
            fails.pop()
            raise RuntimeError("neutron did not answer")
        real_delete(port_id)

    n.delete_port = flaky
    mgr = netmod.NetworkManager("h1", neutron=n, pool_size=0)
    monkeypatch.setattr(mgr, "DELETE_RETRY_S", 0.0)
    mgr.cleanup("s1", "port-1")
    assert _wait(lambda: "port-1" in mgr._failed_deletes)
    assert mgr.retry_failed_deletes() == 1
    assert _wait(lambda: n.deleted == ["port-1"]) and _wait(lambda: not mgr._failed_deletes)

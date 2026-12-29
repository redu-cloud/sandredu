"""Sandboxes in OpenStack networking: security groups and the owner's own port at create (checked as the caller),
the agent's handling of an owner's port (bound like Nova binds a server's, released and never deleted, on every
path that used to delete ports), the refusal of an empty shared-network group, and list filters and pagination."""

import datetime
import json
import urllib.parse

import pytest

from sandredu.agent import network
from sandredu.api import app as api_app
from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)

MEMBER = context.RequestContext(project_id="p1", user_id="alice", roles=["member", "reader"])
NET = "11111111-2222-3333-4444-555555555555"
SG1 = "aaaaaaaa-0000-0000-0000-000000000001"


@pytest.fixture
def neutron(monkeypatch):
    """Neutron as the caller sees it: path -> object; `_neutron_as_caller` answers None for anything else."""
    seen = {}

    def as_caller(ctx, path, key):
        return seen.get(path)

    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    CONF.set_override("sandbox_network_id", "shared-net", group="neutron")
    yield seen
    CONF.clear_override("sandbox_network_id", group="neutron")


def _by_name(name, project="p1"):
    return f"/v2.0/security-groups?{urllib.parse.urlencode({'name': name, 'project_id': project})}"


def test_security_groups_need_a_network_of_the_callers(neutron):
    for net in (None, "shared-net"):
        with pytest.raises(exception.Invalid, match="a network of yours"):
            api_app._network_request(MEMBER, {"security_groups": ["web"]}, net)
    with pytest.raises(exception.Invalid, match="list of security group names or ids"):
        api_app._network_request(MEMBER, {"security_groups": "web"}, NET)


def test_security_groups_are_resolved_as_the_caller(neutron):
    neutron[_by_name("web")] = [{"id": "sg-web"}]
    neutron[f"/v2.0/security-groups/{SG1}"] = {"id": SG1}
    assert api_app._network_request(MEMBER, {"security_groups": ["web", SG1]}, NET) == \
        (NET, {"security_groups": ["sg-web", SG1]})
    with pytest.raises(exception.NotFound, match="security group theirs not found"):
        api_app._network_request(MEMBER, {"security_groups": ["theirs"]}, NET)
    neutron[_by_name("twice")] = [{"id": "a"}, {"id": "b"}]
    with pytest.raises(exception.Conflict, match="2 security groups are named twice"):
        api_app._network_request(MEMBER, {"security_groups": ["twice"]}, NET)
    assert api_app._network_request(MEMBER, {}, NET) == (NET, None)        # nothing asked: Neutron is not asked


def _port(**kw):
    return {"id": "up1", "project_id": "p1", "network_id": NET, "device_id": "", "device_owner": "",
            "fixed_ips": [{"ip_address": "10.252.0.50"}], **kw}


def test_the_callers_port_is_checked_and_gives_the_network(neutron):
    neutron["/v2.0/ports/up1"] = _port()
    assert api_app._network_request(MEMBER, {"port_id": "up1"}, None) == (NET, {"port": {"id": "up1"}})
    assert api_app._network_request(MEMBER, {"port_id": "up1"}, NET)[0] == NET
    cases = [({"port_id": "up1", "security_groups": ["web"]}, None, exception.Invalid, "not both"),
             ({"port_id": "nope"}, None, exception.NotFound, "port nope not found"),
             ({"port_id": "up1"}, "other-net", exception.Invalid, "not on network_id other-net")]
    for body, net, err, msg in cases:
        with pytest.raises(err, match=msg):
            api_app._network_request(MEMBER, body, net)
    for port, err, msg in ((_port(project_id="p2"), exception.NotFound, "not found"),
                           (_port(device_owner="compute:nova", device_id="vm1"), exception.Conflict, "is in use"),
                           (_port(network_id="shared-net"), exception.Invalid, "cannot be given"),
                           (_port(fixed_ips=[{"ip_address": "fd00::5"}]), exception.Invalid, "no IPv4 address")):
        neutron["/v2.0/ports/up1"] = port
        with pytest.raises(err, match=msg):
            api_app._network_request(MEMBER, {"port_id": "up1"}, None)
    neutron["/v2.0/ports/up1"] = _port(project_id="p2")                  # an admin may give any project's port
    assert api_app._network_request(context.get_admin_context(), {"port_id": "up1"}, None)[0] == NET


def test_a_create_hands_the_request_to_the_agent_through_the_row(stack, neutron):  # noqa: F811
    app = stack["app"]
    neutron[f"/v2.0/networks/{NET}"] = {"id": NET, "project_id": "p1", "shared": False}
    neutron[_by_name("web")] = [{"id": "sg-web"}]
    neutron["/v2.0/ports/up1"] = _port()
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": NET, "security_groups": ["web"]})
    assert st == 201 and body["sandbox"]["network_id"] == NET, body
    row = db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])
    assert row["decision"]["network"] == {"security_groups": ["sg-web"]} and row["decision"]["path"] == "cold"
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "port_id": "up1"})
    assert st == 201 and body["sandbox"]["network_id"] == NET, body
    row = db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])
    assert row["decision"]["network"] == {"port": {"id": "up1"}}
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "security_groups": ["web"]})
    assert st == 400 and "a network of yours" in json.dumps(body)


def test_lists_filter_and_page_as_openstack_lists_do(stack):  # noqa: F811
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    ids = []
    for i, meta in enumerate(({"team": "a"}, {"team": "b"}, {"team": "a", "run": "7"}, {})):
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "name": f"s{i}", "metadata": meta})
        assert st == 201, body
        ids.append(body["sandbox"]["id"])
        db.sandbox_update(context.get_admin_context(), ids[i], {"created_at": db._now() + datetime.timedelta(seconds=i)})

    def listed(query):
        st, body = call(app, "GET", f"/v1/sandboxes?{query}")
        assert st == 200, body
        return [s["id"] for s in body["sandboxes"]], body.get("sandboxes_links")

    assert listed("metadata=team=a")[0] == [ids[0], ids[2]]
    assert listed("metadata=team=a&metadata=run=7")[0] == [ids[2]]
    assert listed("metadata=run")[0] == [ids[2]]
    assert listed("name=s1")[0] == [ids[1]]
    assert listed("status=running")[0] == ids and listed("status=error,paused")[0] == []
    assert listed("template=g")[0] == ids and listed("template=nope")[0] == []
    page, links = listed("limit=3")
    assert page == ids[:3] and links[0]["rel"] == "next" and f"marker={ids[2]}" in links[0]["href"]
    page, links = listed(f"limit=3&marker={ids[2]}")
    assert page == ids[3:] and links is None
    st, body = call(app, "GET", "/v1/sandboxes?marker=no-such-id")
    assert st == 400 and "marker" in json.dumps(body)


class Recorder:
    """The agent's Neutron client, recording what it was asked."""

    def __init__(self, vif="ovs"):
        self.vif, self.calls = vif, []

    def bind_user_port(self, port_id, sandbox_id, host):
        self.calls.append(("bind", port_id, sandbox_id, host))
        return {"id": port_id, "mac_address": "fa:16:3e:00:00:01", "fixed_ips": [{"ip_address": "10.252.0.50"}]}

    def release_user_port(self, port_id):
        self.calls.append(("release", port_id))

    def delete_port(self, port_id):
        self.calls.append(("delete", port_id))

    def create_port(self, network_id, project_id, sandbox_id, host, device_owner=None, security_groups=None):
        self.calls.append(("create", project_id, security_groups))
        return {"id": "p-new", "mac_address": "fa:16:3e:00:00:02", "fixed_ips": [{"ip_address": "10.252.0.9"}]}

    def list_ports(self, **filters):
        self.calls.append(("list", filters.get("device_owner")))
        return [{"id": "up2"}] if filters.get("device_owner") == network.USER_PORT_OWNER else [{"id": "own1"}]


@pytest.fixture
def nm(monkeypatch):
    monkeypatch.setattr(network, "sh", lambda *a, **kw: "")
    m = network.NetworkManager("node1", neutron=Recorder(), pool_size=0)
    monkeypatch.setattr(m.work, "submit", lambda key, fn: fn())
    return m


def test_the_owners_port_is_bound_and_released_never_deleted(nm, monkeypatch):
    plugged = []

    def plug(*a, **kw):
        plugged.append(kw)
        return network.NetHandle(netns="ns", tap="tap0", ovs_port="sbx", port_id=a[4]["id"], user_port=True)

    monkeypatch.setattr(nm, "_plug", plug)
    h = nm.prepare("sbx-1", NET, "p1", request={"port": {"id": "up1"}})
    assert nm.neutron.calls == [("bind", "up1", "sbx-1", "node1")] and plugged[0]["user_port"] and h.user_port
    nm.neutron.calls.clear()
    nm.cleanup("sbx-1", "up1", ovs_port="sbx", user_port=True)                      # a delete with the handle
    assert nm.neutron.calls == [("release", "up1")]

    def broken(*a, **kw):
        raise RuntimeError("plug failed")

    monkeypatch.setattr(nm, "_plug", broken)
    nm.neutron.calls.clear()
    with pytest.raises(RuntimeError):
        nm.prepare("sbx-2", NET, "p1", request={"port": {"id": "up1"}})              # a start that fails
    assert ("release", "up1") in nm.neutron.calls and not [c for c in nm.neutron.calls if c[0] == "delete"]


def test_chosen_groups_go_on_a_port_in_the_owners_project(nm, monkeypatch):
    monkeypatch.setattr(nm, "_plug", lambda *a, **kw: network.NetHandle(netns="ns", tap="tap0", port_id=a[4]["id"]))
    nm.prepare("sbx-3", NET, "p1", request={"security_groups": ["sg-web"]})
    assert nm.neutron.calls == [("create", "p1", ["sg-web"])]


def test_a_cleanup_after_a_restart_releases_owner_ports_it_finds(nm, monkeypatch):
    # no handle: only the interface (and Neutron) say which ports were the sandbox's
    ifaces = [("sbsbx4", {"iface-id": "up1", "vm-uuid": "sbx-4", network.USER_PORT_MARK: "1"})]
    monkeypatch.setattr(nm, "_sandredu_ifaces", lambda check=False, match=None: ifaces if match else [])
    nm.cleanup("sbx-4", None)
    released = {c[1] for c in nm.neutron.calls if c[0] == "release"}
    deleted = {c[1] for c in nm.neutron.calls if c[0] == "delete"}
    assert released == {"up1", "up2"} and deleted == {"own1"}
    assert "up1" not in nm._cleanup_ports.get("sbx-4", (set(), 0))[0]       # a retry could not delete it either


def test_the_garbage_collection_releases_owner_ports_of_gone_sandboxes(nm, monkeypatch):
    class Resp:
        def __init__(self, ports):
            self.ports = ports

        def json(self):
            return {"ports": self.ports}

    def get(url):
        if f"device_owner={network.USER_PORT_OWNER}" in url:
            return Resp([{"id": "up9", "device_id": "gone"}, {"id": "up8", "device_id": "live-1"}])
        return Resp([{"id": "own9", "device_id": "gone"}])

    nm.neutron.adapter = type("A", (), {"get": staticmethod(get)})()
    monkeypatch.setattr(nm, "ports_in_use", lambda: set())
    out = nm.garbage_collect({"live-1"})
    assert out["released"] == 1 and out["ports"] == 1
    assert ("release", "up9") in nm.neutron.calls and ("delete", "own9") in nm.neutron.calls
    assert ("delete", "up9") not in nm.neutron.calls and ("release", "up8") not in nm.neutron.calls


def test_binding_a_port_neutron_cannot_bind_gives_it_back():
    class Adapter:
        def __init__(self):
            self.puts = []

        def put(self, url, json=None, raise_exc=False):
            self.puts.append(json["port"])
            vif = "binding_failed" if json["port"].get("binding:host_id") else None
            return type("R", (), {"status_code": 200, "text": "",
                                  "json": lambda s: {"port": {"id": "up1", "binding:vif_type": vif}}})()

    a = Adapter()
    # the host on the second line (P30; tests/unit/test_error_hosts.py)
    with pytest.raises(exception.HostMisconfigured,
                       match="could not bind port up1 to the sandbox's host .*\nhost node9"):
        network.Neutron(adapter=a).bind_user_port("up1", "sbx-5", "node9")
    assert a.puts[0] == {"binding:host_id": "node9", "device_owner": network.USER_PORT_OWNER, "device_id": "sbx-5"}
    assert a.puts[1] == {"binding:host_id": None, "device_owner": "", "device_id": ""}


@pytest.fixture
def ovs_ok(monkeypatch):
    monkeypatch.setattr(network, "sh", lambda *cmd, **kw: {"external_ids:ovn-remote": "tcp:x",
                                                           "external_ids:hostname": "node1"}.get(cmd[-1], ""))
    monkeypatch.setattr(network.subprocess, "run", lambda cmd, **kw: type("R", (), {"returncode": 0})())
    CONF.set_override("sandbox_network_id", "shared-net", group="neutron")
    yield
    CONF.clear_override("sandbox_network_id", group="neutron")
    CONF.clear_override("security_groups", group="neutron")


class GroupNeutron:
    def __init__(self, error=None):
        self.error = error

    def ipv4_subnet(self, network_id):
        return "s4"

    def security_group_ids(self):
        if self.error:
            raise self.error
        return ["sg-1"]


def test_the_agent_refuses_a_shared_network_without_an_isolating_group(ovs_ok):
    def problems(neutron):
        return network.NetworkManager("node1", neutron=neutron, pool_size=0).host_problems()

    found = problems(GroupNeutron())
    assert len(found) == 1 and found[0].startswith("[neutron] security_groups is empty")
    CONF.set_override("security_groups", ["sandredu-sandboxes"], group="neutron")
    assert problems(GroupNeutron()) == []
    missing = RuntimeError("[neutron] security_groups: 0 groups named 'sandredu-sandboxes' in project svc; need "
                           "exactly one")
    assert problems(GroupNeutron(missing)) == [str(missing)]
    assert problems(GroupNeutron(RuntimeError("looking up 'x' answered 503"))) == []    # Neutron not answering

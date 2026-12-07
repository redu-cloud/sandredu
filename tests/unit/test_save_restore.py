"""Save and restore across a host's maintenance (decision D20, 1 Dec 2026).

POST /v1/hosts/{name}/action {"action": "save"} (admin, the host disabled first): every claimed sandbox on the host is
written to its disk by its owner process (as a suspend writes it, and what the owner process holds in saved.json),
the owner process ends, and no new sandbox starts there. After the host's sandredu_vmm was recreated or the host
rebooted, a new owner process restores each one (the agent at its start and from its report loop, or the action
`restore`): the same id, network, secrets, SSH host keys, event log and usage; running ones run, paused ones are
paused, suspended ones stay suspended. The fake engine carries the guest's files through the snapshot, as a real one
carries its memory and disks; the live check with Firecracker is tools/check_save_restore.py."""

import json
import os
import stat
import threading
import time

import pytest

from sandredu.agent.manager import AgentManager
from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.shim import eventlog
from sandredu.shim.client import ShimError
from tests.unit.fakes import FakeEngine
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)

HOST = "node1"


def _template(stack):
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "vcpus": 1,
                                                            "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)


def _sandbox(stack, **body):
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", **body})
    assert st == 201, r
    stack["app"].drain()
    return r["sandbox"]["id"]


def _host(stack, action, **body):
    return call(stack["app"], "POST", f"/v1/hosts/{HOST}/action", {"action": action, **body},
                roles="admin,member,reader")


def _disable(stack, disabled=True):
    st, r = call(stack["app"], "PATCH", f"/v1/hosts/{HOST}", {"disabled": disabled}, roles="admin,member,reader")
    assert st == 200, r


def _exec(stack, sid, argv):
    return call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": argv})


def _shim(stack, sid):
    return stack["agent"].shims.clients[sid].shim


def _guest(stack, sid):
    return stack["agent"].engines["fake"].guests[sid]


def _row(sid):
    return db.sandbox_get(context.get_admin_context(), sid, include_deleted=True)


def _wd(stack, sid):
    return stack["agent"].shims.workdir(sid)


def _saved_stack(stack):
    """Two sandboxes, one with a file in its guest; the host disabled and saved."""
    _template(stack)
    a, b = _sandbox(stack), _sandbox(stack)
    _guest(stack, a).files["/root/state"] = b"count=41"
    _disable(stack)
    st, r = _host(stack, "save")
    assert st == 200, r
    assert sorted(r["result"]["saved"]) == sorted([a, b]) and r["result"]["not_saved"] == [], r
    return a, b


def test_only_admins_save_and_only_a_disabled_host(stack):
    _template(stack)
    _sandbox(stack)
    st, r = call(stack["app"], "POST", f"/v1/hosts/{HOST}/action", {"action": "save"})
    assert st == 403, r
    st, r = _host(stack, "save")
    assert st == 409 and "disable it first" in r["errors"][0]["detail"], r
    _disable(stack)
    for bad in ({"action": "nap"}, {"action": "save", "wait_s": 601}, {"action": "save", "force": True},
                {"action": "restore", "force": "yes"}):
        st, r = call(stack["app"], "POST", f"/v1/hosts/{HOST}/action", bad, roles="admin,member,reader")
        assert st == 400, (bad, r)
    st, r = call(stack["app"], "POST", "/v1/hosts/nohost/action", {"action": "save"}, roles="admin,member,reader")
    assert st == 404, r


def test_a_saved_sandbox_keeps_its_row_its_log_and_answers_503_until_restored(stack):
    a, b = _saved_stack(stack)
    wd = _wd(stack, a)
    state = wd / "saved.json"
    assert state.exists() and stat.S_IMODE(state.stat().st_mode) == 0o600
    assert (wd / "suspended").is_dir()
    assert a not in stack["agent"].shims.clients                    # its client is gone (forgotten)
    assert _row(a)["status"] == "running"
    st, r = _exec(stack, a, ["true"])
    assert st == 503 and r["errors"][0]["code"] == "saved", r
    # its event log is read where it is, and ends with the save
    st, ev = call(stack["app"], "GET", f"/v1/sandboxes/{a}/events")
    assert st == 200 and ev["events"][-1]["kind"] == "vm.saved", ev
    # the conductor keeps it: the agent reports it live (twice: a row missing from two reports is marked error)
    stack["agent"].report()
    stack["agent"].report()
    assert _row(a)["status"] == "running" and _row(b)["status"] == "running"
    st, hosts = call(stack["app"], "GET", "/v1/hosts", roles="admin,member,reader")
    h = [x for x in hosts["hosts"] if x["name"] == HOST][0]
    assert h["saved_sandboxes"] == 2 and h["maintenance"] is True, h
    # no new sandbox starts here meanwhile, enabled or not
    with pytest.raises(Exception, match="saved for its maintenance"):
        stack["agent"].claim(context.get_admin_context(), b, {"project_id": "p1", "user_id": "alice"})


def test_a_restore_waits_for_a_new_vmm_unless_forced(stack):
    a, _ = _saved_stack(stack)
    st, r = _host(stack, "restore")
    assert st == 200 and sorted(r["result"]["waiting"]) == sorted(stack["agent"].shims.saved()), r
    assert r["result"]["restored"] == []
    st, r = _host(stack, "restore", force=True)
    assert st == 200 and r["result"]["failed"] == [] and len(r["result"]["restored"]) == 2, r
    got = {x["id"]: x for x in r["result"]["restored"]}
    assert got[a]["state"] == "running" and got[a]["from"] == "running" and got[a]["woke"] is True, got
    assert not (_wd(stack, a) / "saved.json").exists() and not (_wd(stack, a) / "saved-agent.json").exists()
    assert stack["agent"].shims.saved() == [] and stack["agent"]._maintenance is False
    # it runs again, with what its guest had
    st, r = _exec(stack, a, ["true"])
    assert st == 200, r
    assert _guest(stack, a).files["/root/state"] == b"count=41"


def test_a_new_agent_over_a_recreated_vmm_restores_them_at_its_start(stack, monkeypatch):
    a, b = _saved_stack(stack)
    old = stack["agent"]
    # the image change recreates the agent and the vmm: here a new agent (another identity) on the same state
    agent = AgentManager(host=HOST, placement=old.placement, conductor=old.conductor, engines={"fake": FakeEngine()})
    assert agent._maintenance is True
    agent.startup()
    agent._restore_thread.join(10)
    assert agent.shims.saved() == [] and agent._maintenance is False
    for sid in (a, b):
        assert agent.shims.clients[sid].shim.state == "running"
    log = _wd(stack, a) / "events.jsonl"
    ok, bad, n = eventlog.verify(str(log))
    assert ok and bad is None, (bad, n)                            # one hash chain across both owner processes
    kinds = [r["kind"] for r in eventlog.iter_records(str(log))]
    i = kinds.index("vm.saved")
    assert kinds[i + 1:i + 3] == ["shim.start", "sandbox.restoring"] and "sandbox.restored" in kinds[i:], kinds


def test_paused_ones_come_back_paused_and_suspended_ones_suspended(stack):
    _template(stack)
    p, s, r = _sandbox(stack), _sandbox(stack), _sandbox(stack)
    st, x = call(stack["app"], "POST", f"/v1/sandboxes/{p}/action", {"action": "pause"})
    assert st == 200, x
    st, x = call(stack["app"], "POST", f"/v1/sandboxes/{s}/action", {"action": "suspend"})
    assert st == 200, x
    _disable(stack)
    st, x = _host(stack, "save")
    assert st == 200 and len(x["result"]["saved"]) == 3, x
    st, x = _host(stack, "restore", force=True)
    got = {y["id"]: y for y in x["result"]["restored"]}
    assert (got[p]["state"], got[s]["state"], got[r]["state"]) == ("paused", "suspended", "running"), got
    assert _row(p)["status"] == "paused" and _row(s)["status"] == "suspended"
    # the suspended one wakes on its next command, as before the maintenance
    st, out = _exec(stack, s, ["true"])
    assert st == 200, out
    assert _row(s)["status"] == "running"


def test_secrets_their_ca_and_placeholders_survive(stack):
    from tests.unit.test_secrets_ca import _Proxy

    _template(stack)
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    shim.egress = _Proxy()
    shim.set_secrets([{"name": "KEY", "value": "sk-secret-value-1", "hosts": ["api.example.com"]}])
    ca_before = shim.egress.interceptor.authority.pem
    ph_before = dict(shim._placeholders)
    _disable(stack)
    # the restored owner process starts a proxy of its own (a namespace and a port in production): given here
    proxy = _Proxy()
    real_start = type(shim)._start_egress

    def start_egress(self):
        self.egress = proxy

    type(shim)._start_egress = start_egress
    try:
        assert _host(stack, "save")[0] == 200
        saved = json.loads((_wd(stack, sid) / "saved.json").read_text())
        assert saved["secrets"][0]["value"] == "sk-secret-value-1" and saved["ca"]["cert_pem"] == ca_before.decode()
        assert _host(stack, "restore", force=True)[0] == 200
    finally:
        type(shim)._start_egress = real_start
    new = _shim(stack, sid)
    assert new is not shim and new.egress is proxy
    assert proxy.interceptor.authority.pem == ca_before            # the guest's programs keep trusting it
    assert proxy.interceptor.authority.key_pem() == shim.egress.interceptor.authority.key_pem()
    assert new._placeholders == ph_before and new._secrets[0]["value"] == "sk-secret-value-1"
    assert not (_wd(stack, sid) / "saved.json").exists()          # the values left the disk
    assert "sk-secret-value-1" not in json.dumps(new.events(limit=10000))


def test_usage_goes_on_and_the_saved_time_counts_as_paused_and_suspended(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    before = _shim(stack, sid).usage()
    _disable(stack)
    assert _host(stack, "save")[0] == 200
    saved = json.loads((_wd(stack, sid) / "saved.json").read_text())
    saved["saved_at"] -= 600                                       # ten minutes of maintenance
    (_wd(stack, sid) / "saved.json").write_text(json.dumps(saved))
    assert _host(stack, "restore", force=True)[0] == 200
    after = _shim(stack, sid).usage()
    assert after["since"] == before["since"] and after["project_id"] == "p1"
    assert after["wall_seconds"] >= before["wall_seconds"] + 600
    assert after["paused_seconds"] >= before["paused_seconds"] + 600
    assert after["suspended_seconds"] >= before["suspended_seconds"] + 600


def test_a_background_command_is_kept_as_lost_with_the_reason(stack):
    _template(stack)
    sid = _sandbox(stack)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "100"], "wait": False})
    assert st in (200, 202), r
    xid = r["exec_id"] if "exec_id" in r else r["exec"]["id"]
    _disable(stack)
    st, x = _host(stack, "save")
    assert st == 200 and x["result"]["saved"] == [sid], x
    assert _host(stack, "restore", force=True)[0] == 200
    got = _shim(stack, sid).exec_get(xid)
    assert got["status"] == "lost" and "saved for its host's maintenance" in got["error"], got


def test_a_sandbox_with_a_volume_is_not_saved_and_goes_on_running(stack):
    _template(stack)
    sid = _sandbox(stack)
    _shim(stack, sid)._volumes[0] = {"volume_id": "v1"}
    _disable(stack)
    st, r = _host(stack, "save")
    assert st == 200 and r["result"]["saved"] == [], r
    assert r["result"]["not_saved"][0]["id"] == sid and "volume" in r["result"]["not_saved"][0]["reason"], r
    assert _shim(stack, sid).state == "running" and not (_wd(stack, sid) / "saved.json").exists()
    _shim(stack, sid)._volumes.clear()


def test_an_owner_process_from_before_save_is_reported_and_left_running(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    client = stack["agent"].shims.clients[sid]
    real = client.call

    def old_call(op, **kw):
        if op == "save":
            raise ShimError("internal", "ValueError: unknown op 'save'")
        return real(op, **kw)

    monkeypatch.setattr(client, "call", old_call)
    _disable(stack)
    st, r = _host(stack, "save")
    assert st == 200 and "from before save and restore" in r["result"]["not_saved"][0]["reason"], r
    assert not (_wd(stack, sid) / "saved-agent.json").exists()


def test_a_delete_during_the_maintenance_removes_it_and_its_files(stack):
    a, b = _saved_stack(stack)
    st, r = call(stack["app"], "DELETE", f"/v1/sandboxes/{a}")
    assert st == 204, r
    assert _row(a)["status"] == "deleted"
    assert not _wd(stack, a).exists()
    assert eventlog.find_archive(stack["agent"].shims.dir, a) is not None      # its log archived, as any delete's
    assert stack["agent"].shims.saved() == [b]


def test_the_agent_start_never_destroys_a_saved_sandbox(stack, monkeypatch):
    a, b = _saved_stack(stack)
    destroyed = []
    agent = AgentManager(host=HOST, placement=stack["agent"].placement, conductor=stack["agent"].conductor,
                         engines={"fake": FakeEngine()})
    monkeypatch.setattr(agent.shims, "destroy", lambda sid, reason="": destroyed.append(sid))
    monkeypatch.setattr(agent, "_restore_when_due", lambda: None)          # only the start's collection here
    agent.startup()
    assert destroyed == [] and sorted(agent.shims.saved()) == sorted([a, b])
    assert sorted(agent._live_for_report()) == sorted([a, b])


def test_saving_twice_is_safe(stack):
    a, b = _saved_stack(stack)
    st, r = _host(stack, "save")
    assert st == 200 and sorted(r["result"]["saved"]) == sorted([a, b]), r


def test_the_saved_state_holds_what_the_owner_process_had(stack):
    _template(stack)
    sid = _sandbox(stack, metadata={"rules": [{"id": "r1", "action": "deny", "source": "api",
                                               "kind": "exec.request", "match": {"cmdline": "^rm "}}]})
    shim = _shim(stack, sid)
    shim._ssh_host_pairs = [{"type": "ed25519", "private": "PRIVATE", "public": "PUBLIC"}]
    shim._ssh_fps = {"SHA256:abc"}
    _disable(stack)
    assert _host(stack, "save")[0] == 200
    st = json.loads((_wd(stack, sid) / "saved.json").read_text())
    assert st["owner"]["project_id"] == "p1" and [r["id"] for r in st["rules"]] == ["r1"]
    assert st["was"] == "running" and st["ssh"]["fps"] == ["SHA256:abc"]
    assert st["log"]["seq"] == max(r["seq"] for r in eventlog.iter_records(str(_wd(stack, sid) / "events.jsonl"))
                                   if r["kind"] == "vm.saved")
    assert _host(stack, "restore", force=True)[0] == 200
    new = _shim(stack, sid)
    assert new._ssh_host_pairs == shim._ssh_host_pairs and new._ssh_fps == {"SHA256:abc"}
    st, r = _exec(stack, sid, ["rm", "-rf", "/"])
    assert st == 403, r                                              # its rules hold after the restore


def test_the_egress_proxy_goes_on_from_its_totals():
    from sandredu.shim import egress

    records = []
    p = egress.EgressProxy("ns", lambda *a: records.append(a), lambda d: None)
    p.carry_totals(5000, 7000)
    assert p.totals() == {"bytes_up": 5000, "bytes_down": 7000}
    p._flush_bytes()
    assert records == []                                 # the saved one's last record said these already
    p._count(10, 0)
    p._flush_bytes()
    assert records[-1][2] == {"bytes_up": 5010, "bytes_down": 7000, "open": 0}


def test_the_vmm_says_which_it_is(tmp_path):
    from sandredu.vmm.server import STARTED_AT, Registry, VMMClient, VMMServer
    import threading

    srv = VMMServer(str(tmp_path / "vmm.sock"), Registry(str(tmp_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = VMMClient(str(tmp_path / "vmm.sock")).call("ping")
        assert r["pid"] == os.getpid() and r["started_at"] == STARTED_AT
        assert r["boot_id"] and len(r["boot_id"]) >= 32
    finally:
        srv.shutdown()


def test_a_restore_whose_vm_cannot_come_back_leaves_it_suspended_with_its_files(stack, monkeypatch):
    a, _ = _saved_stack(stack)
    eng = stack["agent"].engines["fake"]
    real = eng.restore_suspended

    def fail(snapshot, spec):
        if spec.sandbox_id == a:
            raise RuntimeError("snapshot from another Firecracker")
        return real(snapshot, spec)

    monkeypatch.setattr(eng, "restore_suspended", fail)
    st, r = _host(stack, "restore", force=True)
    got = {x["id"]: x for x in r["result"]["restored"]}
    assert got[a]["state"] == "suspended" and got[a]["woke"] is False and "another Firecracker" in got[a]["error"]
    assert (_wd(stack, a) / "suspended").is_dir()                  # its files kept: a resume tries again
    monkeypatch.setattr(eng, "restore_suspended", real)
    st, out = _exec(stack, a, ["true"])
    assert st == 200, out


# -- the network after a reboot: NetworkManager.replug (the live check's network is a stand-in) -------------------------

def _replug(monkeypatch, park=False, user_port=False, ovs_name=None, fail_at=None):
    import sandredu.agent.network as netmod

    calls = []

    def sh(*a, **kw):
        calls.append((a, kw.get("input")))
        if fail_at and fail_at in a:
            raise RuntimeError("ovs-vswitchd not up yet")
        return ""

    monkeypatch.setattr(netmod, "sh", sh)

    class N:
        made = []

        def get_port(self, port_id):
            return {"id": port_id, "network_id": "net-own", "mac_address": "fa:16:3e:00:00:09",
                    "fixed_ips": [{"subnet_id": "sub-1", "ip_address": "10.250.0.9"}]}

        def create_port(self, *a, **kw):
            self.made.append(a)

        def subnet(self, sid):
            return {"cidr": "10.250.0.0/16", "gateway_ip": "10.250.0.1", "dns_nameservers": ["10.250.0.2"]}

        def network(self, nid):
            return {"mtu": 1442}

    CONF.set_override("park_pool_ports", park, group="agent")
    neutron = N()
    mgr = netmod.NetworkManager("h1", neutron=neutron, pool_size=0)
    monkeypatch.setattr(mgr, "wait_ovn_installed", lambda port, timeout, **kw: True)
    sid = "5f39acd0-13dc-44f5-ad3e-3b2383396000"
    ns, legacy = mgr.names(sid)
    facts = {"port_id": "port-9", "ovs_port": ovs_name or legacy, "user_port": user_port}
    try:
        h = mgr.replug(sid, facts)
    except RuntimeError:
        h = None
    return mgr, h, calls, ns, facts["ovs_port"], neutron


def test_a_replug_makes_the_namespace_again_on_the_same_port_and_creates_nothing_in_neutron(monkeypatch):
    mgr, h, calls, ns, ovs, neutron = _replug(monkeypatch)
    assert neutron.made == []                                         # the same port, nothing new in Neutron
    assert calls[0][0] == ("ip", "netns", "add", ns)
    add = next(a for a, _ in calls if "add-port" in a)
    assert ovs in add and "external_ids:iface-id=port-9" in add and "external_ids:attached-mac=fa:16:3e:00:00:09" in add
    assert ("ip", "link", "set", ovs, "netns", ns) in [a for a, _ in calls]
    nft = next(inp for a, inp in calls if a[-3:] == ("nft", "-f", "-"))
    assert f'iifname "{ovs}" ip daddr 10.250.0.9 dnat to 169.254.0.2' in nft
    assert (h.port_id, h.ip, h.ovs_port, h.network_id, h.netns) == ("port-9", "10.250.0.9", ovs, "net-own", ns)


def test_a_replug_keeps_the_interface_name_it_had(monkeypatch):
    """With [agent] park_pool_ports a new interface is named after its port; a replug keeps the name of the one the
    sandbox had (its OVS row survives the reboot), and never takes a pool port's path for the owner's own port."""
    _, h, calls, _, ovs, _ = _replug(monkeypatch, park=True, ovs_name="sbcustomname")
    assert h.ovs_port == "sbcustomname" and any("sbcustomname" in a for a, _ in calls if "add-port" in a)
    _, h, calls, _, _, _ = _replug(monkeypatch, user_port=True)
    assert h.user_port is True


def test_a_replug_that_fails_removes_the_namespace_it_made(monkeypatch):
    _, h, calls, ns, _, _ = _replug(monkeypatch, fail_at="add-port")
    assert h is None and calls[-1][0] == ("ip", "netns", "del", ns)


def test_a_save_waits_for_starts_under_way(stack):
    """A cold build or a warm fill begun before the host was disabled ends before the save looks at the host's
    sandboxes: one that ended after the look would run on unsaved, and end with the maintenance."""
    _template(stack)
    _disable(stack)
    agent = stack["agent"]
    with agent._cleanups_lock:
        agent._starting.add("a-start-under-way")

    def end():
        time.sleep(0.3)
        with agent._cleanups_lock:
            agent._starting.discard("a-start-under-way")

    threading.Thread(target=end, daemon=True).start()
    t0 = time.monotonic()
    st, r = _host(stack, "save")
    assert st == 200 and time.monotonic() - t0 >= 0.3, r


# -- the review of 1fdd3a0: its findings, each with a test that fails on the code before ------------------------------

def _new_agent(stack):
    """The agent as it is after its image change: another one, on the same state (another identity)."""
    return AgentManager(host=HOST, placement=stack["agent"].placement, conductor=stack["agent"].conductor,
                        engines={"fake": FakeEngine()})


def test_f1_nothing_is_saved_when_the_vmm_does_not_answer(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    _disable(stack)
    monkeypatch.setattr(stack["agent"], "_vmm_identity", lambda: None)
    st, r = _host(stack, "save")
    assert st == 500 and "nothing was saved" in r["errors"][0]["detail"], r
    assert not (_wd(stack, sid) / "saved.json").exists() and stack["agent"]._maintenance is False
    assert _shim(stack, sid).state == "running"


def test_f1_a_save_whose_answer_was_lost_is_saved_and_waits_for_its_maintenance(stack, monkeypatch):
    _template(stack)
    sid = _sandbox(stack)
    _disable(stack)
    client = stack["agent"].shims.clients[sid]
    real = client.call

    def lost(op, **kw):
        r = real(op, **kw)
        if op == "save":
            raise TimeoutError("timed out")
        return r

    monkeypatch.setattr(client, "call", lost)
    st, r = _host(stack, "save")
    assert st == 200 and r["result"]["saved"] == [sid], r
    assert (_wd(stack, sid) / "saved-agent.json").exists()
    st, r = _host(stack, "restore")
    assert r["result"]["waiting"] == [sid], r                     # under the same vmm: it waits


def test_f1_a_record_that_does_not_show_the_maintenance_waits_unless_forced(stack):
    a, b = _saved_stack(stack)
    (_wd(stack, a) / "saved-agent.json").unlink()                  # lost
    rec = json.loads((_wd(stack, b) / "saved-agent.json").read_text())
    rec["vmm"], rec["boot_id"] = None, "another-boot"             # no vmm known, but another boot of the host
    (_wd(stack, b) / "saved-agent.json").write_text(json.dumps(rec))
    agent = _new_agent(stack)
    r = agent.restore_sandboxes(context.get_admin_context())
    assert r["waiting"] == [a] and [x["id"] for x in r["restored"]] == [b], r
    assert agent._maintenance is True                             # one still waits for its maintenance
    r = agent.restore_sandboxes(context.get_admin_context(), force=True)
    assert [x["id"] for x in r["restored"]] == [a] and agent._maintenance is False


def test_f3_one_sandbox_that_cannot_be_restored_never_holds_the_host(stack, monkeypatch):
    a, b = _saved_stack(stack)
    agent = _new_agent(stack)
    real = agent.shims.restore

    def fails_for_a(sid, cfg, **kw):
        if sid == a:
            raise RuntimeError("its port was deleted")
        return real(sid, cfg, **kw)

    monkeypatch.setattr(agent.shims, "restore", fails_for_a)
    r = agent.restore_sandboxes(context.get_admin_context())
    assert [x["id"] for x in r["failed"]] == [a] and [x["id"] for x in r["restored"]] == [b], r
    assert agent._maintenance is False                            # new sandboxes start here again
    agent._not_in_maintenance()
    # its next try waits its time in the report loop's runs
    r = agent.restore_sandboxes(context.get_admin_context(), due_only=True)
    assert r["failed"] == [] and r["restored"] == [] and agent.shims.saved() == [a]


def test_f4_a_sandbox_whose_record_cannot_be_written_is_reported(stack, monkeypatch):
    _template(stack)
    a, b = _sandbox(stack), _sandbox(stack)
    _disable(stack)
    real = stack["agent"]._write_agent_save

    def full(sid, *args):
        if sid == a:
            raise OSError(28, "No space left on device")
        return real(sid, *args)

    monkeypatch.setattr(stack["agent"], "_write_agent_save", full)
    st, r = _host(stack, "save")
    assert st == 200 and r["result"]["saved"] == [b], r
    assert r["result"]["not_saved"][0]["id"] == a and "No space left" in r["result"]["not_saved"][0]["reason"]
    assert _shim(stack, a).state == "running"


def test_f5_a_claim_under_way_is_waited_for_and_a_new_one_refused(stack):
    _template(stack)
    _disable(stack)
    agent = stack["agent"]
    with agent._cleanups_lock:
        agent._claiming.add("a-claim-under-way")

    def end():
        time.sleep(0.3)
        with agent._cleanups_lock:
            agent._claiming.discard("a-claim-under-way")

    threading.Thread(target=end, daemon=True).start()
    t0 = time.monotonic()
    assert _host(stack, "save")[0] == 200 and time.monotonic() - t0 >= 0.3
    agent._maintenance = True
    with pytest.raises(Exception, match="saved for its maintenance"):
        agent.claim(context.get_admin_context(), "any", {"project_id": "p1"})
    assert agent._claiming == set()


def test_f5_a_warm_vm_answers_it_is_warm(stack):
    _template(stack)
    warm = db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)[0]["id"]
    assert stack["agent"].shims.clients[warm].call("save", reason="maintenance", wait_s=0) == {
        "state": "warm", "saved": False}
    _disable(stack)
    st, r = _host(stack, "save")
    assert st == 200 and r["result"]["warm"] >= 1 and r["result"]["not_saved"] == [], r


def test_f6_a_save_that_fails_after_the_vm_ended_leaves_it_suspended_and_nothing_on_disk(stack, monkeypatch):
    from sandredu.shim import core

    _template(stack)
    sid = _sandbox(stack)
    _disable(stack)

    def disk_full(path, data):
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_bytes(data[:10])                                 # half written, as a full disk leaves it
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:                                # only this patch, only for the save
        m.setattr(core.Shim, "_write_private", staticmethod(disk_full))
        st, r = _host(stack, "save")
    assert st == 200 and r["result"]["not_saved"][0]["id"] == sid, r
    wd = _wd(stack, sid)
    assert not (wd / "saved.json").exists() and not (wd / ".saved.json.tmp").exists()
    assert _shim(stack, sid).state == "suspended" and "vm.save_failed" in [e["kind"] for e in _shim(stack, sid).events()]
    _disable(stack, False)
    stack["agent"]._maintenance = False
    st, out = _exec(stack, sid, ["true"])                          # a command wakes it, as any suspended sandbox
    assert st == 200, out


def test_f7_the_totals_saved_are_read_after_the_proxys_last_record(stack):
    _template(stack)
    sid = _sandbox(stack)
    order = []

    class Proxy:
        interceptor = None

        def stop(self):
            order.append("stop")

        def totals(self):
            order.append("totals")
            return {"bytes_up": 1, "bytes_down": 2}

    _shim(stack, sid).egress = Proxy()
    _disable(stack)
    assert _host(stack, "save")[0] == 200
    assert order == ["stop", "totals"], order
    assert json.loads((_wd(stack, sid) / "saved.json").read_text())["egress_totals"] == {"bytes_up": 1,
                                                                                          "bytes_down": 2}


def test_f8_a_restored_sandbox_keeps_the_snapshot_it_was_started_from(stack):
    a, _ = _saved_stack(stack)
    base_dir = json.loads((stack["agent"].shims.dir / f"{a}.shim.json").read_text())["snapshot_dir"]
    assert _host(stack, "restore", force=True)[0] == 200
    new = _shim(stack, a)
    assert str(new.snapshot.directory) == base_dir and new.snapshot.directory.exists()


def test_f2_no_destroy_on_sigterm_while_a_restore_runs(tmp_path, monkeypatch):
    """cmd/shim.py installs its SIGTERM handler (which destroys) only after the restore: run, it would delete the saved
    memory and disk under the restore."""
    import signal as _signal

    from sandredu.cmd import shim as cmd_shim

    seen = []

    class FakeShim:
        state = "new"

        def __init__(self, *a, **kw):
            self.log = type("L", (), {"append": lambda *a, **k: None, "close": lambda *a: None})()

        def restore_saved(self):
            seen.append(("restore", _signal.getsignal(_signal.SIGTERM)))
            return {"state": "running"}

    class FakeServer:
        def __init__(self, *a):
            pass

        def serve_forever(self, **kw):
            seen.append(("serve", _signal.getsignal(_signal.SIGTERM)))

    monkeypatch.setattr(cmd_shim, "Shim", FakeShim)
    monkeypatch.setattr(cmd_shim, "ShimServer", FakeServer)
    monkeypatch.setattr(cmd_shim, "load_engine", lambda *a, **kw: object())
    monkeypatch.setattr(cmd_shim.base, "load_snapshot", lambda d: type("S", (), {"meta": {}})())
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"sandbox_id": "s1", "workdir": str(tmp_path), "snapshot_dir": str(tmp_path),
                               "control_socket": str(tmp_path / "x.sock"), "restore": True}))
    before = _signal.getsignal(_signal.SIGTERM)
    try:
        assert cmd_shim.main(["--config", str(cfg)]) == 0
    finally:
        _signal.signal(_signal.SIGTERM, before)
    assert seen[0] == ("restore", before)                    # no handler of its own while the restore runs
    assert seen[1][0] == "serve" and seen[1][1] is not before


def test_the_ca_check_thread_ends_once_stopped(stack):
    from tests.unit.test_secrets_ca import _sandbox_with_secrets

    sid, shim, guest = _sandbox_with_secrets(stack)
    shim._ca_thread = None
    shim.CA_CHECK_S = 0.01
    shim._start_ca_check()
    t = shim._ca_thread
    time.sleep(0.05)
    assert t.is_alive()
    shim._ca_stop.set()                     # a destroy or a save: the thread ends, never spins on the set event
    t.join(1.0)
    assert not t.is_alive()


def test_a_failed_save_leaves_one_ca_check_thread(stack, monkeypatch):
    """A save that failed while the CA check was in the middle of a check: that thread ends after its check, and the
    one the failed save starts is the only one left (the restart cleared the shared stop, which revived the old one
    beside it)."""
    from sandredu.shim import core
    from tests.unit.test_secrets_ca import _sandbox_with_secrets

    monkeypatch.setattr(core.Shim, "CA_CHECK_S", 0.02)
    sid, shim, _ = _sandbox_with_secrets(stack)
    inside, release = threading.Event(), threading.Event()

    def checking():
        inside.set()
        release.wait(5)

    shim._renew_secrets_ca_logged = checking
    assert inside.wait(5)
    first = shim._ca_thread                                    # in the middle of a check
    _disable(stack)

    def disk_full(path, data):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:                           # only this patch, only for the save
        m.setattr(core.Shim, "_write_private", staticmethod(disk_full))
        st, r = _host(stack, "save")
    assert st == 200 and r["result"]["not_saved"][0]["id"] == sid, r
    release.set()
    first.join(2)
    assert not first.is_alive(), "the check the save stopped went on beside the new one"
    assert shim._ca_thread is not first and shim._ca_thread.is_alive()
    shim._ca_stop.set()

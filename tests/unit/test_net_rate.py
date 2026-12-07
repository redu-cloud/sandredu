"""A sandbox's bandwidth cap (docs/net-rate.md): `net_rate_mbit` at create, Firecracker's rate limiters on its NIC, set
before its VM runs on every path it starts by (cold create, warm claim, fork, create from a snapshot, wake from a
suspend), recorded and shown in its read. Absent: no cap, and every path does what it did before.

Also the egress proxy's running totals (`net egress.bytes`): every TCP connection's bytes, open ones included."""

import pathlib
import socket
import threading
import types

import pytest

from sandredu.agent import manager as agent_manager
from sandredu.common import context
from sandredu.db import api as db
from sandredu.engines import base
from sandredu.engines import firecracker as fc
from sandredu.shim import core, egress
from sandredu.shim.egress import EgressProxy
from sandredu.shim.rules import RuleSet
from tests.unit.fakes import FakeEngine
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)


# -- the token bucket ------------------------------------------------------------------------------------------------
def test_100_mbit_is_a_bucket_of_100_ms_at_the_cap():
    assert fc.rate_limiter(100) == {"bandwidth": {"size": 1_250_000, "refill_time": 100}}


@pytest.mark.parametrize("mbit", [1, 2, 7, 10, 11, 50, 100, 999, 1000, 4096, 10000])
def test_every_cap_is_exact_and_its_bucket_holds_more_than_the_largest_frame(mbit):
    tb = fc.rate_limiter(mbit)["bandwidth"]
    assert tb["size"] * 1000 == mbit * 1_000_000 // 8 * tb["refill_time"]       # bytes a second: exactly the cap
    assert tb["size"] >= fc.NET_RATE_MIN_BUCKET > 65562                          # Firecracker's MAX_BUFFER_SIZE
    assert tb["refill_time"] >= fc.NET_RATE_REFILL_MS and "one_time_burst" not in tb


def test_a_small_cap_refills_slower_instead_of_a_bucket_smaller_than_a_frame():
    assert fc.rate_limiter(1) == {"bandwidth": {"size": 131_125, "refill_time": 1049}}


def test_no_cap_is_a_bucket_of_size_zero_which_removes_a_limiter():
    assert fc.rate_limiter(None) == {"bandwidth": {"size": 0, "refill_time": 0}}
    body = fc.net_rate_body(100)
    assert body["iface_id"] == "eth0" and body["rx_rate_limiter"] == body["tx_rate_limiter"] == fc.rate_limiter(100)


@pytest.mark.parametrize("bad", [0, -1, 10001, 1.5, "100", True, [100]])
def test_a_cap_must_be_a_whole_number_of_mbit_from_1_to_10000(bad):
    with pytest.raises(ValueError):
        base.net_rate_mbit(bad)
    assert base.net_rate_mbit(None) is None and base.net_rate_mbit(10000) == 10000


# -- the Firecracker engine ------------------------------------------------------------------------------------------
class _Api:
    """Firecracker's API as a restore uses it: every request in order."""

    def __init__(self, fail_on=None):
        self.calls, self.fail_on = [], fail_on

    def put(self, path, body=None):
        self.calls.append(("PUT", path, body))

    def patch(self, path, body=None):
        self.calls.append(("PATCH", path, body))
        if self.fail_on == path:
            raise fc.APIError("PATCH", path, 400, "no")

    def get(self, path):
        return {}


class _Proc:
    pid = 4242

    def poll(self):
        return None


def _engine(tmp_path, monkeypatch, api):
    eng = fc.FirecrackerEngine(firecracker_bin="/bin/true", use_jailer=False, chroot_base=str(tmp_path / "jail"))
    killed = []
    monkeypatch.setattr(eng, "_spawn", lambda *a, **k: (_Proc(), tmp_path / "fc.sock"))
    monkeypatch.setattr(eng, "_wait_api", lambda proc, path: api)
    monkeypatch.setattr(eng, "_kill", lambda proc: killed.append(proc))
    return eng, killed


def _snap(tmp_path, network=True, carried=None):
    d = tmp_path / "snap"
    d.mkdir(exist_ok=True)
    return base.Snapshot(id="s", engine="firecracker", directory=d, files={"vmstate": "vmstate", "memory": "mem"},
                         host_fingerprint="x", vcpus=1, memory_mb=512, network=network,
                         meta={} if carried is None else {"net_rate_mbit": carried})


def _spec(tmp_path, rate=None):
    return base.VMSpec(sandbox_id="sb-1", workdir=tmp_path / "wd", netns="sbx-1", tap_name="tap0", net_rate_mbit=rate)


def test_a_capped_restore_loads_paused_sets_the_limiters_then_resumes(tmp_path, monkeypatch):
    api = _Api()
    eng, killed = _engine(tmp_path, monkeypatch, api)
    h = eng.restore(_snap(tmp_path), _spec(tmp_path, 100), resume=True, prepared=True)
    (m1, p1, load), (m2, p2, body), (m3, p3, vm) = api.calls
    assert (m1, p1) == ("PUT", "/snapshot/load") and load["resume_vm"] is False
    assert load["network_overrides"] == [{"iface_id": "eth0", "host_dev_name": "tap0"}]
    assert (m2, p2) == ("PATCH", "/network-interfaces/eth0") and body == fc.net_rate_body(100)
    assert (m3, p3, vm) == ("PATCH", "/vm", {"state": "Resumed"})
    assert h.state == "running" and h.meta["net_rate_mbit"] == 100 and h.meta["network"] is True
    assert "net_rate_s" in h.meta["timings"] and not killed


def test_a_restore_without_a_cap_from_a_template_is_as_before(tmp_path, monkeypatch):
    api = _Api()
    eng, _ = _engine(tmp_path, monkeypatch, api)
    h = eng.restore(_snap(tmp_path), _spec(tmp_path), resume=True, prepared=True)
    assert [(m, p) for m, p, _ in api.calls] == [("PUT", "/snapshot/load")]       # one request, no PATCH
    assert api.calls[0][2]["resume_vm"] is True and h.meta["net_rate_mbit"] is None


def test_a_restore_without_a_cap_removes_the_one_its_snapshot_carries(tmp_path, monkeypatch):
    api = _Api()
    eng, _ = _engine(tmp_path, monkeypatch, api)
    h = eng.restore(_snap(tmp_path, carried=100), _spec(tmp_path), resume=True, prepared=True)
    assert api.calls[0][2]["resume_vm"] is False
    assert api.calls[1] == ("PATCH", "/network-interfaces/eth0", fc.net_rate_body(None))
    assert api.calls[2] == ("PATCH", "/vm", {"state": "Resumed"}) and h.meta["net_rate_mbit"] is None


def test_a_capped_restore_left_paused_is_not_resumed(tmp_path, monkeypatch):
    api = _Api()
    eng, _ = _engine(tmp_path, monkeypatch, api)
    h = eng.restore(_snap(tmp_path), _spec(tmp_path, 50), resume=False, prepared=True)
    assert [(m, p) for m, p, _ in api.calls] == [("PUT", "/snapshot/load"), ("PATCH", "/network-interfaces/eth0")]
    assert h.state == "paused" and h.meta["net_rate_mbit"] == 50


def test_a_vm_without_a_nic_needs_no_limiter(tmp_path, monkeypatch):
    api = _Api()
    eng, _ = _engine(tmp_path, monkeypatch, api)
    h = eng.restore(_snap(tmp_path, network=False), _spec(tmp_path, 100), resume=True, prepared=True)
    assert [(m, p) for m, p, _ in api.calls] == [("PUT", "/snapshot/load")]
    assert api.calls[0][2]["resume_vm"] is True and h.meta["net_rate_mbit"] == 100   # nothing passes: it holds


def test_a_vm_whose_limiters_were_not_taken_never_runs(tmp_path, monkeypatch):
    api = _Api(fail_on="/network-interfaces/eth0")
    eng, killed = _engine(tmp_path, monkeypatch, api)
    with pytest.raises(fc.APIError):
        eng.restore(_snap(tmp_path), _spec(tmp_path, 100), resume=True, prepared=True)
    assert ("PATCH", "/vm", {"state": "Resumed"}) not in api.calls and len(killed) == 1


def test_a_wake_sets_the_cap_before_the_vm_runs_again(tmp_path, monkeypatch):
    from sandredu.vmm import server as vmm_server

    api = _Api()
    eng, _ = _engine(tmp_path, monkeypatch, api)
    monkeypatch.setattr(vmm_server, "kill_leftovers", lambda sid, *a, **k: [])
    monkeypatch.setattr(eng, "prepare_workdir", lambda *a, **k: None)
    monkeypatch.setattr(eng, "_api", lambda h, timeout=None: api)
    h = eng.restore_suspended(_snap(tmp_path, carried=100), _spec(tmp_path, 100))
    assert [(m, p) for m, p, _ in api.calls] == [("PUT", "/snapshot/load"), ("PATCH", "/network-interfaces/eth0"),
                                                 ("PATCH", "/vm")]
    assert api.calls[0][2]["resume_vm"] is False and h.state == "running" and h.meta["net_rate_mbit"] == 100


def test_set_net_rate_patches_a_running_or_paused_vm(tmp_path, monkeypatch):
    api = _Api()
    eng = fc.FirecrackerEngine(use_jailer=False)
    monkeypatch.setattr(eng, "_api", lambda h, timeout=None: api)
    h = base.VMHandle(engine="firecracker", sandbox_id="sb-1", workdir=tmp_path, state="paused",
                      meta={"network": True, "net_rate_mbit": None})
    eng.set_net_rate(h, 100)
    assert api.calls == [("PATCH", "/network-interfaces/eth0", fc.net_rate_body(100))]
    assert h.meta["net_rate_mbit"] == 100
    api.fail_on = "/network-interfaces/eth0"
    with pytest.raises(fc.APIError):
        eng.set_net_rate(h, 10)
    assert h.meta["net_rate_mbit"] == 100                     # what it had, as far as is known
    nic_less = base.VMHandle(engine="firecracker", sandbox_id="sb-2", workdir=tmp_path, meta={"network": False})
    api.calls.clear()
    eng.set_net_rate(nic_less, 100)
    assert api.calls == [] and nic_less.meta["net_rate_mbit"] == 100


def test_a_snapshot_records_the_cap_its_nic_carries(tmp_path, monkeypatch):
    eng = fc.FirecrackerEngine(use_jailer=False)
    work = tmp_path / "jail"
    work.mkdir()
    for name in (fc.ROOTFS_NAME, fc.SCRATCH_NAME):
        (work / name).write_bytes(b"x")

    class Api:
        def put(self, path, body):
            (work / body["snapshot_path"]).write_bytes(b"vmstate")
            (work / body["mem_file_path"]).write_bytes(b"memory")

    monkeypatch.setattr(eng, "_api", lambda h, timeout=None: Api())
    monkeypatch.setattr(eng, "pause", lambda h: None)
    monkeypatch.setattr(eng, "resume", lambda h: None)
    monkeypatch.setattr(eng, "host_fingerprint", lambda: "fp")
    monkeypatch.setattr(eng, "version", lambda: "test")
    h = base.VMHandle(sandbox_id="sb-1", engine="firecracker", workdir=work, state="running",
                      meta={"jailed": True, "network": True, "net_rate_mbit": 100})
    started = _snap(tmp_path)
    snap = eng.snapshot(h, tmp_path / "out", snapshot_id="u1", base_snapshot=started)
    assert snap.meta["net_rate_mbit"] == 100
    assert base.load_snapshot(tmp_path / "out").meta["net_rate_mbit"] == 100      # in its snapshot.json too


def test_a_template_build_never_sets_a_limiter(tmp_path, monkeypatch):
    for f in ("vmlinux", "rootfs.ext4", "scratch.ext4"):
        (tmp_path / f).write_text("x")
    calls = []

    class Api:
        timeout = 10.0

        def put(self, path, body=None):
            calls.append((path, body))
            if path == "/snapshot/create":
                pathlib.Path(body["snapshot_path"]).write_text("state")
                pathlib.Path(body["mem_file_path"]).write_text("mem")

        def patch(self, path, body=None):
            calls.append((path, body))

        def get(self, path):
            return {}

    class Guest:
        def ping(self):
            return {"agent": "test"}

        def exec(self, argv, timeout_ms=None, **kw):
            return {"exit_code": 0, "stdout": b"", "stderr": b""}

        def close(self):
            pass

    eng = fc.FirecrackerEngine()
    monkeypatch.setattr(eng, "_spawn", lambda *a, **kw: (None, tmp_path / "api.sock"))
    monkeypatch.setattr(eng, "_wait_api", lambda proc, path: Api())
    monkeypatch.setattr(eng, "_connect_guest", lambda path, timeout: Guest())
    monkeypatch.setattr(eng, "_kill", lambda proc: None)
    monkeypatch.setattr(eng, "version", lambda: "1.17.0")
    monkeypatch.setattr(eng, "host_fingerprint", lambda: "fp")
    tpl = base.TemplateArtifacts(name="t", kernel=tmp_path / "vmlinux", rootfs=tmp_path / "rootfs.ext4",
                                 scratch=tmp_path / "scratch.ext4", boot_args="console=ttyS0", network=True)
    snap = eng.build_snapshot(tpl, tmp_path / "snap")
    nic = [b for p, b in calls if p == "/network-interfaces/eth0"]
    assert len(nic) == 1 and "rx_rate_limiter" not in nic[0] and "tx_rate_limiter" not in nic[0]
    assert "net_rate_mbit" not in snap.meta                   # so its clones start without a cap


def test_only_firecracker_of_the_built_in_engines_caps_bandwidth():
    from sandredu import engines

    assert engines.can_limit_net("firecracker") is True
    for name in ("qemu", "cloud-hypervisor", "kernelless"):
        assert engines.can_limit_net(name) is False


# -- the owner process -----------------------------------------------------------------------------------------------
def _template_snapshot(tmp_path, network=True):
    d = tmp_path / "tpl"
    d.mkdir(exist_ok=True)
    (d / "vmstate").write_text("x")
    return base.Snapshot(id="t@fake-1", engine="fake", directory=d, files={"vmstate": "vmstate"},
                         host_fingerprint="fake-1", vcpus=1, memory_mb=512, network=network, meta={})


def _shim(tmp_path, engine, **kw):
    return core.Shim("sb-1", tmp_path / "sb", _template_snapshot(tmp_path), engine, **kw)


def _kinds(shim):
    return [(r["kind"], r["data"]) for r in shim.events(0) if r["kind"] == "vm.net_rate"]


def test_a_warm_vm_gets_its_owners_cap_while_paused_before_the_claim_resumes_it(tmp_path):
    eng = FakeEngine()
    s = _shim(tmp_path, eng)
    try:
        assert s.start(warm=True)["net_rate_mbit"] is None and eng.net_rates == []
        r = s.claim({"project_id": "p1"}, net_rate_mbit=100)
        assert eng.net_rates == [("sb-1", 100, "set", True)]          # set while the guest was still paused
        assert r["net_rate_mbit"] == 100 and "net_rate_ms" in r["timings"] and s.status()["net_rate_mbit"] == 100
        assert not eng.guests["sb-1"].paused and _kinds(s) == [("vm.net_rate", {"mbit": 100, "at": "claim"})]
    finally:
        s.destroy()


def test_a_claim_without_a_cap_changes_nothing(tmp_path):
    eng = FakeEngine()
    s = _shim(tmp_path, eng)
    try:
        s.start(warm=True)
        r = s.claim({"project_id": "p1"})
        assert r["net_rate_mbit"] is None and eng.net_rates == [] and "net_rate_ms" not in r["timings"]
        assert _kinds(s) == []
    finally:
        s.destroy()


def test_a_cap_that_cannot_be_set_fails_the_claim_before_the_vm_runs(tmp_path):
    eng = FakeEngine()
    s = _shim(tmp_path, eng)
    try:
        s.start(warm=True)
        eng.net_rate_error = base.EngineError("Firecracker said no")
        with pytest.raises(base.EngineError):
            s.claim({"project_id": "p1"}, env={"TOKEN": "t"}, net_rate_mbit=100)
        assert eng.guests["sb-1"].paused and s.state == "warm" and s.net_rate_mbit is None
        assert s.owner == {}                                  # nothing of the owner's reached the guest
    finally:
        s.destroy()


def test_a_cold_start_restores_with_its_cap(tmp_path):
    eng = FakeEngine()
    s = _shim(tmp_path, eng, net_rate_mbit=100)
    try:
        assert s.start(warm=False)["net_rate_mbit"] == 100
        assert eng.net_rates == [("sb-1", 100, "restore", True)]
        assert s.claim({"project_id": "p1"})["net_rate_mbit"] == 100 and len(eng.net_rates) == 1
        assert _kinds(s) == [("vm.net_rate", {"mbit": 100, "at": "start"})]
    finally:
        s.destroy()


class _NoCapEngine(FakeEngine):
    net_rate_limits = False


def test_an_engine_that_cannot_cap_refuses_a_cap_before_anything_runs(tmp_path):
    eng = _NoCapEngine()
    s = _shim(tmp_path, eng, net_rate_mbit=100)
    with pytest.raises(core.Unsupported):
        s.start(warm=False)
    assert eng.restores == []
    s2 = core.Shim("sb-2", tmp_path / "sb2", _template_snapshot(tmp_path), eng)
    try:
        s2.start(warm=True)
        with pytest.raises(core.Unsupported):
            s2.claim({"project_id": "p1"}, net_rate_mbit=100)
        assert eng.guests["sb-2"].paused and s2.state == "warm"
    finally:
        s2.destroy()


class _ForgetfulEngine(FakeEngine):
    """Says it caps, then restores without the cap."""

    def restore(self, snapshot, spec, resume=True):
        h = super().restore(snapshot, spec, resume)
        h.meta["net_rate_mbit"] = None
        return h


def test_a_vm_restored_without_the_cap_its_engine_promised_is_ended(tmp_path):
    eng = _ForgetfulEngine()
    s = _shim(tmp_path, eng, net_rate_mbit=100)
    with pytest.raises(base.EngineError):
        s.start(warm=False)
    assert "sb-1" not in eng.guests and s.handle is None


def test_a_vm_that_cannot_be_ended_after_its_cap_did_not_hold_is_still_refused(tmp_path):
    class Stuck(_ForgetfulEngine):
        def destroy(self, h):
            raise base.EngineError("its process would not die")

    s = _shim(tmp_path, Stuck(), net_rate_mbit=100)
    with pytest.raises(base.EngineError, match="bandwidth cap None Mbit/s, not 100"):
        s.start(warm=False)
    assert [r["data"]["error"] for r in s.events(0) if r["kind"] == "vm.stop_incomplete"] == \
        ["EngineError: its process would not die"]


def test_a_wake_from_disk_restores_with_the_sandboxs_cap(tmp_path):
    eng = FakeEngine()
    s = _shim(tmp_path, eng, net_rate_mbit=100)
    try:
        s.start(warm=False)
        s.claim({"project_id": "p1"})
        s.suspend()
        assert s.state == "suspended"
        s.resume(reason="api")
        assert s.state == "running"
        assert eng.net_rates[-1] == ("sb-1", 100, "restore", True) and s.handle.meta["net_rate_mbit"] == 100
    finally:
        s.destroy()


def test_the_owner_process_takes_its_cap_from_its_config_and_the_claim_over_its_socket(tmp_path):
    from sandredu.shim import server

    eng = FakeEngine()
    s = _shim(tmp_path, eng)
    try:
        s.start(warm=True)
        r = server.dispatch(s, {"op": "claim", "owner": {"project_id": "p1"}, "net_rate_mbit": 25}, lambda: None)
        assert r["net_rate_mbit"] == 25 and server.dispatch(s, {"op": "status"}, lambda: None)["net_rate_mbit"] == 25
    finally:
        s.destroy()


# -- the agent -------------------------------------------------------------------------------------------------------
def test_the_agent_fails_a_claim_whose_owner_process_did_not_set_the_cap(monkeypatch):
    a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
    # a claim records itself while it runs, under the agent's cleanup lock (a save waits for claims under way: D20)
    a._cleanups_lock, a._claiming = threading.Lock(), set()
    a.netinfo = {}                  # no network handle: a VM on no project's network (AgentManager._hand_over)
    old = types.SimpleNamespace(call=lambda op, **kw: {"state": "running", "timings": {}})   # from before caps
    monkeypatch.setattr(a, "_shim", lambda sid: old, raising=False)
    monkeypatch.setattr(a, "_ready_after", lambda sid: None, raising=False)
    with pytest.raises(Exception, match="did not set its bandwidth cap of 100 Mbit/s"):
        a.claim(None, "sb-1", {"project_id": "p1"}, net_rate_mbit=100)
    # without a cap, the same owner process claims as before
    assert a.claim(None, "sb-1", {"project_id": "p1"})["state"] == "running"


# -- the API ---------------------------------------------------------------------------------------------------------
def _template(stack, warm=True):
    from sandredu.conf import CONF

    CONF.set_override("keep_warm_running", "none", group="agent")
    st, body = call(stack["app"], "POST", "/v1/templates",
                    {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]), "vcpus": 1,
                     "memory_mb": 512, "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    if warm:
        assert stack["conductor"].plan_warm()["created"] == 2
        wait_warm(2)


def _engine_of(stack) -> FakeEngine:
    return stack["agent"].engines["fake"]


def test_a_warm_create_with_a_cap_sets_it_at_the_claim_and_shows_it(stack):
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    assert st == 201, body
    sb = body["sandbox"]
    assert sb["timings"]["path"] == "warm" and sb["net_rate_mbit"] == 100
    assert [r[1:] for r in _engine_of(stack).net_rates if r[0] == sb["id"]] == [(100, "set", True)]
    st, got = call(stack["app"], "GET", f"/v1/sandboxes/{sb['id']}")
    assert st == 200 and got["sandbox"]["net_rate_mbit"] == 100
    assert db.sandbox_get(context.get_admin_context(), sb["id"])["decision"]["net_rate_mbit"] == 100


def test_a_create_without_a_cap_is_as_before(stack):
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    assert body["sandbox"]["net_rate_mbit"] is None and _engine_of(stack).net_rates == []
    assert "net_rate_mbit" not in db.sandbox_get(context.get_admin_context(), body["sandbox"]["id"])["decision"]
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": None})
    assert st == 201 and body["sandbox"]["net_rate_mbit"] is None and _engine_of(stack).net_rates == []


def test_a_cold_create_with_a_cap_restores_with_it(stack):
    _template(stack, warm=False)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 40})
    assert st == 201, body
    sb = body["sandbox"]
    assert sb["timings"]["path"] == "cold" and sb["net_rate_mbit"] == 40
    assert [r[1:3] for r in _engine_of(stack).net_rates if r[0] == sb["id"]] == [(40, "restore")]


@pytest.mark.parametrize("bad", [0, 10001, "100", True, 2.5])
def test_a_bad_cap_is_refused_before_anything_is_claimed(stack, bad):
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": bad})
    assert st == 400 and "net_rate_mbit" in body["errors"][0]["detail"], body
    assert len(db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)) == 2


def test_a_cap_on_an_engine_that_cannot_cap_is_refused(stack, monkeypatch):
    from sandredu import engines

    _template(stack)
    monkeypatch.setattr(engines, "can_limit_net", lambda name: False)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    assert st == 400 and "cannot have a bandwidth cap" in body["errors"][0]["detail"], body


def test_a_claim_that_does_not_set_the_cap_is_dropped_and_the_create_goes_cold(stack, monkeypatch):
    _template(stack)
    agent = stack["agent"]
    real = agent.claim

    def old_owner_process(ctx, sandbox_id, owner, **kw):
        kw.pop("net_rate_mbit", None)                          # as an owner process from before caps
        r = real(ctx, sandbox_id, owner, **kw)
        r.pop("net_rate_mbit", None)
        return r

    monkeypatch.setattr(agent, "claim", old_owner_process)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    assert st == 201, body
    sb = body["sandbox"]
    assert sb["timings"]["path"] == "cold" and sb["timings"]["cold_reason"] == "warm_claim_failed"
    assert sb["net_rate_mbit"] == 100


def test_a_cold_create_by_a_conductor_from_before_caps_is_deleted(stack, monkeypatch):
    _template(stack, warm=False)
    conductor = stack["conductor"]
    real = conductor.create_sandbox

    def old_conductor(ctx, request):
        request = {k: v for k, v in request.items() if k != "net_rate_mbit"}
        return real(ctx, request)

    monkeypatch.setattr(conductor, "create_sandbox", old_conductor)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    assert st >= 500 and "bandwidth cap" in body["errors"][0]["detail"], body
    live = [s for s in db.sandbox_list(context.get_admin_context()) if s["status"] not in ("deleted", "deleting")]
    assert live == []


def test_the_conductor_fails_a_build_whose_agent_did_not_set_the_cap(stack, monkeypatch):
    _template(stack, warm=False)
    agent = stack["agent"]
    real = agent.build_sandbox

    def old_agent(ctx, sandbox, template, owner, env=None):
        r = real(ctx, sandbox, template, owner, env)
        r.pop("net_rate_mbit", None)
        return r

    monkeypatch.setattr(agent, "build_sandbox", old_agent)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    assert st >= 500, body
    rows = db.sandbox_list(context.get_admin_context(), statuses=["error"])
    assert rows and "did not set its bandwidth cap" in rows[0]["fault"]


def _action(stack, sid, action, **kw):
    return call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": action, **kw})


def test_a_fork_keeps_its_parents_cap_unless_its_body_names_one(stack):
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    assert st == 201, body
    parent = body["sandbox"]["id"]
    eng = _engine_of(stack)
    st, r = _action(stack, parent, "fork")
    assert st == 201, r
    kept = r["sandbox"]
    assert kept["net_rate_mbit"] == 100
    assert [x[1:3] for x in eng.net_rates if x[0] == kept["id"]] == [(100, "restore")]
    st, r = _action(stack, parent, "fork", net_rate_mbit=None)          # null: none, its snapshot's cap removed
    assert st == 201, r
    free = r["sandbox"]
    assert free["net_rate_mbit"] is None
    assert [x[1:3] for x in eng.net_rates if x[0] == free["id"]] == [(None, "restore")]
    st, r = _action(stack, parent, "fork", net_rate_mbit=20)
    assert st == 201 and r["sandbox"]["net_rate_mbit"] == 20, r
    st, r = _action(stack, parent, "fork", net_rate_mbit=0)
    assert st == 400 and "net_rate_mbit" in r["errors"][0]["detail"], r


def test_a_create_from_a_snapshot_has_only_the_cap_it_names(stack):
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    parent = body["sandbox"]["id"]
    st, s = call(stack["app"], "POST", f"/v1/sandboxes/{parent}/snapshots", {"name": "s"})
    assert st == 201, s
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"snapshot": s["snapshot"]["id"]})
    assert st == 201, body
    child = body["sandbox"]
    assert child["net_rate_mbit"] is None
    assert [x[1:3] for x in _engine_of(stack).net_rates if x[0] == child["id"]] == [(None, "restore")]


def test_a_suspended_sandbox_wakes_with_its_cap(stack):
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    sid = body["sandbox"]["id"]
    assert _action(stack, sid, "suspend")[0] == 200
    assert _action(stack, sid, "resume")[0] == 200
    eng = _engine_of(stack)
    assert [x[1:3] for x in eng.net_rates if x[0] == sid] == [(100, "set"), (100, "restore")]
    assert call(stack["app"], "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["net_rate_mbit"] == 100


# -- the egress log: every TCP connection is counted, open ones too ------------------------------------------------
# redu's EgressPolicy {default_action: allow, rules: [deny ports 25, 465, 587]} as it compiles it (egress.ts)
MAIL_DENIED = [{"id": "egress-1", "source": "net", "kind": "egress.connect", "match": {"dst_port": "^(25|465|587)$"},
                "action": "deny"}]


def _proxy(rules):
    log = []
    rs = RuleSet(rules)
    p = EgressProxy("ns-test", log_event=lambda src, kind, data: log.append((src, kind, data)) or {"seq": len(log)},
                    decide=lambda data: rs.evaluate("net", "egress.connect", data), peek_timeout=0.05)
    return p, log


def _through(p, monkeypatch, port, payload=b"", reply=b""):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    real_port = srv.getsockname()[1]
    monkeypatch.setattr(egress, "original_dst", lambda conn: ("198.51.100.7", port))
    monkeypatch.setattr(p, "_local", lambda ip, port_: False)
    real = socket.create_connection
    monkeypatch.setattr(egress.socket, "create_connection",
                        lambda addr, timeout=None: real(("127.0.0.1", real_port), timeout=timeout))
    guest, inner = socket.socketpair()
    p._open += 1
    t = threading.Thread(target=p._handle_counted, args=(inner,), daemon=True)
    t.start()
    srv.settimeout(0.5)
    try:
        try:
            upstream, _ = srv.accept()
        except socket.timeout:
            upstream = None                                   # refused before connecting
        if upstream is not None:
            guest.sendall(payload)
            got = b""
            while len(got) < len(payload):
                got += upstream.recv(65536)
            upstream.sendall(reply)
            upstream.close()
            back = b""
            while len(back) < len(reply):
                back += guest.recv(65536)
        guest.close()
        t.join(5)
    finally:
        srv.close()


def test_with_default_allow_every_connection_is_logged_and_counted_not_only_rule_matches(monkeypatch):
    p, log = _proxy(MAIL_DENIED)
    _through(p, monkeypatch, 443, b"x" * 1000, b"y" * 3000)           # no rule matches it
    _through(p, monkeypatch, 25)                                      # the deny rule matches it
    kinds = [(k, d.get("dst_port")) for _, k, d in log if k in ("egress.connect", "rule.deny")]
    assert kinds == [("egress.connect", 443), ("egress.connect", 25), ("rule.deny", 25)]
    closes = [d for _, k, d in log if k == "egress.close"]
    assert len(closes) == 1 and closes[0]["seq"] == 1
    assert (closes[0]["bytes_up"], closes[0]["bytes_down"]) == (1000, 3000)
    assert p.totals() == {"bytes_up": 1000, "bytes_down": 3000}


def test_the_totals_are_written_as_they_pass_each_step_and_at_the_end(monkeypatch):
    monkeypatch.setattr(egress, "BYTES_STEP", 4096)
    p, log = _proxy([])
    _through(p, monkeypatch, 443, b"a" * 3000, b"b" * 2000)
    totals = [d for _, k, d in log if k == "egress.bytes"]
    # one record, once the totals passed the step: while the connection was open, before its egress.close (the two
    # directions are counted by two threads, so which bytes it holds beyond the step depends on their order)
    assert len(totals) == 1 and totals[0]["open"] == 1, totals
    assert 4096 <= totals[0]["bytes_up"] + totals[0]["bytes_down"] <= 5000
    assert [k for _, k, _ in log].index("egress.bytes") < [k for _, k, _ in log].index("egress.close")
    p.stop()
    last = [d for _, k, d in log if k == "egress.bytes"][-1]
    assert (last["bytes_up"], last["bytes_down"]) == (3000, 2000)
    n = len(log)
    p.stop()                                                  # nothing new: no record
    assert len(log) == n


def test_the_totals_of_slow_traffic_are_written_once_a_minute(monkeypatch):
    p, log = _proxy([])
    p._count(10, 20)
    assert [k for _, k, _ in log] == []                       # under the step: not yet
    p._flush_bytes(egress.BYTES_EVERY_S)                      # what the ticker does: not a minute yet
    assert [k for _, k, _ in log] == []
    p._bytes_noted_at -= egress.BYTES_EVERY_S
    p._flush_bytes(egress.BYTES_EVERY_S)                      # a minute has passed
    assert log[-1][1:] == ("egress.bytes", {"bytes_up": 10, "bytes_down": 20, "open": 0})
    p._bytes_noted_at -= egress.BYTES_EVERY_S
    p._flush_bytes(egress.BYTES_EVERY_S)                      # unchanged: no second record
    assert len(log) == 1


def test_a_running_total_is_no_activity_for_idle_pause(tmp_path):
    s = _shim(tmp_path, FakeEngine())
    try:
        s.start(warm=False)
        s._last_busy = 0.0
        s._log_net("net", "egress.bytes", {"bytes_up": 1, "bytes_down": 1, "open": 0})
        assert s._last_busy == 0.0
        s._log_net("net", "egress.connect", {"dst_ip": "198.51.100.7", "dst_port": 443})
        assert s._last_busy > 0.0
        assert [r["kind"] for r in s.events(0)][-2:] == ["egress.bytes", "egress.connect"]
    finally:
        s.destroy()


# -- the review of 55a9bfc..80b9ea5 ----------------------------------------------------------------------------------
def _carrying_snapshot(tmp_path, cap):
    d = tmp_path / "usnap"
    d.mkdir(exist_ok=True)
    (d / "vmstate").write_text("x")
    return base.Snapshot(id="u1", engine="fake", directory=d, files={"vmstate": "vmstate"}, host_fingerprint="fake-1",
                         vcpus=1, memory_mb=512, network=True, meta={"kind": "user", "net_rate_mbit": cap})


def test_an_owner_process_made_without_a_cap_keeps_the_one_its_snapshot_carries(tmp_path):
    """Finding 2: an agent from before caps writes no key, and a conductor from before passes none; the snapshot's cap
    stays (it was removed, and a fork of a capped sandbox ran uncapped until it was deleted). Only None removes it."""
    eng = FakeEngine()
    kept = core.Shim("sb-1", tmp_path / "a", _carrying_snapshot(tmp_path, 100), eng)
    removed = core.Shim("sb-2", tmp_path / "b", _carrying_snapshot(tmp_path, 100), eng, net_rate_mbit=None)
    try:
        assert kept.start(warm=False)["net_rate_mbit"] == 100 and removed.start(warm=False)["net_rate_mbit"] is None
        assert eng.net_rates == [("sb-1", 100, "restore", True), ("sb-2", None, "restore", True)]
    finally:
        kept.destroy()
        removed.destroy()
    assert core.cap_from_config({}) is core.SNAPSHOT_CAP
    assert core.cap_from_config({"net_rate_mbit": None}) is None and core.cap_from_config({"net_rate_mbit": 5}) == 5


def test_a_fork_built_by_a_conductor_from_before_caps_keeps_its_parents_cap_until_it_is_deleted(stack, monkeypatch):
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node", "net_rate_mbit": 100})
    parent = body["sandbox"]["id"]
    conductor = stack["conductor"]
    real = conductor.create_sandbox

    def old_conductor(ctx, request):
        return real(ctx, {k: v for k, v in request.items() if k != "net_rate_mbit"})

    monkeypatch.setattr(conductor, "create_sandbox", old_conductor)
    st, r = _action(stack, parent, "fork")
    assert st >= 500 and "bandwidth cap" in r["errors"][0]["detail"], r
    child = [x for x in _engine_of(stack).net_rates if x[0] != parent]
    assert child and child[0][1:3] == (100, "restore")       # restored with the parent's cap, never without it


def test_a_fork_from_the_new_api_names_its_cap_even_when_none(stack):
    """The API says a snapshot create's cap, None included, so only an old component's row lacks the key."""
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    st, r = _action(stack, body["sandbox"]["id"], "fork")
    assert st == 201, r
    decision = db.sandbox_get(context.get_admin_context(), r["sandbox"]["id"])["decision"]
    assert "net_rate_mbit" in decision and decision["net_rate_mbit"] is None
    assert _engine_of(stack).net_rates == []                  # an uncapped snapshot: no request to the engine


def test_a_slow_event_log_never_holds_up_other_connections_bytes(monkeypatch):
    """Finding 4: the step's record was written under the lock every chunk takes."""
    monkeypatch.setattr(egress, "BYTES_STEP", 100)
    entered, release = threading.Event(), threading.Event()

    def slow_log(src, kind, data):
        entered.set()
        release.wait(5)
        return {"seq": 1}

    p = EgressProxy("ns-test", log_event=slow_log, decide=lambda data: None)
    writer = threading.Thread(target=p._count, args=(150, 0), daemon=True)
    writer.start()
    assert entered.wait(5)                                    # the record's write is held
    done = threading.Event()
    threading.Thread(target=lambda: (p._count(10, 10), done.set()), daemon=True).start()
    try:
        assert done.wait(1.0)                                 # another connection's bytes are counted meanwhile
        assert p.totals() == {"bytes_up": 160, "bytes_down": 10}
    finally:
        release.set()
        writer.join(5)


def test_a_record_taken_before_a_reset_is_never_written_after_it(monkeypatch):
    p, log = _proxy([])
    with p._bytes_lock:
        p._bytes = [500, 500]
        stale = p._take_note()
    p.reset_totals()
    p._write_note(stale)                                      # a pump thread that took its record before the claim
    assert [d for _, k, d in log if k == "egress.bytes"] == []
    p._count(7, 3)
    p.stop()
    assert [d for _, k, d in log if k == "egress.bytes"] == [{"bytes_up": 7, "bytes_down": 3, "open": 0}]


def test_a_warm_claim_starts_the_totals_again_and_says_so_when_any_were_written(tmp_path):
    """Finding 6: a warm VM's own traffic while it waited (a template's programs) counted against its owner."""
    p, log = _proxy([])
    p._count(40, 2)
    p.stop()                                                  # the pool's record, before the claim
    p.reset_totals()
    assert [d for _, k, d in log if k == "egress.bytes"] == [{"bytes_up": 40, "bytes_down": 2, "open": 0},
                                                             {"bytes_up": 0, "bytes_down": 0, "open": 0}]
    assert p.totals() == {"bytes_up": 0, "bytes_down": 0}
    quiet, qlog = _proxy([])
    quiet.reset_totals()                                      # nothing written before: no record
    assert qlog == []
    resets = []
    eng = FakeEngine()
    warm = _shim(tmp_path, eng)
    cold = core.Shim("sb-2", tmp_path / "sb2", _template_snapshot(tmp_path), eng)
    try:
        warm.start(warm=True)
        cold.start(warm=False)
        for s in (warm, cold):
            s.egress = types.SimpleNamespace(reset_totals=lambda s=s: resets.append(s.sandbox_id), stop=lambda: None)
            s.claim({"project_id": "p1"})
        assert resets == ["sb-1"]                             # a cold create counts from its start
    finally:
        warm.destroy()
        cold.destroy()


def test_relay_reports_each_chunk_as_read_before_a_transform():
    """Finding 5: an intercepted connection's totals counted the rewritten requests, its egress.close the guest's."""
    from sandredu.common.streams import relay

    a, a_peer = socket.socketpair()
    b, b_peer = socket.socketpair()
    seen = []
    a_peer.sendall(b"x" * 100)
    a_peer.shutdown(socket.SHUT_WR)
    th = threading.Thread(target=lambda: seen.append(relay(a, b, idle_s=2, transform=lambda d: d * 3,
                                                           on_bytes=lambda d, n: seen.append((d, n)))), daemon=True)
    th.start()
    got = b""
    b_peer.settimeout(2)
    while len(got) < 300:
        got += b_peer.recv(4096)
    b_peer.close()
    th.join(5)
    _why, counts = seen.pop()
    assert len(got) == 300 and counts["a2b"] == 100
    assert sum(n for d, n in seen if d == "a2b") == 100
    for x in (a, a_peer, b):
        x.close()

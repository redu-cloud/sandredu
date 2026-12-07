"""Elastic sandboxes (docs/elastic.md, D13): a running sandbox resized within its template's range. The range's checks,
Firecracker's part (an elastic template's build, virtio-mem and the cgroup caps), the owner process's (the guest's
vCPUs online around the engine's part, and what a failure leaves), and the API's (one resize at a time, the size
read under the take, quota and its recheck, Placement and the row before growing and after, 409, 413 and 502)."""

import datetime
import json
import pathlib
import uuid

import pytest

from sandredu import engines as engines_mod
from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.engines import base
from sandredu.engines.firecracker import FirecrackerEngine
from sandredu.guest_client import GuestError
from sandredu.shim.core import InvalidState, Shim
from tests.unit.fakes import FakeEngine
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)

EL = {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2048}


# --- the range ------------------------------------------------------------------------------------------------------

def test_the_range_a_template_sets_is_checked_against_a_size():
    assert base.elastic_range({"elastic": EL}, 1, 512) == EL
    assert base.elastic_range({"elastic": EL}, 4, 2048) == EL
    assert base.elastic_range(None, 1, 512) is None and base.elastic_range({}, 1, 512) is None
    # a range that changes nothing at this size is still a range (second review: None here, a range at another size)
    same = {"max_vcpus": 2, "min_memory_mb": 512, "max_memory_mb": 512}
    assert base.elastic_range({"elastic": same}, 2, 512) == same == base.elastic_range({"elastic": same}, 1, 512)
    for bad, why in (({**EL, "max_vcpus": 0}, "max_vcpus"), ({**EL, "max_vcpus": 65}, "max_vcpus"),
                     ({**EL, "min_memory_mb": 1024}, "min_memory_mb"), ({**EL, "max_memory_mb": 256}, "max_memory_mb"),
                     ({**EL, "min_memory_mb": 64}, "min_memory_mb"),
                     ({**EL, "max_memory_mb": 2047}, "blocks"), ({**EL, "min_memory_mb": 511}, "blocks"),
                     ({**EL, "cpus": 2}, "does not know"), ({**EL, "max_vcpus": "x"}, "whole"),
                     # review of e30ca54: a key left out took the size checked against, so ranges differed
                     ({"max_vcpus": 2}, "needs all"), ({}, "needs all")):
        with pytest.raises(ValueError, match=why):
            base.elastic_range({"elastic": bad}, 1, 512)
    with pytest.raises(ValueError, match="object"):
        base.elastic_range({"elastic": [4]}, 1, 512)
    with pytest.raises(ValueError, match="max_vcpus"):
        base.elastic_range({"elastic": EL}, 5, 512)
    assert base.online_count("0-1,3") == 3 and base.online_count("0") == 1


TOP = {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 8192}     # redu's limits for ubuntu-node (21 Nov)


def test_each_sandbox_gets_its_own_range_from_the_size_it_is_created_at():
    """21 Nov 2026: a range per sandbox, its VM booting with the memory it was created with, up to min(the
    template's top, 4 x that); the floor is the lowest the 4x rule allows for that top. A template whose top is at
    most 4 times its floor (every elastic template before this) gives every sandbox its whole range, as before."""
    def mem(m):
        r = base.elastic_range({"elastic": TOP}, 1, m)
        assert r["max_vcpus"] == 4
        return r["min_memory_mb"], r["max_memory_mb"]
    assert mem(512) == (512, 2048) and mem(1024) == (1024, 4096) and mem(2048) == (2048, 8192)
    assert mem(4096) == (2048, 8192) and mem(8192) == (2048, 8192) and mem(3000) == (2048, 8192)
    assert mem(514) == (514, 2056)
    for m in (512, 1024, 1536, 2048):
        assert base.elastic_range({"elastic": EL}, 1, m) == EL
    # a template with no quarter rule of its own any more: the rule holds per sandbox
    assert base.elastic_range({"elastic": {**EL, "min_memory_mb": 256}}, 1, 512) == \
        {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2048}
    assert base.elastic_setting({"elastic": TOP}) == TOP and base.elastic_setting(None) is None
    for setting in (TOP, EL, {"max_vcpus": 2, "min_memory_mb": 511, "max_memory_mb": 9001},
                    {"max_vcpus": 1, "min_memory_mb": 128, "max_memory_mb": 262144}):
        lo, hi = setting["min_memory_mb"], setting["max_memory_mb"]
        for m in range(lo, hi + 1, 2 * 7):
            r = base.elastic_range({"elastic": setting}, 1, m)
            f, t = r["min_memory_mb"], r["max_memory_mb"]
            assert lo <= f <= m <= t <= hi, (setting, m, r)
            assert t <= base.TOP_PER_BOOT * f and (t - f) % 2 == 0 and (m - f) % 2 == 0, (setting, m, r)
            # the top is the one asked for, short of at most a block
            assert min(hi, 4 * m) - t < 2, (setting, m, r)
    assert base.range_view(base.elastic_range({"elastic": TOP}, 2, 512)) == \
        {"min_vcpus": 1, "max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2048, "memory_step_mb": 2}
    assert base.range_view(None) is None
    assert base.public_range({**EL, "region_mib": 1536}) == EL and base.public_range(None) is None


def test_resize_is_offered_only_where_the_vcpu_cap_can_hold():
    """Review of e30ca54: without the jailer's cgroup an elastic VM has no vCPU cap, and root in the guest could
    bring every vCPU online; such a host builds its sandboxes without the range."""
    assert FirecrackerEngine(use_jailer=True, cgroup_limits=True).capabilities().resize is True
    assert FirecrackerEngine(use_jailer=False).capabilities().resize is False
    assert FirecrackerEngine(use_jailer=True, cgroup_limits=False).capabilities().resize is False
    assert engines_mod.can_resize("firecracker") and not engines_mod.can_resize("kernelless")


# --- Firecracker ----------------------------------------------------------------------------------------------------

class FakeAPI:
    """Firecracker's API as far as elastic memory goes: the guest plugs what is asked at once, or stops at `reach`
    MiB of the region; `fail_get` makes reads fail; each request notes the cgroup's caps as they were when it came."""

    def __init__(self, cg=None, reach=None, fail_get=False):
        self.calls, self.cg, self.reach, self.fail_get = [], cg, reach, fail_get
        self.requested = self.plugged = 0

    def _caps(self):
        if self.cg is None:
            return None
        return tuple((self.cg / f).read_text() if (self.cg / f).is_file() else None for f in ("cpu.max", "memory.max"))

    def put(self, path, body=None):
        self.calls.append(("PUT", path, body, self._caps()))

    def patch(self, path, body=None):
        self.calls.append(("PATCH", path, body, self._caps()))
        if path == "/hotplug/memory":
            self.requested = body["requested_size_mib"]
            self.plugged = self.requested if self.reach is None else self.reach

    def get(self, path):
        assert path == "/hotplug/memory"
        if self.fail_get:
            raise OSError("the VMM's API did not answer")
        return {"plugged_size_mib": self.plugged, "requested_size_mib": self.requested}


def _fc(tmp_path, monkeypatch, api, size, plugged=None):
    engine = FirecrackerEngine(memory_overhead_mb=128)
    cg = tmp_path / "cg"
    cg.mkdir(exist_ok=True)
    api.cg = cg
    api.plugged = api.requested = size["memory_mb"] - EL["min_memory_mb"] if plugged is None else plugged
    monkeypatch.setattr(engine, "_cgroup", lambda h: cg)
    monkeypatch.setattr(engine, "_api", lambda h: api)
    h = base.VMHandle(engine="firecracker", sandbox_id="s1", workdir=tmp_path, api_socket=tmp_path / "api.sock",
                      meta={"elastic": {**EL, "region_mib": 1536}, "size": dict(size)})
    return engine, h, cg


def test_firecracker_grows_the_caps_before_the_guest_plugs_memory(tmp_path, monkeypatch):
    api = FakeAPI()
    engine, h, cg = _fc(tmp_path, monkeypatch, api, {"vcpus": 1, "memory_mb": 512})
    assert engine.resize(h, 2, 1024, timeout=1)["memory_mb"] == 1024
    patch = [c for c in api.calls if c[0] == "PATCH"]
    assert patch == [("PATCH", "/hotplug/memory", {"requested_size_mib": 512},
                      ("200000 100000", str((1024 + 128) << 20)))], api.calls
    assert h.meta["size"] == {"vcpus": 2, "memory_mb": 1024}


def test_firecracker_keeps_what_a_guest_would_not_give_back_and_stops_asking(tmp_path, monkeypatch):
    """A shrink the guest cannot finish (pages it cannot move): the request goes back to what it plugged, so it
    stops trying, and the memory cap comes down to what it has, not to what was asked. The vCPU cap comes down only
    after the memory went (a lower cap first made the unplug slower)."""
    api = FakeAPI(reach=256)
    engine, h, cg = _fc(tmp_path, monkeypatch, api, {"vcpus": 2, "memory_mb": 1536})
    (cg / "cpu.max").write_text("200000 100000")
    out = engine.resize(h, 1, 512, timeout=0.2)
    assert out == {"vcpus": 1, "memory_mb": 768, "ms": out["ms"]}
    patches = [c for c in api.calls if c[0] == "PATCH"]
    assert [c[2] for c in patches] == [{"requested_size_mib": 0}, {"requested_size_mib": 256}]
    assert patches[0][3][0] == "200000 100000"                          # the vCPU cap still up during the unplug
    assert (cg / "memory.max").read_text() == str((768 + 128) << 20) and (cg / "cpu.max").read_text() == "100000 100000"
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 768}


def test_firecracker_sets_its_caps_to_what_the_vm_has_when_it_fails_half_way(tmp_path, monkeypatch):
    """Review of e30ca54: a failure after the caps were written left them up (or down) and the size unrecorded. Now
    the vCPU cap goes back to the count the guest keeps, and the memory is read back (and the request set to it), or,
    when the VMM does not answer, counted at the larger of before and asked, which it may still reach."""
    api = FakeAPI()
    engine, h, cg = _fc(tmp_path, monkeypatch, api, {"vcpus": 1, "memory_mb": 512})
    (cg / "cpu.max").write_text("100000 100000")
    api.fail_get = True
    with pytest.raises(OSError):
        engine.resize(h, 3, 1536, timeout=1)
    assert (cg / "cpu.max").read_text() == "100000 100000"
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 1536}                # it may still plug that much
    assert (cg / "memory.max").read_text() == str((1536 + 128) << 20)
    api2 = FakeAPI()
    (tmp_path / "b").mkdir()
    engine2, h2, cg2 = _fc(tmp_path / "b", monkeypatch, api2, {"vcpus": 1, "memory_mb": 512})
    real_get = api2.get
    calls = {"n": 0}

    def get_once_then(path):                    # the plug's first read fails, the read-back after works
        calls["n"] += 1
        if calls["n"] == 1:
            api2.plugged = 256                  # the guest got half way
            raise OSError("timed out")
        return real_get(path)

    api2.get = get_once_then
    with pytest.raises(OSError):
        engine2.resize(h2, 3, 1536, timeout=1)
    assert h2.meta["size"] == {"vcpus": 1, "memory_mb": 768}
    assert api2.requested == 256 and (cg2 / "cpu.max").read_text() == "100000 100000"
    assert (cg2 / "memory.max").read_text() == str((768 + 128) << 20)


def test_firecracker_sets_each_cap_back_on_its_own(tmp_path, monkeypatch):
    """Second review: the two caps were set back in one try, so a failed vCPU cap write left the memory cap up."""
    api = FakeAPI()
    engine, h, cg = _fc(tmp_path, monkeypatch, api, {"vcpus": 1, "memory_mb": 512})
    (cg / "cpu.max").mkdir()                    # every write of the vCPU cap fails
    with pytest.raises(OSError):
        engine.resize(h, 2, 1024, timeout=1)
    assert (cg / "memory.max").read_text() == str((512 + 128) << 20)           # back to what the VM has
    assert h.meta["size"] == {"vcpus": 1, "memory_mb": 512}


def test_firecracker_refuses_a_vm_without_a_range_a_cap_or_a_size_inside_it(tmp_path, monkeypatch):
    engine, h, _ = _fc(tmp_path, monkeypatch, FakeAPI(), {"vcpus": 1, "memory_mb": 512})
    for v, m in ((5, 512), (1, 2050), (1, 510), (1, 513)):
        with pytest.raises(ValueError, match="outside"):
            engine.resize(h, v, m)
    monkeypatch.setattr(engine, "_cgroup", lambda h: None)
    with pytest.raises(base.Unsupported, match="cgroup"):
        engine.resize(h, 2, 512)
    h.meta["elastic"] = None
    with pytest.raises(base.Unsupported, match="not elastic"):
        engine.resize(h, 1, 512)


class _Guest:
    def __init__(self, api):
        self.execs, self.api = [], api

    def ping(self):
        return {"agent": "test"}

    def exec(self, argv, **kw):
        self.execs.append((list(argv), len(self.api.calls)))
        if base.GUEST_CPUS in argv:
            n = int(argv[-1])
            return {"exit_code": 0, "stdout": (b"0" if n == 1 else f"0-{n - 1}".encode()), "stderr": b""}
        return {"exit_code": 0, "stdout": b"", "stderr": b""}

    def close(self):
        pass


def _build(tmp_path, monkeypatch, extra, warmup=None):
    for f in ("vmlinux", "rootfs.ext4", "scratch.ext4"):
        (tmp_path / f).write_text("x")
    engine = FirecrackerEngine()
    api = FakeAPI()
    guest = _Guest(api)

    def snapshot_create(path, body=None):
        api.calls.append(("PUT", path, body, None))
        if path == "/snapshot/create":
            pathlib.Path(body["snapshot_path"]).write_text("state")
            pathlib.Path(body["mem_file_path"]).write_text("mem")

    api.put = snapshot_create
    monkeypatch.setattr(engine, "_spawn", lambda *a, **kw: (None, tmp_path / "api.sock"))
    monkeypatch.setattr(engine, "_wait_api", lambda proc, path: api)
    monkeypatch.setattr(engine, "_connect_guest", lambda path, timeout: guest)
    monkeypatch.setattr(engine, "_kill", lambda proc: None)
    monkeypatch.setattr(engine, "version", lambda: "1.17.0")
    monkeypatch.setattr(engine, "host_fingerprint", lambda: "fp")
    tpl = base.TemplateArtifacts(name="t", kernel=tmp_path / "vmlinux", rootfs=tmp_path / "rootfs.ext4",
                                 scratch=tmp_path / "scratch.ext4", boot_args="console=ttyS0", vcpus=2,
                                 memory_mb=1024, network=False, extra=extra)
    return engine.build_snapshot(tpl, tmp_path / "snap", warmup=(lambda g: warmup(g, api)) if warmup else None), \
        api, guest


def test_an_elastic_template_boots_at_the_top_of_its_range_and_snapshots_at_its_size(tmp_path, monkeypatch):
    """Booted with max_vcpus vCPUs, the floor of its memory and the rest of the range as a virtio-mem region (whole
    128 MiB slots, set before the start), with plugged memory online and removable; its own memory is plugged and
    the vCPUs above its count go offline before its warm-up (review of e30ca54: the warm-up ran on the floor's
    memory) and its snapshot, so a VM restored from it starts at its size."""
    at_warmup = []
    snap, api, guest = _build(tmp_path, monkeypatch,
                              {"elastic": {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2000}},
                              warmup=lambda g, api: at_warmup.append([c[1] for c in api.calls]))
    put = {c[1]: c[2] for c in api.calls if c[0] == "PUT"}
    assert put["/machine-config"] == {"vcpu_count": 4, "mem_size_mib": 512, "smt": False}
    assert put["/hotplug/memory"] == {"total_size_mib": 1536}           # 1488 MiB of range in whole slots
    assert "memhp_default_state=online_movable" in put["/boot-source"]["boot_args"]
    order = [c[1] for c in api.calls]
    assert order.index("/hotplug/memory") < order.index("/actions"), order       # before the start
    assert [c[2] for c in api.calls if c[0] == "PATCH" and c[1] == "/hotplug/memory"] == [{"requested_size_mib": 512}]
    assert at_warmup and at_warmup[0].count("/hotplug/memory") == 2, at_warmup   # set, then plugged: before warm-up
    cpus = [e for e in guest.execs if base.GUEST_CPUS in e[0]]
    assert cpus and cpus[0][0][-1] == "2" and cpus[0][0][:2] == ["/usr/bin/env", "-i"]
    assert snap.vcpus == 2 and snap.memory_mb == 1024
    assert snap.meta["elastic"] == {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2000, "region_mib": 1536}
    assert json.loads((tmp_path / "snap" / "snapshot.json").read_text())["meta"]["elastic"]["region_mib"] == 1536


def test_a_plain_template_boots_as_before(tmp_path, monkeypatch):
    snap, api, guest = _build(tmp_path, monkeypatch, {})
    put = {c[1]: c[2] for c in api.calls if c[0] == "PUT"}
    assert put["/machine-config"] == {"vcpu_count": 2, "mem_size_mib": 1024, "smt": False}
    assert "/hotplug/memory" not in put and "memhp" not in put["/boot-source"]["boot_args"]
    assert [e[0] for e in guest.execs] == [["sync"]] and snap.meta["elastic"] is None


# --- the owner process ----------------------------------------------------------------------------------------------

def _shim(engine, elastic=EL, vcpus=2, memory_mb=1024):
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", vcpus=vcpus,
                                 memory_mb=memory_mb, network=False, extra={"elastic": elastic} if elastic else {})
    snap = engine.build_snapshot(tpl, root / f"snap-{uuid.uuid4().hex[:6]}")
    sid = str(uuid.uuid4())
    shim = Shim(sid, root / sid[:8], snap, engine)
    shim.start(warm=False)
    return shim


def test_the_guests_vcpus_go_offline_before_the_caps_shrink_and_online_after_they_grow():
    engine = FakeEngine()
    shim = _shim(engine)
    seen = []
    real = engine.resize

    def resize(h, vcpus, memory_mb, timeout=30.0):
        seen.append(("engine", engine.guests[shim.sandbox_id].cpus_online))
        return real(h, vcpus, memory_mb, timeout)

    engine.resize = resize
    out = shim.resize(1, 512)
    assert out["vcpus"] == 1 and out["memory_mb"] == 512 and out["from"] == {"vcpus": 2, "memory_mb": 1024}
    assert seen == [("engine", 1)]                      # offline first
    out = shim.resize(3, 2048)
    assert seen[-1] == ("engine", 1) and engine.guests[shim.sandbox_id].cpus_online == 3     # online after
    assert [e["data"]["vcpus"] for e in shim.events() if e["kind"] == "sandbox.resized"] == [1, 3]
    shim.destroy()


def test_the_owner_process_refuses_what_it_cannot_do():
    engine = FakeEngine()
    shim = _shim(engine)
    with pytest.raises(InvalidState, match="outside"):
        shim.resize(5, 1024)
    with pytest.raises(InvalidState, match="outside"):
        shim.resize(1, 1025)
    shim.pause()
    with pytest.raises(InvalidState, match="paused"):
        shim.resize(1, 512)
    shim.destroy()
    plain = _shim(engine, elastic=None)
    with pytest.raises(InvalidState, match="built without an elastic range"):
        plain.resize(1, 512)
    plain.destroy()
    assert engine.resizes == []


def test_an_engine_failure_before_any_change_is_a_guest_error_and_brings_the_vcpus_back():
    engine = FakeEngine()
    shim = _shim(engine)
    engine.resize_error = base.EngineError("the VMM did not answer")
    with pytest.raises(GuestError, match="nothing changed"):
        shim.resize(1, 512)
    assert engine.guests[shim.sandbox_id].cpus_online == 2
    shim.destroy()


def test_an_engine_failure_after_a_change_is_answered_with_the_size_it_left():
    """Review of e30ca54: raised after the engine changed the VM, and the API gave the booking back while the VM kept
    what it got. The answer is now the size the engine left, with the error."""
    engine = FakeEngine()
    shim = _shim(engine)
    engine.resize_partial = {"vcpus": 2, "memory_mb": 1536}
    out = shim.resize(2, 2048)
    assert (out["vcpus"], out["memory_mb"]) == (2, 1536) and "half way" in out["error"], out
    shim.destroy()


def test_a_guest_that_does_not_take_its_new_vcpus_goes_back_to_its_count():
    """Review of e30ca54: the caps grew and the memory was plugged, the guest's vCPU step failed, and the VM kept the
    larger caps unbooked. The guest's count and the cap go back; the memory stays as it went; the answer says so."""
    engine = FakeEngine()
    shim = _shim(engine)
    engine.guests[shim.sandbox_id].cpus_refuse = 3
    out = shim.resize(3, 1536)
    assert (out["vcpus"], out["memory_mb"]) == (2, 1536) and "did not set 3" in out["error"], out
    assert engine.guests[shim.sandbox_id].cpus_online == 2
    assert engine.resizes[-1] == (shim.sandbox_id, 2, 1536)            # the cap back down
    shim.destroy()


def test_a_shrink_whose_guest_step_fails_brings_back_the_vcpus_it_took():
    engine = FakeEngine()
    shim = _shim(engine, vcpus=3, memory_mb=1024)
    engine.guests[shim.sandbox_id].cpus_refuse = 1          # it took two offline, then failed
    with pytest.raises(GuestError):
        shim.resize(1, 1024)
    assert engine.guests[shim.sandbox_id].cpus_online == 3 and engine.resizes == []
    shim.destroy()


def test_a_guest_cpus_script_that_did_not_run_is_a_guest_error():
    """LD_TRACE_LOADED_OBJECTS in the sandbox's env makes /usr/bin/env list its libraries and exit 0 without running
    the script (review of 90dd26f, for the volume scripts): its output is no CPU list, which is a GuestError here, not
    a ValueError from parsing it."""
    engine = FakeEngine()
    shim = _shim(engine)
    engine.guests[shim.sandbox_id].cpus_trace = True
    with pytest.raises(GuestError, match="did not set 1 vCPUs online"):
        shim.resize(1, 1024)
    assert base.cpus_online(b"\tlinux-vdso.so.1\n") is None and base.cpus_online(b"") is None
    assert base.cpus_online(b"noise\n0-2\n") == 3
    shim.destroy()


# --- the API --------------------------------------------------------------------------------------------------------

@pytest.fixture
def elastic(stack):  # noqa: F811
    app = stack["app"]
    for name, extra in (("e", {"elastic": EL}), ("plain", None)):
        st, body = call(app, "POST", "/v1/templates", {"name": name, "engine": "fake", "local_path": str(stack["tdir"]),
                                                       "vcpus": 1, "memory_mb": 512, "extra": extra,
                                                       "visibility": "public"}, roles="admin,member,reader")
        assert st == 201, body
    engine = stack["agent"].engines["fake"]
    return {**stack, "engine": engine}


def _create(e, template="e"):
    st, body = call(e["app"], "POST", "/v1/sandboxes", {"template": template})
    assert st == 201, body
    return body["sandbox"]["id"]


def _booked(e, sid):
    allocs = e["conductor"].placement.get_allocations(sid)["allocations"]
    res = {k: v for a in allocs.values() for k, v in a["resources"].items()}
    return res.get("VCPU"), res.get("MEMORY_MB")


def _row(sid):
    row = db.sandbox_get(context.get_admin_context(), sid)
    return row["vcpus"], row["memory_mb"]


def _resize(e, sid, **size):
    return call(e["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "resize", **size})


def test_a_running_sandbox_grows_and_shrinks_and_its_booking_follows(elastic):
    sid = _create(elastic)
    assert _booked(elastic, sid) == (1, 512)
    st, body = _resize(elastic, sid, vcpus=3, memory_mb=1536)
    assert st == 200, body
    assert (body["sandbox"]["vcpus"], body["sandbox"]["memory_mb"]) == (3, 1536)
    assert _booked(elastic, sid) == (3, 1536)
    assert elastic["engine"].guests[sid].cpus_online == 3
    st, body = _resize(elastic, sid, memory_mb=512)        # memory alone: the vCPUs stay
    assert st == 200, body
    assert (body["sandbox"]["vcpus"], body["sandbox"]["memory_mb"]) == (3, 512) and _booked(elastic, sid) == (3, 512)
    row = db.sandbox_get(context.get_admin_context(), sid)
    assert (row["vcpus"], row["memory_mb"], row["resizing_at"]) == (3, 512, None)
    st, body = call(elastic["app"], "GET", f"/v1/sandboxes/{sid}/events")
    assert [e["data"]["memory_mb"] for e in body["events"] if e["kind"] == "sandbox.resized"] == [1536, 512], body


def test_a_resize_outside_the_range_or_of_a_plain_template_is_refused(elastic):
    sid = _create(elastic)
    for size in ({"vcpus": 5}, {"memory_mb": 4096}, {"memory_mb": 510}, {"memory_mb": 513}, {}):
        st, body = _resize(elastic, sid, **size)
        assert st == 400, (size, body)
    plain = _create(elastic, "plain")
    st, body = _resize(elastic, plain, vcpus=2)
    assert st == 409 and "not elastic" in json.dumps(body), body
    assert elastic["engine"].resizes == []
    # its own size again still goes to the VM, which may differ from the row (review of e30ca54)
    st, body = _resize(elastic, sid, vcpus=1, memory_mb=512)
    assert st == 200 and (body["result"]["vcpus"], body["result"]["memory_mb"]) == (1, 512), body
    assert elastic["engine"].resizes == [(sid, 1, 512)]


def test_a_paused_sandbox_is_not_resized(elastic):
    sid = _create(elastic)
    assert call(elastic["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})[0] == 200
    st, body = _resize(elastic, sid, vcpus=2)
    assert st == 409 and "resume it" in json.dumps(body), body


def test_a_sandbox_still_handed_over_from_the_warm_pool_is_not_resized_yet(elastic):
    """Review of e30ca54: the claim's move of the allocation to the owner writes back what it read, so a growth
    booked meanwhile was lost. A resize waits until that move is done."""
    sid = _create(elastic)
    ctx = context.get_admin_context()
    row = db.sandbox_get(ctx, sid)
    db.sandbox_update(ctx, sid, {"decision": {**(row.get("decision") or {}), "path": "warm", "post_claim_at": None}})
    st, body = _resize(elastic, sid, vcpus=2)
    assert st == 409 and "warm pool" in json.dumps(body), body
    assert elastic["engine"].resizes == [] and _booked(elastic, sid) == (1, 512)


def test_a_growth_its_host_has_no_room_for_changes_nothing(elastic):
    sid = _create(elastic)
    elastic["fp"].allocs["filler"] = {"allocations": {"root-1": {"MEMORY_MB": 7000}}, "project": "x", "user": "y",
                                      "gen": 1, "type": "INSTANCE"}
    st, body = _resize(elastic, sid, memory_mb=2048)
    assert st == 409 and "do not fit" in json.dumps(body), body
    assert _booked(elastic, sid) == (1, 512) and elastic["engine"].resizes == []
    row = db.sandbox_get(context.get_admin_context(), sid)
    assert (row["memory_mb"], row["resizing_at"]) == (512, None)


def test_a_guest_that_reaches_less_answers_502_and_keeps_what_it_reached(elastic):
    sid = _create(elastic)
    elastic["engine"].memory_reach = 768
    st, body = _resize(elastic, sid, memory_mb=1024)
    assert st == 502 and "768" in json.dumps(body), body
    assert _booked(elastic, sid) == (1, 768) and _row(sid) == (1, 768)


def test_a_failure_with_the_vm_as_it_was_gives_the_booking_back(elastic):
    sid = _create(elastic)
    elastic["engine"].resize_error = base.EngineError("the VMM did not answer")
    st, body = _resize(elastic, sid, vcpus=2, memory_mb=1024)
    assert st == 502 and "nothing changed" in json.dumps(body), body
    assert _booked(elastic, sid) == (1, 512) and _row(sid) == (1, 512)
    assert db.sandbox_get(context.get_admin_context(), sid)["resizing_at"] is None


def test_a_failure_after_the_vm_changed_books_what_it_has(elastic):
    """Review of e30ca54: the guest's vCPU step failed after the caps grew and the memory was plugged, and the API set
    the booking and the row back to the old size while the VM kept more. Booked and written now: what it has."""
    sid = _create(elastic)
    elastic["engine"].guests[sid].cpus_refuse = 3
    st, body = _resize(elastic, sid, vcpus=3, memory_mb=1536)
    assert st == 502 and "did not set 3" in json.dumps(body), body
    assert _booked(elastic, sid) == (1, 1536) and _row(sid) == (1, 1536)


def test_a_failure_whose_outcome_is_unknown_keeps_the_larger_booking(elastic, monkeypatch):
    """Review of e30ca54: a timeout gave the booking back while the agent could still grow the VM. A failure that may
    have changed it keeps the larger size, booked and counted, until the next resize sets it right."""
    sid = _create(elastic)
    monkeypatch.setattr(elastic["agent"], "resize", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("timed out")))
    st, body = _resize(elastic, sid, vcpus=2, memory_mb=1024)
    assert st >= 500, body
    assert _booked(elastic, sid) == (2, 1024) and _row(sid) == (2, 1024)


def test_a_resize_reads_the_size_under_its_take(elastic, monkeypatch):
    """Review of e30ca54: the size was read before the take, so a resize that ended between booked from a stale size
    (below the VM's, before it changed), and on a failure set the booking back to it."""
    sid = _create(elastic)
    real_take = db.sandbox_take_resize
    first = {"yes": True}

    def take(ctx, s, stale_before):
        if first["yes"]:
            first["yes"] = False
            st, body = _resize(elastic, sid, vcpus=3, memory_mb=2048)      # another one runs and ends now
            assert st == 200, body
            elastic["engine"].resize_error = base.EngineError("the VMM did not answer")
        return real_take(ctx, s, stale_before)

    monkeypatch.setattr(db, "sandbox_take_resize", take)
    st, body = _resize(elastic, sid, vcpus=2, memory_mb=1024)
    assert st == 502, body
    assert _booked(elastic, sid) == (3, 2048) and _row(sid) == (3, 2048)


def test_two_growths_at_once_are_held_to_the_quota_by_the_recheck(elastic, monkeypatch):
    """Review of e30ca54: usage is counted from the rows, which a resize wrote only at its end, and resizes had no
    recheck, so two growths at once could both pass and overrun a limit. The larger size is written before the VM
    grows, and quota checked again with it; over: the booking and the row go back (413)."""
    from sandredu.common import quota
    sid = _create(elastic)
    monkeypatch.setattr(quota, "_check", lambda ctx, project, deltas: (_ for _ in ()).throw(
        exception.QuotaExceeded(reason="over")) if not any(deltas.values()) else None)
    st, body = _resize(elastic, sid, vcpus=2, memory_mb=1024)
    assert st == 413, body
    assert _booked(elastic, sid) == (1, 512) and _row(sid) == (1, 512) and elastic["engine"].resizes == []


def test_an_error_before_the_vm_was_asked_gives_the_growth_back(elastic, monkeypatch):
    """Second review: an error between writing the larger size and the agent's call (Keystone not answering the
    recheck) kept the larger size booked and counted, though the VM was never asked."""
    from sandredu.common import quota
    sid = _create(elastic)
    monkeypatch.setattr(quota, "recheck_growth", lambda ctx, project, grown: (_ for _ in ()).throw(
        RuntimeError("Keystone did not answer")))
    st, body = _resize(elastic, sid, vcpus=2, memory_mb=1024)
    assert st >= 500, body
    assert _booked(elastic, sid) == (1, 512) and _row(sid) == (1, 512) and elastic["engine"].resizes == []


def test_one_resize_at_a_time_and_a_stale_one_is_taken_over(elastic, monkeypatch):
    sid = _create(elastic)
    ctx = context.get_admin_context()
    taken = db.sandbox_take_resize(ctx, sid, stale_before=datetime.datetime(2000, 1, 1))
    assert taken is not None
    st, body = _resize(elastic, sid, vcpus=2)
    assert st == 409 and "another resize" in json.dumps(body), body
    from sandredu.api import app as api_app
    monkeypatch.setattr(api_app.API, "RESIZE_STALE_S", -1.0)       # the take above is old now
    st, body = _resize(elastic, sid, vcpus=2)
    assert st == 200, body
    assert db.sandbox_finish_resize(ctx, sid, taken, {"vcpus": 4}) is False      # the stale worker writes nothing
    assert _row(sid) == (2, 512)


def test_quota_counts_only_what_a_resize_grows_by(elastic, monkeypatch):
    from sandredu.common import quota
    seen = []
    monkeypatch.setattr(quota, "_check", lambda ctx, project, deltas: seen.append(deltas))
    sid = _create(elastic)
    seen.clear()
    assert _resize(elastic, sid, vcpus=2, memory_mb=512)[0] == 200
    assert _resize(elastic, sid, vcpus=1, memory_mb=1024)[0] == 200
    assert [d for d in seen if any(d.values())] == [{"sandbox_vcpus": 1}, {"sandbox_memory_mb": 512}], seen
    # the rechecks, of what grew only (second review: a project over its memory limit was refused a vCPU growth)
    assert [d for d in seen if not any(d.values())] == [{"sandbox_vcpus": 0}, {"sandbox_memory_mb": 0}], seen


def test_an_elastic_template_and_its_sandboxes_sizes_are_checked(elastic):
    app = elastic["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "bad", "engine": "fake", "local_path": str(elastic["tdir"]),
                                                   "vcpus": 2, "memory_mb": 512, "extra": {"elastic": {"max_vcpus": 1}},
                                                   "visibility": "public"}, roles="admin,member,reader")
    assert st == 400 and "max_vcpus" in json.dumps(body), body
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "e", "vcpus": 8})
    assert st == 400 and "range" in json.dumps(body), body


def test_an_elastic_template_is_checked_against_the_engines_kind(elastic, monkeypatch):
    """The API's own instance of an engine has its defaults (Firecracker without the jailer, which has no vCPU cap and
    so says it cannot resize): a template is checked against what the engine's kind can do."""
    monkeypatch.setattr(engines_mod, "capabilities_of", lambda name: FirecrackerEngine().capabilities())
    monkeypatch.setattr(engines_mod, "can_resize", lambda name: True)        # a kind that can, as Firecracker's
    assert FirecrackerEngine().capabilities().resize is False
    st, body = call(elastic["app"], "POST", "/v1/templates", {"name": "e2", "engine": "fake",
                                                              "local_path": str(elastic["tdir"]), "vcpus": 1,
                                                              "memory_mb": 512, "extra": {"elastic": EL},
                                                              "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    monkeypatch.setattr(engines_mod, "can_resize", lambda name: False)
    st, body = call(elastic["app"], "POST", "/v1/templates", {"name": "e3", "engine": "fake",
                                                              "local_path": str(elastic["tdir"]), "vcpus": 1,
                                                              "memory_mb": 512, "extra": {"elastic": EL},
                                                              "visibility": "public"}, roles="admin,member,reader")
    assert st == 400 and "cannot resize" in json.dumps(body), body


def test_the_snapshot_key_holds_the_range():
    from sandredu.agent.templates import TemplateStore
    t = {"id": "0f" * 16}
    key = TemplateStore.snapshot_key
    plain = key(None, t, 1, 512, True, "fp")
    assert key(None, t, 1, 512, True, "fp", elastic=None) == plain
    assert key(None, t, 1, 512, True, "fp", elastic=EL) != plain
    assert key(None, t, 1, 512, True, "fp", elastic={**EL, "max_vcpus": 2}) != key(None, t, 1, 512, True, "fp",
                                                                                  elastic=EL)


# --- a range per sandbox (21 Nov 2026) ----------------------------------------------------------------------

@pytest.fixture
def per_sandbox(elastic):
    st, body = call(elastic["app"], "POST", "/v1/templates", {"name": "top", "engine": "fake",
                                                              "local_path": str(elastic["tdir"]), "vcpus": 1,
                                                              "memory_mb": 512, "extra": {"elastic": TOP},
                                                              "visibility": "public"}, roles="admin,member,reader")
    assert st == 201 and body["template"]["elastic"] == TOP, body
    return elastic


def _create_at(e, memory_mb, template="top"):
    st, body = call(e["app"], "POST", "/v1/sandboxes", {"template": template, "memory_mb": memory_mb})
    assert st == 201, body
    e["app"].drain()
    return body["sandbox"]


def test_a_sandbox_shows_its_own_range_and_a_resize_outside_it_names_it(per_sandbox):
    e = per_sandbox
    small = _create_at(e, 512)
    assert small["resize"] == {"min_vcpus": 1, "max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2048,
                               "memory_step_mb": 2}
    big = _create_at(e, 1024)
    assert (big["resize"]["min_memory_mb"], big["resize"]["max_memory_mb"]) == (1024, 4096)
    # the range is the one its VM was built with: its snapshot booted with 1024 MiB and a region up to 4096
    assert db.sandbox_get(context.get_admin_context(), big["id"])["decision"]["elastic"] == \
        {"max_vcpus": 4, "min_memory_mb": 1024, "max_memory_mb": 4096}
    st, body = _resize(e, small["id"], memory_mb=4096)
    assert st == 400 and "512 to 2048 MiB" in json.dumps(body), body
    st, body = _resize(e, big["id"], memory_mb=512)
    assert st == 400 and "1024 to 4096 MiB" in json.dumps(body), body
    assert e["engine"].resizes == []
    st, body = _resize(e, big["id"], vcpus=4, memory_mb=4096)
    assert st == 200 and body["sandbox"]["resize"] == big["resize"], body
    assert _booked(e, big["id"]) == (4, 4096)
    assert call(e["app"], "GET", f"/v1/sandboxes/{small['id']}")[1]["sandbox"]["resize"] == small["resize"]
    listed = {s["id"]: s["resize"] for s in call(e["app"], "GET", "/v1/sandboxes")[1]["sandboxes"]}
    assert listed[big["id"]] == big["resize"]
    plain = _create_at(e, 512, "plain")
    assert plain["resize"] is None
    st, body = _resize(e, plain["id"], vcpus=2)
    assert st == 409 and "not elastic" in json.dumps(body), body


def test_a_fork_keeps_the_range_its_vm_was_built_with(per_sandbox):
    """A fork starts from its parent's VM as it is: at the parent's size now, with the parent's range (from the
    snapshot's VM, as the agent reports it), not the range a create at that size would get."""
    e = per_sandbox
    parent = _create_at(e, 1024)
    assert _resize(e, parent["id"], memory_mb=2048)[0] == 200
    st, r = call(e["app"], "POST", f"/v1/sandboxes/{parent['id']}/action", {"action": "fork"})
    assert st == 201, r
    child = r["sandbox"]
    assert child["memory_mb"] == 2048 and child["resize"] == parent["resize"], child
    st, body = _resize(e, child["id"], memory_mb=8192)
    assert st == 400 and "1024 to 4096 MiB" in json.dumps(body), body


def test_a_sandbox_from_before_its_range_was_recorded_is_checked_against_its_template(per_sandbox):
    e = per_sandbox
    sid = _create(e)
    row = db.sandbox_get(context.get_admin_context(), sid)
    db.sandbox_update(context.get_admin_context(), sid,
                      {"decision": {k: v for k, v in row["decision"].items() if k != "elastic"}})
    assert call(e["app"], "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["resize"] is None
    st, body = _resize(e, sid, memory_mb=4096)
    assert st == 400 and "512 to 2048 MiB" in json.dumps(body), body
    assert _resize(e, sid, memory_mb=1024)[0] == 200

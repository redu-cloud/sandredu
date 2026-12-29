"""One CPU for the sandboxes of every host (sandredu/engines/common_cpu.py): what a set of hosts all have, and which
host can give it. The hosts here are made up: an old one, and a newer one with more of everything."""

import argparse
import copy
import json
import pathlib
import time
import types

import pytest

from sandredu.agent.manager import engine_options
from sandredu.cmd import manage
from sandredu.conf import CONF
from sandredu.engines import base, common_cpu
from sandredu.engines import firecracker as fc
from tests.unit import test_elastic
from tests.unit.test_net_rate import _Api, _engine, _spec
from tests.unit.test_net_rate import _snap as _load_snap

VENDOR = ["756e6547", "6c65746e", "49656e69"]
OLD = {"cpuid": {"0.0": ["0000000d", *VENDOR], "1.0": ["000206a7", "00100800", "00000223", "00000101"],
                 "4.0": ["1c004121", "01c0003f", "0000003f", "00000000"],
                 "7.0": ["00000000", "00000021", "00000000", "24000400"],
                 "d.0": ["00000007", "00000340", "00000340", "00000000"],
                 "d.1": ["00000001", "00000000", "00000000", "00000000"],
                 "d.2": ["00000100", "00000240", "00000000", "00000000"],
                 "40000001.0": ["01007efb", "00000000", "00000000", "00000000"],
                 "80000000.0": ["80000008", "00000000", "00000000", "00000000"],
                 "80000001.0": ["00000000", "00000000", "00000021", "2c100800"],
                 "80000007.0": ["00000000", "00000000", "00000000", "00000100"],
                 "80000008.0": ["0000302e", "0100d000", "00000000", "00000000"]},
       "arch_capabilities": "48", "tsc_scaling": False}
NEW = copy.deepcopy(OLD)
NEW["cpuid"].update({"0.0": ["00000016", *VENDOR], "1.0": ["000906ea", "0a100800", "00000a23", "00000103"],
                     "4.0": ["1c004121", "00c0003f", "000003ff", "00000000"],
                     "7.0": ["00000000", "00010029", "00000004", "24000400"],
                     "d.0": ["000000e7", "00000a80", "00000a80", "00000000"],
                     "d.1": ["0000000f", "00000a00", "00000000", "00000000"],
                     "d.5": ["00000040", "00000440", "00000000", "00000000"],
                     "d.6": ["00000200", "00000480", "00000000", "00000000"],
                     "d.7": ["00000400", "00000680", "00000000", "00000000"],
                     "14.0": ["00000001", "0000000f", "00000007", "00000000"],
                     "80000008.0": ["00003027", "0100d000", "00000000", "00000000"]})
NEW["arch_capabilities"] = "4000000c"


def _regs(template, leaf, sub=0):
    for m in template["cpuid_modifiers"]:
        if (int(m["leaf"], 16), int(m["subleaf"], 16)) == (leaf, sub):
            return {x["register"]: x["bitmap"] for x in m["modifiers"]}
    return None


def _num(bitmap):
    return int(bitmap.replace("x", "0"), 2)


def test_the_common_cpu_is_what_both_have_and_both_can_give_it():
    t = common_cpu.common([NEW, OLD])
    assert common_cpu.common([OLD, NEW]) == t and common_cpu.tag(common_cpu.common([OLD, NEW])) == common_cpu.tag(t)
    assert common_cpu.problems(t, OLD) == [] and common_cpu.problems(t, NEW) == []
    assert _num(_regs(t, 0)["eax"]) == 0xD                         # leaves only the newer has are not shown
    one = _regs(t, 1)
    assert _num(one["eax"]) == 0x206A7                             # the older one's name
    assert _num(one["ecx"]) == 0x203                               # what both have, without nested virtualization
    assert [31 - i for i, c in enumerate(one["ecx"][2:]) if c == "x"] == [31, 27, 24]     # Firecracker's and the guest's
    assert _num(_regs(t, 7)["ebx"]) == 0x21
    state = _regs(t, 0xD)
    assert (_num(state["eax"]), _num(state["ebx"]), _num(state["ecx"])) == (7, 0x340, 0x340)
    assert _num(_regs(t, 0xD, 1)["eax"]) == 1 and _num(_regs(t, 0xD, 1)["ebx"]) == 0
    assert _num(_regs(t, 0x80000008)["eax"]) == 0x3027             # the narrower addresses
    assert _regs(t, 0x14) is None and _regs(t, 4) is None
    # safe only where both are (0x48 & 0x4000000c = 8), weaker where one is (bit 2)
    assert [(m["addr"], _num(m["bitmap"])) for m in t["msr_modifiers"]] == [("0x10a", 0xC)]


def test_an_amd_guest_has_no_arch_capabilities_msr_to_set():
    amd = copy.deepcopy(OLD)
    amd["cpuid"]["0.0"][1:] = ["68747541", "444d4163", "69746e65"]
    newer = copy.deepcopy(amd)
    amd["cpuid"]["80000001.0"][:2] = ["00800f12", "00000000"]      # AMD's name is there too, and the package
    newer["cpuid"]["80000001.0"] = ["00a00f11", "20000000", "00800021", "2c100800"]
    t = common_cpu.common([newer, amd])
    assert t["msr_modifiers"] == [] and common_cpu.problems(t, amd) == [] == common_cpu.problems(t, newer)
    assert _num(_regs(t, 0x80000001)["eax"]) == 0x800F12 and "ebx" not in _regs(t, 0x80000001)


def test_the_clock_is_the_hosts_unless_every_host_scales_the_tsc():
    assert common_cpu.host_clock(common_cpu.common([OLD, NEW])) is True
    assert common_cpu.host_clock(common_cpu.common([{**OLD, "tsc_scaling": True}, NEW])) is True
    scaling = [{**OLD, "tsc_scaling": True}, {**NEW, "tsc_scaling": True}]
    t = common_cpu.common(scaling)
    assert common_cpu.host_clock(t) is False and common_cpu.problems(t, scaling[0]) == []
    assert common_cpu.problems(t, OLD) == ["no TSC scaling, and the template's guests read time from the TSC"]
    assert common_cpu.host_clock(None) is False


@pytest.mark.parametrize("key, i, value, said", [
    ("7.0", 1, "00000020", "0x7.0 ebx: no bit 0"), ("0.0", 0, "0000000b", "0xb, less than 0xd"),
    ("80000008.0", 0, "00003024", "address widths"), ("d.0", 0, "00000003", "0xd.0 eax: no bit 2"),
    ("0.0", 1, "68747541", "another vendor"), ("d.2", 0, "00000200", "another layout")])
def test_a_host_that_lacks_something_is_told_apart(key, i, value, said):
    t = common_cpu.common([OLD, NEW])
    h = copy.deepcopy(NEW)
    h["cpuid"][key][i] = value
    assert any(said in p for p in common_cpu.problems(t, h)), common_cpu.problems(t, h)


def test_a_host_without_a_leaf_or_with_a_weaker_cpu_is_told_apart():
    t = common_cpu.common([OLD, NEW])
    h = copy.deepcopy(OLD)
    del h["cpuid"]["80000001.0"]
    assert common_cpu.problems(t, h) == ["no CPUID leaf 0x80000001, subleaf 0"]
    assert common_cpu.problems(t, {**OLD, "arch_capabilities": "0"}) == \
        ["IA32_ARCH_CAPABILITIES 0x0: weaker than 0xc"]
    assert common_cpu.problems(t, {**OLD, "arch_capabilities": "80008"}) != []      # weak in a way no guest was told


def test_hosts_that_cannot_share_a_cpu_are_refused():
    other = copy.deepcopy(OLD)
    other["cpuid"]["0.0"][1:] = ["68747541", "444d4163", "69746e65"]
    with pytest.raises(ValueError, match="different vendors"):
        common_cpu.common([OLD, other])
    layout = copy.deepcopy(OLD)
    layout["cpuid"]["d.2"][1] = "00000300"
    with pytest.raises(ValueError, match="different layouts"):
        common_cpu.common([OLD, layout])
    # a leaf this knows nothing of, that a guest would see and that differs: never guessed
    unknown = copy.deepcopy(OLD)
    unknown["cpuid"]["80000003.0"] = unknown["cpuid"]["c.0"] = ["00000001", "00000000", "00000000", "00000000"]
    with pytest.raises(ValueError, match="leaf 0xc, subleaf 0"):
        common_cpu.common([OLD, unknown])
    with pytest.raises(ValueError):
        common_cpu.common([])


def _cpu(cmd, files=()):
    return manage.cpu_cmd(argparse.Namespace(cpu_cmd=cmd, hosts=list(files)))


def test_the_command_makes_the_template_and_says_why_not(tmp_path, capsys, monkeypatch):
    files = []
    for n, h in (("old", OLD), ("new", NEW)):
        files.append(str(tmp_path / n))
        (tmp_path / n).write_text(json.dumps(h))
    assert _cpu("common", files) == 0
    assert json.loads(capsys.readouterr().out) == common_cpu.common([OLD, NEW])
    monkeypatch.setattr(common_cpu, "host_cpu", lambda: OLD)
    assert _cpu("show") == 0 and json.loads(capsys.readouterr().out) == OLD
    (tmp_path / "new").write_text("{}")
    assert _cpu("common", files) == 1 and "KeyError" in capsys.readouterr().err


# -- the engine ---------------------------------------------------------------------------------------------------
@pytest.fixture
def engine(tmp_path, monkeypatch):
    (tmp_path / "cpu.json").write_text(json.dumps(common_cpu.common([OLD, NEW])))
    monkeypatch.setattr(fc.FirecrackerEngine, "version", lambda self: "v1.17.0")

    def make(host, template=str(tmp_path / "cpu.json")):
        monkeypatch.setattr(common_cpu, "host_cpu", lambda: host)
        e = fc.FirecrackerEngine(cpu_template=template)
        e.host_fingerprint()                                       # read once, as on its host
        return e
    return make


def _snap(fp, template=None):
    return base.Snapshot(id="s", engine="firecracker", directory=pathlib.Path("/none"), files={}, host_fingerprint=fp,
                         vcpus=1, memory_mb=512, network=False, meta={"cpu_template": template} if template else {})


def test_hosts_with_the_common_cpu_have_one_fingerprint_and_keep_their_own_snapshots(engine):
    old, new, plain = engine(OLD), engine(NEW), engine(OLD, "")
    assert old.host_fingerprint() == new.host_fingerprint() != plain.host_fingerprint()
    assert "-cpu-" in old.host_fingerprint()
    # snapshots from before the option carry the host's own CPU: they start on it still
    assert old.starts(_snap(new.host_fingerprint())) and old.starts(_snap(plain.host_fingerprint()))
    assert plain.starts(_snap(plain.host_fingerprint())) and not plain.starts(_snap("another"))


def test_a_snapshot_starts_on_the_hosts_that_can_give_its_cpu_when_the_template_is_another_since(engine, tmp_path):
    was = common_cpu.common([OLD, NEW])
    fp = engine(NEW).host_fingerprint()
    lesser = copy.deepcopy(OLD)
    lesser["cpuid"]["7.0"][1] = "00000001"                         # a host that came since, without bit 5
    (tmp_path / "cpu.json").write_text(json.dumps(common_cpu.common([OLD, NEW, lesser])))
    e = engine(NEW)
    assert e.common_cpu() != was and e.host_fingerprint() != fp
    assert e.starts(_snap(fp, was)) and engine(NEW, "").starts(_snap(fp, was))
    assert not e.starts(_snap(fp))                                 # which CPU that was, nobody can say
    assert not e.starts(_snap("fcv1.16.0-cpu-" + common_cpu.tag(was), was))      # another engine
    assert not e.starts(_snap(fp, common_cpu.common([OLD])))       # not the CPU its fingerprint names
    e = engine(lesser)
    assert e.common_cpu() is not None and not e.starts(_snap(fp, was)) and e.starts(_snap(e.host_fingerprint()))


def test_a_host_that_lacks_something_goes_on_with_its_own_cpu_and_says_so(engine, tmp_path, caplog):
    lacks = copy.deepcopy(OLD)
    lacks["cpuid"]["7.0"][1] = "00000001"
    e = engine(lacks)
    assert e.common_cpu() is None and e.host_fingerprint() == engine(OLD, "").host_fingerprint()
    assert "no bit 5" in caplog.text
    caplog.clear()
    (tmp_path / "bad").write_text("not json")
    assert engine(OLD, str(tmp_path / "bad")).common_cpu() is None and "is not used" in caplog.text
    assert engine(OLD, str(tmp_path / "none")).common_cpu() is None


def test_a_snapshot_says_the_cpu_its_vm_was_started_with(engine, tmp_path, monkeypatch):
    # a VM from before the option, on a host that has it now: labelled with the common CPU, its snapshot would go to
    # hosts that cannot run it
    e = engine(OLD)
    wd = tmp_path / "vm"
    wd.mkdir()
    for name in (fc.SCRATCH_NAME, fc.ROOTFS_NAME):
        (wd / name).write_bytes(b"x")

    class Api:
        def __init__(self, *a, **kw):
            pass

        def put(self, path, body):
            for k in ("snapshot_path", "mem_file_path"):
                with open(body[k], "wb") as f:
                    f.write(b"s")
        patch = put_nothing = lambda self, path, body: None

    monkeypatch.setattr(fc, "UnixHTTPClient", Api)
    before = base.Snapshot(id="t", engine="firecracker", directory=wd, files={}, host_fingerprint="this host's own",
                           vcpus=1, memory_mb=512, network=False)
    h = base.VMHandle(engine="firecracker", sandbox_id="s", workdir=wd, api_socket=wd / "api", state="paused")
    a, b = e.snapshot(h, tmp_path / "a", base_snapshot=before), e.snapshot(h, tmp_path / "b")
    assert (a.host_fingerprint, a.meta["cpu_template"]) == ("this host's own", None)
    assert (b.host_fingerprint, b.meta["cpu_template"]) == (e.host_fingerprint(), e.common_cpu())
    # one taken of a VM that started from it says the same, whatever this host gives new ones
    c = engine(OLD, "").snapshot(h, tmp_path / "c", base_snapshot=b)
    assert (c.host_fingerprint, c.meta["cpu_template"]) == (b.host_fingerprint, b.meta["cpu_template"])
    assert engine(NEW, "").starts(base.load_snapshot(tmp_path / "c"))


TIMERS = """Tick Device: mode:     1
Broadcast device
Clock Event Device: <NULL>

Tick Device: mode:     1
Per CPU device: 0
Clock Event Device: lapic
 max_delta_ns:   137438953
 min_delta_ns:   1000
 mult:           %d
 shift:          32
"""


@pytest.mark.parametrize("scales, says, boots, warned", [
    (False, [268433308], 1, 0), (False, [272059000, 261193000, 268454783], 3, 2), (False, [272059000] * 5, 5, 5),
    (False, [None], 1, 0), (True, [272059000], 1, 0), (None, [272059000], 1, 0)])
def test_a_template_whose_guest_measured_its_timer_wrong_is_booted_again(tmp_path, monkeypatch, caplog, scales, says,
                                                                         boots, warned):
    # five times at most, then it stays as it is; not one whose timers are set in TSC cycles, or whose kernel does not say
    cpu = None if scales is None else common_cpu.common([{**h, "tsc_scaling": scales} for h in (OLD, NEW)])
    monkeypatch.setattr(fc.FirecrackerEngine, "common_cpu", lambda self: cpu)
    left, warmed = list(says), []

    def read_file(self, path, max_bytes=None):
        assert path == "/proc/timer_list"
        mult = left.pop(0)
        if mult is None:
            raise fc.GuestError("no such file")
        return (TIMERS % mult).encode()
    monkeypatch.setattr(test_elastic._Guest, "read_file", read_file, raising=False)
    snap, api, _ = test_elastic._build(tmp_path, monkeypatch, {}, warmup=lambda g, a: warmed.append(1))
    args = [c[2]["boot_args"] for c in api.calls if c[1] == "/boot-source"]
    assert len(args) == boots and len(warmed) == 1 and (tmp_path / "snap" / "snapshot.json").exists()
    assert ("lapic=notscdeadline tsc=unstable" in args[0]) is (scales is False)
    assert sum("timer is" in r.getMessage() for r in caplog.records) == warned


@pytest.mark.parametrize("more, args", [("", "console=ttyS0"), (" mitigations=off  quiet", "console=ttyS0 mitigations=off quiet")])
def test_the_hosts_own_boot_args_come_after_the_templates(tmp_path, monkeypatch, more, args):
    # [firecracker] guest_boot_args: as set on the host, for every template built there; before what the engine needs itself
    CONF.set_override("guest_boot_args", more, "firecracker")
    try:
        options = engine_options("firecracker")
    finally:
        CONF.clear_override("guest_boot_args", "firecracker")
    monkeypatch.setattr(test_elastic, "FirecrackerEngine", lambda: fc.FirecrackerEngine(**options))
    _, api, _ = test_elastic._build(tmp_path, monkeypatch, {"elastic": {
        "max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2000}})
    assert [c[2]["boot_args"] for c in api.calls if c[1] == "/boot-source"] == [args + " memhp_default_state=online_movable"]


LAPIC = b"Clock Event Device: lapic\n"


@pytest.mark.parametrize("text", [LAPIC * 600000, LAPIC + b" mult:" + b" " * (12 << 20),
                                  LAPIC + b" mult: " + b"9" * (12 << 20), LAPIC + b" mult: 1 " * 9, b"", b"\xff" * 100],
                         ids=["lines", "spaces", "digits", "far off", "empty", "bytes"])
def test_what_a_hostile_guest_says_of_its_timer_costs_the_agent_nothing(text):
    guest = types.SimpleNamespace(read_file=lambda path, max_bytes=None: text)
    t0 = time.process_time()
    assert fc.FirecrackerEngine._timer_off(guest) == pytest.approx(1.0 if b" 1 " in text else 0.0)
    assert time.process_time() - t0 < 1


def test_a_trial_load_writes_through_no_file_that_came_with_the_copy(tmp_path, monkeypatch):
    e, _ = _engine(tmp_path, monkeypatch, _Api())
    snap, image = _load_snap(tmp_path), tmp_path / "an image of this host's"
    image.write_bytes(b"shared")
    (snap.directory / e.TRY_SCRATCH).hardlink_to(image)
    with pytest.raises(FileExistsError):
        e.try_load(snap)
    assert image.read_bytes() == b"shared"


@pytest.mark.parametrize("scales, moved_on", [(False, False), (True, True), (None, True)])
def test_no_time_passes_for_a_guest_between_its_snapshot_and_its_start(tmp_path, monkeypatch, scales, moved_on):
    # Firecracker moves kvm-clock on by the snapshot's age when it is asked to: not for a guest that reads time from it
    cpu = None if scales is None else common_cpu.common([{**h, "tsc_scaling": scales} for h in (OLD, NEW)])
    api = _Api()
    e, _ = _engine(tmp_path, monkeypatch, api)
    snap = _load_snap(tmp_path)
    snap.meta["cpu_template"] = cpu
    e.restore(snap, _spec(tmp_path), prepared=True)
    assert api.calls[0][1] == "/snapshot/load" and api.calls[0][2]["clock_realtime"] is moved_on

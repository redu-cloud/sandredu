"""Guest events are bounded per record and per sandbox (security review, finding 4): untrusted code decides how
many there are and how long their argv is, and each one used to become a line in the host's event log."""

import json
import pathlib
import time
import uuid

from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim import core
from sandredu.shim.core import Shim

from tests.unit.fakes import FakeEngine


def _shim(guest_events=None, rules=None):
    engine = FakeEngine()
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", network=True)
    snap = engine.build_snapshot(tpl, root / "snap")
    sid = str(uuid.uuid4())
    return Shim(sid, root / sid[:8], snap, engine, guest_events=guest_events, rules=rules)


def test_a_guest_record_is_bounded():
    data = {"argv": ["x" * 10000, "y"], "pid": 7, "blob": "z" * 5000, "nested": {"k": "v" * 5000},
            **{f"k{i}": i for i in range(100)}}
    out = core._bounded_guest_event(data)
    assert out["truncated"] is True
    assert sum(len(a) for a in out["argv"]) <= core.GUEST_ARGV_BYTES
    assert len(out["blob"]) == core.GUEST_FIELD_BYTES and len(out["nested"]) == core.GUEST_FIELD_BYTES
    assert len(out) <= core.GUEST_MAX_KEYS + 1
    small = core._bounded_guest_event({"argv": ["node", "-v"], "pid": 1})
    assert small == {"argv": ["node", "-v"], "pid": 1}


def test_guest_events_have_a_rate_and_a_byte_budget():
    shim = _shim(guest_events={"max_bytes": 64 * 1024 * 1024, "rate": 5})
    written = [shim._guest_record("proc.exec", {"argv": ["true"]}) for _ in range(200)]
    assert sum(1 for r in written if r) == 50                 # a burst of ten seconds at 5 per second
    notes = [e for e in shim.log.read(0, 10000) if e["kind"] == "events.guest_dropped"]
    assert len(notes) == 1 and notes[0]["data"]["reason"] == "rate" and notes[0]["data"]["dropped"] == 1
    assert notes[0]["source"] == "engine" and notes[0]["trust"] == "host"
    shim2 = _shim(guest_events={"max_bytes": 4096, "rate": 1000})
    written = [shim2._guest_record("proc.exec", {"argv": ["a" * 900]}) for _ in range(20)]
    assert 1 <= sum(1 for r in written if r) <= 4
    size = pathlib.Path(shim2.log.path).stat().st_size
    assert size < 4096 + 2048, size                           # the budget plus one drop note


def test_drops_are_noted_once_a_minute_with_counts(monkeypatch):
    shim = _shim(guest_events={"max_bytes": 1, "rate": 1000})
    clock = [1000.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    for _ in range(30):
        shim._guest_record("proc.exec", {"argv": ["x"]})
    clock[0] += 61
    shim._guest_record("proc.exec", {"argv": ["x"]})
    notes = [e["data"] for e in shim.log.read(0, 1000) if e["kind"] == "events.guest_dropped"]
    assert [n["dropped"] for n in notes] == [1, 30] and notes[-1]["dropped_total"] == 31
    assert notes[0]["reason"] == "size"


def test_rules_see_events_that_are_not_written(monkeypatch):
    # a kill rule must still fire when the event is over the budget (a flood must not hide the event it matches)
    rules = [{"id": "no-miner", "source": "guest", "kind": "proc.exec", "match": {"cmdline": "xmrig"},
              "action": "kill"}]
    shim = _shim(guest_events={"max_bytes": 1, "rate": 1000}, rules=rules)
    shim.start(warm=False)
    real_destroy = shim.destroy
    kills = []
    monkeypatch.setattr(shim, "destroy", lambda **kw: kills.append(kw))
    try:
        shim._start_guest_events()
        shim.engine.guests[shim.sandbox_id].handle({"id": 1, "op": "exec", "argv": ["xmrig", "--pad", "p" * 9000]})
        for _ in range(200):
            if kills:
                break
            time.sleep(0.01)
        assert kills and kills[0]["reason"] == "rule no-miner"
        records = shim.log.read(0, 1000)
        kinds = [e["kind"] for e in records]
        assert "rule.match" in kinds and "proc.exec" not in kinds and "events.guest_dropped" in kinds
        assert "p" * 5000 not in json.dumps(records)
    finally:
        real_destroy()

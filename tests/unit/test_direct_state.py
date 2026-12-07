"""Direct pause and resume in the owner process (docs/direct-pause-resume.md; 4 Dec 2026).

A real owner process (Shim) on the fake engine, its direct endpoint on 127.0.0.1, and the front service's leases given
to it as its host's agent gives them (Shim.direct_lease), on clocks the tests move. What is checked, by the note's
rule numbers: the endpoint's answers (section 5); the lease's checks under the owner's lock (I2) and its validity, the
order rule, the epoch and the clock window at the owner (7.3, 7.4); the grant and the bucket (section 8); the records
written ahead with n and the counters (I6, section 9); the state machine of section 4 (I3, I4, I5); no wake through the
endpoint without a lease (I11); the revoke (I7, 7.6); the lock order (I12); billing (section 10); a save and restore,
and the agent's or the owner's restart (section 14).
"""
import http.client
import json
import pathlib
import socket
import threading
import time
import uuid

import pytest

from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim import core, direct, eventlog
from sandredu.shim.core import DirectRefused, InvalidState, Shim

from tests.unit.fakes import FakeEngine

TOKEN = "d" * 43
EPOCH = 1764900000123
CLIENT = "10.1.1.7"


class Clock:
    """The owner's lease clocks (Shim._direct_mono, Shim._direct_wall), moved by the tests."""

    def __init__(self):
        self.mono = 5000.0
        self.wall = 1764900000.0

    def ms(self):
        return int(self.wall * 1000)

    def advance(self, s):
        self.mono += s
        self.wall += s


@pytest.fixture(autouse=True)
def _here(monkeypatch):
    def listen_here(netns, port, host):              # no namespaces here: the test's own address, an unused port
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(16)
        return s
    monkeypatch.setattr(direct, "listen_in", listen_here)


_made = []


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    while _made:
        s = _made.pop()
        try:
            s.destroy()
        except Exception:  # noqa: BLE001
            pass


def _shim(ops=("pause", "resume"), direct_on=True):
    engine = FakeEngine()
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", network=True)
    snap = engine.build_snapshot(tpl, root / f"snap-{uuid.uuid4().hex[:6]}")
    sid = str(uuid.uuid4())
    shim = Shim(sid, root / sid[:8], snap, engine, netns="sbx-test")
    shim.start(warm=True)
    clock = Clock()
    shim._direct_mono = lambda: clock.mono
    shim._direct_wall = lambda: clock.wall
    d = {"port": 0, "token": TOKEN, "address": "127.0.0.1", "ops": list(ops)} if direct_on else None
    r = shim.claim({"project_id": "p1", "user_id": "u1"}, direct=d)
    if direct_on:
        assert r["direct"] == {"port": 0, "ops": ["exec", *[o for o in ("pause", "resume") if o in ops]]}
    _made.append(shim)
    return shim, clock


def _item(shim, seq, kind="lease", **kw):
    if kind == "lease":
        base_item = {"sandbox_id": shim.sandbox_id, "seq": seq, "kind": "lease", "ops": ["pause", "resume"],
                     "valid_ms": 6000, "calls_from_n": shim._direct_counts.taken, "calls": 10}
    else:
        base_item = {"sandbox_id": shim.sandbox_id, "seq": seq, "kind": "withdraw", "reason": "account"}
    base_item.update(kw)
    return base_item


def _lease(shim, clock, seq, epoch=EPOCH, sent_at_ms=None, **kw):
    return shim.direct_lease(epoch, clock.ms() if sent_at_ms is None else sent_at_ms, [_item(shim, seq, **kw)])[
        "items"][0]


def _withdraw(shim, clock, seq, epoch=EPOCH, **kw):
    return shim.direct_lease(epoch, clock.ms(), [_item(shim, seq, kind="withdraw", **kw)])["items"][0]


def _change(shim, op):
    """The owner's decision as the endpoint asks it: (status, code or answer)."""
    try:
        return 200, shim.direct_change(op, CLIENT, shim.direct)
    except DirectRefused as e:
        return e.status, e


def _http(shim, op, token=TOKEN, body=b"", conn=None):
    c = conn or http.client.HTTPConnection(*shim.direct.address, timeout=5)
    c.request("POST", f"/{op}", body=body, headers={"Authorization": f"Bearer {token}",
                                                    "Content-Length": str(len(body))})
    r = c.getresponse()
    return r.status, json.loads(r.read() or b"{}"), r


def _events(shim, kinds=None):
    evs = shim.events(0, 10000)
    return [e for e in evs if kinds is None or e["kind"] in kinds]


def _idle_pause(shim):
    """What the idle loop does when it pauses the VM (Shim._idle_loop), under the same lock."""
    with shim._lock:
        shim.engine.pause(shim.handle)
        shim.state = "paused"
        shim._auto_paused = True
        shim.log.append("engine", "vm.paused", {"reason": "idle", "idle_s": 1})


# -- the endpoint's answers (section 5) ----------------------------------------------------------------------------
def test_a_pause_and_a_resume_with_a_lease_change_the_vm_and_answer_with_their_number():
    shim, clock = _shim()
    assert _lease(shim, clock, 1)["result"] == "applied"
    st, body, r = _http(shim, "pause")
    assert st == 200, body
    assert body["state"] == "paused" and body["already"] is False and body["direct_n"] == 1
    assert {"direct_total_ms", "lock_ms", "vmm_ms", "log_ms"} <= set(body["timings"])
    assert r.getheader("Connection") == "keep-alive"
    assert shim.state == "paused" and shim._paused_via() == "direct" and shim.engine.guests[shim.sandbox_id].paused
    st, body, _ = _http(shim, "resume", body=b"{}")
    assert st == 200 and body["state"] == "running" and body["already"] is False and body["direct_n"] == 2
    assert {"direct_total_ms", "lock_ms", "vmm_ms", "clock_ms", "log_ms"} <= set(body["timings"])
    assert shim.state == "running" and not shim.engine.guests[shim.sandbox_id].paused
    # every call's record ahead of its outcome, numbered without a gap
    recs = [e for e in _events(shim, {"direct.pause", "direct.resume", "vm.paused", "vm.resumed"})
            if "n" in e["data"] or "direct_n" in e["data"]]
    assert [(e["kind"], e["data"].get("n"), e["data"].get("direct_n")) for e in recs] == [
        ("direct.pause", 1, None), ("vm.paused", None, 1), ("direct.resume", 2, None), ("vm.resumed", None, 2)]
    assert recs[0]["data"]["client"] == "127.0.0.1" and recs[0]["data"]["request_id"].startswith("direct-")
    assert recs[0]["data"]["was"] == "running" and "outcome" not in recs[0]["data"]
    assert recs[1]["data"]["reason"] == "direct" and recs[3]["data"]["reason"] == "direct"
    assert recs[0]["source"] == "api" and recs[1]["source"] == "engine" and recs[0]["trust"] == "host"
    assert shim._direct_counts.snapshot() == {"direct_n_taken": 2, "direct_n_written": 2, "direct_in_flight": False,
                                              "direct_seq": recs[3]["seq"]}


def test_a_token_without_the_operation_is_refused_and_never_gets_further():
    shim, clock = _shim(ops=("resume",))
    _lease(shim, clock, 1)
    st, body, _ = _http(shim, "pause")
    assert st == 403 and body["error"]["code"] == "op_not_allowed"
    assert shim.state == "running" and shim._direct_counts.taken == 0
    exec_only, clock2 = _shim(ops=())
    _lease(exec_only, clock2, 1)                         # a lease never widens the token (I8)
    for op in ("pause", "resume"):
        st, body, _ = _http(exec_only, op)
        assert st == 403 and body["error"]["code"] == "op_not_allowed"
    assert exec_only.state == "running" and not _events(exec_only, {"direct.pause", "direct.resume"})


def test_an_operation_the_token_lacks_is_refused_at_once_without_waiting_for_the_lock():
    """The token's operations never change after its claim, so /pause with an exec-only token is refused before the
    sandbox's lock is waited for (release review of 5 Dec 2026, should-fix 3): at once, not after up to 2 s."""
    shim, clock = _shim(ops=())
    held, release = threading.Event(), threading.Event()

    def hold():
        with shim._lock:
            held.set()
            release.wait(5)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(5)
    try:
        t0 = time.monotonic()
        st, body, _ = _http(shim, "pause")
        assert st == 403 and body["error"]["code"] == "op_not_allowed"
        assert time.monotonic() - t0 < 0.5
    finally:
        release.set()
        t.join(5)
    assert [e["data"]["code"] for e in _events(shim, {"direct.refused"})] == ["op_not_allowed"]


def test_no_lease_none_lapsed_withdrawn_older_epoch_or_out_of_the_clock_window_is_refused():
    shim, clock = _shim()
    st, body, _ = _http(shim, "pause")                  # none ever arrived
    assert st == 403 and body["error"]["code"] == "no_lease"
    _lease(shim, clock, 1, valid_ms=6000)
    clock.advance(6.0)                                   # lapsed (6 s after it was sent)
    assert _change(shim, "pause")[1].code == "no_lease"
    _lease(shim, clock, 2)
    assert _withdraw(shim, clock, 3)["result"] == "applied"
    assert _change(shim, "pause")[1].code == "no_lease"
    assert _lease(shim, clock, 1, epoch=EPOCH - 1)["result"] == "stale"      # an older leader's
    assert _change(shim, "pause")[1].code == "no_lease"
    assert _lease(shim, clock, 4, sent_at_ms=clock.ms() - 3500)["result"] == "stale"
    assert _lease(shim, clock, 5, sent_at_ms=clock.ms() + 1500)["result"] == "stale"
    assert _change(shim, "pause")[1].code == "no_lease"
    assert shim.state == "running" and shim._direct_counts.taken == 0
    assert _lease(shim, clock, 6, sent_at_ms=clock.ms() - 2900)["result"] == "applied"   # POSITIVE CONTROL
    assert _change(shim, "pause")[0] == 200


def test_a_lease_allows_only_its_own_operations():
    shim, clock = _shim()
    _lease(shim, clock, 1, ops=["pause"])
    assert _change(shim, "pause")[0] == 200
    st, e = _change(shim, "resume")
    assert st == 403 and e.code == "no_lease" and shim.state == "paused"


def test_a_grant_used_up_answers_429_and_a_newer_grant_replaces_it():
    shim, clock = _shim()
    _lease(shim, clock, 1, calls_from_n=0, calls=2)
    assert _change(shim, "pause")[0] == 200
    assert _change(shim, "resume")[0] == 200
    st, e = _change(shim, "pause")
    assert st == 429 and e.code == "rate_limited" and e.retry_after == 2
    assert shim.state == "running" and shim._direct_counts.taken == 2       # refused before any record
    _lease(shim, clock, 2, calls_from_n=2, calls=1)
    assert _change(shim, "pause")[0] == 200
    assert _change(shim, "resume")[1].code == "rate_limited"


def test_a_grant_above_its_limit_is_cut_to_ten_calls():
    shim, clock = _shim()
    _lease(shim, clock, 1, calls_from_n=0, calls=50)
    done = 0
    for i in range(12):
        clock.advance(0.3)                               # the bucket refills between calls: only the grant counts
        if i % 6 == 0:
            _lease(shim, clock, 2 + i, calls_from_n=0, calls=50)
        st, _ = _change(shim, "pause" if done % 2 == 0 else "resume")
        if st == 200:
            done += 1
    assert done == 10


def test_the_owners_bucket_takes_ten_at_once_and_five_a_second():
    shim, clock = _shim()
    _lease(shim, clock, 1, calls=10)
    codes = []
    for i in range(11):                                  # an 11th call at once
        if i == 5:                                       # a renewal: its grant has room, only the bucket binds
            _lease(shim, clock, 2, calls_from_n=shim._direct_counts.taken, calls=10)
        st, r = _change(shim, "pause" if i % 2 == 0 else "resume")
        codes.append(st if st == 200 else (st, r.code, r.retry_after))
    assert codes[:10] == [200] * 10 and codes[10] == (429, "rate_limited", 1)
    assert shim._direct_counts.taken == 10                # refused before any record
    _lease(shim, clock, 3, calls_from_n=shim._direct_counts.taken, calls=10)
    clock.advance(0.21)                                  # one call's worth back (5 a second)
    assert _change(shim, "pause")[0] == 200
    assert _change(shim, "resume")[0] == 429


def test_a_rate_withdrawal_answers_429_with_its_retry_after_then_no_lease():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _withdraw(shim, clock, 2, reason="rate", retry_after_ms=41000)
    st, body, r = _http(shim, "pause")
    assert st == 429 and body["error"]["code"] == "rate_limited" and r.getheader("Retry-After") == "41"
    clock.advance(41.0)
    assert _change(shim, "pause")[1].code == "no_lease"


def test_a_body_other_than_empty_or_an_empty_object_is_refused_and_the_connection_kept():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    c = http.client.HTTPConnection(*shim.direct.address, timeout=5)
    for body in (b'{"x": 1}', b"[]", b"not json", b"null"):
        st, out, r = _http(shim, "pause", body=body, conn=c)
        assert st == 400 and out["error"]["code"] == "invalid_request" and r.getheader("Connection") == "keep-alive"
    assert shim.state == "running" and shim._direct_counts.taken == 0
    st, out, _ = _http(shim, "pause", body=b" { } ", conn=c)       # POSITIVE CONTROL, on the same connection
    assert st == 200 and out["state"] == "paused"


def test_the_token_is_checked_from_the_head_and_a_wrong_one_closes_with_no_body_read():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    for op in ("pause", "resume"):
        s = socket.create_connection(shim.direct.address, timeout=5)
        s.sendall(f"POST /{op} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {'w' * 43}\r\n"
                  "Content-Length: 1048576\r\n\r\n".encode())
        s.settimeout(3)
        got = b""
        while True:
            d = s.recv(65536)
            if not d:
                break
            got += d
        assert got.startswith(b"HTTP/1.1 401 ") and b"Connection: close" in got
    assert shim.state == "running" and not _events(shim, {"direct.refused", "direct.pause", "direct.resume"})


def test_every_refusal_answer_of_the_state_machine():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    shim.pause(reason="api")                             # hard
    st, body, _ = _http(shim, "resume")
    assert st == 409 and body["error"]["code"] == "pause_not_direct"
    shim.resume()
    with shim._lock:                                     # a volume change under way
        shim._idle_holds += 1
    try:
        st, body, _ = _http(shim, "pause")
        assert st == 409 and body["error"]["code"] == "sandbox_busy"
    finally:
        with shim._lock:
            shim._idle_holds -= 1
    shim.suspend(reason="api")
    for op in ("pause", "resume"):
        st, body, _ = _http(shim, op)
        assert st == 409 and body["error"]["code"] == "sandbox_suspended"
    shim.resume(reason="api")
    with shim._calls_lock:                               # being saved for its host's maintenance
        shim._saving = True
    try:
        st, body, _ = _http(shim, "pause")
        assert st == 503 and body["error"]["code"] == "sandbox_saved"
    finally:
        with shim._calls_lock:
            shim._saving = False
    outcomes = [(e["kind"], e["data"].get("outcome")) for e in _events(shim, {"direct.pause", "direct.resume"})]
    assert outcomes == [("direct.resume", "not_direct"), ("direct.pause", "busy"), ("direct.pause", "suspended"),
                        ("direct.resume", "suspended"), ("direct.pause", "saved")]
    assert shim._direct_counts.snapshot()["direct_n_written"] == 5      # each outcome in its own record


def test_the_lock_not_taken_in_two_seconds_answers_busy_with_nothing_recorded(monkeypatch):
    shim, clock = _shim()
    _lease(shim, clock, 1)
    monkeypatch.setattr(Shim, "DIRECT_LOCK_WAIT_S", 0.2)
    held, release = threading.Event(), threading.Event()

    def hold():
        with shim._lock:
            held.set()
            release.wait(5)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(5)
    try:
        st, e = _change(shim, "pause")
        assert st == 409 and e.code == "sandbox_busy"
    finally:
        release.set()
        t.join(5)
    assert shim._direct_counts.taken == 0 and not _events(shim, {"direct.pause"})


# -- I2: the check under the owner's lock ---------------------------------------------------------------------------
@pytest.mark.parametrize("what", ["withdraw", "revoke"])
def test_a_withdrawal_or_a_revoke_applied_while_a_call_waits_for_the_lock_wins(what):
    shim, clock = _shim()
    _lease(shim, clock, 1)
    held, release = threading.Event(), threading.Event()
    out = {}

    def hold():
        with shim._lock:
            held.set()
            release.wait(5)

    def call():
        out["r"] = _change(shim, "pause")
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(5)
    c = threading.Thread(target=call, daemon=True)
    c.start()
    time.sleep(0.1)                                      # the call waits for the owner's lock now
    if what == "withdraw":
        _withdraw(shim, clock, 2)
    else:
        assert shim.direct_revoke("key") == {"revoked": True, "stopped": True}
    release.set()
    c.join(5)
    t.join(5)
    st, e = out["r"]
    assert (st, e.code) == ((403, "no_lease") if what == "withdraw" else (401, "unauthorized"))
    assert shim.state == "running" and shim._direct_counts.taken == 0


# -- I6: written ahead ----------------------------------------------------------------------------------------------
class _FailOnce:
    def __init__(self, real):
        self.real, self.failed = real, False

    def write(self, data):
        if not self.failed:
            self.failed = True
            raise OSError(28, "No space left on device")
        return self.real.write(data)

    def flush(self):
        self.real.flush()

    def close(self):
        self.real.close()


def test_a_call_whose_record_cannot_be_written_changes_nothing_and_uses_no_number():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    before = shim._direct_counts.snapshot()
    shim.log._f = _FailOnce(shim.log._f)
    st, body, _ = _http(shim, "pause")
    assert st == 500 and body["error"]["code"] == "internal"
    assert shim.state == "running" and not shim.engine.guests[shim.sandbox_id].paused
    assert shim._direct_counts.snapshot() == before
    st, body, _ = _http(shim, "pause")                  # the next one takes n 1: no gap
    assert st == 200 and body["direct_n"] == 1
    assert eventlog.verify(shim.log.path)[0] is True


def test_an_outcome_that_cannot_be_written_answers_500_and_the_counters_say_so(monkeypatch):
    shim, clock = _shim()
    _lease(shim, clock, 1)
    real = shim.log.append

    def append(source, kind, data=None, trust="host", take=None):
        if kind == "vm.paused" and take is not None:
            raise OSError(28, "No space left on device")
        return real(source, kind, data, trust, take=take)
    monkeypatch.setattr(shim.log, "append", append)
    st, e = _change(shim, "pause")
    assert st == 500 and e.code == "internal"
    c = shim._direct_counts.snapshot()
    assert c["direct_n_taken"] == 1 and c["direct_n_written"] == 0 and c["direct_in_flight"] is False


def test_a_vmm_error_leaves_the_state_and_records_the_failure(monkeypatch):
    shim, clock = _shim()
    _lease(shim, clock, 1)

    def broken(h):
        raise base.EngineError("the VMM did not answer")
    monkeypatch.setattr(shim.engine, "pause", broken)
    st, e = _change(shim, "pause")
    assert st == 500 and e.code == "internal" and "VMM" not in e.message
    assert shim.state == "running"
    failed = _events(shim, {"vm.pause_failed"})
    assert len(failed) == 1 and failed[0]["data"]["direct_n"] == 1 and failed[0]["data"]["error"] == "EngineError"
    assert shim._direct_counts.snapshot()["direct_n_written"] == 1


# -- I11: no wake through the endpoint without a lease ----------------------------------------------------------------
def _exec(shim, conn=None):
    c = conn or http.client.HTTPConnection(*shim.direct.address, timeout=5)
    data = json.dumps({"argv": ["echo", "hi"]}).encode()
    c.request("POST", "/exec", body=data, headers={"Authorization": f"Bearer {TOKEN}",
                                                   "Content-Length": str(len(data))})
    r = c.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def test_a_command_through_the_endpoint_wakes_an_idle_pause_only_under_a_lease_that_allows_resume():
    shim, clock = _shim()
    _idle_pause(shim)
    st, body = _exec(shim)
    assert st == 409 and body["error"]["code"] == "sandbox_paused"
    assert shim.state == "paused" and shim._auto_paused and shim.engine.guests[shim.sandbox_id].paused
    assert not _events(shim, {"exec.request"})                     # nothing ran
    refused = _events(shim, {"direct.refused"})
    assert [(e["data"]["code"], e["data"]["count"]) for e in refused] == [("sandbox_paused", 1)]
    _lease(shim, clock, 1, ops=["pause"])                           # a lease, but not for resume
    assert _exec(shim)[0] == 409 and shim.state == "paused"
    _lease(shim, clock, 2, ops=["pause", "resume"])
    st, body = _exec(shim)
    assert st == 200 and body["stdout"] == "hi\n" and shim.state == "running"
    wake = [e for e in _events(shim, {"vm.resumed"}) if e["data"].get("reason") == "auto: exec"]
    assert len(wake) == 1


def test_an_exec_only_token_never_wakes_with_any_lease():
    shim, clock = _shim(ops=())
    _lease(shim, clock, 1)                               # even one that names resume: the token does not carry it
    _idle_pause(shim)
    assert _exec(shim)[0] == 409 and shim.state == "paused"


def test_an_idle_pause_that_lands_after_the_commands_first_look_is_still_refused(monkeypatch):
    """The idle loop's pause lands after the command's first look at the state (Shim._vm_call) and before its wake:
    the check in _wake, under the owner's lock, still refuses it (I11)."""
    shim, clock = _shim()
    real = shim._vm_call
    landed = []

    def first_look(op):
        cm = real(op)
        if not landed:
            landed.append(True)
            _idle_pause(shim)                            # the barrier: the idle loop's pause, now
        return cm
    monkeypatch.setattr(shim, "_vm_call", first_look)
    st, body = _exec(shim)
    assert landed and st == 409 and body["error"]["code"] == "sandbox_paused"
    assert shim.state == "paused" and not _events(shim, {"exec.request"})


def test_commands_on_a_running_sandbox_need_no_lease():
    shim, clock = _shim()
    st, body = _exec(shim)
    assert st == 200 and body["stdout"] == "hi\n"


# -- the state machine of section 4 -----------------------------------------------------------------------------------
def test_a_direct_pause_of_an_idle_pause_becomes_direct_and_the_next_command_no_longer_wakes_it():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _idle_pause(shim)
    paused_at = shim._paused_at
    st, body = _change(shim, "pause")
    assert st == 200 and body["state"] == "paused" and body["already"] is True
    assert shim._paused_via() == "direct" and shim._paused_at == paused_at      # one paused interval
    recs = _events(shim, {"direct.pause", "vm.paused"})[-2:]
    assert recs[0]["data"]["was"] == "idle" and "outcome" not in recs[0]["data"]
    assert recs[1]["data"] == {"reason": "direct", "was": "idle", "direct_n": 1, "timings": recs[1]["data"]["timings"]}
    st, body = _exec(shim)                               # with a lease that allows resume: still not woken
    assert st == 409 and body["error"]["code"] == "sandbox_not_running" and shim.state == "paused"
    with pytest.raises(InvalidState):                    # nor through the API's command path
        shim.exec(["true"])


def test_a_pause_already_made_is_answered_already_and_a_resume_of_another_pause_is_refused():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    assert _change(shim, "pause")[1]["already"] is False
    st, body = _change(shim, "pause")                    # direct, again
    assert st == 200 and body["already"] is True and body["state"] == "paused"
    assert _change(shim, "resume")[0] == 200
    st, body = _change(shim, "resume")                   # running already
    assert st == 200 and body["already"] is True and body["state"] == "running"
    shim.pause(reason="rule r1")                         # a rule's: hard
    st, body = _change(shim, "pause")
    assert st == 200 and body["already"] is True
    assert _change(shim, "resume")[1].code == "pause_not_direct"
    shim.resume()
    _idle_pause(shim)                                    # idle: only the API, a command or a packet wakes it
    assert _change(shim, "resume")[1].code == "pause_not_direct" and shim.state == "paused"
    rows = [(e["kind"], e["data"].get("was"), e["data"].get("outcome"))
            for e in _events(shim, {"direct.pause", "direct.resume"})]
    assert rows == [("direct.pause", "running", None), ("direct.pause", "direct", "already"),
                    ("direct.resume", "direct", None), ("direct.resume", "running", "already"),
                    ("direct.pause", "hard", "already"), ("direct.resume", "hard", "not_direct"),
                    ("direct.resume", "idle", "not_direct")]
    ns = [e["data"]["n"] for e in _events(shim, {"direct.pause", "direct.resume"})]
    assert ns == list(range(1, 8))                       # one number per checked call, no gap


def test_the_apis_pause_of_a_direct_pause_hardens_it():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _change(shim, "pause")
    assert shim.pause(reason="api") == {"state": "paused", "already": True}
    assert shim._paused_via() == "hard"
    assert _events(shim, {"vm.paused"})[-1]["data"] == {"reason": "api", "was": "direct"}
    assert _change(shim, "resume")[1].code == "pause_not_direct"
    with pytest.raises(InvalidState):                    # a hard pause is refused as before (a0d2cf8)
        shim.pause(reason="api")
    assert shim.resume()["state"] == "running" and shim._paused_via() is None


def test_the_apis_resume_undoes_a_direct_pause_and_clears_its_kind():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _change(shim, "pause")
    assert shim.resume()["state"] == "running"
    assert shim._direct_paused is False and shim._auto_paused is False
    shim.pause(reason="api")
    assert shim._paused_via() == "hard"                  # the API's pause never makes a direct one


def test_a_suspend_ends_a_direct_pause_and_arms_no_traffic_wake():
    shim, clock = _shim()
    shim.wake_on_traffic = True
    _lease(shim, clock, 1)
    _change(shim, "pause")
    shim.suspend(reason="idle")
    assert shim.state == "suspended" and shim._direct_paused is False and shim._slept_idle is False
    assert shim._traffic is None
    assert _change(shim, "resume")[1].code == "sandbox_suspended"


def test_the_idle_loop_never_resumes_a_direct_pause():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _change(shim, "pause")
    shim.idle_pause_s = 1
    shim._idle_thread = threading.Thread(target=shim._idle_loop, daemon=True)
    shim._idle_thread.start()
    time.sleep(1.5)
    assert shim.state == "paused" and shim._paused_via() == "direct"
    assert [e for e in _events(shim, {"vm.resumed"}) if e["seq"] > _events(shim, {"vm.paused"})[-1]["seq"]] == []


def test_the_idle_loops_own_pause_is_an_idle_pause_which_a_direct_resume_does_not_undo():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    shim.idle_pause_s = 1
    shim._idle_thread = threading.Thread(target=shim._idle_loop, daemon=True)
    shim._idle_thread.start()
    for _ in range(150):
        if shim.state == "paused":
            break
        time.sleep(0.05)
    assert shim.state == "paused" and shim._paused_via() == "idle"
    st, e = _change(shim, "resume")
    assert st == 409 and e.code == "pause_not_direct" and shim.state == "paused"
    shim.idle_pause_s = 0


def test_billing_counts_a_direct_pause_as_an_api_pause():
    a, ca = _shim()
    b, _ = _shim()
    _lease(a, ca, 1)
    assert _change(a, "pause")[0] == 200
    b.pause(reason="api")
    assert a._paused_at is not None and b._paused_at is not None       # the same setter opened both intervals
    time.sleep(0.3)
    assert _change(a, "resume")[0] == 200
    b.resume()
    ua, ub = a.usage()["paused_seconds"], b.usage()["paused_seconds"]
    assert 0.28 <= ua <= 0.5 and 0.28 <= ub <= 0.5 and abs(ua - ub) < 0.1, (ua, ub)
    assert a.usage()["suspended_seconds"] == 0 == b.usage()["suspended_seconds"]


# -- the lease channel at the owner (7.3, 7.4, 7.8) -------------------------------------------------------------------
def test_the_order_rule_and_the_epoch():
    shim, clock = _shim()
    r = _lease(shim, clock, 10)
    assert r["result"] == "applied" and r["epoch"] == EPOCH
    assert _lease(shim, clock, 10)["result"] == "stale"            # the same seq
    assert _lease(shim, clock, 9)["result"] == "stale"             # a smaller one
    assert _withdraw(shim, clock, 9)["result"] == "stale"          # a stale withdrawal changes nothing either
    assert _change(shim, "pause")[0] == 200
    newer = _lease(shim, clock, 1, epoch=EPOCH + 5)                 # a newer leader, its seq from 1
    assert newer["result"] == "applied" and newer["epoch"] == EPOCH + 5
    assert _lease(shim, clock, 50, epoch=EPOCH)["result"] == "stale"   # the older leader is done
    assert shim._lease["epoch"] == EPOCH + 5 and _change(shim, "resume")[0] == 200


def test_a_larger_epoch_drops_the_lease_held_before_it_applies_its_own():
    shim, clock = _shim()
    _lease(shim, clock, 3)
    assert _withdraw(shim, clock, 1, epoch=EPOCH + 1)["result"] == "applied"
    assert _change(shim, "pause")[1].code == "no_lease"
    offs = [e["data"] for e in _events(shim, {"direct.lease_off"})]
    assert offs[0]["reason"] == "epoch"


def test_a_new_leaders_lease_records_the_drop_of_the_old_one_and_its_own_start():
    shim, clock = _shim()
    _lease(shim, clock, 40)
    assert _lease(shim, clock, 1, epoch=EPOCH + 1)["result"] == "applied"
    assert [(e["kind"], e["data"].get("reason"), e["data"]["epoch"])
            for e in _events(shim, {"direct.lease_on", "direct.lease_off"})] == [
        ("direct.lease_on", None, EPOCH), ("direct.lease_off", "epoch", EPOCH), ("direct.lease_on", None, EPOCH + 1)]
    assert _change(shim, "pause")[0] == 200


def test_a_lease_that_comes_after_a_revoke_allows_nothing():
    shim, clock = _shim()
    ep = shim.direct
    shim.direct_revoke("key")
    assert _lease(shim, clock, 1)["result"] == "applied"           # the channel still answers, saying revoked
    _idle_pause(shim)
    with pytest.raises(core.SandboxPaused):              # a request whose head was read before the revoke
        shim._wake("exec", endpoint=ep)
    assert shim.state == "paused"
    with shim._lease_lock:
        assert shim._lease_valid("pause", ep, clock.mono, []) is False
    assert not _events(shim, {"direct.lease_on"})


def test_validity_runs_from_receipt_less_the_messages_age_and_never_past_six_seconds():
    shim, clock = _shim()
    _lease(shim, clock, 1, valid_ms=60000)               # asked for a minute: six seconds
    clock.advance(5.9)
    assert _change(shim, "pause")[0] == 200
    clock.advance(0.2)
    assert _change(shim, "resume")[1].code == "no_lease"
    _lease(shim, clock, 2, valid_ms=6000, sent_at_ms=clock.ms() - 2500)   # 2.5 s in transit: 3.5 s left
    clock.advance(3.4)
    assert _change(shim, "resume")[0] == 200
    clock.advance(0.2)
    assert _change(shim, "pause")[1].code == "no_lease"
    offs = [e["data"]["reason"] for e in _events(shim, {"direct.lease_off"})]
    ons = _events(shim, {"direct.lease_on"})
    assert offs == ["lapsed", "lapsed"] and len(ons) == 2 and ons[0]["data"]["valid_ms"] == 6000


def test_a_lapse_no_call_found_is_recorded_when_the_next_lease_arrives():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    clock.advance(7.0)                                   # lapsed; no call looked
    _lease(shim, clock, 2)
    rows = [(e["kind"], e["data"].get("reason"), e["data"]["seq"])
            for e in _events(shim, {"direct.lease_on", "direct.lease_off"})]
    assert rows == [("direct.lease_on", None, 1), ("direct.lease_off", "lapsed", 1), ("direct.lease_on", None, 2)]


def test_renewals_are_not_recorded_one_by_one():
    shim, clock = _shim()
    for seq in range(1, 6):
        _lease(shim, clock, seq)
        clock.advance(2.0)
    assert len(_events(shim, {"direct.lease_on"})) == 1 and not _events(shim, {"direct.lease_off"})


@pytest.mark.parametrize("bad", [
    {"extra": 1}, {"ops": ["exec"]}, {"ops": []}, {"ops": ["pause", "pause"]}, {"valid_ms": 0},
    {"valid_ms": "6000"}, {"calls": -1}, {"calls_from_n": True}, {"seq": -1}, {"kind": "grant"}])
def test_an_item_the_owner_does_not_understand_is_invalid_and_changes_nothing(bad):
    shim, clock = _shim()
    item = {**_item(shim, 1), **bad}
    assert shim.direct_lease(EPOCH, clock.ms(), [item])["items"][0]["result"] == "invalid"
    assert shim._lease is None and shim._lease_seq == 0 and shim._lease_epoch == 0


def test_a_withdrawal_with_an_unknown_field_or_reason_is_invalid():
    shim, clock = _shim()
    for bad in ({"reason": "because"}, {"reason": "rate"}, {"reason": "account", "retry_after_ms": 5},
                {"reason": "account", "note": "x"}):
        assert _withdraw(shim, clock, 1, **bad)["result"] == "invalid"


def test_a_malformed_message_makes_every_item_invalid_and_another_sandboxs_item_is_invalid_here():
    shim, clock = _shim()
    items = [_item(shim, 1)]
    for epoch, sent in ((0, clock.ms()), ("7", clock.ms()), (EPOCH, None), (EPOCH, -5)):
        assert shim.direct_lease(epoch, sent, items)["items"][0]["result"] == "invalid"
    other = dict(_item(shim, 2), sandbox_id=str(uuid.uuid4()))
    assert shim.direct_lease(EPOCH, clock.ms(), [other])["items"][0]["result"] == "invalid"


def test_the_answer_carries_the_owners_facts():
    shim, clock = _shim()
    r = _lease(shim, clock, 1)
    assert r == {"sandbox_id": shim.sandbox_id, "seq": 1, "result": "applied", "epoch": EPOCH, "state": "running",
                 "paused_via": None, "direct_n_taken": 0, "direct_n_written": 0, "direct_in_flight": False,
                 "direct_seq": 0, "endpoint": True, "revoked": False}
    _change(shim, "pause")
    r = _lease(shim, clock, 2)
    assert r["paused_via"] == "direct" and r["direct_n_taken"] == 1 and r["direct_n_written"] == 1
    assert r["direct_seq"] == _events(shim, {"vm.paused"})[-1]["seq"]


# -- records, counters, refusals -----------------------------------------------------------------------------------
def test_the_counters_in_the_status_an_events_read_and_vm_destroyed():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _change(shim, "pause")
    _change(shim, "resume")
    st = shim.status()["direct_state"]
    assert st["direct_n_taken"] == 2 and st["direct_n_written"] == 2 and st["ops"] == ["exec", "pause", "resume"]
    assert st["lease"] is True and st["endpoint"] is True and TOKEN not in json.dumps(shim.status())
    ev = shim.direct_events(0, 1, kinds=["direct.pause", "direct.resume"])
    assert ev["direct"]["direct_n_taken"] == 2 and [e["kind"] for e in ev["events"]] == ["direct.pause"]
    assert ev["scanned_to"] == ev["events"][0]["seq"]
    more = shim.direct_events(ev["scanned_to"], 10, kinds=["direct.res*", "vm.resumed"])
    assert [e["kind"] for e in more["events"]] == ["vm.resumed"]          # "x*" is no prefix: only "x.*" is
    more = shim.direct_events(ev["scanned_to"], 10, kinds=["direct.*", "vm.resumed"])
    assert [e["kind"] for e in more["events"]] == ["direct.resume", "vm.resumed"]
    assert shim.direct_events(0, 5)["events"][0]["seq"] == 1                # no kinds: the log as before
    log_path = shim.log.path
    shim.destroy()
    _made.remove(shim)
    last = eventlog.read_log(eventlog.find_archive(pathlib.Path(log_path).parent.parent, shim.sandbox_id), 0, 1000)[-1]
    assert last["kind"] == "vm.destroyed" and last["data"]["direct_n_taken"] == 2
    assert last["data"]["direct_n_written"] == 2 and last["data"]["direct_in_flight"] is False


def test_an_events_read_never_counts_a_number_whose_record_it_does_not_hold(monkeypatch):
    """The counters are read before the records: a call that lands while the log is read is either in both or in
    neither, so every n at or below direct_n_taken has its record in the read (the front service's gap check)."""
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _change(shim, "pause")
    real = shim.events

    def read_then_a_call_lands(since_seq=0, limit=1000):
        out = real(since_seq, limit)
        clock.advance(0.3)
        assert _change(shim, "resume")[0] == 200         # n 2, written after the read's records
        return out
    monkeypatch.setattr(shim, "events", read_then_a_call_lands)
    got = shim.direct_events(0, 1000)
    held = {e["data"]["n"] for e in got["events"] if e["kind"] in ("direct.pause", "direct.resume")}
    assert got["direct"]["direct_n_taken"] == 1 and held == {1}


def test_a_sandbox_never_given_pause_or_resume_keeps_its_vm_destroyed_as_it_was():
    shim, clock = _shim(ops=())
    shim.destroy()
    _made.remove(shim)
    arch = eventlog.find_archive(pathlib.Path(shim.workdir).parent, shim.sandbox_id)
    assert "direct_n_taken" not in eventlog.read_log(arch, 0, 1000)[-1]["data"]


def test_a_kinds_read_looks_at_a_bounded_number_of_records_and_says_where_it_stopped(monkeypatch):
    shim, clock = _shim()
    for i in range(30):
        shim.log.append("engine", "noise", {"i": i})
    monkeypatch.setattr(eventlog, "KINDS_SCAN_MAX", 10)
    found, scanned = eventlog.read_kinds(lambda s, n: shim.log.read(since_seq=s, limit=n), 0, 5, ["direct.pause"],
                                         scan_max=10)
    assert found == [] and scanned == 10


def test_refusals_are_recorded_at_most_once_a_minute_per_code_with_their_count():
    shim, clock = _shim()
    for _ in range(3):
        _change(shim, "pause")
    clock.advance(30)
    _change(shim, "pause")
    assert [(e["data"]["code"], e["data"]["count"]) for e in _events(shim, {"direct.refused"})] == [("no_lease", 1)]
    clock.advance(31)
    _change(shim, "pause")
    assert [e["data"]["count"] for e in _events(shim, {"direct.refused"})] == [1, 4]


def test_a_gap_is_closed_only_by_an_operator_and_only_over_numbers_taken():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _change(shim, "pause")
    with pytest.raises(InvalidState):
        shim.direct_gap_close(1, 2, "damaged log")
    with pytest.raises(InvalidState):
        shim.direct_gap_close(1, 1, " ")
    r = shim.direct_gap_close(1, 1, "damaged log", by="op-1")
    rec = _events(shim, {"direct.gap_closed"})[-1]
    assert rec["seq"] == r["seq"] and rec["data"] == {"from_n": 1, "to_n": 1, "reason": "damaged log", "by": "op-1"}
    assert shim._direct_counts.snapshot()["direct_n_written"] == 1


# -- the revoke (I7, 7.6) ------------------------------------------------------------------------------------------
def test_a_revoke_is_answered_at_once_while_a_long_call_holds_the_owners_lock_and_ends_every_connection():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    ep, addr = shim.direct, shim.direct.address
    c = http.client.HTTPConnection(*addr, timeout=5)
    assert _http(shim, "pause", conn=c)[0] == 200        # an open, kept connection
    held, release = threading.Event(), threading.Event()

    def hold():
        with shim._lock:
            held.set()
            release.wait(5)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(5)
    try:
        t0 = time.monotonic()
        assert shim.direct_revoke("key") == {"revoked": True, "stopped": True}
        assert time.monotonic() - t0 < 0.5               # never waited for the owner's lock
        for path in ("/resume", "/exec"):                # checked after it: refused, exec included
            s = socket.create_connection(shim.direct.address, timeout=5)
            s.sendall(f"POST {path} HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: 2\r\n\r\n{{}}"
                      .encode())
            s.settimeout(3)
            assert s.recv(65536).startswith(b"HTTP/1.1 401 ")
        assert shim.direct is not None                   # the endpoint stops once the lock is free
    finally:
        release.set()
        t.join(5)
    for _ in range(100):
        if ep.stopped.is_set() and ep._sock is None and not ep._conns:
            break
        time.sleep(0.02)
    assert shim.direct is None and ep.stopped.is_set() and not ep._conns
    try:                                                 # the kept connection ended with it (or, had a request
        st = _http(shim, "resume", conn=c)[0]            # raced the stop, it was refused)
        assert st == 401
    except (ConnectionError, OSError, http.client.HTTPException):
        pass
    with pytest.raises(OSError):
        socket.create_connection(addr, timeout=2).sendall(b"x" * 10)     # nobody listens there now
    kinds = [e["kind"] for e in _events(shim, {"direct.revoked", "direct.stopped"})]
    assert kinds == ["direct.revoked", "direct.stopped"]
    assert _events(shim, {"direct.revoked"})[0]["data"] == {"reason": "key"}
    assert shim.direct_revoke("key") == {"revoked": True, "stopped": False}      # idempotent
    assert len(_events(shim, {"direct.revoked"})) == 1
    assert _lease(shim, clock, 2)["revoked"] is True and shim.status()["direct_state"]["lease"] is False


def test_a_revoke_during_a_call_lets_the_call_checked_before_it_complete_and_be_recorded(monkeypatch):
    """A call is linearized at its check (I2): one checked before the revoke completes, is recorded and answered;
    the revoke is answered at once meanwhile, and the endpoint stops once the call let go of the owner's lock."""
    shim, clock = _shim()
    _lease(shim, clock, 1)
    in_vmm, go_on = threading.Event(), threading.Event()
    real = shim.engine.pause

    def slow_pause(h):
        in_vmm.set()
        go_on.wait(5)
        real(h)
    monkeypatch.setattr(shim.engine, "pause", slow_pause)
    out = {}
    c = threading.Thread(target=lambda: out.setdefault("r", _change(shim, "pause")), daemon=True)
    c.start()
    assert in_vmm.wait(5)                                # checked, recorded ahead, in the VMM call now
    t0 = time.monotonic()
    assert shim.direct_revoke("key") == {"revoked": True, "stopped": True}
    assert time.monotonic() - t0 < 0.5
    go_on.set()
    c.join(5)
    st, body = out["r"]
    assert st == 200 and body["state"] == "paused" and body["direct_n"] == 1
    for _ in range(100):                                 # the endpoint stops once the call let go of the lock
        if any(e["kind"] == "direct.stopped" for e in _events(shim, {"direct.stopped"})):
            break
        time.sleep(0.02)
    kinds = [e["kind"] for e in _events(shim, {"direct.pause", "vm.paused", "direct.revoked", "direct.stopped"})
             if e["kind"] != "vm.paused" or e["data"].get("reason") == "direct"]
    assert kinds == ["direct.pause", "direct.revoked", "vm.paused", "direct.stopped"]
    assert shim._direct_counts.snapshot()["direct_n_written"] == 1
    assert _change(shim, "resume")[0] == 401                         # every call after it


def test_a_sandbox_not_running_is_answered_so_with_its_outcome_recorded():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    handle, shim.handle = shim.handle, None             # a state the endpoint should never meet: refused, recorded
    try:
        st, e = _change(shim, "pause")
    finally:
        shim.handle = handle
    assert st == 409 and e.code == "sandbox_not_running"
    assert _events(shim, {"direct.pause"})[-1]["data"]["outcome"] == "not_running"


def test_a_revoke_of_a_sandbox_with_no_endpoint_answers_stopped_false():
    shim, clock = _shim(direct_on=False)
    assert shim.direct_revoke("key") == {"revoked": True, "stopped": False}


# -- I12: the lock order ---------------------------------------------------------------------------------------------
class _Recording:
    """A lock that notes, per thread, when Shim._lock is taken while _lease_lock is held (rule I12 forbids it)."""

    held = threading.local()
    bad: list = []

    def __init__(self, inner, name):
        self.inner, self.name = inner, name

    def acquire(self, blocking=True, timeout=-1):
        mine = getattr(self.held, "names", [])
        if self.name == "lock" and "lease" in mine:
            _Recording.bad.append(list(mine))
        ok = self.inner.acquire(blocking, timeout)
        if ok:
            self.held.names = mine + [self.name]
        return ok

    def release(self):
        mine = list(getattr(self.held, "names", []))
        if self.name in mine:
            mine.reverse()
            mine.remove(self.name)
            mine.reverse()
        self.held.names = mine
        self.inner.release()

    __enter__ = acquire

    def __exit__(self, *a):
        self.release()


def test_the_owners_lock_is_always_taken_before_the_lease_lock():
    shim, clock = _shim()
    _Recording.bad = []
    shim._lock = _Recording(shim._lock, "lock")
    shim._lease_lock = _Recording(shim._lease_lock, "lease")
    _lease(shim, clock, 1)
    assert _change(shim, "pause")[0] == 200
    assert _change(shim, "resume")[0] == 200
    _idle_pause(shim)
    assert _exec(shim)[0] == 200                         # a wake under the lease
    _withdraw(shim, clock, 2)
    _idle_pause(shim)
    assert _exec(shim)[0] == 409
    shim.status()
    shim.direct_events(0, 10, kinds=["direct.*"])
    shim.direct_revoke("key")
    time.sleep(0.2)
    assert _Recording.bad == []


# -- a save and a restore; the agent's or the owner's restart (section 14) ------------------------------------------------
def test_a_save_and_restore_keep_the_counters_and_make_a_direct_pause_hard_with_no_endpoint():
    shim, clock = _shim()
    _lease(shim, clock, 1)
    _change(shim, "pause")
    _change(shim, "pause")                               # already: n 2
    assert shim.save()["state"] == "saved"
    _made.remove(shim)
    again = Shim(shim.sandbox_id, shim.workdir, shim.snapshot, shim.engine, netns="sbx-test")
    _made.append(again)
    again._direct_mono = lambda: clock.mono
    again._direct_wall = lambda: clock.wall
    again.restore_saved()
    assert again.state == "paused" and again._paused_via() == "hard" and again.direct is None
    assert again._direct_counts.snapshot()["direct_n_taken"] == 2
    assert again._direct_counts.snapshot()["direct_n_written"] == 2
    r = _lease(again, clock, 2)
    assert r["endpoint"] is False and r["revoked"] is False and r["direct_n_taken"] == 2
    assert eventlog.verify(again.log.path)[0] is True


def test_with_no_items_after_an_agent_restart_the_lease_lapses_within_seven_seconds():
    shim, clock = _shim()
    _lease(shim, clock, 1, sent_at_ms=clock.ms() + 1000)   # the sender's clock a second ahead: the largest allowed
    clock.advance(6.0)                                    # no items since (the agent restarted, the path is cut)
    assert _change(shim, "pause")[1].code == "no_lease"

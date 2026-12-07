"""Inbound traffic wakes a suspended sandbox that idle pause put to sleep (docs/wake-on-traffic.md): its owner process
holds its TAP while it is suspended (traffic.TrafficWatch, faked here: the unit stack has no network), asks for a wake on
the first IPv4 frame (<sandboxes dir>/.wake/<id>), the agent hands that to the conductor (traffic_wakes), which wakes it
as the API's wake does, and the owner process gives the guest what was held once the VM runs (traffic.replay, faked).
The real TAP, ARP and replay are measured in tests/functional/test_traffic_wake_netns.py."""

import socket
import struct
import time
import uuid

import pytest

from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.shim import core, traffic
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)
from tests.unit.test_idle_suspend import _paused_for, _scan, roomy_disk  # noqa: F401  (roomy_disk: autouse)
from tests.unit.test_suspend import _action, _booked, _events, _sandbox, _shim, _status, _template

ORDER: list = []


class FakeWatch:
    """TrafficWatch without a TAP: deliver() is what its thread does on the first IPv4 frame for the guest."""

    made: list = []

    def __init__(self, netns, tap, on_traffic, **kw):
        self.netns, self.tap, self.on_traffic, self.kw = netns, tap, on_traffic, kw
        self.started = self.released = False
        self.held: list = []
        FakeWatch.made.append(self)

    def start(self, timeout=5.0):
        self.started = True

    def deliver(self, info, frames):
        self.held += frames
        self.on_traffic(info)

    def release(self, timeout=2.0):
        self.released = True
        ORDER.append("release")
        held, self.held = self.held, []
        return held


@pytest.fixture
def tw(stack, monkeypatch):
    FakeWatch.made = []
    ORDER.clear()
    replayed = []

    def replay(netns, tap, frames, timeout=5.0):
        ORDER.append("replay")
        replayed.append((netns, tap, list(frames)))
        return len(frames)

    monkeypatch.setattr(traffic, "TrafficWatch", FakeWatch)
    monkeypatch.setattr(traffic, "replay", replay)
    eng = stack["agent"].engines["fake"]
    restore = eng.restore_suspended

    def restore_suspended(*a, **kw):
        ORDER.append("restore")
        return restore(*a, **kw)

    monkeypatch.setattr(eng, "restore_suspended", restore_suspended)
    CONF.set_override("idle_suspend_s", 600, group="agent")
    _template(stack)
    return {"replayed": replayed}


def _ctx():
    return context.get_admin_context()


def _asleep(stack, sid):
    """Put to sleep by idle pause (as the idle loop does after idle_pause_s), then suspended by the idle suspend."""
    shim = _shim(stack, sid)
    shim.netns, shim.tap = "sbx-test", "tap0"           # the unit stack has no network; the hold is faked
    with shim._lock:
        shim.engine.pause(shim.handle)
        shim.state = "paused"
        shim._auto_paused = True
    _paused_for(stack, sid, 700)
    assert _scan(stack) == [sid]
    assert shim.state == "suspended" and _status(sid) == "suspended"
    return shim


def _wake_file(stack, sid):
    return stack["agent"].shims.dir / ".wake" / sid


def _until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _signed(stack, sid, host="node1", kind="traffic_wake"):
    return stack["agent"]._signed_report({"name": host, "sandbox_id": sid, **({"kind": kind} if kind else {})})


def test_traffic_wakes_a_sandbox_idle_pause_put_to_sleep_and_the_guest_gets_what_was_held(stack, tw):
    sid = _sandbox(stack)
    before = _booked(stack, sid)
    shim = _asleep(stack, sid)
    assert "VCPU" not in _booked(stack, sid)
    [w] = FakeWatch.made
    assert w.started and (w.netns, w.tap) == ("sbx-test", "tap0")
    assert shim.status()["wakes_on_traffic"] is True and "wake_requested" not in shim.status()
    assert [e for e in _events(stack, sid) if e["kind"] == "vm.suspended"][-1]["data"]["wakes_on_traffic"] is True
    assert stack["agent"].traffic_wakes(_ctx()) == []                 # nothing asked yet

    w.deliver({"proto": "tcp", "port": 8080}, [b"syn-1", b"syn-2"])
    assert _wake_file(stack, sid).exists() and shim.status()["wake_requested"] is True
    asked = [e for e in _events(stack, sid) if e["kind"] == "vm.wake_requested"]
    assert asked[-1]["data"] == {"reason": "inbound traffic", "proto": "tcp", "port": 8080}

    # the agent hands it to the conductor (here at once), which books it and has the owner process wake it
    assert stack["agent"].traffic_wakes(_ctx()) == [sid]
    assert shim.state == "running" and _status(sid) == "running" and _booked(stack, sid) == before
    assert db.sandbox_get(_ctx(), sid)["resizing_at"] is None
    assert ORDER == ["release", "restore", "replay"]                  # the TAP back to the VMM, then the frames
    assert tw["replayed"] == [("sbx-test", "tap0", [b"syn-1", b"syn-2"])]
    assert not _wake_file(stack, sid).exists()
    rec = [e for e in _events(stack, sid) if e["kind"] == "vm.resumed"][-1]["data"]
    assert rec["reason"] == "inbound traffic" and rec["from"] == "disk"
    assert rec["held_packets"] == 2 and rec["replayed"] == 2
    assert stack["agent"].traffic_wakes(_ctx()) == []
    # awake: an exec works, and asking the conductor again changes nothing
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "up"]})
    assert st == 200 and r["stdout"] == "up\n", r
    assert stack["conductor"].traffic_wake(_ctx(), _signed(stack, sid)) == "skipped"


def test_a_pause_or_suspend_its_owner_asked_for_is_not_woken_by_traffic(stack, tw):
    # suspended by its owner while running
    a = _sandbox(stack)
    _shim(stack, a).netns, _shim(stack, a).tap = "sbx-a", "tap0"
    assert _action(stack, a, "suspend")[0] == 200
    assert _status(a) == "suspended" and _shim(stack, a).status()["wakes_on_traffic"] is False
    # paused by its owner, then suspended by the idle suspend
    b = _sandbox(stack)
    _shim(stack, b).netns, _shim(stack, b).tap = "sbx-b", "tap0"
    assert _action(stack, b, "pause")[0] == 200
    _paused_for(stack, b, 700)
    assert _scan(stack) == [b] and _status(b) == "suspended"
    assert FakeWatch.made == []
    assert [e for e in _events(stack, b) if e["kind"] == "vm.suspended"][-1]["data"]["wakes_on_traffic"] is False
    # an idle-paused one woken by a command, paused by its owner and suspended again: no longer put to sleep by idle
    c = _sandbox(stack)
    _asleep(stack, c)
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{c}/exec", {"argv": ["true"]})
    assert st == 200, r
    assert _action(stack, c, "pause")[0] == 200
    _paused_for(stack, c, 700)
    stack["agent"]._idle_suspend_next.clear()                     # asked about minutes ago, as far as it knows
    assert _scan(stack) == [c] and _status(c) == "suspended"
    assert len(FakeWatch.made) == 1 and FakeWatch.made[0].released


def test_no_room_on_the_host_keeps_it_suspended_and_the_hold_lets_go_then_comes_back(stack, tw, monkeypatch):
    monkeypatch.setattr(core.Shim, "TRAFFIC_HOLD_S", 0.2)
    monkeypatch.setattr(core.Shim, "TRAFFIC_BACKOFF_S", 0.3)
    sid = _sandbox(stack)
    shim = _asleep(stack, sid)
    held = _booked(stack, sid)
    w = FakeWatch.made[0]

    def no_room(ctx, sandbox_id):
        raise exception.Conflict(reason="no room")

    monkeypatch.setattr(stack["conductor"], "resume_allocation", no_room)
    w.deliver({"proto": "tcp", "port": 443}, [b"syn"])
    assert stack["conductor"].traffic_wake(_ctx(), _signed(stack, sid)) == "no_room"
    assert shim.state == "suspended" and _status(sid) == "suspended" and _booked(stack, sid) == held
    assert db.sandbox_get(_ctx(), sid)["resizing_at"] is None
    # unanswered: the TAP let go and the request removed; then held again
    assert _until(lambda: w.released and not _wake_file(stack, sid).exists())
    rec = [e for e in _events(stack, sid) if e["kind"] == "vm.wake_unanswered"]
    assert rec and rec[-1]["data"]["held_packets"] == 1
    assert shim.status()["wakes_on_traffic"] is False
    assert _until(lambda: len(FakeWatch.made) == 2 and FakeWatch.made[1].started)
    assert shim.status()["wakes_on_traffic"] is True and tw["replayed"] == []


def test_the_conductor_wakes_only_a_suspended_sandbox_of_the_host_that_asks_and_only_after_it_asked(stack, tw):
    c = stack["conductor"]
    sid = _sandbox(stack)
    assert c.traffic_wake(_ctx(), _signed(stack, sid)) == "skipped"              # running
    shim = _asleep(stack, sid)
    assert c.traffic_wake(_ctx(), _signed(stack, sid)) == "skipped"              # suspended, nothing came
    assert c.traffic_wake(_ctx(), _signed(stack, sid, host="node2")) == "skipped"
    assert c.traffic_wake(_ctx(), _signed(stack, str(uuid.uuid4()))) == "gone"
    assert c.traffic_wake(_ctx(), {"name": "node1"}) == "dropped"
    assert c.traffic_wake(_ctx(), "node1") == "dropped"
    assert shim.state == "suspended" and _status(sid) == "suspended"
    # signed reports: a request without the host's signature is dropped
    CONF.set_override("secret", "s3cret-for-the-test", group="data_path")
    FakeWatch.made[0].deliver({"proto": "udp", "port": 53}, [b"q"])
    assert c.traffic_wake(_ctx(), {"name": "node1", "sandbox_id": sid}) == "dropped"
    assert shim.state == "suspended"
    assert c.traffic_wake(_ctx(), _signed(stack, sid)) == "woken"
    assert shim.state == "running" and _status(sid) == "running"


def test_a_command_that_wakes_it_first_gives_the_guest_what_was_held(stack, tw):
    sid = _sandbox(stack)
    _asleep(stack, sid)
    FakeWatch.made[0].deliver({"proto": "tcp", "port": 8080}, [b"syn"])
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "hi"]})
    assert st == 200 and r["stdout"] == "hi\n", r
    assert tw["replayed"] == [("sbx-test", "tap0", [b"syn"])] and not _wake_file(stack, sid).exists()
    assert stack["agent"].traffic_wakes(_ctx()) == []
    assert stack["conductor"].traffic_wake(_ctx(), _signed(stack, sid)) == "skipped"


def test_a_failed_restore_keeps_it_suspended_unbooked_and_holds_the_tap_again_later(stack, tw, monkeypatch):
    monkeypatch.setattr(core.Shim, "TRAFFIC_BACKOFF_S", 0.2)
    sid = _sandbox(stack)
    shim = _asleep(stack, sid)
    held = _booked(stack, sid)

    def broken(*a, **kw):
        raise RuntimeError("the restore failed")

    monkeypatch.setattr(stack["agent"].engines["fake"], "restore_suspended", broken)
    FakeWatch.made[0].deliver({"proto": "tcp", "port": 22}, [b"syn"])
    assert stack["conductor"].traffic_wake(_ctx(), _signed(stack, sid)) == "failed"
    assert shim.state == "suspended" and _status(sid) == "suspended" and _booked(stack, sid) == held
    rec = [e for e in _events(stack, sid) if e["kind"] == "vm.wake_failed"][-1]["data"]
    assert rec["reason"] == "inbound traffic" and rec["held_packets"] == 1
    assert not _wake_file(stack, sid).exists()
    assert _until(lambda: len(FakeWatch.made) == 2 and FakeWatch.made[1].started)


def test_a_delete_lets_go_of_the_tap_and_requests_of_gone_owners_are_removed(stack, tw):
    sid = _sandbox(stack)
    _asleep(stack, sid)
    w = FakeWatch.made[0]
    w.deliver({"proto": "tcp", "port": 80}, [b"syn"])
    assert _wake_file(stack, sid).exists()
    st, _ = call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")
    assert st == 204
    stack["app"].drain()
    stack["agent"].drain()
    assert w.released and not _wake_file(stack, sid).exists()
    stale = _wake_file(stack, str(uuid.uuid4()))
    stale.write_text("{}")
    odd = stack["agent"].shims.dir / ".wake" / f".{sid}.tmp"
    odd.write_text("{}")
    assert stack["agent"].traffic_wakes(_ctx()) == []
    assert not stale.exists() and odd.exists()


def test_the_agent_asks_again_only_after_a_while(stack, tw, monkeypatch):
    sid = _sandbox(stack)
    _asleep(stack, sid)
    asked = []
    monkeypatch.setattr(stack["conductor"], "traffic_wake", lambda ctx, request: asked.append(request["sandbox_id"]))
    FakeWatch.made[0].deliver({"proto": "tcp", "port": 80}, [b"syn"])
    assert stack["agent"].traffic_wakes(_ctx()) == [sid]
    assert stack["agent"].traffic_wakes(_ctx()) == []
    monkeypatch.setattr(type(stack["agent"]), "TRAFFIC_WAKE_RETRY_S", 0.0)
    stack["agent"]._traffic_wake_next.clear()
    assert stack["agent"].traffic_wakes(_ctx()) == [sid] and asked == [sid, sid]


# -- the security review of 0c97781 (docs/wake-on-traffic.md, "Security review") ---------------------------------
def test_r1_its_owners_suspend_of_an_idle_paused_sandbox_is_not_woken_by_traffic(stack, tw):
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    shim.netns, shim.tap = "sbx-test", "tap0"
    with shim._lock:                                              # idle-paused by the idle loop
        shim.engine.pause(shim.handle)
        shim.state = "paused"
        shim._auto_paused = True
    assert _action(stack, sid, "suspend")[0] == 200               # then its owner suspends it to stop paying
    assert _status(sid) == "suspended" and FakeWatch.made == []
    assert shim.status()["wakes_on_traffic"] is False
    assert [e for e in _events(stack, sid) if e["kind"] == "vm.suspended"][-1]["data"]["wakes_on_traffic"] is False


def test_a_pause_that_hardened_an_idle_pause_is_not_woken_by_traffic_once_suspended(stack, tw):
    """redu's speed plan of 4 Dec 2026, R0: a pause asked for (redu's payment suspension) on an idle-paused sandbox
    hardens it; the idle suspend that follows is then its owner's pause's, which traffic does not wake."""
    sid = _sandbox(stack)
    shim = _shim(stack, sid)
    shim.netns, shim.tap = "sbx-test", "tap0"
    with shim._lock:                                              # idle-paused by the idle loop
        shim.engine.pause(shim.handle)
        shim.state = "paused"
        shim._auto_paused = True
    st, r = _action(stack, sid, "pause")
    assert st == 200 and r["result"]["already"] is True, r
    _paused_for(stack, sid, 700)
    assert _scan(stack) == [sid] and _status(sid) == "suspended"
    assert FakeWatch.made == [] and shim.status()["wakes_on_traffic"] is False
    assert [e for e in _events(stack, sid) if e["kind"] == "vm.suspended"][-1]["data"]["wakes_on_traffic"] is False


def test_r5_turning_idle_pause_off_while_suspended_stops_traffic_from_waking_it(stack, tw):
    sid = _sandbox(stack)
    shim = _asleep(stack, sid)
    w = FakeWatch.made[0]
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "idle_pause", "idle_pause_s": 0})
    assert st == 200, r
    assert w.released and shim.status()["wakes_on_traffic"] is False and shim._slept_idle is False
    w.on_traffic({"proto": "tcp", "port": 80})                    # a frame its thread read before it let go
    assert not _wake_file(stack, sid).exists() and stack["agent"].traffic_wakes(_ctx()) == []
    assert shim.state == "suspended" and _status(sid) == "suspended"


def test_r3_a_request_its_owner_no_longer_waits_on_is_removed_not_handed_on_again(stack, tw, monkeypatch):
    sid = _sandbox(stack)
    asked = []
    monkeypatch.setattr(stack["conductor"], "traffic_wake", lambda ctx, request: asked.append(request))
    f = _wake_file(stack, sid)
    f.parent.mkdir(exist_ok=True)
    f.write_text("{}")                                            # left behind beside a running sandbox
    assert stack["agent"].traffic_wakes(_ctx()) == [] and not f.exists() and asked == []


def test_r4_the_hold_lets_go_after_a_while_even_when_the_event_log_fails(stack, tw, monkeypatch):
    monkeypatch.setattr(core.Shim, "TRAFFIC_HOLD_S", 0.2)
    monkeypatch.setattr(core.Shim, "TRAFFIC_BACKOFF_S", 60.0)
    sid = _sandbox(stack)
    shim = _asleep(stack, sid)
    append = shim.log.append

    def full(source, kind, data=None, *a, **kw):
        if kind == "vm.wake_requested":
            raise OSError(28, "No space left on device")
        return append(source, kind, data, *a, **kw)

    monkeypatch.setattr(shim.log, "append", full)
    w = FakeWatch.made[0]
    w.deliver({"proto": "tcp", "port": 80}, [b"syn"])
    assert _wake_file(stack, sid).exists()
    assert _until(lambda: w.released and not _wake_file(stack, sid).exists())
    assert shim.status()["wakes_on_traffic"] is False and "wake_requested" not in shim.status()


def test_r2_a_wake_asked_on_a_stale_status_leaves_a_sandbox_its_owner_suspended_again(stack, tw, monkeypatch):
    sid = _sandbox(stack)
    shim = _asleep(stack, sid)
    FakeWatch.made[0].deliver({"proto": "tcp", "port": 80}, [b"syn"])
    # a command wakes it, its owner suspends it again; the conductor's look at the owner process came before both
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert st == 200, r
    assert _action(stack, sid, "suspend")[0] == 200
    held = _booked(stack, sid)
    agent_api = stack["conductor"].agent
    action = agent_api.action

    def stale(ctx, host, sandbox_id, name, **kw):
        if name == "status" and not stale.done:
            stale.done = True
            return {"state": "suspended", "wake_requested": True}
        return action(ctx, host, sandbox_id, name, **kw)

    stale.done = False
    monkeypatch.setattr(agent_api, "action", stale)
    assert stack["conductor"].traffic_wake(_ctx(), _signed(stack, sid)) == "skipped"
    assert shim.state == "suspended" and _status(sid) == "suspended" and _booked(stack, sid) == held
    assert db.sandbox_get(_ctx(), sid)["resizing_at"] is None


def test_r6_a_host_hands_on_at_most_a_burst_of_wakes_and_the_rest_later(stack, tw, monkeypatch):
    monkeypatch.setattr(type(stack["agent"]), "TRAFFIC_WAKE_BURST", 1)
    monkeypatch.setattr(type(stack["agent"]), "TRAFFIC_WAKE_RATE", 0.001)
    asked = []
    monkeypatch.setattr(stack["conductor"], "traffic_wake", lambda ctx, request: asked.append(request["sandbox_id"]))
    a, b = _sandbox(stack), _sandbox(stack)
    _asleep(stack, a)
    _asleep(stack, b)
    stack["agent"]._traffic_wake_tokens = 1.0
    FakeWatch.made[0].deliver({"proto": "tcp", "port": 80}, [b"syn"])
    FakeWatch.made[1].deliver({"proto": "tcp", "port": 80}, [b"syn"])
    first = stack["agent"].traffic_wakes(_ctx())
    assert len(first) == 1 and stack["agent"].traffic_wakes(_ctx()) == []
    stack["agent"]._traffic_wake_tokens = 1.0                     # a second later, at the configured rate
    second = stack["agent"].traffic_wakes(_ctx())
    assert sorted(first + second) == sorted([a, b]) and sorted(asked) == sorted([a, b])


def test_hardening_a_request_signed_for_one_kind_is_not_taken_for_the_other(stack, tw):
    CONF.set_override("secret", "s3cret-for-the-test", group="data_path")
    sid = _sandbox(stack)
    shim = _asleep(stack, sid)
    FakeWatch.made[0].deliver({"proto": "tcp", "port": 80}, [b"syn"])
    c = stack["conductor"]
    assert c.traffic_wake(_ctx(), _signed(stack, sid, kind=None)) == "dropped"           # an idle suspend's fields
    assert c.traffic_wake(_ctx(), _signed(stack, sid, kind="idle_suspend")) == "dropped"
    assert c.idle_suspend(_ctx(), _signed(stack, sid)) == "dropped"                       # a traffic wake's request
    assert shim.state == "suspended"
    assert c.traffic_wake(_ctx(), _signed(stack, sid)) == "woken" and shim.state == "running"


def test_finding2_the_guests_own_connections_through_the_proxy_are_handed_to_the_hold(stack, tw):
    sid = _sandbox(stack)
    shim = _shim(stack, sid)

    class Proxy:
        def guest_flows(self):
            return {(socket.inet_aton("198.51.100.9"), 443, 40123)}

        def stop(self):
            pass

    shim.egress = Proxy()
    _asleep(stack, sid)
    assert FakeWatch.made[0].kw["own_flows"] == {(socket.inet_aton("198.51.100.9"), 443, 40123)}


def test_finding2_the_proxy_lists_the_guests_connections_as_the_guest_sees_them():
    from sandredu.shim.egress import EgressProxy

    lst = socket.socket()
    lst.bind(("127.0.0.1", 0))
    lst.listen(1)
    guest = socket.create_connection(lst.getsockname())
    conn, _ = lst.accept()
    try:
        p = EgressProxy.__new__(EgressProxy)
        import threading
        p.decide_lock = threading.Lock()
        p._conns = {1: {"data": {"dst_ip": "198.51.100.9", "dst_port": 443}, "socks": [conn], "cut": False},
                    2: {"data": {"dst_ip": "2001:db8::1", "dst_port": 443}, "socks": [conn], "cut": False}}
        assert p.guest_flows() == {(socket.inet_aton("198.51.100.9"), 443, guest.getsockname()[1])}
        conn.close()
        assert p.guest_flows() == set()                           # closed meanwhile: left out
    finally:
        for x in (guest, conn, lst):
            x.close()


@pytest.fixture
def wake_off(stack):
    """[agent] wake_suspended_on_traffic off before the warm VMs start (an owner process reads it as it starts)."""
    CONF.set_override("wake_suspended_on_traffic", False, group="agent")


def test_off_means_off(stack, wake_off, tw):
    sid = _sandbox(stack)
    shim = _asleep(stack, sid)
    assert shim.wake_on_traffic is False and FakeWatch.made == []
    assert shim.status()["wakes_on_traffic"] is False


def test_the_guest_address_and_mac_are_the_engines():
    from sandredu.agent import network
    from sandredu.engines import firecracker

    assert traffic.GUEST_IP == firecracker.GUEST_NET["guest_ip"] == network.GUEST_IP
    assert traffic.GUEST_MAC == firecracker.GUEST_NET["guest_mac"]


# -- what the hold's thread reads (sandredu/shim/traffic.py) -----------------------------------------------------
TAP_MAC = bytes.fromhex("0600a9fe0001")
GUEST_MAC = bytes.fromhex("0600a9fe0002")


def _arp_request(target="169.254.0.2", sha=TAP_MAC, src=TAP_MAC, oper=1):
    return (b"\xff" * 6 + src + b"\x08\x06" + struct.pack("!HHBBH", 1, 0x0800, 6, 4, oper) + sha +
            socket.inet_aton("169.254.0.1") + b"\0" * 6 + socket.inet_aton(target))


def _ipv4(proto, payload, frag=0, ihl=5):
    ip = struct.pack("!BBHHHBBH4s4s", 0x40 | ihl, 0, 20 + len(payload), 1, frag, 64, proto, 0,
                     socket.inet_aton("203.0.113.7"), socket.inet_aton("169.254.0.2")) + b"\0" * (ihl * 4 - 20)
    return GUEST_MAC + TAP_MAC + b"\x08\x00" + ip + payload


def test_arp_requests_for_the_guest_are_answered_as_the_guest():
    req = _arp_request()
    reply = traffic.arp_reply(req, GUEST_MAC, socket.inet_aton("169.254.0.2"))
    assert reply[:6] == TAP_MAC and reply[6:12] == GUEST_MAC and reply[12:14] == b"\x08\x06"
    assert struct.unpack("!HHBBH", reply[14:22]) == (1, 0x0800, 6, 4, 2)
    assert reply[22:28] == GUEST_MAC and reply[28:32] == socket.inet_aton("169.254.0.2")
    assert reply[32:38] == TAP_MAC and reply[38:42] == socket.inet_aton("169.254.0.1")
    g = socket.inet_aton("169.254.0.2")
    assert traffic.arp_reply(_arp_request(target="169.254.0.1"), GUEST_MAC, g) is None
    assert traffic.arp_reply(_arp_request(oper=2), GUEST_MAC, g) is None
    assert traffic.arp_reply(_arp_request(sha=b"\x01" * 6, src=b"\x01" * 6), GUEST_MAC, g) is None
    assert traffic.arp_reply(_arp_request(src=b"\x02" * 6), GUEST_MAC, g) is None
    assert traffic.arp_reply(req[:41], GUEST_MAC, g) is None
    assert traffic.arp_reply(_ipv4(6, b"\0" * 20), GUEST_MAC, g) is None


def test_tcp_flows_name_source_address_and_ports():
    tcp = struct.pack("!HH", 443, 40123) + b"\0" * 16
    assert traffic.tcp_flow(_ipv4(6, tcp)) == (socket.inet_aton("203.0.113.7"), 443, 40123)
    assert traffic.tcp_flow(_ipv4(6, tcp, ihl=6)) == (socket.inet_aton("203.0.113.7"), 443, 40123)
    assert traffic.tcp_flow(_ipv4(17, tcp)) is None
    assert traffic.tcp_flow(_ipv4(6, tcp, frag=185)) is None
    assert traffic.tcp_flow(_ipv4(6, b"\0\0")) is None
    assert traffic.tcp_flow(_arp_request()) is None


def test_ipv4_frames_say_their_protocol_and_port_and_nothing_else_counts():
    tcp = struct.pack("!HH", 40000, 8080) + b"\0" * 16
    assert traffic.ipv4_info(_ipv4(6, tcp)) == {"proto": "tcp", "port": 8080}
    assert traffic.ipv4_info(_ipv4(17, struct.pack("!HH", 5353, 53) + b"\0" * 4)) == {"proto": "udp", "port": 53}
    assert traffic.ipv4_info(_ipv4(6, tcp, ihl=6)) == {"proto": "tcp", "port": 8080}
    assert traffic.ipv4_info(_ipv4(1, b"\x08\x00" + b"\0" * 6)) == {"proto": "icmp"}
    assert traffic.ipv4_info(_ipv4(6, tcp, frag=185)) == {"proto": "tcp"}          # a later fragment: no header
    assert traffic.ipv4_info(_ipv4(47, b"")) == {"proto": "47"}
    assert traffic.ipv4_info(_ipv4(6, b"\0\0")) == {"proto": "tcp"}               # cut short: no port
    assert traffic.ipv4_info(_arp_request()) is None
    ipv6 = GUEST_MAC + TAP_MAC + b"\x86\xdd" + b"\x60" + b"\0" * 39
    assert traffic.ipv4_info(ipv6) is None
    assert traffic.ipv4_info(_ipv4(6, tcp)[:30]) is None
    assert traffic.netns_path("sbx-1") == "/run/netns/sbx-1" and traffic.netns_path("/proc/1/ns/net") == "/proc/1/ns/net"

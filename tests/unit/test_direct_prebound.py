"""The direct endpoint's socket bound when a warm VM starts on a network of an owner's (redu's speed plan of 4 Dec 2026,
S3 M1; docs/direct.md): the claim only listens on it, with the token and limits that claim brings.

What is checked here:
  - a bound socket that does not listen refuses every connection, as when nothing is bound (the property the change
    rests on), and accepts once it listens;
  - never bound ahead outside a namespace; the claim's endpoint listens on it with no thread made, entered or joined,
    and the token is still the claim's; it serves one endpoint at most, only for the namespace, address and port it was
    made for; a listen that fails, or a stop that came first, leave nothing open and fall back as before; nothing from
    its waiting thread reaches stderr;
  - the owner process: bound at a warm start only (never a cold one, never without a namespace or the agent's word);
    a claim without an endpoint, or a VM moved by attach_network, closes it unused; the agent's direct_stop and a
    destroy close it;
  - the agent names it only for a warm VM whose namespace has the port's rule on a network of an owner's.
"""
import http.client
import json
import pathlib
import socket
import threading
import time
import types
import uuid

import pytest

from sandredu.agent import manager as agent_manager
from sandredu.conf import CONF
from sandredu.engines import base
from sandredu.shim import direct
from sandredu.shim.core import Shim

from tests.unit.fakes import FakeEngine
from tests.unit.test_direct_endpoint import TOKEN, FakeShim, _post

HERE = "127.0.0.1"


def _refused(addr) -> bool:
    try:
        socket.create_connection(addr, timeout=2).close()
    except ConnectionRefusedError:
        return True
    return False


def _bound_addr(pb):
    return pb._sock.getsockname()[:2]


@pytest.fixture
def made_here(monkeypatch):
    """Sockets made where a test can reach them: bound ahead (bind_in) and made at the claim (listen_in) on 127.0.0.1,
    an unused port, no namespace; each recorded."""
    bound, listened = [], []

    def bind_here(netns, port, host):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HERE, 0))
        bound.append((netns, port, host, s.getsockname()[:2]))
        return s

    def listen_here(netns, port, host):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HERE, 0))
        s.listen(16)
        listened.append((netns, port, host, s.getsockname()[:2]))
        return s

    monkeypatch.setattr(direct, "bind_in", bind_here)
    monkeypatch.setattr(direct, "listen_in", listen_here)
    return types.SimpleNamespace(bound=bound, listened=listened)


# -- the property it rests on ----------------------------------------------------------------------------------------
def test_a_bound_socket_that_does_not_listen_refuses_every_connection():
    s = direct.bind_in(None, 0, HERE)
    try:
        addr = s.getsockname()[:2]
        assert _refused(addr)
        assert _refused(addr)                          # and again: nothing waits in a queue either
        s.listen(direct.BACKLOG)                       # POSITIVE CONTROL: the same socket, listening
        socket.create_connection(addr, timeout=2).close()
    finally:
        s.close()


def test_a_prebound_socket_refuses_until_an_endpoint_listens_on_it():
    pb = direct.Prebound(None, 0, HERE, allow_here=True)
    addr = _bound_addr(pb)
    assert _refused(addr)
    ep = direct.DirectEndpoint(FakeShim(), None, 0, TOKEN).start(HERE, allow_here=True, prebound=pb)
    try:
        assert ep.prebound_used and not pb.held and ep.address == addr
        socket.create_connection(addr, timeout=2).close()
    finally:
        ep.stop()


def test_a_socket_is_never_bound_ahead_outside_a_namespace():
    with pytest.raises(ValueError):
        direct.Prebound(None, 0, HERE)


# -- the endpoint that takes it --------------------------------------------------------------------------------------
def test_the_claims_endpoint_listens_on_it_and_makes_no_thread(monkeypatch):
    pb = direct.Prebound(None, 0, HERE, allow_here=True)
    addr = _bound_addr(pb)
    made = []
    real = threading.Thread

    def counted(*a, **kw):
        made.append(kw.get("name"))
        return real(*a, **kw)
    monkeypatch.setattr(direct.threading, "Thread", counted)
    monkeypatch.setattr(direct, "listen_in", lambda *a: pytest.fail("a socket made at the claim"))
    shim = FakeShim()
    ep = direct.DirectEndpoint(shim, None, 0, TOKEN).start(HERE, allow_here=True, prebound=pb)
    monkeypatch.setattr(direct.threading, "Thread", real)
    try:
        assert made == []                              # nothing made, entered or joined on the claim's path
        # the token is the claim's: the holder runs a command, anyone else is refused before any body is read
        assert _post(http.client.HTTPConnection(*addr, timeout=5), {"argv": ["true"]}, token="x" * 43)[0] == 401
        status, out = _post(http.client.HTTPConnection(*addr, timeout=5), {"argv": ["true"]})
        assert status == 200 and out["exit_code"] == 0 and len(shim.calls) == 1
    finally:
        ep.stop()
    assert _refused(addr)                              # stopped: nothing listens there any more


def test_it_serves_one_endpoint_at_most(made_here):
    pb = direct.Prebound(None, 0, HERE, allow_here=True)
    first = direct.DirectEndpoint(FakeShim(), None, 0, TOKEN).start(HERE, allow_here=True, prebound=pb)
    first.stop()
    second = direct.DirectEndpoint(FakeShim(), None, 0, TOKEN).start(HERE, allow_here=True, prebound=pb)
    try:
        assert first.prebound_used and not second.prebound_used
        assert len(made_here.listened) == 1 and second.address == made_here.listened[0][3]
    finally:
        second.stop()


@pytest.mark.parametrize("netns,port,host", [(None, 0, "127.0.0.2"), (None, 1, HERE), ("sbx-other", 0, HERE)])
def test_one_made_for_another_namespace_address_or_port_is_closed_and_not_used(made_here, netns, port, host):
    pb = direct.Prebound(None, 0, HERE, allow_here=True)
    addr = _bound_addr(pb)
    ep = direct.DirectEndpoint(FakeShim(), netns, port, TOKEN).start(host, allow_here=True, prebound=pb)
    try:
        assert not ep.prebound_used and not pb.held
        assert made_here.listened == [(netns, port, host, ep.address)]
        assert _refused(addr)
    finally:
        ep.stop()


def test_a_listen_that_fails_closes_it_and_makes_the_socket_as_before(made_here):
    pb = direct.Prebound(None, 0, HERE, allow_here=True)
    real, closed = pb._sock, []

    class Failing:
        def listen(self, n):
            raise OSError(98, "Address already in use")

        def close(self):
            closed.append(True)
            real.close()
    pb._sock = Failing()
    ep = direct.DirectEndpoint(FakeShim(), None, 0, TOKEN).start(HERE, allow_here=True, prebound=pb)
    try:
        assert closed == [True] and not ep.prebound_used and len(made_here.listened) == 1
        socket.create_connection(ep.address, timeout=2).close()
    finally:
        ep.stop()


def test_a_stop_that_came_first_leaves_nothing_open():
    pb = direct.Prebound(None, 0, HERE, allow_here=True)
    addr = _bound_addr(pb)
    e = direct.DirectEndpoint(FakeShim(), None, 0, TOKEN)
    e.stopped.set()
    e.start(HERE, allow_here=True, prebound=pb)
    assert e._sock is None and not pb.held and _refused(addr)
    assert pb._go.is_set() and pb._run is None         # its waiting thread ends with nothing to run


def test_nothing_from_its_waiting_thread_reaches_stderr(capfd, monkeypatch):
    escaped = []
    monkeypatch.setattr(threading, "excepthook", lambda args: escaped.append(args.exc_type))
    pb = direct.Prebound(None, 0, HERE, allow_here=True)
    pb._sock.close()
    pb._sock = None
    ran = threading.Event()

    def boom():
        ran.set()
        raise RuntimeError("an accept loop that fails")
    assert pb.go(boom)
    assert ran.wait(2)
    time.sleep(0.1)
    assert escaped == [] and capfd.readouterr().err == ""
    assert pb.go(lambda: None) is False                 # one run at most


# -- the owner process ------------------------------------------------------------------------------------------------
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


BIND = {"port": 0, "address": HERE}


def _shim(warm=True, netns="sbx-test", direct_bind=BIND):
    engine = FakeEngine()
    root = pathlib.Path(CONF.state_path)
    tpl = base.TemplateArtifacts(name="t", kernel=None, rootfs=None, scratch=None, boot_args="", network=True)
    snap = engine.build_snapshot(tpl, root / f"snap-{uuid.uuid4().hex[:6]}")
    sid = str(uuid.uuid4())
    shim = Shim(sid, root / sid[:8], snap, engine, netns=netns, direct_bind=direct_bind)
    _made.append(shim)
    shim.start(warm=warm)
    return shim


def _asked(**kw):
    return {"port": 0, "token": TOKEN, "address": HERE, **kw}


def test_a_warm_start_binds_ahead_and_its_claim_listens_on_that_socket(made_here):
    shim = _shim()
    pb = shim._prebound
    assert pb is not None and pb.held and "direct_bind_ms" in shim.timings
    assert made_here.bound and made_here.bound[0][:3] == ("sbx-test", 0, HERE)     # in its namespace, as named
    addr = _bound_addr(pb)
    assert _refused(addr)                                 # a warm VM: no endpoint, nothing accepted
    r = shim.claim({"project_id": "p1", "user_id": "u1"}, direct=_asked())
    assert r["direct"] == {"port": 0, "ops": ["exec"]} and r["timings"]["direct_prebound"] is True
    assert made_here.listened == [] and shim._prebound is None and shim.direct.address == addr
    assert _post(http.client.HTTPConnection(*addr, timeout=5), {"argv": ["true"]}, token="x" * 43)[0] == 401
    events = [json.loads(x)["kind"] for x in (shim.workdir / "events.jsonl").read_text().splitlines()]
    assert "direct.started" in events


@pytest.mark.parametrize("kw", [{"warm": False}, {"netns": None}, {"direct_bind": None}])
def test_nothing_is_bound_ahead_for_a_cold_start_without_a_namespace_or_the_agents_word(made_here, kw):
    shim = _shim(**kw)
    assert shim._prebound is None and made_here.bound == [] and "direct_bind_ms" not in shim.timings


def test_a_failure_to_bind_ahead_leaves_the_claim_the_path_from_before(made_here, monkeypatch):
    monkeypatch.setattr(direct, "bind_in", lambda *a: (_ for _ in ()).throw(OSError(99, "no such address")))
    shim = _shim()
    assert shim._prebound is None
    r = shim.claim({"project_id": "p1", "user_id": "u1"}, direct=_asked())
    assert r["direct"]["port"] == 0 and "direct_prebound" not in r["timings"] and len(made_here.listened) == 1


def test_a_claim_without_an_endpoint_closes_it_unused(made_here):
    shim = _shim()
    pb = shim._prebound
    addr = _bound_addr(pb)
    r = shim.claim({"project_id": "p1", "user_id": "u1"})
    assert "direct" not in r and shim._prebound is None and not pb.held and pb._go.is_set()
    assert _refused(addr)


def test_a_vm_moved_onto_another_network_keeps_the_path_from_before(made_here):
    shim = _shim()
    pb = shim._prebound
    r = shim.claim({"project_id": "p1", "user_id": "u1"}, net={"network_id": "net-2"}, direct=_asked())
    assert r["direct"]["port"] == 0 and "direct_prebound" not in r["timings"]
    assert not pb.held and len(made_here.listened) == 1 and shim.direct.address == made_here.listened[0][3]


def test_a_second_claim_makes_its_socket_as_before(made_here):
    shim = _shim()
    first = shim.claim({"project_id": "p1", "user_id": "u1"}, direct=_asked())
    second = shim.claim({"project_id": "p1", "user_id": "u1"}, direct=_asked(token="s" * 43))
    assert first["timings"]["direct_prebound"] is True and "direct_prebound" not in second["timings"]
    assert len(made_here.listened) == 1


def test_the_agents_direct_stop_and_a_destroy_close_it(made_here):
    shim = _shim()
    pb = shim._prebound
    assert shim.direct_stop(reason="setting") == {"stopped": False}
    assert shim._prebound is None and not pb.held
    other = _shim()
    pb2 = other._prebound
    other.destroy()
    assert other._prebound is None and not pb2.held


# -- the agent --------------------------------------------------------------------------------------------------------
def _agent(handle):
    a = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
    a.netinfo = {"sb-1": handle}
    return a


def _handle(**kw):
    h = dict(ip="10.1.1.23", network_id="net-own", project_id="p1", direct_port=49983)
    h.update(kw)
    return types.SimpleNamespace(**h)


@pytest.fixture
def port_on():
    CONF.set_override("direct_port", 49983, group="agent")
    CONF.set_override("sandbox_network_id", "net-shared", group="neutron")
    yield
    CONF.clear_override("direct_port", group="agent")
    CONF.clear_override("sandbox_network_id", group="neutron")


def test_the_agent_names_it_only_for_a_warm_vm_whose_namespace_has_the_rule(port_on):
    want = {"direct_bind": {"port": 49983, "address": "10.1.1.23"}}
    assert _agent(_handle())._direct_bind_kw("sb-1", warm=True, network=True) == want
    assert _agent(_handle())._direct_bind_kw("sb-1", warm=False, network=True) == {}      # a cold start
    assert _agent(_handle())._direct_bind_kw("sb-1", warm=True, network=False) == {}      # no network of its own
    assert _agent(_handle(direct_port=0))._direct_bind_kw("sb-1", warm=True, network=True) == {}   # made before
    assert _agent(_handle(network_id="net-shared"))._direct_bind_kw("sb-1", warm=True, network=True) == {}
    assert _agent(_handle(ip=None))._direct_bind_kw("sb-1", warm=True, network=True) == {}
    assert _agent(None)._direct_bind_kw("sb-1", warm=True, network=True) == {}
    CONF.set_override("direct_port", CONF.agent.egress_port, group="agent")     # never the egress proxy's port
    assert _agent(_handle(direct_port=CONF.agent.egress_port))._direct_bind_kw("sb-1", warm=True, network=True) == {}
    CONF.set_override("direct_port", 0, group="agent")
    assert _agent(_handle(direct_port=0))._direct_bind_kw("sb-1", warm=True, network=True) == {}   # off


def test_an_endpoint_that_cannot_start_closes_it(made_here):
    shim = _shim()
    pb = shim._prebound
    addr = _bound_addr(pb)
    r = shim.claim({"project_id": "p1", "user_id": "u1"}, direct=_asked(token="short"))   # refused by the endpoint
    assert "direct" not in r and shim.direct is None and not pb.held and pb._go.is_set() and _refused(addr)


# -- the owner process's configuration ---------------------------------------------------------------------------------
def test_the_agent_writes_it_into_the_owner_process_configuration(tmp_path):
    from sandredu.agent.shims import ShimSupervisor

    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    CONF.set_override("vmm_socket", str(tmp_path / "no-vmm.sock"), group="agent")
    try:
        sup = ShimSupervisor(tmp_path / "sandboxes", {"fake": FakeEngine()}, {})
        snap = types.SimpleNamespace(directory=tmp_path / "snap")
        for sid, kw in (("sb-1", {"direct_bind": {"port": 49983, "address": "10.1.1.23"}}), ("sb-2", {})):
            with pytest.raises(Exception):  # noqa: B017 - whatever the missing vmm raises
                sup.start(sid, "fake", snap, warm=True, netns="sbx-1", **kw)
        cfg = json.loads((tmp_path / "sandboxes" / "sb-1.shim.json").read_text())
        assert cfg["direct_bind"] == {"port": 49983, "address": "10.1.1.23"}
        assert "direct_bind" not in json.loads((tmp_path / "sandboxes" / "sb-2.shim.json").read_text())
    finally:
        for k in ("shim_mode", "shim_launcher", "vmm_socket"):
            CONF.clear_override(k, group="agent")


@pytest.mark.parametrize("restore", [False, True])
def test_the_owner_process_takes_it_from_its_configuration_except_at_a_restore(tmp_path, monkeypatch, restore):
    from sandredu.cmd import shim as cmd_shim

    seen = {}

    class Owner:
        state = "running"

        def __init__(self, *a, **kw):
            seen.update(kw)
            self.log = types.SimpleNamespace(append=lambda *a, **k: None, close=lambda: None)

        def start(self, warm=True):
            return {"state": "warm"}

        def restore_saved(self):
            return {"state": "running"}

    class Server:
        def __init__(self, *a):
            pass

        def serve_forever(self, **kw):
            pass

    monkeypatch.setattr(cmd_shim, "Shim", Owner)
    monkeypatch.setattr(cmd_shim, "ShimServer", Server)
    monkeypatch.setattr(cmd_shim, "load_engine", lambda *a, **kw: object())
    monkeypatch.setattr(cmd_shim.base, "load_snapshot", lambda d: types.SimpleNamespace(meta={}))
    monkeypatch.setattr(cmd_shim.signal, "signal", lambda *a: None)
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"sandbox_id": "s1", "workdir": str(tmp_path), "snapshot_dir": str(tmp_path),
                               "control_socket": str(tmp_path / "x.sock"), "restore": restore,
                               "direct_bind": {"port": 49983, "address": "10.1.1.23"}}))
    assert cmd_shim.main(["--config", str(cfg)]) == 0
    assert seen["direct_bind"] == (None if restore else {"port": 49983, "address": "10.1.1.23"})

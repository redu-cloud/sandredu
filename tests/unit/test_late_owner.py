"""A sandbox directory that exists again after its cleanup (issue #18): an owner process that started after the agent
gave up waiting for it makes the directory again and starts its VM, and every destroy of it returned early for an
hour. Since the fix such a directory is cleaned up again, while one its cleanup could not remove is not cleaned up
again at every report. The first two tests come from the review of the fix (2026-11-07)."""

import logging
import shutil
import socket
import threading
import time

from sandredu.common import context
from sandredu.common.framing import recv_frame, send_frame
from sandredu.conf import CONF
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_cleanup_once import _two_sandboxes


class CountingNet:
    """Stands in for NetworkManager: counts cleanups (each one with no port id is a Neutron lookup by device_id)."""
    pool = None
    work = None

    def __init__(self):
        self.cleanups = []

    def cleanup(self, sid, port_id, recycle_network=None, ovs_port=None, port=None):
        self.cleanups.append((sid, port_id))

    def retry_failed_deletes(self):
        return 0

    def moves_due(self):
        return []


def _deleted(stack, monkeypatch):  # noqa: F811
    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    assert agent._nothing_left(sid)
    net = CountingNet()
    monkeypatch.setattr(agent, "network", net)
    monkeypatch.setattr(agent, "conductor", None)
    kills = []
    monkeypatch.setattr(agent.shims, "_kill_leftover_vmms", lambda s: kills.append(s) or True)
    return agent, sid, net, kills


def test_destroys_racing_a_late_owner_process_still_starting_clean_up_once(stack, monkeypatch):  # noqa: F811
    agent, sid, net, kills = _deleted(stack, monkeypatch)
    wd = agent.shims.workdir(sid)
    wd.mkdir()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(wd / "shim.sock"))
    srv.listen(5)                       # cmd/shim.py: ShimServer binds before Shim.start, serves after it
    got = []

    def owner():
        time.sleep(1.5)                 # still starting: connects wait in the backlog
        c, _ = srv.accept()
        req = recv_frame(c)
        got.append(req)
        send_frame(c, {"id": req["id"], "ok": True, "result": {"state": "destroyed"}})
        time.sleep(0.05)
        c.close()
        srv.close()                     # the owner process ends after its destroy

    threading.Thread(target=owner, daemon=True).start()
    results, errors = [], []

    def rpc(reason):
        try:
            results.append(agent.destroy(context.get_admin_context(), sid, reason=reason))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t1 = threading.Thread(target=rpc, args=("orphan: not live in the database",))
    t1.start()
    time.sleep(0.2)
    agent._cleanup_in_background(sid, "owner process gone")
    t2 = threading.Thread(target=rpc, args=("api",))
    t2.start()
    t1.join(10)
    t2.join(10)
    agent.drain()
    assert errors == [] and results == [{"destroyed": sid}] * 2
    assert [r["op"] for r in got] == ["destroy"]
    assert len(net.cleanups) == 1 and kills == []
    assert not wd.exists() and agent._nothing_left(sid)


def test_the_vmm_list_cleans_up_only_the_directory_made_again(stack, monkeypatch):  # noqa: F811
    import sandredu.vmm.server as vmm_server

    agent = stack["agent"]
    a, b = _two_sandboxes(stack)
    for sid in (a, b):
        assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    net = CountingNet()
    monkeypatch.setattr(agent, "network", net)
    monkeypatch.setattr(agent, "conductor", None)
    monkeypatch.setattr(agent.shims, "_kill_leftover_vmms", lambda s: True)
    wd = agent.shims.workdir(b)
    wd.mkdir()                          # b's late owner process made its directory, then its start failed
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(wd / "shim.sock"))
    s.close()

    class FakeVMM:
        def __init__(self, path):
            pass

        def call(self, op, **kw):
            if op == "standby":
                return {"standby": 0}
            return {"shims": [{"sandbox_id": a, "pid": 1, "alive": False, "returncode": 0},
                              {"sandbox_id": b, "pid": 2, "alive": False, "returncode": 1}]}

    monkeypatch.setattr(vmm_server, "VMMClient", FakeVMM)
    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    try:
        for _ in range(3):
            agent.report()
            agent.drain()
    finally:
        CONF.set_override("shim_mode", "inline", group="agent")
        CONF.clear_override("shim_launcher", group="agent")
    assert [x[0] for x in net.cleanups] == [b]
    assert not wd.exists()


def test_a_directory_its_cleanup_could_not_remove_is_not_cleaned_up_at_every_report(stack, monkeypatch,  # noqa: F811
                                                                                     caplog):
    # a read-only filesystem, an immutable flag or a security module keeps the directory: each report found it,
    # took it for one made again and ran a cleanup with a Neutron lookup, every 20 s without end
    agent = stack["agent"]
    sid, _ = _two_sandboxes(stack)
    wd = agent.shims.workdir(sid)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)    # the owner process's control socket, as it leaves it
    s.bind(str(wd / "shim.sock"))
    s.close()
    real = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda p, *a, **kw: None if str(p) == str(wd) else real(p, *a, **kw))
    caplog.set_level(logging.WARNING)
    assert call(stack["app"], "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    assert wd.exists() and sid in agent.shims.stuck and "could not remove" in caplog.text
    net = CountingNet()
    monkeypatch.setattr(agent, "network", net)
    monkeypatch.setattr(agent, "conductor", None)
    caplog.clear()
    for _ in range(4):                                        # dead() names it at every second report
        agent.report()
        agent.drain()
    assert agent._nothing_left(sid) and net.cleanups == [] and "does not answer" not in caplog.text
    # a change in it (an owner process binding its socket there) makes it one to clean up again
    (wd / "shim.sock").unlink()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(wd / "shim.sock"))
    s.close()
    assert not agent._nothing_left(sid)

"""A create's first command carried inside the warm claim (c44c8d9) waits as long as an exec of it (release review of 5
Dec 2026, M1). The agent's call to the owner process was cut off at the client's base wait (120 s), while an exec waits
the command's own timeout plus 30 s; the API meanwhile waited the command's timeout plus 5 s. Now the agent's wait for
the owner process and the API's wait for the agent nest for such a claim exactly as for an exec of the same command.
Checked against the real socket client and a stand-in owner process that answers late: the in-process client has no
socket timeout, which is why no test saw it."""
import pathlib
import socket
import threading
import time
import uuid

import pytest

from sandredu.agent.rpcapi import AgentAPI
from sandredu.common.framing import recv_frame, send_frame
from sandredu.conf import CONF
from sandredu.shim.client import ShimClient


def _owner(delay):
    """A stand-in owner process on a Unix socket: each request answered after `delay` seconds."""
    path = str(pathlib.Path(CONF.state_path) / f"o-{uuid.uuid4().hex[:8]}.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(4)

    def serve(c):
        with c:
            while True:
                try:
                    req = recv_frame(c)
                except Exception:  # noqa: BLE001
                    return
                if req is None:
                    return
                time.sleep(delay)
                try:
                    send_frame(c, {"id": req["id"], "ok": True, "result": {"op": req["op"]}})
                except OSError:
                    return

    def accept():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(c,), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()
    return path, srv


def test_a_claim_carrying_a_first_command_waits_for_it_as_an_exec_does():
    path, srv = _owner(delay=1.5)
    try:
        c = ShimClient(path, timeout=0.5)                 # 0.5 s stands in for the base 120 s
        t0 = time.monotonic()
        got = c.call("claim", owner={"project_id": "p1"}, first_exec={"argv": ["sleep", "1"], "timeout_ms": 1000})
        assert got == {"op": "claim"} and 1.4 <= time.monotonic() - t0 < 5
        assert c.call("exec", argv=["sleep", "1"], timeout_ms=1000) == {"op": "exec"}    # exec's own rule, as before
        with pytest.raises((TimeoutError, socket.timeout)):          # POSITIVE CONTROL: a claim without one
            c.call("claim", owner={"project_id": "p1"})
    finally:
        srv.close()


@pytest.mark.parametrize("timeout_ms", [1000, 60000, 115000, 200000, 3600000])
def test_the_waits_nest_for_a_claims_first_command_as_for_an_exec(timeout_ms, monkeypatch):
    c = ShimClient("/nonexistent")
    claim_s = c.wait_s("claim", {"first_exec": {"timeout_ms": timeout_ms}})
    assert claim_s == c.wait_s("exec", {"timeout_ms": timeout_ms}) >= timeout_ms / 1000 + 30
    assert c.wait_s("claim", {}) == c.timeout                         # a claim without one: the base wait
    seen = {}

    def fake_call(self, ctx, host, method, timeout=None, fallback_timeout=None, **kw):
        seen[method] = (timeout, fallback_timeout)
        return {}
    monkeypatch.setattr(AgentAPI, "_call", fake_call)
    api = AgentAPI()
    api.exec(None, "h", "s", argv=["x"], timeout_ms=timeout_ms)
    api.claim(None, "h", "s", owner={}, first_exec={"argv": ["x"], "timeout_ms": timeout_ms})
    warm = CONF.api.warm_claim_timeout_s
    exec_s = seen["exec"][0]
    # the API waits for the claim what it would for an exec of the command, more (its fallback to RPC likewise)
    assert seen["claim"] == (warm + exec_s, min(AgentAPI.CLAIM_RPC_FALLBACK_S, warm) + exec_s)
    # and that is at least the agent's wait for the owner process, as for an exec, once the command outlasts the base
    if timeout_ms / 1000 + 30 >= c.timeout:
        assert seen["claim"][0] >= claim_s - 1

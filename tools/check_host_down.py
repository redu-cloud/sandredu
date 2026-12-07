#!/usr/bin/env python3
"""Live check that nothing waits for a host whose agent stopped reporting (2ef7594). Runs inside the test VM: it
stops the agent with --stop-cmd (the vmm keeps the sandboxes running), waits until the API's metrics say the host is
down, then times an exec on a running sandbox (expected: 503 AgentUnavailable after one status probe of at most 5 s),
a create (on a single-node cloud: 503 NoValidHost at once, after the warm VM it claimed was dropped) and a delete
(expected: 204 without the agent, after the conductor's own probe). Then it starts the agent again and waits until the deleted sandbox's owner process is gone (the host destroys
it at its first report) and a new sandbox runs a command. The agent is started again whatever happens. Prints one
JSON line.

Usage: check_host_down.py [--template ubuntu-node-v2] [--stop-cmd ...] [--start-cmd ...]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import time

import openstack

from sandredu.client import APIError, Client

KOLLA_STOP = "sudo systemctl stop kolla-sandredu_agent-container"
KOLLA_START = "sudo systemctl start kolla-sandredu_agent-container"


def host_up(c: Client, host: str) -> int | None:
    text = c.request("GET", "/v1/metrics")
    text = text.decode() if isinstance(text, bytes) else str(text)
    m = re.search(r'^sandredu_host_up\{host="%s"\} (\d)$' % re.escape(host), text, re.M)
    return int(m.group(1)) if m else None


def wait_for(pred, timeout_s: float, step_s: float = 2.0) -> float | None:
    """Seconds until pred() was true, or None after timeout_s."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        if pred():
            return round(time.monotonic() - t0, 1)
        time.sleep(step_s)
    return None


def timed(fn):
    t0 = time.monotonic()
    try:
        r = fn()
        return {"status": "ok", "ms": round((time.monotonic() - t0) * 1000, 1), "result": r}
    except APIError as e:
        title = (e.body.get("errors") or [{}])[0].get("title") if isinstance(e.body, dict) else None
        detail = (e.body.get("errors") or [{}])[0].get("detail") if isinstance(e.body, dict) else str(e.body)
        return {"status": e.status, "ms": round((time.monotonic() - t0) * 1000, 1), "title": title,
                "detail": (detail or "")[:200]}


def owner_running(sid: str) -> bool:
    """An owner process from the vmm's standby (c0429a1) has no sandbox id in its command line: its stdout is the
    sandbox's log (`<id>.shim.log`). Its /proc entries are root's, hence sudo."""
    script = ("for p in $(pgrep -f sandredu.cmd.shim); do readlink /proc/$p/fd/1; done; "
              "pgrep -fa sandredu.cmd.shim")
    out = subprocess.run(["sudo", "sh", "-c", script], capture_output=True, text=True).stdout
    return f"{sid}.shim.log" in out or sid in out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--stop-cmd", default=KOLLA_STOP)
    ap.add_argument("--start-cmd", default=KOLLA_START)
    ap.add_argument("--down-timeout", type=float, default=240.0)
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    out: dict = {"template": a.template}
    sb = c.sandbox_create(a.template)
    sid, host = sb["id"], sb["host"]
    out.update(sandbox=sid, host=host, exec_up=timed(lambda: c.sandbox_exec(sid, ["true"])["exit_code"]))
    stopped = time.monotonic()
    subprocess.run(shlex.split(a.stop_cmd), check=True)
    try:
        out["down_after_s"] = wait_for(lambda: host_up(c, host) == 0, a.down_timeout, 5.0)
        out["exec_down"] = timed(lambda: c.sandbox_exec(sid, ["true"])["exit_code"])
        created = timed(lambda: c.sandbox_create(a.template)["id"])
        out["create_down"] = created
        if created["status"] == "ok":                    # another host took it: clean up
            c.sandbox_delete(created["result"])
        out["delete_down"] = timed(lambda: c.sandbox_delete(sid))
        out["owner_running_while_down"] = owner_running(sid)
    finally:
        subprocess.run(shlex.split(a.start_cmd), check=True)
        out["agent_down_s"] = round(time.monotonic() - stopped, 1)
    out["up_after_s"] = wait_for(lambda: host_up(c, host) == 1, 240.0, 5.0)
    out["orphan_gone_after_s"] = wait_for(lambda: not owner_running(sid), 120.0)
    again = c.sandbox_create(a.template)
    out["exec_again"] = timed(lambda: c.sandbox_exec(again["id"], ["true"])["exit_code"])
    c.sandbox_delete(again["id"])
    out["ok"] = (out["down_after_s"] is not None
                 and out["exec_down"]["status"] == 503 and out["exec_down"]["title"] == "AgentUnavailable"
                 and out["exec_down"]["ms"] < 8000        # one status probe (5 s) confirms the agent is gone
                 and out["create_down"]["status"] in ("ok", 503) and out["create_down"]["ms"] < 10000
                 and out["delete_down"]["status"] == "ok" and out["delete_down"]["ms"] < 10000
                 and out["orphan_gone_after_s"] is not None and out["exec_again"]["status"] == "ok")
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

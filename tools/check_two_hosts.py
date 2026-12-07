#!/usr/bin/env python3
"""Live check with two sandbox hosts (issue #14). Runs inside the test VM after `sudo scripts/vm/second-agent.sh setup`
and `start`: a second agent and vmm under another host name next to Kolla's (no network on it, its own capacity).

1. both hosts report and get warm VMs of the template;
2. creates land on both hosts (a burst, Placement decides);
3. a drain: the first host disabled, its warm VMs go and new creates go to the second; enabled again;
4. a silent host: the second agent stopped (--stop-cmd); its host is down after [conductor] host_down_after_s, its
   sandboxes answer 503, creates go to the first host; started again (--start-cmd), it comes back;
5. every sandbox made here deleted.

Prints one JSON line per step and a summary. Expect to adjust it on its first run.

Usage: check_two_hosts.py [--template ubuntu-node-v2] [--second sandredu-aio-2] [--burst 4]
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

STOP = "sudo systemctl stop sandredu-agent2"
START = "sudo bash /home/sandredu/sandredu-scripts/second-agent.sh start-agent"


def wait_for(pred, timeout_s: float, step_s: float = 2.0) -> float | None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        if pred():
            return round(time.monotonic() - t0, 1)
        time.sleep(step_s)
    return None


def hosts(c: Client) -> dict[str, dict]:
    return {h["name"]: h for h in c.host_list()}


def host_up(c: Client, host: str) -> bool:
    """From the metrics, as check_host_down.py reads it (the hosts API has no such field)."""
    text = c.request("GET", "/v1/metrics")
    text = text.decode() if isinstance(text, bytes) else str(text)
    m = re.search(r'^sandredu_host_up\{host="%s"\} (\d)$' % re.escape(host), text, re.M)
    return bool(m and m.group(1) == "1")


def warm_on(c: Client, host: str) -> int:
    return sum((hosts(c).get(host) or {}).get("warm", {}).values())


def say(step: str, **out) -> dict:
    print(json.dumps({"step": step, **out}), flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    ap.add_argument("--second", default="sandredu-aio-2")
    ap.add_argument("--burst", type=int, default=4)
    ap.add_argument("--stop-cmd", default=STOP)
    ap.add_argument("--start-cmd", default=START)
    ap.add_argument("--down-timeout", type=float, default=240.0)
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    made: list[str] = []
    results: dict = {}
    try:
        names = sorted(hosts(c))
        first = next(n for n in names if n != a.second)
        results["hosts"] = say("hosts", names=names, first=first, second=a.second)

        # 1. both hosts report and fill warm VMs
        t = wait_for(lambda: warm_on(c, first) > 0 and warm_on(c, a.second) > 0, 300)
        results["warm_both"] = say("warm sets on both hosts", seconds=t,
                                   first=warm_on(c, first), second=warm_on(c, a.second))

        # 2. a burst of creates lands where Placement decides; each runs a command
        placed: dict[str, int] = {}
        for _ in range(a.burst):
            sb = c.sandbox_create(a.template)
            made.append(sb["id"])
            placed[sb["host"]] = placed.get(sb["host"], 0) + 1
            r = c.sandbox_exec(sb["id"], ["true"])
            assert r.get("exit_code") == 0, r
        results["burst"] = say("creates", placed=placed)

        # 3. drain the first host: its warm VMs go, new creates land on the second
        c.host_set(first, disabled=True)
        t = wait_for(lambda: warm_on(c, first) == 0, 120)
        sb = c.sandbox_create(a.template)
        made.append(sb["id"])
        results["drain"] = say("drain", warm_gone_after_s=t, create_went_to=sb["host"])
        c.host_set(first, disabled=False)

        # 4. the second agent goes silent: down after host_down_after_s; its sandboxes answer 503; creates go first
        on_second = [sid for sid in made if c.sandbox_get(sid).get("host") == a.second]
        subprocess.run(shlex.split(a.stop_cmd), check=True)
        try:
            t = wait_for(lambda: not host_up(c, a.second), a.down_timeout)
            out = {"down_after_s": t}
            if on_second:
                t0 = time.monotonic()
                try:
                    c.sandbox_exec(on_second[0], ["true"])
                    out["exec_on_silent_host"] = "answered"
                except APIError as e:
                    out["exec_on_silent_host"] = e.status
                out["exec_ms"] = round((time.monotonic() - t0) * 1000, 1)
            sb = c.sandbox_create(a.template)
            made.append(sb["id"])
            out["create_went_to"] = sb["host"]
            results["silent"] = say("silent second host", **out)
        finally:
            subprocess.run(shlex.split(a.start_cmd), check=False)
        t = wait_for(lambda: host_up(c, a.second) and warm_on(c, a.second) > 0, 300)
        results["back"] = say("second host back", seconds=t)
    finally:
        for sid in made:
            try:
                c.sandbox_delete(sid)
            except APIError as e:
                say("delete failed", sandbox=sid, status=e.status)
        say("deleted", sandboxes=len(made))
    print(json.dumps({"summary": results}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

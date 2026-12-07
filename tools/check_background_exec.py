#!/usr/bin/env python3
"""Background commands (exec with wait false, issue #13), live against a deployed cloud:

1. a command writing one line a second: the 202's latency, and when each line reached the client streaming it
   (`Client.exec_follow`, long polls);
2. a TERM kill of a sleeping command, and a KILL of a command whose own background child must go with it;
3. 4 MB of output: the last 1 MiB kept, the rest counted as lost;
4. idle pause: with idle_pause_s 3, no pause while a quiet background command runs; one after it ends;
5. the list, and the event log's exec.request, exec.result and exec.kill records.

Prints one JSON line with every check and `ok`; deletes the sandbox it made.
Usage: check_background_exec.py --template ubuntu-node-v2
"""

from __future__ import annotations

import argparse
import json
import os
import time

import openstack

from sandredu.client import Client


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    a = ap.parse_args()
    c = Client(openstack.connect(cloud=a.cloud).session)
    out: dict = {}
    sid = c.sandbox_create(a.template, metadata={"idle_pause_s": 3})["id"]
    try:
        t0 = time.monotonic()
        x = c.exec_start(sid, ["sh", "-c", "for i in 1 2 3 4 5; do echo line $i; sleep 1; done"])
        start_ms = (time.monotonic() - t0) * 1000
        arrivals, text, final = [], "", None
        for kind, value in c.exec_follow(sid, x["id"], wait_ms=10000):
            if kind == "exit":
                final = value
            elif kind == "stdout":
                text += value
                arrivals.append(round(time.monotonic() - t0, 2))
        out["stream"] = {"start_ms": round(start_ms, 1), "arrivals_s": arrivals, "text_ok": text == "".join(
            f"line {i}\n" for i in range(1, 6)), "exit_code": final["exit_code"], "pid": final["pid"]}

        k = c.exec_start(sid, ["sleep", "1000"])
        time.sleep(0.5)
        t1 = time.monotonic()
        c.exec_kill(sid, k["id"], signal="TERM")
        while c.exec_get(sid, k["id"])["status"] == "running" and time.monotonic() - t1 < 20:
            time.sleep(0.05)
        r = c.exec_get(sid, k["id"])
        out["term"] = {"status": r["status"], "signal": r["signal"], "ms": round((time.monotonic() - t1) * 1000, 1)}
        g = c.exec_start(sid, ["sh", "-c", "sleep 1000 & sleep 1000"])
        time.sleep(0.5)
        c.exec_kill(sid, g["id"])
        while c.exec_get(sid, g["id"])["status"] == "running":
            time.sleep(0.05)
        left = c.sandbox_exec(sid, ["sh", "-c", "pgrep -c -x sleep || true"])["stdout"].strip()
        out["group_kill"] = {"signal": c.exec_get(sid, g["id"])["signal"], "sleeps_left": left}

        big = c.exec_start(sid, ["sh", "-c", "head -c 3000000 /dev/urandom | base64 -w 76"])
        for kind, value in c.exec_follow(sid, big["id"], wait_ms=10000):
            if kind == "exit":
                break
        r = c.exec_get(sid, big["id"])                       # from offset 0, after the end
        out["big_output"] = {"stdout_bytes": r["stdout_bytes"], "lost": r["stdout_lost"],
                             "kept_from": r["stdout_offset"], "exit_code": r["exit_code"]}

        quiet = c.exec_start(sid, ["sleep", "8"])
        time.sleep(7)                                         # idle_pause_s is 3: it would have paused by now
        ev = c.sandbox_events_all(sid)
        paused_while = [e for e in ev if e["kind"] == "vm.paused" and e["data"].get("reason") == "idle"]
        while c.exec_get(sid, quiet["id"])["status"] == "running":
            time.sleep(0.2)
        time.sleep(6)                                         # now nothing runs: idle pause may come
        ev = list(c.sandbox_events_all(sid))
        paused_after = [e for e in ev if e["kind"] == "vm.paused" and e["data"].get("reason") == "idle"]
        out["idle_guard"] = {"idle_pauses_while_running": len(paused_while),
                             "idle_pauses_after": len(paused_after)}

        listed = c.exec_list(sid)
        kinds = [(e["kind"], e["data"].get("exec_id")) for e in ev if e["kind"].startswith("exec.")]
        out["list_and_log"] = {"listed": len(listed), "requests": sum(1 for k, i in kinds if k == "exec.request" and i),
                               "results": sum(1 for k, i in kinds if k == "exec.result" and i),
                               "kills": sum(1 for k, i in kinds if k == "exec.kill")}
    except Exception as e:  # noqa: BLE001 - what was measured before it is still printed
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        c.sandbox_delete(sid)
    s, t, gk, b, i, ll = (out.get(k, {}) for k in ("stream", "term", "group_kill", "big_output", "idle_guard",
                                                     "list_and_log"))
    arr = s.get("arrivals_s") or []
    out["ok"] = bool(s.get("text_ok") and s.get("exit_code") == 0 and len(arr) >= 4 and arr[-1] - arr[0] >= 3
                     and t.get("signal") == 15 and gk.get("signal") == 9 and gk.get("sleeps_left") == "0"
                     and b.get("lost", 0) > 0 and b.get("stdout_bytes", 0) - b.get("kept_from", 0) == 1024 * 1024
                     and i.get("idle_pauses_while_running") == 0 and i.get("idle_pauses_after", 0) >= 1
                     and ll.get("listed") == 5 and ll.get("kills") == 2 and not out.get("error"))
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

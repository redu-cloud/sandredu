#!/usr/bin/env python3
"""Measure a move between hosts (decision D26) with real Firecracker on this PC: two agents (old host `a`, new host
`b`), each with its own state directory and owner processes as processes, the old host's data path served with TLS and
the new host checking its certificate against a CA made here (decision D28). No network: the snapshot is one built
without a NIC (tools/fc_host_bench.py builds .cache/snapshots/<template>-1c512m-nonet), so the guest's state is checked
from inside it: a file written before the move, and a counter a shell loop in the guest keeps in its memory, which must
go on from where it was (a VM booted again would start it from 1, or not run it at all).

Runs as the user (it needs /dev/kvm only). Its work directory is short: each VM's vsock socket is under it, and a Unix
socket path must stay under 108 bytes. One JSON line per step and check, then a summary.

    tools/check_move.py --snapshot .cache/snapshots/ubuntu-24.04-node-1c512m-nonet \\
        --firecracker .cache/bin/firecracker --workdir /tmp/smv-1
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import sys
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

COUNTER = "i=0; while :; do i=$((i+1)); echo $i > /root/count; sleep 0.2; done"


def out(**kw) -> None:
    print(json.dumps(kw, default=str), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", required=True, type=pathlib.Path, help="a snapshot built without a NIC")
    ap.add_argument("--firecracker", required=True)
    ap.add_argument("--workdir", required=True, type=pathlib.Path, help="short: Unix socket paths go under it")
    a = ap.parse_args()
    wd = a.workdir.resolve()
    if wd.exists():
        sys.exit(f"{wd} exists: give a new directory")
    wd.mkdir(parents=True)
    os.environ["PYTHONPATH"] = str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")   # the owner processes
    from sandredu.conf import CONF

    CONF([], project="sandredu", default_config_files=[])
    for k, v in (("shim_mode", "process"), ("shim_launcher", "local"), ("egress_proxy", False), ("vmm_standby", 0),
                 ("engines", ["firecracker"]), ("network_enabled", False)):
        CONF.set_override(k, v, group="agent")
    fc = str(pathlib.Path(a.firecracker).resolve())
    for k, v in (("firecracker_bin", fc), ("use_jailer", False), ("cgroup_limits", False),
                 ("jailer_uid", os.getuid()), ("jailer_gid", os.getgid())):
        CONF.set_override(k, v, group="firecracker")
    sys.path.insert(0, str(ROOT / "tests" / "unit"))
    from test_moves_transfer import _ca_and_cert          # noqa: E402  (a CA and a certificate for localhost)

    (wd / "tls").mkdir()
    ca, cert, key = _ca_and_cert(wd / "tls")
    for k, v in (("cert_file", cert), ("key_file", key), ("ca_file", ca), ("secret", "check" * 8)):
        CONF.set_override(k, v, group="data_path")

    from sandredu.agent.datapath import DataPathServer
    from sandredu.agent.manager import AgentManager
    from sandredu.common import context
    from sandredu.common.datapath import derive_host_key
    from sandredu.engines import base
    from sandredu.shim import eventlog

    def agent(name: str) -> AgentManager:
        CONF.set_override("state_path", str(wd / name))
        CONF.set_override("host", name)
        return AgentManager(host=name, placement=None, network=None, conductor=None)

    old, new = agent("a"), agent("b")
    snap = base.load_snapshot(a.snapshot.resolve())
    srv = DataPathServer(old, "127.0.0.1", 0, derive_host_key("check" * 8, "a"), 60, cert_file=cert, key_file=key,
                         accepted=[])
    srv.start()
    url = f"https://localhost:{srv.server_address[1]}"
    ctx = context.get_admin_context()
    failures: list[str] = []

    def check(name: str, ok: bool, **kw) -> None:
        out(check=name, ok=bool(ok), **kw)
        if not ok:
            failures.append(name)

    sid = str(uuid.uuid4())
    try:
        old.shims.start(sid, "firecracker", snap, warm=False, rules=[], idle_pause_s=0, egress_deny=[], egress_own=[],
                        egress_host_allow=[])
        c = old.shims.client(sid)
        c.call("claim", owner={"project_id": "check", "user_id": "tool"})
        c.call("write_file", path="/root/before-move", data_b64=base64.b64encode(b"written on a").decode())
        r = c.exec(["/bin/sh", "-c", f"setsid nohup /bin/sh -c '{COUNTER}' > /dev/null 2>&1 &"], timeout_ms=10000)
        check("a: counter started", r.get("exit_code") == 0, exec=r.get("exit_code"))
        time.sleep(2.0)
        before = int(c.exec(["cat", "/root/count"])["stdout"].decode().strip() or 0)
        check("a: counter counts", before >= 5, count=before)

        # as the conductor does: the old host gets the hash of the token the new host makes from its own key
        from sandredu.agent import moves

        move_id = str(uuid.uuid4())
        token = moves.move_token(derive_host_key("check" * 8, "b"), move_id, sid)
        t0 = time.perf_counter()
        offered = old.move_offer(ctx, sid, move_id, moves.token_hash(token))
        t_saved = time.perf_counter()
        out(step="offer", **offered)
        check("a: saved for the move", offered.get("from") == "running" and offered.get("bytes", 0) > 0)
        took = new.move_take(ctx, sid, move_id, url)
        t_back = time.perf_counter()
        out(step="take", **{k: v for k, v in took.items() if k != "manifest"})
        check("b: running", took.get("state") == "running", state=took.get("state"))
        cb = new.shims.client(sid)
        got = cb.call("read_file", path="/root/before-move")
        check("b: the file written on a", base64.b64decode(got.get("data_b64", "")) == b"written on a")
        first = int(cb.exec(["cat", "/root/count"])["stdout"].decode().strip() or 0)
        time.sleep(1.0)
        later = int(cb.exec(["cat", "/root/count"])["stdout"].decode().strip() or 0)
        check("b: the counter went on from where it was (memory moved)", first >= before and later > first,
              before=before, first_on_b=first, a_second_later=later)
        old.move_release(ctx, sid, move_id)
        new.move_settle(ctx, sid, move_id)
        left = sorted(p.name for p in old.shims.dir.iterdir() if p.name.startswith(sid))
        # an owner process's log with something in it stays, as after a destroy, for the agent's leftover sweep; the
        # moved-out record stays for an hour (its port is the new host's: a late cleanup here leaves it alone)
        check("a: holds nothing of it", not old.shims.workdir(sid).exists()
              and all(n in (f"{sid}.shim.log", f"{sid}.moved-out") for n in left), left=left)
        log = new.shims.workdir(sid) / "events.jsonl"
        ok, bad, n = eventlog.verify(str(log))
        kinds = [r["kind"] for r in eventlog.iter_records(str(log))]
        check("b: one hash chain across the move", ok and bad is None, records=n)
        check("b: its log says it was saved for a move and restored",
              any(r["kind"] == "vm.saved" and r["data"].get("reason") == "move" for r in eventlog.iter_records(str(log)))
              and "sandbox.restored" in kinds)
        out(step="timings", held_ms=round((t_back - t0) * 1000, 1), save_ms=offered.get("save_ms"),
            offer_ms=round((t_saved - t0) * 1000, 1), pull_ms=took.get("pull_ms"),
            restore_ms=took.get("restore_ms"), bytes=took.get("bytes"), files=took.get("files"))
    except Exception as e:  # noqa: BLE001
        check("no error", False, error=f"{type(e).__name__}: {e}")
    finally:
        for ag in (new, old):
            try:
                ag.shims.destroy(sid, reason="check over")
            except Exception:  # noqa: BLE001
                pass
        srv.shutdown()
        srv.server_close()
    out(summary="move", ok=not failures, failures=failures)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())

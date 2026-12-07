"""sandredu-shim: the per-sandbox owner process. Started by sandredu-agent with a JSON config file.

Config keys: sandbox_id, workdir, snapshot_dir, engine, engine_options, rules, netns, tap, prefault_argv, guest_mtu,
control_socket, warm (bool, default true), restore (bool: take over a sandbox saved for its host's maintenance, its
snapshot_dir the sandbox's suspended/; decision D20), direct_bind ({"port", "address"}: a warm VM's direct endpoint
socket bound ahead, not listening; docs/direct.md).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import signal
import sys

from sandredu.engines import base, load_engine
from sandredu.shim.core import Shim, cap_from_config
from sandredu.shim.server import ShimServer


def _standby() -> str | None:
    """`--standby`: started by sandredu-vmm ahead of need, with everything imported, so a sandbox's owner process does
    not pay for the interpreter's start and the imports (issue #16). It waits for one JSON line on stdin naming the
    sandbox's config file and log; None when stdin closes first (the vmm stopped). Then the log becomes its stdout
    and stderr, and stdin /dev/null, as for an owner process started with --config."""
    import os

    for mod in ("sandredu.engines.firecracker", "sandredu.engines.cloud_hypervisor"):
        try:
            __import__(mod)                 # load_engine imports the engine's module on first use otherwise
        except ImportError:
            pass
    # before it waits: USR1 or USR2 sent to every owner process ended the waiting ones (ninth review). They write
    # to fd 2, standby.log until the hand-over and the sandbox's log after it
    from sandredu.common.debug import enable_memory_reports, enable_thread_dumps, stderr_sink
    enable_thread_dumps()
    enable_memory_reports(stderr_sink)
    line = sys.stdin.buffer.readline()
    if not line:
        return None
    work = json.loads(line)
    sys.stdout.flush()
    sys.stderr.flush()
    fd = os.open(work["log"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    return work["config"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sandredu-shim")
    how = ap.add_mutually_exclusive_group(required=True)
    how.add_argument("--config")
    how.add_argument("--standby", action="store_true",
                     help="wait for a JSON line {config, log} on stdin (sandredu-vmm's pre-started owner processes)")
    args = ap.parse_args(argv)
    if args.standby:
        args.config = _standby()
        if args.config is None:
            return 0
    from sandredu.common.debug import (
        enable_memory_reports,
        enable_thread_dumps,
        stderr_sink,
    )
    enable_thread_dumps()                   # stderr is the owner process's log, <id>.shim.log
    enable_memory_reports(stderr_sink)
    cfg = json.loads(pathlib.Path(args.config).read_text())
    engine = load_engine(cfg.get("engine", "firecracker"), **cfg.get("engine_options", {}))
    snapshot = base.load_snapshot(pathlib.Path(cfg["snapshot_dir"]))
    shim = Shim(cfg["sandbox_id"], pathlib.Path(cfg["workdir"]), snapshot, engine, rules=cfg.get("rules"),
                netns=cfg.get("netns"), tap=cfg.get("tap"), prefault_argv=cfg.get("prefault_argv"),
                egress_port=cfg.get("egress_port"), idle_pause_s=int(cfg.get("idle_pause_s") or 0),
                guest_mtu=cfg.get("guest_mtu"), pause_warm=bool(cfg.get("pause_warm", True)),
                guest_events=cfg.get("guest_events"), egress_deny=cfg.get("egress_deny"),
                egress_own=cfg.get("egress_own"), egress_host_allow=cfg.get("egress_host_allow"),
                wake_on_traffic=bool(cfg.get("wake_on_traffic")), net_rate_mbit=cap_from_config(cfg),
                # a warm VM's direct endpoint socket, bound ahead at its start (never at a restore)
                direct_bind=None if cfg.get("restore") else cfg.get("direct_bind"))
    server = ShimServer(cfg["control_socket"], shim)

    def _term(signum, frame):  # noqa: ARG001
        try:
            shim.destroy(reason=f"signal {signum}")
        finally:
            server.request_shutdown()

    if cfg.get("restore"):
        # no destroy on SIGTERM until the restore is done: the handler, on this thread, would get the lock the restore
        # holds and delete the saved memory and disk under it (review of 1fdd3a0, finding 2). Killed meanwhile, the
        # files stay for the next try
        try:
            r = shim.restore_saved()
        except Exception as e:  # noqa: BLE001
            # nothing of the sandbox is touched: its saved files stay for another try or an operator (never destroyed
            # here, as a failed start is)
            shim.log.append("engine", "vm.restore_failed", {"error": f"{type(e).__name__}: {e}"[:500]})
            shim.log.close()
            print(f"sandredu-shim: restore failed: {e}", file=sys.stderr)
            return 1
        signal.signal(signal.SIGTERM, _term)
        print(f"sandredu-shim: restored ({r.get('state')})", file=sys.stderr, flush=True)
    else:
        signal.signal(signal.SIGTERM, _term)
        try:
            shim.start(warm=cfg.get("warm", True))
        except Exception as e:  # noqa: BLE001
            shim.log.append("engine", "vm.start_failed", {"error": f"{type(e).__name__}: {e}"})
            shim.destroy(reason="start failed")
            print(f"sandredu-shim: start failed: {e}", file=sys.stderr)
            return 1
    # tell the agent we are ready: the control socket answers `status` with state warm/running
    server.serve_forever(poll_interval=0.5)
    if shim.state == "saved":
        # saved for the host's maintenance: no socket left for the agent to take for a dead owner process (D20)
        try:
            os.unlink(cfg["control_socket"])
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""sandredu-vmm: parent of the owner processes on a host (runs in its own long-lived container)."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading

from sandredu.vmm.server import Registry, VMMServer


def prepare_cgroups(parent: str = "sandredu", root: str = "/sys/fs/cgroup") -> str:
    """Delegate cgroup v2 controllers so each VM can get its own cpu.max and memory.max.

    cgroup v2's "no internal processes" rule: controllers can only be enabled in a cgroup's subtree_control when
    that cgroup holds no processes. So move this service's processes into a leaf (`vmm`), then enable cpu/memory/pids
    in our own cgroup and in `<parent>`, where VMs get `<parent>/<vm id>`. Our own cgroup is the container's in Kolla
    (a cgroup namespace makes it "/") and the unit's under systemd with Delegate=yes (sandredu/common/cgroups.py).
    """
    import pathlib

    from sandredu.common import cgroups

    r = pathlib.Path(root) / cgroups.base().lstrip("/")
    try:
        leaf = r / cgroups.LEAF
        leaf.mkdir(exist_ok=True)
        for pid in (r / "cgroup.procs").read_text().split():
            try:
                (leaf / "cgroup.procs").write_text(pid)
            except OSError:
                pass                      # kernel threads or processes that exited
        wanted = [c for c in ("cpu", "memory", "pids") if c in (r / "cgroup.controllers").read_text().split()]
        (r / "cgroup.subtree_control").write_text(" ".join("+" + c for c in wanted))
        p = r / parent
        p.mkdir(exist_ok=True)
        (p / "cgroup.subtree_control").write_text(" ".join("+" + c for c in wanted))
        return f"delegated {wanted} to {p}"
    except OSError as e:
        # it used to say "VMs run without per-VM limits", but an engine with its limits on fails each VM start then
        # (the vmm reads no configuration, so it cannot tell which engines have them on; the agent's checks can)
        return (f"cgroup delegation not possible here ({e}): VMs of engines with cgroup limits on cannot start; turn "
                "those limits off, or give sandredu-vmm cgroup v2 with the cpu and memory controllers")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sandredu-vmm")
    ap.add_argument("--socket", default=os.environ.get("SANDREDU_VMM_SOCKET", "/var/lib/sandredu/vmm.sock"))
    ap.add_argument("--log-dir", default="/var/lib/sandredu/sandboxes")
    ap.add_argument("--config-file", action="append", default=[], help="accepted for symmetry; unused")
    ap.add_argument("--standby", type=int, default=int(os.environ.get("SANDREDU_VMM_STANDBY", "0")),
                    help="owner processes kept started ahead of need until the agent says how many ([agent] "
                         "vmm_standby, sent at every report); 0 until then")
    a = ap.parse_args(argv)
    os.makedirs(a.log_dir, exist_ok=True)
    from sandredu.common.debug import (
        enable_memory_reports,
        enable_thread_dumps,
        stderr_sink,
    )
    enable_thread_dumps()
    enable_memory_reports(stderr_sink)
    print(f"sandredu-vmm: {prepare_cgroups()}", flush=True)
    srv = VMMServer(a.socket, Registry(a.log_dir, standby=a.standby))
    print(f"sandredu-vmm: {a.standby} owner processes in standby until the agent sets it", flush=True)
    # SIGTERM stops accepting requests; owner processes are in their own sessions and are NOT signalled here, so a
    # stop of this container with --time lets Kolla decide (podman stop kills the cgroup, like nova_libvirt).
    # shutdown() waits for serve_forever() to return, and the handler runs on the thread that runs serve_forever(),
    # so calling it here directly would deadlock (measured: systemd waited 90 s, then SIGKILL). Ask from a thread.
    signal.signal(signal.SIGTERM, lambda *a: threading.Thread(target=srv.shutdown, daemon=True).start())
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    srv.serve_forever(poll_interval=0.5)
    return 0


if __name__ == "__main__":
    sys.exit(main())

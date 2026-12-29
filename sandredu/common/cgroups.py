"""Where sandredu's per-VM cgroups live (cgroup v2).

`sandredu-vmm` owns a cgroup and puts every VM in a child of it: `<base>/sandredu/<vm id>`. `<base>` is the vmm's own
cgroup as /proc/self/cgroup reports it, so the same code works
- in a Kolla container, which has its own cgroup namespace: the vmm sees itself at "/", base is the container's
  cgroup and the VMs land in `/sys/fs/cgroup/sandredu/<id>` inside that namespace (measured in the VM, RUNLOG 01:44);
- under systemd on a plain host (`Delegate=yes` in sandredu-vmm.service): base is
  `/system.slice/sandredu-vmm.service`, and nothing outside the unit's own subtree is touched.
cgroup v2's "no internal processes" rule means the vmm itself moves into a leaf `vmm` before it enables controllers
for its children, so owner processes and engines (its descendants) see their cgroup as `<base>/vmm`.

Or in a cgroup of their own at the top of the host's tree (`sandredu-vmm --vms-cgroup`, the Kolla role's default), beside
the one of Nova's VMs: only there does a weight set all of the host's sandboxes against everything else on it ([agent]
sandboxes_cpu_weight, docs/placement.md, "Nova's VMs first"). The vmm tells its owner processes by VMS_ENV.
"""

from __future__ import annotations

import math
import os
import pathlib
from typing import Optional

ROOT = pathlib.Path("/sys/fs/cgroup")
LEAF = "vmm"
PARENT = "sandredu"
VMS_ENV = "SANDREDU_VMS_CGROUP"     # the VMs' cgroup at the top of the host's tree, when sandredu-vmm made one
PERIOD_US = 100000                  # cpu.max's period, as the engines write each VM's (firecracker.py `--cgroup`)


def own_cgroup(proc_cgroup: Optional[str] = None) -> str:
    """This process's cgroup v2 path ("/" in a fresh cgroup namespace)."""
    text = proc_cgroup if proc_cgroup is not None else pathlib.Path("/proc/self/cgroup").read_text()
    for line in text.splitlines():
        if line.startswith("0::"):
            return line[3:].strip() or "/"
    return "/"


def base(proc_cgroup: Optional[str] = None) -> str:
    """The vmm's cgroup: our own, minus the `vmm` leaf the vmm moves itself into."""
    own = own_cgroup(proc_cgroup).rstrip("/")
    if own.endswith("/" + LEAF) or own == "/" + LEAF:
        own = own[: -len(LEAF) - 1]
    return own or "/"


def vm_parent(proc_cgroup: Optional[str] = None) -> str:
    """The VMs' parent cgroup relative to /sys/fs/cgroup (what the jailer's --parent-cgroup expects)."""
    return os.environ.get(VMS_ENV) or (base(proc_cgroup).strip("/") + "/" + PARENT).lstrip("/")


def cpu_max_for(cpus: float) -> str:
    """cpu.max for `cpus` CPUs in all: "max 100000" (no cap) for 0, else that many CPUs' time a 100 ms period, never
    less than one CPU's."""
    if not isinstance(cpus, (int, float)) or isinstance(cpus, bool) or not math.isfinite(cpus) or cpus < 0:
        raise ValueError(f"cpus must be a number of 0 or more, not {cpus!r}")
    if cpus == 0:
        return f"max {PERIOD_US}"
    return f"{max(PERIOD_US, int(cpus * PERIOD_US))} {PERIOD_US}"


def set_vms_cpu_max(cpus: float, root: Optional[pathlib.Path] = None,
                    proc_cgroup: Optional[str] = None) -> Optional[str]:
    """Cap every VM of the host together at `cpus` CPUs (0: no cap; [agent] sandboxes_cpu_share, decision D24): the
    cpu.max of their parent cgroup, `<root>/<base>/sandredu`, which sandredu-vmm made at its start with the cpu
    controller on (cmd/vmm.py prepare_cgroups). Written only when it differs from what is there; returns what is in
    effect after, as the file reads. None when that cgroup has no cpu.max and no cap is asked (a host without
    delegation, as before); asked for a cap there, RuntimeError."""
    want = cpu_max_for(cpus)
    path = (root or ROOT) / vm_parent(proc_cgroup) / "cpu.max"
    try:
        have = path.read_text().strip()
    except FileNotFoundError:
        if want.startswith("max "):
            return None
        raise RuntimeError(f"{path} does not exist: the VMs' cgroup has no cpu controller here (sandredu-vmm's "
                           "start says why), so their CPU cap cannot be set") from None
    if have != want:
        path.write_text(want)
        have = path.read_text().strip()
    return have


VMS_WEIGHT = 10              # of a new one until the agent's first report says it: the default of [agent] sandboxes_cpu_weight


def set_vms_cpu_weight(weight: int, root: Optional[pathlib.Path] = None) -> Optional[int]:
    """The cpu.weight of the VMs' cgroup at the top of the host's tree ([agent] sandboxes_cpu_weight): what all sandboxes
    together get of a CPU that others want too, against the 100 each of Nova's VMs, the containers and the host's
    services; 0: only what none of those wants (cpu.idle). Written only when it differs; returns what is in effect. None,
    and nothing written, where the VMs are in the vmm's own cgroup: a weight there would only set them against the vmm."""
    if not isinstance(weight, int) or isinstance(weight, bool) or not 0 <= weight <= 10000:
        raise ValueError(f"weight must be a whole number from 0 to 10000, not {weight!r}")
    if not os.environ.get(VMS_ENV):
        return None
    d = (root or ROOT) / vm_parent()
    idle, path = d / "cpu.idle", d / "cpu.weight"

    def is_idle() -> bool:                      # (no such file in a kernel from before 5.15)
        return idle.exists() and int(idle.read_text()) == 1

    def have() -> int:                          # reads 0 of an idle one
        return int(path.read_text())
    if have() != weight:
        if is_idle() != (weight == 0):
            idle.write_text("1" if weight == 0 else "0")
        if weight:                              # only then: the kernel refuses a weight to an idle cgroup
            path.write_text(str(weight))
    return have()


def vms_cpu(root: Optional[pathlib.Path] = None, proc_cgroup: Optional[str] = None) -> Optional[dict[str, int]]:
    """What the VMs' parent cgroup has counted: usage_usec, and waiting_usec, the time its threads waited for a CPU
    instead of running (cpu.pressure's "some": of the CPUs in use, the part where one of them waited; missing where the
    kernel does not count it, psi=0). None on a host without delegation."""
    parent = (root or ROOT) / vm_parent(proc_cgroup)
    out = {}
    try:
        for line in (parent / "cpu.stat").read_text().splitlines():
            if line.startswith("usage_usec "):
                out["usage_usec"] = int(line.split()[1])
        some = (parent / "cpu.pressure").read_text().split("total=")
        out["waiting_usec"] = int(some[1].split()[0])
    except (OSError, IndexError, ValueError):
        pass
    return out if "usage_usec" in out else None


def v2_problem(root: Optional[pathlib.Path] = None) -> Optional[str]:
    """Why per-VM cgroup limits cannot work on this host, or None. They need the unified hierarchy (cgroup v2) with
    the cpu and memory controllers: on cgroup v1 the engines' writes to cpu.max and memory.max fail at every VM start,
    and Firecracker's jailer runs with --cgroup-version 2."""
    root = root or ROOT
    try:
        have = (root / "cgroup.controllers").read_text().split()
    except OSError:
        return (f"there is no cgroup v2 hierarchy at {root} (cgroup v1 or a hybrid layout): boot the host with "
                "systemd.unified_cgroup_hierarchy=1, or turn the engine's cgroup limits off")
    missing = [c for c in ("cpu", "memory") if c not in have]
    if missing:
        return f"the cgroup v2 controller(s) {', '.join(missing)} are not available at {root}"
    return None

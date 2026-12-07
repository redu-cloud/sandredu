"""Engine plugins: the built-in ones by their module, others by name from the `sandredu.engines` stevedore namespace
(setup.cfg lists the built-in ones there too)."""

from __future__ import annotations

import importlib
from typing import Any

_BUILTIN = {
    "firecracker": "sandredu.engines.firecracker:FirecrackerEngine",
    "cloud-hypervisor": "sandredu.engines.cloud_hypervisor:CloudHypervisorEngine",
    "qemu": "sandredu.engines.qemu:QemuEngine",
    "kernelless": "sandredu.engines.kernelless:KernellessEngine",
}


def load_engine(name: str, **kwargs: Any):
    """Every owner process loads its engine before it binds its control socket, so this is on the path of every cold
    create and warm fill. A stevedore lookup cost 12.1 ms per process on the bare host against 0.2 ms for the class
    (measured on 2026-11-07, see RUNLOG); in the Kolla image it reads and parses a 219 KB entry point cache of 182
    distributions. So built-in engines are imported directly, and only other names go through stevedore."""
    if name in _BUILTIN:
        mod, cls = _BUILTIN[name].split(":")
        return getattr(importlib.import_module(mod), cls)(**kwargs)
    from stevedore import driver

    mgr = driver.DriverManager("sandredu.engines", name, invoke_on_load=True, invoke_kwds=kwargs)
    return mgr.driver


def can_snapshot(name: str) -> bool:
    """Whether engines of this name can take a snapshot of a running VM and start sandboxes from it (decision D14:
    snapshots and fork): the class's `snapshots`. Other names: what their capabilities say (fork), or True when they
    cannot be loaded here (the host decides)."""
    if name in _BUILTIN:
        mod, cls = _BUILTIN[name].split(":")
        return bool(getattr(getattr(importlib.import_module(mod), cls), "snapshots", False))
    caps = capabilities_of(name)
    return caps is None or bool(caps.fork)


def can_suspend(name: str) -> bool:
    """Whether engines of this name can suspend a sandbox to disk (decision D14, item 4): the class's `suspends`, which
    only an engine that implements stop() sets. Other names: their plugin class's, or True when it cannot be loaded
    here (the host decides: the owner process checks its engine's `suspends` before it suspends anything)."""
    if name in _BUILTIN:
        mod, cls = _BUILTIN[name].split(":")
        return bool(getattr(getattr(importlib.import_module(mod), cls), "suspends", False))
    try:
        from stevedore import driver

        return bool(getattr(driver.DriverManager("sandredu.engines", name, invoke_on_load=False).driver,
                            "suspends", False))
    except Exception:  # noqa: BLE001 - not installed here
        return True


def can_limit_net(name: str) -> bool:
    """Whether engines of this name can cap a sandbox's bandwidth (docs/net-rate.md): the class's `net_rate_limits`.
    Other names: their plugin class's, or True when it cannot be loaded here (the host decides: its owner process
    refuses a cap its engine cannot apply)."""
    if name in _BUILTIN:
        mod, cls = _BUILTIN[name].split(":")
        return bool(getattr(getattr(importlib.import_module(mod), cls), "net_rate_limits", False))
    try:
        from stevedore import driver

        return bool(getattr(driver.DriverManager("sandredu.engines", name, invoke_on_load=False).driver,
                            "net_rate_limits", False))
    except Exception:  # noqa: BLE001 - not installed here
        return True


def can_resize(name: str) -> bool:
    """Whether engines of this name can resize a running VM at all (elastic sandboxes, docs/elastic.md): the class's
    `resizable`. A host's engine may still not, as configured (Firecracker without the jailer's cgroup, which holds the
    vCPU cap): its capabilities() say so, and its sandboxes are then built without the range. Other names: what
    their capabilities say, or True when they cannot be loaded here (the host decides)."""
    if name in _BUILTIN:
        mod, cls = _BUILTIN[name].split(":")
        return bool(getattr(getattr(importlib.import_module(mod), cls), "resizable", False))
    caps = capabilities_of(name)
    return caps is None or bool(caps.resize)


_CAPS: dict[str, Any] = {}


def capabilities_of(name: str):
    """The engine's declared capabilities, or None when it cannot be loaded here (the API checks template sizes
    against max_vcpus and max_memory_mb; engines are instantiated with their defaults, which touches nothing)."""
    if name not in _CAPS:
        try:
            _CAPS[name] = load_engine(name).capabilities()
        except Exception:  # noqa: BLE001 - not installed here, or not implemented (kernelless)
            _CAPS[name] = None
    return _CAPS[name]

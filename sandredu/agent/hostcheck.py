"""What this host must have before sandredu-agent serves: x86_64, what each enabled engine needs (its binaries, KVM or
vhost-vsock, cgroup v2 when its limits are on) and, with networked sandboxes, Python 3.12 or newer (os.setns), an
OVN chassis and a sandbox network with IPv4. The agent logs every problem and refuses to start (sandredu/cmd/agent.py) instead of starting VMs that fail
one by one, or start without a working network.

The Kolla role's precheck refuses the same at deploy time (kolla/ansible/roles/sandredu/tasks/precheck.yml); these
checks also cover manual installs and later changes to a host.
"""

from __future__ import annotations

import platform
from typing import Any, Optional

ARCHES = ("x86_64", "amd64")


def problems(engines: dict[str, Any], network: Optional[Any], machine: Optional[str] = None) -> list[str]:
    """Every problem found, each once, as sentences an operator can act on; empty when the host is ready."""
    found: list[str] = []
    arch = machine or platform.machine()
    if arch not in ARCHES:
        found.append(f"this host is {arch}, and sandredu runs on x86_64 only: the engines' binaries, the guest kernel "
                     "and the guest agent are built for x86_64")
    for name, eng in sorted(engines.items()):
        try:
            found += [f"engine {name}: {p}" for p in eng.host_problems()]
        except Exception as e:  # noqa: BLE001 - a check that breaks is itself something to fix before serving
            found.append(f"engine {name}: its host check failed: {e}")
    if network is not None:
        found += network.host_problems()
    found += config_problems()
    return list(dict.fromkeys(found))


def config_problems() -> list[str]:
    """Settings that would not do what they say: [agent] egress_deny_cidrs must be IPv4 networks written with their host
    bits zero (a typo would leave a range open), and needs the egress proxy that applies it; [agent]
    egress_host_allow must be IPv4 ADDRESS:PORT pairs the proxy can let through (not loopback, link-local, multicast,
    unspecified, nor its own port), and needs the proxy too."""
    import ipaddress

    from sandredu.conf import CONF

    found: list[str] = []
    deny = list(CONF.agent.egress_deny_cidrs or [])
    for c in deny:
        try:
            n = ipaddress.ip_network(c.strip())
        except ValueError as e:
            found.append(f"[agent] egress_deny_cidrs: {c!r} is not a network with its host bits zero ({e})")
            continue
        if n.version != 4:
            found.append(f"[agent] egress_deny_cidrs: {c!r} is not IPv4 (sandboxes have IPv4 only)")
    if deny and not CONF.agent.egress_proxy:
        found.append("[agent] egress_deny_cidrs is set and [agent] egress_proxy is off: no proxy would apply it")
    # the host's own address and port pairs a sandbox may reach all the same: an entry that is not one would allow
    # nothing, and the proxy never lets these through whatever the list says
    allow = [e.strip() for e in CONF.agent.egress_host_allow or [] if e.strip()]
    from sandredu.shim import egress as _egress

    for e in allow:
        pairs = _egress.host_allow_pairs([e])
        if not pairs:
            found.append(f"[agent] egress_host_allow: {e!r} is not an IPv4 ADDRESS:PORT (port 1 to 65535)")
            continue
        (addr, port), = pairs
        a = ipaddress.ip_address(addr)
        if a.is_loopback or a.is_link_local or a.is_multicast or a.is_unspecified or addr == "255.255.255.255":
            found.append(f"[agent] egress_host_allow: {e!r} is loopback, link-local, multicast or unspecified: the "
                         "egress proxy never lets a sandbox reach it")
        elif port == CONF.agent.egress_port:
            found.append(f"[agent] egress_host_allow: {e!r} is the egress proxy's own port: never let through")
    if allow and not CONF.agent.egress_proxy:
        found.append("[agent] egress_host_allow is set and [agent] egress_proxy is off: no proxy would apply it")
    if CONF.agent.egress_proxy:
        # the proxy refuses the host's own addresses, which it reads there (release review of 2026-11-21); the owner
        # processes run in this image in the host's namespace too
        from sandredu.shim import egress

        if not egress.host_local_networks():
            found.append(f"the egress proxy cannot read this host's own addresses from {egress.HOST_FIB}: it would "
                         "let sandboxes connect to them")
    return found


def refuse(engines: dict[str, Any], network: Optional[Any], log: Any) -> bool:
    """Log every problem as CRITICAL and say whether there was any: the agent then serves nothing (it has reported
    nothing to Placement and started nothing yet) and exits."""
    found = problems(engines, network)
    for p in found:
        log.critical("this host cannot run sandredu-agent as configured: %s", p)
    if found:
        log.critical("sandredu-agent refuses to start (%d problem(s) above; docs/install/manual.md, Requirements)",
                     len(found))
    return bool(found)

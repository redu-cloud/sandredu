"""sandredu-status upgrade check: what an operator should know before and after an upgrade, the way
`nova-status upgrade check` reports it (oslo.upgradecheck).

Exit codes: 0 all checks passed, 1 at least one warning, 2 at least one failure.
"""

from __future__ import annotations

import pathlib
import sys

from oslo_upgradecheck import common_checks, upgradecheck

from sandredu.conf import CONF

MIGRATIONS = pathlib.Path(__file__).resolve().parent.parent / "db" / "migration"


def _result(code, details=None):
    return upgradecheck.Result(code, details)


class Checks(upgradecheck.UpgradeCommands):
    def _check_schema(self):
        from alembic.config import Config
        from alembic.migration import MigrationContext
        from alembic.script import ScriptDirectory

        from sandredu.db import api as db

        cfg = Config()
        cfg.set_main_option("script_location", str(MIGRATIONS))
        head = ScriptDirectory.from_config(cfg).get_current_head()
        try:
            with db.get_engine().connect() as conn:
                current = MigrationContext.configure(conn).get_current_revision()
        except Exception as e:  # noqa: BLE001
            return _result(upgradecheck.Code.FAILURE, f"cannot read the database: {e}")
        if current != head:
            return _result(upgradecheck.Code.FAILURE,
                           f"schema at {current or 'nothing'}, code expects {head}: run sandredu-manage db sync")
        return _result(upgradecheck.Code.SUCCESS, f"schema at {head}")

    def _check_data_path(self):
        if CONF.api.data_path == "direct" and not CONF.data_path.secret:
            return _result(upgradecheck.Code.FAILURE,
                           "[api] data_path = direct needs [data_path] secret (the same on API hosts and agents)")
        if CONF.api.data_path == "direct" and not (CONF.data_path.ca_file or CONF.data_path.cert_file):
            return _result(upgradecheck.Code.WARNING,
                           "the data path is signed but not encrypted: set [data_path] cert_file/key_file on agents "
                           "and ca_file on API hosts on networks you do not fully trust")
        return _result(upgradecheck.Code.SUCCESS)

    def _check_agent_key(self):
        """An agent should hold only its own data path key (issue #11)."""
        if not CONF.agent.data_path_port:
            return _result(upgradecheck.Code.SUCCESS, "no agent data path on this host")
        if CONF.data_path.host_key:
            return _result(upgradecheck.Code.SUCCESS, "the agent uses its own key")
        if CONF.data_path.secret:
            return _result(upgradecheck.Code.WARNING,
                           "this agent holds the shared [data_path] secret: a compromised host could then sign "
                           "requests every agent accepts. Set [data_path] host_key to the output of "
                           f"'sandredu-manage data-path host-key {CONF.host}' (run where the secret is configured) "
                           "and remove the secret from this host")
        return _result(upgradecheck.Code.FAILURE, "[agent] data_path_port is set but no data path key is configured")

    def _check_vmm_socket(self):
        """On a host whose agent hands sandboxes to sandredu-vmm: is the vmm's socket where the agent looks?"""
        import os

        if not (CONF.agent.shim_mode == "process" and CONF.agent.shim_launcher == "vmm"):
            return _result(upgradecheck.Code.SUCCESS, "owner processes are not started through sandredu-vmm")
        if not os.path.exists(CONF.agent.vmm_socket):
            return _result(upgradecheck.Code.WARNING,
                           f"[agent] vmm_socket {CONF.agent.vmm_socket} does not exist here: run this on a sandbox "
                           "host with sandredu-vmm running, and give sandredu-vmm the same --socket")
        return _result(upgradecheck.Code.SUCCESS, f"sandredu-vmm socket at {CONF.agent.vmm_socket}")

    def _check_isolation(self):
        problems = []
        if not CONF.neutron.security_groups and CONF.agent.network_enabled:
            problems.append("[neutron] security_groups is empty: sandboxes on the shared sandbox network can reach "
                            "each other through the service project's default group")
        if CONF.agent.shim_mode == "process" and CONF.agent.shim_launcher != "vmm":
            problems.append("[agent] shim_launcher = local: owner processes die with the agent and VMs get no "
                            "cgroup limits")
        if CONF.api.auth_strategy != "keystone":
            problems.append("[api] auth_strategy is not keystone: identity headers from clients are trusted")
        if problems:
            return _result(upgradecheck.Code.WARNING, "; ".join(problems))
        return _result(upgradecheck.Code.SUCCESS)

    def _check_sandbox_network(self):
        """The API and the conductor give [neutron] sandbox_network_id to every sandbox created without a network_id
        and to the warm VMs: unset on a controller, those sandboxes got no network at all (an install by the manual
        guide on the course cloud, 2026-11-14: only lo in the guest, every pool port DOWN)."""
        if CONF.neutron.sandbox_network_id:
            return _result(upgradecheck.Code.SUCCESS, f"sandbox network {CONF.neutron.sandbox_network_id}")
        return _result(upgradecheck.Code.WARNING,
                       "[neutron] sandbox_network_id is not set here: on a controller, sandboxes created without a "
                       "network_id and the warm VMs get no network; set the same value on the controllers and on "
                       "every sandbox host")

    def _check_hosts(self):
        from sandredu.common import context
        from sandredu.db import api as db
        from sandredu.scheduler.scheduler import host_is_up

        try:
            hosts = db.host_list(context.get_admin_context())
        except Exception as e:  # noqa: BLE001
            return _result(upgradecheck.Code.FAILURE, f"cannot read hosts: {e}")
        if not hosts:
            return _result(upgradecheck.Code.WARNING, "no sandbox host has registered yet")
        down = [h["name"] for h in hosts if not host_is_up(h)]
        if down:
            return _result(upgradecheck.Code.WARNING,
                           f"{len(down)} of {len(hosts)} hosts have not reported within "
                           f"[conductor] host_down_after_s: {', '.join(sorted(down))}")
        # a host whose agent reports but made no Placement provider gets no sandboxes (the course cloud, 2026-11-14:
        # dedicated mode on a 2.9 GB host left 0 MiB after the default reserved_host_memory_mb)
        unplaced = [h["name"] for h in hosts if not h.get("sandredu_rp_uuid") and not h.get("disabled")]
        if unplaced:
            return _result(upgradecheck.Code.WARNING,
                           f"{len(unplaced)} of {len(hosts)} hosts have no Placement provider and get no sandboxes: "
                           f"{', '.join(sorted(unplaced))} (their agent's log says why, for example a partition or "
                           "dedicated capacity_mode with nothing left after [placement] reserved_host_*)")
        return _result(upgradecheck.Code.SUCCESS, f"{len(hosts)} hosts reporting")

    def _check_capacity_modes(self):
        """Hosts in different [placement] capacity_mode values work once every agent and the conductor run 0.1.0 or
        later (issue #21): an older agent reports no mode and counts as this configuration's."""
        from sandredu.common import context
        from sandredu.db import api as db
        from sandredu.placement import client as pclient

        try:
            hosts = db.host_list(context.get_admin_context())
        except Exception as e:  # noqa: BLE001
            return _result(upgradecheck.Code.FAILURE, f"cannot read hosts: {e}")
        if not hosts:
            return _result(upgradecheck.Code.SUCCESS, "no sandbox host has registered yet")
        def reported(h):
            cap = h.get("capacity")
            mode = cap.get("mode") if isinstance(cap, dict) else None
            return mode if mode in pclient.MODES else None
        silent = sorted(h["name"] for h in hosts if reported(h) is None)
        modes = sorted({pclient.host_mode(h) for h in hosts})
        mine = CONF.placement.capacity_mode
        if silent and len(modes) > 1:
            return _result(upgradecheck.Code.WARNING,
                           f"hosts use {', '.join(modes)}, and {len(silent)} report no capacity mode (agents from "
                           f"before 0.1.0), so they count as this configuration's {mine}: {', '.join(silent)}. "
                           "Upgrade those agents before mixing modes")
        if silent:
            return _result(upgradecheck.Code.SUCCESS,
                           f"{len(silent)} hosts report no capacity mode (agents from before 0.1.0) and count as "
                           f"{mine}, the mode of every host")
        return _result(upgradecheck.Code.SUCCESS, f"capacity modes in use: {', '.join(modes)}")

    _upgrade_checks = (
        ("Database schema", _check_schema),
        ("Data path", _check_data_path),
        ("Agent data path key", _check_agent_key),
        ("sandredu-vmm socket", _check_vmm_socket),
        ("Isolation and confinement settings", _check_isolation),
        ("Sandbox network", _check_sandbox_network),
        ("Sandbox hosts", _check_hosts),
        ("Capacity modes", _check_capacity_modes),
        ("Policy File JSON to YAML Migration", (common_checks.check_policy_json, {"conf": CONF})),
    )


def main(argv=None) -> int:
    from oslo_policy import opts as policy_opts

    policy_opts.set_defaults(CONF)      # the policy file check reads [oslo_policy]
    return upgradecheck.main(CONF, project="sandredu", upgrade_command=Checks(),
                             argv=sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    sys.exit(main())

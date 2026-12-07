"""`openstack sandbox snapshot ...` and `openstack sandbox fork` (decision D14)."""

from __future__ import annotations

import json

from osc_lib.command import command
from osc_lib import utils

SNAPSHOT_COLUMNS = ("id", "name", "status", "sandbox_id", "template_id", "engine", "vcpus", "memory_mb", "disk_gb",
                    "size_bytes", "created_at", "fault")
SNAPSHOT_LIST = ("id", "name", "status", "sandbox_id", "vcpus", "memory_mb", "size_bytes", "created_at")


class CreateSnapshot(command.ShowOne):
    """Take a snapshot of a running or paused sandbox (its memory and disks, kept on its host)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--name", help="A name for the snapshot")
        return p

    def take_action(self, a):
        s = self.app.client_manager.sandbox.snapshot_create(a.sandbox, name=a.name)
        return SNAPSHOT_COLUMNS, utils.get_dict_properties(s, SNAPSHOT_COLUMNS)


class ListSnapshot(command.Lister):
    """List the project's snapshots."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("--all-projects", action="store_true", help="Every project's (admin)")
        return p

    def take_action(self, a):
        rows = self.app.client_manager.sandbox.snapshot_list(all_projects=a.all_projects)
        return SNAPSHOT_LIST, (utils.get_dict_properties(r, SNAPSHOT_LIST) for r in rows)


class ShowSnapshot(command.ShowOne):
    """Show a snapshot."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("snapshot", metavar="<snapshot>", help="Snapshot ID")
        return p

    def take_action(self, a):
        s = self.app.client_manager.sandbox.snapshot_get(a.snapshot)
        return SNAPSHOT_COLUMNS, utils.get_dict_properties(s, SNAPSHOT_COLUMNS)


class DeleteSnapshot(command.Command):
    """Delete snapshots (sandboxes made from them go on)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("snapshots", nargs="+", metavar="<snapshot>", help="Snapshot ID (several may be given)")
        return p

    def take_action(self, a):
        for s in a.snapshots:
            self.app.client_manager.sandbox.snapshot_delete(s)


class ForkSandbox(command.ShowOne):
    """A new sandbox from a running or paused one as it is now (its memory and disks), on the same host."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--name", help="The new sandbox's name")
        p.add_argument("--timeout", type=int, metavar="<seconds>", help="The new sandbox's lifetime")
        return p

    def take_action(self, a):
        r = self.app.client_manager.sandbox.sandbox_fork(a.sandbox, name=a.name, timeout_s=a.timeout)
        sb = r.get("sandbox") or {}
        return ("id", "name", "status", "parent", "result"), (sb.get("id"), sb.get("name"), sb.get("status"),
                                                               (r.get("result") or {}).get("parent"),
                                                               json.dumps(r.get("result")))

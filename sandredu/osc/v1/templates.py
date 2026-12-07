"""`openstack sandbox template ...` and `openstack sandbox host ...` commands."""

from __future__ import annotations

import json
import shlex

from osc_lib.command import command
from osc_lib import utils

TEMPLATE_COLUMNS = ("id", "name", "status", "engine", "visibility", "vcpus", "memory_mb", "disk_gb",
                    "rootfs_image_id", "kernel_image_id", "boot_args", "warmup", "project_id", "created_at")
TEMPLATE_LIST = ("id", "name", "status", "engine", "visibility", "vcpus", "memory_mb")
HOST_LIST = ("name", "disabled", "engines", "sandboxes", "saved_sandboxes", "warm", "warm_building", "last_seen")


def _row(d, cols):
    return cols, [json.dumps(d.get(c)) if isinstance(d.get(c), (dict, list)) else d.get(c) for c in cols]


class CreateTemplate(command.ShowOne):
    """Register a template: a root filesystem and a kernel in Glance, a size, and warm-up commands."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("name", metavar="<name>", help="Template name")
        p.add_argument("--rootfs", required=True, metavar="<image>", help="Glance image ID of the root filesystem")
        p.add_argument("--kernel", required=True, metavar="<image>", help="Glance image ID of the guest kernel")
        p.add_argument("--engine", default="firecracker", help="Engine (firecracker, cloud-hypervisor)")
        p.add_argument("--vcpus", type=int, default=1, metavar="<count>", help="vCPUs of its sandboxes")
        p.add_argument("--memory", type=int, default=512, metavar="<MiB>", dest="memory_mb",
                       help="Memory of its sandboxes in MiB")
        p.add_argument("--disk", type=int, metavar="<GiB>", dest="disk_gb",
                       help="Scratch disk of its sandboxes in GiB (default: [seam] default_disk_gb)")
        p.add_argument("--boot-args", metavar="<args>", help="Guest kernel command line")
        p.add_argument("--warmup", action="append", metavar="<command>",
                       help="Command run once before the snapshot and before each warm claim (repeat)")
        p.add_argument("--public", action="store_true", help="Visible to every project (admin)")
        p.add_argument("--warm", type=int, metavar="<count>", help="Warm VMs per host (default seam)")
        return p

    def take_action(self, a):
        t = self.app.client_manager.sandbox.template_create(
            name=a.name, engine=a.engine, rootfs_image_id=a.rootfs, kernel_image_id=a.kernel, vcpus=a.vcpus,
            memory_mb=a.memory_mb, disk_gb=a.disk_gb, boot_args=a.boot_args,
            warmup=[shlex.split(w) for w in a.warmup] if a.warmup else None,
            visibility="public" if a.public else None, extra={"warm": a.warm} if a.warm is not None else None)
        return _row(t, TEMPLATE_COLUMNS)


class ListTemplate(command.Lister):
    """List templates."""

    def take_action(self, a):
        rows = self.app.client_manager.sandbox.template_list()
        return TEMPLATE_LIST, (utils.get_dict_properties(r, TEMPLATE_LIST) for r in rows)


class ShowTemplate(command.ShowOne):
    """Show a template."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("template", metavar="<template>", help="Template name or ID")
        return p

    def take_action(self, a):
        return _row(self.app.client_manager.sandbox.template_get(a.template), TEMPLATE_COLUMNS)


class DeleteTemplate(command.Command):
    """Delete a template (its warm VMs and local files go with the next warm plan and cleanup)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("templates", nargs="+", metavar="<template>", help="Template name or ID (several may be given)")
        return p

    def take_action(self, a):
        for t in a.templates:
            self.app.client_manager.sandbox.template_delete(t)


class ListHost(command.Lister):
    """List sandbox hosts (admin)."""

    def take_action(self, a):
        rows = self.app.client_manager.sandbox.host_list()
        return HOST_LIST, ((r.get("name"), r.get("disabled"), ",".join(r.get("engines") or []), r.get("sandboxes"),
                            r.get("saved_sandboxes"), json.dumps(r.get("warm")), json.dumps(r.get("warm_building")),
                            r.get("last_seen"))
                           for r in rows)


class SetHost(command.ShowOne):
    """Enable or disable a host (a disabled host gets no new sandboxes and loses its warm VMs)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("host", metavar="<host>", help="Host name")
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--disable", action="store_true", help="No new sandboxes or warm VMs (warm claims see it within 5 s); running ones stay")
        g.add_argument("--enable", action="store_true", help="Take sandboxes again")
        return p

    def take_action(self, a):
        h = self.app.client_manager.sandbox.host_set(a.host, disabled=a.disable)
        return _row(h, ("name", "disabled", "last_seen"))


class SaveHost(command.ShowOne):
    """Save every sandbox on a disabled host to its disk before the host's maintenance (a sandredu_vmm image change,
    a planned reboot): each pauses, keeps its id, address, secrets and event log, and is restored after (decision D20).
    Exits non-zero when any sandbox could not be saved; those end with the maintenance."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("host", metavar="<host>", help="Host name (disabled first: sandbox host set --disable)")
        p.add_argument("--wait", type=int, metavar="<seconds>", dest="wait_s",
                       help="How long commands and file calls already running may take to end (0 to 600, default 30)")
        return p

    def take_action(self, a):
        r = self.app.client_manager.sandbox.host_save(a.host, wait_s=a.wait_s)
        cols = ("host", "saved", "not_saved", "warm", "took_s")
        vals = (r.get("host"), len(r.get("saved") or []), json.dumps(r.get("not_saved") or []), r.get("warm"),
                r.get("took_s"))
        if r.get("not_saved"):
            self.app.stdout.write(utils.format_dict({"not saved": r["not_saved"]}) + "\n")
            self.app.stdout.flush()
            raise SystemExit(2)
        return cols, vals


class RestoreHost(command.ShowOne):
    """Restore the sandboxes saved on a host after its maintenance (its agent also does it by itself once the host's
    sandredu_vmm was recreated or the host rebooted). Exits non-zero while any failed or still waits."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("host", metavar="<host>", help="Host name")
        p.add_argument("--force", action="store_true",
                       help="Restore under the same sandredu_vmm too (the maintenance did not happen)")
        return p

    def take_action(self, a):
        r = self.app.client_manager.sandbox.host_restore(a.host, force=a.force)
        cols = ("host", "restored", "failed", "waiting")
        vals = (r.get("host"), json.dumps(r.get("restored") or []), json.dumps(r.get("failed") or []),
                json.dumps(r.get("waiting") or []))
        if r.get("failed") or r.get("waiting"):
            self.app.stdout.write(utils.format_dict({"failed": r.get("failed") or [],
                                                     "waiting": r.get("waiting") or []}) + "\n")
            self.app.stdout.flush()
            raise SystemExit(2)
        return cols, vals

"""`openstack sandbox ...` commands."""

from __future__ import annotations

import json
import shlex
import sys

from osc_lib.command import command
from osc_lib import exceptions
from osc_lib import utils

SANDBOX_COLUMNS = ("id", "name", "status", "template_id", "engine", "host", "vcpus", "memory_mb", "disk_gb",
                   "ip_address", "project_id", "created_at", "expires_at", "metadata", "volumes", "fault")
VOLUME_COLUMNS = ("volume_id", "mount_path", "guest_device", "formatted", "status", "fault")
LIST_COLUMNS = ("id", "name", "status", "template_id", "engine", "host", "vcpus", "memory_mb")


def _kv(items):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise exceptions.CommandError(f"expected KEY=VALUE, got {item!r}")
        k, v = item.split("=", 1)
        out[k] = v
    return out


def _host_if_given(columns, rows):
    """`columns` without `host` when no row has it: the API gives it to admins only (P29), and an empty column would
    read as a sandbox on no host."""
    return columns if any("host" in r for r in rows) else tuple(c for c in columns if c != "host")


def _show(sb, columns=SANDBOX_COLUMNS):
    if columns is SANDBOX_COLUMNS:
        columns = _host_if_given(columns, [sb])
        if sb.get("fault_details"):
            columns += ("fault_details",)                # admins only, when the fault has more to say (P28)
    row = []
    for c in columns:
        v = sb.get(c)
        row.append(json.dumps(v) if isinstance(v, (dict, list)) else v)
    return columns, row


class CreateSandbox(command.ShowOne):
    """Create a sandbox (claims a warm VM when one of the right shape is ready)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("--template", required=True, metavar="<template>", help="Template name or ID")
        p.add_argument("--name", metavar="<name>", help="Free-form label, shown in lists")
        p.add_argument("--vcpus", type=int, metavar="<count>",
                       help="vCPUs, if other than the template's (another size takes the cold path)")
        p.add_argument("--memory", type=int, metavar="<MiB>", dest="memory_mb",
                       help="Memory in MiB, if other than the template's (another size takes the cold path)")
        p.add_argument("--disk", type=int, metavar="<GiB>", dest="disk_gb",
                       help="Scratch disk in GiB, if larger than the template's (grown at the claim)")
        p.add_argument("--network", metavar="<network-id>", dest="network_id",
                       help="Neutron network (default: the cloud's sandbox network)")
        p.add_argument("--security-group", action="append", metavar="<security-group>", dest="security_groups",
                       help="Security group of yours, name or ID, for a sandbox on a network of yours (repeat; "
                            "default: the project's default group)")
        p.add_argument("--port", metavar="<port-id>", dest="port_id",
                       help="A port of yours to use, with its fixed IP and security groups; released, not deleted, "
                            "when the sandbox goes")
        p.add_argument("--volume", action="append", metavar="<volume-id>[:<mount-path>]", dest="volumes",
                       help="A Cinder volume of yours to attach and mount (default /mnt/volumes/<id>); a blank one "
                            "is formatted as ext4 (repeat; docs/volumes.md)")
        p.add_argument("--timeout", type=int, metavar="<seconds>", dest="timeout_s",
                       help="Lifetime in seconds; the sandbox is deleted after it (at most the cloud's [api] "
                            "max_lifetime_days, by default 365 days or 31536000 s). 0: no end, on a cloud without a "
                            "lifetime cap")
        p.add_argument("--env", action="append", metavar="<KEY=VALUE>", help="Environment for commands (repeat)")
        p.add_argument("--metadata", action="append", metavar="<KEY=VALUE>", help="Metadata (repeat)")
        p.add_argument("--idle-pause", type=int, metavar="<seconds>",
                       help="Pause the sandbox after this long without activity (0: never)")
        p.add_argument("--rules", metavar="<json>", help="Owner rules as a JSON list (see the API reference)")
        return p

    def take_action(self, a):
        meta = _kv(a.metadata)
        if a.idle_pause is not None:
            meta["idle_pause_s"] = a.idle_pause
        if a.rules:
            meta["rules"] = json.loads(a.rules)
        sb = self.app.client_manager.sandbox.sandbox_create(
            a.template, name=a.name, vcpus=a.vcpus, memory_mb=a.memory_mb, disk_gb=a.disk_gb,
            network_id=a.network_id, timeout_s=a.timeout_s, env=_kv(a.env) or None, metadata=meta or None,
            security_groups=a.security_groups, port_id=a.port_id,
            volumes=[dict(zip(("id", "mount_path"), v.split(":", 1))) for v in a.volumes] if a.volumes else None)
        return _show(sb)


class ListSandbox(command.Lister):
    """List sandboxes."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("--all-projects", action="store_true", help="All projects (admin)")
        p.add_argument("--status", action="append", metavar="<status>", help="Only sandboxes in this status (repeat)")
        p.add_argument("--name", metavar="<name>", help="Only sandboxes of this name")
        p.add_argument("--template", metavar="<template>", help="Only sandboxes of this template (name or ID)")
        p.add_argument("--metadata", action="append", metavar="<KEY[=VALUE]>",
                       help="Only sandboxes whose metadata has KEY, or KEY with VALUE (repeat: all must hold)")
        p.add_argument("--limit", type=int, metavar="<count>", help="At most this many")
        p.add_argument("--marker", metavar="<sandbox-id>", help="Start after this sandbox (the last of a page)")
        return p

    def take_action(self, a):
        rows = self.app.client_manager.sandbox.sandbox_list(
            all_projects=a.all_projects, status=a.status, name=a.name, template=a.template, metadata=a.metadata,
            limit=a.limit, marker=a.marker)
        columns = _host_if_given(LIST_COLUMNS, rows)
        return columns, (utils.get_dict_properties(r, columns) for r in rows)


class ShowSandbox(command.ShowOne):
    """Show a sandbox."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        return _show(self.app.client_manager.sandbox.sandbox_get(a.sandbox))


class DeleteSandbox(command.Command):
    """Delete one or more sandboxes."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandboxes", nargs="+", metavar="<sandbox>", help="Sandbox ID (several may be given)")
        return p

    def take_action(self, a):
        failed = 0
        for sid in a.sandboxes:
            try:
                self.app.client_manager.sandbox.sandbox_delete(sid)
            except Exception as e:  # noqa: BLE001
                failed += 1
                self.app.log.error("failed to delete %s: %s", sid, e)
        if failed:
            raise exceptions.CommandError(f"{failed} of {len(a.sandboxes)} sandboxes failed to delete")


class ExecSandbox(command.Command):
    """Run a command in a sandbox; prints its output and exits with its exit code."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--env", action="append", metavar="<KEY=VALUE>",
                       help="Environment for this command, on top of the sandbox's (repeat)")
        p.add_argument("--cwd", metavar="<dir>", help="Working directory of the command")
        p.add_argument("--timeout", type=int, metavar="<ms>", dest="timeout_ms",
                       help="Kill the command after this many milliseconds (default: the API's, 60000)")
        p.add_argument("--stdin", metavar="<text>", help="Text written to the command's stdin")
        p.add_argument("--background", action="store_true",
                       help="Start the command and print its exec ID at once (see `sandbox exec output`); without "
                            "--timeout it runs until it ends or is killed")
        p.add_argument("command", nargs="+", metavar="<command>", help="Command and arguments (use -- before it)")
        return p

    def take_action(self, a):
        argv = a.command[1:] if a.command[:1] == ["--"] else a.command
        if len(argv) == 1 and " " in argv[0]:
            argv = shlex.split(argv[0])
        if a.background:
            x = self.app.client_manager.sandbox.exec_start(a.sandbox, argv, env=_kv(a.env) or None, cwd=a.cwd,
                                                           timeout_ms=a.timeout_ms, stdin=a.stdin)
            sys.stdout.write(x["id"] + "\n")
            return 0
        r = self.app.client_manager.sandbox.sandbox_exec(a.sandbox, argv, env=_kv(a.env) or None, cwd=a.cwd,
                                                         timeout_ms=a.timeout_ms, stdin=a.stdin)
        sys.stdout.write(r.get("stdout", ""))
        sys.stderr.write(r.get("stderr", ""))
        code = r.get("exit_code")
        return code if isinstance(code, int) else 1


EXEC_COLUMNS = ("id", "status", "pid", "exit_code", "signal", "cmdline", "started_at", "ended_at", "duration_ms",
                "kill_sent", "stdout_bytes", "stderr_bytes", "error")


class ListSandboxExec(command.Lister):
    """List a sandbox's background commands (running, and the last ones that ended)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        cols = ("id", "status", "pid", "exit_code", "signal", "cmdline", "started_at")
        rows = self.app.client_manager.sandbox.exec_list(a.sandbox)
        return cols, (utils.get_dict_properties(r, cols) for r in rows)


class ShowSandboxExec(command.ShowOne):
    """Show a background command's state."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("exec_id", metavar="<exec>", help="Exec ID (from `sandbox exec --background`)")
        return p

    def take_action(self, a):
        x = self.app.client_manager.sandbox.exec_get(a.sandbox, a.exec_id)
        return EXEC_COLUMNS, utils.get_dict_properties(x, EXEC_COLUMNS)


class OutputSandboxExec(command.Command):
    """Print a background command's output; with --follow, as it comes, and exit with its exit code."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("exec_id", metavar="<exec>", help="Exec ID")
        p.add_argument("--follow", "-f", action="store_true", help="Keep printing until the command ends")
        return p

    def take_action(self, a):
        client = self.app.client_manager.sandbox
        if not a.follow:
            x = client.exec_get(a.sandbox, a.exec_id)
            sys.stdout.write(x.get("stdout", ""))
            sys.stderr.write(x.get("stderr", ""))
            return 0
        for kind, value in client.exec_follow(a.sandbox, a.exec_id):
            if kind == "exit":
                code = value.get("exit_code")
                return code if isinstance(code, int) else 1
            (sys.stdout if kind == "stdout" else sys.stderr).write(value)
            (sys.stdout if kind == "stdout" else sys.stderr).flush()
        return 1


class KillSandboxExec(command.ShowOne):
    """Send a signal (default KILL) to a background command's process group."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("exec_id", metavar="<exec>", help="Exec ID")
        p.add_argument("--signal", default="KILL", metavar="<signal>",
                       help="KILL, TERM, INT, HUP, QUIT, USR1 or USR2 (default KILL)")
        return p

    def take_action(self, a):
        x = self.app.client_manager.sandbox.exec_kill(a.sandbox, a.exec_id, signal=a.signal)
        return EXEC_COLUMNS, utils.get_dict_properties(x, EXEC_COLUMNS)


class _Action(command.ShowOne):
    action = ""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        r = self.app.client_manager.sandbox.sandbox_action(a.sandbox, self.action)
        return ("action", "result"), (r.get("action"), json.dumps(r.get("result")))


class PauseSandbox(_Action):
    """Pause a sandbox (its VM stops running; memory stays)."""

    action = "pause"


class ResumeSandbox(_Action):
    """Resume a paused or suspended sandbox (a suspended one wakes from its files on its host)."""

    action = "resume"


class SuspendSandbox(_Action):
    """Suspend a sandbox to disk: its memory and disks go to its host's disk and its VM ends, so it holds no memory.
    It wakes on resume or on its next command."""

    action = "suspend"


class MoveSandbox(command.ShowOne):
    """Move a sandbox to another host (admins): it is saved on its host, its files go over TLS to the other host, which
    restores it as it was (running, paused or suspended), with its address, port and files. The sandbox is held while it
    moves. Without --host the cloud picks a host with the same engine and CPU and room for it."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--host", metavar="<host>", help="The host to move it to")
        return p

    def take_action(self, a):
        r = (self.app.client_manager.sandbox.sandbox_move(a.sandbox, host=a.host) or {}).get("result") or {}
        cols = ("sandbox_id", "from", "to", "state", "took_ms", "save_ms", "pull_ms", "restore_ms", "bytes")
        return cols, tuple(r.get(c) for c in cols)


class ExtendSandbox(command.ShowOne):
    """Keep a running, paused or suspended sandbox longer: it ends <seconds> from now, never sooner than it already
    would, and at most the cloud's [api] max_lifetime_days (365 by default) after it began. It never shortens it: run
    again, it moves the end to <seconds> from then. On a cloud without a lifetime cap, --timeout 0 takes its end away,
    and a sandbox with no end keeps it."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--timeout", type=int, required=True, metavar="<seconds>",
                       help="Seconds from now the sandbox should live; 0: no end, on a cloud without a lifetime cap")
        return p

    def take_action(self, a):
        r = self.app.client_manager.sandbox.sandbox_extend(a.sandbox, a.timeout)
        res = r.get("result") or {}
        return ("id", "expires_at", "timeout_s", "capped"), ((r.get("sandbox") or {}).get("id"), res.get("expires_at"),
                                                              res.get("timeout_s"), res.get("capped"))


class CreateSandboxFloatingIp(command.ShowOne):
    """Give a sandbox on a network of yours a floating IP (in your project; asking again shows the one it has)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--network", metavar="<external network>", help="The external network's ID (default: the "
                                                                      "service's floating_network_id)")
        p.add_argument("--keep-on-delete", action="store_true",
                       help="When the sandbox goes, detach it and leave it in your project instead of deleting it")
        return p

    def take_action(self, a):
        f = self.app.client_manager.sandbox.floating_ip_create(a.sandbox, floating_network_id=a.network,
                                                                keep_on_delete=a.keep_on_delete)
        return (("id", "address", "port_id", "keep_on_delete"),
                (f.get("id"), f.get("address"), f.get("port_id"), f.get("keep_on_delete")))


class DeleteSandboxFloatingIp(command.Command):
    """Delete a sandbox's floating IP."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        self.app.client_manager.sandbox.floating_ip_delete(a.sandbox)


class ResizeSandbox(command.ShowOne):
    """Resize a running sandbox within its template's elastic range (vCPUs and memory; docs/elastic.md)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--vcpus", type=int, help="vCPUs it should have")
        p.add_argument("--memory", type=int, metavar="<MiB>", help="Memory it should have, in MiB")
        return p

    def take_action(self, a):
        if a.vcpus is None and a.memory is None:
            raise exceptions.CommandError("give --vcpus, --memory or both")
        r = self.app.client_manager.sandbox.sandbox_resize(a.sandbox, vcpus=a.vcpus, memory_mb=a.memory)
        sb = r.get("sandbox") or {}
        return ("id", "vcpus", "memory_mb", "result"), (sb.get("id"), sb.get("vcpus"), sb.get("memory_mb"),
                                                         json.dumps(r.get("result")))


class ListSandboxEvent(command.Lister):
    """List a sandbox's event log (API calls, network, guest processes, rule decisions)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--since", type=int, default=0, metavar="<seq>",
                       help="Only events after this sequence number")
        p.add_argument("--limit", type=int, default=1000, metavar="<count>", help="At most this many events")
        return p

    def take_action(self, a):
        cols = ("seq", "source", "trust", "kind", "data")
        ev = self.app.client_manager.sandbox.sandbox_events(a.sandbox, since=a.since, limit=a.limit)
        return cols, ((e.get("seq"), e.get("source"), e.get("trust"), e.get("kind"),
                       json.dumps(e.get("data"))[:200]) for e in ev)


class ExportSandboxEvent(command.Command):
    """Save a sandbox's whole event log as JSON lines, hash chain included, and check the chain (issue #7).

    The file can be checked again later with `sandredu-manage events verify <file>`: any edited, dropped or
    reordered record breaks the chain from that point on.
    """

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--output", "-o", metavar="<file>", help="Write here instead of standard output")
        p.add_argument("--no-verify", action="store_true", help="Do not check the hash chain")
        return p

    def take_action(self, a):
        import sys

        from sandredu.shim import eventlog

        out = open(a.output, "w") if a.output else sys.stdout
        chain, n, last = eventlog.Chain(), 0, None
        try:
            for rec in self.app.client_manager.sandbox.sandbox_events_all(a.sandbox):
                out.write(json.dumps(rec, separators=(",", ":")) + "\n")
                n += 1
                last = rec
                if chain.bad is None and not a.no_verify:
                    chain.add(rec)
        finally:
            if a.output:
                out.close()
        if not a.no_verify:
            chain.finish()                  # each part's summary named by a later record (P39)
        bad = chain.bad
        if not a.no_verify:
            msg = f"{n} records, hash chain {'ok' if bad is None else f'BROKEN at seq {bad}'}"
            if chain.resumed:
                msg += f" ({len(chain.resumed)} of its parts summarised while it was read)"
            # the long retention (docs/admin/operator-guide.md): a summary's chain is its own, and its last record says
            # whether the full log's chain held when it was summarised
            # (a part's summary in a live log of a sandbox with no end, P39, is a record of the log, not this)
            found = (last.get("data") or {}) if (last or {}).get("kind") == "log.summarised" and "summary" in last \
                and last.get("summary") not in ("part", "trimmed") else None
            if found is not None:
                msg += f" (a summary of the full log, {last['summary']} mode"
                if not found.get("verified"):
                    msg += f"; the full log's chain was BROKEN at seq {found.get('first_bad_seq')} when summarised"
                msg += ")"
            print(msg, file=sys.stderr)
            if bad is not None or (found is not None and not found.get("verified")):
                raise SystemExit(1)


class PutSandboxFile(command.ShowOne):
    """Copy a local file into a sandbox."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("source", metavar="<local-file>", help="Local file to copy")
        p.add_argument("path", metavar="<path-in-sandbox>", help="Absolute path to write in the sandbox")
        p.add_argument("--mode", metavar="<octal>", help="File mode, for example 0755")
        return p

    def take_action(self, a):
        with open(a.source, "rb") as f:
            # read and sent one part at a time: a file longer than one request goes as PUT, then PATCH at each
            # offset (decision D27)
            r = self.app.client_manager.sandbox.file_upload(a.sandbox, a.path, f, mode=a.mode)
        return ("path", "bytes"), (r.get("path"), r.get("bytes"))


class GetSandboxFile(command.Command):
    """Copy a file out of a sandbox (to stdout, or --output)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("path", metavar="<path-in-sandbox>", help="Absolute path of the file in the sandbox")
        p.add_argument("--output", metavar="<local-file>", help="Write here instead of standard output")
        return p

    def take_action(self, a):
        data = self.app.client_manager.sandbox.file_get(a.sandbox, a.path)
        if a.output:
            with open(a.output, "wb") as f:
                f.write(data)
        else:
            sys.stdout.buffer.write(data)


class AttachSandboxVolume(command.ShowOne):
    """Attach a Cinder volume of yours to a running sandbox and mount it in the guest (a blank one is formatted as
    ext4)."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("volume", metavar="<volume>", help="Cinder volume ID")
        p.add_argument("--mount-path", metavar="<path>", help="Where the guest mounts it (default /mnt/volumes/<id>)")
        p.add_argument("--no-format", action="store_true",
                       help="Fail on a blank volume instead of formatting it")
        return p

    def take_action(self, a):
        v = self.app.client_manager.sandbox.volume_attach(a.sandbox, a.volume, mount_path=a.mount_path,
                                                          format=False if a.no_format else None)
        return _show(v, VOLUME_COLUMNS)


class DetachSandboxVolume(command.Command):
    """Detach a volume from a running sandbox: the guest unmounts it first."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("volume", metavar="<volume>", help="Cinder volume ID")
        p.add_argument("--force", action="store_true",
                       help="Kill the sandbox's processes that use the volume, then detach it")
        return p

    def take_action(self, a):
        self.app.client_manager.sandbox.volume_detach(a.sandbox, a.volume, force=a.force)


class ListSandboxVolume(command.Lister):
    """List a sandbox's volumes."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        rows = self.app.client_manager.sandbox.volume_list(a.sandbox)
        return VOLUME_COLUMNS, (utils.get_dict_properties(r, VOLUME_COLUMNS) for r in rows)


# -- SSH (docs/ssh.md) -----------------------------------------------------------------------------------------------

def public_key_lines(paths: list[str]) -> list[str]:
    """The public keys in `paths`, each line checked here before anything is sent: a private key file (the name
    without .pub, as shell completion leaves it) is refused without a byte of it leaving this machine (review of
    792338a, finding 6)."""
    import os

    from sandredu.shim import sshkeys

    keys = []
    for path in paths:
        with open(os.path.expanduser(path), "rb") as f:
            data = f.read(1024 * 1024 + 1)
        if b"PRIVATE KEY" in data or b"PuTTY-User-Key-File" in data:
            raise exceptions.CommandError(f"{path} is a private key: give its public key (the .pub file)")
        if len(data) > 1024 * 1024:
            raise exceptions.CommandError(f"{path} is not a public key file (larger than 1 MiB)")
        for line in data.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                sshkeys.parse_key(line)
            except sshkeys.KeyError_ as e:
                raise exceptions.CommandError(f"{path}: {e}")
            keys.append(line)
    return keys


class SetSandboxSshKeys(command.ShowOne):
    """Set a sandbox's authorized SSH keys (they replace the ones it had; a removed key's sessions end). Its own SSH
    server starts with them."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        p.add_argument("--key-file", action="append", required=True, metavar="<path>",
                       help="A public key file (for example ~/.ssh/id_ed25519.pub); repeat for more keys")
        return p

    def take_action(self, a):
        keys = public_key_lines(a.key_file)
        r = self.app.client_manager.sandbox.ssh_keys_set(a.sandbox, keys)
        return ("server", "keys", "host_keys", "known_hosts"), (
            r.get("server"), json.dumps([k.get("fingerprint") for k in r.get("keys") or []]),
            json.dumps([h.get("fingerprint") for h in r.get("host_keys") or []]), "\n".join(r.get("known_hosts") or []))


class ShowSandboxSshKeys(command.ShowOne):
    """Show a sandbox's SSH keys, its SSH server's host keys and the known_hosts lines that pin them."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        r = self.app.client_manager.sandbox.ssh_keys_get(a.sandbox)
        return ("server", "keys", "host_keys", "known_hosts", "address"), (
            r.get("server"), json.dumps(r.get("keys")), json.dumps(r.get("host_keys")),
            "\n".join(r.get("known_hosts") or []), r.get("address"))


class DeleteSandboxSshKeys(command.Command):
    """Revoke every SSH key of a sandbox: its SSH sessions end and its SSH server stops."""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        self.app.client_manager.sandbox.ssh_keys_delete(a.sandbox)


class ProxySandboxSsh(command.Command):
    """Carry an SSH connection to a sandbox through the engine, on stdin and stdout, for ssh's ProxyCommand:
    ssh -a -x -o ProxyCommand='openstack sandbox ssh proxy %h' root@<sandbox id> (-a: never forward your SSH agent
    into a sandbox, whose root processes are not yours to trust)"""

    def get_parser(self, prog_name):
        p = super().get_parser(prog_name)
        p.add_argument("sandbox", metavar="<sandbox>", help="Sandbox ID")
        return p

    def take_action(self, a):
        from sandredu import wsclient

        t = self.app.client_manager.sandbox.ssh_token(a.sandbox)
        c = wsclient.WSClient.connect(t["url"], t["token"], protocol=t.get("protocol") or "sandredu.ssh.v1")
        c.sock.settimeout(None)
        # the stream is the connection's bytes from the first message on: nothing to wait for (a proxy from before 27
        # Nov 2026 sent a text "ready" first, which pipe() skips, as it skips any text)
        rc = wsclient.pipe(c, sys.stdin.buffer, sys.stdout.buffer)
        if rc:
            raise exceptions.CommandError(f"the connection ended: {c.closed}")

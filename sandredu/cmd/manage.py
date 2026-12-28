"""sandredu-manage: database sync and operator helpers."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any, Optional

from oslo_log import log as logging

from sandredu.conf import CONF


def db_sync(stamp: Optional[str] = None) -> None:
    """The schema at the latest revision; `stamp`: only the record of its revision set, the tables left as they are."""
    from alembic import command
    from alembic.config import Config

    from sandredu.db import api as db

    cfg = Config()
    cfg.set_main_option("script_location", str(pathlib.Path(__file__).resolve().parent.parent / "db" / "migration"))
    engine = db.get_engine()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.stamp(cfg, stamp) if stamp else command.upgrade(cfg, "head")
    print(f"database marked as {stamp}, its tables as they were" if stamp else "database at head")


def template_register(args) -> None:
    from sandredu.api.app import DEFAULT_BOOT_ARGS
    from sandredu.common import context
    from sandredu.db import api as db

    meta = {}
    if args.local_path and (pathlib.Path(args.local_path) / "template.json").exists():
        meta = json.loads((pathlib.Path(args.local_path) / "template.json").read_text())
    t = db.template_create(context.get_admin_context(), {
        "name": args.name, "project_id": args.project_id, "visibility": "public" if args.public else "private",
        "engine": args.engine, "local_path": args.local_path, "rootfs_image_id": args.rootfs_image_id,
        "kernel_image_id": args.kernel_image_id,
        "boot_args": args.boot_args or meta.get("boot_args") or DEFAULT_BOOT_ARGS,
        "warmup": json.loads(args.warmup) if args.warmup else None, "vcpus": args.vcpus,
        "memory_mb": args.memory_mb, "disk_gb": args.disk_gb, "status": "active",
        "extra": {"warm": args.warm} if args.warm is not None else None})
    print(json.dumps(t, default=str, indent=2))


def template_set_elastic(ctx, ref: str, elastic: Optional[dict[str, int]], force: bool = False) -> dict[str, Any]:
    """Give a template an elastic range (docs/elastic.md), change it, or take it away (elastic None), in place: its id
    stays, so its sandboxes' forks, creates from their snapshots and the names callers use keep working (a delete and
    a create under the same name would orphan them: a sandbox made from a snapshot needs its template active). The
    range is checked as a template's create checks it (api.app.check_elastic, at the template's own size). Sizes in
    use that the new range refuses (live sandboxes and snapshots of the template: their forks, creates from their
    snapshots and resizes would answer 400) refuse the change unless `force`. Its warm VMs built for the range before
    are replaced by the conductor's next warm plans, one by one (ConductorManager.plan_warm); its sandboxes running
    already keep the VM they have (one built without the range answers a resize 409). API workers see the change
    within [api] template_cache_s."""
    from sandredu.api.app import check_elastic
    from sandredu.common import exception
    from sandredu.db import api as db
    from sandredu.engines import base as engines_base

    t = db.template_get(ctx, ref)
    if t.get("status") != "active":
        raise exception.Conflict(reason=f"template {t['name']} is {t.get('status')}")
    extra = dict(t.get("extra") or {}) if isinstance(t.get("extra"), dict) else {}
    if elastic is None:
        extra.pop("elastic", None)
    else:
        extra["elastic"] = dict(elastic)
        extra["elastic"] = check_elastic(t["engine"], extra, int(t["vcpus"]), int(t["memory_mb"]))
    outside: list[str] = []
    if elastic is not None:
        used = [("sandbox", s) for s in db.sandbox_list(ctx, statuses=["building", "claiming", *db.LIVE_STATUSES])
                if s.get("template_id") == t["id"]]
        used += [("snapshot", s) for s in db.snapshot_list(ctx) if s.get("template_id") == t["id"]
                 and s.get("status") not in ("deleted", "deleting", "error")]
        for what, s in used:
            try:
                engines_base.elastic_range(extra, int(s["vcpus"]), int(s["memory_mb"]))
            except ValueError:
                outside.append(f"{what} {s['id']} ({s['vcpus']} vCPUs, {s['memory_mb']} MiB)")
    if outside and not force:
        raise exception.Conflict(reason=f"{len(outside)} sandboxes or snapshots of template {t['name']} are outside "
                                        "the new range (their forks, creates from their snapshots and resizes would "
                                        "be refused): " + "; ".join(outside[:20]) + (" ..." if len(outside) > 20
                                                                                     else "") +
                                        ". Pass --force to change it all the same")
    row = db.template_update(ctx, t["id"], {"extra": extra or None})
    return {"template": row["name"], "id": row["id"], "elastic": (row.get("extra") or {}).get("elastic"),
            "outside": outside}


def image_generation(rootfs: str, kernel: str) -> str:
    """The name of a template's images, which its hosts' snapshots and warm VMs carry (docs/admin, replacing a live
    template's root filesystem): new images, a new generation, new snapshots."""
    import hashlib

    return hashlib.sha256(f"{rootfs}|{kernel}".encode()).hexdigest()[:12]


def check_set_image(t: dict[str, Any], role: str, image_id: str) -> None:
    """A new image for a template (set-image) passes the rules a template's create applies to its caller
    (glance.check_template_images), with the template's own project as the caller: an active image, of a disk
    format sandredu boots, that the template's project could use itself (its own, public, community, or shared and
    accepted). The agents fetch it as the service user, which reads every image, so without this a public template
    could be pointed at another project's private image. Raises Invalid, saying which rule."""
    from sandredu.common import exception, glance

    try:
        img = glance.image(image_id)
    except exception.NotFound:
        img = None
    if img is None:
        raise exception.Invalid(reason=f"{role} image {image_id}: no such Glance image")
    if img.get("status") != "active":
        raise exception.Invalid(reason=f"{role} image {image_id} is {img.get('status')}, not active")
    allowed = glance.TEMPLATE_DISK_FORMATS.get(role)
    if allowed and img.get("disk_format") not in allowed:
        raise exception.Invalid(reason=f"{role} image {image_id} has disk_format {img.get('disk_format')}: a "
                                       f"template's {role} must be {' or '.join(allowed)}")
    if not glance.project_may_use(img, t.get("project_id")):
        raise exception.Invalid(reason=f"{role} image {image_id} belongs to project {img.get('owner')} "
                                       f"({img.get('visibility')}): template {t['name']}'s project "
                                       f"{t.get('project_id')} cannot use it; create the image in that project "
                                       "(openstack image create --project ...)")


def template_set_image(ctx, ref: str, rootfs: str, kernel: Optional[str] = None,
                       check_glance: bool = True) -> dict[str, Any]:
    """A template's root filesystem (and kernel) replaced in place: its id and name stay, so its creates, its rules and
    everything that names it go on. Its hosts build a new snapshot from the new image at the next warm fill or cold
    create (the snapshot's key carries the images' generation), the warm plans replace its warm VMs built from the
    old one (ConductorManager._warm_generations), and running sandboxes, their snapshots and forks keep the image
    they started from. Raises Conflict for a template that is not active, Invalid for a template that boots local
    files or was built from a container image, and for a new image the template's project could not use
    (check_set_image); an image the template has already is not checked again."""
    import re

    from sandredu.common import exception
    from sandredu.db import api as db

    uuid_re = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    t = db.template_get(ctx, ref)
    if t.get("status") != "active":
        raise exception.Conflict(reason=f"template {t['name']} is {t.get('status')}")
    if t.get("local_path"):
        raise exception.Invalid(reason=f"template {t['name']} boots files on the hosts ({t['local_path']}), not "
                                       "Glance images")
    if isinstance(t.get("extra"), dict) and t["extra"].get("source"):
        # a template a project built from a container image: its delete deletes its root filesystem's image, and
        # the project's cap counts that image's size (review of 27 Nov, finding 6): never another image under it
        raise exception.Invalid(reason=f"template {t['name']} was built from a container image (extra.source): "
                                       "its project builds it again instead")
    kernel = kernel or t.get("kernel_image_id")
    for what, image_id in (("rootfs", rootfs), ("kernel", kernel)):
        if not isinstance(image_id, str) or not uuid_re.match(image_id):
            raise exception.Invalid(reason=f"{what}: a Glance image id")
        if check_glance and image_id != t.get(f"{what}_image_id"):
            check_set_image(t, what, image_id)
    extra = dict(t.get("extra") or {}) if isinstance(t.get("extra"), dict) else {}
    before = {"rootfs": t.get("rootfs_image_id"), "kernel": t.get("kernel_image_id"),
              "generation": extra.get("image_generation")}
    extra["image_generation"] = image_generation(rootfs, kernel)
    row = db.template_update(ctx, t["id"], {"rootfs_image_id": rootfs, "kernel_image_id": kernel, "extra": extra})
    return {"template": row["name"], "id": row["id"], "before": before,
            "after": {"rootfs": row["rootfs_image_id"], "kernel": row["kernel_image_id"],
                      "generation": (row.get("extra") or {}).get("image_generation")}}


def elastic_given(args) -> Optional[dict[str, int]]:
    """set-elastic's range from its options (None for --off); ValueError when both or neither are given."""
    given = {k: getattr(args, k) for k in ("max_vcpus", "min_memory_mb", "max_memory_mb")}
    if args.off == any(v is not None for v in given.values()):
        raise ValueError("give --max-vcpus, --min-memory-mb and --max-memory-mb, or --off")
    return None if args.off else given


def template_build_oci(args) -> int:
    """A template's root filesystem from a container image, as the service builds it, for an operator to publish."""
    import hashlib
    import pathlib

    from sandredu.templates import build as tbuild
    from sandredu.templates import oci
    from sandredu.templates import service as tservice

    out = pathlib.Path(args.out)
    if out.exists() and any(out.iterdir()):
        print(f"{out} is not empty", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    work = out / "work"
    try:
        if args.source.startswith("oci-archive:"):
            source = oci.OCIArchive(args.source[len("oci-archive:"):])
            label = args.source
        else:
            ref = oci.parse_reference(args.source)
            f = oci.Fetcher(address_ok=(lambda ip: True) if args.allow_private_registry else None)
            source = oci.Registry(ref, f, log=print, auth_hosts=tservice.auth_hosts())
            label = str(ref)
        r = tbuild.Builder(work, args.guest_agent, limits=tservice.limits(),
                           max_rootfs_gb=CONF.template_builds.max_rootfs_gb, log=print).rootfs(source)
        rootfs = out / "rootfs.ext4"
        os.replace(r.rootfs, rootfs)
        with open(args.guest_agent, "rb") as g:
            guest_sha = hashlib.sha256(g.read()).hexdigest()
        h = hashlib.sha256()
        with open(rootfs, "rb") as fr:
            for chunk in iter(lambda: fr.read(4 * 1024 * 1024), b""):
                h.update(chunk)
        info = {"source": label, "digest": r.digest, "rootfs": "rootfs.ext4", "rootfs_sha256": h.hexdigest(),
                "rootfs_bytes": r.rootfs_bytes, "unpacked_bytes": r.unpacked_bytes, "files": r.files,
                "skipped": r.skipped, "guest_agent_sha256": guest_sha, "image_env": r.config["env"],
                "image_working_dir": r.config["working_dir"], "image_user": r.config["user"]}
        (out / "build.json").write_text(json.dumps(info, indent=2) + "\n")
        print(json.dumps(info, indent=2))
        return 0
    except oci.BuildError as e:
        print(f"build failed: {e.reason}" + (f" ({e.detail})" if e.detail else ""), file=sys.stderr)
        return 1
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def db_version() -> None:
    from alembic.migration import MigrationContext

    from sandredu.db import api as db

    with db.get_engine().connect() as conn:
        print(MigrationContext.configure(conn).get_current_revision() or "empty")


def cpu_cmd(args) -> int:
    from sandredu.engines import common_cpu

    try:
        if args.cpu_cmd == "show":
            out = common_cpu.host_cpu()
        else:
            hosts = [json.loads(pathlib.Path(f).read_text()) for f in args.hosts]
            out = common_cpu.common(hosts)
            for f, h in zip(args.hosts, hosts):
                lacks = common_cpu.problems(out, h)
                if lacks:                           # never, by how it is made; checked all the same
                    raise ValueError(f"{f}: {'; '.join(lacks)}")
    except (OSError, ValueError, LookupError, TypeError) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1))
    return 0


def host_cmd(args) -> None:
    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    if args.host_cmd == "list":
        for h in db.host_list(ctx):
            print(f"{h['name']}\tdisabled={h.get('disabled')}\tengines={','.join(h.get('engines') or [])}"
                  f"\tlast_seen={h.get('last_seen')}")
    elif args.host_cmd == "delete":
        host_delete(ctx, args.name)
    else:
        h = db.host_update(ctx, args.name, {"disabled": args.host_cmd == "disable"})
        print(f"{h['name']} disabled={h['disabled']}")


def host_delete(ctx, name: str, placement=None) -> None:
    """Decommission a host: refuse while the database places live sandboxes there, then remove its sandredu
    provider from Placement and its row. Stop its agent first, or it registers the host again."""
    from sandredu.common import exception
    from sandredu.db import api as db
    from sandredu.placement import client as pclient

    live = db.sandbox_list(ctx, host=name, statuses=["building", "claiming", "warm", "running", "paused",
                                                     "suspended", "deleting"], include_warm=True)
    if live:
        raise exception.Conflict(reason=f"{len(live)} sandboxes still on {name}: disable the host and wait until "
                                        "it has none (warm VMs go with the next warm plan)")
    h = next((x for x in db.host_list(ctx) if x["name"] == name), None)
    if h is None:
        raise exception.NotFound(f"host {name} not found")
    placement = placement or pclient.PlacementClient()
    if h.get("sandredu_rp_uuid"):
        placement.delete_provider(h["sandredu_rp_uuid"])
    # the host's own mode, not this command's: a dedicated host's root stayed when the conductor's was shared (RUNLOG
    # 2026-11-08 00:05, issue #21). And only the root sandredu made for it: the mode and the root are the agent's
    # word, and a Nova compute node's provider must never go (review of issue #21's fix)
    if pclient.host_mode(h) == "dedicated" and h.get("compute_rp_uuid") == pclient.dedicated_root_uuid(name):
        placement.delete_provider(h["compute_rp_uuid"])        # sandredu's own root in dedicated mode
    kept = db.snapshot_host_gone(ctx, name)
    db.host_delete(ctx, name)
    print(f"host {name} deleted" + (f"; {kept} snapshots taken there live on in their copies" if kept else ""))


def _template_args(t) -> None:
    t.add_argument("--name", required=True)
    t.add_argument("--project-id", required=True)
    t.add_argument("--public", action="store_true")
    t.add_argument("--engine", default="firecracker")
    t.add_argument("--local-path")
    t.add_argument("--rootfs-image-id")
    t.add_argument("--kernel-image-id")
    t.add_argument("--boot-args")
    t.add_argument("--warmup", help='JSON list of argv lists, e.g. [["node","-v"]]')
    t.add_argument("--vcpus", type=int, default=1)
    t.add_argument("--memory-mb", type=int, default=512)
    t.add_argument("--disk-gb", type=int, default=4)
    t.add_argument("--warm", type=int, default=None, help="warm VMs per host for the default seam")


def main(argv=None) -> int:
    """sandredu-manage db sync | db version | template register ... | host list | host disable|enable <name>

    The pre-2026-11-07 spellings `db-sync` and `template-register` still work.
    """
    logging.register_options(CONF)
    ap = argparse.ArgumentParser(prog="sandredu-manage")
    ap.add_argument("--config-file", action="append", default=[],
                    help="default: the usual oslo.config search, e.g. /etc/sandredu/sandredu.conf")
    sub = ap.add_subparsers(dest="cmd", required=True)
    db_p = sub.add_parser("db", help="database schema")
    db_sub = db_p.add_subparsers(dest="db_cmd", required=True)
    db_sub.add_parser("sync", help="upgrade the schema to the latest revision")
    db_sub.add_parser("version", help="print the current schema revision")
    st = db_sub.add_parser("stamp", help="mark the schema as REVISION and change no table: before going back to a version "
                                         "that does not know the current revision, whose db sync would refuse it")
    st.add_argument("revision")
    pg = db_sub.add_parser("purge", help="remove rows of sandboxes and templates deleted more than N days ago; rows "
                                         "of [agent] long_retention_projects are cleared instead and removed after "
                                         "long_retention_days")
    pg.add_argument("--before-days", type=int, default=30, metavar="<days>")
    dp = sub.add_parser("data-path", help="the API-to-agent data path")
    dp_sub = dp.add_subparsers(dest="dp_cmd", required=True)
    hk = dp_sub.add_parser("host-key", help="print the key of one agent host, derived from [data_path] secret, for "
                                            "that host's [data_path] host_key (run where the secret is configured)")
    hk.add_argument("host", help="the agent host's name, as in its [DEFAULT] host")
    dp_sub.add_parser("token-key", help="print the terminal token key, derived from [data_path] secret, for "
                                        "sandredu-wsproxy's [wsproxy] token_key (docs/terminal.md)")
    ev = sub.add_parser("events", help="sandbox event logs")
    ev_sub = ev.add_subparsers(dest="ev_cmd", required=True)
    vf = ev_sub.add_parser("verify", help="check the order and hash chain of an event log file (events.jsonl), or "
                                          "of a summary of one (summary.jsonl, the long retention)")
    vf.add_argument("path")
    sub.add_parser("db-sync", help=argparse.SUPPRESS)
    tp = sub.add_parser("template", help="templates")
    t_sub = tp.add_subparsers(dest="template_cmd", required=True)
    _template_args(t_sub.add_parser("register", help="register a template (admin; local_path for pre-seeded hosts)"))
    se = t_sub.add_parser("set-elastic", help="give a template a range for live resizes, change it, or take it away "
                                              "(--off), in place (docs/elastic.md); its warm VMs are replaced over the "
                                              "next warm plans")
    se.add_argument("template", help="name or id")
    se.add_argument("--max-vcpus", type=int)
    se.add_argument("--min-memory-mb", type=int, help="its boot memory, the floor: at least a quarter of the top")
    se.add_argument("--max-memory-mb", type=int)
    se.add_argument("--off", action="store_true", help="take its range away")
    se.add_argument("--force", action="store_true",
                    help="change it even when live sandboxes or snapshots of the template are outside the new range")
    si = t_sub.add_parser("set-image", help="replace a template's root filesystem (and kernel) with other Glance "
                                            "images, in place: its id and name stay; its hosts build new snapshots, "
                                            "its warm VMs are replaced over the next warm plans, running sandboxes "
                                            "keep theirs")
    si.add_argument("template", help="id (a name is taken from the first match: give a public template's id)")
    si.add_argument("--rootfs", required=True, help="the new root filesystem's Glance image id")
    si.add_argument("--kernel", help="the new kernel's Glance image id (default: the one it has)")
    bo = t_sub.add_parser("build-oci", help="make a template's root filesystem from a container image, as the "
                                            "service's builds do (docs/oci-templates.md), into a directory: for an "
                                            "operator to check and publish (Glance upload, template register)")
    bo.add_argument("source", help="oci-archive:<file> (podman save --format oci-archive) or an image reference")
    bo.add_argument("--out", required=True, help="directory for rootfs.ext4 and build.json (made; must be empty)")
    bo.add_argument("--guest-agent", required=True, help="the static guest agent binary (guest/, x86_64 musl)")
    bo.add_argument("--allow-private-registry", action="store_true",
                    help="let a registry on a private address be reached (an operator's own registry)")
    _template_args(sub.add_parser("template-register", help=argparse.SUPPRESS))
    hp = sub.add_parser("host", help="sandbox hosts")
    h_sub = hp.add_subparsers(dest="host_cmd", required=True)
    h_sub.add_parser("list")
    hd = h_sub.add_parser("delete", help="decommission a host with no sandboxes left (stop its agent first)")
    hd.add_argument("name")
    for verb in ("disable", "enable"):
        x = h_sub.add_parser(verb, help=("disable a host: no new sandboxes, warm VMs trimmed, running ones stay"
                                         if verb == "disable" else "enable a host again"))
        x.add_argument("name")
    cp = sub.add_parser("cpu", help="one CPU for the sandboxes of every host (docs/snapshots-any-host.md)")
    c_sub = cp.add_subparsers(dest="cpu_cmd", required=True)
    c_sub.add_parser("show", help="what this host's KVM can give a sandbox, as JSON: run it on every sandbox host")
    cc = c_sub.add_parser("common", help="the [firecracker] cpu_template of what all those hosts have")
    cc.add_argument("hosts", nargs="+", metavar="FILE", help="what `cpu show` printed on each host")
    args = ap.parse_args(argv)
    if args.cmd == "cpu":
        return cpu_cmd(args)
    CONF([f"--config-file={f}" for f in args.config_file], project="sandredu")
    logging.setup(CONF, "sandredu")
    if args.cmd == "db-sync" or (args.cmd == "db" and args.db_cmd == "sync"):
        db_sync()
    elif args.cmd == "db" and args.db_cmd == "stamp":
        db_sync(args.revision)
    elif args.cmd == "db" and args.db_cmd == "purge":
        import datetime

        from sandredu.common import context
        from sandredu.db import api as db
        before = db._now() - datetime.timedelta(days=args.before_days)
        print(json.dumps(db.purge(context.get_admin_context(), before, **db.long_retention_keep())))
    elif args.cmd == "db":
        db_version()
    elif args.cmd == "data-path":
        from sandredu.common.datapath import derive_host_key
        if not CONF.data_path.secret:
            print("[data_path] secret is not set here", file=sys.stderr)
            return 1
        if args.dp_cmd == "token-key":
            from sandredu.common.wstoken import token_key
            print(token_key(CONF.data_path.secret))
        else:
            print(derive_host_key(CONF.data_path.secret, args.host))
    elif args.cmd == "events":
        from sandredu.shim import eventlog
        ok, bad, n = eventlog.verify(args.path)
        print(f"{'ok' if ok else 'BROKEN'}: {n} records checked" + ("" if ok else f", first bad seq {bad}"))
        info = eventlog.summary_info(args.path) if ok else None
        if info is not None:
            # a summary's chain is its own; what the full log's check found when it was summarised is in its last
            # record, and a full log that was broken then makes this exit 1 too
            found = ("verified" if info.get("verified")
                     else f"was BROKEN (first bad seq {info.get('first_bad_seq')})")
            print(f"a summary ({info.get('mode')} mode) of {info.get('records')} records; the full log's chain {found} "
                  f"when summarised; its last hash {info.get('head')}")
        return 0 if ok and (info is None or info.get("verified")) else 1
    elif args.cmd == "template" and args.template_cmd == "set-elastic":
        from sandredu.common import context, exception
        try:
            given = elastic_given(args)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        try:
            out = template_set_elastic(context.get_admin_context(), args.template, given, force=args.force)
        except exception.SandreduException as e:
            print(str(e).split("\n", 1)[0], file=sys.stderr)
            return 1
        print(json.dumps(out, indent=2))
    elif args.cmd == "template" and args.template_cmd == "set-image":
        from sandredu.common import context, exception
        try:
            out = template_set_image(context.get_admin_context(), args.template, args.rootfs, args.kernel)
        except exception.SandreduException as e:
            print(str(e).split("\n", 1)[0], file=sys.stderr)
            return 1
        print(json.dumps(out, indent=2))
    elif args.cmd == "template" and args.template_cmd == "build-oci":
        return template_build_oci(args)
    elif args.cmd in ("template", "template-register"):
        template_register(args)
    elif args.cmd == "host":
        host_cmd(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())

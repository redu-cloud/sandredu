"""The conductor's part of template builds (docs/oci-templates.md): runs a build from its row to a registered
template, writing its status and log as it goes, and cleans up whatever happens.

What a user reads (the build's `error` and `log`) is fixed words and the image's own facts; what only operators should
read (addresses a host resolved to, a URL, a traceback) goes to the conductor's log under the build id.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import ipaddress
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Optional

from oslo_db import exception as db_exc
from oslo_log import log as logging

from sandredu.common import context as sctx
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.templates import oci

LOG = logging.getLogger(__name__)
INTERNAL = "the build failed on the builder's side (the cloud's operators have the details)"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def limits() -> oci.Limits:
    c = CONF.template_builds
    mib = 1024 * 1024
    return oci.Limits(max_layers=c.max_layers, max_download_bytes=c.max_download_mb * mib,
                      max_unpacked_bytes=c.max_unpacked_mb * mib, max_read_bytes=c.max_read_mb * mib,
                      max_files=c.max_files)


def registry_allowed(ref: oci.Reference) -> bool:
    allowed = {r.strip().lower() for r in CONF.template_builds.allowed_registries if r.strip()}
    return not allowed or ref.registry in allowed


def fetcher() -> oci.Fetcher:
    deny = []
    for c in CONF.template_builds.deny_cidrs:
        try:
            deny.append(str(ipaddress.ip_network(c.strip(), strict=False)))
        except ValueError:
            LOG.warning("[template_builds] deny_cidrs: %r is not a network; ignored", c)
    f = oci.Fetcher(deny_cidrs=tuple(deny), ca_file=None)
    f.deny_cidrs_text = tuple(deny)
    return f


_AUTH_INFO = b"sandredu-template-build-auth"


def _auth_key() -> bytes:
    import hmac

    if not CONF.data_path.secret:
        raise ValueError("no [data_path] secret to seal registry credentials with")
    return hmac.new(CONF.data_path.secret.encode(), _AUTH_INFO, hashlib.sha256).digest()


def seal_auth(auth: dict[str, str]) -> dict[str, str]:
    """Registry credentials sealed (AES-GCM, a key derived from [data_path] secret, which the API and the conductors
    hold) for the RPC cast: RabbitMQ's quorum queues keep messages on disk."""
    import base64

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        key = _auth_key()
    except ValueError:
        return auth                       # a cloud without the data path secret: as before (documented)
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, json.dumps(auth).encode(), _AUTH_INFO)
    return {"sealed": base64.b64encode(nonce + ct).decode()}


def open_auth(auth: Optional[dict[str, Any]]) -> Optional[dict[str, str]]:
    import base64

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not auth or "sealed" not in auth:
        return auth
    raw = base64.b64decode(auth["sealed"])
    return json.loads(AESGCM(_auth_key()).decrypt(raw[:12], raw[12:], _AUTH_INFO))


class BuildRunner:
    """Builds this conductor runs: at most [template_builds] max_concurrent at once, the others wait queued."""

    def __init__(self, host: str):
        self.host = host
        self._sem = threading.BoundedSemaphore(CONF.template_builds.max_concurrent)

    def interrupted(self) -> None:
        """At the conductor's start: its builds that were under way failed (their thread is gone), the images they
        had uploaded are deleted, and what any build left in the work directory is removed (security review of
        0998aab, finding 5)."""
        ctx = sctx.get_admin_context()
        try:
            gone = db.template_builds_interrupted(ctx, self.host)
            if gone:
                LOG.warning("%d template builds of this conductor were interrupted by its restart", len(gone))
            for b in gone:
                if b.get("rootfs_image_id") and not b.get("template_id"):
                    from sandredu.common import glance
                    if not glance.delete(b["rootfs_image_id"]):
                        LOG.warning("template build %s: its image %s could not be deleted", b["id"],
                                    b["rootfs_image_id"])
        except Exception:  # noqa: BLE001
            LOG.warning("could not mark interrupted template builds", exc_info=True)
        root = pathlib.Path(CONF.template_builds.work_dir)
        if root.is_dir():
            for d in root.iterdir():
                shutil.rmtree(d, ignore_errors=True) if d.is_dir() and not d.is_symlink() else d.unlink(
                    missing_ok=True)

    def start(self, build_id: str, auth: Optional[dict[str, str]] = None, wait: bool = False) -> threading.Thread:
        t = threading.Thread(target=self._run, args=(build_id, auth), daemon=True, name=f"tbuild-{build_id[:8]}")
        t.start()
        if wait:
            t.join()
        return t

    def _run(self, build_id: str, auth: Optional[dict[str, str]]) -> None:
        ctx = sctx.get_admin_context()
        with self._sem:
            b = db.template_build_update(ctx, build_id, {"status": "pulling", "conductor": self.host,
                                                         "started_at": _now()}, only_if=("queued",))
            if b is None:
                return                       # cancelled while queued, or another conductor took it
            try:
                auth = open_auth(auth)
            except Exception:  # noqa: BLE001
                LOG.warning("template build %s: its registry credentials could not be opened", build_id)
                db.template_build_update(ctx, build_id, {"status": "failed", "finished_at": _now(),
                                                         "error": "the registry credentials could not be read"})
                return
            run_build(ctx, b, auth)


STEPS = ("pulling", "unpacking", "building")
CHILD_TEST: dict[str, Any] = {}          # tests only: overrides the child's address checks (never set in service code)


def _child_env() -> dict[str, str]:
    import sandredu

    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin") + ":/usr/sbin:/sbin", "LANG": "C.UTF-8",
            "PYTHONPATH": str(pathlib.Path(sandredu.__file__).resolve().parent.parent)}


def _run_child(ctx, bid: str, image: str, auth: Optional[dict[str, str]], work: pathlib.Path,
               log, cancelled, deadline: float) -> dict[str, Any]:
    """The pull and the conversion in a child process (sandredu/templates/child.py): limited in memory and CPU there,
    killed here with its whole session at the build's deadline or a cancel (security review of 0998aab, findings 1
    to 3). Its step and log lines are written to the build's row as they come."""
    c = CONF.template_builds
    spec = {"work": str(work), "image": image, "auth": auth, "guest_agent": c.guest_agent_path,
            "limits": dataclasses.asdict(limits()), "max_rootfs_gb": c.max_rootfs_gb,
            "deny_cidrs": list(fetcher().deny_cidrs_text), "max_memory_mb": c.max_memory_mb,
            "auth_hosts": auth_hosts(),
            "max_cpu_s": c.max_build_s, "test": dict(CHILD_TEST)}
    proc = subprocess.Popen([sys.executable, "-m", "sandredu.templates.child"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                            env=_child_env(), cwd=str(work.parent))
    result: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []

    def read() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            if len(raw) > 65536:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("step") in STEPS:
                db.template_build_update(ctx, bid, {"status": msg["step"]}, only_if=db.BUILD_ACTIVE)
            elif isinstance(msg.get("log"), str):
                log(msg["log"])
            elif isinstance(msg.get("result"), dict):
                result.update(msg["result"])
            elif isinstance(msg.get("error"), str):
                errors.append(msg)

    reader = threading.Thread(target=read, daemon=True, name=f"tbuild-out-{bid[:8]}")
    reader.start()
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(spec).encode())
        proc.stdin.close()
    except OSError:
        pass
    killed = None
    while proc.poll() is None:
        time.sleep(0.25)
        if time.monotonic() > deadline:
            killed = "time"
        elif cancelled():
            killed = "cancel"
        if killed:
            try:
                os.killpg(proc.pid, signal.SIGKILL)       # the child, fakeroot, faked and mke2fs: its whole session
            except ProcessLookupError:
                pass
            proc.wait(30)
            break
    reader.join(10)
    if killed == "time":
        raise oci.BuildError(f"the build took longer than {c.max_build_s} s ([template_builds] max_build_s)")
    if killed == "cancel":
        raise oci.BuildError("the build was cancelled")
    if errors:
        raise oci.BuildError(errors[0]["error"][:250], str(errors[0].get("detail") or ""))
    if proc.returncode != 0 or not result:
        rc = proc.returncode
        if rc is not None and rc < 0 and -rc in (signal.SIGXCPU, signal.SIGKILL, signal.SIGSEGV):
            raise oci.BuildError("the image needs more CPU or memory to build than this cloud gives a build",
                                 f"child ended by signal {-rc}")
        raise oci.BuildError(INTERNAL, f"child exit {rc}")
    return result


def run_build(ctx, b: dict[str, Any], auth: Optional[dict[str, str]] = None) -> dict[str, Any]:
    bid = b["id"]
    c = CONF.template_builds
    deadline = time.monotonic() + c.max_build_s
    last_check = [0.0, False]

    def log(line: str) -> None:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
        db.template_build_update(ctx, bid, {}, log=f"{stamp} {line}\n")

    def cancelled() -> bool:
        if time.monotonic() - last_check[0] > 2.0:
            last_check[0] = time.monotonic()
            try:
                last_check[1] = bool(db.template_build_get(ctx, bid).get("cancel"))
            except Exception:  # noqa: BLE001 - deleted meanwhile counts as cancelled
                last_check[1] = True
        return last_check[1]

    def step(status: str) -> None:
        """The next step, unless the build was cancelled or ran out of time (review of 0998aab, finding 6)."""
        last_check[0] = 0.0
        if cancelled():
            raise oci.BuildError("the build was cancelled")
        if time.monotonic() > deadline:
            raise oci.BuildError(f"the build took longer than {c.max_build_s} s ([template_builds] max_build_s)")
        db.template_build_update(ctx, bid, {"status": status})

    work = pathlib.Path(c.work_dir) / bid
    uploaded: Optional[str] = None
    template_id: Optional[str] = None
    failed: Optional[str] = None
    try:
        ref = oci.parse_reference(b["image"])
        if not registry_allowed(ref):
            raise oci.BuildError(f"registry {ref.registry} is not one this cloud builds from "
                                 "([template_builds] allowed_registries)")
        if not c.kernel_image_id:
            raise oci.BuildError("this cloud's template builds are not set up (no kernel image; [template_builds] "
                                 "kernel_image_id)")
        pathlib.Path(c.work_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
        if work.exists():
            shutil.rmtree(work)
        log(f"build of {ref} for project {b['project_id']}")
        r = _run_child(ctx, bid, b["image"], auth, work, log, cancelled, deadline)
        rootfs = pathlib.Path(r["rootfs"])
        if rootfs.parent != work or not rootfs.is_file():
            raise oci.BuildError(INTERNAL, f"the child named {rootfs!r}")
        with open(c.guest_agent_path, "rb") as f:
            guest_sha = hashlib.sha256(f.read()).hexdigest()
        step("uploading")
        from sandredu.common import glance

        t0 = time.monotonic()
        # the service project's image, not the tenant's: a tenant who owned it could protect it in Glance, so that
        # the template's delete left it while the template no longer counted in the project's cap (the review of
        # the review's fixes, finding 2); the project is a property, for operators
        meta = glance.upload(str(rootfs), f"sandredu-template-{b['name']}"[:255], None,
                             properties={"sandredu_build": bid, "sandredu_source": str(ref)[:255],
                                         "sandredu_source_digest": str(r["digest"]),
                                         "sandredu_project": str(b["project_id"])})
        uploaded = meta["id"]
        # recorded at once: a conductor that dies from here on has its image deleted at its restart (finding 5)
        db.template_build_update(ctx, bid, {"rootfs_image_id": uploaded},
                                 log=f"uploaded to Glance as the project's private image {uploaded} "
                                     f"({r['rootfs_bytes']} bytes) in {time.monotonic() - t0:.1f} s\n")
        step("registering")
        from sandredu.api.app import DEFAULT_BOOT_ARGS

        # the size the project's cap counts: Glance's count of what it stored, or the child's when larger (the child
        # reads untrusted images: its own report alone is not the count)
        rootfs_bytes = max(int(r["rootfs_bytes"]), int(meta.get("size") or 0))
        # the caps again, with this one: a build that raced another past the API's check, or one that would end
        # over the project's room, fails here and its image goes (the review of the review's fixes, finding 4)
        short = built_room_short(ctx, b["project_id"], add_count=1, add_bytes=rootfs_bytes)
        if short:
            raise oci.BuildError(f"the template would put the project over its cap: {short}")
        params = b.get("params") or {}
        try:
            t = db.template_create(sctx.RequestContext(project_id=b["project_id"], user_id=b.get("user_id")), {
                "name": b["name"], "project_id": b["project_id"], "visibility": "private", "engine": c.engine,
                "rootfs_image_id": uploaded, "kernel_image_id": c.kernel_image_id, "local_path": None,
                "boot_args": DEFAULT_BOOT_ARGS, "warmup": None, "vcpus": int(params.get("vcpus") or
                                                                            CONF.seam.default_vcpus),
                "memory_mb": int(params.get("memory_mb") or CONF.seam.default_memory_mb),
                "disk_gb": int(params.get("disk_gb") or CONF.seam.default_disk_gb), "status": "active",
                # the root filesystem's size kept with the template, which the project's cap counts: the build's
                # row can be forgotten (redu's review of 892a71a, item 1)
                "extra": {"source": {"image": str(ref), "digest": r["digest"], "build": bid,
                                     "guest_agent_sha256": guest_sha, "rootfs_bytes": rootfs_bytes}}})
        except db_exc.DBDuplicateEntry:
            raise oci.BuildError(f"a template named {b['name']} was made meanwhile; the build's image is deleted")
        template_id = t["id"]
        db.template_build_update(ctx, bid, {
            "status": "done", "template_id": t["id"], "rootfs_image_id": uploaded, "digest": r["digest"],
            "finished_at": _now(),
            "sizes": {"download_bytes": r["download_bytes"], "unpacked_bytes": r["unpacked_bytes"],
                      "rootfs_bytes": r["rootfs_bytes"], "files": r["files"], "skipped": r["skipped"]}},
            log=f"done: template {t['id']} ({b['name']})\n")
        LOG.info("template build %s done: template %s from %s (%s)", bid, t["id"], ref, r["digest"])
    except oci.BuildError as e:
        failed = e.reason
        LOG.warning("template build %s failed: %s; %r", bid, e.reason, e.detail)
    except Exception as e:  # noqa: BLE001
        failed = INTERNAL
        LOG.exception("template build %s failed: %s", bid, type(e).__name__)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if failed is not None:
            if template_id is not None:
                # registered, then failed (its last write): the template must not stay on an image deleted here
                # (finding 7)
                try:
                    db.template_delete(ctx, template_id)
                except Exception:  # noqa: BLE001
                    LOG.warning("template build %s: its template %s could not be removed", bid, template_id,
                                exc_info=True)
            if uploaded is not None:
                from sandredu.common import glance

                if not glance.delete(uploaded):
                    LOG.warning("template build %s: its image %s could not be deleted from Glance", bid, uploaded)
            db.template_build_update(ctx, bid, {"status": "failed", "error": failed[:255], "finished_at": _now()},
                                     log=f"failed: {failed}\n")
        _forget_old(ctx, b["project_id"])
    return db.template_build_get(ctx, bid)


def auth_hosts() -> dict[str, str]:
    """[template_builds] auth_hosts as {registry host: login host}, hosts without ports (the realm check compares
    hosts): `registry=login` pairs, a malformed one ignored."""
    out: dict[str, str] = {}
    import urllib.parse

    for pair in CONF.template_builds.auth_hosts or []:
        reg, sep, login = str(pair).partition("=")
        try:
            host = urllib.parse.urlsplit(f"https://{reg.strip()}").hostname if reg.strip() else None
        except ValueError:
            host = None
        login = login.strip().lower()
        if sep and host and login:
            out[host.lower()] = login
        else:
            LOG.warning("[template_builds] auth_hosts: %r is not registry=login; ignored", pair)
    return out


def built_room(ctx, project_id: str) -> tuple[int, int]:
    """(templates, bytes) of the project's active templates built from images, each at the size its build recorded
    in it (redu's review of 892a71a, item 1: a build's row goes when it is forgotten). A template from before the size
    was recorded counts its build's row while it is there, else the most a build may be."""
    built = [t for t in db.template_list(ctx, project_id=project_id)
             if t.get("project_id") == project_id and t.get("status") == "active"
             and ((t.get("extra") or {}).get("source") or {}).get("build")]
    rows = {b["id"]: b for b in db.template_build_list(ctx, project_id)}
    used = 0
    for t in built:
        src = (t.get("extra") or {}).get("source") or {}
        size = src.get("rootfs_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            row = rows.get(src.get("build"))
            size = max(0, int(((row or {}).get("sizes") or {}).get("rootfs_bytes") or 0)) if row is not None else \
                CONF.template_builds.max_rootfs_gb * 1024 ** 3
        used += size
    return len(built), used


def built_room_short(ctx, project_id: str, add_count: int = 0, add_bytes: int = 0) -> Optional[str]:
    """Why the project has no room for `add_count` more built templates of `add_bytes` in all, or None. With nothing
    to add: whether it is at a cap now (the API's check before a build starts)."""
    c = CONF.template_builds
    n, used = built_room(ctx, project_id)
    if (n + add_count > c.max_templates_per_project) if add_count else n >= c.max_templates_per_project:
        return (f"the project has {n} templates built from images ([template_builds] max_templates_per_project); "
                "delete one first")
    cap = c.max_gb_per_project * 1024 ** 3
    if (used + add_bytes > cap) if add_count else used >= cap:
        return (f"the project's templates built from images hold {used // 1024 ** 3} GiB ([template_builds] "
                "max_gb_per_project); delete one first")
    return None


def _forget_old(ctx, project_id: str) -> None:
    try:
        done = [x for x in db.template_build_list(ctx, project_id) if x["status"] in ("done", "failed")]
        for x in done[:max(0, len(done) - CONF.template_builds.keep_per_project)]:
            db.template_build_delete(ctx, x["id"])
    except Exception:  # noqa: BLE001
        LOG.warning("could not forget old template builds of %s", project_id, exc_info=True)

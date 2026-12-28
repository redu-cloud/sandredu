"""Templates on a host: local files (from Glance or pre-seeded) and per-shape snapshots built from them.

Layout under [DEFAULT] state_path:
    images/<glance image id>/{rootfs.ext4 | vmlinux}     one copy per Glance image, shared by the templates using it
    images/scratch-<size>M.ext4                          one sparse scratch disk image for all templates
    snapshots/<template id>-<vcpus>c<memory>m-<net|nonet>-<host fingerprint>/{vmstate, mem, rootfs.ext4, ...}

Both live on local disk (proposal P5: a shared store such as Ceph may sit behind a slow link; restores must not cross it).
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import time
import subprocess
import threading
from typing import Any, Callable, Optional

from oslo_log import log as logging

from sandredu.engines import base

LOG = logging.getLogger(__name__)


class TemplateStore:
    def __init__(self, state_path: str, glance_download: Optional[Callable[[str, pathlib.Path], None]] = None):
        self.root = pathlib.Path(state_path)
        self.tdir = self.root / "templates"     # before 2026-11-07 03:5x: files per template id (pruned)
        self.idir = self.root / "images"        # files per Glance image id, shared by templates using the image
        self.sdir = self.root / "snapshots"
        for d in (self.tdir, self.idir, self.sdir):
            d.mkdir(parents=True, exist_ok=True)
        self.glance_download = glance_download
        self._locks: dict[str, threading.Lock] = {}
        self._mutex = threading.Lock()

    def _lock(self, key: str) -> threading.Lock:
        with self._mutex:
            return self._locks.setdefault(key, threading.Lock())

    def _image(self, image_id: str, name: str) -> pathlib.Path:
        """One local copy per Glance image, downloaded once, whatever number of templates use it (measured: every
        new template re-downloaded the same 1.8 GB rootfs when files were kept per template, RUNLOG 03:47)."""
        d = self.idir / image_id
        with self._lock("img-" + image_id):
            if not (d / name).exists():
                if self.glance_download is None:
                    raise base.EngineError(f"image {image_id}: no Glance access")
                d.mkdir(parents=True, exist_ok=True)
                tmp = d / (name + ".part")
                self.glance_download(image_id, tmp)
                os.replace(tmp, d / name)
        return d / name

    def image_of(self, path: pathlib.Path) -> Optional[str]:
        """The Glance image a snapshot's root filesystem is a link to, while its file is still here."""
        st = path.stat()
        for f in self.idir.glob("*/rootfs.ext4"):
            try:
                s = f.stat()
            except OSError:
                continue
            if (s.st_dev, s.st_ino) == (st.st_dev, st.st_ino):
                return f.parent.name
        return None

    def link_image(self, image_id: str, path: pathlib.Path) -> bool:
        """This host's copy of a Glance image's root filesystem linked at `path`, downloaded first when it has none; False
        when it cannot (the image is gone from Glance)."""
        if not re.fullmatch(r"[0-9a-f-]{36}", image_id):
            return False
        try:
            os.link(self._image(image_id, "rootfs.ext4"), path)
            return True
        except Exception as e:  # noqa: BLE001 - the snapshot's host sends its own then
            LOG.info("image %s could not be linked for a snapshot's copy: %s", image_id, e)
            return False

    def _scratch(self, size_mb: int = 4096) -> pathlib.Path:
        """Pre-formatted empty scratch disk, the same for every template (each clone gets a sparse copy)."""
        p = self.idir / f"scratch-{size_mb}M.ext4"
        with self._lock("scratch"):
            if not p.exists():
                tmp = self.idir / f"scratch-{size_mb}M.ext4.part"
                subprocess.run(["mkfs.ext4", "-q", "-F", "-L", "sandredu-scratch", str(tmp), f"{size_mb}M"],
                               check=True)
                os.replace(tmp, p)
        return p

    def files(self, template: dict[str, Any]) -> base.TemplateArtifacts:
        """Make sure the template's files are on local disk; return them."""
        tid = template["id"]
        if template.get("local_path"):
            d = pathlib.Path(template["local_path"])
            kernel, rootfs, scratch = d / "vmlinux", d / "rootfs.ext4", d / "scratch.ext4"
        else:
            for key in ("rootfs_image_id", "kernel_image_id"):
                if not template.get(key):
                    raise base.EngineError(f"template {tid}: no {key} and no local file")
            rootfs = self._image(template["rootfs_image_id"], "rootfs.ext4")
            kernel = self._image(template["kernel_image_id"], "vmlinux")
            scratch = self._scratch()
        return base.TemplateArtifacts(
            name=template.get("name", tid), kernel=kernel, rootfs=rootfs, scratch=scratch,
            boot_args=template.get("boot_args") or "",
            vcpus=template.get("vcpus", 1), memory_mb=template.get("memory_mb", 512))

    def snapshot_key(self, template: dict[str, Any], vcpus: int, memory_mb: int, network: bool, fp: str,
                     layout: str = "", elastic: Optional[dict[str, int]] = None) -> str:
        """Short directory name (Unix socket paths inside it must stay under 108 bytes). `layout`: what the engine
        puts in a snapshot beyond these (Firecracker's volume slots); unchanged keys for engines without one.
        `elastic`: the template's range (docs/elastic.md), which the snapshot's VM boots with; unchanged keys
        without one."""
        import hashlib
        # the images' generation (sandredu-manage template set-image): a template whose root filesystem was replaced
        # gets new snapshots; unchanged keys for a template whose images never were
        gen = (template.get("extra") or {}).get("image_generation") if isinstance(template.get("extra"), dict) \
            else None
        full = f"{template['id']}-{vcpus}c{memory_mb}m-{'net' if network else 'nonet'}-{fp}" + \
            (f"-{layout}" if layout else "") + \
            (f"-e{elastic['max_vcpus']}c{elastic['min_memory_mb']}-{elastic['max_memory_mb']}m" if elastic else "") + \
            (f"-g{gen}" if gen else "")
        return f"{template['id'][:8]}-{vcpus}c{memory_mb}m-{'n' if network else 'x'}-" \
               f"{hashlib.sha256(full.encode()).hexdigest()[:10]}"

    def snapshot(self, engine: base.Engine, template: dict[str, Any], vcpus: int, memory_mb: int, network: bool,
                 tap_setup: Optional[Callable[[str], Any]] = None) -> base.Snapshot:
        """Return the snapshot for this shape, building it first if needed (one build per key at a time)."""
        fp = engine.host_fingerprint()
        el = None
        if engine.capabilities().resize:          # the API refuses an elastic template for other engines
            try:
                el = base.elastic_range(template.get("extra"), vcpus, memory_mb)
            except ValueError as e:
                raise base.EngineError(f"template {template['id']} at {vcpus} vCPUs and {memory_mb} MiB: {e}")
        key = self.snapshot_key(template, vcpus, memory_mb, network, fp, layout=engine.layout(), elastic=el)
        d = self.sdir / key
        with self._lock("snap-" + key):
            if (d / "snapshot.json").exists():
                self._touch(d)
                return base.load_snapshot(d)
            arts = self.files(template)
            arts.vcpus, arts.memory_mb, arts.network = vcpus, memory_mb, network
            if el:
                arts.extra["elastic"] = el
            warm = template.get("warmup") or []

            def warmup(guest) -> None:
                for argv in warm:
                    r = guest.exec(list(argv), timeout_ms=120000)
                    if r.get("exit_code") != 0:
                        raise base.EngineError(f"warm-up {argv} failed: {r.get('stderr', b'')[:300]!r}")

            tmp = self.sdir / (key + ".building")
            if tmp.exists():
                shutil.rmtree(tmp)
            LOG.info("building snapshot %s", key)
            ctx = tap_setup(key) if (network and tap_setup) else None
            if ctx is not None:
                arts.extra["netns"] = ctx.netns
            try:
                engine.build_snapshot(arts, tmp, warmup=warmup)     # read back from its final directory below
            finally:
                if ctx is not None:
                    ctx.close()
            (tmp / "template_id").write_text(template["id"])   # lets prune() tell whose snapshot this is
            os.replace(tmp, d)
            self._touch(d)
            return base.load_snapshot(d)

    @staticmethod
    def _touch(d: pathlib.Path) -> None:
        """Mark a snapshot as used now (prune() keeps snapshots used within unused_s)."""
        try:
            (d / "last_used").write_text(str(int(time.time())))
        except OSError:
            pass

    def prune(self, active_ids: set[str], in_use: set[str], fingerprints: set[str],
              min_age_s: float = 600.0, active_images: Optional[set[str]] = None,
              unused_s: Optional[float] = None) -> dict[str, int]:
        """Delete local files of templates that no longer exist, and snapshots of such templates or of an engine
        version / CPU this host no longer has (their fingerprint is not current). Never touches a snapshot a live
        sandbox was started from, or anything younger than min_age_s (a template created while the list of
        active templates was being computed)."""
        import time as _time

        now = _time.time()
        removed = {"templates": 0, "snapshots": 0, "images": 0}

        def old(p: pathlib.Path) -> bool:
            try:
                return now - p.stat().st_mtime > min_age_s
            except FileNotFoundError:
                return False

        for d in list(self.tdir.iterdir()):
            # the per-template layout is no longer written; snapshots keep their own hardlinks to the rootfs, so
            # these copies go once they are old enough (a template's dir stays while the old layout is in use)
            if d.is_dir() and (d.name not in active_ids or active_images is not None) and old(d):
                with self._lock("tpl-" + d.name):
                    shutil.rmtree(d, ignore_errors=True)
                removed["templates"] += 1
        if active_images is not None:
            for d in list(self.idir.iterdir()):
                if d.is_dir() and d.name not in active_images and old(d):
                    with self._lock("img-" + d.name):
                        shutil.rmtree(d, ignore_errors=True)
                    removed["images"] += 1
        prefixes = {t[:8] for t in active_ids}
        for d in list(self.sdir.iterdir()):
            if not d.is_dir() or str(d) in in_use or not old(d):
                continue
            if d.name.endswith(".building"):
                stale = True                      # a build that died; a live build is younger than min_age_s
            else:
                tid_file = d / "template_id"
                tid = tid_file.read_text().strip() if tid_file.exists() else None
                alive = (tid in active_ids) if tid else (d.name[:8] in prefixes)
                try:
                    fp = json.loads((d / "snapshot.json").read_text()).get("host_fingerprint")
                except (OSError, ValueError):
                    fp = None
                stale = not alive or (fp is not None and fingerprints and fp not in fingerprints)
                if not stale and unused_s:
                    # a shape nobody has started for unused_s (a one-off size); warm VMs of a shape in use keep
                    # touching it, and live sandboxes protect it through in_use
                    try:
                        last = float((d / "last_used").read_text().strip())
                    except (OSError, ValueError):
                        last = d.stat().st_mtime
                    stale = now - last > unused_s
            if stale:
                with self._lock("snap-" + d.name):
                    shutil.rmtree(d, ignore_errors=True)
                removed["snapshots"] += 1
        return removed

    def list_snapshots(self) -> dict[str, Any]:
        return {p.name: True for p in self.sdir.iterdir() if (p / "snapshot.json").exists()}

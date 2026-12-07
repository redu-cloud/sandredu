"""A template's root filesystem from a container image (docs/oci-templates.md): the steps, their limits and their log.

`Builder.rootfs()` pulls (or reads) the image, computes its final tree, adds what a sandbox needs (the guest agent as
/sbin/sandredu-guest, the image's env, the names and resolver a sandbox uses, the overlay's mount points) and makes
`rootfs.ext4` with `ociwrite.py` under fakeroot. The conductor's build (`run_build`) then uploads it to Glance as the
project's private image and registers the template; `sandredu-manage template build-oci` stops at the file.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import time
from typing import Any, Callable, Optional

from sandredu.templates import oci
from sandredu.templates.oci import BuildError, Entry, Limits

SANDBOX_DIRS = ("overlay", "newroot", "lower", "root", "dev", "proc", "sys", "run", "tmp")
HOSTS = b"127.0.0.1 localhost\n127.0.1.1 sandbox\n::1 localhost ip6-localhost ip6-loopback\n"
RESOLV = b"nameserver 169.254.0.1\n"


@dataclasses.dataclass
class Result:
    rootfs: pathlib.Path
    digest: str
    config: dict[str, Any]
    download_bytes: int
    unpacked_bytes: int
    rootfs_bytes: int
    files: int
    skipped: dict[str, int]


def _tool(name: str) -> str:
    path = shutil.which(name, path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin:/bin")
    if not path:
        raise BuildError(f"this builder lacks {name} (e2fsprogs and fakeroot are needed)")
    return path


def image_env_files(env: list[str]) -> list[tuple[str, bytes]]:
    """The image's env as the guest agent reads it (/etc/sandredu/image.env: KEY=VALUE lines) and as login shells
    read it (/etc/profile.d/00-sandredu-image-env.sh, after /etc/profile reset PATH)."""
    import shlex

    plain = "".join(f"{e}\n" for e in env).encode()
    sh = "# the container image's env (sandredu template build)\n" + "".join(
        f"export {e.split('=', 1)[0]}={shlex.quote(e.split('=', 1)[1])}\n" for e in env)
    return [("etc/sandredu/image.env", plain), ("etc/profile.d/00-sandredu-image-env.sh", sh.encode())]


class Builder:
    def __init__(self, work_dir: pathlib.Path, guest_agent: str, limits: Optional[Limits] = None,
                 max_rootfs_gb: int = 20, log: Callable[[str], None] = print,
                 cancelled: Callable[[], bool] = lambda: False, python: Optional[str] = None):
        self.work = pathlib.Path(work_dir)
        self.guest_agent = guest_agent
        self.limits = limits or Limits()
        self.max_rootfs_gb = max_rootfs_gb
        self.log = log
        self.cancelled = cancelled
        self.python = python or sys.executable

    def _check(self) -> None:
        if self.cancelled():
            raise BuildError("the build was cancelled")

    def rootfs(self, source: Any, on_step: Callable[[str], None] = lambda s: None) -> Result:
        """Everything up to rootfs.ext4 in the work directory. The work directory must not exist; the caller removes
        it afterwards (success or failure)."""
        if not os.path.isfile(self.guest_agent) or not os.access(self.guest_agent, os.R_OK):
            raise BuildError("this cloud's template builds are not set up (no guest agent; [template_builds] "
                             "guest_agent_path)", self.guest_agent)
        self.work.mkdir(mode=0o700, parents=False)
        on_step("pulling")
        manifest, digest = source.manifest()
        layers = manifest["layers"]
        if len(layers) > self.limits.max_layers:
            raise BuildError(f"the image has {len(layers)} layers; this cloud builds at most "
                             f"{self.limits.max_layers} ([template_builds] max_layers)")
        declared = sum(int(x.get("size") or 0) for x in layers)
        if declared > self.limits.max_download_bytes:
            raise BuildError("the image's layers are larger than this cloud builds ([template_builds] "
                             "max_download_bytes)", f"{declared} bytes")
        self.log(f"manifest {digest}: {len(layers)} layers, {declared} bytes to download")
        config = oci.image_config(source.blob_json(manifest["config"], "config"))
        self.log(f"image config: {len(config['env'])} env variables, working dir {config['working_dir']!r}, "
                 f"user {config['user']!r} (commands in a sandbox run as root from /root)")
        budget = [self.limits.max_download_bytes]
        paths = []
        (self.work / "layers").mkdir(mode=0o700)
        for i, desc in enumerate(layers):
            self._check()
            p = self.work / "layers" / f"{i}.tar"
            t0 = time.monotonic()
            with open(p, "wb") as f:
                n = source.blob_to(desc, f, budget)
            paths.append((str(p), desc["mediaType"] in oci.LAYER_GZIP))
            self.log(f"layer {i + 1}/{len(layers)} {desc['digest'][:19]}: {n} bytes in "
                     f"{time.monotonic() - t0:.1f} s")
        download = self.limits.max_download_bytes - budget[0]
        on_step("unpacking")
        tree = oci.Tree(self.limits)
        read_budget = [self.limits.max_read_bytes]
        for i, (path, gz) in enumerate(paths):
            self._check()
            try:
                with oci.open_layer(path, oci.LAYER_GZIP[0] if gz else oci.LAYER_TAR[0], read_budget) as tf:
                    tree.apply_layer(tf, i)
            except (tarfile.TarError, EOFError, OSError, ValueError) as e:
                raise BuildError(f"layer {i + 1} is not a valid tar archive", f"{type(e).__name__}: {e}")
        tree.check_links()
        self.log(f"final tree: {len(tree.entries)} entries, {tree.unpacked} bytes in files; not made: "
                 f"{tree.skipped['device']} device nodes, {tree.skipped['fifo']} FIFOs, "
                 f"{tree.skipped['other']} others")
        unpacked = tree.unpacked
        on_step("building")
        self._sandbox_parts(tree, config)
        files = len(tree.entries)
        size_mb = int((tree.unpacked * 1.25 + files * 4096) / (1024 * 1024)) + 512
        if size_mb > self.max_rootfs_gb * 1024:
            raise BuildError(f"the root filesystem would be larger than {self.max_rootfs_gb} GiB ([template_builds] "
                             "max_rootfs_gb)", f"{size_mb} MiB")
        plan = self.work / "plan.jsonl"
        with open(plan, "w") as f:
            for rec in tree.plan():
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        root = self.work / "root"
        root.mkdir(mode=0o700)
        image = self.work / "rootfs.ext4"
        spec = {"root": str(root), "plan": str(plan), "layers": [{"path": p, "gzip": gz} for p, gz in paths],
                "max_read_bytes": self.limits.max_read_bytes,
                "mkfs": {"mke2fs": _tool("mke2fs"), "image": str(image), "size_mb": size_mb,
                         "inodes": int(files * 1.2) + 4096, "label": "sandredu-root"}}
        (self.work / "spec.json").write_text(json.dumps(spec))
        writer = pathlib.Path(oci.__file__).with_name("ociwrite.py")
        t0 = time.monotonic()
        p = subprocess.run([_tool("fakeroot"), "--", self.python, "-I", str(writer), str(self.work / "spec.json")],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=7200,
                           start_new_session=True,
                           # fakeroot records owners only, never tries the real chown (a builder run as root would
                           # make them real on the host's disk; review of 0998aab, finding 9)
                           env={"PATH": os.environ.get("PATH", "/usr/bin:/bin") + ":/usr/sbin:/sbin", "LANG": "C.UTF-8",
                                "FAKEROOTDONTTRYCHOWN": "1"})
        if p.returncode != 0:
            raise BuildError("writing the root filesystem failed", p.stderr.decode(errors="replace")[-2000:])
        self.log(f"root filesystem written in {time.monotonic() - t0:.1f} s: {p.stdout.decode().strip()}")
        shutil.rmtree(root, ignore_errors=True)
        self._shrink(image)
        for path, _ in paths:
            os.unlink(path)
        return Result(image, digest, config, download, unpacked, image.stat().st_size, files, dict(tree.skipped))

    def _sandbox_parts(self, tree: oci.Tree, config: dict[str, Any]) -> None:
        """What every sandbox's root filesystem has (as scripts/build-template.sh adds it): the guest agent as init,
        the overlay's mount points, the host name, hosts and resolver files, and the image's env."""
        now = int(time.time())
        for d in SANDBOX_DIRS:
            path = tree.resolve(d, final=True)
            e = tree.entries.get(path)
            if e is None or e.kind != "dir":
                tree._parent_dirs(path, -2)
                tree._add(path, Entry("dir", 0o1777 if d == "tmp" else 0o755, 0, 0, now, layer=-2))
        extras = [("sbin/sandredu-guest", None, 0o755), ("etc/hostname", b"sandbox\n", 0o644),
                  ("etc/hosts", HOSTS, 0o644), ("etc/resolv.conf", RESOLV, 0o644)]
        extras += [(p, data, 0o644) for p, data in image_env_files(config["env"])]
        for rel, data, mode in extras:
            parent, name = os.path.split(rel)
            parent = tree.resolve(parent, final=True)
            path = f"{parent}/{name}" if parent else name
            tree._parent_dirs(path, -2)
            pe = tree.entries.get(parent)
            if pe is not None and pe.kind != "dir":
                raise BuildError(f"the image's /{parent} is not a directory", rel)
            e = Entry("file", mode, 0, 0, now, size=len(data) if data is not None else
                      os.path.getsize(self.guest_agent), layer=-2)
            tree._add(path, e)
            e.target = "src:" + self.guest_agent if data is None else "data:" + base64.b64encode(data).decode()

    def _shrink(self, image: pathlib.Path) -> None:
        """The filesystem shrunk to what it holds (a sandbox's root is read-only; its writes go to its scratch disk):
        what Glance stores and every host keeps."""
        for argv in ([_tool("e2fsck"), "-f", "-p", str(image)], [_tool("resize2fs"), "-M", str(image)]):
            p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=3600)
            if p.returncode not in (0, 1) if argv[0].endswith("e2fsck") else p.returncode != 0:
                raise BuildError("the root filesystem did not check out", p.stderr.decode(errors="replace")[-1000:])
        self.log(f"root filesystem shrunk to {image.stat().st_size} bytes")

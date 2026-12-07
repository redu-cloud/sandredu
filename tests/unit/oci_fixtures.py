"""Container images made here, layer by layer, for the template build tests (docs/oci-templates.md): no download."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from typing import Any, Optional


def member(name: str, kind: str = "file", data: bytes = b"", mode: Optional[int] = None, uid: int = 0, gid: int = 0,
           target: str = "") -> tuple[tarfile.TarInfo, Optional[bytes]]:
    ti = tarfile.TarInfo(name)
    ti.uid, ti.gid, ti.mtime = uid, gid, 1700000000
    if kind == "file":
        ti.type, ti.size, ti.mode = tarfile.REGTYPE, len(data), 0o644 if mode is None else mode
        return ti, data
    ti.mode = {"dir": 0o755, "symlink": 0o777, "hardlink": 0o644, "chr": 0o600, "fifo": 0o644}[kind] \
        if mode is None else mode
    ti.type = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE,
               "chr": tarfile.CHRTYPE, "fifo": tarfile.FIFOTYPE}[kind]
    ti.linkname = target
    return ti, None


def layer(members: list, compress: bool = True) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for ti, data in members:
            tf.addfile(ti, io.BytesIO(data) if data is not None else None)
    raw = buf.getvalue()
    return gzip.compress(raw, mtime=0) if compress else raw


def _digest(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


def image(layers: list[bytes], env: Optional[list[str]] = None, compress: bool = True,
          media_override: Optional[str] = None) -> dict[str, Any]:
    """The blobs and the manifest of an image: {"manifest": bytes, "digest", "blobs": {digest: bytes}}."""
    config = json.dumps({"architecture": "amd64", "os": "linux",
                         "config": {"Env": env or ["PATH=/usr/local/bin:/usr/bin:/bin"], "WorkingDir": "/app",
                                    "Cmd": ["python3"]}}).encode()
    blobs = {_digest(config): config}
    descs = []
    for lb in layers:
        blobs[_digest(lb)] = lb
        media = media_override or ("application/vnd.oci.image.layer.v1.tar+gzip" if compress
                                   else "application/vnd.oci.image.layer.v1.tar")
        descs.append({"mediaType": media, "digest": _digest(lb), "size": len(lb)})
    manifest = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                           "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                                      "digest": _digest(config), "size": len(config)},
                           "layers": descs}).encode()
    blobs[_digest(manifest)] = manifest
    return {"manifest": manifest, "digest": _digest(manifest), "blobs": blobs}


def oci_archive(img: dict[str, Any], path: str) -> str:
    index = json.dumps({"schemaVersion": 2, "manifests": [{
        "mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": img["digest"],
        "size": len(img["manifest"]), "platform": {"os": "linux", "architecture": "amd64"}}]}).encode()
    with tarfile.open(path, "w") as tf:
        for name, data in [("oci-layout", b'{"imageLayoutVersion": "1.0.0"}'), ("index.json", index)] + \
                [(f"blobs/sha256/{d.split(':')[1]}", b) for d, b in img["blobs"].items()]:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return path


def tricky_image(canary: str) -> dict[str, Any]:
    """An image that tries every way out of its tree: a link to the host's `canary` directory and a file written
    through it, an absolute link and a relative one climbing out, a file under a link to a parent, a whiteout of a
    link's target, a device node; and what a real image has: merged /usr links, a setuid binary, files of another
    owner, a hard link, an opaque directory, a whiteout."""
    l1 = layer([
        member("usr", "dir"), member("usr/bin", "dir"), member("usr/lib", "dir"), member("usr/sbin", "dir"),
        member("bin", "symlink", target="usr/bin"), member("lib", "symlink", target="usr/lib"),
        member("sbin", "symlink", target="usr/sbin"),
        member("usr/bin/sh", data=b"#!fake shell\n", mode=0o755),
        member("usr/bin/su", data=b"setuid\n", mode=0o4755),
        member("usr/bin/su-hard", "hardlink", target="usr/bin/su"),
        member("etc", "dir"), member("etc/passwd", data=b"root:x:0:0::/root:/bin/sh\n"),
        member("etc/resolv.conf", "symlink", target="/run/systemd/resolve/stub-resolv.conf"),
        member("home", "dir"), member("home/app", "dir", uid=1000, gid=1000),
        member("home/app/data.txt", data=b"owned by app\n", uid=1000, gid=1000, mode=0o600),
        member("escape", "symlink", target=canary),
        member("escape/pwned.txt", data=b"written through a link\n"),
        member("up", "symlink", target="../../../../../../" + canary.lstrip("/")),
        member("up/pwned2.txt", data=b"written through a climbing link\n"),
        member("dev", "dir"), member("dev/sda", "chr"), member("var", "dir"), member("var/cache", "dir"),
        member("var/cache/old.bin", data=b"old"), member("var/log", "dir"), member("var/log/a.log", data=b"a"),
        member("lib/libc.so.6", data=b"\x7fELF lib\n", mode=0o755),
    ])
    l2 = layer([
        member("var/cache", "dir"), member("var/cache/.wh..wh..opq", data=b""),
        member("var/cache/new.bin", data=b"new"),
        member("var/log/.wh.a.log", data=b""),
        member("etc/hostname", data=b"from-the-image\n"),
        member("usr/bin/python3", data=b"#!fake python\n", mode=0o755),
    ])
    return image([l1, l2], env=["PATH=/opt/conda/bin:/usr/local/bin:/usr/bin:/bin", "PYTHON_VERSION=3.12.7",
                                "BAD\nNAME=x", "WITH SPACE=1"])

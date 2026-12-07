"""Write an image's final tree into an empty directory and make the root filesystem from it (docs/oci-templates.md).

Run by the builder as `fakeroot -- python3 -I ociwrite.py <spec.json>`: only the standard library, so `-I` keeps the
environment's Python paths out, and owners and modes (setuid bits too) are recorded by fakeroot, which `mke2fs -d`
reads them from, so nothing here needs root. Nothing in the image is executed.

No link of the image is ever followed on the host: every directory is opened component by component from the root's
descriptor with O_NOFOLLOW | O_DIRECTORY, every file is created with O_CREAT | O_EXCL | O_NOFOLLOW, symbolic links
are made last and never opened, and hard links are made between paths of the tree, never through a link. A path
that would need to follow a link (the builder resolved every link inside the tree first) fails the build.

spec.json: {"root", "plan" (JSON lines from oci.Tree.plan), "layers": [{"path", "gzip"}], "max_read_bytes",
"mkfs": {"mke2fs", "image", "size_mb", "inodes", "label"}}. Prints one JSON line: what it wrote.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import subprocess
import sys
import tarfile

O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class Counted:
    def __init__(self, f, budget):
        self.f = f
        self.budget = budget

    def read(self, n=-1):
        data = self.f.read(n)
        self.budget[0] -= len(data)
        if self.budget[0] < 0:
            raise SystemExit("ociwrite: the layers unpack to more than max_read_bytes")
        return data


class Dirs:
    """Directory descriptors by path, opened from the root without following links, and cached. The cache is trimmed
    to MAX_OPEN (least recently used first) only between operations (`trim`), never inside one, so a descriptor a
    caller holds stays open while it uses it: an image with thousands of directories must not run out of descriptors
    (review of 0998aab, finding 13)."""

    MAX_OPEN = 128

    def __init__(self, root: str):
        import collections

        self.root = os.open(root, O_DIR)
        self.fds: "collections.OrderedDict[str, int]" = collections.OrderedDict()

    def trim(self) -> None:
        while len(self.fds) > self.MAX_OPEN:
            _, fd = self.fds.popitem(last=False)
            os.close(fd)

    def get(self, path: str) -> int:
        if not path:
            return self.root
        fd = self.fds.get(path)
        if fd is not None:
            self.fds.move_to_end(path)
            return fd
        parent, name = path.rsplit("/", 1) if "/" in path else ("", path)
        fd = os.open(name, O_DIR, dir_fd=self.get(parent))
        self.fds[path] = fd
        return fd

    def split(self, path: str) -> tuple[int, str]:
        parent, name = path.rsplit("/", 1) if "/" in path else ("", path)
        return self.get(parent), name

    def close(self) -> None:
        for fd in self.fds.values():
            os.close(fd)
        self.fds.clear()
        os.close(self.root)


def write_file(dirs: Dirs, path: str, src, size: int) -> None:
    pfd, name = dirs.split(path)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=pfd)
    try:
        left = size
        while left > 0:
            chunk = src.read(min(1024 * 1024, left))
            if not chunk:
                raise SystemExit(f"ociwrite: {path} ended before its size")
            os.write(fd, chunk) if len(chunk) < 65536 else _write_all(fd, chunk)
            left -= len(chunk)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def main(spec_path: str) -> int:
    with open(spec_path) as f:
        spec = json.load(f)
    root = spec["root"]
    if os.listdir(root):
        raise SystemExit("ociwrite: the root directory is not empty")
    files: dict[tuple[int, int], dict] = {}
    extras, links, hardlinks, recs = [], [], [], []
    with open(spec["plan"]) as f:
        for line in f:
            r = json.loads(line)
            recs.append(r)
            if r["k"] == "file":
                if "l" in r:
                    files[(r["l"], r["n"])] = r
                else:
                    extras.append(r)
            elif r["k"] == "symlink":
                links.append(r)
            elif r["k"] == "hardlink":
                hardlinks.append(r)
    dirs = Dirs(root)
    written = {"dirs": 0, "files": 0, "bytes": 0, "symlinks": 0, "hardlinks": 0}
    try:
        for r in recs:                       # the plan lists a directory before what it holds
            dirs.trim()
            if r["k"] == "dir" and r["p"]:
                pfd, name = dirs.split(r["p"])
                os.mkdir(name, 0o700, dir_fd=pfd)
                written["dirs"] += 1
        budget = [int(spec["max_read_bytes"])]
        for i, layer in enumerate(spec["layers"]):
            raw = open(layer["path"], "rb")
            stream = gzip.GzipFile(fileobj=raw) if layer["gzip"] else raw
            with tarfile.open(fileobj=Counted(stream, budget), mode="r|") as tf:
                for n, m in enumerate(tf):
                    r = files.get((i, n))
                    if r is None:
                        continue
                    if not m.isreg() or m.size != r["s"]:
                        raise SystemExit(f"ociwrite: layer {i} member {n} is not the file the plan has")
                    dirs.trim()
                    write_file(dirs, r["p"], tf.extractfile(m), r["s"])
                    written["files"] += 1
                    written["bytes"] += r["s"]
            raw.close()
        for r in extras:
            data = base64.b64decode(r["data"]) if "data" in r else None
            if data is not None:
                import io
                write_file(dirs, r["p"], io.BytesIO(data), len(data))
            else:
                with open(r["src"], "rb") as src:
                    write_file(dirs, r["p"], src, os.fstat(src.fileno()).st_size)
            written["files"] += 1
        for r in hardlinks:
            dirs.trim()
            sfd, sname = dirs.split(r["to"])
            dfd, dname = dirs.split(r["p"])
            os.link(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd, follow_symlinks=False)
            written["hardlinks"] += 1
        for r in links:
            dirs.trim()
            pfd, name = dirs.split(r["p"])
            os.symlink(r["to"], name, dir_fd=pfd)
            written["symlinks"] += 1
        # owners and modes (fakeroot records them; mke2fs reads them back), then times
        for r in recs:
            dirs.trim()
            if r["k"] == "hardlink":
                continue                     # one inode with its file: the file's record sets it
            if r["p"]:
                pfd, name = dirs.split(r["p"])
                os.chown(name, r["u"], r["g"], dir_fd=pfd, follow_symlinks=False)
            else:
                os.chown(dirs.get(""), 0, 0)
            if r["k"] == "symlink":
                continue
            fd = dirs.get(r["p"]) if r["k"] == "dir" else \
                os.open(dirs.split(r["p"])[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirs.split(r["p"])[0])
            try:
                os.fchmod(fd, r["m"] & 0o7777)
            finally:
                if r["k"] != "dir":
                    os.close(fd)
        for r in recs:
            dirs.trim()
            if r["k"] == "hardlink" or not r["p"]:
                continue
            t = int(r.get("t") or 0) * 1_000_000_000
            pfd, name = dirs.split(r["p"])
            os.utime(name, ns=(t, t), dir_fd=pfd, follow_symlinks=False)
    finally:
        dirs.close()
    mk = spec["mkfs"]
    cmd = [mk["mke2fs"], "-q", "-F", "-t", "ext4", "-L", mk["label"], "-O", "^has_journal", "-m", "0",
           "-N", str(mk["inodes"]), "-E", "root_owner=0:0", "-d", root, mk["image"], f"{mk['size_mb']}M"]
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3600)
    if p.returncode != 0:
        sys.stderr.write(p.stderr.decode(errors="replace")[-2000:])
        raise SystemExit(f"ociwrite: mke2fs failed ({p.returncode})")
    print(json.dumps(written))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))

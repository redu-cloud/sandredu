"""A sandbox's files carried from its old host to its new one (decision D26, docs/host-moves.md), over the agents'
data path with TLS only (decision D28).

The old host saves the sandbox, lists its directory in a manifest (each regular file's size, mode and data extents,
with a digest over those extents) and offers it under a one-time token the conductor gave both hosts
(MoveOffers). The new host reads the manifest and each file's data extents with Range requests (pull): it writes
them at their offsets, so holes stay holes (a scratch disk is mostly holes), checks each file's digest while it
writes, and refuses a manifest whose paths would leave its directory. Neither host signs a request for the other:
the per-host keys stay as they are (SECURITY.md, issue #11). The token is the new host's to make from its own key
(move_token); the conductor, which holds the data path secret, sends the old host only its hash, so nothing that
crosses RPC lets another reader fetch the files (review of the moves, finding 7)."""
from __future__ import annotations

import errno
import hashlib
import hmac
import http.client
import json
import os
import pathlib
import ssl
import stat
import threading
import time
import urllib.parse
from typing import Any, Optional

MANIFEST_VERSION = 1
PART_BYTES = 8 * 1024 * 1024          # one Range request at most
# an offer not taken in this time is dropped: as long as the conductor waits for a take (agent/rpcapi.py
# MOVE_TAKE_RPC_S), so a long pull never outlives its offer (review of the moves, finding 10)
OFFER_TTL_S = 3000.0
ROUTE = "/v1/move/"                   # GET <ROUTE><move id>/manifest and <ROUTE><move id>/file/<index>
_READ = 1024 * 1024


class MoveRefused(Exception):
    """A move that cannot go as asked (no TLS, no CA to check the old host, a manifest that would leave the
    directory): nothing was written."""


class MoveFailed(Exception):
    """A pull that failed half way (the old host's answer, a digest that did not match): the caller removes what was
    written."""


class TokenRefused(MoveFailed):
    """The old host answered the manifest with 404 for this token (another key's, an offer gone): nothing was written,
    so the new host may try a token from another key it holds."""


def extents(fd: int, size: int) -> list[list[int]]:
    """The data extents ([offset, length]) of an open file, found with SEEK_DATA and SEEK_HOLE; the whole file when its
    filesystem cannot say (its holes then travel as zeros)."""
    out: list[list[int]] = []
    off = 0
    try:
        while off < size:
            try:
                start = os.lseek(fd, off, os.SEEK_DATA)
            except OSError as e:
                if e.errno == errno.ENXIO:          # nothing but a hole after `off`
                    break
                raise
            end = min(os.lseek(fd, start, os.SEEK_HOLE), size)
            if end > start:
                out.append([start, end - start])
            off = end
    except OSError:
        return [[0, size]] if size else []
    return out


def _extent_header(off: int, length: int) -> bytes:
    return f"{off}:{length}\n".encode()


def digest(fd: int, exts: list[list[int]]) -> str:
    """sha256 over each extent's offset and length and its bytes, in order: what the new host computes as it writes."""
    h = hashlib.sha256()
    for off, length in exts:
        h.update(_extent_header(off, length))
        pos, left = off, length
        while left:
            chunk = os.pread(fd, min(left, _READ), pos)
            if not chunk:
                raise OSError(errno.EIO, "the file got shorter while it was read")
            h.update(chunk)
            pos += len(chunk)
            left -= len(chunk)
    return h.hexdigest()


def build_manifest(root: pathlib.Path, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Every directory, regular file and symbolic link under `root`, sorted (sockets, FIFOs and devices are left
    out), each file with its size, mode, data extents and digest. `extra`: what the new host needs besides the files
    (the owner process's configuration)."""
    root = pathlib.Path(root)
    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                # never moved: a link the new host made from a manifest could lead its later writes outside its
                # directory (review of the moves, finding 6), and a sandbox's directory holds none (sandredu makes
                # links only in OCI template builds)
                raise MoveRefused(f"the sandbox's directory holds a link, which a move does not carry: {rel}")
            elif stat.S_ISDIR(st.st_mode):
                dirs.append({"path": rel, "mode": stat.S_IMODE(st.st_mode)})
            elif stat.S_ISREG(st.st_mode):
                fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    exts = extents(fd, st.st_size)
                    files.append({"path": rel, "size": st.st_size, "mode": stat.S_IMODE(st.st_mode),
                                  "extents": exts, "digest": digest(fd, exts)})
                finally:
                    os.close(fd)
        # os.walk lists a link to a directory among dirnames: never walked into (followlinks is off)
    return {"version": MANIFEST_VERSION, "dirs": dirs, "files": files, "links": links, "extra": extra or {},
            "bytes": sum(length for f in files for _off, length in f["extents"])}


def move_token(host_key: str, move_id: str, sandbox_id: str) -> str:
    """The new host's token for a move: made from its own data path key, which only it and the conductor (from the data
    path secret) can derive."""
    return hmac.new(host_key.encode(), f"sandredu-move:{move_id}:{sandbox_id}".encode(), hashlib.sha256).hexdigest()


def token_hash(token: str) -> str:
    """What the old host is given and keeps of the token: its sha256, hex."""
    return hashlib.sha256(token.encode()).hexdigest()


def _token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class MoveOffers:
    """The old host's offers: one per move, its files read only through the manifest, under its one-time token, until
    it is taken, dropped or OFFER_TTL_S passed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._offers: dict[str, dict[str, Any]] = {}

    def offer(self, move_id: str, sandbox_id: str, token_sha256: str, root: pathlib.Path, manifest: dict[str, Any],
              ttl_s: float = OFFER_TTL_S) -> None:
        """`token_sha256`: the hex sha256 of the token the new host will show (token_hash); never the token."""
        with self._lock:
            self._offers[move_id] = {"sandbox_id": sandbox_id, "token": bytes.fromhex(token_sha256),
                                     "root": pathlib.Path(root), "manifest": manifest,
                                     "until": time.monotonic() + float(ttl_s)}

    def find(self, move_id: str, token: Optional[str]) -> Optional[dict[str, Any]]:
        """The offer of `move_id` when `token` is its token and it has not expired; None otherwise (one answer for all
        of these, so a caller learns nothing about which)."""
        if not token:
            return None
        with self._lock:
            o = self._offers.get(move_id)
            if o is not None and time.monotonic() > o["until"]:
                del self._offers[move_id]
                o = None
        if o is None or not hmac.compare_digest(o["token"], _token_hash(token)):
            return None
        return o

    def drop(self, move_id: Optional[str] = None, sandbox_id: Optional[str] = None) -> None:
        with self._lock:
            for mid in [m for m, o in self._offers.items() if m == move_id or o["sandbox_id"] == sandbox_id]:
                del self._offers[mid]

    def holds(self, sandbox_id: str) -> bool:
        with self._lock:
            return any(o["sandbox_id"] == sandbox_id for o in self._offers.values())


def read_part(offer: dict[str, Any], index: int, start: int, end: int):
    """The bytes `start` to `end` (inclusive) of the offer's file number `index`, in pieces: a generator. ValueError for
    a file or range the manifest does not have."""
    files = offer["manifest"]["files"]
    if not 0 <= index < len(files):
        raise ValueError("no such file")
    f = files[index]
    if start < 0 or end < start or end >= f["size"] or end - start + 1 > PART_BYTES:
        raise ValueError("range outside the file")
    fd = os.open(offer["root"] / f["path"], os.O_RDONLY | os.O_NOFOLLOW)
    try:
        pos = start
        while pos <= end:
            chunk = os.pread(fd, min(_READ, end + 1 - pos), pos)
            if not chunk:
                raise OSError(errno.EIO, "the file got shorter while it was read")
            yield chunk
            pos += len(chunk)
    finally:
        os.close(fd)


def _safe_rel(rel: Any) -> str:
    """A manifest path as a path inside the new directory, or MoveRefused: never absolute, never `..`, never empty."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise MoveRefused(f"the manifest names a path that is not one: {rel!r}")
    norm = os.path.normpath(rel)
    if os.path.isabs(norm) or norm == "." or norm.startswith("..") or norm != rel.rstrip("/"):
        raise MoveRefused(f"the manifest names a path outside the sandbox's directory: {rel!r}")
    return norm


def _check_manifest(m: Any) -> dict[str, Any]:
    if not isinstance(m, dict) or m.get("version") != MANIFEST_VERSION:
        raise MoveRefused("the old host's manifest is of a version this host does not know")
    for key in ("dirs", "files", "links"):
        if not isinstance(m.get(key), list):
            raise MoveRefused(f"the old host's manifest has no list of {key}")
    for d in m["dirs"]:
        _safe_rel(d.get("path"))
    for f in m["files"]:
        _safe_rel(f.get("path"))
        size = f.get("size")
        if not isinstance(size, int) or size < 0 or not isinstance(f.get("digest"), str):
            raise MoveRefused("the old host's manifest has a file without a size or a digest")
        last = 0
        for e in f.get("extents") or []:
            if (not isinstance(e, list) or len(e) != 2 or not all(isinstance(x, int) for x in e) or e[0] < last
                    or e[1] <= 0 or e[0] + e[1] > size):
                raise MoveRefused(f"the old host's manifest has extents outside {f['path']!r}")
            last = e[0] + e[1]
    if m["links"]:
        # links are never made from a manifest: chained, each could pass a check of its own text and still lead a
        # later write outside the directory (review of the moves, finding 6)
        raise MoveRefused("the old host's manifest has links, which a move does not carry")
    return m


class _Source:
    """One kept HTTPS connection to the old host's data path, its certificate checked against `ca_file`."""

    def __init__(self, base_url: str, move_id: str, token: str, ca_file: str, timeout: float):
        u = urllib.parse.urlsplit(base_url)
        if u.scheme != "https" or not u.hostname:
            raise MoveRefused("the old host's data path has no TLS: a move goes over TLS only (decision D28)")
        if not ca_file:
            raise MoveRefused("this host has no [data_path] ca_file to check the old host's certificate: a move goes "
                              "over TLS only (decision D28)")
        ctx = ssl.create_default_context(cafile=ca_file)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout, context=ctx)
        self.prefix = f"{ROUTE}{urllib.parse.quote(move_id, safe='')}/"
        self.headers = {"Authorization": f"Bearer {token}"}

    def get(self, path: str, headers: Optional[dict[str, str]] = None) -> tuple[int, bytes]:
        self.conn.request("GET", self.prefix + path, headers={**self.headers, **(headers or {})})
        r = self.conn.getresponse()
        return r.status, r.read()

    def close(self) -> None:
        self.conn.close()


def pull(base_url: str, move_id: str, token: str, dest: pathlib.Path, ca_file: str, timeout: float = 60.0,
         part_bytes: int = PART_BYTES) -> dict[str, Any]:
    """The offered sandbox directory written to `dest` (which must not exist), each file's digest checked as it is
    written: {manifest, files, bytes, took_ms}. MoveRefused before anything is written (no TLS, no CA, a manifest that
    would leave `dest`); MoveFailed or OSError after, with `dest` left for the caller to remove."""
    t0 = time.perf_counter()
    src = _Source(base_url, move_id, token, ca_file, timeout)
    try:
        status, body = src.get("manifest")
        if status == 404:
            raise TokenRefused("the old host answered the manifest with HTTP 404 (no such move for this token)")
        if status != 200:
            raise MoveFailed(f"the old host answered the manifest with HTTP {status}")
        m = _check_manifest(json.loads(body))
        dest = pathlib.Path(dest)
        dest.mkdir(mode=0o700)
        for d in m["dirs"]:
            (dest / _safe_rel(d["path"])).mkdir(mode=0o700)
        moved = 0
        for i, f in enumerate(m["files"]):
            path = dest / _safe_rel(f["path"])
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.ftruncate(fd, f["size"])
                h = hashlib.sha256()
                for off, length in f["extents"]:
                    h.update(_extent_header(off, length))
                    pos, end = off, off + length
                    while pos < end:
                        last = min(end, pos + part_bytes) - 1
                        status, data = src.get(f"file/{i}", {"Range": f"bytes={pos}-{last}"})
                        if status != 206 or len(data) != last - pos + 1:
                            raise MoveFailed(f"the old host answered a part of {f['path']} with HTTP {status} "
                                             f"({len(data)} bytes)")
                        os.pwrite(fd, data, pos)
                        h.update(data)
                        pos += len(data)
                        moved += len(data)
                if not hmac.compare_digest(h.hexdigest(), f["digest"]):
                    raise MoveFailed(f"{f['path']} did not arrive as the old host sent it (digest)")
                os.fsync(fd)
                os.fchmod(fd, int(f.get("mode") or 0o600) & 0o7777)
            finally:
                os.close(fd)
        for d in m["dirs"]:
            os.chmod(dest / _safe_rel(d["path"]), int(d.get("mode") or 0o700) & 0o7777)
        return {"manifest": m, "files": len(m["files"]), "bytes": moved,
                "took_ms": round((time.perf_counter() - t0) * 1000, 1)}
    finally:
        src.close()

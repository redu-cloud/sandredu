"""Copies of user snapshots on other hosts, made ahead of any start (docs/snapshots-any-host.md).

The snapshot's host offers its files under a one-time token (Offers), the new host fetches them (pull) over the agents'
data path port. Only over TLS: each agent makes a certificate of its own when it starts and tells the
conductor its sha256 with the offer; the conductor passes it on, and the new host talks to no other certificate. So a
deploy needs no certificates for it. The token is made from the new host's own key, and the old host is given only its hash:
nothing that crosses RPC lets another reader fetch a file.

A snapshot is a few files in one directory, named by its snapshot.json: only those travel, and none keeps a path. The
root filesystem of a template is on every host already (its Glance image), so it is linked there, not sent.
"""
from __future__ import annotations

import datetime
import errno
import hashlib
import hmac
import http.client
import json
import os
import pathlib
import re
import socket
import ssl
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Callable, Iterator, Optional

ROUTE = "/v1/snapshots/"              # GET <ROUTE><snapshot id>/manifest and <ROUTE><snapshot id>/<file name>
PART_BYTES = 8 * 1024 * 1024          # one Range request at most
OFFER_TTL_S = 7200.0
MANIFEST_MAX = 4 * 1024 * 1024
# A guest decides how its files are cut up: data in every second block of 1 GiB is 131,072 extents, each a request. So
# a hole smaller than this is sent with the data around it, and larger ones too in a file of more extents than that
FILES_MAX = 8
# The one file that may be a link to an image of the new host's own. By its name too: a link of another name could be one
# that an engine writes to when it starts the snapshot
IMAGE_FILE = "rootfs.ext4"
HOLE_MIN = 64 * 1024
EXTENTS_MAX = 4096
_READ = 1024 * 1024
_ZEROS = bytes(4096)
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
_META = "snapshot.json"


class CopyFailed(Exception):
    """A copy that could not be made; what was written of it is the caller's to remove."""


# -- TLS ----------------------------------------------------------------------------------------------------------
def own_certificate(host: str) -> tuple[ssl.SSLContext, str]:
    """A TLS context with a new key and self-signed certificate, and the certificate's sha256: kept in memory only (the
    files exist while OpenSSL reads them), new at every start of the agent."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host[:64])])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650)).sign(key, hashes.SHA256()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    with tempfile.NamedTemporaryFile(prefix="sandredu-copies-") as f:        # mode 0600
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
        f.flush()
        ctx.load_cert_chain(f.name)
    return ctx, hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


class _Pinned(http.client.HTTPSConnection):
    """HTTPS to the one certificate whose sha256 the conductor named, whatever its names or its issuer: checked before a
    byte (the token) is sent."""

    def __init__(self, url: str, cert_sha256: str, timeout: float):
        u = urllib.parse.urlsplit(url)
        if not u.hostname or not u.port:
            raise CopyFailed("the snapshot's host has no data path to fetch from")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        super().__init__(u.hostname, u.port, timeout=timeout, context=ctx)
        self._pin = cert_sha256

    def connect(self) -> None:
        super().connect()
        got = hashlib.sha256(self.sock.getpeercert(binary_form=True) or b"").hexdigest()
        if not hmac.compare_digest(got, self._pin):
            self.close()
            raise CopyFailed("the snapshot's host answered with another certificate than the one it reported")


# -- the token ----------------------------------------------------------------------------------------------------
def token(host_key: str, snapshot_id: str, nonce: str) -> str:
    """The new host's token for one copy, made from its own data path key, which only it and the conductor (from the
    data path secret) can derive."""
    return hmac.new(host_key.encode(), f"sandredu-copy:{snapshot_id}:{nonce}".encode(), hashlib.sha256).hexdigest()


def token_hash(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


# -- the snapshot's host ------------------------------------------------------------------------------------------
def _extents(fd: int, size: int) -> list[list[int]]:
    """The data extents ([offset, length]) of an open file, EXTENTS_MAX at most, some with small holes in them; the whole
    file when its filesystem cannot say."""
    out: list[list[int]] = []
    off, hole = 0, HOLE_MIN

    def add(to: list[list[int]], start: int, end: int) -> None:
        if to and start - sum(to[-1]) < hole:
            to[-1][1] = end - to[-1][0]
        else:
            to.append([start, end - start])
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
                add(out, start, end)
            off = max(end, start + 1)
            while len(out) > EXTENTS_MAX:
                hole, cut, out = hole * 4, out, []
                for a, n in cut:
                    add(out, a, a + n)
    except OSError:
        return [[0, size]] if size else []
    return out


def manifest(directory: pathlib.Path, image_of: Callable[[pathlib.Path], Optional[str]]) -> dict[str, Any]:
    """What a host needs to make the copy: the snapshot.json, and each file's size, group, mode and data extents.
    `image_of`: the Glance image a file is a link to, if any."""
    meta = json.loads((directory / _META).read_text())
    files = {}
    for name in sorted(set(meta["files"].values())):
        fd = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            files[name] = {"size": st.st_size, "mode": st.st_mode & 0o777, "gid": st.st_gid,
                           "extents": _extents(fd, st.st_size),
                           "image": image_of(directory / name) if name == IMAGE_FILE else None}
        finally:
            os.close(fd)
    return {"version": 1, "snapshot": meta, "files": files}


class Offers:
    """The snapshots other hosts may fetch from here now, each under its last token's hash until OFFER_TTL_S passed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._offers: dict[tuple[str, str], dict[str, Any]] = {}

    def add(self, snapshot_id: str, token_sha256: str, directory: pathlib.Path, files: dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            for k in [k for k, o in self._offers.items() if k[0] == snapshot_id or now > o["until"]]:
                del self._offers[k]
            self._offers[snapshot_id, token_sha256] = {"directory": directory, "manifest": files,
                                                       "until": now + OFFER_TTL_S}

    def find(self, snapshot_id: str, tok: Optional[str]) -> Optional[dict[str, Any]]:
        """None for an unknown snapshot, a wrong token and an expired one alike."""
        if not tok:
            return None
        with self._lock:
            o = self._offers.get((snapshot_id, token_hash(tok)))
        return o if o is not None and time.monotonic() <= o["until"] else None

    def drop(self, snapshot_id: str) -> None:
        with self._lock:
            for k in [k for k in self._offers if k[0] == snapshot_id]:
                del self._offers[k]


def read_part(offer: dict[str, Any], name: str, start: int, end: int) -> Iterator[bytes]:
    """The bytes `start` to `end` (inclusive) of an offered file; ValueError for what the manifest does not have."""
    f = offer["manifest"]["files"].get(name)
    if f is None or not 0 <= start <= end < f["size"] or end - start + 1 > PART_BYTES:
        raise ValueError("no such part")
    fd = os.open(offer["directory"] / name, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        while start <= end:
            chunk = os.pread(fd, min(_READ, end + 1 - start), start)
            if not chunk:
                raise OSError(errno.EIO, "the file got shorter while it was read")
            yield chunk
            start += len(chunk)
    finally:
        os.close(fd)


# -- the new host -------------------------------------------------------------------------------------------------
def _checked(m: Any) -> dict[str, Any]:
    """The manifest, or CopyFailed for one that names anything but plain files of one directory."""
    ok = isinstance(m, dict) and m.get("version") == 1 and isinstance(m.get("files"), dict) and \
        isinstance(m.get("snapshot"), dict) and isinstance(m["snapshot"].get("files"), dict)
    if not ok or len(m["files"]) > FILES_MAX or set(m["snapshot"]["files"].values()) != set(m["files"]):
        raise CopyFailed("the snapshot's host sent a manifest this one does not know")
    for name, f in m["files"].items():
        if f.get("image") is not None and not name == IMAGE_FILE == m["snapshot"]["files"].get("rootfs"):
            raise CopyFailed(f"the manifest names an image for {name!r}, which is no root filesystem")
        if not _NAME.fullmatch(name) or name == _META:
            raise CopyFailed(f"the manifest names a file that is none of a snapshot's: {name!r}")
        nums = [f.get("size"), f.get("mode"), f.get("gid")]
        last = 0
        for e in f.get("extents") or []:
            if not isinstance(e, list) or len(e) != 2 or not all(type(x) is int for x in e) or e[0] < last or e[1] <= 0:
                raise CopyFailed(f"the manifest has extents that are none, in {name}")
            last = e[0] + e[1]
        if not all(type(x) is int and x >= 0 for x in nums) or last > f["size"]:
            raise CopyFailed(f"the manifest has a size that is none, of {name}")
    return m


def longest_s(size_bytes: int, mb_s: float) -> float:
    """How long a copy may take before the conductor gives it up (the new host does a minute before)."""
    return 900 + 3 * size_bytes / (mb_s * 1e6)


def sync_dir(path: pathlib.Path) -> None:
    """The names in a directory on the disk, as os.fsync does for a file's data."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(fd: int, data: bytes, off: int) -> None:
    """`data` at `off` of a file that is all holes there: its blocks of zeros stay holes."""
    n, at = len(_ZEROS), 0
    while at < len(data):
        zeros = data[at:at + n] == _ZEROS
        end = at + n
        while end < len(data) and (data[end:end + n] == _ZEROS) == zeros:
            end += n
        while not zeros and at < min(end, len(data)):
            at += os.pwrite(fd, data[at:end], off + at)
        at = end


def pull(url: str, cert_sha256: str, snapshot_id: str, tok: str, dest: pathlib.Path,
         link_image: Callable[[str, pathlib.Path], bool], mb_s: float, room: Callable[[], int],
         max_s: float,
         stopped: Callable[[], bool] = lambda: False, timeout: float = 60.0) -> dict[str, Any]:
    """The offered snapshot written to the new directory `dest`, at `mb_s` MB a second at most: {"bytes", "took_s"}.
    `link_image(image id, path)`: links the host's own copy of a Glance image there, False when it has none. It writes
    `room()` bytes and takes `max_s` seconds at most, whatever the other host says. Raises CopyFailed or OSError, with
    `dest` left for the caller to remove. What arrives is what was sent: TLS checks it; and it is on the disk then."""
    t0 = time.monotonic()
    conn = _Pinned(url, cert_sha256, timeout)
    done = threading.Event()

    def end_late() -> None:                          # a host that sends a byte now and then would hold a read for good
        wait = max_s
        while not done.wait(wait):
            wait = 1.0
            try:
                # not SSLSocket's own shutdown: it drops TLS first, and a request then would go out in the clear
                socket.socket.shutdown(conn.sock, socket.SHUT_RDWR)
            except (OSError, TypeError):             # between two connections: None
                pass

    def check() -> None:
        if stopped():
            raise CopyFailed("stopped: the snapshot was deleted")
        if time.monotonic() - t0 > max_s:
            raise CopyFailed(f"not done in {max_s:.0f} s")

    def get(what: str, rng: str = "") -> tuple[int, bytes]:
        conn.request("GET", f"{ROUTE}{snapshot_id}/{what}",
                     headers={"Authorization": f"Bearer {tok}", **({"Range": rng} if rng else {})})
        r = conn.getresponse()
        return r.status, r.read(PART_BYTES if rng else MANIFEST_MAX)

    threading.Thread(target=end_late, daemon=True, name="copy-deadline").start()
    try:
        status, body = get("manifest")
        check()
        if status != 200:
            raise CopyFailed(f"the snapshot's host answered HTTP {status}")
        m = _checked(json.loads(body))
        dest.mkdir(mode=0o700)
        moved = unsynced = 0
        fetch = {}
        for name, f in m["files"].items():
            path = dest / name
            check()
            if isinstance(f.get("image"), str) and link_image(f["image"], path):
                if path.stat().st_size == f["size"]:
                    continue
                path.unlink()                        # an image of that id that is not this file: fetched instead
            fetch[name] = f
        need = sum(length for f in fetch.values() for _off, length in f["extents"])
        if need > room():
            raise CopyFailed(f"no room for it on this host: {need} bytes")
        for name, f in fetch.items():
            path = dest / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.ftruncate(fd, f["size"])
                for off, length in f["extents"]:
                    while length:
                        check()
                        n = min(length, PART_BYTES)
                        status, data = get(name, f"bytes={off}-{off + n - 1}")
                        check()
                        if status != 206 or len(data) != n:
                            raise CopyFailed(f"the snapshot's host answered a part of {name} with HTTP {status} "
                                             f"({len(data)} bytes)")
                        _write(fd, data, off)
                        off, length, moved, unsynced = off + n, length - n, moved + n, unsynced + n
                        if unsynced >= PART_BYTES:   # a steady write, not gigabytes at once when the kernel decides
                            os.fdatasync(fd)
                            unsynced = 0
                        time.sleep(max(0.0, moved / (mb_s * 1e6) - (time.monotonic() - t0)))
                if os.geteuid() == 0:
                    os.fchown(fd, 0, f["gid"])
                os.fchmod(fd, f["mode"] & 0o777)
                os.fsync(fd)
            finally:
                os.close(fd)
        with open(dest / _META, "x") as meta:
            meta.write(json.dumps(m["snapshot"], indent=2))
            meta.flush()
            os.fsync(meta.fileno())
        sync_dir(dest)
        return {"bytes": moved, "took_s": round(time.monotonic() - t0, 1)}
    except (http.client.HTTPException, ValueError, KeyError) as e:
        raise CopyFailed(f"{type(e).__name__}: {e}") from e
    finally:
        done.set()
        conn.close()

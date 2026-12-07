"""Container images as template sources (docs/oci-templates.md): references, the registry client, local OCI archives,
and the final file tree of an image's layers, computed without extracting anything.

Nothing here runs anything from an image. Layers are read as tar streams; paths are normalised and kept inside the
image; the tree is written to disk later by `ociwrite.py`, which follows no link on the host.
"""

from __future__ import annotations

import dataclasses
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
import posixpath
import re
import socket
import ssl
import tarfile
import urllib.parse
from typing import Any, Callable, Iterator, Optional

DOCKER_HUB = "docker.io"
DOCKER_HUB_API = "registry-1.docker.io"

MEDIA_INDEX = ("application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json")
MEDIA_MANIFEST = ("application/vnd.oci.image.manifest.v1+json",
                  "application/vnd.docker.distribution.manifest.v2+json")
LAYER_GZIP = ("application/vnd.oci.image.layer.v1.tar+gzip", "application/vnd.docker.image.rootfs.diff.tar.gzip")
LAYER_TAR = ("application/vnd.oci.image.layer.v1.tar", "application/vnd.docker.image.rootfs.diff.tar")
ACCEPT = ", ".join(MEDIA_INDEX + MEDIA_MANIFEST)
MAX_JSON = 4 * 1024 * 1024           # a manifest, an index or a config
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


class BuildError(Exception):
    """A build failed: `reason` is fixed words for the build's `error` (and the user); `detail` is for the log."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclasses.dataclass
class Limits:
    max_layers: int = 64
    max_download_bytes: int = 4 * 1024 ** 3
    max_unpacked_bytes: int = 8 * 1024 ** 3
    max_read_bytes: int = 16 * 1024 ** 3
    max_files: int = 500_000


# -- references ------------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class Reference:
    registry: str          # as written (docker.io for Docker Hub)
    repository: str
    tag: Optional[str]
    digest: Optional[str]

    @property
    def api_host(self) -> str:
        return DOCKER_HUB_API if self.registry == DOCKER_HUB else self.registry

    @property
    def ref(self) -> str:
        """The tag or digest to ask for (a digest wins)."""
        return self.digest or self.tag or "latest"

    def __str__(self) -> str:
        return f"{self.registry}/{self.repository}" + (f"@{self.digest}" if self.digest else f":{self.tag or 'latest'}")


_COMPONENT = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_HOST = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
                   r"(?::[0-9]{1,5})?")


def parse_reference(text: str) -> Reference:
    """An image reference as Docker reads it: `[registry/]repository[:tag][@sha256:digest]`. A first component with a
    dot or a port, or `localhost`, is a registry; else it is Docker Hub's, where a one-word name is under `library/`.
    Invalid: BuildError (400 at the API)."""
    if not isinstance(text, str) or not text or len(text) > 512 or text != text.strip():
        raise BuildError("the image reference is not valid")
    rest, digest = text, None
    if "@" in rest:
        rest, digest = rest.split("@", 1)
        if not DIGEST_RE.fullmatch(digest):
            raise BuildError("the image reference's digest is not sha256:<64 hex digits>")
    tag = None
    last = rest.rsplit("/", 1)[-1]
    if ":" in last:
        rest, tag = rest.rsplit(":", 1)
        if not _TAG.fullmatch(tag):
            raise BuildError("the image reference's tag is not valid")
    parts = rest.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        registry, repo_parts = parts[0], parts[1:]
        if not _HOST.fullmatch(registry):
            raise BuildError("the image reference's registry is not a host name")
    else:
        registry, repo_parts = DOCKER_HUB, parts
        if len(repo_parts) == 1:
            repo_parts = ["library"] + repo_parts
    if not repo_parts or not all(_COMPONENT.fullmatch(p) for p in repo_parts):
        raise BuildError("the image reference's repository is not valid (lowercase letters, digits, . _ -)")
    return Reference(registry.lower(), "/".join(repo_parts), tag, digest)


# -- what the builder may reach --------------------------------------------------------------------------------------

_NOT_PUBLIC = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/3", "::/96", "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64",
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8")]


def public_address(ip: str, deny: tuple = ()) -> bool:
    """Whether an address is one a tenant could reach from the internet, and outside `deny` (networks)."""
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if any(a in n for n in _NOT_PUBLIC) or any(a in n for n in deny):
        return False
    return a.is_global


# Connecting (Fetcher._tcp_connect): one address's TCP connect, RFC 8305's connection attempt delay (the next address
# starts this long after the last while none has connected), and how many addresses of a name are tried
CONNECT_TIMEOUT_S = 5.0
CONNECT_STAGGER_S = 0.25
CONNECT_MAX_ADDRESSES = 16
# attempts under way at once: two, one of each family in the usual case. More made a tenant's registry name a fast
# scanner of other hosts' silent ports from the control plane's address (the review of 27 Nov: 16 at once)
CONNECT_PARALLEL = 2


def interleave(addrs: list[str]) -> list[str]:
    """RFC 8305, section 4: the first address's family first, then the two families in turn, each in its order (a
    resolver lists IPv6 first where it can: alone, eight unreachable IPv6 addresses came before any IPv4)."""
    v6 = [a for a in addrs if ":" in a]
    v4 = [a for a in addrs if ":" not in a]
    first, second = (v6, v4) if addrs and ":" in addrs[0] else (v4, v6)
    out: list[str] = []
    for n in range(max(len(first), len(second))):
        out += first[n:n + 1] + second[n:n + 1]
    return out


class Fetcher:
    """HTTPS GETs that reach public addresses only: each connection resolves its host, refuses it unless every address
    is allowed, connects to one of those addresses (a second resolution cannot change them; both families in turn,
    staggered: `_tcp_connect`) and checks the certificate for the name. Redirects are followed (at most
    `max_redirects`), each hop checked the same way, and headers in `strip` (the registry's token) are not sent to
    another host than the one they were meant for."""

    def __init__(self, deny_cidrs: tuple = (), timeout: float = 60.0, max_redirects: int = 5,
                 ca_file: Optional[str] = None, address_ok: Optional[Callable[[str], bool]] = None,
                 allow_http: bool = False, resolve_override: Optional[dict[str, Any]] = None,
                 connect_timeout: float = CONNECT_TIMEOUT_S, stagger: float = CONNECT_STAGGER_S):
        self.deny = tuple(ipaddress.ip_network(c, strict=False) for c in deny_cidrs)
        self.deny_cidrs_text = tuple(str(d) for d in self.deny)
        self.resolve_override = dict(resolve_override or {})     # tests only: a host's address, or its list
        self.timeout = timeout                                   # each read, and the TLS handshake
        self.connect_timeout = connect_timeout                   # one address's TCP connect
        self.stagger = stagger
        self.max_redirects = max_redirects
        self.ca_file = ca_file
        self.address_ok = address_ok or (lambda ip: public_address(ip, self.deny))
        self.allow_http = allow_http          # tests only: a registry on localhost over plain HTTP

    def _connect(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        # one answer for a name that does not resolve and one that resolves to an address the build may not reach:
        # the build's error is read by the tenant, who must not learn the cloud's internal names this way
        unreachable = f"{host} is not a host this cloud can reach (builds reach public addresses on the internet only)"
        if host in self.resolve_override:
            o = self.resolve_override[host]
            addrs = [o] if isinstance(o, str) else list(o)
        else:
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except (socket.gaierror, UnicodeError) as e:
                raise BuildError(unreachable, f"{host}: {e}")
            addrs = list(dict.fromkeys(i[4][0] for i in infos))
        if not addrs or not all(self.address_ok(a) for a in addrs):
            raise BuildError(unreachable, f"{host} resolved to {addrs}")
        try:
            sock = self._tcp_connect(addrs, port)
        except OSError as e:
            raise BuildError(f"{host} could not be connected to", str(e))
        if scheme == "https":
            ctx = ssl.create_default_context(cafile=self.ca_file)
            try:
                sock = ctx.wrap_socket(sock, server_hostname=host)
            except (ssl.SSLError, OSError) as e:
                sock.close()
                raise BuildError(f"the TLS connection to {host} failed (certificate?)", str(e))
            conn = http.client.HTTPSConnection(host, port, timeout=self.timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        conn.sock = sock
        return conn

    def _socket(self, family: int) -> socket.socket:
        return socket.socket(family, socket.SOCK_STREAM)

    def _tcp_connect(self, addrs: list[str], port: int) -> socket.socket:
        """A TCP connection to one of `addrs` (all checked already), as RFC 8305's happy eyeballs makes it: the
        addresses in `interleave` order, a new attempt every `stagger` seconds while none has connected and fewer than
        CONNECT_PARALLEL are under way (at once when one fails), each given `connect_timeout`; the first to connect is
        used and the others are closed. A host whose IPv6 answers nothing (production's, 27 Nov 2026: the SYN left, no
        SYN-ACK came back) cost a minute an address before, eight minutes for Docker Hub's; now a quarter of a second.
        An address whose socket cannot be made (a kernel without IPv6) or whose connect fails is skipped. The connected
        socket reads with `timeout`. Raises OSError naming each address's failure when none connects."""
        import errno
        import selectors
        import time

        order = interleave(addrs)[:CONNECT_MAX_ADDRESSES]
        sel = selectors.DefaultSelector()
        pending: dict[socket.socket, tuple[str, float]] = {}
        failed: list[str] = []
        i, next_start = 0, 0.0

        def connected(s: socket.socket, addr: str) -> Optional[socket.socket]:
            # a socket only counts with a peer (the review of 27 Nov: one that failed may still poll writable)
            try:
                s.getpeername()
            except OSError as e:
                s.close()
                failed.append(f"{addr}: {e.strerror or e}")
                return None
            s.setblocking(True)
            s.settimeout(self.timeout)
            return s

        try:
            while True:
                now = time.monotonic()
                can_start = i < len(order) and len(pending) < CONNECT_PARALLEL
                if can_start and now >= next_start:
                    addr = order[i]
                    i += 1
                    s = None
                    try:
                        s = self._socket(socket.AF_INET6 if ":" in addr else socket.AF_INET)
                        s.setblocking(False)
                        rc = s.connect_ex((addr, port))
                    except OSError as e:
                        if s is not None:
                            s.close()
                        failed.append(f"{addr}: {e.strerror or e}")
                        continue
                    if rc == 0:
                        got = connected(s, addr)
                        if got is not None:
                            return got
                    elif rc == errno.EINPROGRESS:              # only this: EAGAIN from a TCP connect is a failure
                        pending[s] = (addr, now + self.connect_timeout)
                        sel.register(s, selectors.EVENT_WRITE)
                        next_start = now + self.stagger
                    else:
                        s.close()
                        failed.append(f"{addr}: {os.strerror(rc)}")
                    continue
                if not pending and i >= len(order):
                    raise OSError("; ".join(failed) or "no address")
                wake = min((d for _, d in pending.values()), default=now)
                if can_start:
                    wake = min(wake, next_start) if pending else next_start
                if pending:
                    events = sel.select(max(0.0, wake - now))
                else:
                    time.sleep(max(0.0, wake - now))
                    events = []
                for key, _ in events:
                    s = key.fileobj
                    addr, _ = pending.pop(s)
                    sel.unregister(s)
                    err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if err == 0:
                        got = connected(s, addr)
                        if got is not None:
                            return got
                    else:
                        s.close()
                        failed.append(f"{addr}: {os.strerror(err)}")
                    next_start = 0.0                          # the next address at once
                now = time.monotonic()
                for s, (addr, deadline) in list(pending.items()):
                    if now >= deadline:
                        del pending[s]
                        sel.unregister(s)
                        s.close()
                        failed.append(f"{addr}: no answer in {self.connect_timeout:g} s")
                        next_start = 0.0
        finally:
            for s in pending:
                s.close()
            sel.close()

    def get(self, url: str, headers: Optional[dict[str, str]] = None, strip: tuple = ("authorization",),
            hosts: Optional[set[str]] = None) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str]:
        """The response of a GET after redirects: (connection, response, final URL). The caller reads the body and
        closes the connection. `hosts`: the only hosts any hop may be on (a registry's login); a hop elsewhere is
        refused before anything is sent to it."""
        headers = dict(headers or {})

        def where(x: urllib.parse.SplitResult) -> tuple:
            return x.scheme, (x.hostname or "").lower(), x.port or (443 if x.scheme == "https" else 80)

        origin = where(urllib.parse.urlsplit(url))
        # once a hop left the first host, what happens next is told in fixed words only: which host it was and what
        # it did go to the log, or a tenant's registry could have the control plane probe any public host and read
        # the answer in the build's error (redu's review of 892a71a, item 3, and its review)
        away = False
        for _ in range(self.max_redirects + 1):
            u = urllib.parse.urlsplit(url)
            away = away or where(u) != origin
            if hosts is not None and (u.hostname or "").lower() not in hosts:
                raise BuildError(OFF_LOGIN, url[:200])
            if u.scheme not in ("https", "http") or (u.scheme == "http" and not self.allow_http) or not u.hostname:
                raise BuildError(ELSEWHERE if away else "the registry sent the build to a URL that is not https",
                                 url[:200])
            host = u.hostname.lower()
            try:
                conn = self._connect(u.scheme, host, u.port or (443 if u.scheme == "https" else 80))
            except BuildError as e:
                if not away:
                    raise
                raise BuildError(ELSEWHERE, f"{host}: {e.reason}; {e.detail}")
            # the token only to where it was meant for: same scheme, host and port
            send = {k: v for k, v in headers.items() if where(u) == origin or k.lower() not in strip}
            path = u.path or "/"
            if u.query:
                path += "?" + u.query
            try:
                conn.request("GET", path, headers={**send, "User-Agent": "sandredu-template-build"})
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as e:
                conn.close()
                if away:
                    raise BuildError(ELSEWHERE, f"{host} did not answer: {type(e).__name__}: {e}")
                raise BuildError(f"{host} did not answer", f"{type(e).__name__}: {e}")
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                resp.read(65536)
                conn.close()
                if not loc:
                    raise BuildError(ELSEWHERE if away else f"{host} redirected without a location", host)
                url = urllib.parse.urljoin(url, loc)
                continue
            return conn, resp, url
        raise BuildError(ELSEWHERE if away else "too many redirects from the registry")


# -- the registry ----------------------------------------------------------------------------------------------------

READ_JSON_S = 60.0
MIN_RATE = 32 * 1024                   # bytes a second a blob must come at, on average (plus 60 s)


def _read_limited(resp: http.client.HTTPResponse, limit: int, what: str) -> bytes:
    import time

    out = bytearray()
    deadline = time.monotonic() + READ_JSON_S
    while True:
        if time.monotonic() > deadline:
            raise BuildError(f"the registry was too slow sending the image's {what}")
        chunk = resp.read(min(65536, limit + 1 - len(out)))
        if not chunk:
            return bytes(out)
        out += chunk
        if len(out) > limit:
            raise BuildError(f"the image's {what} is larger than {limit // (1024 * 1024)} MiB")


def _auth_params(header: str) -> dict[str, str]:
    return {k.lower(): v for k, v in re.findall(r'(\w+)="([^"]*)"', header or "")}


# What a build says when something failed on a host the registry sent it to rather than on the registry it names: the
# host, its status and how it failed go to the conductor's log only (redu's review of 892a71a, item 3)
ELSEWHERE = "the download failed where the registry sent it"
# ... and when its login sends the build to a host that is not one of its login hosts: never followed, since the
# token such a host would give is sent on to the registry (a read channel out of any URL that hands the control
# plane's address a token: the review of the review's fixes, finding 1)
OFF_LOGIN = "the registry's login sent the build to another host, which builds do not follow"

# registries whose login service is on another host than their API (their auth challenge's realm); any other
# registry's must be on its own host, or named in [template_builds] auth_hosts
AUTH_HOSTS = {"registry-1.docker.io": ("auth.docker.io",), "index.docker.io": ("auth.docker.io",),
              "registry.hub.docker.com": ("auth.docker.io",), "registry.gitlab.com": ("gitlab.com",),
              "nvcr.io": ("authn.nvidia.com",), "docker.elastic.co": ("docker-auth.elastic.co",)}


def _host_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


class Registry:
    """One image's registry, as the OCI distribution protocol and Docker Hub's token flow have it."""

    def __init__(self, ref: Reference, fetcher: Fetcher, auth: Optional[dict[str, str]] = None,
                 log: Callable[[str], None] = lambda s: None, auth_hosts: Optional[dict[str, str]] = None):
        self.ref = ref
        self.fetcher = fetcher
        self.host = _host_of(f"https://{ref.api_host}")
        # the hosts its login (the auth challenge's realm) may be on: its own, the known ones, the operator's
        self.login_hosts = {self.host, *AUTH_HOSTS.get(self.host, ())}
        extra = (auth_hosts or {}).get(self.host)
        if extra:
            self.login_hosts.add(str(extra).lower())
        self.auth = auth
        self.log = log
        self.token: Optional[str] = None
        self.scheme = "http" if fetcher.allow_http else "https"

    def _basic(self) -> Optional[str]:
        if not self.auth:
            return None
        import base64

        raw = f"{self.auth.get('username', '')}:{self.auth.get('password', '')}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    def _login(self, challenge: str) -> None:
        scheme = challenge.split(" ", 1)[0].lower()
        if scheme == "basic":
            if not self.auth:
                raise BuildError("the registry needs credentials (registry_auth)")
            self.token = None
            return
        p = _auth_params(challenge)
        realm = p.get("realm")
        if scheme != "bearer" or not realm:
            raise BuildError("the registry asks for an authentication sandredu does not speak")
        if _host_of(realm) not in self.login_hosts:
            # the realm is the registry's to name: on any host it would make the control plane fetch whatever the
            # tenant's registry names, and its answer showed in the build's error (redu's review of 892a71a, item 3)
            raise BuildError("the registry sends its login to another host, which builds do not follow (an operator "
                             "can allow it: [template_builds] auth_hosts)", realm[:200])
        q = {"scope": f"repository:{self.ref.repository}:pull"}
        if p.get("service"):
            q["service"] = p["service"]
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(q)
        headers = {}
        if self.auth:
            headers["Authorization"] = self._basic() or ""
        # the credentials, like the token, never follow a redirect to another host (review of 0998aab, finding 11),
        # and the login never leaves its login hosts: the token a host there gives goes on to the registry
        conn, resp, _ = self.fetcher.get(url, headers, hosts=self.login_hosts)
        try:
            body = _read_limited(resp, 65536, "token answer")
        finally:
            conn.close()
        if resp.status == 401:
            raise BuildError("the registry refused the credentials" if self.auth else
                             "the registry refused an anonymous pull (the image may be private: give registry_auth)")
        if resp.status != 200:
            # its status to the log only (redu's review of 892a71a, item 3)
            raise BuildError("the registry's login gave no token", f"status {resp.status}")
        try:
            data = json.loads(body)
            self.token = data.get("token") or data.get("access_token")
        except ValueError:
            self.token = None
        if not isinstance(self.token, str) or not self.token:
            raise BuildError("the registry's token service gave no token")

    def _get(self, path: str, accept: Optional[str] = None):
        """(connection, response, whether it came from another host than the registry's: a redirect, a CDN)."""
        url = f"{self.scheme}://{self.ref.api_host}/v2/{self.ref.repository}/{path}"
        for attempt in range(2):
            headers = {}
            if accept:
                headers["Accept"] = accept
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            elif self.auth and attempt:
                headers["Authorization"] = self._basic() or ""
            conn, resp, final = self.fetcher.get(url, headers)
            if _host_of(final) != self.host and resp.status != 200:
                # a status from where the registry sent the build, not from the registry: to the log only
                resp.read(65536)
                conn.close()
                raise BuildError(ELSEWHERE, f"{_host_of(final)} answered {resp.status}")
            if resp.status == 401 and attempt == 0:
                challenge = resp.getheader("WWW-Authenticate") or ""
                resp.read(65536)
                conn.close()
                self._login(challenge)
                continue
            return conn, resp, _host_of(final) != self.host
        raise BuildError("the registry refused the pull after login")

    def _json(self, path: str, accept: Optional[str], digest: Optional[str], what: str) -> tuple[dict, str, str]:
        conn, resp, away = self._get(path, accept)
        try:
            return self._json_of(conn, resp, digest, what)
        except BuildError as e:
            if not away:
                raise
            # what another host sent (its type, its length, its content) is told in fixed words only (the review of
            # the review's fixes, finding 3)
            raise BuildError(ELSEWHERE, f"{e.reason}; {e.detail}") from None

    def _json_of(self, conn, resp, digest: Optional[str], what: str) -> tuple[dict, str, str]:
        try:
            if resp.status == 404:
                raise BuildError(f"the image's {what} was not found in the registry (name, tag or platform?)")
            if resp.status in (401, 403):
                raise BuildError("the registry refused the pull (private image? give registry_auth)")
            if resp.status == 429:
                raise BuildError("the registry limits pulls from this cloud now (429): try again later")
            if resp.status != 200:
                raise BuildError(f"the registry answered {resp.status} for the image's {what}")
            body = _read_limited(resp, MAX_JSON, what)
            media = (resp.getheader("Content-Type") or "").split(";")[0].strip()
        finally:
            conn.close()
        got = "sha256:" + hashlib.sha256(body).hexdigest()
        if digest is not None and got != digest:
            raise BuildError(f"the image's {what} does not match its digest", f"{got} != {digest}")
        try:
            data = json.loads(body)
        except ValueError:
            raise BuildError(f"the image's {what} is not JSON")
        if not isinstance(data, dict):
            raise BuildError(f"the image's {what} is not a JSON object")
        return data, media or str(data.get("mediaType") or ""), got

    def manifest(self) -> tuple[dict, str]:
        """The linux/amd64 image manifest and its digest (an index or a list resolved to its entry)."""
        data, media, digest = self._json(f"manifests/{self.ref.ref}", ACCEPT, self.ref.digest, "manifest")
        media = str(data.get("mediaType") or media)
        if media in MEDIA_INDEX or "manifests" in data:
            entry = pick_platform(data)
            data, media, digest = self._json(f"manifests/{entry['digest']}", ACCEPT, entry["digest"], "manifest")
        check_manifest(data)
        return data, digest

    def blob_json(self, desc: dict, what: str) -> dict:
        return self._json(f"blobs/{desc['digest']}", None, desc["digest"], what)[0]

    def blob_to(self, desc: dict, dest: Any, budget: list) -> int:
        """A blob written to the open file `dest`, checked against its digest and its size, counted against
        `budget[0]` (bytes left to download)."""
        conn, resp, away = self._get(f"blobs/{desc['digest']}")
        try:
            if resp.status != 200:
                raise BuildError(f"the registry answered {resp.status} for a layer")
            return copy_checked(resp, dest, desc, budget)
        except BuildError as e:
            if not away:
                raise
            raise BuildError(ELSEWHERE, f"{e.reason}; {e.detail}") from None
        finally:
            conn.close()


def copy_checked(src: Any, dest: Any, desc: dict, budget: list) -> int:
    want = int(desc.get("size") or 0)
    if want <= 0 or want > budget[0]:
        raise BuildError("the image's layers are larger than this cloud builds ([template_builds] "
                         "max_download_bytes)", f"layer {desc.get('digest')} of {want} bytes, {budget[0]} left")
    import time

    h = hashlib.sha256()
    n = 0
    # a registry that trickles holds the build's slot: each blob comes at MIN_RATE on average or fails (review of
    # 0998aab, finding 3)
    deadline = time.monotonic() + 60.0 + want / MIN_RATE
    while True:
        if time.monotonic() > deadline:
            raise BuildError("the registry was too slow sending a layer")
        chunk = src.read(min(1024 * 1024, want + 1 - n))
        if not chunk:
            break
        n += len(chunk)
        if n > want:
            raise BuildError("a layer is larger than its manifest says")
        h.update(chunk)
        dest.write(chunk)
    if n != want or "sha256:" + h.hexdigest() != desc.get("digest"):
        raise BuildError("a layer does not match its digest", f"{desc.get('digest')}: {n} of {want} bytes")
    budget[0] -= n
    return n


def pick_platform(index: dict) -> dict:
    for m in index.get("manifests") or []:
        p = m.get("platform") or {}
        if p.get("os") == "linux" and p.get("architecture") == "amd64" and DIGEST_RE.fullmatch(str(m.get("digest"))):
            return m
    raise BuildError("the image has no linux/amd64 variant")


def check_manifest(m: dict) -> None:
    if m.get("schemaVersion") != 2:
        raise BuildError("the image's manifest is not schema 2 (OCI or Docker v2)")
    cfg = m.get("config") or {}
    if not DIGEST_RE.fullmatch(str(cfg.get("digest"))):
        raise BuildError("the image's manifest has no sha256 config")
    layers = m.get("layers")
    if not isinstance(layers, list) or not layers:
        raise BuildError("the image's manifest lists no layers")
    for layer in layers:
        media = str(layer.get("mediaType") or "")
        if not DIGEST_RE.fullmatch(str(layer.get("digest"))):
            raise BuildError("a layer of the image has no sha256 digest")
        if "zstd" in media:
            raise BuildError("the image has zstd layers, which sandredu does not read: build from its gzip variant")
        if "foreign" in media or "nondistributable" in media:
            raise BuildError("the image has foreign or non-distributable layers")
        if media not in LAYER_GZIP + LAYER_TAR:
            raise BuildError("the image has a layer of a type sandredu does not read", media[:100])


def image_config(cfg: dict) -> dict[str, Any]:
    """What the build keeps from the image's config: its env (written into the root filesystem), and the rest for the
    record only (a sandbox's commands run as root from /root; nothing of the image runs on its own)."""
    if cfg.get("os") not in (None, "linux") or cfg.get("architecture") not in (None, "amd64"):
        raise BuildError("the image is not linux/amd64")
    c = cfg.get("config") or {}
    env = []
    for item in c.get("Env") or []:
        if isinstance(item, str) and "=" in item and "\n" not in item and "\0" not in item and len(item) < 8192:
            k = item.split("=", 1)[0]
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", k):
                env.append(item)
    return {"env": env[:256], "working_dir": c.get("WorkingDir"), "user": c.get("User"),
            "entrypoint": c.get("Entrypoint"), "cmd": c.get("Cmd")}


# -- local OCI archives (operators: templates/agents) ----------------------------------------------------------------

class OCIArchive:
    """An OCI image layout in a tar file (`podman save --format oci-archive`): its index, manifest and blobs, read
    with the same checks as a registry's."""

    def __init__(self, path: str):
        self.path = path
        self.tar = tarfile.open(path, mode="r:")
        self.members = {posixpath.normpath(m.name.lstrip("./")): m for m in self.tar.getmembers() if m.isfile()}

    def _blob(self, digest: str) -> tarfile.TarFile:
        if not DIGEST_RE.fullmatch(digest):
            raise BuildError("a blob of the archive has no sha256 digest")
        m = self.members.get(f"blobs/sha256/{digest.split(':', 1)[1]}")
        if m is None:
            raise BuildError("the archive lacks a blob its manifest names", digest)
        return self.tar.extractfile(m)

    def _json(self, digest: str, what: str) -> dict:
        f = self._blob(digest)
        body = f.read(MAX_JSON + 1)
        if len(body) > MAX_JSON:
            raise BuildError(f"the image's {what} is larger than 4 MiB")
        if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            raise BuildError(f"the image's {what} does not match its digest")
        return json.loads(body)

    def manifest(self) -> tuple[dict, str]:
        m = self.members.get("index.json")
        if m is None:
            raise BuildError("the archive has no index.json (not an OCI archive)")
        index = json.loads(self.tar.extractfile(m).read(MAX_JSON))
        entries = index.get("manifests") or []
        if len(entries) == 1 and str(entries[0].get("mediaType")) in MEDIA_MANIFEST:
            desc = entries[0]
        else:
            desc = pick_platform(index)
        data = self._json(desc["digest"], "manifest")
        if str(data.get("mediaType")) in MEDIA_INDEX or "manifests" in data:
            desc = pick_platform(data)
            data = self._json(desc["digest"], "manifest")
        check_manifest(data)
        return data, desc["digest"]

    def blob_json(self, desc: dict, what: str) -> dict:
        return self._json(desc["digest"], what)

    def blob_to(self, desc: dict, dest: Any, budget: list) -> int:
        return copy_checked(self._blob(desc["digest"]), dest, desc, budget)


# -- the final tree --------------------------------------------------------------------------------------------------

@dataclasses.dataclass(slots=True)
class Entry:
    kind: str                     # dir, file, symlink, hardlink
    mode: int
    uid: int
    gid: int
    mtime: int
    size: int = 0
    target: str = ""              # a symlink's target as written, or a hard link's path in the tree
    layer: int = -1               # where a file's bytes are: layer index and member index in it
    member: int = -1


class _Counted:
    """A file object that counts what is read from it, and stops past a limit (decompression bombs)."""

    def __init__(self, f: Any, budget: list):
        self.f = f
        self.budget = budget

    def read(self, n: int = -1) -> bytes:
        data = self.f.read(n)
        self.budget[0] -= len(data)
        if self.budget[0] < 0:
            raise BuildError("the image's layers unpack to more than this cloud reads ([template_builds] "
                             "max_read_bytes)")
        return data


def open_layer(path: str, media: str, budget: list) -> tarfile.TarFile:
    raw = open(path, "rb")
    stream = gzip.GzipFile(fileobj=raw) if media in LAYER_GZIP else raw
    return tarfile.open(fileobj=_Counted(stream, budget), mode="r|")


def norm_path(name: str) -> str:
    """A tar member's path inside the image: leading slashes and `.` dropped, `..` refused."""
    if "\0" in name:
        raise BuildError("a layer has a path with a NUL byte")
    parts = []
    for p in name.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            raise BuildError("a layer has a path with ..", name[:200])
        if len(p.encode()) > 255:
            raise BuildError("a layer has a file name longer than 255 bytes", name[:200])
        parts.append(p)
    out = "/".join(parts)
    if len(out.encode()) > 4000:
        raise BuildError("a layer has a path longer than 4000 bytes", name[:200])
    return out


class Tree:
    """The image's final file tree: the layers in order, whiteouts and opaque directories applied, a parent that is a
    symbolic link resolved inside the tree. Paths are relative, without a leading slash; "" is the root."""

    MAX_PATH = 4096                       # bytes of one resolved path
    MAX_PATH_BYTES = 256 * 1024 * 1024    # bytes of every path the tree holds together

    def __init__(self, limits: Limits):
        self.limits = limits
        self.entries: dict[str, Entry] = {"": Entry("dir", 0o755, 0, 0, 0)}
        self.children: dict[str, set[str]] = {"": set()}
        self.unpacked = 0
        self.path_bytes = 0
        self.skipped = {"device": 0, "fifo": 0, "other": 0}

    # the index of children keeps removals of whole subtrees cheap
    def _add(self, path: str, e: Entry) -> None:
        old = self.entries.get(path)
        if old is not None:
            if old.kind == "dir" and e.kind == "dir":
                self.entries[path] = e
                return
            self._remove(path)
        if len(self.entries) >= self.limits.max_files:
            raise BuildError(f"the image has more than {self.limits.max_files} files ([template_builds] max_files)")
        # links chained through links grow a resolved path without bound: each entry's and all entries' path bytes
        # are capped (security review of 0998aab, finding 1)
        if len(path.encode()) > self.MAX_PATH:
            raise BuildError("a path of the image is longer than 4096 bytes once its links are resolved")
        self.path_bytes += len(path)
        if self.path_bytes > self.MAX_PATH_BYTES:
            raise BuildError("the image's paths are too long in total")
        self.entries[path] = e
        if e.kind == "file":
            self.unpacked += e.size
            if self.unpacked > self.limits.max_unpacked_bytes:
                raise BuildError("the image's files are larger than this cloud builds ([template_builds] "
                                 "max_unpacked_bytes)")
        if e.kind == "dir":
            self.children.setdefault(path, set())
        parent = posixpath.dirname(path)
        self.children.setdefault(parent, set()).add(path)

    def _remove(self, path: str) -> None:
        e = self.entries.pop(path, None)
        if e is None:
            return
        self.path_bytes -= len(path)
        if e.kind == "file":
            self.unpacked -= e.size
        for child in list(self.children.pop(path, ())):
            self._remove(child)
        self.children.get(posixpath.dirname(path), set()).discard(path)

    def resolve(self, path: str, final: bool = False) -> str:
        """`path` with every symbolic link among its components (its last too when `final`) resolved inside the tree,
        as the image's own filesystem resolves it: an absolute target from the image's root, `..` stopping at the
        root."""
        parts = path.split("/") if path else []
        cur: list[str] = []
        hops = 0
        i = 0
        while i < len(parts):
            cand = "/".join(cur + [parts[i]])
            e = self.entries.get(cand)
            last = i == len(parts) - 1
            if e is not None and e.kind == "symlink" and (final or not last):
                hops += 1
                if hops > 40:
                    raise BuildError("a layer has a loop of symbolic links", path[:200])
                base = [] if e.target.startswith("/") else list(cur)
                for p in e.target.split("/"):
                    if p in ("", "."):
                        continue
                    if p == "..":
                        if base:
                            base.pop()
                        continue
                    base.append(p)
                parts = base + parts[i + 1:]
                if sum(len(x) + 1 for x in parts) > self.MAX_PATH:
                    raise BuildError("a path of the image is longer than 4096 bytes once its links are resolved")
                cur, i = [], 0
                continue
            if e is not None and e.kind != "dir" and not last:
                raise BuildError("a layer writes a file under something that is not a directory", path[:200])
            cur.append(parts[i])
            i += 1
        return "/".join(cur)

    def _parent_dirs(self, path: str, index: int) -> None:
        """Make the missing directories above `path` (an image may list a file before, or without, its directory)."""
        parent = posixpath.dirname(path)
        missing = []
        while parent and parent not in self.entries:
            missing.append(parent)
            parent = posixpath.dirname(parent)
        for d in reversed(missing):
            self._add(d, Entry("dir", 0o755, 0, 0, 0, layer=index))

    def _remove_lower(self, d: str, index: int) -> None:
        """An opaque directory: what layers below `index` put under `d` goes; what this layer put there stays."""
        for child in list(self.children.get(d, ())):
            e = self.entries.get(child)
            if e is None:
                continue
            if e.kind == "dir":
                self._remove_lower(child, index)
                if e.layer < index and not self.children.get(child):
                    self._remove(child)
            elif e.layer < index:
                self._remove(child)

    def apply_layer(self, tf: tarfile.TarFile, index: int) -> None:
        opaque_done: set[str] = set()
        for n, m in enumerate(tf):
            name = norm_path(m.name)
            if not name:
                continue
            parent, base = posixpath.split(name)
            parent = self.resolve(parent, final=True)      # the parent is a directory: a link there is followed
            pe = self.entries.get(parent)
            if pe is not None and pe.kind != "dir":
                raise BuildError("a layer writes a file under something that is not a directory", name[:200])
            if base == ".wh..wh..opq":
                # what lower layers had in the directory is hidden; this layer's own entries stay
                if parent not in opaque_done and self.entries.get(parent, Entry("file", 0, 0, 0, 0)).kind == "dir":
                    self._remove_lower(parent, index)
                    opaque_done.add(parent)
                continue
            if base.startswith(".wh."):
                if base[4:]:                       # ".wh." alone names nothing (it would name the root)
                    self._remove(posixpath.join(parent, base[4:]) if parent else base[4:])
                continue
            path = posixpath.join(parent, base) if parent else base
            self._parent_dirs(path, index)
            mode, uid, gid, mtime = m.mode & 0o7777, max(0, m.uid), max(0, m.gid), max(0, int(m.mtime))
            if m.isdir():
                self._add(path, Entry("dir", mode, uid, gid, mtime, layer=index))
            elif m.isreg():
                self._add(path, Entry("file", mode, uid, gid, mtime, size=max(0, m.size), layer=index, member=n))
            elif m.issym():
                if "\0" in m.linkname or len(m.linkname.encode()) > 4000:
                    raise BuildError("a layer has a symbolic link with a bad target", name[:200])
                self._add(path, Entry("symlink", 0o777, uid, gid, mtime, target=m.linkname, layer=index))
            elif m.islnk():
                target = self.resolve(norm_path(m.linkname), final=False)
                t = self.entries.get(target)
                if t is None or t.kind != "file":
                    raise BuildError("a layer has a hard link to something that is not a file", name[:200])
                self._add(path, Entry("hardlink", t.mode, t.uid, t.gid, mtime, target=target, layer=index))
            elif m.ischr() or m.isblk():
                self.skipped["device"] += 1
            elif m.isfifo():
                self.skipped["fifo"] += 1
            else:
                self.skipped["other"] += 1

    def check_links(self) -> None:
        """Hard links whose file a later layer replaced or removed: refused (the image's own filesystem would keep the
        old bytes, which this builder does not)."""
        for path, e in self.entries.items():
            if e.kind == "hardlink":
                t = self.entries.get(e.target)
                if t is None or t.kind != "file" or t.layer > e.layer:
                    raise BuildError("a hard link's file was changed by a later layer", path[:200])

    def plan(self) -> Iterator[dict[str, Any]]:
        """What ociwrite.py writes, one record per entry (directories before what they hold)."""
        for path in sorted(self.entries, key=lambda p: (p.count("/") if p else -1, p)):
            e = self.entries[path]
            rec = {"k": e.kind, "p": path, "m": e.mode, "u": e.uid, "g": e.gid, "t": e.mtime}
            if e.kind == "file" and e.target.startswith("src:"):
                rec["src"] = e.target[4:]                 # added by the build (the guest agent): a host file
            elif e.kind == "file" and e.target.startswith("data:"):
                rec["data"] = e.target[5:]                # added by the build: these bytes (base64)
            elif e.kind == "file":
                rec.update(l=e.layer, n=e.member, s=e.size)
            elif e.kind in ("symlink", "hardlink"):
                rec["to"] = e.target
            yield rec

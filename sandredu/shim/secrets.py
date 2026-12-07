"""Secrets bound to hosts (docs/secrets.md): their validation, the sandbox's CA and leaf certificates, and the HTTP/1.1
request rewriter the egress proxy runs on a connection to a bound host.

A value never appears in an exception message, a log line or the event log: errors here say what is wrong in fixed
words, naming at most a secret's name or a host.
"""

from __future__ import annotations

import datetime
import ipaddress
import os
import pathlib
import re
import secrets as _random
import ssl
import tempfile
import threading
from typing import Any, Optional

NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
HOST_RE = re.compile(r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
PLACEHOLDER_RE = re.compile(r"sandredu-ph-[0-9a-f]{32}")
MAX_SECRETS = 16
MAX_HOSTS = 16
MAX_VALUE = 8192
MAX_HEAD = 64 * 1024
LEAF_S = 86400
CA_DAYS = 400
# The CA's certificate is made again, with the same key, name and constraints, once CA_RENEW_LEFT_DAYS or fewer of its
# days are left (so every 30 days): a program in the guest that loaded the one before (Node reads NODE_EXTRA_CA_CERTS
# once, at its start) still trusts every leaf made after (same issuer name, same key) until that certificate's own end,
# so any program has at least CA_RENEW_LEFT_DAYS from its start, and the secrets of a sandbox with no end keep working
# (decision D20). A sandbox's leaf certificates are made again each day, as before.
CA_RENEW_LEFT_DAYS = 370


class SecretError(ValueError):
    """A secret that cannot be used, said without its value."""


def validate(secrets: Any) -> list[dict[str, Any]]:
    """`secrets` as the API takes them: [{"name", "value", "hosts"}]. Returns them normalised (hosts lowercased, in
    order, without repeats). SecretError otherwise, never naming a value."""
    if not isinstance(secrets, list):
        raise SecretError("secrets must be a list")
    if len(secrets) > MAX_SECRETS:
        raise SecretError(f"at most {MAX_SECRETS} secrets")
    out, names = [], set()
    for s in secrets:
        if not isinstance(s, dict) or set(s) != {"name", "value", "hosts"}:
            raise SecretError("a secret is {\"name\", \"value\", \"hosts\"}")
        name, value, hosts = s["name"], s["value"], s["hosts"]
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise SecretError("a secret's name is an env variable name: capitals, digits and _, at most 64")
        if name in names:
            raise SecretError(f"secret {name} is given twice")
        names.add(name)
        if not isinstance(value, str) or not 0 < len(value) <= MAX_VALUE or \
                any(not 0x20 <= ord(c) <= 0x7E for c in value):
            raise SecretError(f"secret {name}: its value must be 1 to {MAX_VALUE} printable ASCII characters (it goes "
                              "into a header)")
        if not isinstance(hosts, list) or not 0 < len(hosts) <= MAX_HOSTS:
            raise SecretError(f"secret {name}: hosts must list 1 to {MAX_HOSTS} host names")
        clean: list[str] = []
        for h in hosts:
            if not isinstance(h, str):
                raise SecretError(f"secret {name}: a host is a name")
            h = h.lower().rstrip(".")
            if _is_address(h):
                raise SecretError(f"secret {name}: {h} is an address; bind a secret to a host name")
            if not HOST_RE.fullmatch(h):
                raise SecretError(f"secret {name}: {h[:80]!r} is not a host name (no wildcards)")
            if h not in clean:
                clean.append(h)
        out.append({"name": name, "value": value, "hosts": clean})
    return out


def _is_address(h: str) -> bool:
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def new_placeholder() -> str:
    return "sandredu-ph-" + _random.token_hex(16)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class Authority:
    """The sandbox's CA: its key lives in this object only (never written, but to a sandbox's saved state for a host's
    maintenance: decision D20, docs/secrets.md), its certificate's Name Constraints permit only the bound hosts. Leaf
    certificates per host, each valid LEAF_S, made again before they expire. The certificate is made again with the
    same key before it expires (renew_due, renewed, use).

    `key_pem` and `cert_pem`: the CA of a sandbox whose owner process starts again (a restore after a host's
    maintenance), so the programs in its guest that trust it keep trusting it; its certificate must be for this key
    and these hosts."""

    def __init__(self, hosts: list[str], workdir: pathlib.Path, key_pem: Optional[bytes] = None,
                 cert_pem: Optional[bytes] = None):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        self._x509, self._hashes, self._ser, self._ec, self._oid = x509, hashes, serialization, ec, NameOID
        self.hosts = sorted(set(hosts))
        self.workdir = pathlib.Path(workdir)
        if key_pem is not None:
            key = serialization.load_pem_private_key(key_pem, password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey):
                raise SecretError("the saved CA key is not an EC key")
            self._key = key
        else:
            self._key = ec.generate_private_key(ec.SECP256R1())
        self._name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sandredu sandbox secrets CA"),
                                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "sandredu")])
        if cert_pem is not None:
            cert = x509.load_pem_x509_certificate(cert_pem)
            own = self._key.public_key().public_bytes(serialization.Encoding.DER,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo)
            theirs = cert.public_key().public_bytes(serialization.Encoding.DER,
                                                    serialization.PublicFormat.SubjectPublicKeyInfo)
            nc = cert.extensions.get_extension_for_class(x509.NameConstraints).value
            if own != theirs or sorted(n.value for n in nc.permitted_subtrees or []) != self.hosts:
                raise SecretError("the saved CA certificate is not for its key and hosts")
            self.cert = cert
        else:
            self.cert = self._issue(_now())
        self.pem = self.cert.public_bytes(serialization.Encoding.PEM)
        self._leaves: dict[str, tuple[float, ssl.SSLContext]] = {}
        self._lock = threading.Lock()

    def _issue(self, now: datetime.datetime):
        """The CA's certificate for this key, valid from an hour before `now` for CA_DAYS."""
        x509, hashes = self._x509, self._hashes
        return (x509.CertificateBuilder().subject_name(self._name).issuer_name(self._name)
                .public_key(self._key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(hours=1))
                .not_valid_after(now + datetime.timedelta(days=CA_DAYS))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False,
                                             key_encipherment=False, data_encipherment=False, key_agreement=False,
                                             key_cert_sign=True, crl_sign=True, encipher_only=False,
                                             decipher_only=False), critical=True)
                .add_extension(x509.NameConstraints(permitted_subtrees=[x509.DNSName(h) for h in self.hosts],
                                                    excluded_subtrees=None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()), critical=False)
                .sign(self._key, hashes.SHA256()))

    def not_after(self) -> datetime.datetime:
        return self.cert.not_valid_after_utc

    def renew_due(self, now: Optional[datetime.datetime] = None) -> bool:
        """Its certificate has CA_RENEW_LEFT_DAYS or fewer days left (or has ended)."""
        return self.not_after() - (now or _now()) <= datetime.timedelta(days=CA_RENEW_LEFT_DAYS)

    def renewed(self, now: Optional[datetime.datetime] = None) -> tuple[Any, bytes]:
        """A new certificate for the same key, name and constraints, and its PEM; nothing changes until use()."""
        cert = self._issue(now or _now())
        return cert, cert.public_bytes(self._ser.Encoding.PEM)

    def use(self, cert: Any) -> None:
        """The certificate the leaves name in their chains from now on (the one renewed() made); the leaves made under
        the one before are made again at their next use."""
        with self._lock:
            self.cert = cert
            self.pem = cert.public_bytes(self._ser.Encoding.PEM)
            self._leaves.clear()

    def key_pem(self) -> bytes:
        """The CA's key, for a sandbox's saved state only (Shim.save, decision D20); never logged."""
        ser = self._ser
        return self._key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())

    def server_context(self, host: str) -> ssl.SSLContext:
        """The guest side of an intercepted connection to `host` (a bound host): TLS 1.2 or later, HTTP/1.1 only."""
        import time

        if host not in self.hosts:
            raise SecretError(f"{host} is not a bound host")
        with self._lock:
            hit = self._leaves.get(host)
            if hit is not None and hit[0] > time.time() + 3600:
                return hit[1]
            ctx = self._leaf_context(host)
            self._leaves[host] = (time.time() + LEAF_S, ctx)
            return ctx

    def _leaf_context(self, host: str) -> ssl.SSLContext:
        x509, ser = self._x509, self._ser
        key = self._ec.generate_private_key(self._ec.SECP256R1())
        now = _now()
        cert = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(self._oid.COMMON_NAME, host)]))
                .issuer_name(self._name).public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(hours=1))
                .not_valid_after(now + datetime.timedelta(seconds=LEAF_S))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                             data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                             crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                               critical=False)
                .sign(self._key, self._hashes.SHA256()))
        pem = cert.public_bytes(ser.Encoding.PEM) + self.pem + key.private_bytes(
            ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["http/1.1"])
        # ssl loads a key only from a file: one of the owner process's own (its directory is root's, 0700), removed
        # at once; the leaf's key is not the secret and lives a day
        d = self.workdir / "tls"
        d.mkdir(mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=d, prefix="leaf-", suffix=".pem")
        try:
            os.write(fd, pem)
            os.close(fd)
            ctx.load_cert_chain(path)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return ctx


class Interceptor:
    """The secrets a sandbox's egress proxy swaps in, by bound host, with the sandbox's CA."""

    def __init__(self, secrets: list[dict[str, Any]], workdir: pathlib.Path, upstream_ca_file: Optional[str] = None,
                 ca: Optional[tuple[bytes, bytes]] = None):
        """`ca`: (key PEM, certificate PEM) of the sandbox's CA as saved (Authority), else a new one."""
        self.by_host: dict[str, list[tuple[str, str, str]]] = {}
        for s in secrets:
            for h in s["hosts"]:
                self.by_host.setdefault(h, []).append((s["name"], s["placeholder"], s["value"]))
        self.authority = Authority(list(self.by_host), workdir, *(ca or (None, None)))
        ctx = ssl.create_default_context(cafile=upstream_ca_file)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["http/1.1"])
        self.client_context = ctx

    def bound(self, host: str) -> bool:
        return host in self.by_host

    def names(self, host: str) -> list[str]:
        return [n for n, _, _ in self.by_host.get(host, [])]

    def rewriter(self, host: str) -> "RequestRewriter":
        return RequestRewriter(host, self.by_host.get(host, []))


class Refused(Exception):
    """A request the proxy does not pass to a bound host; fixed words (logged as `egress.error`)."""


class RequestRewriter:
    """HTTP/1.1 requests from the guest to bound host `host`: each request's header values get the placeholders of
    secrets bound to this host replaced by their values; the request line and bodies pass as they are. Requests whose
    Host is not `host`, whose target is not origin-form, whose headers fold or are over MAX_HEAD, or whose framing is
    ambiguous, and CONNECT, are refused (Refused): the connection is closed. After an Upgrade request (and its body)
    the rest passes untouched. `feed` returns the bytes to send upstream."""

    def __init__(self, host: str, secrets: list[tuple[str, str, str]]):
        self.host = host
        self.secrets = secrets
        self.buf = bytearray()
        self.state = "head"         # head, body, chunk-size, chunk-data, chunk-crlf, trailers, raw
        self.after = "head"         # what follows the current request's body: the next head, or raw (an upgrade)
        self.left = 0
        self.requests = 0
        self.replaced = 0
        self.used: set[str] = set()

    def feed(self, data: bytes) -> bytes:
        self.buf += data
        out = bytearray()
        while self.buf:
            if self.state == "raw":
                out += self.buf
                self.buf.clear()
            elif self.state == "head":
                i = self.buf.find(b"\r\n\r\n")
                if i < 0:
                    if len(self.buf) > MAX_HEAD:
                        raise Refused("request headers over 64 KiB")
                    break
                if i + 4 > MAX_HEAD:
                    raise Refused("request headers over 64 KiB")
                head = bytes(self.buf[:i + 4])
                del self.buf[:i + 4]
                out += self._head(head)
            elif self.state == "body":
                n = min(self.left, len(self.buf))
                out += self.buf[:n]
                del self.buf[:n]
                self.left -= n
                if self.left == 0:
                    self.state = self.after
            elif self.state == "chunk-size":
                i = self.buf.find(b"\r\n")
                if i < 0:
                    if len(self.buf) > 1024:
                        raise Refused("a chunk size line over 1 KiB")
                    break
                line = bytes(self.buf[:i])
                if b"\n" in line or b"\r" in line:
                    raise Refused("a bare CR or LF in a chunk size line")
                size = line.split(b";", 1)[0].strip()
                if not size or not re.fullmatch(rb"[0-9A-Fa-f]{1,16}", size):
                    raise Refused("a bad chunk size")
                out += self.buf[:i + 2]
                del self.buf[:i + 2]
                self.left = int(size, 16)
                self.state = "chunk-data" if self.left else "trailers"
            elif self.state == "chunk-data":
                n = min(self.left, len(self.buf))
                out += self.buf[:n]
                del self.buf[:n]
                self.left -= n
                if self.left == 0:
                    self.state = "chunk-crlf"
            elif self.state == "chunk-crlf":
                if len(self.buf) < 2:
                    break
                if bytes(self.buf[:2]) != b"\r\n":
                    raise Refused("a chunk without its CRLF")
                out += self.buf[:2]
                del self.buf[:2]
                self.state = "chunk-size"
            elif self.state == "trailers":
                i = self.buf.find(b"\r\n")
                if i < 0:
                    if len(self.buf) > MAX_HEAD:
                        raise Refused("trailers over 64 KiB")
                    break
                line = bytes(self.buf[:i])
                if b"\n" in line or b"\r" in line:
                    raise Refused("a bare CR or LF in the trailers")
                out += self.buf[:i + 2]
                del self.buf[:i + 2]
                if not line:
                    self.state = self.after
        return bytes(out)

    def _head(self, head: bytes) -> bytes:
        try:
            text = head.decode("latin-1")
        except UnicodeDecodeError:          # latin-1 decodes every byte; kept for clarity
            raise Refused("request headers are not text")
        lines = text[:-4].split("\r\n")
        # a CR or LF left after the split is a line end another parser may honour (RFC 9112 lets a recipient take a
        # bare LF), where this one would not: the two would frame the requests differently, and a placeholder's
        # value could land in a body the host echoes back (security review of 118efbb, finding 1)
        if any("\r" in x or "\n" in x for x in lines):
            raise Refused("a bare CR or LF in the request headers")
        request_line = lines[0]
        parts = request_line.split(" ")
        if len(parts) != 3 or parts[2] != "HTTP/1.1":
            raise Refused("not an HTTP/1.1 request line")
        method, target = parts[0], parts[1]
        self.requests += 1
        upgrade = False
        if method == "CONNECT":
            raise Refused("CONNECT to a bound host")
        if not (target.startswith("/") or (method == "OPTIONS" and target == "*")):
            raise Refused("a request target that is not origin-form")
        host_values, cl_values, te_values = [], [], []
        new_lines = [request_line]
        for line in lines[1:]:
            if not line or line[0] in " \t":
                raise Refused("folded or empty header lines")
            if ":" not in line:
                raise Refused("a header line without a colon")
            name, value = line.split(":", 1)
            if not name or name != name.strip() or any(c in name for c in " \t"):
                raise Refused("a bad header name")
            lname = name.lower()
            v = value.strip()
            if lname == "host":
                host_values.append(v.lower())
            elif lname == "content-length":
                cl_values.append(v)
            elif lname == "transfer-encoding":
                te_values.append(v.lower())
            elif lname == "upgrade":
                upgrade = True
            if lname not in ("host", "content-length", "transfer-encoding"):
                for sname, ph, val in self.secrets:
                    if ph in value:
                        n = value.count(ph)
                        value = value.replace(ph, val)
                        self.replaced += n
                        self.used.add(sname)
                line = f"{name}:{value}"
            new_lines.append(line)
        if len(host_values) != 1 or host_values[0] not in (self.host, f"{self.host}:443"):
            raise Refused("its Host is not the bound host")
        if te_values and cl_values:
            raise Refused("both Transfer-Encoding and Content-Length")
        if te_values:
            codings = [c.strip() for v in te_values for c in v.split(",")]
            if codings != ["chunked"]:
                raise Refused("a Transfer-Encoding other than chunked")
            self.state = "chunk-size"
        elif cl_values:
            if len(set(cl_values)) != 1 or not re.fullmatch(r"[0-9]{1,15}", cl_values[0]):
                raise Refused("a bad or repeated Content-Length")
            self.left = int(cl_values[0])
            self.state = "body" if self.left else "head"
        else:
            self.state = "head"
        # after an Upgrade request (and its body) the upgraded protocol's bytes follow: copied, never rewritten
        self.after = "raw" if upgrade else "head"
        if self.state == "head":
            self.state = self.after
        return ("\r\n".join(new_lines) + "\r\n\r\n").encode("latin-1")

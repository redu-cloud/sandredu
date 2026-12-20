"""A moved sandbox's files from the old host's data path to the new host (decision D26, sandredu/agent/moves.py):
over TLS only with the old host's certificate checked (decision D28), under the move's one-time token, holes kept,
each file's digest checked, and nothing written outside the new directory whatever the manifest says."""

import datetime
import http.client
import ipaddress
import os
import pathlib
import ssl

import pytest

from sandredu.agent import moves
from sandredu.agent.datapath import DataPathServer
from sandredu.common.datapath import derive_host_key

SECRET = "s" * 32


def _ca_and_cert(d: pathlib.Path, name: str = "localhost") -> tuple[str, str, str]:
    """A CA, and a certificate it signed for `name` and 127.0.0.1: (ca, cert, key) file paths."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)

    def cert(subject, issuer, key, sign_key, ca: bool, sans=None):
        b = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
             .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
             .public_key(key.public_key()).serial_number(x509.random_serial_number())
             .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
             .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
        if sans:
            b = b.add_extension(x509.SubjectAlternativeName(sans), critical=False)
        return b.sign(sign_key, hashes.SHA256())

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = cert(f"test CA {d.name}", f"test CA {d.name}", ca_key, ca_key, True)
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = cert(name, f"test CA {d.name}", key, ca_key, False,
                [x509.DNSName(name), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    paths = (d / "ca.pem", d / "cert.pem", d / "key.pem")
    paths[0].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths[1].write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    paths[2].write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return tuple(str(p) for p in paths)


class _Manager:
    def __init__(self):
        self.moves = moves.MoveOffers()


@pytest.fixture
def tls_dir(tmp_path):
    d = tmp_path / "tls"
    d.mkdir()
    return d


@pytest.fixture
def old_host(tls_dir):
    ca, cert, key = _ca_and_cert(tls_dir)
    mgr = _Manager()
    srv = DataPathServer(mgr, "127.0.0.1", 0, derive_host_key(SECRET, "a"), 60, cert_file=cert, key_file=key,
                         accepted=[])
    srv.start()
    yield mgr, f"https://localhost:{srv.server_address[1]}", ca
    srv.shutdown()
    srv.server_close()


def _tree(root: pathlib.Path) -> dict[str, bytes]:
    """A sandbox directory as a save leaves one, small: a dense memory file, a sparse scratch disk, a log."""
    (root / "suspended").mkdir(parents=True)
    (root / "sub" / "deep").mkdir(parents=True)
    mem = os.urandom(3 * 1024 * 1024 + 17)
    (root / "suspended" / "mem").write_bytes(mem)
    with open(root / "suspended" / "scratch.ext4", "wb") as f:
        f.truncate(64 * 1024 * 1024)                       # mostly a hole
        f.seek(4096)
        f.write(b"superblock" * 100)
        f.seek(40 * 1024 * 1024)
        f.write(os.urandom(200_000))
    (root / "events.jsonl").write_bytes(b'{"seq": 1}\n')
    (root / "empty").write_bytes(b"")
    (root / "sub" / "deep" / "x").write_bytes(b"deep")
    os.chmod(root / "events.jsonl", 0o640)
    return {p: (root / p).read_bytes() for p in ("suspended/mem", "suspended/scratch.ext4", "events.jsonl", "empty",
                                                 "sub/deep/x")}


def test_a_sandbox_directory_arrives_whole_with_its_holes_and_modes(tmp_path, old_host):
    mgr, url, ca = old_host
    src, dest = tmp_path / "a" / "sb1", tmp_path / "b" / "sb1"
    want = _tree(src)
    (tmp_path / "b").mkdir()
    m = moves.build_manifest(src, extra={"shim": {"engine": "firecracker"}})
    scratch = next(f for f in m["files"] if f["path"] == "suspended/scratch.ext4")
    assert 1 <= len(scratch["extents"]) <= 4 and sum(n for _o, n in scratch["extents"]) < 2 * 1024 * 1024, scratch
    mgr.moves.offer("move-1", "sb1", moves.token_hash("tok-1"), src, m)
    r = moves.pull(url, "move-1", "tok-1", dest, ca, part_bytes=1024 * 1024)
    assert r["files"] == 5 and r["bytes"] == m["bytes"] and r["manifest"]["extra"] == {"shim": {"engine": "firecracker"}}
    for rel, data in want.items():
        assert (dest / rel).read_bytes() == data, rel
    st = os.stat(dest / "suspended" / "scratch.ext4")
    assert st.st_size == 64 * 1024 * 1024 and st.st_blocks * 512 < 8 * 1024 * 1024        # the hole stayed a hole
    assert os.stat(dest / "events.jsonl").st_mode & 0o777 == 0o640


def test_a_wrong_or_expired_token_gets_nothing_and_writes_nothing(tmp_path, old_host):
    mgr, url, ca = old_host
    src = tmp_path / "a"
    _tree(src)
    mgr.moves.offer("move-1", "sb1", moves.token_hash("tok-1"), src, moves.build_manifest(src))
    with pytest.raises(moves.MoveFailed):
        moves.pull(url, "move-1", "not-the-token", tmp_path / "b1", ca)
    with pytest.raises(moves.MoveFailed):
        moves.pull(url, "move-2", "tok-1", tmp_path / "b2", ca)              # another move's id
    assert not (tmp_path / "b1").exists() and not (tmp_path / "b2").exists()
    mgr.moves.offer("move-3", "sb1", moves.token_hash("tok-3"), src, moves.build_manifest(src), ttl_s=0)
    with pytest.raises(moves.MoveFailed):
        moves.pull(url, "move-3", "tok-3", tmp_path / "b3", ca)
    mgr.moves.drop(sandbox_id="sb1")
    with pytest.raises(moves.MoveFailed):
        moves.pull(url, "move-1", "tok-1", tmp_path / "b4", ca)


def test_tls_only_both_ways(tmp_path, old_host, tls_dir):
    mgr, url, ca = old_host
    src = tmp_path / "a"
    _tree(src)
    mgr.moves.offer("move-1", "sb1", moves.token_hash("tok-1"), src, moves.build_manifest(src))
    with pytest.raises(moves.MoveRefused, match="TLS"):
        moves.pull(url.replace("https://", "http://"), "move-1", "tok-1", tmp_path / "b1", ca)
    with pytest.raises(moves.MoveRefused, match="ca_file"):
        moves.pull(url, "move-1", "tok-1", tmp_path / "b2", "")
    other = tmp_path / "other-ca"
    other.mkdir()
    wrong_ca, _c, _k = _ca_and_cert(other)
    with pytest.raises(ssl.SSLError):                                   # a certificate the new host does not trust
        moves.pull(url, "move-1", "tok-1", tmp_path / "b3", wrong_ca)
    assert not any((tmp_path / n).exists() for n in ("b1", "b2", "b3"))
    # a plain listener serves no move, whatever the token
    mgr2 = _Manager()
    mgr2.moves.offer("move-1", "sb1", moves.token_hash("tok-1"), src, moves.build_manifest(src))
    plain = DataPathServer(mgr2, "127.0.0.1", 0, derive_host_key(SECRET, "a"), 60, accepted=[])
    plain.start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", plain.server_address[1], timeout=10)
        c.request("GET", "/v1/move/move-1/manifest", headers={"Authorization": "Bearer tok-1"})
        assert c.getresponse().status == 404
        c.close()
    finally:
        plain.shutdown()
        plain.server_close()


def test_a_file_changed_after_the_manifest_fails_the_pull(tmp_path, old_host):
    mgr, url, ca = old_host
    src = tmp_path / "a"
    _tree(src)
    mgr.moves.offer("move-1", "sb1", moves.token_hash("tok-1"), src, moves.build_manifest(src))
    with open(src / "suspended" / "mem", "r+b") as f:                    # same size, other bytes
        f.write(b"X" * 100)
    with pytest.raises(moves.MoveFailed, match="digest"):
        moves.pull(url, "move-1", "tok-1", tmp_path / "b", ca)


@pytest.mark.parametrize("bad", [
    {"files": [{"path": "../escape", "size": 1, "mode": 0o600, "extents": [[0, 1]], "digest": "x"}]},
    {"files": [{"path": "/etc/passwd", "size": 1, "mode": 0o600, "extents": [[0, 1]], "digest": "x"}]},
    {"dirs": [{"path": "a/../../b", "mode": 0o700}]},
    {"links": [{"path": "l", "target": "/etc/shadow"}]},
    {"links": [{"path": "sub/l", "target": "../../outside"}]},
    {"files": [{"path": "f", "size": 10, "mode": 0o600, "extents": [[5, 10]], "digest": "x"}]},
    {"version": 99},
])
def test_a_manifest_that_would_write_outside_the_directory_is_refused(tmp_path, old_host, bad):
    mgr, url, ca = old_host
    src = tmp_path / "a"
    _tree(src)
    m = {**moves.build_manifest(src), "dirs": [], "files": [], "links": [], **bad}
    mgr.moves.offer("move-1", "sb1", moves.token_hash("tok-1"), src, m)
    with pytest.raises(moves.MoveRefused):
        moves.pull(url, "move-1", "tok-1", tmp_path / "b" / "sb1", ca)
    assert not (tmp_path / "b").exists() and not (tmp_path / "escape").exists()


def test_parts_are_served_only_inside_their_file_and_bounded(tmp_path, monkeypatch):
    src = tmp_path / "a"
    _tree(src)
    m = moves.build_manifest(src)
    offer = {"manifest": m, "root": src}
    i = next(n for n, f in enumerate(m["files"]) if f["path"] == "events.jsonl")
    assert b"".join(moves.read_part(offer, i, 0, 4)) == b'{"seq'
    for args in ((i, 0, 11), (i, 5, 2), (99, 0, 0), (-1, 0, 0)):
        with pytest.raises(ValueError):
            b"".join(moves.read_part(offer, *args))
    mem = next(n for n, f in enumerate(m["files"]) if f["path"] == "suspended/mem")
    monkeypatch.setattr(moves, "PART_BYTES", 1024 * 1024)
    assert len(b"".join(moves.read_part(offer, mem, 0, moves.PART_BYTES - 1))) == moves.PART_BYTES
    with pytest.raises(ValueError):
        b"".join(moves.read_part(offer, mem, 0, moves.PART_BYTES))         # one byte over the bound


def test_a_directory_with_a_link_is_not_offered_and_links_are_never_made(tmp_path):
    # review of the moves, finding 6: chained links in a manifest could each pass a check of their own text and still
    # lead a later write outside the new directory; a sandbox's directory holds none, so none is carried
    src = tmp_path / "a"
    _tree(src)
    os.symlink("events.jsonl", src / "log-link")
    with pytest.raises(moves.MoveRefused, match="link"):
        moves.build_manifest(src)
    with pytest.raises(moves.MoveRefused, match="links"):
        moves._check_manifest({"version": moves.MANIFEST_VERSION, "dirs": [], "files": [],
                               "links": [{"path": "a", "target": "."}]})


def test_the_token_is_the_new_hosts_own_and_the_old_host_keeps_only_its_hash(tmp_path, old_host):
    # review of the moves, finding 7: what crosses RPC is the hash; a token made from another key is refused
    mgr, url, ca = old_host
    src = tmp_path / "a"
    _tree(src)
    token = moves.move_token("key-of-the-new-host", "move-1", "sb1")
    mgr.moves.offer("move-1", "sb1", moves.token_hash(token), src, moves.build_manifest(src))
    assert mgr.moves._offers["move-1"]["token"] != token.encode()
    with pytest.raises(moves.MoveFailed):
        moves.pull(url, "move-1", moves.move_token("key-of-another-host", "move-1", "sb1"), tmp_path / "b1", ca)
    assert moves.pull(url, "move-1", token, tmp_path / "b2", ca)["files"] == 5


def test_an_offer_lives_as_long_as_the_conductor_waits_for_a_take():
    # review of the moves, finding 10
    from sandredu.agent.rpcapi import AgentAPI

    assert moves.OFFER_TTL_S >= AgentAPI.MOVE_TAKE_RPC_S

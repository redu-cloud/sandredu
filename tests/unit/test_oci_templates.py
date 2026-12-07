"""Templates from container images (docs/oci-templates.md): references, the final tree, the root filesystem made
without root and without following any link of the image on the host, and the limits."""

import os
import pathlib
import subprocess

import pytest

from sandredu.templates import build as tbuild
from sandredu.templates import oci
from tests.unit import oci_fixtures as fx


def _debugfs(image: pathlib.Path, cmd: str) -> str:
    p = subprocess.run(["debugfs", "-R", cmd, str(image)], capture_output=True, text=True)
    return p.stdout + p.stderr


def _stat(image: pathlib.Path, path: str) -> dict:
    out = _debugfs(image, f"stat {path}")
    info = {}
    for tok in ("Mode:", "User:", "Group:", "Type:"):
        i = out.find(tok)
        if i >= 0:
            info[tok[:-1].lower()] = out[i + len(tok):].split()[0]
    info["raw"] = out
    return info


def _cat(image: pathlib.Path, path: str) -> bytes:
    return subprocess.run(["debugfs", "-R", f"cat {path}", str(image)], capture_output=True).stdout


@pytest.fixture
def guest_agent(tmp_path):
    p = tmp_path / "sandredu-guest"
    p.write_bytes(b"\x7fELF fake guest agent\n")
    p.chmod(0o755)
    return str(p)


def test_references_are_read_as_docker_reads_them():
    r = oci.parse_reference("python:3.12-slim")
    assert (r.registry, r.repository, r.tag, r.digest, r.api_host) == \
        ("docker.io", "library/python", "3.12-slim", None, "registry-1.docker.io")
    r = oci.parse_reference("ghcr.io/owner/tool@sha256:" + "ab" * 32)
    assert (r.registry, r.repository, r.ref) == ("ghcr.io", "owner/tool", "sha256:" + "ab" * 32)
    r = oci.parse_reference("registry.example.com:5000/team/img:v1")
    assert (r.registry, r.repository, r.tag) == ("registry.example.com:5000", "team/img", "v1")
    assert oci.parse_reference("user/img").repository == "user/img"
    for bad in ("", " x", "UPPER/case", "a/../b", "x:bad tag", "x@sha256:12", "a//b", "x" * 600, "x:" + "t" * 200):
        with pytest.raises(oci.BuildError):
            oci.parse_reference(bad)


@pytest.mark.parametrize("ip,ok", [("8.8.8.8", True), ("2606:4700::1111", True), ("10.1.2.3", False),
                                   ("127.0.0.1", False), ("169.254.169.254", False), ("100.64.0.1", False),
                                   ("192.168.1.1", False), ("172.16.5.5", False), ("::1", False),
                                   ("fd00::1", False), ("fe80::1", False), ("::ffff:10.0.0.1", False),
                                   ("0.0.0.0", False), ("224.0.0.1", False), ("not-an-ip", False)])
def test_only_public_addresses_are_reachable(ip, ok):
    assert oci.public_address(ip) is ok


def test_a_deny_list_narrows_the_public_addresses():
    import ipaddress

    assert not oci.public_address("8.8.8.8", (ipaddress.ip_network("8.8.0.0/16"),))


def test_the_tree_applies_whiteouts_and_opaque_directories_and_keeps_links_inside(tmp_path):
    img = fx.tricky_image(str(tmp_path / "canary"))
    tree = oci.Tree(oci.Limits())
    arch = oci.OCIArchive(fx.oci_archive(img, str(tmp_path / "img.tar")))
    manifest, _ = arch.manifest()
    for i, desc in enumerate(manifest["layers"]):
        p = tmp_path / f"{i}.tar"
        with open(p, "wb") as f:
            arch.blob_to(desc, f, [1 << 30])
        with oci.open_layer(str(p), desc["mediaType"], [1 << 30]) as tf:
            tree.apply_layer(tf, i)
    tree.check_links()
    e = tree.entries
    assert "var/cache/old.bin" not in e and e["var/cache/new.bin"].kind == "file"      # opaque
    assert "var/log/a.log" not in e and e["var/log"].kind == "dir"                      # whiteout
    assert e["usr/lib/libc.so.6"].kind == "file" and "lib/libc.so.6" not in e            # through lib -> usr/lib
    # the image's links to the host's canary land inside the tree, where the image itself would see them
    canary = str(tmp_path / "canary").lstrip("/")
    assert e[f"{canary}/pwned.txt"].kind == "file" and e[f"{canary}/pwned2.txt"].kind == "file"
    assert e["usr/bin/su"].mode == 0o4755 and e["usr/bin/su-hard"].kind == "hardlink"
    assert e["home/app/data.txt"].uid == 1000 and "dev/sda" not in e and tree.skipped["device"] == 1


def test_an_image_becomes_a_root_filesystem_without_following_its_links_on_the_host(tmp_path, guest_agent):
    canary = tmp_path / "canary"
    canary.mkdir()
    img = fx.tricky_image(str(canary))
    arch = oci.OCIArchive(fx.oci_archive(img, str(tmp_path / "img.tar")))
    lines = []
    r = tbuild.Builder(tmp_path / "work", guest_agent, log=lines.append).rootfs(arch)
    assert list(canary.iterdir()) == []                         # nothing was written on the host through a link
    img_path = r.rootfs
    assert r.digest == img["digest"] and r.files > 20 and r.rootfs_bytes == img_path.stat().st_size
    st = _stat(img_path, "/usr/bin/su")
    assert st["mode"] == "04755" and st["user"] == "0", st["raw"]
    st = _stat(img_path, "/home/app/data.txt")
    assert (st["user"], st["group"], st["mode"]) == ("1000", "1000", "0600"), st["raw"]
    assert _stat(img_path, "/home/app")["user"] == "1000"
    assert _cat(img_path, "/usr/sbin/sandredu-guest") == b"\x7fELF fake guest agent\n"       # /sbin -> usr/sbin
    assert _stat(img_path, "/usr/sbin/sandredu-guest")["mode"] == "0755"
    assert _cat(img_path, "/etc/resolv.conf") == b"nameserver 169.254.0.1\n"    # the image's link replaced
    assert _stat(img_path, "/etc/resolv.conf")["type"] == "regular"
    assert _cat(img_path, "/etc/hostname") == b"sandbox\n"
    env = _cat(img_path, "/etc/sandredu/image.env").decode()
    assert env == "PATH=/opt/conda/bin:/usr/local/bin:/usr/bin:/bin\nPYTHON_VERSION=3.12.7\n"   # the bad ones left out
    assert b"export PATH=/opt/conda/bin" in _cat(img_path, "/etc/profile.d/00-sandredu-image-env.sh")
    assert "symlink" in _stat(img_path, "/bin")["type"] or "symlink" in _stat(img_path, "/bin")["raw"]
    assert "Fast link dest: \"usr/bin\"" in _stat(img_path, "/bin")["raw"]
    assert _cat(img_path, "/var/cache/new.bin") == b"new" and "File not found" in _stat(img_path, "/var/cache/old.bin")["raw"]
    assert _cat(img_path, f"{canary}/pwned.txt") == b"written through a link\n"     # inside the image, harmless
    for d in ("overlay", "newroot", "lower", "root", "proc", "sys", "dev", "run", "tmp"):
        assert _stat(img_path, "/" + d)["type"] == "directory", d
    assert "Links: 2" in _stat(img_path, "/usr/bin/su-hard")["raw"]
    assert subprocess.run(["e2fsck", "-fn", str(img_path)], capture_output=True).returncode == 0
    assert any("final tree" in x for x in lines) and not (tmp_path / "work" / "root").exists()


@pytest.mark.parametrize("change,reason", [
    ({"max_layers": 1}, "layers; this cloud builds at most 1"),
    ({"max_download_bytes": 100}, "max_download_bytes"),
    ({"max_unpacked_bytes": 10}, "max_unpacked_bytes"),
    ({"max_files": 5}, "max_files"),
    ({"max_read_bytes": 1000}, "max_read_bytes"),
])
def test_limits_fail_the_build_with_the_limit_named(tmp_path, guest_agent, change, reason):
    img = fx.tricky_image(str(tmp_path / "canary"))
    arch = oci.OCIArchive(fx.oci_archive(img, str(tmp_path / "img.tar")))
    with pytest.raises(oci.BuildError, match=reason):
        tbuild.Builder(tmp_path / "work", guest_agent, limits=oci.Limits(**change)).rootfs(arch)


def test_a_bomb_of_zeros_stops_at_the_read_limit(tmp_path, guest_agent):
    big = fx.layer([fx.member("zeros", data=b"\0" * (8 * 1024 * 1024))])
    arch = oci.OCIArchive(fx.oci_archive(fx.image([big]), str(tmp_path / "img.tar")))
    with pytest.raises(oci.BuildError, match="max_read_bytes"):
        tbuild.Builder(tmp_path / "work", guest_agent, limits=oci.Limits(max_read_bytes=1024 * 1024)).rootfs(arch)


@pytest.mark.parametrize("members,reason", [
    ([fx.member("a/../../etc/passwd", data=b"x")], "path with .."),
    ([fx.member("loop", "symlink", target="loop"), fx.member("loop/x", data=b"x")], "loop of symbolic links"),
    ([fx.member("f", data=b"x"), fx.member("f/under", data=b"y")], "not a directory"),
    ([fx.member("h", "hardlink", target="nowhere")], "hard link to something that is not a file"),
])
def test_bad_layers_fail_with_a_reason(tmp_path, guest_agent, members, reason):
    arch = oci.OCIArchive(fx.oci_archive(fx.image([fx.layer(members)]), str(tmp_path / "img.tar")))
    with pytest.raises(oci.BuildError, match=reason):
        tbuild.Builder(tmp_path / "work", guest_agent).rootfs(arch)


def test_zstd_and_foreign_layers_are_refused_with_a_reason(tmp_path, guest_agent):
    lb = fx.layer([fx.member("a", data=b"x")])
    for media, reason in (("application/vnd.oci.image.layer.v1.tar+zstd", "zstd"),
                          ("application/vnd.docker.image.rootfs.foreign.diff.tar.gzip", "foreign")):
        arch = oci.OCIArchive(fx.oci_archive(fx.image([lb], media_override=media), str(tmp_path / "i.tar")))
        with pytest.raises(oci.BuildError, match=reason):
            tbuild.Builder(tmp_path / f"w-{reason}", guest_agent).rootfs(arch)


def test_a_layer_that_does_not_match_its_digest_is_refused(tmp_path, guest_agent):
    img = fx.image([fx.layer([fx.member("a", data=b"x")])])
    d = next(k for k, v in img["blobs"].items() if v.startswith(b"\x1f\x8b"))
    img["blobs"][d] = fx.layer([fx.member("a", data=b"tampered")])
    with pytest.raises(oci.BuildError, match="does not match its digest|larger than its manifest"):
        tbuild.Builder(tmp_path / "work", guest_agent).rootfs(
            oci.OCIArchive(fx.oci_archive(img, str(tmp_path / "img.tar"))))


def test_without_a_guest_agent_the_build_says_it_is_not_set_up(tmp_path):
    arch = oci.OCIArchive(fx.oci_archive(fx.image([fx.layer([fx.member("a", data=b"x")])]), str(tmp_path / "i.tar")))
    with pytest.raises(oci.BuildError, match="not set up"):
        tbuild.Builder(tmp_path / "work", str(tmp_path / "missing")).rootfs(arch)


def test_files_on_the_host_stay_the_builders_and_private(tmp_path, guest_agent):
    img = fx.tricky_image(str(tmp_path / "canary"))
    arch = oci.OCIArchive(fx.oci_archive(img, str(tmp_path / "img.tar")))
    b = tbuild.Builder(tmp_path / "work", guest_agent)
    b.rootfs(arch)
    work = tmp_path / "work"
    assert oct(work.stat().st_mode & 0o777) == "0o700"
    for p in work.rglob("*"):
        assert p.lstat().st_uid == os.getuid()


def test_the_operator_command_makes_the_same_root_filesystem_from_an_archive(tmp_path, guest_agent):
    from sandredu.cmd import manage

    img = fx.tricky_image(str(tmp_path / "canary"))
    arch = fx.oci_archive(img, str(tmp_path / "img.tar"))
    out = tmp_path / "out"
    import argparse
    args = argparse.Namespace(source=f"oci-archive:{arch}", out=str(out), guest_agent=guest_agent,
                              allow_private_registry=False)
    assert manage.template_build_oci(args) == 0
    import json as _json
    info = _json.loads((out / "build.json").read_text())
    assert info["digest"] == img["digest"] and info["rootfs"] == "rootfs.ext4" and len(info["rootfs_sha256"]) == 64
    assert sorted(p.name for p in out.iterdir()) == ["build.json", "rootfs.ext4"]
    assert _cat(out / "rootfs.ext4", "/usr/sbin/sandredu-guest") == b"\x7fELF fake guest agent\n"
    assert manage.template_build_oci(args) == 2                                  # not empty

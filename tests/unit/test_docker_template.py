"""The docker template recipe (templates/docker): what can be checked without podman or a VM.

Its behaviour in a microVM (dockerd started by the boot hook, Docker's data on the scratch disk, containers with egress
closed) is checked by tools/check_template_boot.py in the test VM (docs/template-boot-test.md); its build checks the
local image archive with podman. Here: the scripts parse, Docker's data can never land on the overlay root, dockerd
starts at boot through the guest's boot hooks, the sizes and the warm-up agree between the build and the operator
steps, and the image archive generator makes a well-formed, reproducible `docker save` archive.
"""

from __future__ import annotations

import hashlib
import io
import json
import pathlib
import re
import shutil
import subprocess
import tarfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
T = ROOT / "templates" / "docker"
BIN = T / "rootfs" / "usr" / "local" / "bin"
HOOK = T / "rootfs" / "etc" / "sandredu" / "boot.d" / "50-docker"
GEN = T / "tools" / "make-image-archive"
SCRIPTS = [T / "build.sh", BIN / "docker-start", BIN / "docker-stop", HOOK, GEN]


def _read(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_scripts_parse_and_are_executable(script):
    assert script.stat().st_mode & 0o111, f"{script} is not executable"
    shell = "sh" if _read(script).startswith("#!/bin/sh") else "bash"
    subprocess.run([shell, "-n", str(script)], check=True)


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_scripts_pass_shellcheck_warnings():
    subprocess.run(["shellcheck", "-S", "warning", *map(str, SCRIPTS)], check=True)


def test_boot_hook_runs_docker_start_and_the_guest_starts_boot_hooks():
    hook = _read(HOOK)
    assert hook.splitlines()[-1] == "exec /usr/local/bin/docker-start"
    # the name is one the guest's init runs (run-parts names), and init starts that directory at every boot
    assert re.fullmatch(r"[A-Za-z0-9_-]+", HOOK.name)
    main = _read(ROOT / "guest" / "src" / "main.rs")
    assert 'const BOOT_HOOK_DIR: &str = "/etc/sandredu/boot.d";' in main
    init = main[main.index("fn init_main() -> ! {"):]
    assert "start_boot_hooks(Path::new(BOOT_HOOK_DIR), Path::new(BOOT_LOG_DIR));" in init[:init.index("loop {")]
    # the build refuses a guest agent without boot hooks, and checks the hook is in the root filesystem
    build = _read(T / "build.sh")
    assert 'grep -q /etc/sandredu/boot.d "$GUEST_BIN"' in build
    assert "etc/sandredu/boot.d/50-docker" in build


def test_docker_data_is_on_the_scratch_disk_never_on_the_overlay_root():
    s = _read(BIN / "docker-start")
    assert "SCRATCH_DEV=${DOCKER_SCRATCH_DEV:-/dev/vdb}" in s and "SCRATCH=/run/sandredu-scratch" in s
    assert 'mount --bind "$SCRATCH/docker" "$DATA"' in s and "DATA=/var/lib/docker" in s
    # the check comes before dockerd can start, and refuses an overlay, a tmpfs or no mount at all
    check = s.index('fstype=$(findmnt -no FSTYPE --mountpoint "$DATA")')
    refuse = s.index('overlay | tmpfs | "") fail')
    start = s.index("setsid -f dockerd")
    assert check < refuse < start
    # and dockerd must report overlay2 (not vfs, not the containerd store) or the run fails
    assert '[ "$driver" = overlay2 ] || fail' in s
    daemon = json.loads(_read(T / "rootfs" / "etc" / "docker" / "daemon.json"))
    assert daemon["storage-driver"] == "overlay2"
    assert daemon["log-opts"]["max-size"] and daemon["log-opts"]["max-file"]   # logs cannot fill the sandbox's disk
    # the root filesystem holds no Docker data, only the mount point
    assert 'rm -rf "$R/var/lib/docker" "$R/var/lib/containerd"; install -d -m 0710 "$R/var/lib/docker"' in \
        _read(T / "build.sh")


def test_waits_count_on_the_guests_uptime_not_the_wall_clock():
    # a claim sets the clock of a restored VM forward; a run a snapshot caught half way must keep its time
    for script in (BIN / "docker-start", ROOT / "templates" / "desktop-browser" / "rootfs" / "usr" / "local" / "bin" /
                   "desktop-start"):
        s = _read(script)
        assert "read -r u _ </proc/uptime" in s, script
        assert 'deadline=$(( $(uptime_s) + WAIT_S ))' in s, script
        assert '[ "$(uptime_s)" -lt "$deadline" ]' in s, script
        assert not re.search(r"\$SECONDS\"? -lt|SECONDS \+", s), script
    assert "timeout 60 docker run" not in _read(BIN / "docker-start")      # coreutils timeout counts on the clock


def test_one_run_at_a_time_and_nothing_started_keeps_the_lock_or_the_pipes():
    s = _read(BIN / "docker-start")
    assert "flock 9" in s
    assert re.search(r'setsid -f dockerd >>"\$LOG_DIR/dockerd\.log" 2>&1 </dev/null 9>&-', s)
    # the warm-up must not leave dockerd half started: the script waits for the daemon and runs a container
    assert 'wait_for "dockerd" daemon_answers' in s
    assert "docker run --rm \"$first_tag\" echo container-ran" in s


def test_images_are_loaded_from_the_template_when_a_tag_is_missing():
    s = _read(BIN / "docker-start")
    assert "IMAGES_DIR=${DOCKER_IMAGES_DIR:-/usr/local/share/docker-images}" in s
    assert 'if ! docker image inspect "${tags[@]}"' in s and 'docker load -q -i "$archive"' in s
    c = _read(T / "Containerfile")
    assert "/usr/local/share/docker-images/busybox" in c and "local/busybox:latest" in c
    assert "busybox-static" in c


def test_operator_steps_match_the_build():
    build = _read(T / "build.sh")
    readme = _read(T / "README.md")
    assert '"vcpus": 2' in build and '"memory_mb": 2048' in build and '"disk_gb": 10' in build
    assert '"warmup": [["/usr/local/bin/docker-start"]]' in build
    step = readme[readme.index("openstack sandbox template create docker"):]
    step = step[:step.index("```")]
    for part in ("--vcpus 2", "--memory 2048", "--disk 10", "--warmup /usr/local/bin/docker-start"):
        assert part in step, part
    boot = re.search(r'BOOT_ARGS="([^"]+)"', build).group(1)
    assert "init=/sbin/sandredu-guest" in boot and "root=/dev/vda ro" in boot


def test_base_tarball_is_the_one_build_checks():
    base = re.search(r'UBUNTU_BASE="([^"]+)"', _read(T / "build.sh")).group(1)
    assert re.search(r"^ARG UBUNTU_BASE=" + re.escape(base) + "$", _read(T / "Containerfile"), re.M)
    assert re.search(r'gpgv --keyring "\$UBUNTU_KEYRING" "\$DL_UB/SHA256SUMS\.gpg" "\$DL_UB/SHA256SUMS"',
                     _read(T / "build.sh"))


def test_no_em_or_en_dashes():
    files = [*SCRIPTS, T / "README.md", T / "Containerfile", T / "rootfs" / "etc" / "docker" / "daemon.json",
             *(T / "apt").iterdir(), ROOT / "docs" / "template-boot-test.md", ROOT / "tools" / "check_template_boot.py"]
    for p in files:
        assert not re.search("[\u2013\u2014]", _read(p)), p


# the image archive generator ----------------------------------------------------------------------------------------

def _fake_busybox(d: pathlib.Path) -> pathlib.Path:
    bb = d / "busybox"
    bb.write_text("#!/bin/sh\n[ \"$1\" = --list ] && printf 'sh\\necho\\nbusybox\\nls\\n'\n")
    bb.chmod(0o755)
    return bb


def _generate(tmp: pathlib.Path, bb: pathlib.Path, base: str, *tags: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", str(GEN), str(bb), str(tmp / base), *tags], capture_output=True, text=True)


def test_archive_is_a_docker_save_archive_whose_digests_match(tmp_path):
    bb = _fake_busybox(tmp_path)
    r = _generate(tmp_path, bb, "out/busybox", "local/busybox:latest", "local/busybox:1.36.1")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "out" / "busybox.tags").read_text() == "local/busybox:latest\nlocal/busybox:1.36.1\n"
    with tarfile.open(tmp_path / "out" / "busybox.tar") as t:
        names = t.getnames()
        manifest = json.load(t.extractfile("manifest.json"))
        assert len(manifest) == 1
        m = manifest[0]
        assert m["RepoTags"] == ["local/busybox:latest", "local/busybox:1.36.1"]
        cfg_bytes = t.extractfile(m["Config"]).read()
        assert m["Config"] == hashlib.sha256(cfg_bytes).hexdigest() + ".json"
        cfg = json.loads(cfg_bytes)
        layer_bytes = t.extractfile(m["Layers"][0]).read()
    assert set(names) >= {"manifest.json", m["Config"], m["Layers"][0]}
    assert cfg["rootfs"] == {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer_bytes).hexdigest()]}
    assert cfg["os"] == "linux" and cfg["architecture"] == "amd64" and cfg["config"]["Cmd"] == ["sh"]
    assert any(e.startswith("PATH=") and "/bin" in e for e in cfg["config"]["Env"])
    with tarfile.open(fileobj=io.BytesIO(layer_bytes)) as layer:
        members = {mm.name: mm for mm in layer.getmembers()}
    assert members["bin/busybox"].isfile() and members["bin/busybox"].mode & 0o111
    for applet in ("sh", "echo", "ls"):
        assert members[f"bin/{applet}"].issym() and members[f"bin/{applet}"].linkname == "busybox"
    assert "bin/busybox" in members and not any(n.startswith(("/", "./")) for n in members)
    assert members["tmp"].mode & 0o7777 == 0o1777 and members["root"].mode & 0o777 == 0o700
    assert all(mm.uid == 0 and mm.gid == 0 for mm in members.values())
    assert "root:x:0:0:" in layer_bytes.decode("latin-1")


def test_archive_is_reproducible(tmp_path):
    bb = _fake_busybox(tmp_path)
    assert _generate(tmp_path, bb, "a/busybox", "local/busybox:latest").returncode == 0
    assert _generate(tmp_path, bb, "b/busybox", "local/busybox:latest").returncode == 0
    a = (tmp_path / "a" / "busybox.tar").read_bytes()
    b = (tmp_path / "b" / "busybox.tar").read_bytes()
    assert a == b


@pytest.mark.parametrize("tag", ["busybox", "Local/busybox:1", "local/busybox:", ":1", "a:b:c", "x y:1"])
def test_archive_refuses_bad_tags(tmp_path, tag):
    r = _generate(tmp_path, _fake_busybox(tmp_path), "out/busybox", tag)
    assert r.returncode == 2 and "tag" in r.stderr
    assert not (tmp_path / "out").exists()

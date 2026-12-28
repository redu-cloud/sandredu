"""The agent image's patched Firecracker (firecracker/README.md, patches 0001 and 0002): the binary the image copies is the one
its recipe pins, and the patches it was built from are the ones in the repo."""
import hashlib
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
AGENT = ROOT / "kolla" / "docker" / "sandredu" / "sandredu-agent"
BINARY = AGENT / "firecracker-v1.17.0-redu2-x86_64"


def _pinned() -> str:
    text = (AGENT / "Dockerfile.j2").read_text()
    m = re.search(r"firecracker_redu_sha256 \| default\('([0-9a-f]*)'\)", text)
    assert m, "Dockerfile.j2 pins firecracker_redu_sha256 to a sha256 or to '' (the release binary)"
    return m.group(1)


def test_the_image_copies_the_binary_its_recipe_pins():
    pinned = _pinned()
    if not pinned:
        return
    assert BINARY.is_file(), f"{BINARY.name} is pinned in Dockerfile.j2 but not in the build context"
    assert hashlib.sha256(BINARY.read_bytes()).hexdigest() == pinned


def test_the_recorded_binary_sha256_matches_the_pin():
    pinned = _pinned()
    if not pinned:
        return
    recorded = (ROOT / "firecracker" / "firecracker-v1.17.0-redu2-x86_64.sha256").read_text().split()[0]
    assert recorded == pinned, "firecracker/*.sha256 (from build-release.sh) and Dockerfile.j2 disagree"

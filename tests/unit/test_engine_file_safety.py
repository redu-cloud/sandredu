"""Files a VMM could replace are changed without following links (security review, finding 9): root used to chown,
chmod and truncate them by path, so a link the VMM put in their place redirected that to any file root can reach."""

import os
import stat

import pytest

from sandredu.engines import base


def test_a_link_in_place_of_a_file_is_refused(tmp_path):
    target = tmp_path / "victim"
    target.write_text("secret")
    target.chmod(0o600)
    link = tmp_path / "scratch.ext4"
    link.symlink_to(target)
    with pytest.raises(OSError):                      # ELOOP from O_NOFOLLOW
        base.own_file(link, None, None, 0o644)
    with pytest.raises(OSError):
        base.grow_file(link, 1 << 20)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600 and target.stat().st_size == 6


def test_fifos_and_extra_hard_links_are_refused(tmp_path):
    fifo = tmp_path / "mem"
    os.mkfifo(fifo)
    with pytest.raises(base.EngineError):
        base.own_file(fifo, None, None, 0o644)       # opened without blocking, then refused
    other = tmp_path / "someone-elses"
    other.write_text("x")
    other.chmod(0o600)
    hard = tmp_path / "vmstate"
    os.link(other, hard)
    with pytest.raises(base.EngineError):
        base.own_file(hard, None, None, 0o644)
    assert stat.S_IMODE(other.stat().st_mode) == 0o600
    base.own_file(hard, None, None, 0o644, single_link=False)   # files root linked on purpose (rootfs, kernel)
    assert stat.S_IMODE(other.stat().st_mode) == 0o644


def test_a_link_in_place_of_a_directory_is_refused(tmp_path):
    real = tmp_path / "etc-like"
    real.mkdir()
    real.chmod(0o755)
    (tmp_path / "snap").symlink_to(real)
    with pytest.raises(OSError):
        base.own_dir(tmp_path / "snap", None, None, 0o750)
    assert stat.S_IMODE(real.stat().st_mode) == 0o755
    d = tmp_path / "build"
    d.mkdir()
    base.own_dir(d, None, None, 0o750)
    assert stat.S_IMODE(d.stat().st_mode) == 0o750


def test_regular_files_still_work(tmp_path):
    f = tmp_path / "scratch.ext4"
    f.write_bytes(b"\0" * 10)
    base.grow_file(f, 4096)
    assert f.stat().st_size == 4096
    base.grow_file(f, 100)                            # never shrinks
    assert f.stat().st_size == 4096
    base.own_file(f, None, None, 0o640)
    assert stat.S_IMODE(f.stat().st_mode) == 0o640

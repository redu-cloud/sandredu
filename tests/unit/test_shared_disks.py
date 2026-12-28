"""A sandbox's disk as a copy that shares its snapshot's blocks (docs/admin/shared-disks.md). The kernel's part
(FICLONE) is faked here, since this repo's tests run on any filesystem; tools/check_shared_disks.py does it for real, on
XFS and with Firecracker."""

import errno
import fcntl
import logging
import os
import subprocess

import pytest

from sandredu.engines import base
from sandredu.engines import firecracker as fc
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)
from tests.unit.test_suspend import _fc


@pytest.fixture
def clones(monkeypatch):
    """FICLONE as a filesystem that shares blocks answers it (the bytes copied, every block of them): the calls."""
    seen = []

    def ioctl(out, request, src):
        assert request == 0x40049409
        assert os.fstat(out).st_size == 0
        seen.append((os.fstat(src).st_ino, os.fstat(out).st_ino))
        size = os.fstat(src).st_size
        os.pwrite(out, os.pread(src, size, 0), 0)
        return 0

    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    return seen


def refuse(monkeypatch, code):
    def ioctl(out, request, src):
        raise OSError(code, os.strerror(code))
    monkeypatch.setattr(fcntl, "ioctl", ioctl)


def no_cp(monkeypatch):
    def run(argv, **kw):
        raise AssertionError(f"ran {argv}")
    monkeypatch.setattr(subprocess, "run", run)


def snapshot_of(directory):
    directory.mkdir()
    for name in ("vmstate", "mem", fc.ROOTFS_NAME, fc.SCRATCH_NAME):
        (directory / name).write_text(name)
    return base.Snapshot(id="s", engine="firecracker", directory=directory,
                         files={"vmstate": "vmstate", "memory": "mem", "rootfs": fc.ROOTFS_NAME,
                                "scratch": fc.SCRATCH_NAME},
                         host_fingerprint="x", vcpus=1, memory_mb=512, network=False, meta={})


# -- a start from a snapshot ---------------------------------------------------------------------------------------
def test_a_start_shares_the_disk_and_copies_nothing(tmp_path, clones, monkeypatch):
    snap = snapshot_of(tmp_path / "snap")
    no_cp(monkeypatch)
    _fc(tmp_path).prepare_workdir(snap, base.VMSpec(sandbox_id="s1", workdir=tmp_path / "wd"))
    mine = tmp_path / "wd" / fc.SCRATCH_NAME
    assert clones == [(snap.path("scratch").stat().st_ino, mine.stat().st_ino)]
    assert mine.read_text() == fc.SCRATCH_NAME and mine.stat().st_ino != snap.path("scratch").stat().st_ino
    mine.write_text("the sandbox's own")                                         # a file of its own, never a link
    assert snap.path("scratch").read_text() == fc.SCRATCH_NAME


@pytest.mark.parametrize("code", [errno.EOPNOTSUPP, errno.ENOTTY, errno.EXDEV, errno.EINVAL, errno.ENOSYS])
def test_a_filesystem_that_cannot_share_gets_the_full_copy_quietly(tmp_path, monkeypatch, caplog, code):
    refuse(monkeypatch, code)
    src, dst = tmp_path / "a", tmp_path / "b"
    with open(src, "wb") as f:
        f.write(b"head" + b"\0" * (8 << 20) + b"tail")
    with caplog.at_level(logging.WARNING):
        assert fc._sparse_copy(src, dst) is False
    assert dst.read_bytes() == src.read_bytes()
    assert dst.stat().st_blocks * 512 < 1 << 20                                 # its zeros left out, as before
    assert not caplog.records


def test_the_full_copy_is_a_file_cp_makes_itself(tmp_path, monkeypatch):
    """An empty file left for cp to fill would be written to the disk at its close on ext4 (auto_da_alloc), while the VM
    is paused for its snapshot: the pause grew from 4.6 to 7.3 s in the test machine."""
    refuse(monkeypatch, errno.EOPNOTSUPP)
    src, real, seen = tmp_path / "a", subprocess.run, []
    src.write_text("data")

    def run(argv, **kw):
        seen.append((argv[0], os.path.lexists(argv[-1])))
        return real(argv, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert fc._sparse_copy(src, tmp_path / "b") is False
    assert seen == [("cp", False)] and (tmp_path / "b").read_text() == "data"


def test_a_part_shared_is_not_taken_for_the_whole(tmp_path, monkeypatch, caplog):
    src = tmp_path / "a"
    src.write_bytes(b"d" * 8192)
    monkeypatch.setattr(base.fcntl, "ioctl", lambda out, code, fd: os.write(out, b"d" * 4096) and 0)
    with caplog.at_level(logging.WARNING):
        assert fc._sparse_copy(src, tmp_path / "b") is False
    assert (tmp_path / "b").read_bytes() == b"d" * 8192 and "only a part" in caplog.text


def test_a_share_that_fails_otherwise_is_logged_and_copied(tmp_path, monkeypatch, caplog):
    refuse(monkeypatch, errno.EIO)
    src = tmp_path / "a"
    src.write_text("data")
    with caplog.at_level(logging.WARNING):
        assert fc._sparse_copy(src, tmp_path / "b") is False
    assert (tmp_path / "b").read_text() == "data" and "could not share" in caplog.text


# -- what is already at the copy's place -----------------------------------------------------------------------------
@pytest.mark.parametrize("shared", [True, False])
def test_a_copy_onto_its_own_source_is_refused_and_the_source_kept(tmp_path, clones, monkeypatch, shared):
    """_link_or_copy after a start that failed: the link is there already, so linking fails and the copy's place is the
    template's own root filesystem, which every sandbox on the host uses."""
    if not shared:
        refuse(monkeypatch, errno.EOPNOTSUPP)
    rootfs, link = tmp_path / "template-rootfs", tmp_path / "rootfs.ext4"
    rootfs.write_text("every sandbox's root filesystem")
    os.link(rootfs, link)
    with pytest.raises(base.EngineError, match="onto itself"):
        fc._link_or_copy(rootfs, link)
    assert rootfs.read_text() == "every sandbox's root filesystem" and link.stat().st_ino == rootfs.stat().st_ino


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("kind", ["hard link", "symlink", "file"])
def test_a_file_in_the_way_is_replaced_never_written_into(tmp_path, clones, monkeypatch, kind, shared):
    if not shared:
        refuse(monkeypatch, errno.EOPNOTSUPP)
    src, other, dst = tmp_path / "src", tmp_path / "other", tmp_path / "dst"
    src.write_text("new")
    other.write_text("another sandbox's")
    {"hard link": lambda: os.link(other, dst), "symlink": lambda: dst.symlink_to(other),
     "file": lambda: dst.write_text("left over, and longer than the new one")}[kind]()
    assert fc._sparse_copy(src, dst) is shared
    assert dst.read_text() == "new" and not dst.is_symlink()
    assert other.read_text() == "another sandbox's"


def test_a_copy_has_its_sources_mode(tmp_path, clones):
    src = tmp_path / "src"
    src.write_text("x")
    src.chmod(0o640)
    fc._sparse_copy(src, tmp_path / "dst")
    assert (tmp_path / "dst").stat().st_mode & 0o777 == 0o640


# -- a snapshot ------------------------------------------------------------------------------------------------------
class _Api:
    def __init__(self, workdir):
        self.workdir = workdir

    def put(self, path, body):
        (self.workdir / body["snapshot_path"]).write_bytes(b"state")
        (self.workdir / body["mem_file_path"]).write_bytes(b"m" * 4096)


def take(tmp_path, monkeypatch, order=None, state="running", **kw):
    """engine.snapshot of a VM whose disk holds data, zeros written over data once, and a hole."""
    eng = _fc(tmp_path)
    wd = tmp_path / "jail"
    wd.mkdir()
    (wd / fc.ROOTFS_NAME).write_text("root")
    with open(wd / fc.SCRATCH_NAME, "wb") as f:
        f.write(b"d" * (1 << 20) + b"\0" * (2 << 20))
        f.truncate(4 << 20)
    order = order if order is not None else []
    monkeypatch.setattr(eng, "_api", lambda h, timeout=None: _Api(wd))
    monkeypatch.setattr(eng, "host_fingerprint", lambda: "x")
    monkeypatch.setattr(eng, "version", lambda: "v")
    monkeypatch.setattr(eng, "pause", lambda h: order.append("pause"))
    monkeypatch.setattr(eng, "resume", lambda h: order.append("resume"))
    monkeypatch.setattr(base.os, "fdatasync", lambda fd: order.append(("flush", os.fstat(fd).st_ino)))
    dig = base.dig_holes
    monkeypatch.setattr(base, "dig_holes", lambda p: (order.append("dig"), dig(p)))
    h = base.VMHandle(engine="firecracker", sandbox_id="s1", workdir=wd, state=state, meta={"jailed": True})
    out = tmp_path / "out"
    eng.snapshot(h, out, **kw)
    return wd, out


def test_a_shared_snapshot_is_the_size_a_full_copy_is_and_the_vm_goes_on_before_its_disk_is_read(
        tmp_path, clones, monkeypatch):
    order = []
    wd, out = take(tmp_path, monkeypatch, order)
    # what the host holds of the disk in memory is written out while the VM still runs: the copy waits for it
    assert order == [("flush", (wd / fc.SCRATCH_NAME).stat().st_ino), "pause", "resume", "dig"]
    assert (out / fc.SCRATCH_NAME).read_bytes() == (wd / fc.SCRATCH_NAME).read_bytes()
    full = tmp_path / "full"
    subprocess.run(["cp", "--sparse=always", "--reflink=never", str(wd / fc.SCRATCH_NAME), str(full)], check=True)
    assert (out / fc.SCRATCH_NAME).stat().st_blocks == full.stat().st_blocks    # what its owner pays for
    assert (wd / fc.SCRATCH_NAME).stat().st_blocks > full.stat().st_blocks      # the VM's own disk is not touched


def test_a_full_copy_needs_no_second_read(tmp_path, monkeypatch):
    refuse(monkeypatch, errno.EOPNOTSUPP)
    order = []
    take(tmp_path, monkeypatch, order)
    assert order == ["pause", "resume"]


def test_a_suspend_moves_the_disk_and_reads_nothing(tmp_path, clones, monkeypatch):
    order = []
    wd, out = take(tmp_path, monkeypatch, order, resume=False, move_scratch=True)
    assert order == ["pause"] and not (wd / fc.SCRATCH_NAME).exists() and (out / fc.SCRATCH_NAME).exists()
    assert [src for src, _ in clones] == [(wd / fc.ROOTFS_NAME).stat().st_ino]  # its disk was moved, never copied


def test_a_disk_a_vmm_put_a_link_in_place_of_stops_the_snapshot_before_the_vm_is_paused(tmp_path, clones, monkeypatch):
    order, theirs = [], tmp_path / "another project's"
    theirs.write_text("secret")
    real = base.shares_blocks

    def swap(directory):
        (tmp_path / "jail" / fc.SCRATCH_NAME).unlink()
        (tmp_path / "jail" / fc.SCRATCH_NAME).symlink_to(theirs)
        return real(directory)
    monkeypatch.setattr(base, "shares_blocks", swap)
    with pytest.raises(OSError):
        take(tmp_path, monkeypatch, order)
    assert order == []


@pytest.mark.parametrize("layout", ["scattered", "at the ends", "all zeros", "no zeros", "nothing in it", "a hole last"])
def test_what_is_given_back_is_what_cp_leaves_out(tmp_path, layout):
    data, zero, f = b"d" * 4096, bytes(4096), tmp_path / "f"
    blocks = {"scattered": [data, zero, data, data, zero, zero, b"\0" * 4095 + b"x"] * 700,
              "at the ends": [zero] * 300 + [data] * 5 + [zero] * 300, "all zeros": [zero] * 600,
              "no zeros": [data] * 600, "nothing in it": [], "a hole last": [data, zero, data]}[layout]
    f.write_bytes(b"".join(blocks))
    os.truncate(f, (len(blocks) + 500) * 4096)
    want, full = f.read_bytes(), tmp_path / "full"
    subprocess.run(["cp", "--sparse=always", "--reflink=never", str(f), str(full)], check=True)
    base.dig_holes(f)
    os.sync()

    def data_ranges(p):
        fd, at, out = os.open(p, os.O_RDONLY), 0, []
        try:
            while True:
                start = os.lseek(fd, at, os.SEEK_DATA)
                at = os.lseek(fd, start, os.SEEK_HOLE)
                out.append((start, at))
        except OSError:
            return out
        finally:
            os.close(fd)
    assert f.read_bytes() == want and data_ranges(f) == data_ranges(full)


def test_a_snapshot_stands_when_its_zeros_cannot_be_given_back(tmp_path, clones, monkeypatch, caplog):
    def lseek(fd, at, how):
        raise OSError(errno.EIO, "Input/output error")
    monkeypatch.setattr(base.os, "lseek", lseek)
    with caplog.at_level(logging.WARNING):
        wd, out = take(tmp_path, monkeypatch)
    assert (out / fc.SCRATCH_NAME).read_bytes() == (wd / fc.SCRATCH_NAME).read_bytes()
    assert "could not be given back" in caplog.text and (out / "snapshot.json").exists()


# -- what a host says ------------------------------------------------------------------------------------------------
def test_a_host_tries_it_and_leaves_nothing(tmp_path, clones, monkeypatch):
    d = tmp_path / "state"
    d.mkdir()
    assert base.shares_blocks(d) is True and len(clones) == 1 and not list(d.iterdir())
    refuse(monkeypatch, errno.EOPNOTSUPP)
    assert base.shares_blocks(d) is False and not list(d.iterdir())
    assert base.shares_blocks(tmp_path / "not there") is None


@pytest.mark.parametrize("shares", [True, False, None])
def test_the_host_list_says_whether_disks_are_shared(stack, shares):  # noqa: F811
    stack["agent"].shared_disks = shares
    stack["agent"].report()
    st, r = call(stack["app"], "GET", "/v1/hosts", roles="admin")
    assert st == 200 and r["hosts"][0]["capacity"]["shared_disks"] is shares


@pytest.mark.parametrize("shares, said", [(True, 0), (False, 1), (None, 0)])
def test_an_agent_whose_disk_cannot_share_says_so_once_at_its_start(stack, monkeypatch, caplog, shares, said):  # noqa: F811
    from sandredu.agent import manager
    from tests.unit.fakes import FakeEngine

    asked = []
    monkeypatch.setattr(manager.base, "shares_blocks", lambda d: (asked.append(str(d)), shares)[1])
    with caplog.at_level(logging.WARNING):
        a = manager.AgentManager(host="node1", placement=stack["agent"].placement, conductor=stack["agent"].conductor,
                                 engines={"fake": FakeEngine()})
        a.report()
        a.report()
    assert a.shared_disks is shares and asked == [str(manager.CONF.state_path)]      # tried once, at the start
    assert caplog.text.count("copies its whole disk") == said

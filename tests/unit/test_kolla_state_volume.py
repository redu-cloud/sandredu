"""The volume for sandboxes' files whose copies share their blocks (docs/admin/shared-disks.md): the role makes it only
where it was asked for, never in a genconfig, and leaves a host with files to the operator; the host tool refuses what it
must before it changes anything. What it does as root (create, migrate, undo, a boot) was run in a VM."""

import os
import pathlib
import re
import subprocess

import pytest
import yaml

ROLE = pathlib.Path(__file__).resolve().parents[2] / "kolla" / "ansible" / "roles" / "sandredu"
TOOL = ROLE / "files" / "sandredu-state-volume.sh"


def run(state, *args, **env):
    return subprocess.run(["bash", str(TOOL), *args], capture_output=True, text=True, timeout=60, env={
        **os.environ, "SANDREDU_STATE": str(state), "SANDREDU_STATE_UNITS": "no-such-unit.service", **env})


def test_it_is_off_by_default_and_made_only_when_asked_for_and_never_by_a_genconfig():
    assert yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())["sandredu_state_volume_gb"] == 0
    tasks = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks" / "config.yml").read_text())}
    names = list(tasks)
    make = tasks["Creating the sandboxes' volume on a new host"]
    for name in ("Copying over the tool for the sandboxes' volume", "Creating the sandboxes' volume on a new host"):
        assert "sandredu_state_volume_gb | int > 0" in tasks[name]["when"]
        assert "inventory_hostname in groups['sandredu-agent']" in tasks[name]["when"]
    assert "kolla_action != 'config'" in make["when"]
    assert make["ansible.builtin.command"]["argv"][1] == "create"          # never migrate: that needs its VMs saved
    assert names.index("Ensuring the local state directory exists on agent hosts") < names.index(make["name"])


def test_the_tool_parses_and_its_filesystem_can_share_blocks():
    subprocess.run(["bash", "-n", str(TOOL)], check=True)
    line = re.search(r"mkfs\.xfs -q .*", TOOL.read_text()).group(0)
    assert "-m reflink=1" in line and " -K " in line                       # -K: a discard would give its space back
    assert len(re.search(r"-L (\S+)", line).group(1)) <= 12                # XFS' longest label (it failed on 14)


@pytest.mark.parametrize("args", [("migrate",), ("migrate", "x"), ("migrate", "-5"), ("migrate", "19"), ("create", "1G")])
def test_a_size_that_is_not_one_is_refused(tmp_path, args):
    r = run(tmp_path / "state", *args)
    assert r.returncode == 1 and "size in GiB" in r.stderr and not list(tmp_path.glob("state*"))


def test_status_changes_nothing_and_no_command_is_the_help(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "f").write_text("x")
    r = run(state, "status")
    assert r.returncode == 0 and "copies share their blocks: " in r.stdout and [p.name for p in state.iterdir()] == ["f"]
    r = run(state)
    assert r.returncode == 2 and "migrate SIZE_GB" in r.stdout


def test_the_containers_never_start_on_the_bare_directory_nor_with_a_run_under_way():
    """Requires= of a unit that had run was no guard: with the mount gone the containers started on an empty directory
    (review of 8bb4c5a); and a restart of a required unit restarts the parent of the running VMs."""
    text = TOOL.read_text()
    assert "AssertPathIsMountPoint=%s" in text and "Requires=%s" not in text and "Wants=%s" in text
    assert "AssertPathExists=!/" in text


def test_nothing_stops_a_switch_and_its_volume_is_never_the_run_s_to_remove():
    """A terminal lost right after the mount deleted the volume in use (review of 8bb4c5a)."""
    move = TOOL.read_text().split("\nmigrate)")[1].split("\nundo)")[0]
    at = [move.index(x) for x in ("trap '' INT HUP TERM", 'MADE=""', "install_units", 'mv "$STATE" "$OLD"')]
    assert at == sorted(at)
    back = TOOL.read_text().split("\nundo)")[1]
    assert back.index("trap '' INT HUP TERM") < back.index('detach "$STATE"')
    assert back.count("stopped") >= 1 and "begin undo" in back


def test_up_never_mounts_over_files_nor_without_its_volume(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    r = run(state, "up")
    assert r.returncode == 1 and "is missing" in r.stderr
    (tmp_path / "state.xfs").write_text("")
    (state / "f").write_text("x")
    r = run(state, "up")
    assert r.returncode == 1 and "not mounting over them" in r.stderr and (state / "f").exists()


def test_the_guard_is_on_the_disk_before_the_files_move_and_the_files_before_it_goes():
    """The unit and the drop-ins were not synced: a power loss after the switch left them empty, and the containers would
    have started on the bare directory (second review)."""
    text = TOOL.read_text()
    units = text.split("\ninstall_units() {")[1].split("\n}\n")[0]
    assert units.index("systemctl enable") < units.index('sync -f "/etc/systemd/system/$UNIT"') < units.index('sync -f "$SELF"')
    move = text.split("\nmigrate)")[1]
    assert move.index('mv -T "$OLD" "$STATE"') < move.index('sync -f "$STATE"') < move.index("remove_units")
    assert move.index("start_unit") < move.index('sync -f "$OLD"') < move.index('say "switched')
    assert text.split("\nremove_units() {")[1].split("\n}\n")[0].endswith("sync -f /etc/systemd/system")
    back = text.split("\nundo)")[1]
    back = back[back.index('mv -T "$BACK" "$STATE"'):]
    assert back.index('sync -f "$STATE"') < back.index("remove_units")


def test_a_run_cut_short_waits_for_its_copy_before_it_cleans_up_and_the_next_one_unmounts_what_was_left():
    """TERM or a lost terminal during the copy's flush: the new volume was still busy, so it stayed mounted with all of its
    space, and the containers held (second review)."""
    text = TOOL.read_text()
    end = text.split("\nfinish() {")[1].split("\n}\n")[0]
    at = [end.index(x) for x in ("set +e", "stop_copy", 'detach "$NEW"', 'rm -f "$IMAGE"', "release")]
    assert at == sorted(at)
    assert '--unit="$COPY"' in text and "leftovers" in text.split("\nbegin() {")[1].split("\n}\n")[0]


def test_files_that_go_during_a_check_are_no_error(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (tmp_path / "state").mkdir()
    (bin_ / "du").write_text("#!/bin/bash\n/usr/bin/du \"$@\"; echo 'du: cannot access x' >&2; exit 1\n")
    (bin_ / "mkfs.xfs").write_text("#!/bin/bash\n")
    for f in bin_.iterdir():
        f.chmod(0o755)
    r = run(tmp_path / "state", "check", "2", PATH=f"{bin_}:{os.environ['PATH']}", SANDREDU_STATE_MIN_GB="1",
            SANDREDU_STATE_KEEP_FREE_GB="0")
    assert r.returncode == 0 and "fits; about 1 minutes" in r.stdout and "not counted: the memory" in r.stdout, r.stderr


def test_undo_takes_only_sandredu_s_files_for_its_own(tmp_path):
    """Anything left under the place of a volume that did not mount was taken for the files of an undo cut short."""
    state, units = tmp_path / "state", tmp_path / "units"
    state.mkdir()
    units.mkdir()
    (units / "sandredu-state-volume.service").write_text("")
    tool = tmp_path / "tool.sh"
    tool.write_text(TOOL.read_text().replace("/etc/systemd/system", str(units)).replace("$EUID -eq 0", "1 -eq 0"))

    def undo():
        return subprocess.run(["bash", str(tool), "undo"], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "SANDREDU_STATE": str(state), "SANDREDU_STATE_UNITS": "no-such-unit.service"})

    (state / "stray").write_text("x")
    r = undo()
    assert r.returncode == 1 and "not sandredu's" in r.stderr
    (state / "snapshots").mkdir()
    r = undo()
    assert r.returncode == 1 and "run it as root" in r.stderr              # past the check, as far as a test goes
    assert (units / "sandredu-state-volume.service").exists() and (state / "stray").exists()


STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$CALLS"
case "$(basename "$0")" in findmnt) echo /dev/sdz9;; systemd-escape) echo state.mount;; esac
"""


@pytest.mark.parametrize("fault, done", [(None, True), ("fails", False), ("differs", False), ("unreadable", False),
                                         ("umount", False), ("mkfs.xfs", None), ("mount", None)])
def test_the_page_s_commands_for_a_disk_of_its_own_erase_it_only_after_a_whole_copy(tmp_path, fault, done):
    """They ran mkfs whatever the copy and its comparison said (second review). Run here as the page has them, with the
    commands that need root noted instead of run. done: True to the end, None stopped after mkfs, False before it."""
    page = (ROLE.parents[3] / "docs" / "admin" / "shared-disks.md").read_text()
    block, = [b for b in re.findall(r"```sh\n(.*?)```", page, re.S) if "mkfs.xfs" in b]
    state, calls, bin_ = tmp_path / "state", tmp_path / "calls", tmp_path / "bin"
    (state / "snapshots").mkdir(parents=True)
    (state / "snapshots" / "disk").write_bytes(os.urandom(9000))
    (tmp_path / "etc").mkdir()
    others = f"UUID=1 / ext4 defaults 0 1\n# {state} was on sdb\n"
    before = f"{others}UUID=2 {state} ext4 defaults 0 2\n"
    (tmp_path / "etc" / "fstab").write_text(before)
    calls.write_text("")
    bin_.mkdir()
    for name in ("findmnt", "systemd-escape", "umount", "mkfs.xfs", "udevadm", "systemctl", "mount", "sandredu-state-volume"):
        (bin_ / name).write_text(STUB + ("exit 1\n" if name == fault else ""))
    if fault in ("fails", "differs"):                                      # a full disk, or a byte that came out wrong
        end = "exit 1" if fault == "fails" else f"printf x >> {tmp_path}/copy/snapshots/disk"
        (bin_ / "cp").write_text(f'#!/bin/bash\n/usr/bin/cp "$@"\n{end}\n')
    if fault == "unreadable":                                              # on both sides: the two lists are the same
        (bin_ / "b2sum").write_text("#!/bin/bash\nexit 1\n")
    for f in bin_.iterdir():
        f.chmod(0o755)
    for a, b, n in (("S=/var/lib/sandredu;", f"S={state};", 1), ("COPY=/var/tmp/sandredu-copy;", f"COPY={tmp_path}/copy;", 1),
                    (" /etc/fstab", f" {tmp_path}/etc/fstab", 2), ("D=/etc/", f"D={tmp_path}/etc/", 1)):     # sync -f /etc stays
        assert block.count(a) == n, a
        block = block.replace(a, b)
    r = subprocess.run(["bash", "-c", block], capture_output=True, text=True, timeout=60, cwd=tmp_path,
                       env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "CALLS": str(calls)})
    ran = calls.read_text()
    assert ("mkfs.xfs" in ran) == (done is not False), ran + r.stderr
    assert ("DONE" in r.stdout) == (done is True), r.stdout + r.stderr
    fstab, guards = (tmp_path / "etc" / "fstab").read_text(), list((tmp_path / "etc").rglob("state-disk.conf"))
    # nothing starts without the disk, nor at all until the end
    assert len(guards) == 2 and all(f"AssertPathIsMountPoint={state}\n" in g.read_text() for g in guards)
    assert [("AssertPathExists=/its-disk" in g.read_text()) for g in guards] == [done is not True] * 2
    assert not re.search("!(?! )", block)                                  # history expansion, when it is pasted
    if done is not False:
        assert ran.index("systemctl daemon-reload") < ran.index("umount")
    # from before the disk is erased until the end a boot does not wait for it, whatever is on it then
    assert fstab == {"umount": f"{others}UUID=2 {state} ext4 defaults,nofail 0 2\n", "mkfs.xfs": f"{others}UUID=2 {state} ext4 defaults,nofail 0 2\n",
                     "mount": f"{others}LABEL=sandredu {state} xfs noatime,allocsize=4k,nofail 0 2\n",
                     None: f"{others}LABEL=sandredu {state} xfs noatime,allocsize=4k,nofail 0 2\n"}.get(fault, before)
    if done:
        assert ran.index("umount") < ran.index("mkfs.xfs") < ran.index("mount " + str(state), ran.index("mkfs.xfs"))

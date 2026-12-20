"""The per-sandbox owner process (proposal P2): one per sandbox, on its host.

It owns the VM (through the engine), the guest connection, the event log and the rules. Every crossing that
reaches the sandbox (API calls routed by the agent, egress through the proxy, events from the guest) passes here,
is stamped into the one ordered log, and is checked against the rules in the same process before it proceeds.

States: new -> warm (restored, paused, waiting for a claim) -> running <-> paused -> destroyed; running or paused ->
suspended (its memory and disks on the host's disk, its VM gone: decision D14, item 4) -> running (woken) or destroyed.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import shlex
import shutil
import threading
import time
import uuid
import weakref
from typing import Any, Iterator, Optional

from sandredu.engines import base
from sandredu.guest_client import GuestClient, GuestError
from sandredu.shim import eventlog
from sandredu.shim.eventlog import EventLog
from sandredu.shim import rules as rules_mod
from sandredu.shim import traffic
from sandredu.shim.rules import RuleSet

GUEST_IF = "eth0"   # the template boots with ip=...::eth0:off (sandredu/engines/firecracker.py: build_snapshot)


class Denied(Exception):
    def __init__(self, rule_id: Optional[str], message: str):
        super().__init__(message or f"denied by rule {rule_id}")
        self.rule_id = rule_id
        self.message = message


class InvalidState(Exception):
    pass


class Suspended(InvalidState):
    """The call needs the VM and the sandbox is suspended (or being suspended): the API wakes it and asks again (an
    exec, a file), or refuses with 409 (what must not wake it: a pause, a snapshot)."""


class Saved(InvalidState):
    """The sandbox is saved to its host's disk for the host's maintenance, or being saved (decision D20, "Save and
    restore"): its owner process ends once saved, and a new one restores it after the maintenance. Calls answer 503
    meanwhile (code `saved`), to be tried again."""


class UnknownExec(Exception):
    """No background command of that id (never started here, or forgotten: BG_FINISHED_KEPT)."""


class Busy(Exception):
    """As many background commands run as the sandbox may have ([agent] max_execs_per_sandbox)."""


class InUse(Exception):
    """A volume to detach is in use in the guest (its filesystem would not unmount), and force was not asked for."""


class Unsupported(Exception):
    """The guest agent does not know the operation: its template was built before it (code `unsupported`)."""


class PastEnd(Exception):
    """A part of a file to write starts past the file's end (decision D27): nothing was written. Its message ends with
    the file's size in bytes, in parentheses, which the API answers as 416 with `Content-Range: bytes */<size>`, so a
    client goes on from there (code `past_end`)."""

    def __init__(self, offset: int, size: int):
        super().__init__(f"offset {offset} is past the end of the file ({size} bytes)")
        self.offset, self.size = offset, size


class NoEgressProxy(Exception):
    """A change of egress rules for a sandbox whose connections pass no egress proxy (it has no network, or its host
    runs with `[agent] egress_proxy` off): egress rules would never apply, so its rules stay as they were (code
    `no_egress_proxy`)."""


class SandboxPaused(InvalidState):
    """A command through the direct endpoint would wake a VM that idle pause put to sleep, and no valid lease allows
    `resume` (docs/direct-pause-resume.md, rule I11): nothing ran and nothing woke; the endpoint answers 409
    `sandbox_paused` and the client sends the command to the API, where every gate runs."""


class DirectRefused(Exception):
    """A direct pause or resume answered with something other than 200 (docs/direct-pause-resume.md, section 5): its
    HTTP status, code and message (which name no internal service), whether the connection closes after it, and the
    seconds of a Retry-After."""

    def __init__(self, status: int, code: str, message: str, close: bool = False, retry_after: Optional[int] = None):
        super().__init__(message)
        self.status, self.code, self.message, self.close, self.retry_after = status, code, message, close, retry_after


class DirectCounts:
    """The counters of the direct calls' records (docs/direct-pause-resume.md, section 9): `taken`, the last `n` whose
    `direct.pause` or `direct.resume` record was written; `written`, the last `n` whose outcome was written (in that
    record, or in the `vm.*` record that names it); `in_flight`, a call between its two records; `seq`, the event log's
    seq of the newest record that carries an `n`. Changed only in the commits of the event log's appends (under its
    lock, once a record is written), read whole under a lock of their own, so a reader never sees a number taken
    without knowing whether its outcome is due."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.taken = 0
        self.written = 0
        self.in_flight = False
        self.seq = 0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"direct_n_taken": self.taken, "direct_n_written": self.written,
                    "direct_in_flight": self.in_flight, "direct_seq": self.seq}

    def ahead(self, log: EventLog, kind: str, data: dict[str, Any], done: bool) -> dict[str, Any]:
        """The call's record with the next `n`, taken inside the append and kept only once the record is written (rule
        I6). `done`: the outcome is in this record (no VMM call follows), so the call is not in flight."""
        def take() -> tuple[dict[str, Any], Any]:
            n = self.taken + 1

            def commit(rec: dict[str, Any]) -> None:
                with self._lock:
                    self.taken, self.seq = n, rec["seq"]
                    if done:
                        self.written, self.in_flight = n, False
                    else:
                        self.in_flight = True
            return {"n": n}, commit
        return log.append("api", kind, data, take=take)

    def outcome(self, log: EventLog, kind: str, data: dict[str, Any], n: int) -> dict[str, Any]:
        """The `vm.*` record that names `n` with the call's outcome; the call is written once it is."""
        def take() -> tuple[dict[str, Any], Any]:
            def commit(rec: dict[str, Any]) -> None:
                with self._lock:
                    self.written, self.in_flight, self.seq = n, False, rec["seq"]
            return {"direct_n": n}, commit
        return log.append("engine", kind, data, take=take)

    def unfinished(self) -> None:
        """A call's outcome could not be written: nothing is in flight, and `taken` above `written` says so."""
        with self._lock:
            self.in_flight = False

    def restore(self, taken: int, written: int) -> None:
        """The counters a saved sandbox had (Shim.restore_saved)."""
        with self._lock:
            self.taken, self.written, self.in_flight = int(taken), int(written), False


# An idle suspend ([agent] idle_suspend_s) writes the sandbox's memory to the host's state filesystem only when that
# leaves at least max(IDLE_SUSPEND_FREE_FRACTION of the filesystem, IDLE_SUSPEND_FREE_MIN_BYTES) free; otherwise the
# sandbox stays paused (release review of 2026-11-21). The memory file is what
# a suspend adds: the scratch disk is moved within the filesystem, not copied, and memory never plugged into an elastic
# VM is a sparse hole (firecracker@29d66eb:docs/memory-hotplug.md:319-321). An explicit suspend (the API's) is not
# checked.
IDLE_SUSPEND_FREE_FRACTION = 0.10
IDLE_SUSPEND_FREE_MIN_BYTES = 2 * 1024 ** 3


def disk_totals(path: Any) -> Optional[dict[str, int]]:
    """The filesystem of `path` as `df` shows it (statvfs, as idle_suspend_disk_short reads it): total_bytes,
    used_bytes and free_bytes (what is available to an ordinary user; with the blocks reserved for root, used plus free
    is less than the total). None when it cannot be read."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return {"total_bytes": st.f_blocks * st.f_frsize, "used_bytes": (st.f_blocks - st.f_bfree) * st.f_frsize,
            "free_bytes": st.f_bavail * st.f_frsize}


def idle_suspend_disk_short(path: Any, need_bytes: int, reserved_bytes: int = 0) -> Optional[str]:
    """Why writing `need_bytes` more under `path` (and `reserved_bytes` other idle suspends will write there) would
    leave its filesystem under the floor, or None when it would not. A filesystem that cannot be read counts as
    short."""
    gib = 1024 ** 3
    try:
        st = os.statvfs(path)
    except OSError as e:
        return f"its free space could not be read ({e})"
    total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    floor = max(int(total * IDLE_SUSPEND_FREE_FRACTION), IDLE_SUSPEND_FREE_MIN_BYTES)
    after = free - reserved_bytes - need_bytes
    if after >= floor:
        return None
    return (f"{free / gib:.2f} GiB free of {total / gib:.2f} GiB; its {need_bytes / gib:.2f} GiB of memory"
            + (f" after {reserved_bytes / gib:.2f} GiB of other idle suspends" if reserved_bytes else "")
            + f" would leave {after / gib:.2f} GiB, under {floor / gib:.2f} GiB")


# A background command (exec with wait false, proposal P17 in docs/decisions.md) runs under this wrapper: the shell
# reports its pid on stderr, then execs the command in place (same pid, and the guest made it a session leader, so the
# pid is also the process group a kill signals). The guest agent reports the pid only when the command ends.
BG_PID_MARK = b"sandredu-exec-pid "
BG_WRAPPER = ["/bin/sh", "-c", 'echo "sandredu-exec-pid $$" >&2; exec "$@"', "sandredu-exec"]
BG_SIGNALS = ("KILL", "TERM", "INT", "HUP", "QUIT", "USR1", "USR2")

# The whole env of the guest's volume scripts. The guest agent gives every exec the env the sandbox was created with,
# and a request's own env only wins per key (guest/src/main.rs:459-470): a PATH without the sbin directories hid
# blkid, mkfs and swapoff from these scripts, a TMPDIR decided where the remount worked (review of e381d64), and what a
# request cannot take away stayed (review of a7bf08c): LD_PRELOAD or LD_LIBRARY_PATH into the volume kept it busy for
# umount, LIBMOUNT_DEBUG made a 409's reason 20 KB of debug lines, MKE2FS_* changed how an attach formats, and IFS
# crashed busybox's awk. So the scripts start from `env -i` (volume_script) with only these: the guest agent's default
# PATH (guest/src/main.rs:31), /tmp, and the C locale for the tools' parsing and messages.
VOLUME_SCRIPT_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "TMPDIR": "/tmp",
                     "LC_ALL": "C"}


# The volume scripts' last lines on success. A script that exits 0 without it did not run: the dynamic loader of
# /usr/bin/env reads the sandbox's env before `env -i` clears it, and LD_TRACE_LOADED_OBJECTS (set to anything) makes
# it list env's libraries and exit 0 instead (review of 90dd26f: a detach answered done with the volume mounted, and
# the device then left the VM under it). LD_DEBUG_OUTPUT into the volume left a descriptor open on it through the
# exec, so both scripts close 3 to 9 first (VOLUME_FDS).
VOLUME_MOUNTED = "sandredu-volume-mounted"
VOLUME_OUT = "sandredu-volume-out"
VOLUME_FDS = "exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-"


def _last_line(r: dict[str, Any]) -> str:
    out = r.get("stdout", b"").decode("utf-8", "replace").strip().splitlines()
    return out[-1].strip() if out else ""


def volume_script(script: str, *args: str) -> list[str]:
    """The argv that runs a volume script in the guest with VOLUME_SCRIPT_ENV and nothing of the sandbox's env
    (/usr/bin/env itself gets the sandbox's env, up to its exec of the shell)."""
    return ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in VOLUME_SCRIPT_ENV.items()), "/bin/sh", "-c", script,
            "sandredu-volume", *args]

# A Cinder volume in the guest (docs/volumes.md): the slot showed a 4 KiB placeholder until now, so wait for the
# volume's size and drop what was cached of the placeholder, format it only when it holds nothing at all (blkid
# finds no signature: exit 2), then mount it. Its last line is VOLUME_MOUNTED and 1 when it formatted, 0 when not.
# $1 guest device (vdc), $2 mount path, $3 1 to format a blank volume. Both scripts first close the descriptors from 3
# up that the guest agent's exec does not give (VOLUME_FDS).
VOLUME_MOUNT = r'''
exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-
cd / || exit 9
dev=/dev/$1; mp=$2; i=0
while [ "$(cat /sys/block/$1/size 2>/dev/null || echo 0)" -le 8 ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done
[ "$(cat /sys/block/$1/size 2>/dev/null || echo 0)" -gt 8 ] || { echo "the volume did not appear as $dev" >&2; exit 3; }
blockdev --flushbufs "$dev" 2>/dev/null
blkid -p "$dev" >/dev/null 2>&1; rc=$?
formatted=0
if [ $rc -eq 2 ]; then
  [ "$3" = 1 ] || { echo "the volume holds no filesystem (format was not asked for)" >&2; exit 4; }
  mkfs.ext4 -q -F "$dev" >&2 || exit 5
  formatted=1
elif [ $rc -ne 0 ]; then
  echo "blkid could not tell what the volume holds (exit $rc)" >&2; exit 6
fi
mkdir -p "$mp" || exit 7
# the path as given, not through a symbolic link: one to /proc would put the volume over the files a detach reads
[ "$(readlink -f "$mp")" = "$mp" ] || { echo "$mp leads elsewhere through a symbolic link" >&2; exit 8; }
mount "$dev" "$mp" || exit 7
echo "sandredu-volume-mounted $formatted"
'''

# A volume out of the guest (docs/volumes.md): sync, then unmount every mount of its device and its partitions (the
# one sandredu made and any bind mount of it), the newest first. Never a lazy unmount of the volume: the device leaves
# the VM next, and a filesystem still in use would lose what it had not written. The mounts are found in
# /proc/self/mountinfo by the devices' major:minor or by a device as their source (btrfs shows an anonymous number
# there), and the script ends with 0 only once the volume's filesystems are gone (their /sys/fs entries) and no device
# or swap is on it. Paths are decoded from mountinfo's \ooo escapes with unesc. What holds the volume: processes with
# a file open on it, their working or root directory, their program or a mapped file there (found by its device
# numbers, and on btrfs by what its mount points stat to, one process at a time), and processes in another mount
# namespace that has it mounted (an unmount here would not see that copy). Never one of the script's own ancestors:
# the guest agent that runs it, and PID 1. Other filesystems mounted on the volume or under its mount points
# (descendants of its mounts in mountinfo; not one the volume was mounted over) would go with its unmount; devices
# built on it (device-mapper, md, loop) and swap on it would lose it.
# $2:
#   0  in use: exit 10 naming the holders as pid(name), found before anything is unmounted; other filesystems,
#      devices or swap on it: exit 12; its filesystem still alive once its mounts here are gone, with nothing to name
#      (an overlay with a layer on it, a mount namespace no process is in): exit 12
#   1  force: the holders are killed (SIGKILL) and the unmount tried again; exit 11 if it still will not go; other
#      filesystems, devices or swap on it, or its filesystem alive with nothing left to kill: exit 12 as without force
#   2  the sandbox goes: as 1, but its swap is turned off and other filesystems on it are detached first (lazily: the
#      VM, or for an attach that failed the device, goes next anyway), nothing is mounted again, and every failure
#      exits 11 (review of a7bf08c: "as 1" read as 12 for what is left on it)
#   In 0 and 1 an exit after unmounts first mounts again what this run unmounted (exit 11 if a part of it cannot be).
# Prints "killed <pid> <name>" for each process killed, and VOLUME_OUT as its last line once the volume is out. $1
# guest device (vdc). Run from / by volume_script().
VOLUME_UNMOUNT = r'''
exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-
cd / || exit 9
name=$1; dev=/dev/$1; force=$2
set -- $(cat "/sys/block/$name/dev" 2>/dev/null | tr ':' ' ') 0 0
mm="$1:$2"
procs=/proc                               # where the processes are looked at (the tests point it at fakes)
myns=$(stat -L -c %i /proc/self/ns/mnt)   # the namespace whose mounts this unmounts (the guest agent's), its inode
# the volume's devices: the disk and its partitions (review of 64c0019: a mounted partition was not seen), by name,
# major:minor and source
devs=$name
for p in "/sys/block/$name"/"$name"*; do [ -e "$p/dev" ] && devs="$devs ${p##*/}"; done
mms=" $mm $(for d in $devs; do [ "$d" = "$name" ] || cat "/sys/block/$name/$d/dev"; done 2>/dev/null | tr '\n' ' ') "
srcs=" $(for d in $devs; do printf '/dev/%s ' "$d"; done)"
# the same by number ("major:minor name"): a remount mounts the device a mount's number names, not the source path it
# shows (review of e381d64: that can be a device node removed since, a relative path, or another device by now)
bynum=$(for d in $devs; do
  if [ "$d" = "$name" ]; then echo "$mm $d"; else x=$(cat "/sys/block/$name/$d/dev" 2>/dev/null) && echo "$x $d"; fi
done)
# the mounts of the volume: one of its devices' numbers in field 3, or for btrfs one of them as the source after " - "
# (review of 8c5c302: btrfs shows an anonymous number there, and the volume looked unmounted; only btrfs, review of
# f5aade0: a tmpfs whose source the user named /dev/vdc counted as the volume, and was unmounted with its files)
vol() {
  awk -v mms="$mms" -v srcs="$srcs" '{ for (i = 7; i <= NF; i++) if ($i == "-") break }
    index(mms, " " $3 " ") || ($(i + 1) == "btrfs" && index(srcs, " " $(i + 2) " "))' /proc/self/mountinfo
}
devnum() { set -- $(echo "$1" | tr ':' ' ') 0 0; echo $(( (($1 & 0xfff) << 8) | (($2 & 0xffffff00) << 12) | ($2 & 0xff) )); }
# its numbers: what its mounts show in field 3 (btrfs: an anonymous one) and its devices' own, always all of them
# (review of d0df88d: a partition's number counted only while nothing of the volume was mounted)
nums=" $( { vol | awk '{ print $3 }'; for d in $mms; do echo "$d"; done; } | sort -u | tr '\n' ' ')"
wants=$(for d in $nums; do devnum "$d"; done)          # st_dev of the volume's files, as stat %d prints it (more below)
# a path from mountinfo or /proc/swaps with its \ooo escapes decoded, into $u: printf %b reads \0 and up to three
# digits, so a digit after \040 (`/data 1`) went into the escape (review of d0df88d), and \ooo becomes \0ooo first.
# Set, not printed: $(...) drops a trailing newline, and `/data\012` was unmounted as /data (review of fd14a43)
unesc() { u=$(printf '%b.' "$(printf '%s' "$1" | sed 's/\\\([0-7][0-7][0-7]\)/\\0\1/g')"); u=${u%.}; }
ancestors() {
  p=$$
  while [ -n "$p" ] && [ "$p" != 0 ]; do
    echo "$p"
    s=$(cat "/proc/$p/stat" 2>/dev/null) || break
    s=${s##*") "}
    set -- $s
    p=$2
  done
}
skip=" $(ancestors | tr '\n' ' ') "
mounts() {   # the volume's mount points, the newest mount first
  vol | awk '{ print $1, $5 }' | sort -rn | cut -d' ' -f2-
}
others() {   # mounts below the volume's mounts (on it, or under its mount points), the newest first
  awk -v mms="$mms" -v srcs="$srcs" '{ for (i = 7; i <= NF; i++) if ($i == "-") break
      id[NR] = $1; par[NR] = $2; mp[NR] = $5
      v[NR] = (index(mms, " " $3 " ") || ($(i + 1) == "btrfs" && index(srcs, " " $(i + 2) " "))) }
    END {
      for (j = 1; j <= NR; j++) if (v[j]) s[id[j]] = 1
      do { ch = 0
        for (j = 1; j <= NR; j++) if (!(id[j] in s) && (par[j] in s)) { s[id[j]] = 1; o[j] = 1; ch = 1 }
      } while (ch)
      for (j = 1; j <= NR; j++) if (j in o) print id[j], mp[j]
    }' /proc/self/mountinfo | sort -rn | cut -d' ' -f2-
}
stacked() {  # devices built on it: device-mapper and md (its holders in /sys/block), and a loop device over one of its
             # devices, found by the path it was set up with (loop registers no holder; the guest's kernel has loop)
  for h in "/sys/block/$name"/holders/* "/sys/block/$name"/"$name"*/holders/*; do [ -e "$h" ] && echo "${h##*/}"; done
  for b in /sys/block/loop*/loop/backing_file; do
    f=$(cat "$b" 2>/dev/null) && [ -n "$f" ] && case "$srcs" in *" $f "*) b=${b%/loop/backing_file}; echo "${b##*/}" ;; esac
  done
}
swaps() {    # swap on one of its devices, or in a file on one of its mounts (their mount points reach awk through the
             # environment: -v would turn mountinfo's \040 into a space, and /proc/swaps keeps the \040)
  MPS=" $(vol | awk '{ print $5 }' | tr '\n' ' ') " awk -v srcs="$srcs" 'NR > 1 {
      if (index(srcs, " " $1 " ")) { print $1; next }
      n = split(ENVIRON["MPS"], m, " "); for (k = 1; k <= n; k++) if (index($1, m[k] "/") == 1) { print $1; break } }' \
    /proc/swaps 2>/dev/null
}
# The scans of the processes run one stat for all of them, not commands for each (a stat, a grep and a readlink for
# each of 69 processes took 257 ms in the guest, measured 2026-11-13): the paths come from the shell's own printf,
# their numbers from stat through xargs (which keeps each run within the argument limit), and awk keeps the pids
# (the script's ancestors left out).
nsholders() {  # processes in another mount namespace (by its inode) with a mount of the volume in their mountinfo (field
               # 3 or the source, as in vol(); review of d0df88d: the device's path matched anywhere, a mount point
               # too); one awk reads them all, and getline skips one whose process is gone
  set +f
  for p in "$procs"/[0-9]*; do printf '%s\n' "$p/ns/mnt"; done | xargs stat -L -c '%i %n' 2>/dev/null |
    awk -v me="$myns" -v skip="$skip" '$1 != me { p = $2; sub(/\/ns\/mnt$/, "", p); id = p; sub(/.*\//, "", id)
      if (!index(skip, " " id " ")) print p }' |
    awk -v mms="$nums" -v srcs="$srcs" '{ f = $0 "/mountinfo"
      while ((getline l < f) > 0) {
        n = split(l, a, " "); for (i = 7; i <= n; i++) if (a[i] == "-") break
        if (index(mms, " " a[3] " ") || (a[i + 1] == "btrfs" && index(srcs, " " a[i + 2] " "))) {
          id = $0; sub(/.*\//, "", id); print id; break }
      }
      close(f) }'
}
fileholders() {  # processes with a file of the volume open, their working or root directory, program or a mapped
                 # file on it (by st_dev)
  set +f
  for p in "$procs"/[0-9]*; do printf '%s\n' "$p/cwd" "$p/root" "$p/exe" "$p"/fd/* "$p"/map_files/*; done |
    xargs stat -L -c '%d %n' 2>/dev/null |
    awk -v wants=" $(echo $wants) " -v skip="$skip" 'index(wants, " " $1 " ") {
      p = $2; sub(/\/(cwd|root|exe|fd\/[^\/]+|map_files\/[^\/]+)$/, "", p); sub(/.*\//, "", p)
      if (!index(skip, " " p " ")) print p }' | sort -un
}
holders() { { fileholders; nsholders; } | sort -un; }
live() {     # a filesystem of it still exists somewhere (a lazily detached mount, a namespace no process is in), or a
             # device or swap is still on it (review of d0df88d: swap a delete could not turn off went unseen)
  for d in $devs; do
    for t in ext4 xfs f2fs nilfs2 erofs; do [ -e "/sys/fs/$t/$d" ] && return 0; done
    ls /sys/fs/btrfs/*/devices/"$d" >/dev/null 2>&1 && return 0
  done
  [ -n "$(stacked)$(swaps)" ]
}
named() { for p in "$@"; do printf ' %s(%s)' "$p" "$(cat "$procs/$p/comm" 2>/dev/null)"; done; }
tracked() {  # a filesystem type live() sees while any mount of it is left (its /sys/fs entry)
  case "$1" in ext4|xfs|f2fs|nilfs2|erofs|btrfs) return 0 ;; esac; return 1
}
kill_holders() {
  for p in $(holders); do
    c=$(cat "$procs/$p/comm" 2>/dev/null)
    kill -9 "$p" 2>/dev/null && printf '%s\n' "killed $p $c"
  done
  sleep 0.2
}
sync
[ -e "/sys/block/$name" ] || { echo sandredu-volume-out; exit 0; }   # no such device here: nothing of it is mounted
# without its own namespace every process would count as one in another namespace (and be killed with force)
[ -n "$myns" ] || { echo "this process's mount namespace cannot be read (/proc/self/ns/mnt)" >&2; exit 11; }
st=$(stacked); sw=$(swaps)
if [ -n "$st$sw" ]; then
  set -f
  if [ "$force" != 2 ]; then
    w=; for x in $st; do w="$w $x"; done; for x in $sw; do unesc "$x"; w="$w $u(swap)"; done
    printf '%s\n' "other devices or swap use it:$w; remove them first" >&2
    exit 12
  fi
  for x in $sw; do unesc "$x"; swapoff "$u" 2>/dev/null; done
  set +f
fi
o=$(others)
if [ -n "$o" ]; then
  if [ "$force" != 2 ]; then
    set -f; w=; for m in $o; do unesc "$m"; w="$w $u"; done; set +f
    printf '%s\n' "other filesystems are mounted on or under it:$w; unmount them first" >&2
    exit 12
  fi
  set -f; for m in $o; do unesc "$m"; umount -l "$u" 2>/dev/null; done; set +f
fi
# what the mount points of an anonymous number stat to, now that nothing covers them from below: btrfs gives each
# subvolume a number of its own, not the one mountinfo shows (review of 64c0019). Only those: a device's own number
# is in $wants already, and a path can also reach a filesystem mounted over a directory above it (review of d0df88d)
an=$(vol | awk '$3 ~ /^0:/ { print $5 }')
[ -z "$an" ] || wants=$( { echo "$wants"; set -f
                           for m in $an; do unesc "$m"; stat -c %d "$u" 2>/dev/null; done; } | sort -u)
ns=$(nsholders)
if [ -n "$ns" ]; then
  [ "$force" != 0 ] || {
    printf '%s\n' "it is in use in the sandbox: mounted in another mount namespace; held by:$(named $ns)" >&2; exit 10; }
  kill_holders
  ns=$(nsholders)
  [ -z "$ns" ] || { printf '%s\n' "it stays mounted in another mount namespace; held by:$(named $ns)" >&2; exit 11; }
fi
# without force, what holds it is named before anything is unmounted (review of d0df88d: a holder of a bind mount,
# or of a mount no longer listed, was found only once the mounts before it were gone, and the 409 left it half out)
if [ "$force" = 0 ]; then
  h=$(fileholders)                 # those in another namespace were looked for just above
  if [ -n "$h" ]; then
    if [ -n "$(mounts)" ]; then printf '%s\n' "it is in use in the sandbox; held by:$(named $h)" >&2
    else printf '%s\n' "it is in use in the sandbox where no mount of it is listed; held by:$(named $h)" >&2; fi
    exit 10
  fi
fi
# The volume's mounts here as they are now ("id parent major:minor root mount-point options type source super-options",
# escaped). A detach without force or with it that ends refused or failed after unmounting some of them mounts those
# again first (review of f5aade0: an overlay with a layer on the volume, named in any way, or a namespace no process
# is in, keeps its filesystem alive after the unmount, and the detach answered with the volume half out); a sandbox
# that goes, or an attach that failed (its device goes next), does not.
was=$(vol | awk '{ for (i = 7; i <= NF; i++) if ($i == "-") break
  print $1, $2, $3, $4, $5, $6, $(i + 1), $(i + 2), $(i + 3) }')
# where a part of the volume (a bind of a directory or file in it) is mounted from to go back: its device in a
# directory of its own under the first of these that no mount point of the volume is at or above (review of e381d64:
# the sandbox's own TMPDIR could be on the volume, and a mount put back at or above the directory covered the device's
# mount there, which then stayed)
tmps="/run /tmp /dev/shm /dev"
tmpdir() {
  for c in $tmps; do
    printf '%s\n' "$was" | awk -v c="$c" 'NF && ($5 == "/" || $5 == c || index(c, $5 "/") == 1) { f = 1 } END { exit f }' &&
      mktemp -d "$c/sandredu-volume.XXXXXX" 2>/dev/null && return 0
  done
  return 1
}
restore() {  # mounts again what of $was is not mounted now, compared by number, root and mount point, each counted (a
             # part bound over the whole at one path is not the whole: review of 3bd4171), in an order the kernel's tree
             # allows: a mount after its recorded parent, and before one whose mount point is its own or above it but
             # which is not its parent or above that (it was there first, covered later: review of e381d64), else in
             # mountinfo's order (the ids are reused). A whole from its device (else as a part), a part bound from a
             # mount of its device in a directory of its own (made for the first one that needs it), both by the
             # recorded number; read-only where it was, or not put back at all. Prints "ok <path>", "no <path>",
             # "gone <path>" for a bind of something removed since (mountinfo shows its root with "//deleted"), or
             # "rw <path>" for one that could be neither made read-only nor taken away again, the path escaped
  printf '%s\n' "$was" | NOW=$(vol | awk '{ print $3, $4, $5 }') awk '
    BEGIN { n = split(ENVIRON["NOW"], l, "\n"); for (k = 1; k <= n; k++) if (l[k] != "") have[l[k]]++ }
    NF { c++; par[c] = $2; mp[c] = $5; line[c] = $0; at[$1] = c
         key = $3 " " $4 " " $5; if (have[key] > 0) have[key]--; else out[c] = 1 }
    END {
      for (j = 1; j <= c; j++) if (out[j]) for (k = 1; k <= c; k++) if (k != j && out[k]) {
        a = 0; q = par[j]
        for (s = 0; (q in at) && s < c && !a; s++) { if (at[q] == k) a = 1; q = par[at[q]] }
        if (a) after[j, k] = 1
        else if (mp[k] == mp[j] || mp[k] == "/" || index(mp[j], mp[k] "/") == 1) after[k, j] = 1
      }
      left = 0; for (j = 1; j <= c; j++) if (out[j]) left++
      while (left > 0) {
        p = 0
        for (j = 1; j <= c && !p; j++) if (out[j] && !done[j]) {
          p = j; for (k = 1; k <= c; k++) if (out[k] && !done[k] && after[j, k]) { p = 0; break } }
        if (!p) for (j = 1; j <= c && !p; j++) if (out[j] && !done[j]) p = j
        done[p] = 1; left--; print line[p]
      }
    }' | {
  t=
  while read -r id par num root mp opts ty src sopts; do
    case "$root" in *//deleted) printf 'gone %s\n' "$mp"; continue ;; esac
    unesc "$mp"; m=$u; unesc "$root"; r=$u
    case ",$sopts," in *,ro,*) o=ro ;; *) o=rw ;; esac
    d=$(printf '%s\n' "$bynum" | awk -v k="$num" '$1 == k { print $2; exit }')
    if [ -n "$d" ]; then s=/dev/$d; else unesc "$src"; s=$u; fi    # btrfs: an anonymous number, so its source
    [ "$ty" != btrfs ] || o="$o,subvolid=5"                         # its top level, which the roots start from
    # a whole by its device mounted there; where that fails as a part does, from the device's mount in a directory
    # (review of a7bf08c: the kernel refuses a new mount of a filesystem where the same filesystem is on top, as for a
    # self-bind or a whole bound over a part; a bind there works)
    if [ "$r" = / ] && [ "$ty" != btrfs ] && mount -t "$ty" -o "$o" "$s" "$m" 2>/dev/null; then
      :
    elif { [ -n "$t" ] || t=$(tmpdir); } && mount -t "$ty" -o "$o" "$s" "$t" 2>/dev/null; then
      mount --bind "$t$r" "$m" 2>/dev/null; x=$?
      umount "$t" 2>/dev/null || umount -l "$t" 2>/dev/null
      [ "$x" = 0 ]
    else false; fi || { printf 'no %s\n' "$mp"; continue; }
    # read-only where it was, or not at all (lazily where it is in use already, but only for a filesystem live() still
    # sees then: review of 90dd26f, a lazily detached vfat mount was left live where no later check could see it;
    # "rw" if it cannot go)
    case ",$opts," in *,ro,*) mount -o remount,bind,ro "$m" 2>/dev/null || {
        if umount "$m" 2>/dev/null || { tracked "$ty" && umount -l "$m" 2>/dev/null; }; then printf 'no %s\n' "$mp"
        else printf 'rw %s\n' "$mp"; fi; continue; } ;; esac
    printf 'ok %s\n' "$mp"
  done
  [ -z "$t" ] || rmdir "$t" 2>/dev/null; }
}
back() {     # $1 why, $2 the exit code (modes 0 and 1): what this run unmounted is mounted again first; if a part of it
             # cannot be, 11
  r=$(restore)
  set -f
  no=; for x in $(printf '%s\n' "$r" | sed -n 's/^no //p'); do unesc "$x"; no="$no $u"; done
  for x in $(printf '%s\n' "$r" | sed -n 's/^gone //p'); do
    unesc "$x"; no="$no $u (what was bound there was removed or replaced since)"; done
  for x in $(printf '%s\n' "$r" | sed -n 's/^rw //p'); do
    unesc "$x"; no="$no $u (it is back, but writable where it was read-only)"; done
  ok=; for x in $(printf '%s\n' "$r" | sed -n 's/^ok //p'); do unesc "$x"; ok="$ok $u"; done
  set +f
  [ -z "$no" ] || { printf '%s\n' "$1; and it could not be mounted again at:$no" >&2; exit 11; }
  printf '%s\n' "$1${ok:+; it is mounted again at:$ok}" >&2; exit "$2"
}
i=0; n=0
while :; do
  left=$(mounts)
  [ -n "$left" ] || break
  n=$((n+1))
  if [ $n -gt 64 ]; then
    [ "$force" = 2 ] || back "it is still mounted after 64 rounds of unmounts" 11
    echo "it is still mounted after 64 rounds of unmounts" >&2; exit 11
  fi
  err=; moved=
  set -f
  for m in $left; do
    unesc "$m"; if out=$(umount "$u" 2>&1); then moved=1; else err=$out; fi
  done
  set +f
  [ -z "$moved" ] || continue      # one went (a bind mount of it): the others again
  i=$((i+1))
  if [ "$force" = 0 ]; then
    h=$(holders)
    back "it is in use in the sandbox: ${err:-busy}${h:+; held by:$(named $h)}" 10
  fi
  if [ $i -gt 5 ]; then
    [ "$force" = 2 ] || back "it is still mounted after its users were killed: ${err:-busy}" 11
    printf '%s\n' "it is still mounted after its users were killed: ${err:-busy}" >&2; exit 11
  fi
  kill_holders
done
# the last word: the filesystem must be gone, not only its mounts here (review of 8c5c302: a delete's lazy detach of
# another filesystem can take a bind mount of the volume along, unseen). What still holds it is named, or with force
# killed (review of 64c0019: it was not looked for)
if live; then
  # a device or swap still on it (only a sandbox that goes, or a race, gets this far with one): nothing to kill
  st=$(stacked; swaps)
  if [ -n "$st" ]; then
    set -f; w=; for x in $st; do unesc "$x"; w="$w $u"; done; set +f
    [ "$force" = 2 ] || back "devices or swap on it stay:$w; remove them first" 12
    printf '%s\n' "devices or swap on it stay:$w" >&2; exit 11
  fi
  if [ "$force" != 0 ]; then
    r=0
    while live && [ $r -lt 5 ]; do r=$((r+1)); kill_holders; done
  fi
  if live; then
    h=$(holders)                   # one scan for the answer (review of e381d64: without force a holder that came
                                   # between two scans was answered as killed)
    if [ -n "$h" ] && [ "$force" = 0 ]; then
      why="it is in use in the sandbox where no mount of it is listed; held by:$(named $h)"; code=10
    elif [ -n "$h" ]; then         # named, killed, and still there (review of 3bd4171: the message said none)
      why="it is still in use in the sandbox after its users were killed; held by:$(named $h)"; code=11
    else
      why="its filesystem is still in use in the sandbox by something no scan of its processes can name (an overlay"
      why="$why with a layer on it, a mount namespace no process is in); remove that first"; code=12
    fi
    [ "$force" = 2 ] || back "$why" "$code"
    printf '%s\n' "$why" >&2; exit 11
  fi
fi
blockdev --flushbufs "$dev" 2>/dev/null
echo sandredu-volume-out
exit 0
'''


class _Background:
    """One background command: state, the last BG_KEEP_BYTES of each output stream, and how much was dropped
    before them (offsets are counted from the command's first byte)."""

    def __init__(self, xid: str, argv: list[str], seq: int):
        self.id, self.argv, self.seq = xid, argv, seq
        self.status = "running"               # running, exited, lost
        self.pid: Optional[int] = None
        self.exit_code: Optional[int] = None
        self.signal: Optional[int] = None
        self.error: Optional[str] = None
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.ended_at: Optional[str] = None
        self.t0 = time.monotonic()
        self.duration_ms: Optional[float] = None
        self.kill_sent: Optional[str] = None
        self.buf = {"stdout": bytearray(), "stderr": bytearray()}
        self.base = {"stdout": 0, "stderr": 0}          # offset of buf's first byte
        self.sha = {"stdout": hashlib.sha256(), "stderr": hashlib.sha256()}
        self.pid_pending = b""                         # stderr bytes before the wrapper's pid line was complete
        self.saved = False                             # its output stream cut by a save (Shim.save, decision D20)

    def to_saved(self, keep: int) -> dict[str, Any]:
        """What a save keeps of it: its summary, argv and seq, and the last `keep` bytes of each output stream with
        their offsets (so offsets asked for after the restore mean what they meant)."""
        out = {**self.summary(), "argv": list(self.argv), "seq": self.seq}
        for kind in ("stdout", "stderr"):
            tail = bytes(self.buf[kind][-keep:]) if keep else b""
            out[f"{kind}_tail_b64"] = base64.b64encode(tail).decode()
            out[f"{kind}_tail_at"] = self.end(kind) - len(tail)
        return out

    @classmethod
    def from_saved(cls, d: dict[str, Any]) -> "_Background":
        b = cls(str(d["id"]), [str(a) for a in d.get("argv") or []], int(d.get("seq") or 0))
        for k in ("status", "pid", "exit_code", "signal", "error", "started_at", "ended_at", "duration_ms",
                  "kill_sent"):
            setattr(b, k, d.get(k))
        for kind in ("stdout", "stderr"):
            b.buf[kind] = bytearray(base64.b64decode(d.get(f"{kind}_tail_b64") or ""))
            b.base[kind] = int(d.get(f"{kind}_tail_at") or 0)
        b.saved = True
        return b

    def end(self, kind: str) -> int:
        return self.base[kind] + len(self.buf[kind])

    def summary(self) -> dict[str, Any]:
        return {"id": self.id, "status": self.status, "cmdline": shlex.join(self.argv), "pid": self.pid,
                "exit_code": self.exit_code, "signal": self.signal, "error": self.error,
                "started_at": self.started_at, "ended_at": self.ended_at, "duration_ms": self.duration_ms,
                "kill_sent": self.kill_sent, "stdout_bytes": self.end("stdout"), "stderr_bytes": self.end("stderr")}


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 3)


def _between(t0: float, t1: float) -> float:
    """Milliseconds from perf_counter reading t0 to t1."""
    return round((t1 - t0) * 1000, 3)


def _utc(t: Optional[float]) -> Optional[str]:
    """A wall-clock time as UTC ISO 8601 with milliseconds, e.g. 2026-11-18T01:02:03.456Z."""
    if t is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


# Guest events are written by untrusted code's own actions (every exec in the guest sends its full argv, frames up
# to 16 MiB), so each record is bounded and each sandbox has a byte budget and a rate for them; without that a loop
# of execs with long arguments filled the host disk (security review, finding 4). Rules still see every event.
GUEST_ARGV_BYTES = 4096
GUEST_FIELD_BYTES = 1024
GUEST_MAX_KEYS = 32
GUEST_EVENTS_DEFAULT = {"max_bytes": 64 * 1024 * 1024, "rate": 200}
DROP_NOTE_EVERY_S = 60.0


def _bounded_guest_event(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    cut = len(data) > GUEST_MAX_KEYS
    for k, v in list(data.items())[:GUEST_MAX_KEYS]:
        k = str(k)[:64]
        if k == "argv" and isinstance(v, list):
            kept, n = [], 0
            for a in v:
                a = str(a)
                if n + len(a) > GUEST_ARGV_BYTES:
                    kept.append(a[:max(0, GUEST_ARGV_BYTES - n)])
                    cut = True
                    break
                kept.append(a)
                n += len(a)
            out[k] = kept
        elif isinstance(v, str):
            out[k] = v[:GUEST_FIELD_BYTES]
            cut = cut or len(v) > GUEST_FIELD_BYTES
        elif isinstance(v, (dict, list)):
            text = json.dumps(v, default=str)
            if len(text) > GUEST_FIELD_BYTES:
                out[k], cut = text[:GUEST_FIELD_BYTES], True
            else:
                out[k] = v
        else:
            out[k] = v
    if cut:
        out["truncated"] = True
    return out


# The bandwidth cap of an owner process made without one (net_rate_mbit not given: an agent from before caps, or a
# conductor's row without the key): the cap its snapshot's NIC carries, None for a template's. Leaving the cap out never
# takes one away; only an explicit None does (review of 55a9bfc..80b9ea5, finding 2; docs/net-rate.md)
SNAPSHOT_CAP: Any = object()


def cap_from_config(cfg: dict[str, Any]) -> Any:
    """The `net_rate_mbit` an owner process's config gives, or SNAPSHOT_CAP when it has no such key."""
    return cfg["net_rate_mbit"] if "net_rate_mbit" in cfg else SNAPSHOT_CAP


class Shim:
    def __init__(self, sandbox_id: str, workdir: pathlib.Path, snapshot: base.Snapshot, engine: base.Engine,
                 rules: Optional[list[dict[str, Any]]] = None, netns: Optional[str] = None,
                 tap: Optional[str] = None, prefault_argv: Optional[list[str]] = None,
                 guest_port: int = 1024, egress_port: Optional[int] = None, idle_pause_s: int = 0,
                 guest_mtu: Optional[int] = None, pause_warm: bool = True,
                 guest_events: Optional[dict[str, Any]] = None, egress_deny: Optional[list[str]] = None,
                 egress_own: Optional[list[str]] = None, wake_on_traffic: bool = False,
                 egress_host_allow: Optional[list[str]] = None, net_rate_mbit: Any = SNAPSHOT_CAP,
                 direct_bind: Optional[dict[str, Any]] = None):
        self.sandbox_id = sandbox_id
        # the sandbox's bandwidth cap in Mbit/s each way (docs/net-rate.md): a cold create's from its start, a warm VM's
        # from its claim; its VM has it whenever it runs (start, claim and every wake set it before the VM runs).
        # Not given: the cap its snapshot carries (SNAPSHOT_CAP)
        self.net_rate_mbit = base.net_rate_mbit((snapshot.meta or {}).get("net_rate_mbit")
                                                if net_rate_mbit is SNAPSHOT_CAP else net_rate_mbit)
        # the platform's deny list ([agent] egress_deny_cidrs) and the subnets of the sandbox's own ports, for its proxy
        self.egress_deny = list(egress_deny or [])
        self.egress_own = list(egress_own or [])
        # the host's own address and port pairs its proxy lets through all the same ([agent] egress_host_allow)
        self.egress_host_allow = list(egress_host_allow or [])
        self.workdir = pathlib.Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.snapshot = snapshot
        self.engine = engine
        self.rules = RuleSet(rules)
        self.netns = netns
        self.tap = tap
        self.prefault_argv = prefault_argv
        self.guest_port = guest_port
        self.egress_port = egress_port
        self.idle_pause_s = idle_pause_s
        self.pause_warm = pause_warm
        self._warm_paused = False            # whether the warm VM is actually paused (claim resumes only then)
        self.guest_mtu = guest_mtu
        self._auto_paused = False
        self._last_busy = time.monotonic()
        self._idle_holds = 0                 # work under way that idle pause must not stop (_held_awake, self._lock)
        self._last_cpu: Optional[float] = None
        self.egress = None
        self.direct = None                 # the direct command endpoint (docs/direct.md), from a claim that asks
        # where a warm VM on a network of an owner's binds that endpoint's socket ahead ({"port", "address"}, the agent's
        # _direct_bind_for), and the socket so bound, not listening, for its first claim (direct.Prebound; S3 M1)
        self._direct_bind = dict(direct_bind) if isinstance(direct_bind, dict) else None
        self._prebound: Any = None
        self._event_guest: Optional[GuestClient] = None
        self.log = EventLog(str(self.workdir / "events.jsonl"), sandbox_id)
        ge = {**GUEST_EVENTS_DEFAULT, **(guest_events or {})}
        self._ge_max_bytes = int(ge["max_bytes"])
        self._ge_rate = float(ge["rate"])
        self._ge_tokens = self._ge_rate * 10            # a burst of ten seconds' worth
        self._ge_at = time.monotonic()
        self._ge_bytes = 0
        self._ge_dropped = 0                            # not written since the last note
        self._ge_dropped_total = 0
        self._ge_noted_at: Optional[float] = None
        self._ge_lock = threading.Lock()
        self.handle: Optional[base.VMHandle] = None
        # usage since the claim (decision D14, item 3): set before the first state, which the setter counts. The
        # paused counters change in two steps: one small lock for the setter and usage() (review of 8ce49a0)
        self._usage_lock = threading.Lock()
        self._paused_s = 0.0
        self._paused_at: Optional[float] = None
        # suspended seconds (a part of the paused ones: the vCPUs stop either way, a suspended VM also holds no memory)
        self._suspended_s = 0.0
        self._suspended_at: Optional[float] = None
        # CPU seconds of VM processes that ended since the claim (a suspend ends one; the wake starts another, whose
        # own count starts at 0), and whether any was counted (a VM whose CPU time cannot be read counts none: None)
        self._cpu_done = 0.0
        self._cpu_banked = False
        # suspend to disk (decision D14, item 4): the snapshot the VM wakes from, a suspend under way, and the calls
        # that use the VM now (exec, files), counted so that a suspend never starts under one
        self._suspended: Optional[base.Snapshot] = None
        self._suspending = False
        # saved for the host's maintenance (decision D20): a save under way (calls get Saved), and what a restore found
        self._saving = False
        self._restored: Optional[dict[str, Any]] = None
        # inbound traffic wakes a sandbox that idle pause put to sleep, also once suspended ([agent]
        # wake_suspended_on_traffic, docs/wake-on-traffic.md): the TAP held while suspended, the wake asked for (when),
        # and a token that stale timers and callbacks of an earlier hold compare (all under _traffic_lock)
        self.wake_on_traffic = bool(wake_on_traffic)
        self._slept_idle = False             # suspended from an idle pause (not by its owner or a rule)
        self._traffic: Optional[traffic.TrafficWatch] = None
        self._traffic_asked: Optional[float] = None
        self._traffic_token = 0
        self._traffic_lock = threading.Lock()
        # the bytes through the sandbox's NIC (net_bytes, docs/net-rate.md): tap0's counters as last read, what earlier
        # counters of a device made again had counted, and the totals at a warm VM's claim (counted from there)
        self._nic_lock = threading.Lock()
        self._nic_last = (0, 0)
        self._nic_offset = [0, 0]
        self._nic_base = (0, 0)
        self._calls = 0
        self._calls_lock = threading.Lock()
        self._usage_end: Optional[float] = None          # when the VM was destroyed: the counts stop there
        self._usage_final: dict[str, Any] = {}           # the usage at that moment, for the agent's destroy
        self._usage_t0: Optional[float] = None
        self._usage_wall0: Optional[float] = None
        self._cpu0: Optional[float] = None
        self._cpu_last: Optional[float] = None
        # direct pause and resume (docs/direct-pause-resume.md): a pause made through the direct endpoint (cleared by
        # the state setter whenever the VM leaves paused); the leases the front service sends and the token's
        # revocation, under a small lock of their own, taken after self._lock and never before it (rule I12); the
        # owner's own bucket; the counters of the calls' records; the refusals noted (direct.refused, one a minute per
        # code); the clocks (tests move them)
        self._direct_paused = False
        self._lease_lock = threading.Lock()
        self._lease: Optional[dict[str, Any]] = None
        self._lease_epoch = 0
        self._lease_seq = 0
        self._lease_withdrawn: Optional[dict[str, Any]] = None
        self._lease_on = False
        self._direct_revoked = False
        self._bucket = float(self.BUCKET_BURST)
        self._bucket_at: Optional[float] = None
        self._refused: dict[str, list[float]] = {}
        self._direct_counts = DirectCounts()
        self._direct_counted = False      # an endpoint with pause or resume ran: vm.destroyed carries the counters
        self._direct_mono = time.monotonic
        self._direct_wall = time.time
        self.state = "new"
        # set when destroy starts (before the guest channels close), so a call it interrupts reports why
        self._destroy_reason: Optional[str] = None
        self.owner: dict[str, Any] = {}
        self.timings: dict[str, float] = {}
        self._lock = threading.RLock()
        self._idle: list[GuestClient] = []
        self._pool_lock = threading.Lock()
        # the guest connections calls have taken and not given back (a connection that failed is closed, and is not
        # counted): a snapshot is refused while one is open, as it resets every connection the guest has
        self._out: "weakref.WeakSet[GuestClient]" = weakref.WeakSet()
        # set by a snapshot taken while the VM was paused: the guest closes its event stream when it resumes (the
        # snapshot reset its transport), so it is opened again then
        self._events_reopen = False
        # Cinder volumes in the guest, by slot (docs/volumes.md); one attach or detach at a time
        self._volumes: dict[int, dict[str, Any]] = {}
        self._vol_lock = threading.Lock()
        self._cancelled: set[str] = set()   # attachment ids of attaches the agent gave up on (volume_detach)
        # background commands (exec_start): kept while they run and BG_FINISHED_KEPT after, gone with the sandbox
        self._bg: dict[str, _Background] = {}
        self._bg_cond = threading.Condition()
        # open streams (terminals, docs/terminal.md): session id -> the event that ends its relay, its two sockets and
        # its kind (terminal or ssh: a revoked SSH key ends the ssh ones)
        self._streams: dict[str, tuple[threading.Event, Any, Any, str]] = {}
        self._streams_lock = threading.Lock()
        self._stream_reasons: dict[str, str] = {}   # session -> why it was stopped (end_sessions)
        # when end_sessions last ended a kind ("*": all), and the sessions it ended by id: a session handed out before
        # (its token still valid) is refused (the review of the review's fixes, finding 5)
        self._ended_at: dict[str, float] = {}
        self._ended_ids: dict[str, float] = {}
        # SSH (docs/ssh.md): the fingerprints of the keys set last, and the host keys this owner process made for the
        # sandbox (private keys included: written into the guest at each change of its keys, never logged)
        self._ssh_fps: set[str] = set()
        self._ssh_host_pairs: list[dict[str, Any]] = []
        # secrets (docs/secrets.md): as set last, with their placeholders, in memory only; one change of them or of
        # their CA at a time (set_secrets, _renew_secrets_ca)
        self._secrets: Optional[list[dict[str, Any]]] = None
        self._secrets_lock = threading.RLock()
        self._ca_stop = threading.Event()
        # a sandbox with no end (P39): its live log in day parts, aged by these days (set_live_log), and the thread
        # that ages them
        self._live_log: Optional[dict[str, int]] = None
        self._live_stop = threading.Event()
        self._live_thread: Optional[threading.Thread] = None
        self.log.append("engine", "shim.start", {"pid": os.getpid(), "engine": engine.name,
                                                  "snapshot": snapshot.id})

    # -- guest connections ----------------------------------------------------------------------------------
    def _new_guest(self) -> GuestClient:
        assert self.handle is not None and self.handle.guest_socket is not None
        g = GuestClient(str(self.handle.guest_socket), port=self.guest_port)
        g.connect(deadline_s=10)
        return g

    def _acquire(self) -> GuestClient:
        with self._pool_lock:
            g = self._idle.pop() if self._idle else None
        if g is None:
            g = self._new_guest()
        with self._pool_lock:
            self._out.add(g)
        return g

    def _release(self, g: GuestClient) -> None:
        with self._pool_lock:
            self._out.discard(g)
            if g.connected:
                self._idle.append(g)

    def _guest_calls_in_flight(self) -> int:
        """Guest connections a call holds now (exec, files, a claim): open ones only."""
        with self._pool_lock:
            return sum(1 for g in list(self._out) if g.connected)

    def _reopen_guest_events(self) -> None:
        """The guest's event stream again, after a snapshot: Firecracker resets the guest's vsock transport when it
        writes one, and the guest then closes every connection it had, the event stream among them, which nothing
        opened again: the parent's guest events stopped, and its guest rules (a kill rule among them) with them
        (review of d3b45e6, finding 4). A paused VM's guest answers after its resume, which opens it then."""
        old, self._event_guest = self._event_guest, None
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
        if self.state == "running":
            self._events_reopen = False
            self._start_guest_events()
        else:
            self._events_reopen = True

    def _after_resume(self) -> None:
        if self._events_reopen and self.state == "running":
            self._events_reopen = False
            self._start_guest_events()
        self._ca_check_soon()

    def _drop_guests(self) -> None:
        with self._pool_lock:
            for g in self._idle:
                g.close()
            self._idle.clear()

    # -- in-guest events (advisory) ------------------------------------------------------------------------
    def _guest_record(self, kind: str, data: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Write a guest event within the sandbox's budget and rate; None when it is dropped. Drops are counted and
        noted in host records, at most one a minute."""
        size = len(json.dumps(data, default=str)) + 320          # the record's fixed fields and hashes
        now = time.monotonic()
        with self._ge_lock:
            self._ge_tokens = min(self._ge_rate * 10, self._ge_tokens + (now - self._ge_at) * self._ge_rate)
            self._ge_at = now
            reason = None
            if self._ge_bytes + size > self._ge_max_bytes:
                reason = "size"
            elif self._ge_tokens < 1:
                reason = "rate"
            if reason is None:
                self._ge_tokens -= 1
                self._ge_bytes += size
            else:
                self._ge_dropped += 1
                self._ge_dropped_total += 1
                note = self._ge_noted_at is None or now - self._ge_noted_at >= DROP_NOTE_EVERY_S
                if note:
                    self._ge_noted_at = now
                    dropped, self._ge_dropped = self._ge_dropped, 0
        if reason is None:
            return self.log.append("guest", kind, data, trust="guest")
        if note:
            self.log.append("engine", "events.guest_dropped",
                            {"reason": reason, "dropped": dropped, "dropped_total": self._ge_dropped_total,
                             "budget_bytes": self._ge_max_bytes, "rate_per_s": self._ge_rate})
        return None

    def _start_guest_events(self) -> None:
        """Stream the guest's process events into the log (source guest, trust guest) and run the rules on them."""
        try:
            g = self._new_guest()
        except Exception as e:  # noqa: BLE001
            self.log.append("engine", "guest.events_unavailable", {"error": str(e)})
            return

        def on_event(frame: dict[str, Any]) -> None:
            data = {k: v for k, v in frame.items() if k not in ("id", "type", "ok")}
            kind = str(data.pop("kind", "event"))[:64]
            if isinstance(data.get("argv"), list):
                data["cmdline"] = shlex.join(str(a) for a in data["argv"])
            self._last_busy = time.monotonic()
            d = self.rules.evaluate("guest", kind, data)      # on the whole event, written or not
            rec = self._guest_record(kind, _bounded_guest_event(data))
            if d.action in ("kill", "pause", "deny"):
                self.log.append("rule", "rule.match", {"rule": d.rule_id, "action": d.action,
                                                       "seq": rec["seq"] if rec else None})
                if d.action == "kill":
                    threading.Thread(target=self._end_itself, args=(f"rule {d.rule_id}",), daemon=True).start()
                elif d.action == "pause" and self.state == "running":
                    threading.Thread(target=self.pause, kwargs={"reason": f"rule {d.rule_id}"},
                                     daemon=True).start()

        try:
            g.stream_events(on_event)
            self._event_guest = g
        except Exception as e:  # noqa: BLE001 - older guest agents do not know subscribe_events
            g.close()
            self.log.append("engine", "guest.events_unavailable", {"error": str(e)})

    # -- lifecycle ------------------------------------------------------------------------------------------
    def start(self, warm: bool = True) -> dict[str, Any]:
        """Restore the VM. With warm=True it ends paused, waiting for a claim (off the critical path)."""
        with self._lock:
            if self.state != "new":
                raise InvalidState(f"start in state {self.state}")
            t0 = time.perf_counter()
            self._check_net_rate(self.net_rate_mbit)
            spec = base.VMSpec(sandbox_id=self.sandbox_id, workdir=self.workdir, netns=self.netns, tap_name=self.tap,
                               net_rate_mbit=self.net_rate_mbit)
            self.handle = self.engine.restore(self.snapshot, spec, resume=True)
            self.timings["restore_ms"] = _ms(t0)
            self._net_rate_held("start")
            t1 = time.perf_counter()
            g = self._new_guest()
            pong = g.ping()
            self.timings["guest_connect_ms"] = _ms(t1)
            mtu_error = None
            if self.guest_mtu:
                # The template's snapshot carries MTU 1500; the sandbox network may be smaller (Geneve: 1442).
                # sysfs works in any Linux guest with the current agent (no new protocol op). Not fatal: TCP is
                # also covered by the MSS clamp in the sandbox namespace.
                t_mtu = time.perf_counter()
                try:
                    g.write_file(f"/sys/class/net/{GUEST_IF}/mtu", str(int(self.guest_mtu)).encode(), mkdirs=False)
                except GuestError as e:
                    mtu_error = str(e)
                self.timings["guest_mtu_ms"] = _ms(t_mtu)
            if self.prefault_argv:
                t2 = time.perf_counter()
                g.exec(self.prefault_argv, timeout_ms=30000)
                self.timings["prefault_ms"] = _ms(t2)
            self._release(g)
            if self.guest_mtu:
                self.log.append("engine", "vm.net_config", {"interface": GUEST_IF, "mtu": int(self.guest_mtu),
                                                            "ok": mtu_error is None, "error": mtu_error})
            self.log.append("engine", "vm.restored", {"timings": dict(self.timings),
                                                      "engine_timings": self.handle.meta.get("timings"),
                                                      "guest_boot_id": pong.get("boot_id")})
            self._start_guest_events()
            self._start_egress()
            if warm and self.netns and self._direct_bind:
                self._direct_prebind()
            if warm:
                if self.pause_warm:
                    self.engine.pause(self.handle)
                    self._warm_paused = True
                    self.log.append("engine", "vm.paused", {"reason": "warm"})
                self.state = "warm"
            else:
                self.state = "running"
            self.timings["start_total_ms"] = _ms(t0)
            return {"state": self.state, "timings": dict(self.timings), "net_rate_mbit": self.net_rate_mbit}

    def _direct_prebind(self) -> None:
        """A warm VM's direct endpoint socket, bound ahead in its namespace on the address and port the agent named
        (direct.Prebound; redu's speed plan of 4 Dec 2026, S3 M1), off the claim's path. It does not listen: until a
        claim that asks for the endpoint takes it, every connection to that port is refused as before. A failure here
        leaves the claim the path from before (the socket made at the claim); nothing is logged, a socket that does not
        listen being no endpoint. Its time is the start's `direct_bind_ms`."""
        from sandredu.shim.direct import Prebound

        t = time.perf_counter()
        try:
            b = self._direct_bind or {}
            self._prebound = Prebound(self.netns, int(b["port"]), str(b["address"]))
        except Exception:  # noqa: BLE001 - the claim then makes its socket itself
            self._prebound = None
        self.timings["direct_bind_ms"] = _ms(t)

    def _prebound_drop(self) -> None:
        """A socket bound ahead and not taken (Prebound), closed with its waiting thread."""
        pre, self._prebound = self._prebound, None
        if pre is not None:
            pre.close()

    def _start_egress(self) -> None:
        """The sandbox's egress proxy in its namespace (a start, a restore), when it has a network and a proxy port."""
        if self.netns and self.egress_port:
            from sandredu.shim.egress import RESOLVER, EgressProxy
            self.egress = EgressProxy(self.netns, self._log_net,
                                      lambda data: self.rules.evaluate("net", "egress.connect", data),
                                      port=self.egress_port, resolver=RESOLVER,
                                      on_kill=lambda reason: threading.Thread(
                                          target=self._end_itself, args=(reason,), daemon=True).start(),
                                      deny_cidrs=self.egress_deny, own_cidrs=self.egress_own,
                                      host_allow=self.egress_host_allow)
            d = getattr(self, "direct", None)
            if d is not None and d.address[0]:
                # a new proxy (a failed save's restart) refuses the guest its own endpoint as the old one did (review
                # of f388f72, new item 2)
                self.egress.refuse_pair(d.address[0], d.port)
            self.egress.start()

    def _log_net(self, source: str, kind: str, data: Optional[dict[str, Any]] = None,
                 trust: str = "host") -> dict[str, Any]:
        """The egress proxy's records: each is activity for idle pause, but a running total (egress.bytes), which is
        written up to a minute after the traffic it counts."""
        if kind != "egress.bytes":
            self._last_busy = time.monotonic()
        return self.log.append(source, kind, data, trust)

    # -- the bandwidth cap (docs/net-rate.md) ---------------------------------------------------------------------
    def _check_net_rate(self, mbit: Optional[int]) -> None:
        """A cap this owner process's engine cannot apply is refused before anything runs (never a sandbox without the
        cap it was asked for)."""
        if mbit is not None and not getattr(self.engine, "net_rate_limits", False):
            raise Unsupported(f"engine {self.engine.name} cannot cap a sandbox's bandwidth (net_rate_mbit)")

    def _net_rate_held(self, at: str) -> None:
        """After a restore: the VM must report the cap it was given (an engine that says it caps but ignored the cap
        is ended here, not handed out), and a cap is written into the event log."""
        assert self.handle is not None
        got = (self.handle.meta or {}).get("net_rate_mbit") if getattr(self.engine, "net_rate_limits", False) \
            else None
        if got != self.net_rate_mbit:
            handle, self.handle = self.handle, None
            try:
                self.engine.destroy(handle)
            except Exception as e:  # noqa: BLE001 - the refusal below is the answer
                self.log.append("engine", "vm.stop_incomplete", {"error": f"{type(e).__name__}: {e}"})
            raise base.EngineError(f"engine {self.engine.name} restored the VM with bandwidth cap {got!r} Mbit/s, not "
                                   f"{self.net_rate_mbit!r}")
        if self.net_rate_mbit is not None:
            self.log.append("engine", "vm.net_rate", {"mbit": self.net_rate_mbit, "at": at})

    def claim(self, owner: dict[str, Any], env: Optional[dict[str, str]] = None,
              request_id: Optional[str] = None, rules: Optional[list[dict[str, Any]]] = None,
              idle_pause_s: Optional[int] = None, disk_gb: Optional[int] = None,
              net: Optional[dict[str, Any]] = None, user_snapshot: bool = False,
              net_rate_mbit: Optional[int] = None, direct: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """The critical path: resume a warm VM and hand it to its owner (and the owner's rules and settings).

        `direct`: the agent's direct endpoint for this owner ([agent] direct_port, docs/direct.md): `port`, `token` and
        the API's exec limits, for a sandbox on a network of its owner's. Started once the VM is handed over; the
        answer's `direct` names the port (never the token), and an endpoint that could not start leaves it out, so
        the sandbox's commands go through the API.

        `net_rate_mbit`: the owner's bandwidth cap (docs/net-rate.md), set on the VM before it resumes and before the
        guest gets anything; a cap that cannot be set fails the claim. None leaves the VM's own (a cold create's, from
        its start). The answer's `net_rate_mbit` is the cap the VM has.

        `user_snapshot`: the VM is a user snapshot's (a fork, a create from a snapshot), whose SSH is its parent's: the
        guest resets it after its claim (_ssh_reset; docs/ssh.md).

        `net`: the agent moved the VM's namespace onto a network of its owner's for this claim
        (docs/warm-networks.md): `network_id`, and `mtu` when that network's MTU differs from the one the guest has,
        written into the guest before the guest's claim. Recorded as `vm.net_config`, so the owner's event log shows
        the move; the answer's `net` tells the agent it was understood."""
        with self._lock:
            t0 = time.perf_counter()
            # a claim never keeps an endpoint from before it, whatever it asks (security review of 2 Dec 2026, finding 6)
            self._direct_stop()
            rate = base.net_rate_mbit(net_rate_mbit)     # checked before anything changes
            if rate is not None and rate != self.net_rate_mbit:
                self._check_net_rate(rate)
                if self.state not in ("warm", "running") or self.handle is None:
                    raise InvalidState(f"claim in state {self.state}")
            if rules is not None:
                new = RuleSet(rules)          # warm VMs start without an owner; its rules arrive with the claim
                with self._egress_decisions():
                    self.rules = new
            if idle_pause_s is not None:
                self.idle_pause_s = max(0, int(idle_pause_s))   # likewise the owner's idle pause setting
            own = self._own_at_claim(net) if net is not None else None
            self.log.append("api", "sandbox.claim", {"owner": owner, "request_id": request_id,
                                                     "rules": [r.get("id") for r in (rules or [])]})
            d = self.rules.evaluate("api", "sandbox.claim", dict(owner))
            if not d.allowed:
                self.log.append("rule", "rule.deny", {"rule": d.rule_id, "message": d.message})
                raise Denied(d.rule_id, d.message)
            rate_s = 0.0
            if rate is not None and rate != self.net_rate_mbit:
                # on the VM before the claim resumes it and before the guest's claim, so nothing of the owner's passes at
                # another rate (docs/net-rate.md). A warm VM waits paused, or runs idle where [agent] keep_warm_running
                # keeps it running (public templates by default): no code of the owner's runs before the guest's claim
                t_rate = time.perf_counter()
                self.engine.set_net_rate(self.handle, rate)
                self.net_rate_mbit = rate
                rate_s = time.perf_counter() - t_rate
                self.log.append("engine", "vm.net_rate", {"mbit": rate, "at": "claim"})
            if self.state == "warm":
                if self._warm_paused:
                    self.engine.resume(self.handle)
                    self._warm_paused = False
                if self.egress is not None:
                    # what the warm VM's own programs sent while it waited is the pool's, not its owner's
                    # (net egress.bytes, docs/net-rate.md)
                    self.egress.reset_totals()
                self._nic_from_now()          # likewise its NIC's bytes (net_bytes): one file read
            elif self.state != "running":
                raise InvalidState(f"claim in state {self.state}")
            t1 = time.perf_counter()
            g = self._acquire()
            moved: Optional[dict[str, Any]] = None
            mtu_s = 0.0
            try:
                if net is not None:
                    t_mtu = time.perf_counter()
                    moved = self._net_at_claim(g, net, own)
                    mtu_s = time.perf_counter() - t_mtu
                gr = g.claim(self.sandbox_id, env=env or {})
                t_ssh = time.perf_counter()
                if user_snapshot:
                    self._ssh_reset(g)
                ssh_s = time.perf_counter() - t_ssh
            finally:
                self._release(g)
            t2 = time.perf_counter() - ssh_s
            # the env the guest got: kept (in memory) for set_secrets, which writes the env file again
            self._claim_env = dict(env or {})
            self.owner = dict(owner)
            self.state = "running"
            self._last_busy = time.monotonic()
            if self.idle_pause_s and not getattr(self, "_idle_thread", None):
                self._idle_thread = threading.Thread(target=self._idle_loop, daemon=True, name="idle")
                self._idle_thread.start()
            timings = {"resume_ms": round((t1 - t0) * 1000, 3),
                       "guest_claim_ms": round((t2 - t1 - mtu_s) * 1000, 3), "claim_total_ms": _ms(t0)}
            if moved is not None and "mtu" in moved:
                timings["guest_mtu_ms"] = round(mtu_s * 1000, 3)
            if user_snapshot:
                timings["ssh_reset_ms"] = round(ssh_s * 1000, 3)
            if rate_s:
                timings["net_rate_ms"] = round(rate_s * 1000, 3)     # part of resume_ms
            if isinstance(gr, dict) and isinstance(gr.get("took_us"), (int, float)):
                # the guest's own handling time; the rest of guest_claim_ms is transport and vCPU wake-up
                timings["guest_took_ms"] = round(gr["took_us"] / 1000, 3)
            if disk_gb:
                self._grow_scratch(int(disk_gb) * 1024 ** 3, timings)
            self.log.append("engine", "vm.resumed", {"timings": timings})
            self._usage_begin()
            # the range its VM was built with (docs/elastic.md): the API keeps it as the sandbox's own; and its
            # bandwidth cap (docs/net-rate.md), which the agent and the API check against what they asked
            t_direct = time.perf_counter()
            # the socket its warm start bound (S3 M1) serves this claim's endpoint, if it asks for one, at most: a claim
            # without one, or a VM moved by attach_network (another address), leaves it closed and unused
            pre, self._prebound = self._prebound, None
            if pre is not None and (not direct or net is not None):
                pre.close()
                pre = None
            started = self._direct_start(direct, prebound=pre) if direct else None
            if direct:
                timings["direct_start_ms"] = _ms(t_direct)
                if started and self.direct is not None and self.direct.prebound_used:
                    timings["direct_prebound"] = True
            # the whole claim here, to its answer (claim_total_ms stops before the steps above: 3 Dec 2026, about 3 to
            # 4 ms of a claim with a direct endpoint were in no timer)
            timings["claim_answer_ms"] = _ms(t0)
            return {"state": self.state, "timings": timings,
                    "elastic": base.public_range((self.handle.meta or {}).get("elastic") if self.handle else None),
                    "net_rate_mbit": self.net_rate_mbit,
                    **({"net": moved} if moved is not None else {}),
                    **({"direct": started} if started else {})}

    def _direct_start(self, direct: dict[str, Any], prebound: Any = None) -> Optional[dict[str, Any]]:
        """The direct command endpoint for this claim's owner (docs/direct.md), on `address`:`port` (the sandbox's own
        address) with the agent's `token`, inside the sandbox's namespace only. The egress proxy then refuses the
        guest's own connections to it. Returns {"port", "ops"}; None when it could not start (logged as
        `direct.failed`, by the error's type only): the sandbox then goes without it.

        `prebound`: the socket this VM's warm start bound (direct.Prebound, S3 M1): the endpoint listens on it when it
        was bound for this address and port, else it is closed and the socket made here. Closed on any failure.

        `ops`: the token's operations besides exec, `pause` and `resume` as the agent passed them on (known names only;
        docs/direct-pause-resume.md, section 6). The endpoint keeps them, and the answer confirms them: the agent hands
        on only what this process confirmed, so an owner process from before them gives an exec-only token."""
        from sandredu.shim.direct import DirectEndpoint

        asked = tuple(direct.get("ops")) if isinstance(direct.get("ops"), list) else ()
        ops: tuple[str, ...] = ("exec",)
        try:
            port, token, address = int(direct["port"]), str(direct["token"]), str(direct["address"])
            ep = DirectEndpoint(self, self.netns, port, token,
                                max_output_bytes=int(direct.get("max_output_bytes") or 1024 * 1024),
                                default_timeout_ms=int(direct.get("default_timeout_ms") or 30000),
                                max_timeout_ms=int(direct.get("max_timeout_ms") or 3600000),
                                current=lambda: self.direct is ep and not self._direct_revoked, ops=asked)
            ops = ep.ops                       # exec, and those of pause and resume asked (known names only)
            self.direct = ep
            ep.start(address, prebound=prebound)
            if self.egress is not None:
                self.egress.refuse_pair(address, port)
        except Exception as e:  # noqa: BLE001 - the claim stands; the API path still serves every command
            if prebound is not None:
                prebound.close()
            self._direct_stop()
            self.log.append("engine", "direct.failed", {"error": type(e).__name__})
            return None
        if len(ops) > 1:
            self._direct_counted = True
        self.log.append("engine", "direct.started", {"port": port, **({"ops": list(ops)} if len(ops) > 1 else {})})
        return {"port": port, "ops": list(ops)}

    def _direct_stop(self) -> bool:
        """The endpoint and every connection to it ended, and the egress proxy's refusal of it dropped. True when
        there was one."""
        d, self.direct = self.direct, None
        if d is None:
            return False
        try:
            d.stop()
        except Exception:  # noqa: BLE001 - stopping it is best effort; the process may end next
            pass
        if self.egress is not None:
            self.egress.unrefuse_port(d.port)
        return True

    def direct_stop(self, reason: str = "api") -> dict[str, Any]:
        """The agent's op (docs/direct.md, "Switching it off"): the endpoint stopped and its connections ended now; a
        sandbox keeps none until a new claim. Logged as `direct.stopped`. Under the claim's lock, so it never meets a
        claim's start halfway (review of f388f72, new item 6)."""
        with self._lock:
            stopped = self._direct_stop()
            self._prebound_drop()           # and a socket bound ahead: no claim's endpoint takes it after this
        if stopped:
            self.log.append("engine", "direct.stopped", {"reason": reason})
        return {"stopped": stopped}

    # -- direct pause and resume (docs/direct-pause-resume.md; 4 Dec 2026) --------------------
    DIRECT_LOCK_WAIT_S = 2.0       # a direct pause or resume waits this long for self._lock, then 409 sandbox_busy
    BUCKET_RATE = 5.0              # the owner's own bucket (section 8): calls a second, whatever a lease says
    BUCKET_BURST = 10              # and at most this many at once
    REFUSED_NOTE_S = 60.0          # direct.refused: at most one record a minute per code, with the count

    def _paused_via(self) -> Optional[str]:
        """The kind of pause (section 4): direct, idle or hard; None when the VM is not paused."""
        if self.state != "paused":
            return None
        return "direct" if self._direct_paused else "idle" if self._auto_paused else "hard"

    def _notes(self, notes: list[tuple[str, dict[str, Any]]]) -> None:
        """Records gathered under _lease_lock, written after it (best effort: they say what happened to leases and
        refusals; nothing waits for them, and a failure to write one changes nothing)."""
        for kind, data in notes:
            try:
                self.log.append("api", kind, data)
            except Exception:  # noqa: BLE001
                pass

    def _refusal_note(self, code: str, notes: list[tuple[str, dict[str, Any]]]) -> None:
        """Under _lease_lock: a refusal of a request with a good token counted, and at most one `direct.refused` record
        a minute per code, with the refusals since the last one (section 9). A 401 never comes here."""
        now = self._direct_mono()
        at, count = self._refused.get(code, (None, 0))
        count += 1
        if at is None or now - at >= self.REFUSED_NOTE_S:
            notes.append(("direct.refused", {"code": code, "count": int(count)}))
            self._refused[code] = [now, 0]
        else:
            self._refused[code] = [at, count]

    def _lease_valid(self, op: str, endpoint: Any, now: float, notes: list[tuple[str, dict[str, Any]]]) -> bool:
        """Under _lease_lock: whether a valid lease allows `op` for `endpoint`'s token now (7.4): the newest item applied
        is a lease (of the newest epoch: an item of a larger epoch replaces whatever an older one left, _lease_apply),
        not lapsed; the token not revoked (a lease item may come after a revoke); `op` in the lease's operations and in
        the token's (rule I8: a lease never widens the token). A lapse found here ends the lease (`direct.lease_off`,
        reason lapsed)."""
        lease = self._lease
        if lease is None:
            return False
        if now >= lease["until"]:
            self._lease = None
            if self._lease_on:
                self._lease_on = False
                notes.append(("direct.lease_off", {"reason": "lapsed", "epoch": lease["epoch"], "seq": lease["seq"]}))
            return False
        return not self._direct_revoked and op in lease["ops"] and endpoint is not None and op in endpoint.ops

    def _bucket_take(self, now: float) -> bool:
        """Under _lease_lock: one call from the owner's own bucket (BUCKET_RATE a second, at most BUCKET_BURST at once),
        always on, whatever a lease grants (section 8)."""
        if self._bucket_at is not None:
            self._bucket = min(float(self.BUCKET_BURST),
                               self._bucket + max(0.0, now - self._bucket_at) * self.BUCKET_RATE)
        self._bucket_at = now
        if self._bucket < 1.0:
            return False
        self._bucket -= 1.0
        return True

    def direct_change(self, op: str, client: str, endpoint: Any) -> dict[str, Any]:
        """POST /pause or POST /resume through the direct endpoint (section 5, step 6). Under self._lock, waited for at
        most DIRECT_LOCK_WAIT_S (else 409 sandbox_busy, nothing recorded); under _lease_lock, taken after it (rule I12),
        the token's checks, the lease, its grant and the owner's bucket (_direct_admit), so a withdrawal or a revoke
        applied before this check always wins (rule I2); then the call's record written ahead with the next n (rule
        I6: no record, no n, no change), and the state machine of section 4 (_direct_change_locked). Answers {"state",
        "already", "direct_n", "timings"}; any other answer raises DirectRefused."""
        if op not in ("pause", "resume"):
            raise ValueError(op)
        if self.direct is endpoint and not self._direct_revoked and op not in getattr(endpoint, "ops", ()):
            # the token's operations never change after its claim: refused at once, never after waiting up to
            # DIRECT_LOCK_WAIT_S for the sandbox's lock (release review of 5 Dec 2026, should-fix 3). An endpoint
            # replaced or revoked meanwhile gets its 401 from the check under the lock, as the note orders them
            notes: list[tuple[str, dict[str, Any]]] = []
            with self._lease_lock:
                self._refusal_note("op_not_allowed", notes)
            self._notes(notes)
            raise DirectRefused(403, "op_not_allowed", f"this sandbox's token does not carry {op}; use the API")
        t_in = time.perf_counter()
        if not self._lock.acquire(timeout=self.DIRECT_LOCK_WAIT_S):
            raise DirectRefused(409, "sandbox_busy", "the sandbox is busy; use the API")
        try:
            t_locked = time.perf_counter()
            self._direct_admit(op, endpoint)
            return self._direct_change_locked(op, client, t_in, t_locked)
        finally:
            self._lock.release()

    def _direct_admit(self, op: str, endpoint: Any) -> None:
        """Under self._lock: section 5, step 6.2, under _lease_lock. Returns when the call may be recorded and made;
        raises DirectRefused otherwise."""
        notes: list[tuple[str, dict[str, Any]]] = []
        refused: Optional[DirectRefused] = None
        with self._lease_lock:
            now = self._direct_mono()
            if self.direct is not endpoint or self._direct_revoked:
                raise DirectRefused(401, "unauthorized", "this sandbox's token is required (Authorization: Bearer)",
                                    close=True)
            if not self._lease_valid(op, endpoint, now, notes):
                w = self._lease_withdrawn
                if self._lease is None and w is not None and w.get("retry_until") is not None \
                        and now < w["retry_until"]:
                    refused = DirectRefused(429, "rate_limited", "too many calls now; use the API",
                                            retry_after=max(1, math.ceil(w["retry_until"] - now)))
                else:
                    refused = DirectRefused(403, "no_lease", "no lease allows this call now; use the API")
            elif not self._direct_counts.taken < self._lease["calls_from_n"] + self._lease["calls"]:
                refused = DirectRefused(429, "rate_limited", "this sandbox's calls for now are used; use the API",
                                        retry_after=2)
            elif not self._bucket_take(now):
                refused = DirectRefused(429, "rate_limited", "too many calls at once; use the API", retry_after=1)
            if refused is not None:
                self._refusal_note(refused.code, notes)
        self._notes(notes)
        if refused is not None:
            raise refused

    def _direct_plan(self, op: str) -> tuple[Optional[str], Optional[str]]:
        """Under self._lock: what a direct call does now (section 4). (outcome, None) when nothing changes, the outcome
        written in the call's own record; (None, change) when it changes the VM ("pause", "resume") or only its pause's
        kind ("idle_to_direct": the vCPUs stay stopped, and the next command no longer wakes it, rule I4)."""
        if self._saving or self.state == "saved":
            return "saved", None
        if self._suspending or self.state == "suspended":
            return "suspended", None
        if self.state not in ("running", "paused") or self.handle is None:
            return "not_running", None
        if op == "pause":
            if self.state == "paused":
                return (None, "idle_to_direct") if self._auto_paused else ("already", None)
            if self._idle_holds:
                return "busy", None
            return None, "pause"
        if self.state == "running":
            return "already", None
        if self._direct_paused:
            return None, "resume"
        return "not_direct", None            # rule I3: a direct resume undoes only a direct pause

    _OUTCOME_ANSWERS = {
        "not_direct": (409, "pause_not_direct", "the sandbox was paused another way; resume it through the API"),
        "suspended": (409, "sandbox_suspended", "the sandbox is suspended; the API wakes it"),
        "busy": (409, "sandbox_busy", "a volume change or a resize is under way; use the API"),
        "saved": (503, "sandbox_saved", "the sandbox is saved for its host's maintenance; use the API"),
        "not_running": (409, "sandbox_not_running", "the sandbox is not running"),
    }

    def _direct_change_locked(self, op: str, client: str, t_in: float, t_locked: float) -> dict[str, Any]:
        """Under self._lock, admitted: the call's record ahead of anything it changes, then the change and its outcome's
        record naming n (a `vm.*` record), or the outcome in the call's own record when nothing changes."""
        was = self._paused_via() or ("saved" if self._saving else "suspended" if self._suspending else self.state)
        outcome, change = self._direct_plan(op)
        data = {"client": client, "request_id": f"direct-{uuid.uuid4().hex[:16]}", "was": was,
                **({"outcome": outcome} if outcome is not None else {})}
        t_log = time.perf_counter()
        try:
            rec = self._direct_counts.ahead(self.log, f"direct.{op}", data, done=outcome is not None)
        except Exception:  # noqa: BLE001 - no record, no n and no change (rule I6)
            raise DirectRefused(500, "internal", "the call could not be recorded; nothing changed")
        timings = {"lock_ms": _between(t_in, t_locked), "log_ms": _between(t_log, time.perf_counter())}
        n = rec["data"]["n"]
        if outcome is not None:
            if outcome != "already":
                raise DirectRefused(*self._OUTCOME_ANSWERS[outcome])
            return {"state": self.state, "already": True, "direct_n": n, "timings": timings}
        try:
            return self._direct_apply(op, change, n, timings)
        except DirectRefused:
            raise
        except BaseException:
            # its outcome not written (the counters show taken above written, nothing in flight: the front service
            # records an unknown outcome and alerts)
            self._direct_counts.unfinished()
            raise DirectRefused(500, "internal", "the call did not complete")

    def _direct_apply(self, op: str, change: Optional[str], n: int, timings: dict[str, Any]) -> dict[str, Any]:
        """Under self._lock: the change the call's record announced, then its outcome's record naming n."""
        t0 = time.perf_counter()
        if change == "idle_to_direct":
            self._auto_paused = False
            self._direct_paused = True
            out_kind, out_data = "vm.paused", {"reason": "direct", "was": "idle"}
            answer = {"state": "paused", "already": True}
        else:
            try:
                (self.engine.pause if op == "pause" else self.engine.resume)(self.handle)
            except Exception as e:  # noqa: BLE001 - the state is unchanged, and the answer says only that it failed
                try:
                    self._direct_counts.outcome(self.log, f"vm.{op}_failed",
                                                {"reason": "direct", "error": type(e).__name__}, n)
                except Exception:  # noqa: BLE001
                    self._direct_counts.unfinished()
                raise DirectRefused(500, "internal", f"the {op} failed; the sandbox is as it was")
            if op == "pause":
                self.state = "paused"
                self._auto_paused = False
                self._direct_paused = True
                out_kind, out_data = "vm.paused", {"reason": "direct"}
                answer = {"state": "paused", "already": False}
            else:
                self.state = "running"          # the setter ends the direct pause's kind with the pause
                self._auto_paused = False
                self._last_busy = time.monotonic()
                out_kind, out_data = "vm.resumed", {"reason": "direct"}
                answer = {"state": "running", "already": False}
        timings["vmm_ms"] = _between(t0, time.perf_counter())
        t_log = time.perf_counter()
        try:
            self._direct_counts.outcome(self.log, out_kind, {**out_data, "timings": dict(timings)}, n)
        except Exception:  # noqa: BLE001 - done, but not recorded: 500, and the counters say so
            self._direct_counts.unfinished()
            raise DirectRefused(500, "internal", "the call's outcome could not be recorded")
        timings["log_ms"] = round(timings["log_ms"] + (time.perf_counter() - t_log) * 1000, 3)
        if op == "resume":
            # as Shim.resume: what follows a resume, then the guest's clock, which moved on while it was paused
            t_clock = time.perf_counter()
            try:
                self._after_resume()
                g = self._acquire()
                try:
                    g.request("set_time", unix_ns=time.time_ns())
                finally:
                    self._release(g)
            except Exception:  # noqa: BLE001 - it runs; its clock catches up when the guest syncs it
                pass
            timings["clock_ms"] = _between(t_clock, time.perf_counter())
        return {**answer, "direct_n": n, "timings": timings}

    # -- the lease channel at the owner (section 7) ---------------------------------------------------------------------
    def direct_lease(self, epoch: Any, sent_at_ms: Any, items: Any) -> dict[str, Any]:
        """The front service's lease items for this sandbox, as its host's agent hands them on (7.1, step 4): the
        message's epoch and send time and this sandbox's items in the order sent, applied in that order under
        _lease_lock (never waiting for self._lock). Each item: its shape (directlease.item_error, else `invalid`), the
        clock window by this process's own clock (else `stale`), then the order rule: an item of a smaller epoch, or of
        the same epoch with a seq not larger than the last applied, is `stale` and changes nothing; one of a larger
        epoch first drops any lease held. A lease is valid from its receipt for min(valid_ms, MAX_VALID_MS) less the
        message's age (7.4); its grant is calls_from_n and calls (at most MAX_CALLS). A withdrawal ends the lease; for
        the reason rate, calls answer 429 with Retry-After until its retry_after_ms passed. Answers each item's result
        with the facts the front service keeps (7.8)."""
        from sandredu.common import directlease

        now, wall_ms = self._direct_mono(), self._direct_wall() * 1000.0
        whole = directlease.message_error({"epoch": epoch, "sent_at_ms": sent_at_ms, "items": items})
        timely = whole is None and directlease.clock_ok(sent_at_ms, wall_ms)
        age_s = max(0.0, wall_ms - sent_at_ms) / 1000.0 if whole is None else 0.0
        notes: list[tuple[str, dict[str, Any]]] = []
        out = []
        with self._lease_lock:
            for item in items if isinstance(items, list) else []:
                if whole is not None or directlease.item_error(item) is not None \
                        or item["sandbox_id"] != self.sandbox_id:
                    result = "invalid"
                elif not timely:
                    result = "stale"
                else:
                    result = self._lease_apply(item, epoch, now, age_s, notes)
                out.append({"sandbox_id": item.get("sandbox_id") if isinstance(item, dict) else None,
                            "seq": item.get("seq") if isinstance(item, dict) else None,
                            "result": result, **self._direct_facts()})
        self._notes(notes)
        return {"items": out}

    def _lease_apply(self, item: dict[str, Any], epoch: int, now: float, age_s: float,
                     notes: list[tuple[str, dict[str, Any]]]) -> str:
        """Under _lease_lock: one well formed, timely item, by the order rule (7.3)."""
        from sandredu.common import directlease

        seq = item["seq"]
        if epoch < self._lease_epoch or (epoch == self._lease_epoch and seq <= self._lease_seq):
            return "stale"
        if epoch > self._lease_epoch:
            # a newer leader: nothing of an older one's stands. Its item, applied below, replaces the lease or the
            # withdrawal the older one left; the drop of a lease that held is recorded
            if self._lease_on:
                self._lease_on = False
                notes.append(("direct.lease_off", {"reason": "epoch", "epoch": self._lease_epoch,
                                                   "seq": self._lease_seq}))
            self._lease_epoch = epoch
        self._lease_seq = seq
        if item["kind"] == "withdraw":
            if self._lease_on:
                self._lease_on = False
                notes.append(("direct.lease_off", {"reason": item["reason"], "epoch": epoch, "seq": seq}))
            self._lease = None
            self._lease_withdrawn = {"reason": item["reason"],
                                     "retry_until": (now + item["retry_after_ms"] / 1000.0
                                                     if item["reason"] == "rate" else None)}
            return "applied"
        valid_ms = min(item["valid_ms"], directlease.MAX_VALID_MS)
        until = now + valid_ms / 1000.0 - age_s
        held = self._lease
        if self._lease_on and (held is None or now >= held["until"]):
            # it lapsed with no call to find it: this item finds it, so the records never show one lease throughout
            self._lease_on = False
            notes.append(("direct.lease_off", {"reason": "lapsed", "epoch": held["epoch"] if held else epoch,
                                               "seq": held["seq"] if held else seq}))
        self._lease = {"epoch": epoch, "seq": seq, "ops": frozenset(item["ops"]), "until": until,
                       "calls_from_n": item["calls_from_n"], "calls": min(item["calls"], directlease.MAX_CALLS)}
        self._lease_withdrawn = None
        if not self._lease_on and until > now and not self._direct_revoked:
            self._lease_on = True
            notes.append(("direct.lease_on", {"epoch": epoch, "seq": seq, "ops": sorted(item["ops"]),
                                              "valid_ms": valid_ms, "calls_from_n": item["calls_from_n"],
                                              "calls": self._lease["calls"]}))
        return "applied"

    def _direct_facts(self) -> dict[str, Any]:
        """Under _lease_lock: what a lease answer, the status and an events read say about direct calls (7.8): the
        owner's epoch, its state and kind of pause, the counters, whether an endpoint runs and whether its token was
        revoked. Never the token."""
        return {"epoch": self._lease_epoch, "state": self.state, "paused_via": self._paused_via(),
                **self._direct_counts.snapshot(), "endpoint": self.direct is not None, "revoked": self._direct_revoked}

    def direct_revoke(self, reason: str = "api") -> dict[str, Any]:
        """The front service's revoke of this sandbox's token (7.6; closes finding 4 of the 2 Dec 2026 review), for
        every operation, exec included. Answered at once, never waiting for self._lock (a long call may hold it): the
        flag is set under _lease_lock, which every check takes, so every request checked after it is refused (401 and
        close) and one checked before it completes and is recorded; the lease dropped; `direct.revoked` written; then
        a thread stops the endpoint as direct_stop does once self._lock is free (every connection ends). The flag
        never clears. Idempotent; a sandbox with no endpoint answers stopped false."""
        reason = str(reason or "api")[:64]
        with self._lease_lock:
            first = not self._direct_revoked
            self._direct_revoked = True
            self._lease, self._lease_on = None, False
            ep = self.direct
        if first:
            self._notes([("direct.revoked", {"reason": reason})])
        if ep is not None:
            threading.Thread(target=self._stop_revoked, args=(ep,), daemon=True, name="direct-revoked").start()
        return {"revoked": True, "stopped": ep is not None}

    def _stop_revoked(self, ep: Any) -> None:
        """A revoked token's endpoint stopped once self._lock is free (direct_revoke)."""
        with self._lock:
            if self.direct is not ep:
                return
            self._direct_stop()
        try:
            self.log.append("engine", "direct.stopped", {"reason": "revoked"})
        except Exception:  # noqa: BLE001
            pass

    def direct_gap_close(self, from_n: Any, to_n: Any, reason: Any, by: Any = None) -> dict[str, Any]:
        """An operator's close of a gap in the direct calls' records that no read can fill (a damaged log; section 9):
        `direct.gap_closed {from_n, to_n, reason, by}`, after which the front service's reader moves on. Only numbers
        already taken; the counters do not change (the record says which outcomes are unknown for good)."""
        taken = self._direct_counts.snapshot()["direct_n_taken"]
        ok = all(isinstance(v, int) and not isinstance(v, bool) for v in (from_n, to_n))
        if not (ok and 1 <= from_n <= to_n <= taken):
            raise InvalidState(f"a gap closes numbers already taken: 1 to {taken}")
        if not (isinstance(reason, str) and 0 < len(reason.strip()) <= 500):
            raise InvalidState("a gap's close needs its reason")
        rec = self.log.append("api", "direct.gap_closed", {"from_n": from_n, "to_n": to_n, "reason": reason.strip(),
                                                           "by": str(by)[:255] if by is not None else None})
        return {"seq": rec["seq"], "from_n": from_n, "to_n": to_n}

    def direct_events(self, since_seq: int = 0, limit: int = 1000, kinds: Optional[list[str]] = None
                      ) -> dict[str, Any]:
        """An events read with the direct calls' counters (section 9: the front service reconciles from them, with or
        without a lease). The counters are read before the records, so every n at or below direct_n_taken has its
        record in the log the read sees. `kinds`: only records of these kinds ("x.*" a prefix), looking at most
        eventlog.KINDS_SCAN_MAX records; `scanned_to` says where to go on from."""
        with self._lease_lock:
            facts = self._direct_facts()
        if not kinds:
            return {"events": self.events(since_seq, limit), "direct": facts}
        found, scanned_to = eventlog.read_kinds(lambda s, n: self.log.read(since_seq=s, limit=n), since_seq,
                                                limit, kinds)
        return {"events": found, "scanned_to": scanned_to, "direct": facts}

    # -- egress rules of a running or paused sandbox (the API's action egress_rules) --------------------------------
    # An egress.rules record carries each list itself up to this size (its canonical JSON); its ids, count and sha256
    # always
    RULES_LOGGED_BYTES = 64 * 1024
    EGRESS_RULES_STATES = ("running", "paused")

    def _egress_decisions(self):
        """The lock every egress decision is taken under (EgressProxy.decide_lock); none without a proxy."""
        return self.egress.decide_lock if self.egress is not None else contextlib.nullcontext()

    def set_egress_rules(self, rules: Any, request_id: Optional[str] = None,
                         by: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Replace the sandbox's egress rules (source `net`, kind `egress.connect`; sandredu/shim/rules.py) while it
        runs or is paused, without waking, pausing or resuming it; its other rules stay as they are and where they are
        (rules.with_egress_rules). An empty list removes them all.

        Atomic in its egress proxy: under the proxy's decide lock, which every connection's egress.connect record and
        its decision are taken under too, the event log gets an `api egress.rules` record (the new egress rules' ids,
        count and sha256, and the list itself up to RULES_LOGGED_BYTES; the same of those it replaces under
        `previous`; the request id and who asked), the rule list is swapped, and every open connection is decided
        again: those the new rules refuse are closed (EgressProxy.recheck). A connection whose egress.connect comes
        after the egress.rules record was decided on the new rules, one before it on the old. Commands, files and guest
        events read the rules once per decision, the old list or the new, never a mix.

        Refused before anything changes: the list does not load or holds a rule that is not an egress rule
        (ValueError, TypeError; the API checks first and answers 400); NoEgressProxy when no egress proxy runs for
        the sandbox; InvalidState outside EGRESS_RULES_STATES (warm, suspended, destroyed). Returns the whole rule
        list now (for the sandbox's row), the new egress rules' ids, count and sha256, the record's seq, and the open
        connections it decided again (`connections`: open, closed)."""
        egress = rules_mod.check_egress_rules(rules)
        if self.egress is None:
            raise NoEgressProxy("this sandbox's connections pass no egress proxy (it has no network, or its host runs "
                                "without one), so egress rules would never apply; its rules are unchanged")
        with self.egress.decide_lock, self._cut_by_destroy("egress_rules"):
            if self.state not in self.EGRESS_RULES_STATES:
                raise InvalidState(f"egress_rules in state {self.state}: only a running or paused sandbox's egress "
                                   "rules can be changed")
            before = [r for r in self.rules.spec if rules_mod.is_egress_rule(r)]
            whole = rules_mod.with_egress_rules(self.rules.spec, egress)
            new = RuleSet(whole)
            described = rules_mod.describe(egress, self.RULES_LOGGED_BYTES)
            rec = self.log.append("api", "egress.rules", {
                **described, "previous": rules_mod.describe(before, self.RULES_LOGGED_BYTES),
                "request_id": request_id, "by": by if isinstance(by, dict) else None})
            self.rules = new
            conns = self.egress.recheck(rec["seq"])
        return {"rules": whole, "egress_rules": described["rules"], "count": described["count"],
                "sha256": described["sha256"], "seq": rec["seq"], "connections": conns}

    def set_egress_own(self, cidrs: list[str]) -> dict[str, Any]:
        """The subnets of the sandbox's own ports, which the platform's deny list ([agent] egress_deny_cidrs) spares,
        set by the agent right after it moved the warm VM's namespace onto a network of its owner's, before the claim
        (docs/warm-networks.md, section 5): in the running egress proxy under its decision lock
        (EgressProxy.set_own_cidrs), so that no connection meanwhile goes by the sandbox network's exception, whatever
        happens to the claim (security review of 5704c9e, Low 2). Only while the VM is warm: a claimed sandbox's
        network does not move. An `egress.own` record names the subnets and what the proxy did with its open
        connections, which the answer returns too."""
        with self._lock:
            if self.state != "warm":
                raise InvalidState(f"set_egress_own in state {self.state}: only a warm VM's network is moved")
            self.egress_own = [str(c) for c in cidrs if c]
            done = self.egress.set_own_cidrs(self.egress_own) if self.egress is not None else None
            self.log.append("engine", "egress.own", {"cidrs": self.egress_own,
                                                     **({"connections": done} if done is not None else {})})
            return {"cidrs": self.egress_own, "connections": done}

    def _own_at_claim(self, net: dict[str, Any]) -> Optional[dict[str, int]]:
        """The platform's deny list ([agent] egress_deny_cidrs) never covers the subnet of the sandbox's own port: after
        a move onto a network of its owner's, that exception follows the port (`cidr`), in the running egress proxy
        under its decision lock (EgressProxy.set_own_cidrs), before the VM is resumed and handed over (security review
        of 5e125f5..5c7f3c8, finding 1). The agent sets it right after the move already (set_egress_own); the claim
        sets it again, so the claim's record says what the proxy holds when the owner gets the VM. Returns what the
        proxy did with its open connections, or None."""
        cidr = net.get("cidr")
        if not cidr:
            return None
        self.egress_own = [str(cidr)]
        return self.egress.set_own_cidrs(self.egress_own) if self.egress is not None else None

    def _net_at_claim(self, g: GuestClient, net: dict[str, Any],
                      own: Optional[dict[str, int]] = None) -> dict[str, Any]:
        """The guest's side of a move onto another network before the claim: its address, route and resolver are the
        same on every network (behind the namespace's NAT), so only a different MTU is written, as at the warm fill
        (not fatal: the MSS clamp in the namespace covers TCP). Then the `vm.net_config` record, with the subnet the
        deny list now spares (_own_at_claim)."""
        cidr = net.get("cidr")
        mtu = net.get("mtu")
        error = None
        if mtu:
            try:
                g.write_file(f"/sys/class/net/{GUEST_IF}/mtu", str(int(mtu)).encode(), mkdirs=False)
                self.guest_mtu = int(mtu)
            except GuestError as e:
                error = str(e)
        rec = {"interface": GUEST_IF, "network_id": net.get("network_id"), "at": "claim",
               **({"cidr": str(cidr)} if cidr else {}), **({"egress_own": own} if own is not None else {}),
               **({"mtu": int(mtu), "ok": error is None, "error": error} if mtu else {})}
        self.log.append("engine", "vm.net_config", rec)
        return rec

    def exec(self, argv: list[str], env: Optional[dict[str, str]] = None, cwd: Optional[str] = None,
             stdin: Optional[bytes] = None, timeout_ms: Optional[int] = None,
             request_id: Optional[str] = None, via: Optional[dict[str, Any]] = None,
             endpoint: Any = None) -> dict[str, Any]:
        """`via`: added to the event log's exec.request (the direct endpoint's {"via": "direct", "client"}).
        `endpoint`: the direct endpoint the command came through, which wakes an idle-paused VM only under a lease
        (_wake, rule I11)."""
        with self._vm_call("exec"), self._cut_by_destroy("exec"):
            return self._exec(argv, env=env, cwd=cwd, stdin=stdin, timeout_ms=timeout_ms, request_id=request_id,
                              via=via, endpoint=endpoint)

    def write_file(self, path: str, data: bytes, mode: Optional[int] = None) -> dict[str, Any]:
        with self._vm_call("write_file"), self._cut_by_destroy("write_file"):
            return self._write_file(path, data, mode=mode)

    def write_file_part(self, path: str, data: bytes, offset: int) -> dict[str, Any]:
        """A part of a larger file written at `offset` into an existing file, in place (decision D27)."""
        with self._vm_call("write_file_part"), self._cut_by_destroy("write_file_part"):
            return self._write_file_part(path, data, int(offset))

    def read_file(self, path: str, max_bytes: Optional[int] = None) -> bytes:
        return self.read_file_part(path, max_bytes=max_bytes)["data"]

    def read_file_part(self, path: str, offset: int = 0, max_bytes: Optional[int] = None) -> dict[str, Any]:
        with self._vm_call("read_file"), self._cut_by_destroy("read_file"):
            return self._read_file(path, max_bytes=max_bytes, offset=offset)

    @contextlib.contextmanager
    def _vm_call(self, op: str) -> Iterator[None]:
        """A call that needs the VM (an exec, a file): Suspended when the sandbox is suspended or being suspended (the
        API then wakes it and asks again), else counted while it lasts, so that a suspend never begins under it
        (decision D14, item 4: a snapshot resets the guest's connections, and the VM ends after it)."""
        with self._calls_lock:
            if self._saving or self.state == "saved":
                raise Saved(f"{op}: the sandbox is being saved for its host's maintenance; try again in a few minutes")
            if self._suspending or self.state == "suspended":
                raise Suspended(f"{op}: the sandbox is suspended (its memory is on disk); resume it first")
            self._calls += 1
        try:
            yield
        finally:
            with self._calls_lock:
                self._calls -= 1

    def _grow_scratch(self, want: int, timings: dict[str, Any]) -> None:
        """The sandbox asked for more disk than the template's scratch disk: grow the device, then the guest grows
        its filesystem online (issue #3). A guest agent without grow_scratch (an older template) keeps the template's
        size, and the event log says so: the claim does not fail for it."""
        try:
            have = self.engine.disk_bytes(self.handle, "scratch")
        except OSError:
            return
        if want <= have:
            return
        t0 = time.perf_counter()
        try:
            self.engine.resize_disk(self.handle, "scratch", want)
            g = self._acquire()
            try:
                r = g.grow_scratch(want)
            finally:
                self._release(g)
            timings["grow_scratch_ms"] = _ms(t0)
            self.log.append("engine", "disk.grown", {"disk": "scratch", "from_bytes": have,
                                                     "to_bytes": r.get("new_bytes"), "ms": timings["grow_scratch_ms"]})
        except (NotImplementedError, GuestError, base.EngineError) as e:
            self.log.append("engine", "disk.not_grown", {"disk": "scratch", "want_bytes": want, "error": str(e)})

    @contextlib.contextmanager
    def _held_awake(self) -> Iterator[None]:
        """No idle pause while it lasts: a volume's mkfs, sync or unmount can wait on I/O at almost no CPU, and a VM
        paused under it left the guest command hanging until its timeout, with the guest's writes not on the volume
        (review of the volume commits). Counted under the lock the idle loop pauses under: a hold that began during
        a pause waits for it to end, and the wake that follows then resumes the VM (second review: counted under a
        lock of its own, it saw the VM still running and not yet marked paused, and its commands ran in a paused VM)."""
        with self._lock:
            self._idle_holds += 1
        self._last_busy = time.monotonic()
        try:
            yield
        finally:
            with self._lock:
                self._idle_holds -= 1
            self._last_busy = time.monotonic()

    @contextlib.contextmanager
    def _cut_by_destroy(self, op: str) -> Iterator[None]:
        """A destroy (a delete, or a rule's kill) closes the guest channels and the event log under a running call:
        say so (409) instead of passing on what the closed socket or log file raised (it surfaced as a 500 in CI:
        "I/O operation on closed file"). Denials and state errors pass through as they are."""
        try:
            yield
        except (Denied, InvalidState):
            raise
        except Exception as e:
            if self._destroy_reason is not None:
                raise InvalidState(f"sandbox destroyed during {op} ({self._destroy_reason})") from e
            raise

    def _exec(self, argv: list[str], env: Optional[dict[str, str]] = None, cwd: Optional[str] = None,
              stdin: Optional[bytes] = None, timeout_ms: Optional[int] = None,
              request_id: Optional[str] = None, via: Optional[dict[str, Any]] = None,
              endpoint: Any = None) -> dict[str, Any]:
        rec, d = self._exec_request(argv, cwd, stdin, request_id, extra=via, endpoint=endpoint)
        t0 = time.perf_counter()
        g = self._acquire()
        try:
            r = g.exec(argv, env=env, cwd=cwd, stdin=stdin, timeout_ms=timeout_ms)
        finally:
            self._release(g)
        r["host_round_trip_ms"] = _ms(t0)
        self.log.append("api", "exec.result", {
            "request_seq": rec["seq"], "exit_code": r.get("exit_code"), "signal": r.get("signal"),
            "guest_duration_us": r.get("duration_us"), "host_round_trip_ms": r["host_round_trip_ms"],
            "stdout_bytes": len(r.get("stdout", b"")), "stderr_bytes": len(r.get("stderr", b"")),
            "stdout_sha256": hashlib.sha256(r.get("stdout", b"")).hexdigest()})
        if d.action == "pause":
            self.pause(reason=f"rule {d.rule_id}")
        return r

    def _exec_request(self, argv: list[str], cwd: Optional[str], stdin: Optional[bytes], request_id: Optional[str],
                      extra: Optional[dict[str, Any]] = None, endpoint: Any = None) -> tuple[dict[str, Any], Any]:
        """What every exec does before it runs: wake an idle-paused VM (through the direct endpoint only under a lease),
        log `exec.request`, apply the rules."""
        self._wake("exec", endpoint=endpoint)
        self._last_busy = time.monotonic()      # an API call is activity (idle pause)
        if self.state != "running":
            raise InvalidState(f"exec in state {self.state}")
        data = {"argv": argv, "cmdline": shlex.join(argv), "cwd": cwd, "request_id": request_id,
                "stdin_bytes": len(stdin) if stdin else 0, **(extra or {})}
        rec = self.log.append("api", "exec.request", data)
        d = self.rules.evaluate("api", "exec.request", data)
        if d.logged:
            self.log.append("rule", "rule.match", {"rules": list(d.logged), "seq": rec["seq"]})
        if not d.allowed:
            self.log.append("rule", "rule.deny", {"rule": d.rule_id, "message": d.message, "seq": rec["seq"]})
            if d.action == "kill":
                self._end_itself(f"rule {d.rule_id}")
            raise Denied(d.rule_id, d.message)
        return rec, d

    # -- background commands (exec with wait false, P17) ----------------------------------------------------------
    BG_KEEP_BYTES = 1024 * 1024           # of each output stream per command; older output is dropped and counted
    BG_FINISHED_KEPT = 32                 # finished commands kept for exec_get, the oldest forgotten first
    BG_WAIT_MAX_MS = 20000                # longest exec_get long poll
    BG_PID_WAIT_S = 2.0                   # how long a kill waits for the wrapper's pid line

    def exec_start(self, argv: list[str], env: Optional[dict[str, str]] = None, cwd: Optional[str] = None,
                   stdin: Optional[bytes] = None, timeout_ms: Optional[int] = None,
                   request_id: Optional[str] = None, limit: int = 0) -> dict[str, Any]:
        """Start a command and answer at once: it runs on a guest connection of its own, its output is kept as it
        comes (exec_get), and `exec.result` is logged when it ends, as for an exec that waits. Without `timeout_ms` it
        runs until it ends, is killed, or the sandbox goes."""
        import uuid

        with self._vm_call("exec_start"), self._cut_by_destroy("exec_start"):
            with self._bg_cond:
                running = sum(1 for b in self._bg.values() if b.status == "running")
            if limit and running >= limit:
                raise Busy(f"{running} background commands are running ([agent] max_execs_per_sandbox = {limit})")
            xid = str(uuid.uuid4())
            rec, d = self._exec_request(argv, cwd, stdin, request_id, extra={"background": True, "exec_id": xid})
            b = _Background(xid, argv, rec["seq"])
            with self._bg_cond:
                self._bg[xid] = b
            threading.Thread(target=self._bg_run, args=(b, env, cwd, stdin, timeout_ms), daemon=True,
                             name=f"bg-{xid[:8]}").start()
            if d.action == "pause":
                self.pause(reason=f"rule {d.rule_id}")
            return b.summary()

    def _bg_run(self, b: _Background, env, cwd, stdin, timeout_ms) -> None:
        g = None
        r: dict[str, Any] = {}
        error = None
        try:
            g = self._new_guest()
            r = g.exec(BG_WRAPPER + list(b.argv), env=env, cwd=cwd, stdin=stdin, timeout_ms=timeout_ms,
                       on_output=lambda kind, data: self._bg_output(b, kind, data), wait_forever=True)
        except Exception as e:  # noqa: BLE001 - the connection ended (a destroy) or the guest failed: recorded
            error = f"{type(e).__name__}: {e}"
        finally:
            if g is not None:
                g.close()
        with self._bg_cond:
            if b.pid_pending:                           # a line that never ended: output after all
                self._bg_keep(b, "stderr", b.pid_pending)
                b.pid_pending = b""
            if b.saved:
                # the save that cut its connection said why (Shim.save); its exit was never seen
                self._bg_cond.notify_all()
                return
            b.status = "lost" if error else "exited"
            b.error = error
            b.exit_code, b.signal = r.get("exit_code"), r.get("signal")
            b.pid = b.pid or r.get("pid")
            b.ended_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            b.duration_ms = round((time.monotonic() - b.t0) * 1000, 1)
            self._bg_cond.notify_all()
            finished = [x for x in self._bg.values() if x.status != "running"]
            for old in finished[: max(0, len(finished) - self.BG_FINISHED_KEPT)]:
                self._bg.pop(old.id, None)
        if self.state != "destroyed":
            try:
                self.log.append("api", "exec.result", {
                    "request_seq": b.seq, "exec_id": b.id, "background": True, "exit_code": b.exit_code,
                    "signal": b.signal, "error": error, "guest_duration_us": r.get("duration_us"),
                    "duration_ms": b.duration_ms, "kill_sent": b.kill_sent,
                    "stdout_bytes": b.end("stdout"), "stderr_bytes": b.end("stderr"),
                    "stdout_sha256": b.sha["stdout"].hexdigest()})
            except Exception:  # noqa: BLE001 - the log closed under it (a destroy)
                pass

    def _bg_output(self, b: _Background, kind: str, data: bytes) -> None:
        with self._bg_cond:
            if kind == "stderr" and b.pid is None:
                # the wrapper's first line: "sandredu-exec-pid <pid>"; what follows it is the command's own output
                b.pid_pending += data
                if b"\n" not in b.pid_pending:
                    if len(b.pid_pending) < 64:
                        return
                    data, b.pid_pending = b.pid_pending, b""
                else:
                    line, _, data = b.pid_pending.partition(b"\n")
                    b.pid_pending = b""
                    if line.startswith(BG_PID_MARK) and line[len(BG_PID_MARK):].isdigit():
                        b.pid = int(line[len(BG_PID_MARK):])
                    else:
                        data = line + b"\n" + data
            if data:
                self._bg_keep(b, kind, data)
            self._bg_cond.notify_all()

    def _bg_keep(self, b: _Background, kind: str, data: bytes) -> None:
        b.sha[kind].update(data)
        buf = b.buf[kind]
        buf += data
        over = len(buf) - self.BG_KEEP_BYTES
        if over > 0:
            del buf[:over]
            b.base[kind] += over

    def exec_get(self, xid: str, stdout_offset: int = 0, stderr_offset: int = 0, wait_ms: int = 0,
                 max_bytes: int = 1024 * 1024) -> dict[str, Any]:
        """The command's state and its output from these offsets on. With `wait_ms`, wait (at most BG_WAIT_MAX_MS)
        until there is output past them or the command ends: a client streams the output this way. Output dropped
        before an offset asked for is counted in `<stream>_lost`."""
        deadline = time.monotonic() + min(max(0, int(wait_ms or 0)), self.BG_WAIT_MAX_MS) / 1000
        with self._bg_cond:
            b = self._bg.get(xid)
            if b is None:
                raise UnknownExec(f"no background command {xid} in this sandbox")
            while (b.status == "running" and b.end("stdout") <= stdout_offset and b.end("stderr") <= stderr_offset
                   and time.monotonic() < deadline):
                self._bg_cond.wait(max(0.0, deadline - time.monotonic()))
            out = b.summary()
            for kind, offset in (("stdout", int(stdout_offset or 0)), ("stderr", int(stderr_offset or 0))):
                start = max(offset, b.base[kind])
                part = bytes(b.buf[kind][start - b.base[kind]: start - b.base[kind] + max_bytes])
                out[f"{kind}_b64"] = base64.b64encode(part).decode()
                out[f"{kind}_offset"] = start
                out[f"{kind}_lost"] = start - offset if offset < start else 0
                out[f"{kind}_more"] = b.end(kind) > start + len(part)
            return out

    def exec_list(self) -> list[dict[str, Any]]:
        with self._bg_cond:
            return [b.summary() for b in self._bg.values()]

    def exec_kill(self, xid: str, signal: str = "KILL") -> dict[str, Any]:
        """Send `signal` to the command's process group (the session the guest made for it), through a short exec
        of the shell's kill. A command that has ended answers as it is."""
        if signal not in BG_SIGNALS:
            raise ValueError(f"signal must be one of {', '.join(BG_SIGNALS)}")
        with self._bg_cond:
            b = self._bg.get(xid)
            if b is None:
                raise UnknownExec(f"no background command {xid} in this sandbox")
            deadline = time.monotonic() + self.BG_PID_WAIT_S
            while b.status == "running" and b.pid is None and time.monotonic() < deadline:
                self._bg_cond.wait(max(0.0, deadline - time.monotonic()))
            if b.status != "running":
                return b.summary()
            if b.pid is None:
                raise InvalidState(f"background command {xid} has not reported its process id yet; try again")
            pid = b.pid
            b.kill_sent = signal
        with self._cut_by_destroy("exec_kill"):
            self._wake("exec")
            self.log.append("api", "exec.kill", {"exec_id": xid, "pid": pid, "signal": signal})
            g = self._acquire()
            try:
                g.exec(["/bin/sh", "-c", 'kill -s "$0" -- "-$1"', signal, str(pid)], timeout_ms=10000)
            finally:
                self._release(g)
        with self._bg_cond:
            return b.summary()

    # -- secrets bound to hosts (docs/secrets.md) -------------------------------------------------------------
    SECRETS_CA_PATH = "/etc/sandredu/secrets-ca.pem"
    CA_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
    CA_BEGIN = b"# sandredu sandbox secrets CA: begin\n"
    CA_END = b"# sandredu sandbox secrets CA: end\n"
    ENV_FILE = "/run/sandredu-env"

    def set_secrets(self, secrets: list[dict[str, Any]], request_id: Optional[str] = None) -> dict[str, Any]:
        """The sandbox's secrets replaced (an empty list removes them): each kept in this process only, the guest given
        a placeholder in the env variable of its name, the sandbox's CA (made anew, for the bound hosts only) written
        into the guest's trust stores, and the egress proxy swapping placeholders for values on connections to the
        bound hosts. A placeholder stays the same for a name across changes. Logged with names and hosts only."""
        from sandredu.shim import secrets as sec

        clean = sec.validate(secrets)
        if self.egress is None:
            raise NoEgressProxy("this sandbox's connections pass no egress proxy: its secrets would never be used")
        with self._secrets_lock, self._vm_call("secrets"), self._cut_by_destroy("secrets"):
            self._wake("secrets")
            if self.state != "running":
                raise InvalidState(f"secrets in state {self.state}")
            env = dict(getattr(self, "_claim_env", {}) or {})
            clash = [s["name"] for s in clean if s["name"] in env]
            if clash:
                raise ValueError(f"the sandbox's env already sets {clash[0]}: a secret needs a name of its own")
            old = getattr(self, "_placeholders", {})
            placeholders = {s["name"]: old.get(s["name"]) or sec.new_placeholder() for s in clean}
            for s in clean:
                s["placeholder"] = placeholders[s["name"]]
            interceptor = sec.Interceptor(clean, self.workdir) if clean else None
            added: dict[str, str] = {s["name"]: s["placeholder"] for s in clean}
            bundles: list[str] = []
            if interceptor is not None:
                pem = interceptor.authority.pem
                self._guest_write(self.SECRETS_CA_PATH, pem, 0o644)
                for path in self.CA_BUNDLES:
                    if self._bundle_add(path, pem):
                        bundles.append(path)
                added["NODE_EXTRA_CA_CERTS"] = self.SECRETS_CA_PATH
                if bundles:
                    added["SSL_CERT_FILE"] = bundles[0]
                    added["REQUESTS_CA_BUNDLE"] = bundles[0]
            else:
                for path in self.CA_BUNDLES:
                    self._bundle_add(path, b"")
            lines = "".join(f"{k}={v}\n" for k, v in {**env, **added}.items())
            self._guest_write(self.ENV_FILE, lines.encode(), 0o600)
            self._placeholders = placeholders
            self.egress.set_interceptor(interceptor)
            # in this process's memory only, as the interceptor holds them: what a save writes for its restore
            # (decision D20, Shim.save)
            self._secrets = clean or None
            if interceptor is not None:
                self._start_ca_check()
            self.log.append("api", "secrets.set", {
                "secrets": [{"name": s["name"], "hosts": s["hosts"]} for s in clean], "ca_bundles": bundles,
                "request_id": request_id})
            return {"secrets": [{"name": s["name"], "hosts": s["hosts"]} for s in clean], "ca_bundles": bundles}

    # -- the secrets CA renewed before it expires (decision D20; secrets.CA_RENEW_LEFT_DAYS) ---------------------------
    CA_CHECK_S = 3600.0

    def _interceptor(self) -> Any:
        egress = self.egress
        return getattr(egress, "interceptor", None) if egress is not None else None

    def _renew_secrets_ca(self, now: Any = None) -> Optional[dict[str, Any]]:
        """The sandbox's secrets CA made again with the same key once it is due (secrets.CA_RENEW_LEFT_DAYS left): the
        new certificate written into the guest as set_secrets writes it (secrets-ca.pem and the system bundles it
        has), then named in the leaves' chains. A program that loaded the one before keeps trusting the leaves (same
        name and key) until that one's own end, so running programs are not interrupted. Only while the VM runs (the
        guest takes the files): a paused or suspended sandbox is renewed at the check after it runs again. Returns
        what the event log's `secrets.ca_renewed` says, or None when nothing was due or could be done now."""
        interceptor = self._interceptor()
        if interceptor is None or not interceptor.authority.renew_due(now):
            return None
        with self._secrets_lock, self._vm_call("secrets"), self._cut_by_destroy("secrets"):
            if self.state != "running" or self._interceptor() is not interceptor:
                return None                    # not running now, or set_secrets made a new CA meanwhile
            auth = interceptor.authority
            if not auth.renew_due(now):
                return None
            cert, pem = auth.renewed(now)
            self._guest_write(self.SECRETS_CA_PATH, pem, 0o644)
            bundles = [path for path in self.CA_BUNDLES if self._bundle_add(path, pem)]
            auth.use(cert)
            rec = {"not_after": cert.not_valid_after_utc.isoformat(), "ca_bundles": bundles}
            self.log.append("engine", "secrets.ca_renewed", rec)
            return rec

    def _renew_secrets_ca_logged(self) -> None:
        try:
            self._renew_secrets_ca()
        except Suspended:
            pass                               # renewed at a check after it wakes
        except Exception as e:  # noqa: BLE001 - tried again at the next check; the old certificate still holds
            try:
                self.log.append("engine", "secrets.ca_renew_failed", {"error": f"{type(e).__name__}"})
            except Exception:  # noqa: BLE001
                pass

    def _start_ca_check(self) -> None:
        """Once per owner process with secrets: a look every CA_CHECK_S whether the CA is due. Each look has a stop of
        its own, so one a save stopped in the middle of a check ends after it instead of going on beside the one a
        failed save starts (clearing a shared stop for that restart revived it; as the live log's look, P39)."""
        t = getattr(self, "_ca_thread", None)
        if t is not None and t.is_alive() and not self._ca_stop.is_set():
            return
        stop = threading.Event()

        def loop() -> None:
            # stopped by a destroy or a save; a set event would make every wait return at once
            while not stop.wait(self.CA_CHECK_S):
                if self.state in ("destroyed", "saved"):
                    return
                self._renew_secrets_ca_logged()

        self._ca_stop = stop
        self._ca_thread = threading.Thread(target=loop, daemon=True, name="secrets-ca")
        self._ca_thread.start()

    def _ca_check_soon(self) -> None:
        """After the VM runs again (a resume, a wake, a restore): a CA that fell due while it was stopped is renewed now,
        off the caller's path."""
        interceptor = self._interceptor()
        if interceptor is not None and interceptor.authority.renew_due():
            threading.Thread(target=self._renew_secrets_ca_logged, daemon=True, name="secrets-ca-now").start()

    # -- the live log of a sandbox with no end, in day parts (decision D21's default, P39) -----------------------------
    LIVE_LOG_CHECK_S = 3600.0

    def set_live_log(self, full_days: int, keep_days: int) -> dict[str, Any]:
        """This sandbox has no end (the conductor names such sandboxes to their hosts once an hour): its live log is
        closed into a part at each UTC day, a part whose day ended more than `full_days` ago is replaced by its
        summary, and summaries older than `keep_days` (0: never) are merged into the trimmed record; looked at every
        LIVE_LOG_CHECK_S (eventlog.EventLog.retain_parts). Repeated with the same days it changes nothing."""
        if isinstance(full_days, bool) or isinstance(keep_days, bool):
            raise ValueError("full_days and keep_days are whole days")
        full_days, keep_days = int(full_days), int(keep_days)
        if full_days < 1 or keep_days < 0:
            raise ValueError("full_days must be at least 1 and keep_days at least 0")
        with self._lock:
            if self.state in ("destroyed", "saved"):
                raise InvalidState(f"live log in state {self.state}")
            changed = self._live_log != {"full_days": full_days, "keep_days": keep_days}
            self._live_log_on({"full_days": full_days, "keep_days": keep_days})
        if changed:
            self.log.append("engine", "log.parts", {"full_days": full_days, "keep_days": keep_days})
        return {"live_log": dict(self._live_log or {})}

    def _live_log_on(self, cfg: dict[str, int]) -> None:
        """Parts on, and the look every LIVE_LOG_CHECK_S running: started again when it is not (review of a70adbf,
        finding 6: one that had ended was never started again). Each look has a stop of its own, so one a save stopped
        in the middle of a run ends after that run instead of going on beside the next (finding 8); nothing a run
        raises ends it."""
        self._live_log = {"full_days": int(cfg["full_days"]), "keep_days": int(cfg["keep_days"])}
        self.log.enable_parts()
        t = self._live_thread
        if t is not None and t.is_alive() and not self._live_stop.is_set():
            return
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(self.LIVE_LOG_CHECK_S):
                try:
                    self._retain_live_log()
                except Exception:  # noqa: BLE001 - the look goes on; the next run is LIVE_LOG_CHECK_S later
                    pass

        self._live_stop = stop
        self._live_thread = threading.Thread(target=loop, daemon=True, name="live-log")
        self._live_thread.start()

    def _retain_live_log(self, now: Optional[float] = None) -> Optional[dict[str, int]]:
        """One run of the look: the parts aged (EventLog.retain_parts, which appends `log.parts_aged` itself, naming
        what it is about to write before it replaces anything)."""
        cfg = self._live_log
        if not cfg or self.state in ("destroyed", "saved"):
            return None
        try:
            return self.log.retain_parts(cfg["full_days"] * 86400, cfg["keep_days"] * 86400, now=now)
        except Exception as e:  # noqa: BLE001 - tried again at the next run; the parts stay as they are
            try:
                self.log.append("engine", "log.parts_failed", {"error": type(e).__name__})
            except Exception:  # noqa: BLE001 - a full disk: the look goes on all the same
                pass
            return None

    def _guest_write(self, path: str, data: bytes, mode: int) -> None:
        """The owner process's own write into the guest (set_secrets): not an API file write, so no file.write record
        (it would hash the env file's contents) and no rule on file writes stops it."""
        g = self._acquire()
        try:
            g.write_file(path, data, mode=mode)
        finally:
            self._release(g)

    def _guest_read(self, path: str, limit: int) -> bytes:
        g = self._acquire()
        try:
            r = g.read_file_part(path, max_bytes=limit)
        finally:
            self._release(g)
        if r.get("more"):
            raise GuestError(f"{path} is larger than {limit} bytes")
        return r["data"]

    def _bundle_add(self, path: str, pem: bytes) -> bool:
        """`pem` between marker lines at the end of the guest's CA bundle `path` (an earlier block replaced; an empty
        pem removes it). False when the guest has no such bundle."""
        try:
            data = self._guest_read(path, 8 * 1024 * 1024)
        except GuestError:
            return False
        i = data.find(self.CA_BEGIN)
        if i >= 0:
            j = data.find(self.CA_END, i)
            data = data[:i] + (data[j + len(self.CA_END):] if j >= 0 else b"")
        if pem:
            if data and not data.endswith(b"\n"):
                data += b"\n"
            data += self.CA_BEGIN + pem + self.CA_END
        self._guest_write(path, data, 0o644)
        return True

    # -- SSH keys (docs/ssh.md) -------------------------------------------------------------------------------
    SSH_DIR = "/etc/sandredu/ssh"

    def set_ssh_keys(self, keys: list[Any], request_id: Optional[str] = None,
                     user_id: Optional[str] = None) -> dict[str, Any]:
        """The sandbox's authorized SSH keys replaced (an empty list revokes them all and stops its SSH server): written
        by the guest agent into /etc/sandredu/ssh, the template's sshd started with sandredu's own configuration and
        the host keys this owner process made for the sandbox. A key removed ends the SSH sessions open now, those
        through the engine for sure (their streams end here), those the guest's sshd serves as far as the guest does
        it. Answers the keys' fingerprints and the sandbox's host keys. Unsupported when the template has no sshd.

        Review of 792338a: the rules are asked before anything is written (finding 3); the host keys are made here,
        never read from the guest's output (finding 1); the new files are staged and moved into place only when the
        template has sshd (R6); the guest's own keys file counts for ending sessions, not only this process's memory
        (finding 2)."""
        from sandredu.shim import sshkeys

        parsed = sshkeys.parse(keys)
        with self._vm_call("ssh_keys"), self._cut_by_destroy("ssh_keys"):
            self._wake("ssh_keys")
            if self.state != "running":
                raise InvalidState(f"ssh_keys in state {self.state}")
            shown = [{"type": k["type"], "fingerprint": k["fingerprint"], "comment": k["comment"]} for k in parsed]
            d = None
            if parsed:
                data = {"via": "keys", "keys": [k["fingerprint"] for k in parsed], "user_id": user_id,
                        "request_id": request_id}
                rec = self.log.append("api", "ssh.open", data)
                d = self._ssh_decision(data)
                self._ssh_rule_outcome(d, rec)
            new = {k["fingerprint"] for k in parsed}
            end = bool(self._ssh_fps - new)
            if parsed:
                if not self._ssh_host_pairs:
                    self._ssh_host_pairs = sshkeys.new_host_keys()
                stage = f"{self.SSH_DIR}/new"
                self._guest_write(f"{stage}/sshd_config", sshkeys.SSHD_CONFIG.encode(), 0o644)
                self._guest_write(f"{stage}/authorized_keys", sshkeys.authorized_keys(parsed), 0o600)
            # the private host keys go to the script on its stdin, which writes them under umask 077: the guest
            # agent's file write makes a file before it sets its mode (check of 85a4663)
            hostkeys = b"".join(b"sandredu-hostkey " + h["file"].encode() + b"\n" + h["private"]
                                for h in self._ssh_host_pairs) if parsed else None
            out, code = self._ssh_script("set" if parsed else "clear", end, stdin=hostkeys)
            lines = out.strip().splitlines()
            last = lines[-1] if lines else ""
            ok = last in ("sandredu-ssh: ok", "sandredu-ssh: stopped") and code == 0
            # a removed key's engine streams end whatever the guest answered: a script that failed after it moved
            # the new keys file in (sshd could not start) left them open (check of 85a4663, T1)
            ended = end or not parsed or (ok and "sandredu-ssh: ended" in lines)
            closed = self._close_streams("ssh") if ended else 0
            if last == "sandredu-ssh: no-sshd":
                raise Unsupported("this sandbox's template has no SSH server (openssh-server)")
            if not ok:
                raise GuestError("the sandbox's SSH server could not be set up")
            self._ssh_fps = new
            host = [{"type": h["type"], "key": h["key"], "fingerprint": h["fingerprint"]} for h in self._ssh_host_pairs]
            self.log.append("api", "ssh.keys", {"keys": shown, "ended_sessions": ended, "streams_ended": closed,
                                                "request_id": request_id, "user_id": user_id,
                                                "host_keys": [h["fingerprint"] for h in host]})
            if d is not None and d.action == "pause":
                self.pause(reason=f"rule {d.rule_id}")
            return {"keys": [{**x, "key": k["key"]} for x, k in zip(shown, parsed)], "host_keys": host,
                    "server": "running" if parsed else "stopped", "ended_sessions": ended}

    def _ssh_script(self, mode: str, end: bool, g: Optional[GuestClient] = None,
                    stdin: Optional[bytes] = None) -> tuple[str, Optional[int]]:
        """sshkeys.SCRIPT run in the guest as root, with nothing of the sandbox's env: its output and exit code."""
        from sandredu.shim import sshkeys

        argv = ["/usr/bin/env", "-i", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "LANG=C.UTF-8", "/bin/sh", "-c", sshkeys.SCRIPT, "sandredu-ssh", mode, "1" if end else "0"]
        own = g is None
        g = self._acquire() if own else g
        try:
            r = g.exec(argv, stdin=stdin, timeout_ms=30000)
        finally:
            if own:
                self._release(g)
        return r.get("stdout", b"")[-65536:].decode(errors="replace"), r.get("exit_code")

    def _ssh_decision(self, data: dict[str, Any]):
        """What the rules say about SSH (keys set, or a connection through the engine): asked as ssh.open; when no rule
        decides that, as the exec.request of root's login shell, as a terminal is, so rules written before SSH that
        deny commands deny SSH too (it gives a root shell; review of 792338a, finding 3)."""
        d = self.rules.evaluate("api", "ssh.open", data)
        if d.rule_id is not None:
            return d
        shell = ["/bin/bash", "-l"]
        e = self.rules.evaluate("api", "exec.request", {**data, "argv": shell, "cmdline": shlex.join(shell),
                                                        "login_shell": True, "ssh": True})
        return dataclasses.replace(e, logged=d.logged + e.logged)

    def _ssh_rule_outcome(self, d: Any, rec: dict[str, Any]) -> None:
        """A rule's decision on setting SSH keys: recorded as any crossing's; a deny refuses before anything is
        written (kill destroys the sandbox too), a pause lets it through and pauses the sandbox after."""
        if d.logged:
            self.log.append("rule", "rule.match", {"rules": list(d.logged), "seq": rec["seq"]})
        if not d.allowed:
            self.log.append("rule", "rule.deny", {"rule": d.rule_id, "message": d.message, "seq": rec["seq"]})
            if d.action == "kill":
                self._end_itself(f"rule {d.rule_id}")
            raise Denied(d.rule_id, d.message)

    def _ssh_reset(self, g: GuestClient) -> None:
        """At the claim of a sandbox made from a user snapshot (a fork, a create from a snapshot): its memory and disks
        carry its parent's SSH (sshd running with the parent's keys and host keys) while its view says none. The
        guest stops that sshd, ends its sessions and removes the files (review of 792338a, finding 2). A guest with no
        shell had no SSH to reset (setting keys needs one)."""
        out, code = self._ssh_script("clear", True, g=g)
        if code == 127 and "sandredu-ssh:" not in out:
            return
        if code != 0 or "sandredu-ssh: stopped" not in out.strip().splitlines()[-1:]:
            raise GuestError("the SSH of the snapshot's sandbox could not be reset")
        self.log.append("api", "ssh.reset", {"reason": "user snapshot"})

    # -- streams: terminals (docs/terminal.md) ------------------------------------------------------------------
    STREAM_KINDS = ("terminal", "ssh")
    SSH_PORT = 22
    STREAM_OPEN_S = 15.0                  # the guest's answer to the open
    TERMINAL_IDLE_DEFAULT_S = 900
    TERMINAL_IDLE_MAX_S = 86400
    TERMINAL_ARGV_MAX = 256
    TERMINAL_TERM_MAX = 64

    def stream_serve(self, sock: Any, req: dict[str, Any], reply: Any) -> dict[str, Any]:
        """Serve one stream on `sock` (the agent's connection, which is the stream's from here on): open it in the
        guest, `reply(result)` once it runs (the agent then upgrades the client's connection), copy bytes both ways
        until it ends, and return how it ended. Errors before the reply are raised (the caller answers them as any
        call's); nothing after the reply is.

        A stream holds a call that uses the VM for its whole life (a suspend is refused under it), wakes an
        idle-paused VM, and is refused in any state but running (a VM its owner or a rule paused stays paused). Its
        input is activity for idle pause, and wakes the VM if it paused meanwhile; its output is not (a busy program
        keeps the VM awake by its CPU). It ends when the guest or the agent closes, after its idle timeout with no
        byte either way, or with the sandbox. Only the session's facts are logged, never its bytes or a hash of them.
        """
        from sandredu.common.streams import relay

        kind = req.get("kind")
        if kind not in self.STREAM_KINDS:
            raise ValueError(f"unknown stream kind {kind!r}")
        session = str(req.get("session_id") or "")
        if not session or len(session) > 64:
            raise ValueError("a stream needs a session_id")
        argv = req.get("argv") or []
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv) or \
                len(argv) > self.TERMINAL_ARGV_MAX:
            raise ValueError("argv must be a list of strings")
        env = req.get("env") or {}
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ValueError("env must be an object of strings")
        cwd = req.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise ValueError("cwd must be a string")
        term = req.get("term")
        if term is not None and (not isinstance(term, str) or len(term) > self.TERMINAL_TERM_MAX):
            raise ValueError("term must be a short string")
        cols = min(max(int(req.get("cols") or 80), 1), 1000)
        rows = min(max(int(req.get("rows") or 24), 1), 1000)
        idle_s = float(req.get("idle_timeout_s") or self.TERMINAL_IDLE_DEFAULT_S)
        idle_s = min(max(idle_s, 1.0), float(self.TERMINAL_IDLE_MAX_S))
        limit = int(req.get("limit") or 0)
        stop = threading.Event()
        minted = req.get("minted_at")
        with self._streams_lock:
            ended = max(self._ended_at.get(kind, 0.0), self._ended_at.get("*", 0.0))
            if session in self._ended_ids or (isinstance(minted, (int, float)) and not isinstance(minted, bool)
                                              and minted <= ended):
                raise InvalidState(f"the {kind} sessions of this sandbox were ended after this one was handed out: "
                                   "ask for a new one")
            if session in self._streams:
                raise InvalidState(f"session {session} is open already")
            if limit and len(self._streams) >= limit:
                raise Busy(f"{len(self._streams)} streams (terminals, SSH) are open in this sandbox ([agent] "
                           f"max_streams_per_sandbox = {limit})")
            self._streams[session] = (stop, sock, None, kind)
        t0 = time.monotonic()
        g: Optional[GuestClient] = None
        gsock = None
        why = "error"
        counts = {"a2b": 0, "b2a": 0}
        opened = False
        try:
            with self._vm_call("terminal"), self._cut_by_destroy("terminal"):
                self._wake("terminal")
                self._last_busy = time.monotonic()
                if self.state != "running":
                    raise InvalidState(f"terminal in state {self.state}")
                if kind == "ssh":
                    # SSH through the engine (docs/ssh.md): a TCP connection to the sandbox's own sshd; rules are asked
                    # as for its keys (_ssh_decision)
                    data = {"session_id": session, "port": self.SSH_PORT, "user_id": req.get("user_id"),
                            "request_id": req.get("request_id"), "via": "engine"}
                    rec = self.log.append("api", "ssh.open", data)
                    d = self._ssh_decision(data)
                else:
                    # the rules see the command the guest will run: root's login shell when none is given, which is
                    # bash where the template has it (review of the terminals, finding 7)
                    shown = argv or ["/bin/bash", "-l"]
                    data = {"session_id": session, "argv": shown, "cmdline": shlex.join(shown), "cwd": cwd,
                            "cols": cols, "rows": rows, "user_id": req.get("user_id"),
                            "request_id": req.get("request_id"), "terminal": True, "login_shell": not argv,
                            "env_names": sorted(env)[:64]}
                    rec = self.log.append("api", "terminal.open", data)
                    # a rule on a command applies to the same command as a terminal (docs/terminal.md)
                    d = self.rules.evaluate("api", "exec.request", data)
                if d.logged:
                    self.log.append("rule", "rule.match", {"rules": list(d.logged), "seq": rec["seq"]})
                if not d.allowed:
                    self.log.append("rule", "rule.deny", {"rule": d.rule_id, "message": d.message, "seq": rec["seq"]})
                    if d.action == "kill":
                        self._end_itself(f"rule {d.rule_id}")
                    raise Denied(d.rule_id, d.message)
                g = self._new_guest()
                op, fields = ("connect", {"port": self.SSH_PORT}) if kind == "ssh" else \
                    ("pty", {"argv": argv, "env": env, "cwd": cwd, "cols": cols, "rows": rows,
                             **({"term": term} if term else {})})
                try:
                    ack = self._guest_open(g, op, fields)
                except GuestError as e:
                    msg = str(e)
                    if "unknown variant" in msg and op in msg:
                        raise Unsupported(f"this sandbox's template has a guest agent without {op}: build the "
                                          "template again with a current guest agent") from e
                    if kind == "ssh":
                        # nothing listens on port 22 in the sandbox: its SSH server is not started (no keys set)
                        raise InvalidState("the sandbox's SSH server is not running: set its keys first") from e
                    raise
                gsock, g._sock = g._sock, None             # the connection is the stream's now, not the client's
                with self._streams_lock:
                    if stop.is_set() or self._destroy_reason is not None:
                        raise InvalidState("the sandbox is being destroyed")
                    self._streams[session] = (stop, sock, gsock, kind)
                if d.action == "pause":
                    self.pause(reason=f"rule {d.rule_id}")
                pid = ack.get("pid")
                reply({"session_id": session, "pid": pid if isinstance(pid, int) and not isinstance(pid, bool)
                       else None})
                opened = True

                def activity(direction: str, n: int) -> None:
                    if direction == "a2b":                 # input: the user typed
                        self._last_busy = time.monotonic()
                        if self._auto_paused:
                            self._wake("terminal input")

                why, counts = relay(sock, gsock, idle_s=idle_s, on_bytes=activity, stop=stop)
                why = {"a_closed": "client", "b_closed": "ended", "idle": "idle", "stopped": "destroyed"}.get(
                    why, "error")
        finally:
            with self._streams_lock:
                self._streams.pop(session, None)
                # stopped on purpose for a reason of its own (end_sessions, a revoked key), not by a destroy
                ended_by = self._stream_reasons.pop(session, None)
            if ended_by and why == "destroyed":
                why = ended_by
            if gsock is not None:
                try:
                    gsock.close()
                except OSError:
                    pass
            elif g is not None:
                g.close()
            if opened and self.state != "destroyed":
                try:
                    self.log.append("api", "ssh.close" if kind == "ssh" else "terminal.close", {
                        "session_id": session, "reason": why, "in_bytes": counts["a2b"],
                        "out_bytes": counts["b2a"], "duration_ms": round((time.monotonic() - t0) * 1000, 1)})
                except Exception:  # noqa: BLE001 - the log closed under it (a destroy)
                    pass
        return {"session_id": session, "reason": why, "in_bytes": counts["a2b"], "out_bytes": counts["b2a"]}

    OPEN_ANSWER_MAX = 4096

    def _guest_open(self, g: GuestClient, op: str, fields: dict[str, Any]) -> dict[str, Any]:
        """A stream's opening answer from the guest, within STREAM_OPEN_S in all: a frame of another request, one over
        OPEN_ANSWER_MAX bytes, or no answer in time ends it (GuestError). The guest is untrusted: it must not hold the
        stream's slot, or the sandbox's snapshots and suspends, by never answering (review of the terminals, finding
        5)."""
        import struct

        rid = next(g._ids)
        deadline = time.monotonic() + self.STREAM_OPEN_S
        sock = g._sock
        if sock is None:
            raise GuestError("the guest connection is closed")

        def exact(n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise GuestError(f"the guest did not answer {op} within {self.STREAM_OPEN_S:.0f} s")
                sock.settimeout(left)
                try:
                    chunk = sock.recv(n - len(buf))
                except TimeoutError:
                    continue
                if not chunk:
                    raise GuestError(f"the guest closed the connection before answering {op}")
                buf += chunk
            return bytes(buf)

        g._send({"id": rid, "op": op, **fields})
        (n,) = struct.unpack(">I", exact(4))
        if n > self.OPEN_ANSWER_MAX:
            raise GuestError(f"the guest's answer to {op} is too large")
        try:
            frame = json.loads(exact(n))
        except ValueError:
            raise GuestError(f"the guest's answer to {op} is not JSON")
        if not isinstance(frame, dict) or frame.get("id") not in (rid, 0):
            raise GuestError(f"the guest answered {op} with something else")
        if not frame.get("ok"):
            raise GuestError(str(frame.get("error") or f"{op} refused")[:300])
        return frame

    def _close_streams(self, kind: Optional[str] = None, session: Optional[str] = None,
                       reason: Optional[str] = None) -> int:
        """End every open stream (a destroy), every one of `kind` (an SSH key revoked: ssh), or the one `session`: its
        relay stops and its guest connection closes; its close record says `reason` when given. Returns how many it
        ended."""
        import socket as _socket

        with self._streams_lock:
            streams = [v for k, v in self._streams.items()
                       if (kind is None or v[3] == kind) and (session is None or k == session)]
            if reason:
                for k, v in self._streams.items():
                    if (kind is None or v[3] == kind) and (session is None or k == session):
                        self._stream_reasons[k] = reason
        for stop, _sock, gsock, _kind in streams:
            stop.set()
            if gsock is not None:
                try:
                    gsock.shutdown(_socket.SHUT_RDWR)
                except OSError:
                    pass
        return len(streams)

    ENDED_IDS_KEEP_S = 300.0

    def end_sessions(self, kind: Optional[str] = None, session_id: Optional[str] = None,
                     request_id: Optional[str] = None, user_id: Optional[str] = None) -> dict[str, Any]:
        """The sandbox's terminal and SSH sessions through the engine ended on demand: all of them, those of one
        `kind`, or one by its id (the `id` of the terminal's or ssh's answer). An engine terminal is a root shell, and
        only its idle timeout or the sandbox's end used to end it (redu's review of 892a71a, item 2). Needs no VM: a
        paused or suspended sandbox stays as it is. Returns how many were open and are ended now."""
        if kind is not None and kind not in self.STREAM_KINDS:
            raise ValueError(f"kind must be one of {', '.join(self.STREAM_KINDS)}")
        if session_id is not None and (not isinstance(session_id, str) or not session_id or len(session_id) > 64):
            raise ValueError("session_id must be a session's id")
        now = time.time()
        with self._streams_lock:
            # sessions handed out before now and not opened yet are refused when they come (their tokens live a
            # minute at most: [wsproxy] token_ttl_s); ended ids are kept for twice that, then forgotten
            self._ended_ids = {k: t for k, t in self._ended_ids.items() if now - t < self.ENDED_IDS_KEEP_S}
            if session_id is not None:
                self._ended_ids[session_id] = now
            else:
                self._ended_at[kind or "*"] = now
        n = self._close_streams(kind=kind, session=session_id, reason="ended by request")
        self.log.append("api", "sessions.ended", {"kind": kind, "session_id": session_id, "ended": n,
                                                  "request_id": request_id, "user_id": user_id})
        return {"ended": n}

    def streams_open(self) -> int:
        with self._streams_lock:
            return len(self._streams)

    # -- Cinder volumes (docs/volumes.md) -----------------------------------------------------------------------
    # what an elastic VM's guest gets to plug or give back memory in one resize, and to bring its vCPUs online or
    # offline (the guest client waits 5 s more). The API's call to the agent waits 60 s, and the agent's one operation
    # per sandbox up to 30 s before it: a resize that fails slowly (a guest that does not answer) can outlast the
    # call, and then the API, not knowing the outcome, keeps the larger size (second review of the elastic build)
    RESIZE_PLUG_S = 20.0
    RESIZE_CPUS_MS = 10000

    def resize(self, vcpus: int, memory_mb: int) -> dict[str, Any]:
        """A running sandbox to another size within its template's elastic range (docs/elastic.md). The guest's vCPUs
        online follow the count, before the engine's part when there are fewer and after it when more; the engine
        moves the VM's cgroup caps and the memory plugged. One at a time, and not during a volume attach or detach.
        Returns the size the VM has after it: memory the guest did not plug or give back in time is not counted. A
        failure once the engine changed something is answered with the size it left and `error` (review of e30ca54:
        raised then, the API gave the booking back while the VM kept larger caps and memory); one before that is
        raised (InvalidState for a refusal, GuestError for a failure), with nothing changed."""
        with self._cut_by_destroy("resize"), self._held_awake(), self._vol_lock:
            self._wake("resize")
            if self.state != "running":
                raise InvalidState(f"resize in state {self.state}")
            assert self.handle is not None
            el = self.handle.meta.get("elastic")
            if not el:
                raise InvalidState("this sandbox's VM was built without an elastic range: its template has none, or "
                                   "its host cannot hold one (Firecracker without the jailer's cgroup; docs/elastic.md)")
            size = self.handle.meta.get("size") or {}
            cur_v = int(size.get("vcpus") or el["max_vcpus"])
            if not 1 <= vcpus <= el["max_vcpus"] or not el["min_memory_mb"] <= memory_mb <= el["max_memory_mb"] or \
                    (memory_mb - el["min_memory_mb"]) % base.MEM_BLOCK_MIB:
                raise InvalidState(f"{vcpus} vCPUs and {memory_mb} MiB are outside this sandbox's range: 1 to "
                                   f"{el['max_vcpus']} vCPUs, {el['min_memory_mb']} to {el['max_memory_mb']} MiB in "
                                   f"{base.MEM_BLOCK_MIB} MiB steps")
            t0 = time.perf_counter()
            before = {"vcpus": cur_v, "memory_mb": int(size.get("memory_mb") or el["min_memory_mb"])}
            if vcpus < cur_v:
                try:
                    self._guest_cpus(vcpus)
                except GuestError:
                    self._cpus_back(cur_v)         # those it took offline come back; nothing else changed
                    raise
            try:
                out = self.engine.resize(self.handle, vcpus, memory_mb, timeout=self.RESIZE_PLUG_S)
            except Exception as e:  # noqa: BLE001 - answered below with the size the engine left
                if vcpus < cur_v:
                    self._cpus_back(cur_v)         # the engine set the vCPU cap back to cur_v
                now = {k: int(v) for k, v in (self.handle.meta.get("size") or before).items()}
                if now == before:
                    raise GuestError(f"resizing the VM failed with nothing changed: {type(e).__name__}: {e}")
                return self._resized(before, now, vcpus, memory_mb, t0, f"{type(e).__name__}: {e}")
            now = {"vcpus": int(out["vcpus"]), "memory_mb": int(out["memory_mb"])}
            if vcpus > cur_v:
                try:
                    self._guest_cpus(vcpus)
                except GuestError as e:
                    # the cap grew and the guest did not take the vCPUs: its count and the cap back where they were,
                    # the memory as it went; if that fails too, the larger count stands (more counted than used)
                    try:
                        self._guest_cpus(cur_v)
                        back = self.engine.resize(self.handle, cur_v, now["memory_mb"], timeout=self.RESIZE_PLUG_S)
                        now = {"vcpus": cur_v, "memory_mb": int(back["memory_mb"])}
                    except Exception as e2:  # noqa: BLE001
                        self.log.append("engine", "sandbox.resize_cpus_left", {"vcpus": vcpus, "error": str(e2)})
                    return self._resized(before, now, vcpus, memory_mb, t0, str(e))
            return self._resized(before, now, vcpus, memory_mb, t0)

    def _resized(self, before: dict[str, int], now: dict[str, int], vcpus: int, memory_mb: int, t0: float,
                 error: Optional[str] = None) -> dict[str, Any]:
        out: dict[str, Any] = {**now, "from": before, "asked": {"vcpus": vcpus, "memory_mb": memory_mb},
                               "ms": round((time.perf_counter() - t0) * 1000, 1)}
        if error:
            out["error"] = error
        self.log.append("engine", "sandbox.resized", out)
        return out

    def _cpus_back(self, vcpus: int) -> None:
        try:
            self._guest_cpus(vcpus)
        except GuestError as e:
            self.log.append("engine", "sandbox.resize_cpus_left", {"vcpus": vcpus, "error": str(e)})

    def _guest_cpus(self, vcpus: int) -> None:
        """The guest's vCPUs below `vcpus` online and the rest offline (base.GUEST_CPUS), checked."""
        g = self._acquire()
        try:
            r = g.exec(base.guest_cpus_argv(vcpus), cwd="/", timeout_ms=self.RESIZE_CPUS_MS)
        finally:
            self._release(g)
        if r.get("exit_code") != 0 or base.cpus_online(r.get("stdout", b"")) != vcpus:
            raise GuestError(f"the guest did not set {vcpus} vCPUs online (exit {r.get('exit_code')}; it printed "
                             f"{r.get('stdout', b'')[-120:]!r}; "
                             f"{r.get('stderr', b'').decode('utf-8', 'replace').strip()[-200:]})")

    def volume_slots(self) -> dict[str, Any]:
        """The VM's volume slots (those of its snapshot) and the ones that hold a volume: an attach to a running
        sandbox takes a free one."""
        n = self.engine.volume_slot_count(self.handle) if self.handle is not None else 0
        # a VM paused by its owner is not resumed for an attach (an idle pause is: the attach wakes it)
        return {"slots": n, "used": sorted(self._volumes), "state": self.state,
                "can_attach": self.state == "running" or (self.state == "paused" and self._auto_paused)}

    def volume_attach(self, slot: int, device_path: str, mount_path: str, volume_id: str,
                      format_blank: bool = True, attachment_id: Optional[str] = None) -> dict[str, Any]:
        """Put the host's block device for a volume (the agent connected it) into a slot of the VM and mount it in
        the guest. A failure takes it out of the slot again: a failed mount at once; an answer that never came
        (the guest may have mounted it) after the guest unmounted what it could. An attach the agent cancelled
        (`volume_detach(cancel=...)` after its call to this one timed out) never runs: the host may have let go of
        the device since, and its name may be another volume's by now."""
        with self._cut_by_destroy("volume_attach"), self._held_awake(), self._vol_lock:
            if attachment_id and attachment_id in self._cancelled:
                raise InvalidState(f"the attach of volume {volume_id} ({attachment_id}) was cancelled")
            self._wake("volume")
            if self.state != "running":
                raise InvalidState(f"volume_attach in state {self.state}")
            if slot in self._volumes:
                raise InvalidState(f"volume slot {slot} holds volume {self._volumes[slot]['volume_id']}")
            t0 = time.perf_counter()
            dev = None
            try:
                dev = self.engine.attach_volume(self.handle, slot, device_path)
                g = self._acquire()
                try:
                    # from /: the guest agent's default working directory (/root) may be the mount path
                    r = g.exec(volume_script(VOLUME_MOUNT, dev, mount_path, "1" if format_blank else "0"),
                               env=VOLUME_SCRIPT_ENV, cwd="/", timeout_ms=self.VOLUME_MOUNT_MS)
                finally:
                    self._release(g)
            except BaseException:
                # the slot must not keep pointing at a device the host lets go of next: in a running sandbox the
                # guest would read and write a disconnected device (an attach to a running sandbox keeps the VM).
                # Mode 2, as for a sandbox that goes: no remount after a failed unmount (review of 3bd4171: mode 1
                # mounted the volume again just before its device went)
                self._volume_out(slot, dev, "2", best_effort=True)
                raise
            last = _last_line(r)
            if r.get("exit_code") != 0 or last not in (f"{VOLUME_MOUNTED} 0", f"{VOLUME_MOUNTED} 1"):
                try:
                    self.engine.detach_volume(self.handle, slot)
                except Exception:  # noqa: BLE001 - the error below says what failed first
                    pass
                why = r.get("stderr", b"").decode("utf-8", "replace").strip()[-400:]
                if r.get("exit_code") == 0:
                    why = (f"the guest's mount script ended without its last line ({VOLUME_MOUNTED}), so it did not "
                           "run: the sandbox's env can stop programs before they start (LD_TRACE_LOADED_OBJECTS); "
                           f"it printed {r.get('stdout', b'')[-200:]!r}")
                raise GuestError(f"volume {volume_id}: mounting it at {mount_path} failed: {why}")
            out = {"volume_id": volume_id, "slot": slot, "guest_device": dev, "mount_path": mount_path,
                   "formatted": last.endswith(" 1"), "ms": _ms(t0)}
            self._volumes[slot] = out
            self.log.append("engine", "volume.attached", out)
            return out

    # the guest's mount (a format of a large volume) and unmount; the agent's client waits longer than both
    # (sandredu/shim/client.py: VOLUME_WAIT_S), so it never gives up on an attach still running here
    VOLUME_MOUNT_MS = 180000
    VOLUME_UNMOUNT_MS = 120000

    def volume_detach(self, volume_id: str, slot: Optional[int] = None, force: bool = False,
                      cancel: Optional[str] = None) -> dict[str, Any]:
        """Take one volume out of the running VM: the guest syncs and unmounts it, then the slot goes back to its
        placeholder and the host may let it go. In use in the guest, or another filesystem mounted on or under
        it: InUse, with the volume left as it was; with force, what holds it is killed first. A volume this
        process never mounted (an attach that stopped before its part) only has its slot, if the agent named one
        that holds nothing, put back. `cancel`: the attachment id of an attach whose call timed out, which then
        never runs (it waits for this lock, and so does this detach)."""
        if cancel:
            # before the lock: an attach waiting for it must find itself cancelled whichever thread gets it first
            # (review of 3c40f7e; set.add is atomic)
            self._cancelled.add(cancel)
        with self._cut_by_destroy("volume_detach"), self._held_awake(), self._vol_lock:
            self._wake("volume")
            if self.state != "running":
                raise InvalidState(f"volume_detach in state {self.state}")
            t0 = time.perf_counter()
            found = next((s for s, v in self._volumes.items() if v["volume_id"] == volume_id), None)
            if found is None:
                if slot is not None and slot not in self._volumes:
                    try:
                        self.engine.detach_volume(self.handle, slot)
                    except Exception:  # noqa: BLE001 - a slot that was never pointed elsewhere
                        pass
                return {"volume_id": volume_id, "slot": slot, "in_vm": False, "unmounted": False, "killed": []}
            v = self._volumes[found]
            unmounted, killed = self._volume_out(found, v["guest_device"], "1" if force else "0")
            del self._volumes[found]
            rec = {"volume_id": volume_id, "slot": found, "in_vm": True, "unmounted": unmounted, "forced": force,
                   "killed": killed, "ms": _ms(t0)}
            self.log.append("engine", "volume.detached", rec)
            return rec

    def _volume_out(self, slot: int, dev: Optional[str], mode: str,
                    best_effort: bool = False) -> tuple[bool, list[str]]:
        """Unmount the slot's volume in the guest (VOLUME_UNMOUNT in `mode`: 0, 1 force, 2 the sandbox goes), then
        point the slot back at its placeholder. Returns whether it unmounted and the processes killed. Not best
        effort: a volume still mounted stays in its slot and the error is raised (InUse when busy without force, or
        with another filesystem on or under it). Best effort (the VM goes, or a failed attach): the slot goes back
        in any case."""
        unmounted, killed = False, []
        try:
            if dev is not None:
                g = self._acquire()
                try:
                    # from / (review of 3c40f7e: started in /root, a volume mounted there was held by the script
                    # itself); a sandbox that goes waits less for each volume (60 s, as before attach and detach)
                    r = g.exec(volume_script(VOLUME_UNMOUNT, dev, mode), env=VOLUME_SCRIPT_ENV,
                               cwd="/", timeout_ms=self.VOLUME_UNMOUNT_MS if mode != "2" else 60000)
                finally:
                    self._release(g)
                for line in r.get("stdout", b"").decode("utf-8", "replace").splitlines():
                    if line.startswith("killed "):
                        killed.append(line[len("killed "):])
                # exit 0 without the last line: the script did not run (VOLUME_OUT), and the volume is as it was
                unmounted = r.get("exit_code") == 0 and _last_line(r) == VOLUME_OUT
                if not unmounted and not best_effort:
                    why = r.get("stderr", b"").decode("utf-8", "replace").strip()[-600:]
                    if r.get("exit_code") == 0:
                        raise GuestError(f"unmounting the volume in slot {slot} ({dev}) failed: the guest's unmount "
                                         f"script ended without its last line ({VOLUME_OUT}), so it did not run: the "
                                         "sandbox's env can stop programs before they start "
                                         "(LD_TRACE_LOADED_OBJECTS); the volume is as it was")
                    if r.get("exit_code") == 10:
                        raise InUse(f"the volume in slot {slot} ({dev}) cannot be detached: {why}; stop what uses "
                                    "it, or detach with force to kill it")
                    if r.get("exit_code") == 12:
                        raise InUse(f"the volume in slot {slot} ({dev}) cannot be detached: {why}")
                    raise GuestError(f"unmounting the volume in slot {slot} ({dev}) failed: {why or r}")
        except Exception:  # noqa: BLE001
            if not best_effort:
                raise
        try:
            self.engine.detach_volume(self.handle, slot)
        except Exception:  # noqa: BLE001
            if not best_effort:
                raise
        return unmounted, killed

    def volume_release_all(self) -> list[dict[str, Any]]:
        """Before the VM goes: sync and unmount every volume in the guest (what holds one is killed, so it unmounts
        clean) and take it out of its slot, so the host can disconnect it with the data on it. A paused VM is
        resumed for that."""
        out = []
        if not self._volumes:
            return out
        with self._held_awake(), self._vol_lock:   # held before the resume: a VM paused by its owner resumes below
            try:
                self._wake("volume")
                if self.state == "paused":
                    self.engine.resume(self.handle)
                    self.state = "running"
            except Exception:  # noqa: BLE001 - what follows still takes the volumes out of their slots
                pass
            for slot, v in sorted(self._volumes.items()):
                unmounted, killed = self._volume_out(slot, v.get("guest_device"), "2", best_effort=True)
                rec = {"volume_id": v["volume_id"], "slot": slot, "unmounted": unmounted, "killed": killed}
                self.log.append("engine", "volume.detached", rec)
                out.append(rec)
            self._volumes.clear()
        return out

    def _bg_running(self) -> bool:
        with self._bg_cond:
            return any(b.status == "running" for b in self._bg.values())

    def _write_file(self, path: str, data: bytes, mode: Optional[int] = None) -> dict[str, Any]:
        self._wake("write_file")
        self._last_busy = time.monotonic()      # an API call is activity (idle pause)
        if self.state != "running":
            raise InvalidState(f"write_file in state {self.state}")
        meta = {"path": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        self.log.append("api", "file.write", meta)
        d = self.rules.evaluate("api", "file.write", meta)
        if not d.allowed:
            self.log.append("rule", "rule.deny", {"rule": d.rule_id, "message": d.message})
            raise Denied(d.rule_id, d.message)
        g = self._acquire()
        try:
            return g.write_file(path, data, mode=mode)
        finally:
            self._release(g)

    def _write_file_part(self, path: str, data: bytes, offset: int) -> dict[str, Any]:
        """As _write_file, under the same event and rules (`file.write`, with the part's `offset`), so a rule that
        denies writes to a path denies its parts too. The guest writes in place, never creating, truncating or leaving
        a hole: PastEnd for an offset past the file's end; Unsupported from a guest agent older than the op (its
        template was built before 19 Dec 2026), which wrote nothing."""
        self._wake("write_file_part")
        self._last_busy = time.monotonic()      # an API call is activity (idle pause)
        if self.state != "running":
            raise InvalidState(f"write_file_part in state {self.state}")
        if offset < 0:
            raise ValueError("offset must be 0 or more")
        meta = {"path": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "offset": offset}
        self.log.append("api", "file.write", meta)
        d = self.rules.evaluate("api", "file.write", meta)
        if not d.allowed:
            self.log.append("rule", "rule.deny", {"rule": d.rule_id, "message": d.message})
            raise Denied(d.rule_id, d.message)
        g = self._acquire()
        try:
            return g.write_file_part(path, data, offset)
        except GuestError as e:
            if e.frame.get("past_end"):
                raise PastEnd(offset, int(e.frame.get("size") or 0)) from e
            msg = str(e)
            if "unknown variant" in msg and "write_file_part" in msg:
                raise Unsupported("this sandbox's template has a guest agent without write_file_part: build the "
                                  "template again with a current guest agent") from e
            raise
        finally:
            self._release(g)

    def _read_file(self, path: str, max_bytes: Optional[int] = None, offset: int = 0) -> dict[str, Any]:
        self._wake("read_file")
        self._last_busy = time.monotonic()      # an API call is activity (idle pause)
        if self.state != "running":
            raise InvalidState(f"read_file in state {self.state}")
        self.log.append("api", "file.read", {"path": path, **({"offset": offset} if offset else {})})
        d = self.rules.evaluate("api", "file.read", {"path": path})
        if not d.allowed:
            self.log.append("rule", "rule.deny", {"rule": d.rule_id, "message": d.message})
            raise Denied(d.rule_id, d.message)
        g = self._acquire()
        try:
            return g.read_file_part(path, offset=offset, max_bytes=max_bytes)
        finally:
            self._release(g)

    # -- usage, for billing by busy time (decision D14, item 3) -------------------------------------------------
    @property
    def state(self) -> str:
        return self._state

    # states in which the VM's vCPUs do not run, counted as paused seconds; a suspended VM holds no memory either
    STOPPED = ("paused", "suspended")

    @state.setter
    def state(self, new: str) -> None:
        # Every change of state passes here, so the seconds spent paused (by the API, a rule, an idle pause) and
        # suspended are counted without each place that pauses, suspends or resumes the VM knowing about it.
        old = getattr(self, "_state", None)
        if old != new:
            with self._usage_lock:
                now = time.monotonic()
                if old in self.STOPPED and new not in self.STOPPED and self._paused_at is not None:
                    self._paused_s += now - self._paused_at
                    self._paused_at = None
                if new in self.STOPPED and old not in self.STOPPED:
                    self._paused_at = now
                if old == "suspended" and self._suspended_at is not None:
                    self._suspended_s += now - self._suspended_at
                    self._suspended_at = None
                if new == "suspended":
                    self._suspended_at = now
        if new != "paused":
            # a direct pause is a kind of pause only: whatever ends the pause (a resume, a suspend, a save, a destroy)
            # ends it (docs/direct-pause-resume.md, section 4)
            self._direct_paused = False
        self._state = new

    def _usage_begin(self) -> None:
        """The sandbox becomes its owner's here (a claim, of a warm VM or a cold one): usage counts from now, never the
        warm pool's boot, warm-up or wait."""
        now = time.monotonic()
        self._usage_t0 = now
        self._usage_wall0 = time.time()
        self._cpu0 = self._vm_cpu_seconds()
        self._cpu_last = self._cpu0
        self._cpu_done = 0.0
        self._cpu_banked = False
        self._paused_s = 0.0
        self._paused_at = now if self.state in self.STOPPED else None
        self._suspended_s = 0.0
        self._suspended_at = now if self.state == "suspended" else None

    def usage(self) -> dict[str, Any]:
        """What the sandbox used since it became its owner's: `cpu_seconds`, its VM's CPU time (the VMM process's user
        and system time, so the VMM's own overhead too: about 1 to 2% of a CPU idle in the nested test VM, RUNLOG
        03:58 of 2026-11-07); `paused_seconds`; `wall_seconds` since the claim. {} before a claim (a warm VM belongs to
        nobody). After the VM is gone, `cpu_seconds` holds the last value read."""
        if self._usage_t0 is None:
            return {}
        with self._usage_lock:
            # a VM destroyed in this process (a rule's kill, the egress proxy's) stops counting where it ended
            # (review of 8ce49a0: its wall seconds went on growing while the agent kept reporting it)
            now = self._usage_end if self._usage_end is not None else time.monotonic()
            paused = self._paused_s + (now - self._paused_at if self._paused_at is not None else 0.0)
            suspended = self._suspended_s + (now - self._suspended_at if self._suspended_at is not None else 0.0)
        with self._usage_lock:
            # read under the lock a suspend banks under: never a reading of a VM process that has ended since
            cpu = self._vm_cpu_seconds() if self.state not in ("destroyed", "suspended") else None
            if cpu is not None:
                self._cpu_last = cpu
            cpu = self._cpu_last
            if self._cpu0 is None or (cpu is None and not self._cpu_banked):
                used = None
            else:
                # the VM processes that ended (a suspend ends one) and the one running now, each from its own start
                used = round(max(0.0, self._cpu_done + (cpu - self._cpu0 if cpu is not None else 0.0)), 3)
        return {"project_id": self.owner.get("project_id"), "user_id": self.owner.get("user_id"),
                "since": _utc(self._usage_wall0), "at": _utc(time.time()), "state": self.state,
                "wall_seconds": round(now - self._usage_t0, 3), "paused_seconds": round(paused, 3),
                "suspended_seconds": round(suspended, 3), "cpu_seconds": used}

    # -- idle pause (P5): no API call, no egress, no guest event and ~no VM CPU for idle_pause_s -------------
    IDLE_PAUSE_MAX_S = 86400

    def set_idle_pause(self, idle_pause_s: int, request_id: Optional[str] = None) -> dict[str, Any]:
        """The sandbox's idle pause changed while it lives (0 to IDLE_PAUSE_MAX_S seconds, 0 = never): counted from
        now, so a shorter one does not pause it at once; turned on, the idle loop starts; turned off while idle-paused,
        the VM runs again. A paused or suspended sandbox keeps its state (a pause its owner asked for stays)."""
        if isinstance(idle_pause_s, bool) or not isinstance(idle_pause_s, int) or \
                not 0 <= idle_pause_s <= self.IDLE_PAUSE_MAX_S:
            raise ValueError(f"idle_pause_s must be an integer from 0 to {self.IDLE_PAUSE_MAX_S}")
        with self._lock:
            if self.state not in ("running", "paused", "suspended"):
                raise InvalidState(f"idle pause in state {self.state}")
            before = self.idle_pause_s
            self.idle_pause_s = idle_pause_s
            self._last_busy = time.monotonic()
            if idle_pause_s and not getattr(self, "_idle_thread", None):
                self._idle_thread = threading.Thread(target=self._idle_loop, daemon=True, name="idle")
                self._idle_thread.start()
        if not idle_pause_s and self._auto_paused:
            self._wake("idle pause turned off")
        if not idle_pause_s and self._slept_idle:
            # suspended from an idle pause its owner has now turned off: traffic no longer wakes it (one packet would
            # wake it for good; security review of 0c97781, finding 1)
            with self._lock:
                self._slept_idle = False
                self._disarm_traffic()
        self.log.append("api", "idle_pause.set", {"from": before, "to": idle_pause_s, "request_id": request_id})
        return {"idle_pause_s": idle_pause_s, "previous": before, "state": self.state}

    def _vm_cpu_seconds(self) -> Optional[float]:
        if self.handle is None or not self.handle.pid:
            return None
        try:
            with open(f"/proc/{self.handle.pid}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")   # utime + stime
        except (OSError, IndexError, ValueError):
            return None

    def _tap_rx_from_host(self) -> Optional[int]:
        """Packets the host sent into the guest's TAP (inbound traffic for the sandbox), read in its netns."""
        if not self.netns or not self.tap:
            return None
        try:
            import subprocess
            out = subprocess.run(["ip", "-n", self.netns, "-s", "-j", "link", "show", self.tap],
                                 capture_output=True, text=True, timeout=2).stdout
            import json as _json
            return int(_json.loads(out)[0]["stats64"]["tx"]["packets"])
        except Exception:  # noqa: BLE001
            return None

    # -- bytes through the sandbox's NIC (docs/net-rate.md, "A live byte count") -----------------------------------
    PROC_NET_DEV = "/proc/{pid}/net/dev"

    def _tap_bytes(self) -> Optional[tuple[int, int]]:
        """tap0's received and transmitted bytes, as the kernel counts them in the sandbox's namespace: from
        /proc/<VMM pid>/net/dev (the VMM runs in that namespace; a file read, no process), or while there is no VMM (a
        suspended sandbox) from `ip -s -j link show`. None when neither can be read."""
        pid = self.handle.pid if self.handle is not None else None
        if pid:
            try:
                with open(self.PROC_NET_DEV.format(pid=int(pid))) as f:
                    for line in f:
                        name, sep, rest = line.partition(":")
                        if sep and name.strip() == self.tap:
                            fields = rest.split()
                            return int(fields[0]), int(fields[8])
            except (OSError, ValueError, IndexError):
                pass
        try:
            import subprocess
            argv = ["ip", *(["-n", self.netns] if self.netns else []), "-s", "-j", "link", "show", str(self.tap)]
            st = json.loads(subprocess.run(argv, capture_output=True, text=True, timeout=2).stdout)[0]["stats64"]
            return int(st["rx"]["bytes"]), int(st["tx"]["bytes"])
        except Exception:  # noqa: BLE001 - not readable: the caller says unknown
            return None

    def _nic_totals(self, raw: tuple[int, int]) -> tuple[int, int]:
        """Under _nic_lock: tap0's counts since it was made, kept growing if its counters ever start again."""
        for i in (0, 1):
            if raw[i] < self._nic_last[i]:
                self._nic_offset[i] += self._nic_last[i]
        self._nic_last = raw
        return self._nic_offset[0] + raw[0], self._nic_offset[1] + raw[1]

    def _nic_from_now(self) -> None:
        """A warm VM's claim: what passed while it waited in the pool is not its owner's."""
        raw = self._tap_bytes() if self.tap else None
        if raw is not None:
            with self._nic_lock:
                self._nic_base = self._nic_totals(raw)

    def net_bytes(self) -> Optional[dict[str, int]]:
        """The bytes through the sandbox's NIC, from the guest's side: `sent_bytes`, the frames it sent (tap0's
        receive count), and `received_bytes`, the frames it was given (tap0's transmit count), Ethernet headers
        included. Counted since its start, a warm VM's since its claim, and only ever growing. Zeros without a NIC;
        None when tap0 cannot be read."""
        if not self.tap:
            return {"sent_bytes": 0, "received_bytes": 0}
        raw = self._tap_bytes()
        if raw is None:
            return None
        with self._nic_lock:
            sent, received = self._nic_totals(raw)
            return {"sent_bytes": max(0, sent - self._nic_base[0]),
                    "received_bytes": max(0, received - self._nic_base[1])}

    # An idle guest still costs its VMM some CPU: measured 2.0% (Firecracker) and 1.4% (Cloud Hypervisor) of a CPU
    # in the nested VM (RUNLOG 03:58), well under 1% on the bare host. Busy means more than IDLE_CPU_SHARE of a CPU
    # averaged over IDLE_CPU_WINDOW_S (one-second samples at 100 ticks/s are too coarse for a 2% threshold).
    IDLE_CPU_SHARE = 0.05
    IDLE_CPU_WINDOW_S = 5.0

    def _idle_loop(self) -> None:
        import collections

        tap_seen: Optional[int] = None
        samples: collections.deque = collections.deque()
        while self.state not in ("destroyed",):
            time.sleep(0.2 if self._auto_paused else 1.0)
            try:
                if self.state == "running" and (self._idle_holds or self._bg_running()):
                    # a background command may wait quietly (a server): it is activity as long as it runs; so is
                    # held work (_held_awake)
                    self._last_busy = time.monotonic()
                if self.state == "running":
                    cpu, now = self._vm_cpu_seconds(), time.monotonic()
                    if cpu is not None:
                        samples.append((now, cpu))
                        while samples and now - samples[0][0] > self.IDLE_CPU_WINDOW_S:
                            samples.popleft()
                        t0, c0 = samples[0]
                        if now - t0 >= 1.0 and (cpu - c0) / (now - t0) > self.IDLE_CPU_SHARE:
                            self._last_busy = now
                    self._last_cpu = cpu
                    # 0 means never: set_idle_pause may have turned it off while this loop runs
                    if self.idle_pause_s and time.monotonic() - self._last_busy >= self.idle_pause_s:
                        with self._lock:
                            # held work is checked again here: it may have begun (and resumed the VM) after the
                            # check at the top of this pass
                            if self.state == "running" and not self._idle_holds:
                                self.engine.pause(self.handle)
                                self.state = "paused"
                                self._auto_paused = True
                                samples.clear()
                                tap_seen = self._tap_rx_from_host()
                                self.log.append("engine", "vm.paused", {"reason": "idle",
                                                                         "idle_s": self.idle_pause_s})
                elif self._auto_paused:
                    now_tap = self._tap_rx_from_host()
                    if tap_seen is None:
                        tap_seen = now_tap      # paused before this loop saw it (restored idle-paused: D20)
                    elif now_tap is not None and now_tap != tap_seen:
                        self._wake("inbound packet")
            except Exception:  # noqa: BLE001 - the monitor must never take the sandbox down
                pass

    def _wake(self, why: str, endpoint: Any = None) -> None:
        """A VM that idle pause put to sleep, running again for a call (or an inbound packet). `endpoint`: the call came
        through the direct endpoint, which wakes it only while a valid lease allows `resume` for that endpoint's token
        (docs/direct-pause-resume.md, rule I11); otherwise SandboxPaused, with nothing woken. Checked here, under the
        lock the idle loop pauses under, so an idle pause that lands between a command's first look and its run is
        refused too."""
        if not self._auto_paused:
            return
        with self._lock:
            if self.state == "paused" and self._auto_paused:
                if endpoint is not None:
                    notes: list[tuple[str, dict[str, Any]]] = []
                    with self._lease_lock:
                        allowed = self._lease_valid("resume", endpoint, self._direct_mono(), notes)
                        if not allowed:
                            self._refusal_note("sandbox_paused", notes)
                    self._notes(notes)
                    if not allowed:
                        raise SandboxPaused("the sandbox is paused and no lease allows the endpoint to wake it")
                t0 = time.perf_counter()
                self.engine.resume(self.handle)
                self.state = "running"
                self._auto_paused = False
                self._last_busy = time.monotonic()
                self._after_resume()
                g = self._acquire()
                try:
                    g.request("set_time", unix_ns=time.time_ns())
                except GuestError:
                    pass
                finally:
                    self._release(g)
                self.log.append("engine", "vm.resumed", {"reason": f"auto: {why}", "took_ms": _ms(t0)})

    def pause(self, reason: str = "api") -> dict[str, Any]:
        """The VM's vCPUs stopped until a resume. A VM that idle pause put to sleep is already stopped, but its next
        command, file call or inbound packet would wake it: a pause asked for (the API, a rule, redu's payment
        suspension) hardens it instead, so only a resume undoes it, and answers `already`. Its row read `running` all
        along, so redu's suspensions pick it, and were refused here before (redu's speed plan of 4 Dec 2026, R0). A
        pause made through the direct endpoint hardens the same way (its token's resume no longer undoes it).
        The answer's `timings` say where this process's time went (`lock_ms` waiting for the sandbox's lock, `pause_ms`
        the engine's pause of the vCPUs, `state_ms` the state and the event log's record, `total_ms`)."""
        t_in = time.perf_counter()
        with self._lock:
            t0 = time.perf_counter()
            if self.state == "suspended":
                raise Suspended("the sandbox is suspended (its memory is on disk), which a pause would not change")
            if self.state == "paused" and (self._auto_paused or self._direct_paused):
                # the vCPUs stay stopped and the paused seconds go on counting (no change of state). A direct pause
                # hardens the same way: only the API's resume undoes it now (docs/direct-pause-resume.md, rule I5)
                was = "direct" if self._direct_paused else "idle"
                self._auto_paused = False
                self._direct_paused = False
                self.log.append("engine", "vm.paused", {"reason": reason, "was": was})
                return {"state": self.state, "already": True}
            if self.state != "running":
                raise InvalidState(f"pause in state {self.state}")
            if reason == "api" and self._idle_holds:
                # the guest's mount, mkfs or unmount would wait in a paused VM until its timeout, and a detach's
                # unmount with it (the holds are counted under this lock: _held_awake)
                raise InvalidState("a volume is being attached or detached, or the sandbox resized; pause the sandbox "
                                   "after that")
            t1 = time.perf_counter()
            self.engine.pause(self.handle)
            t2 = time.perf_counter()
            self.state = "paused"
            # a pause someone asked for (API or rule) is not an idle pause: the next call must not undo it
            self._auto_paused = False
            self.log.append("engine", "vm.paused", {"reason": reason})
            t3 = time.perf_counter()
            return {"state": self.state, "timings": {"lock_ms": _between(t_in, t0), "pause_ms": _between(t1, t2),
                                                     "state_ms": _between(t2, t3), "total_ms": _between(t_in, t3)}}

    def resume(self, reason: Optional[str] = None, if_wake_requested: bool = False) -> dict[str, Any]:
        """A paused VM's vCPUs again, or a suspended sandbox's VM again from its files. The second only with `reason`
        (what woke it, which its event log says: the API's resume, or a command): the API's wake gives it, after it
        booked the sandbox's vCPUs and memory; a bare resume of a suspended sandbox is Suspended, so that nothing
        wakes one unbooked. `if_wake_requested`: the conductor's wake for inbound traffic (ConductorManager
        .traffic_wake), only while that traffic still waits here: a command may have woken it since the conductor
        asked, or its owner suspended it again (security review of 0c97781, finding 5); InvalidState otherwise.
        A paused VM's resume answers its `timings` (redu's speed plan of 4 Dec 2026, its timers: the host's part of a
        resume, 2.5 ms in run 26, was not split): `lock_ms` waiting for the sandbox's lock, `unpause_ms` the engine's
        resume of the vCPUs, `state_ms` the state, the event log's record and what follows a resume (_after_resume),
        `clock_ms` the guest clock set (a guest connection and its round trip), `total_ms`."""
        t_in = time.perf_counter()
        with self._lock:
            t0 = time.perf_counter()
            if if_wake_requested and (self.state != "suspended" or self._traffic_asked is None):
                raise InvalidState(f"no wake for inbound traffic is asked for: the sandbox is {self.state}")
            if self.state == "suspended":
                if not reason:
                    raise Suspended("the sandbox is suspended: its wake books its vCPUs and memory first (the API's "
                                    "resume does)")
                return self._wake_from_disk(reason)
            if self.state != "paused":
                raise InvalidState(f"resume in state {self.state}")
            t1 = time.perf_counter()
            self.engine.resume(self.handle)
            t2 = time.perf_counter()
            self.state = "running"
            self._auto_paused = False
            self.log.append("engine", "vm.resumed", {"reason": "api"})
            self._after_resume()
            t3 = time.perf_counter()
            # wall clock moved while paused; set it again so the guest's time is right
            g = self._acquire()
            try:
                g.request("set_time", unix_ns=time.time_ns())
            except GuestError:
                pass
            finally:
                self._release(g)
            t4 = time.perf_counter()
            return {"state": self.state, "timings": {"lock_ms": _between(t_in, t0), "unpause_ms": _between(t1, t2),
                                                     "state_ms": _between(t2, t3), "clock_ms": _between(t3, t4),
                                                     "total_ms": _between(t_in, t4)}}

    def take_snapshot(self, directory: str, snapshot_id: Optional[str] = None) -> dict[str, Any]:
        """The sandbox's state, memory and disks, as a snapshot in `directory` (decision D14: snapshots and fork): the
        VM pauses for it and goes on after as it was. Refused while a volume is attached (a sandbox made from the
        snapshot would not have it), while a background command runs (its output would reach only this sandbox's
        API; it goes on here) and while a volume change or a resize is under way."""
        with self._lock:
            if self.state == "suspended":
                raise Suspended("the sandbox is suspended (its memory is on disk): resume it to take a snapshot")
            if self.state not in ("running", "paused") or self.handle is None:
                raise InvalidState(f"snapshot in state {self.state}")
            if self._volumes:
                raise InvalidState("a volume is attached: detach it before taking a snapshot (a sandbox made from "
                                   "the snapshot would not have it)")
            if self._idle_holds:
                raise InvalidState("a volume is being attached or detached, or the sandbox resized: take the "
                                   "snapshot after that")
            if self._bg_running():
                raise InvalidState("a background command runs: take the snapshot when it has ended (its output "
                                   "would reach only this sandbox)")
            if self._streams:
                # the snapshot resets the guest's connections: the terminal would end under its user
                raise InvalidState("a terminal is open: take the snapshot when it has closed")
            if self._guest_calls_in_flight():
                # the snapshot resets the guest's connections: a command or a file transfer under way would lose its
                # answer and wait out its socket's timeout (review of d3b45e6, finding 4)
                raise InvalidState("a command or a file transfer is running: take the snapshot when it has ended")
            t0 = time.perf_counter()
            self._drop_guests()        # the guest agent's connections are opened again on the next call
            out_dir = pathlib.Path(directory)
            try:
                snap = self.engine.snapshot(self.handle, out_dir, snapshot_id=snapshot_id, base_snapshot=self.snapshot)
            finally:
                self._reopen_guest_events()
            took = _ms(t0)
            stored = 0
            for role in ("vmstate", "memory", "scratch"):
                try:
                    stored += snap.path(role).stat().st_blocks * 512      # bytes on disk (sparse files count less)
                except (KeyError, OSError):
                    pass
            self.log.append("engine", "vm.snapshot", {"snapshot": snap.id, "took_ms": took, "bytes": stored})
            return {"snapshot_id": snap.id, "directory": str(out_dir), "bytes": stored, "took_ms": took,
                    "vcpus": snap.vcpus, "memory_mb": snap.memory_mb, "host_fingerprint": snap.host_fingerprint,
                    "engine": snap.engine}

    # -- suspend to disk (decision D14, item 4) -----------------------------------------------------------------
    SUSPEND_DIR = "suspended"          # in the sandbox directory, which goes with the sandbox

    def suspend(self, reason: str = "api", if_paused_s: Optional[float] = None) -> dict[str, Any]:
        """The VM's memory, state and scratch disk written to the sandbox directory on the host, and the VM ended: a
        suspended sandbox holds no memory. It keeps its id, network, rules, event log and usage, and wakes from those
        files on a resume (the API's resume, or its next command: the API wakes it on Suspended). Refused as a snapshot
        is (a volume attached, a volume change or a resize under way, a background command, a command or a file
        transfer running): then nothing changes. Suspending a suspended sandbox answers it as it is. `if_paused_s`
        ([agent] idle_suspend_s): only a sandbox paused that long now, checked under the lock a resume takes, so one
        resumed since the agent saw it paused is refused (InvalidState) and goes on running."""
        with self._lock:
            if self.state == "suspended":
                return {"state": self.state, "already": True}
            if if_paused_s is not None:
                paused_at = self._paused_at
                if self.state != "paused" or paused_at is None or time.monotonic() - paused_at < float(if_paused_s):
                    raise InvalidState(f"an idle suspend is only for a sandbox paused {if_paused_s} s; this one is "
                                       f"{self.state}")
            if self.state not in ("running", "paused") or self.handle is None:
                raise InvalidState(f"suspend in state {self.state}")
            if not getattr(self.engine, "suspends", False):
                raise InvalidState(f"engine {self.engine.name} cannot suspend a sandbox to disk")
            if self._volumes:
                raise InvalidState("a volume is attached: detach it before suspending the sandbox")
            if self._idle_holds:
                raise InvalidState("a volume is being attached or detached, or the sandbox resized: suspend it after "
                                   "that")
            if if_paused_s is not None:
                # checked again as it writes: the agent checked before it asked (AgentManager.idle_suspends), and other
                # suspends may have written since
                short = idle_suspend_disk_short(self.workdir, self._memory_mb_now() * 1024 * 1024)
                if short:
                    raise InvalidState(f"an idle suspend would leave this host's disk short: {short}")
            with self._calls_lock:
                # under the lock the calls are counted under: an exec_start holds its count until its command is
                # registered, so it is either counted here or seen running (review of 8b02acf, finding F6)
                if self._bg_running():
                    raise InvalidState("a background command runs: suspend the sandbox when it has ended")
                if self._streams:
                    # its VM ends with the suspend, and the terminal with it
                    raise InvalidState("a terminal is open: suspend the sandbox when it has closed")
                if self._calls or self._guest_calls_in_flight():
                    # the suspend resets the guest's connections and ends the VM: what runs would lose its answer
                    raise InvalidState("a command or a file transfer is running: suspend the sandbox when it has "
                                       "ended")
                self._suspending = True          # calls that come now get Suspended (_vm_call)
            try:
                return self._suspend_now(reason)
            finally:
                with self._calls_lock:
                    self._suspending = False

    def _suspend_now(self, reason: str, for_save: bool = False) -> dict[str, Any]:
        """Under self._lock, with no call using the VM. `for_save` (Shim.save): the VM's memory and disk written and the
        VM ended as for a suspend, and nothing more (no state, traffic hold or record of a suspend: the save's own
        follow)."""
        assert self.handle is not None
        d = self.workdir / self.SUSPEND_DIR
        if d.exists():
            try:
                d.rmdir()                        # an empty one, from a suspend that failed and cleaned up
            except OSError:
                raise InvalidState(f"an earlier suspend left files in {d} (a disk it could not put back): an "
                                   "operator must look at them before this sandbox is suspended again")
        t0 = time.perf_counter()
        was = self.state
        self._drop_guests()
        old, self._event_guest = self._event_guest, None
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
        d = self.workdir / self.SUSPEND_DIR
        try:
            snap = self.engine.suspend_snapshot(self.handle, d, base_snapshot=self.snapshot)
        except Exception as e:
            if isinstance(e, base.DiskStranded):
                # the directory holds the VM's only copy of a disk (the engine could not move it back): kept, never
                # removed here, and a later suspend is refused while it is there (review of 8b02acf, finding F4)
                self.log.append("engine", "vm.disk_stranded", {"directory": str(d), "error": str(e)})
            else:
                # the engine removed what it wrote and put the disks back
                shutil.rmtree(d, ignore_errors=True)
            # the VM is paused with its disks where it reads them (or, stranded, the disk it holds open): it goes on
            if was == "running":
                try:
                    self.engine.resume(self.handle)
                except Exception:  # noqa: BLE001 - the suspend's error is the answer; the state says paused then
                    self.state = "paused"
                    self._auto_paused = False
            self._events_reopen = False
            self._reopen_guest_events()
            self.log.append("engine", "vm.suspend_failed", {"reason": reason, "error": f"{type(e).__name__}: {e}"})
            raise
        stored = 0
        for role in ("vmstate", "memory", "scratch"):
            try:
                stored += snap.path(role).stat().st_blocks * 512      # bytes on disk (sparse files count less)
            except (KeyError, OSError):
                pass
        # the ending VM's CPU time (its snapshot's too) banked, and the handle let go, under the lock usage() reads
        # under: no usage() reads the ended VM after its time is banked (review of 8b02acf, finding F7)
        with self._usage_lock:
            cpu = self._vm_cpu_seconds()
            if cpu is not None and self._cpu0 is not None:
                self._cpu_done += max(0.0, cpu - self._cpu0)
                self._cpu_banked = True
            self._cpu0 = 0.0 if self._cpu0 is not None else None   # the next VM process counts from its own start
            self._cpu_last = None
            handle, self.handle = self.handle, None
        try:
            self.engine.stop(handle)
        except Exception as e:  # noqa: BLE001 - its process was killed first; what it left is the GC's (jails)
            self.log.append("engine", "vm.stop_incomplete", {"error": f"{type(e).__name__}: {e}"})
        self._suspended = snap
        if for_save:
            return {"took_ms": _ms(t0), "bytes": stored, "memory_mb": snap.memory_mb, "from": was}
        # an idle pause's sleep goes on as the idle suspend's: inbound traffic wakes it as it woke the paused VM
        # (docs/wake-on-traffic.md). A pause or a suspend its owner or a rule asked for stays until its owner resumes
        # it, also the owner's suspend of an idle-paused VM (security review of 0c97781, finding 1)
        self._slept_idle = reason == "idle" and was == "paused" and self._auto_paused
        self._auto_paused = False
        self._warm_paused = False
        self._events_reopen = False
        self.state = "suspended"
        self._arm_traffic()
        took = _ms(t0)
        self.log.append("engine", "vm.suspended", {"reason": reason, "from": was, "took_ms": took, "bytes": stored,
                                                    "memory_mb": snap.memory_mb,
                                                    "wakes_on_traffic": self._traffic is not None})
        return {"state": self.state, "took_ms": took, "bytes": stored, "memory_mb": snap.memory_mb}

    def _wake_from_disk(self, why: str) -> dict[str, Any]:
        """Under self._lock: the VM again from the suspend snapshot, running, with the same network (its TAP stayed
        in the sandbox's namespace) and the guest's clock set. A restore that fails leaves the sandbox suspended and
        its files as they were (the engine's restore_suspended); once it returns the files are used up (the scratch
        disk is linked into the VM, which writes it now) and are removed."""
        assert self._suspended is not None
        t0 = time.perf_counter()
        spec = base.VMSpec(sandbox_id=self.sandbox_id, workdir=self.workdir, netns=self.netns, tap_name=self.tap)
        # the TAP held while suspended goes back to the VMM, which attaches it at the restore; what was held for the
        # guest goes to it once the VM runs (docs/wake-on-traffic.md)
        held = self._disarm_traffic()
        try:
            # the cap set by the engine before the VM runs again; when it cannot be, the restore raises before that and
            # the sandbox stays suspended (Engine.net_rate_limits, docs/net-rate.md)
            self._check_net_rate(self.net_rate_mbit)
            spec.net_rate_mbit = self.net_rate_mbit
            handle = self.engine.restore_suspended(self._suspended, spec)
        except Exception as e:
            self.log.append("engine", "vm.wake_failed", {"reason": why, "error": f"{type(e).__name__}: {e}",
                                                          **({"held_packets": len(held)} if held else {})})
            self._traffic_later()
            raise
        self.handle = handle
        self._suspended = None
        self._slept_idle = False
        shutil.rmtree(self.workdir / self.SUSPEND_DIR, ignore_errors=True)
        with self._usage_lock:
            self._cpu_last = None
        # the clock and the event stream first, while calls still get Suspended (the state is the gate, _vm_call): a
        # command must never run with the guest's clock still at the suspend (review of 8b02acf, finding F8)
        try:
            g = self._acquire()
            try:
                g.request("set_time", unix_ns=time.time_ns())
            finally:
                self._release(g)
        except Exception as e:  # noqa: BLE001 - it runs; the guest's clock may lag until it syncs itself
            self.log.append("engine", "guest.set_time_failed", {"error": f"{type(e).__name__}: {e}"})
        replayed = self._replay_traffic(held)
        self._start_guest_events()
        self.state = "running"
        self._last_busy = time.monotonic()
        took = _ms(t0)
        self.log.append("engine", "vm.resumed", {"reason": why, "from": "disk", "took_ms": took,
                                                  "engine_timings": handle.meta.get("timings"),
                                                  **({"held_packets": len(held), "replayed": replayed}
                                                     if held else {})})
        self._ca_check_soon()
        return {"state": self.state, "from": "disk", "took_ms": took}

    # -- saved for the host's maintenance, restored after (decision D20, 1 Dec 2026) ---------
    SAVE_FILE = "saved.json"
    SAVE_VERSION = 1
    SAVE_WAIT_MAX_S = 600.0
    BG_SAVE_BYTES = 64 * 1024           # of each output stream of a background command, kept in the saved state
    SAVED_BG_TEXT = ("the sandbox was saved for its host's maintenance: the command may still run in the sandbox, "
                     "but its output is no longer collected")

    def save(self, reason: str = "maintenance", wait_s: float = 30.0) -> dict[str, Any]:
        """The sandbox written to its host's disk before the host's sandredu_vmm is recreated or the host rebooted on
        purpose (decision D20, "Save and restore"): as a suspend writes it (Firecracker's full snapshot memory file and
        the scratch disk, in `suspended/`; a suspended one already is), and what this process holds that the VM does
        not in `saved.json` (mode 0600, removed by the restore): its owner, rules and settings, its secrets with their
        CA's key, its SSH host keys, its background commands, its usage and byte counts. Its network (namespace, TAP,
        port) and its event log stay where they are. This process then ends without destroying anything, and a new one
        takes it over after the maintenance (restore_saved): running ones run again, paused ones are paused, suspended
        ones stay suspended, with the same id, port, address, secrets and event log.

        From the start of the save, calls that need the VM get Saved (503: try again); those already running get up to
        `wait_s` to end, then the save goes on and they end. Background commands are not waited for: the save resets
        the guest's connections, so their output is no longer collected (status `lost`); the commands go on in the
        guest. Terminals and SSH sessions end. A sandbox with a volume attached, or with a volume change or a resize
        still under way after `wait_s`, is not saved (InvalidState) and nothing of it changes."""
        wait_s = min(max(0.0, float(wait_s)), self.SAVE_WAIT_MAX_S)
        with self._lock:
            if self.state == "saved":
                return {"state": "saved", "already": True}
            if self.state in ("new", "warm") or (self.state in ("running", "paused") and self._usage_t0 is None):
                # a warm VM is the pool's, made again after the maintenance: said so, after a claim that holds the
                # lock now (the agent asks every owner process, never judging from a status read: review of 1fdd3a0)
                return {"state": "warm", "saved": False}
            if self.state not in ("running", "paused", "suspended"):
                raise InvalidState(f"save in state {self.state}")
            if self.state != "suspended" and not getattr(self.engine, "suspends", False):
                raise InvalidState(f"engine {self.engine.name} cannot write a sandbox to disk")
            if self._volumes:
                raise InvalidState("a volume is attached: detach it before the host's maintenance (the sandbox is not "
                                   "saved)")
            with self._calls_lock:
                self._saving = True
        t0 = time.perf_counter()
        try:
            deadline = time.monotonic() + wait_s
            while True:
                with self._calls_lock:
                    busy = self._calls or self._guest_calls_in_flight()
                if not (busy or self._idle_holds) or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            with self._lock:
                if self._volumes or self._idle_holds:
                    raise InvalidState("a volume is attached, or a volume change or a resize is still under way: the "
                                       "sandbox is not saved")
                return self._save_now(reason, t0)
        finally:
            with self._calls_lock:
                self._saving = False

    def _save_now(self, reason: str, t0: float) -> dict[str, Any]:
        """Under self._lock: the save itself (save)."""
        if self.state not in ("running", "paused", "suspended"):
            raise InvalidState(f"save in state {self.state}")
        was, auto_paused, slept_idle = self.state, self._auto_paused, self._slept_idle
        with self._bg_cond:
            cut = [b for b in self._bg.values() if b.status == "running"]
            for b in cut:
                b.saved = True
        wrote: dict[str, Any] = {}
        if was in ("running", "paused"):
            try:
                wrote = self._suspend_now("save", for_save=True)
            except Exception:
                with self._bg_cond:
                    for b in cut:
                        b.saved = False
                raise
        # its VM is gone and its files are in suspended/ from here on: whatever fails below leaves it a suspended
        # sandbox, as after a suspend, with no saved state on disk (review of 1fdd3a0, finding 6)
        path = self.workdir / self.SAVE_FILE
        interceptor = self._interceptor()
        stopped = False
        try:
            self._close_streams(reason="the sandbox was saved for its host's maintenance")
            self._disarm_traffic()
            self._ca_stop.set()
            self._live_stop.set()
            with self._bg_cond:
                for b in cut:
                    b.status, b.error = "lost", self.SAVED_BG_TEXT
                    b.ended_at = b.ended_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self._bg_cond.notify_all()
            if self.egress is not None:
                # its last egress.bytes record first, then the totals that record said: the restored proxy goes on from
                # those, never from fewer (finding 7)
                self.egress.stop()
                stopped = True
            totals = self.egress.totals() if self.egress is not None else None
            usage = self.usage()
            saved_at = time.time()
            rec = self.log.append("engine", "vm.saved", {
                "reason": reason, "from": was, "took_ms": _ms(t0), "background_cut": len(cut),
                **{k: wrote[k] for k in ("bytes", "memory_mb") if k in wrote}})
            state = self._saved_state(was, auto_paused, slept_idle, totals, usage, saved_at, rec)
            self._write_private(path, json.dumps(state).encode())
        except Exception as e:
            for leftover in (path, path.with_name(f".{path.name}.tmp")):      # its secrets never stay behind
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass
            self.state = "suspended"
            self._slept_idle = slept_idle and was == "suspended"
            if stopped:
                totals_then = self.egress.totals()
                self._start_egress()
                if self.egress is not None:
                    self.egress.carry_totals(totals_then["bytes_up"], totals_then["bytes_down"])
                    self.egress.set_interceptor(interceptor)
            if interceptor is not None:
                self._start_ca_check()                     # a look of its own: the one the save stopped ends
            if self._live_log:
                self._live_log_on(self._live_log)         # a look of its own: the one the save stopped ends (finding 8)
            self._arm_traffic()
            try:
                self.log.append("engine", "vm.save_failed", {"error": f"{type(e).__name__}: {e}"[:300]})
            except Exception:  # noqa: BLE001 - the failure itself is the answer
                pass
            raise
        self.log.close()
        self.state = "saved"
        return {"state": "saved", "from": was, "took_ms": _ms(t0), "log_seq": rec["seq"],
                **{k: wrote[k] for k in ("bytes", "memory_mb") if k in wrote}}

    @staticmethod
    def _write_private(path: pathlib.Path, data: bytes) -> None:
        """`data` at `path`, mode 0600 from its first byte, on disk (fsync) before it is renamed into place."""
        tmp = path.with_name(f".{path.name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]     # a write may take less than it is given
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _saved_state(self, was: str, auto_paused: bool, slept_idle: bool, totals: Optional[dict[str, int]],
                     usage: dict[str, Any], saved_at: float, rec: dict[str, Any]) -> dict[str, Any]:
        interceptor = self._interceptor()
        with self._bg_cond:
            background = [b.to_saved(self.BG_SAVE_BYTES) for b in self._bg.values()]
        with self._streams_lock:
            ended = {"at": dict(self._ended_at), "ids": dict(self._ended_ids)}
        with self._nic_lock:
            nic = {"last": list(self._nic_last), "offset": list(self._nic_offset), "base": list(self._nic_base)}
        counts = self._direct_counts.snapshot()
        return {
            "version": self.SAVE_VERSION, "sandbox_id": self.sandbox_id, "saved_at": saved_at, "was": was,
            "auto_paused": auto_paused, "slept_idle": slept_idle,
            "owner": self.owner, "claim_env": getattr(self, "_claim_env", None), "rules": self.rules.spec,
            "idle_pause_s": self.idle_pause_s, "net_rate_mbit": self.net_rate_mbit, "egress_own": self.egress_own,
            "egress_totals": totals,
            # in this file only for the maintenance: removed by the restore, as the whole directory by a delete
            "secrets": self._secrets, "placeholders": getattr(self, "_placeholders", {}),
            "ca": ({"key_pem": interceptor.authority.key_pem().decode(), "cert_pem": interceptor.authority.pem.decode()}
                   if interceptor is not None else None),
            "ssh": {"fps": sorted(self._ssh_fps), "host_pairs": self._ssh_host_pairs},
            "ended": ended, "nic": nic,
            "guest_events": {"bytes": self._ge_bytes, "dropped_total": self._ge_dropped_total},
            "usage": {"since_wall": self._usage_wall0, "wall_seconds": usage.get("wall_seconds"),
                      "paused_seconds": usage.get("paused_seconds"),
                      "suspended_seconds": usage.get("suspended_seconds"), "cpu_seconds": usage.get("cpu_seconds")},
            "background": background, "timings": self.timings, "live_log": self._live_log,
            "log": {"seq": rec["seq"], "h": rec["h"]},
            # the direct calls' counters (docs/direct-pause-resume.md, section 9): the restored process numbers on
            # from them, in the same log. A direct pause is not kept: restored, it is a hard pause (`restored`)
            "direct": {"n_taken": counts["direct_n_taken"], "n_written": counts["direct_n_written"],
                       "counted": self._direct_counted},
        }

    def restore_saved(self) -> dict[str, Any]:
        """A sandbox saved for its host's maintenance (save) taken over by this new owner process, once its host's vmm
        was recreated or the host rebooted: the state saved.json holds, its egress proxy (with its byte totals), its
        secrets with the same CA; then, when it was running or paused, its VM again from the files in suspended/ (the
        same TAP, the guest's clock set), paused again when it was paused. A suspended one stays suspended (and held
        for inbound traffic as before). A VM that cannot be restored leaves it suspended with its files kept
        (`restored.error` in its status): a resume or its next command tries again. Raises, with nothing changed and
        the files kept, when the saved state cannot be read."""
        from sandredu.shim import secrets as sec

        with self._lock:
            if self.state != "new":
                raise InvalidState(f"restore in state {self.state}")
            path = self.workdir / self.SAVE_FILE
            st = json.loads(path.read_text())
            if st.get("version") != self.SAVE_VERSION or st.get("sandbox_id") != self.sandbox_id:
                raise InvalidState("its saved state is not this sandbox's, or of a version this code does not know")
            t0 = time.perf_counter()
            gap = max(0.0, time.time() - float(st["saved_at"]))
            # its VM wakes from its own suspended/; its base stays the snapshot it was started from when the agent could
            # give that (later suspends and snapshots link its root filesystem: review of 1fdd3a0, finding 8)
            self._suspended = base.load_snapshot(self.workdir / self.SUSPEND_DIR)
            self.owner = dict(st.get("owner") or {})
            self._claim_env = dict(st.get("claim_env") or {})
            self.rules = RuleSet(st.get("rules") or [])
            self.idle_pause_s = int(st.get("idle_pause_s") or 0)
            self.net_rate_mbit = base.net_rate_mbit(st.get("net_rate_mbit"))
            if st.get("egress_own") is not None:
                self.egress_own = list(st["egress_own"])
            self._placeholders = dict(st.get("placeholders") or {})
            ssh = st.get("ssh") or {}
            self._ssh_fps = set(ssh.get("fps") or [])
            self._ssh_host_pairs = list(ssh.get("host_pairs") or [])
            ended = st.get("ended") or {}
            self._ended_at = {str(k): float(v) for k, v in (ended.get("at") or {}).items()}
            self._ended_ids = {str(k): float(v) for k, v in (ended.get("ids") or {}).items()}
            ge = st.get("guest_events") or {}
            self._ge_bytes = int(ge.get("bytes") or 0)
            self._ge_dropped_total = int(ge.get("dropped_total") or 0)
            nic = st.get("nic") or {}
            self._nic_last = tuple(int(x) for x in nic.get("last") or (0, 0))
            self._nic_offset = [int(x) for x in nic.get("offset") or (0, 0)]
            self._nic_base = tuple(int(x) for x in nic.get("base") or (0, 0))
            self.timings = dict(st.get("timings") or {})
            direct = st.get("direct") or {}
            self._direct_counts.restore(int(direct.get("n_taken") or 0), int(direct.get("n_written") or 0))
            self._direct_counted = bool(direct.get("counted"))
            self._bg = {str(b["id"]): _Background.from_saved(b) for b in st.get("background") or []}
            # usage: what it had used, and the time it was saved as paused and suspended time (its vCPUs ran nothing
            # and its VM held no memory); its tap0 may be new (a reboot), which _nic_totals counts on from its offset
            u = st.get("usage") or {}
            cpu = u.get("cpu_seconds")
            self._usage_wall0 = u.get("since_wall")
            self._usage_t0 = time.monotonic() - float(u.get("wall_seconds") or 0) - gap
            self._cpu_done, self._cpu_banked = float(cpu or 0.0), cpu is not None
            self._cpu0, self._cpu_last = (0.0 if cpu is not None else None), None
            self.state = "suspended"                   # paused and suspended from now (the setter counts)
            with self._usage_lock:
                self._paused_s = float(u.get("paused_seconds") or 0) + gap
                self._suspended_s = float(u.get("suspended_seconds") or 0) + gap
            self._start_egress()
            if self.egress is not None and st.get("egress_totals"):
                self.egress.carry_totals(int(st["egress_totals"].get("bytes_up") or 0),
                                         int(st["egress_totals"].get("bytes_down") or 0))
            if st.get("live_log"):
                self._live_log_on(st["live_log"])            # its log in day parts again (P39)
            if st.get("secrets") and self.egress is not None:
                ca = st.get("ca") or {}
                interceptor = sec.Interceptor(st["secrets"], self.workdir,
                                              ca=(ca["key_pem"].encode(), ca["cert_pem"].encode()) if ca else None)
                self.egress.set_interceptor(interceptor)
                self._secrets = st["secrets"]
                self._start_ca_check()
            was = st.get("was")
            log = st.get("log") or {}
            outcome: dict[str, Any] = {"from": was, "gap_s": round(gap, 1), "saved_at": _utc(float(st["saved_at"]))}
            if log.get("seq") and self.log.last_seq < int(log["seq"]):
                # a log that ends before the save's own record: not the one the save closed
                outcome["log_behind"] = {"saved_seq": log["seq"], "found_seq": self.log.last_seq}
            self.log.append("engine", "sandbox.restoring", dict(outcome))
            if was in ("running", "paused"):
                try:
                    self._wake_from_disk("restore after the host's maintenance")
                    if was == "paused":
                        self.engine.pause(self.handle)
                        self.state = "paused"
                        self._auto_paused = bool(st.get("auto_paused"))
                        self.log.append("engine", "vm.paused", {"reason": "idle" if self._auto_paused else "restored"})
                    outcome["woke"] = True
                except Exception as e:  # noqa: BLE001 - it stays suspended, its files kept; a resume tries again
                    outcome.update({"woke": False, "error": f"{type(e).__name__}: {e}"[:500]})
            else:
                self._slept_idle = bool(st.get("slept_idle"))
                self._arm_traffic()
            if self.idle_pause_s and not getattr(self, "_idle_thread", None):
                self._idle_thread = threading.Thread(target=self._idle_loop, daemon=True, name="idle")
                self._idle_thread.start()
            path.unlink()                              # its secrets and the CA's key leave the disk
            outcome["took_ms"] = _ms(t0)
            self._restored = outcome
            self.log.append("engine", "sandbox.restored", dict(outcome))
            return {"state": self.state, **outcome}

    # -- inbound traffic wakes a sandbox idle pause put to sleep, also once suspended (docs/wake-on-traffic.md) -------
    # a wake asked for and not come by then (no room on the host, the conductor down): the TAP let go, what it held
    # dropped; and held again this much later (meanwhile traffic is refused as without the hold)
    TRAFFIC_HOLD_S = 20.0
    TRAFFIC_BACKOFF_S = 60.0

    def _wake_file(self) -> pathlib.Path:
        """The wake request the agent looks for (AgentManager.traffic_wakes): <sandboxes dir>/.wake/<id>, a directory
        that holds only the requests waiting, so the agent's frequent look reads no more than those."""
        return self.workdir.parent / ".wake" / self.sandbox_id

    def _arm_traffic(self) -> None:
        """Under self._lock: the TAP of a suspended sandbox idle pause put to sleep held by this process
        (traffic.TrafficWatch), so that inbound traffic asks for its wake (_on_traffic)."""
        if not (self.wake_on_traffic and self._slept_idle and self.state == "suspended" and self.netns and self.tap):
            return
        with self._traffic_lock:
            if self._traffic is not None:
                return
            self._traffic_token += 1
            token = self._traffic_token
            self._traffic_asked = None
            w = traffic.TrafficWatch(self.netns, self.tap, lambda info: self._on_traffic(token, info),
                                     own_flows=self._guest_flows())
            self._traffic = w
        try:
            w.start()
        except Exception as e:  # noqa: BLE001 - it stays suspended; traffic is refused as without the hold
            with self._traffic_lock:
                if self._traffic is w:
                    self._traffic = None
            w.release()
            self.log.append("engine", "vm.traffic_hold_failed", {"error": f"{type(e).__name__}: {e}"})

    def _guest_flows(self) -> set[tuple[bytes, int, int]]:
        """The guest's connections through the egress proxy now (it opens none while suspended)."""
        try:
            return self.egress.guest_flows() if self.egress is not None else set()
        except Exception:  # noqa: BLE001 - without them the proxy's own traffic wakes it, as it wakes a paused one
            return set()

    def _disarm_traffic(self) -> list[bytes]:
        """Under self._lock: the TAP let go (a wake, a destroy, a wake that did not come), and the wake request
        removed. Returns what it held for the guest."""
        with self._traffic_lock:
            w, self._traffic = self._traffic, None
            self._traffic_token += 1            # timers and callbacks of this hold do nothing from now
            self._traffic_asked = None
        # outside _traffic_lock: the hold's thread may be in _on_traffic, which takes it, and release() waits for it
        held = w.release() if w is not None else []
        try:
            self._wake_file().unlink(missing_ok=True)
        except OSError:
            pass
        return held

    def _on_traffic(self, token: int, info: dict[str, Any]) -> None:
        """From the hold's thread, on the first IPv4 frame for the guest: a wake asked for. Never takes self._lock (a
        wake holds it while it lets the TAP go, which waits for this thread)."""
        err = None
        with self._traffic_lock:
            if token != self._traffic_token or self._traffic_asked is not None:
                return
            self._traffic_asked = time.monotonic()
            # the fallback first: whatever fails below, the TAP is let go after TRAFFIC_HOLD_S (security review of
            # 0c97781, finding 4b)
            try:
                t = threading.Timer(self.TRAFFIC_HOLD_S, self._traffic_unanswered, args=(token,))
                t.daemon = True
                t.start()
            except RuntimeError as e:
                err = f"{type(e).__name__}: {e}"
            # written under this lock: letting go takes it before it removes the request, so a request is never
            # written after its hold was let go (finding 4a)
            try:
                f = self._wake_file()
                f.parent.mkdir(mode=0o700, exist_ok=True)
                tmp = f.with_name(f".{f.name}.tmp")           # not a sandbox id: the agent skips it
                tmp.write_text(json.dumps({"reason": "inbound traffic", "at": time.time()}))
                os.replace(tmp, f)
            except OSError as e:
                err = f"{type(e).__name__}: {e}"
        try:
            self.log.append("engine", "vm.wake_requested", {"reason": "inbound traffic", **info,
                                                             **({"error": err} if err else {})})
        except Exception:  # noqa: BLE001 - the request is out; the event log may be full
            pass

    def _traffic_unanswered(self, token: int) -> None:
        """TRAFFIC_HOLD_S after a wake was asked for, if it has not come: the TAP let go (held frames dropped), and
        held again after TRAFFIC_BACKOFF_S."""
        with self._lock:
            with self._traffic_lock:
                if token != self._traffic_token or self._traffic_asked is None or self.state != "suspended":
                    return
                waited = time.monotonic() - self._traffic_asked
            held = self._disarm_traffic()
            self.log.append("engine", "vm.wake_unanswered", {"waited_s": round(waited, 1), "held_packets": len(held)})
            self._traffic_later()

    def _traffic_later(self) -> None:
        """The TAP held again after TRAFFIC_BACKOFF_S (a wake that did not come, a restore that failed), unless
        something else held or let go of it meanwhile."""
        if not (self.wake_on_traffic and self._slept_idle):
            return
        with self._traffic_lock:
            token = self._traffic_token
        t = threading.Timer(self.TRAFFIC_BACKOFF_S, self._rearm_traffic, args=(token,))
        t.daemon = True
        t.start()

    def _rearm_traffic(self, token: int) -> None:
        with self._lock:
            with self._traffic_lock:
                if token != self._traffic_token:
                    return
            self._arm_traffic()

    def _replay_traffic(self, held: list[bytes]) -> int:
        """What was held for the guest while it was suspended, sent into its TAP now that its VMM holds it again."""
        if not held or not self.netns or not self.tap:
            return 0
        try:
            return traffic.replay(self.netns, self.tap, held)
        except Exception as e:  # noqa: BLE001 - its senders send it again (TCP); the wake goes on
            self.log.append("engine", "vm.traffic_replay_failed", {"error": f"{type(e).__name__}: {e}",
                                                                     "held_packets": len(held)})
            return 0

    def _ended_file(self) -> pathlib.Path:
        """The delete request the agent looks for (AgentManager.ended_sandboxes): <sandboxes dir>/.ended/<id>, a
        directory that holds only the requests waiting, as .wake does for wakes."""
        return self.workdir.parent / ".ended" / self.sandbox_id

    def _end_itself(self, reason: str) -> None:
        """A rule's kill or the egress proxy's: this process ends the VM itself (destroy), then leaves the request for
        the sandbox's delete (_ended_file). The agent hands it to the conductor, which deletes the sandbox as the API's
        delete does once this process says destroyed: its vCPUs, memory and slot unbooked, its row deleted, its event
        log archived (a listed project's to the long retention). Before, such a sandbox stayed running in the database,
        and booked, until it expired (up to 30 days; measured in the test stack, 2026-11-30). This process keeps
        answering until that delete, so the agent's destroy still gets the last usage. With the jailer (the Kolla
        default) its control socket survives the kill, so an agent restart attaches to it again and the request is
        still honoured. Where the engine's destroy removes the sandbox's directory, control socket included
        (Firecracker without the jailer, Cloud Hypervisor, QEMU), the agent reaches this process only over the
        connections it holds (review of 8d6b16a); if it loses them (an agent restart), or this process dies, before
        that delete, the sandbox ends as for an owner process gone: the row in error, unbooked, deleted when it
        expires (review of e0181a5)."""
        self.destroy(reason=reason)
        try:
            f = self._ended_file()
            f.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = f.with_name(f".{f.name}.tmp")           # not a sandbox id: the agent skips it
            tmp.write_text(json.dumps({"reason": reason, "at": time.time()}))
            os.replace(tmp, f)
        except OSError:
            pass                                          # deleted when it expires, as before

    def destroy(self, reason: str = "api") -> dict[str, Any]:
        with self._lock:
            if self.state == "saved":
                # saved for the host's maintenance (Shim.save): its files are the restore's; a delete meanwhile is the
                # agent's, which removes them with the sandbox's directory (ShimSupervisor.destroy)
                return {"state": self.state}
            if self.state == "destroyed":
                # destroyed here before (a rule's kill, the egress proxy's): the agent's destroy still gets the last
                # usage, so its final notification goes out (review of 8ce49a0)
                return {"state": self.state, **({"usage": self._usage_final} if self._usage_final else {})}
            self._destroy_reason = reason
            self._ca_stop.set()
            self._live_stop.set()
            self._disarm_traffic()
            self._close_streams()
            final = self.usage()                 # while the VM still runs: its CPU time is read from its process
            if final:
                with self._usage_lock:
                    self._usage_end = time.monotonic()
                self._usage_final = final
            self._drop_guests()
            if self._event_guest is not None:
                self._event_guest.close()
            if self.egress is not None:
                self.egress.stop()
            self._direct_stop()
            self._prebound_drop()
            if self.handle is not None or self.state == "suspended":
                # keep the event log: move it next to the workdir before the engine removes the directory
                self.log.append("engine", "vm.destroyed", {
                    "reason": reason, **({"suspended": True} if self.handle is None else {}),
                    # the direct calls' final counters, which the front service's reconcile closes on (section 9)
                    **(self._direct_counts.snapshot() if self._direct_counted else {})})
                self.log.close()
                try:
                    eventlog.move_log(self.workdir / "events.jsonl", eventlog.archive_path(self.workdir.parent,
                                                                                           self.sandbox_id))
                except OSError:
                    pass
                if self.handle is not None:
                    self.engine.destroy(self.handle)
                else:
                    # suspended: its VM ended with the suspend; one that a failed wake left running goes too (no
                    # handle names it, so nothing else would: the skeptic's check of finding F3); then its memory and
                    # disk files (the agent removes the whole directory as well)
                    try:
                        from sandredu.vmm.server import kill_leftovers
                        kill_leftovers(self.sandbox_id)
                    except Exception:  # noqa: BLE001
                        pass
                    shutil.rmtree(self.workdir / self.SUSPEND_DIR, ignore_errors=True)
                    self._suspended = None
            self.state = "destroyed"
            # the sandbox's last usage rides on this answer (decision D14): no call of its own, which a slow or
            # stuck owner process would have made every destroy wait for
            return {"state": self.state, **({"usage": final} if final else {})}

    def _memory_mb_now(self) -> int:
        """The VM's memory now: the size a resize reached (engines record it in the handle's meta), else the size it
        started at."""
        meta = (self.handle.meta if self.handle is not None else None) or {}
        size = meta.get("size") or {}
        return int(size.get("memory_mb") or meta.get("memory_mb") or getattr(self.snapshot, "memory_mb", 0) or 0)

    def status(self) -> dict[str, Any]:
        st = {"sandbox_id": self.sandbox_id, "state": self.state, "owner": self.owner,
              "timings": dict(self.timings), "events": self.log.last_seq if self.state != "destroyed" else None,
              "shim_pid": os.getpid(),
              # it takes the deny list's exception for its new subnet right after a move onto a network of the
              # owner's (set_egress_own) and `net` at its claim: the agent moves only such a VM, since an owner process
              # from before would keep the exception on the sandbox network
              "net_at_move": True,
              # its bandwidth cap (docs/net-rate.md); the key itself tells the agent this owner process applies caps
              "net_rate_mbit": self.net_rate_mbit,
              # the direct command endpoint's port, 0 without one (docs/direct.md): the agent stops one the setting
              # no longer names
              "direct_port": self.direct.port if self.direct is not None else 0}
        with self._lease_lock:
            # direct pause and resume (docs/direct-pause-resume.md, 7.8): the same facts a lease answer carries, the
            # token's operations, and whether a lease holds now; never the token
            facts = self._direct_facts()
            lease = self._lease
            facts["lease"] = bool(lease is not None and self._direct_mono() < lease["until"]
                                  and not self._direct_revoked)
        facts["ops"] = list(self.direct.ops) if self.direct is not None else []
        st["direct_state"] = facts
        if self.handle is not None and self.state != "destroyed":
            st["vm"] = self.engine.stats(self.handle)
            # the VM's memory now, which a suspend writes to the host's disk ([agent] idle_suspend_s checks room for it)
            st["memory_mb"] = self._memory_mb_now()
        if self._suspended is not None:
            st["suspended"] = {"memory_mb": self._suspended.memory_mb, "vcpus": self._suspended.vcpus}
        if self._restored is not None:
            st["restored"] = dict(self._restored)       # how its restore after the host's maintenance went (D20)
        if self.state == "suspended":
            # inbound traffic wakes it (docs/wake-on-traffic.md); the conductor's traffic_wake checks wake_requested
            st["wakes_on_traffic"] = self._traffic is not None
            if self._traffic_asked is not None:
                st["wake_requested"] = True
        paused_at = self._paused_at
        if self.state == "paused" and paused_at is not None:
            # how long it has been paused now, by whoever paused it ([agent] idle_suspend_s reads it). Rounded down:
            # the conductor hands it back as the idle suspend's floor (if_paused_s), checked here a moment later, so it
            # is never more than it has been (round() said 700.1 at 700.06 s, and that check refused the suspend)
            st["paused_s"] = math.floor((time.monotonic() - paused_at) * 10) / 10
        return st

    def events(self, since_seq: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        return self.log.read(since_seq=since_seq, limit=limit)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()

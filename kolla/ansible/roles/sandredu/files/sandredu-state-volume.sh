#!/bin/bash
# sandredu-state-volume: the host's sandbox files (/var/lib/sandredu) on a filesystem whose copies share their blocks.
# See docs/admin/shared-disks.md. Run as root on the host, never in a container.
#
#   status             what the state directory is on now, and whether copies there share their blocks (changes nothing)
#   check SIZE_GB      whether a migrate to that size can work here, before anything is stopped (changes nothing)
#   create SIZE_GB     a new volume for a host whose state directory is empty (a new host)
#   migrate SIZE_GB    the same for a host with sandboxes' files: copied to the volume and compared, then switched. Its
#                      sandboxes must have been saved and the services stopped first; the old files stay in <state>.old
#   undo               back to a plain directory with the files as they are now (services stopped); the volume's file stays
#   up                 mount it (the systemd unit's own command, at every boot; nothing to do when it is mounted)
#
# The volume is one file (<state>.xfs) with an XFS filesystem in it, mounted at the state directory. All of its size is
# taken from the host's disk when it is made, so sandboxes can never fill that disk past it, and a host whose disk is
# full can never fail a write inside it. It needs no spare disk or partition.
#
# While create, migrate or undo runs, systemd refuses to start sandredu's containers (hold), and the switch itself
# ignores signals: a lost ssh session or a Ctrl-C ends it before the switch, with nothing changed, or after it. A power
# loss at any moment leaves either the old files or the whole volume in use, or containers that do not start.
set -euo pipefail
STATE=${SANDREDU_STATE:-/var/lib/sandredu}
IMAGE=${SANDREDU_STATE_IMAGE:-$STATE.xfs}
OLD=$STATE.old
SELF=/usr/local/sbin/sandredu-state-volume
UNITS=${SANDREDU_STATE_UNITS:-"kolla-sandredu_vmm-container.service kolla-sandredu_agent-container.service"}
UNIT=sandredu-state-volume.service
KEEP_FREE_GB=${SANDREDU_STATE_KEEP_FREE_GB:-20}      # what the host's own disk keeps free beside the volume
COPY_MBPS=${SANDREDU_STATE_COPY_MBPS:-60}            # migrate and undo write at most this much a second (0: no limit)
COPY=sandredu-state-volume-copy.scope                # the copying and comparing, in a cgroup of its own
PART="" NEW="" MADE="" BACK=""                       # what this run made and has not switched to: removed when it ends

say() { echo "sandredu-state-volume: $*"; }
die() { echo "sandredu-state-volume: $*" >&2; exit 1; }
mounted() { mountpoint -q "$STATE"; }
image_mounted() { mounted && [[ "$(losetup -nO BACK-FILE "$(findmnt -no SOURCE "$STATE")" 2>/dev/null)" == "$IMAGE" ]]; }
empty() { [[ -z "$(ls -A "$1")" ]]; }

shares() {   # shares DIR: whether a copy in DIR shares its blocks (tried, nothing left)
  local d; d=$(mktemp -d "$1/.shares.XXXXXX") || return 1
  head -c 4096 /dev/urandom > "$d/a"
  if cp --reflink=always "$d/a" "$d/b" 2>/dev/null; then rm -rf "$d"; return 0; fi
  rm -rf "$d"; return 1
}

in_use() {   # a mount inside the state directory, or a process with one of its files open, mapped or as its directory.
             # By device and inode, not by path: a jailed VM's files have the paths of its jail (/scratch.ext4). The
             # list first and the processes after it: together, the walk's own open directories were found
  local found list
  found=$(findmnt -rno TARGET | grep "^$STATE/" | head -3) || true
  [[ -n "$found" ]] && { echo "$found"; return 0; }
  list=$(mktemp /run/sandredu-state-volume.XXXXXX)
  find "$STATE" -printf '%D:%i\n' | sort -u > "$list"
  found=$(find /proc/[0-9]*/{fd,map_files,cwd,root} -maxdepth 1 -type l -print0 2>/dev/null \
          | xargs -0r stat -L -c '%d:%i %n' 2>/dev/null | sort -k1,1 | join -o 2.2 "$list" - | head -3) || true
  rm -f "$list"
  [[ -n "$found" ]] && { echo "$found"; return 0; }
  return 1
}

stopped() {
  local u busy
  for u in $UNITS; do
    systemctl is-active --quiet "$u" && die "$u is running: save the host's sandboxes and stop it first (docs/admin/shared-disks.md)"
  done
  if busy=$(in_use); then die "the state directory is in use: $busy"; fi
}

hold() {     # no start of sandredu's containers (a deploy, podman's own restart) until this run ends
  local u
  for u in $UNITS; do
    mkdir -p "/run/systemd/system/$u.d"
    printf '[Unit]\n# sandredu-state-volume %s runs (or was killed: run it again, or remove this file)\nAssertPathExists=!/\n' \
      "$1" > "/run/systemd/system/$u.d/state-volume-busy.conf"
  done
  systemctl daemon-reload
}

stop_copy() {   # a signal to this run alone leaves its copy running, and a flush to the disk (sync) ends when it ends:
                # until then the new volume cannot be unmounted, and its space would stay taken
  systemctl kill -s KILL "$COPY" 2>/dev/null
  ! systemctl is-active -q "$COPY" || say "waiting for the copy's last writes"
  while systemctl is-active -q "$COPY"; do sleep 0.5; done
}

finish() {   # at the end of a create, migrate or undo, however it ends: what it made and did not switch to goes
  trap '' INT HUP TERM PIPE
  set +e                                             # whatever fails here, the rest of it is still done
  [[ -z "$NEW$BACK" ]] || stop_copy
  if [[ -n "$NEW" ]]; then ! mountpoint -q "$NEW" || detach "$NEW"; rmdir "$NEW"; fi
  [[ -z "$PART" ]] || rm -f "$PART"
  [[ -z "$MADE" ]] || rm -f "$IMAGE"
  [[ -z "$BACK" ]] || rm -rf "$BACK"
  release
}

release() {  # the containers may start again
  local u
  for u in $UNITS; do
    rm -f "/run/systemd/system/$u.d/state-volume-busy.conf"
    rmdir "/run/systemd/system/$u.d" 2>/dev/null || true
  done
  systemctl daemon-reload
}

alone() {    # one run at a time
  [[ $EUID -eq 0 ]] || die "run it as root"
  exec 9> /run/sandredu-state-volume.lock
  flock -n 9 || die "another create, migrate or undo runs, or the last writes of one that was killed: try again in a minute"
}

there_already() {   # mounted: nothing to do but to end what a run that was killed after its switch still held
  compgen -G "/run/systemd/system/*.d/state-volume-busy.conf" > /dev/null && { alone; release; }
  say "there already"
  exit 0
}

leftovers() {   # where a migrate that was killed copied to: while mounted it keeps the space of a volume removed by hand
  local d
  for d in "$(dirname "$STATE")"/.sandredu-new.*; do
    [[ -d "$d" ]] || continue
    ! mountpoint -q "$d" || detach "$d"
    rmdir "$d"
  done
}

begin() {    # begin COMMAND: root, one run at a time, the containers held, and whatever it leaves removed at its end
  alone
  trap finish EXIT
  hold "$1"
  stopped
  leftovers
}

size_ok() { [[ "${1:-}" =~ ^[0-9]+$ ]] && (( $1 >= ${SANDREDU_STATE_MIN_GB:-20} )) || die "give the volume's size in GiB, ${SANDREDU_STATE_MIN_GB:-20} or more"; }

used() {     # used DU_OPTIONS: what the files take. Files that go while it looks are no error (a check on a live host)
  { du -s "$@" "$STATE" 2>/dev/null || true; } | cut -f1 | tr -d GM
}

fits() {     # fits SIZE_GB: a volume of that size can be made here, and holds the files there are
  size_ok "${1:-}"
  command -v mkfs.xfs >/dev/null || die "mkfs.xfs is missing: install xfsprogs"
  [[ ! -e "$IMAGE" ]] || die "$IMAGE is there already: look at it, and remove it by hand if it is not needed"
  local gb; gb=$(used -BG)
  (( gb * 5 / 4 < $1 )) || die "the files take $gb GiB: a volume of $1 GiB is too small for them"
  room "$1"
}

room() {     # room SIZE_GB: the host's disk can give that much and keep KEEP_FREE_GB
  local free; free=$(df -B1G --output=avail "$(dirname "$IMAGE")" | tail -1 | tr -d ' ')
  (( free >= $1 + KEEP_FREE_GB )) || die "the disk of $IMAGE has $free GiB free; $1 GiB for this and $KEEP_FREE_GB GiB to keep do not fit"
}

not_a_mount() {
  ! mounted || die "$STATE is a mount of its own: give its filesystem reflinks instead (docs/admin/shared-disks.md)"
  [[ ! -e "$OLD" ]] || die "$OLD is there from an earlier migrate: look at it first"
}

make_image() {   # the file, all its space taken, and the filesystem; -K: no discard, which would give the space back
  PART=$IMAGE.part
  rm -f "$PART"
  (umask 077; fallocate -l "${1}GiB" "$PART")
  mkfs.xfs -q -K -L sandredu -m reflink=1 "$PART"
  sync "$PART"
  MADE=1
  mv "$PART" "$IMAGE"
  PART=""
  sync -f "$IMAGE"
}

attach() {   # attach DIR: the image's filesystem mounted at DIR. Direct I/O on the file: one page cache, not two.
             # No discard: an fstrim would give the volume's space back to the host's disk, and others would take it.
             # allocsize: a file with holes takes what is in it (XFS' own choice left 7% more in a snapshot's disk)
  local dev; dev=$(losetup -nO NAME -j "$IMAGE" | head -1 | tr -d ' ')
  [[ -n "$dev" ]] || dev=$(losetup --find --show --direct-io=on "$IMAGE")
  echo 0 > "/sys/class/block/${dev#/dev/}/queue/discard_max_bytes"
  mount -t xfs -o noatime,allocsize=4k "$dev" "$1" || { losetup -d "$dev"; return 1; }
}

detach() {   # detach DIR
  local dev; dev=$(findmnt -no SOURCE "$1")
  umount "$1" && losetup -d "$dev"
}

install_units() {   # mounted at every boot before the containers, which never start on the bare directory. Wants, not
                    # Requires: a restart of this unit must not restart the parent of the running VMs
  [[ "$(readlink -f "$0")" == "$SELF" ]] || install -m 0755 "$0" "$SELF"
  cat > "/etc/systemd/system/$UNIT" <<UNITFILE
[Unit]
Description=The sandboxes' files on a volume whose copies share their blocks ($IMAGE)
RequiresMountsFor=$(dirname "$IMAGE") $(dirname "$STATE")
Before=$UNITS

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=SANDREDU_STATE=$STATE SANDREDU_STATE_IMAGE=$IMAGE
ExecStart=$SELF up

[Install]
WantedBy=multi-user.target
UNITFILE
  local u
  for u in $UNITS; do
    mkdir -p "/etc/systemd/system/$u.d"
    # after the mount as well: at a shutdown the services stop before it is unmounted
    printf '[Unit]\nWants=%s\nAfter=%s %s\nAssertPathIsMountPoint=%s\n' "$UNIT" "$UNIT" \
      "$(systemd-escape -p --suffix=mount "$STATE")" "$STATE" > "/etc/systemd/system/$u.d/state-volume.conf"
  done
  systemctl daemon-reload
  systemctl enable -q "$UNIT"
  # on the disk before the files move: after a power loss an empty drop-in would guard nothing, and the containers would
  # start on the bare directory
  sync -f "/etc/systemd/system/$UNIT"
  sync -f "$SELF"
}

ours() {     # whether the state directory holds sandredu's files, and not something left under the mount by chance
  [[ -d "$STATE/sandboxes" || -d "$STATE/snapshots" || -d "$STATE/templates" ]]
}

start_unit() { systemctl restart "$UNIT" && systemctl is-enabled -q "$UNIT" && image_mounted; }

remove_units() {
  local u
  for u in $UNITS; do
    rm -f "/etc/systemd/system/$u.d/state-volume.conf"
    rmdir "/etc/systemd/system/$u.d" 2>/dev/null || true
  done
  systemctl disable -q "$UNIT" 2>/dev/null || true
  systemctl stop "$UNIT" 2>/dev/null || true
  rm -f "/etc/systemd/system/$UNIT"
  systemctl daemon-reload
  sync -f /etc/systemd/system
}

manifest() {   # every entry: kind, mode, owner, links, size (files), link target or device, name; then "complete"
  (cd "$1" && find . -mindepth 1 \( -type f -printf 'f %m %U:%G %n %s %P\n' \) -o \( -type l -printf 'l %l %P\n' \) \
     -o \( \( -type b -o -type c \) -exec stat -c '%F %a %u:%g %t:%T %n' {} \; \) -o -printf '%y %m %U:%G %P\n' \
     | sort && echo complete)
}

sums() {       # every file's digest and name; then "complete", so that a file neither side could read is no match
  (cd "$1" && find . -type f -print0 | sort -z | xargs -0r b2sum && echo complete)
}

copied() {     # copied FROM TO: every entry the same, and every file's bytes
  local what from to
  from=$(mktemp /run/sandredu-state-volume.XXXXXX); to=$(mktemp /run/sandredu-state-volume.XXXXXX)
  for what in manifest sums; do
    "$what" "$1" > "$from" & "$what" "$2" > "$to" || true
    wait $! || true
    if [[ "$(tail -n 1 "$from")" != complete ]] || ! diff "$from" "$to" > /dev/null; then
      echo "differs ($what):"; diff "$from" "$to" | head -5
      rm -f "$from" "$to"; return 1
    fi
  done
  rm -f "$from" "$to"
}

copy_all() {   # copy_all FROM TO: with links, owners, times and holes as they are, then compared; at COPY_MBPS, as the
               # host's other programs (its podman checks among them) wait for the same disk
  local limit=()
  (( COPY_MBPS == 0 )) || limit=(-p "IOWriteBandwidthMax=$(dirname "$IMAGE") ${COPY_MBPS}M"
                                 -p "IOReadBandwidthMax=$(dirname "$IMAGE") $(( COPY_MBPS * 4 ))M")
  systemd-run --quiet --collect --scope --unit="$COPY" "${limit[@]}" \
    bash "$(readlink -f "$0")" copy-and-compare "$1" "$2" || die "the copy in $2 is not the same; nothing was switched"
}

case "${1:-}" in
status)
  echo "state directory: $STATE"
  echo "filesystem: $(findmnt -no FSTYPE,SOURCE -T "$STATE" | head -1)"
  image_mounted && echo "volume: $IMAGE ($(stat -c %s "$IMAGE" | numfmt --to=iec), $(( $(stat -c '%b*%B' "$IMAGE") * 100 / $(stat -c %s "$IMAGE") ))% of it taken on the host's disk)"
  echo "free: $(df -h --output=avail "$STATE" | tail -1 | tr -d ' ')"
  if shares "$STATE"; then echo "copies share their blocks: yes"; else echo "copies share their blocks: no"; fi
  [[ ! -e "$OLD" ]] || echo "old files kept: $OLD"
  exit 0 ;;
check)
  size_ok "${2:-}"
  not_a_mount
  fits "$2"
  # the copy, both sides read again at four times its speed, and holes, which the comparing reads as well (670 MB/s measured)
  mbps=$(( COPY_MBPS ? COPY_MBPS : 200 ))
  minutes=$(( ($(used -BM) * 3 / 2 / mbps + $(used -BM --apparent-size) / 600) / 60 + 1 ))
  say "a volume of $2 GiB fits; about $minutes minutes to copy at $mbps MB/s and compare"
  say "not counted: the memory of the sandboxes that run now, which saving them adds to the files" ;;
up)
  mounted && { say "already mounted"; exit 0; }
  [[ -f "$IMAGE" ]] || die "$IMAGE is missing"
  mkdir -p "$STATE"
  empty "$STATE" || die "$STATE has files under the volume's place: not mounting over them (sandredu's own, after a migrate or undo cut short: sandredu-state-volume undo keeps them and takes this unit away; anything else: move it away and start this unit again)"
  attach "$STATE"
  say "mounted" ;;
create)
  size_ok "${2:-}"
  ! image_mounted || there_already
  mkdir -p "$STATE"
  shares "$STATE" && { say "copies in $STATE share their blocks already: nothing to do"; exit 0; }
  empty "$STATE" || { say "$STATE has files: use migrate"; exit 3; }      # 3: the Kolla role goes on
  begin create
  fits "$2"
  make_image "$2"
  owner=$(stat -c %u:%g "$STATE"); mode=$(stat -c %a "$STATE")
  trap '' INT HUP TERM PIPE
  install_units
  start_unit || { remove_units; ! mounted || detach "$STATE"; die "could not mount it"; }
  MADE=""
  chown "$owner" "$STATE"; chmod "$mode" "$STATE"
  shares "$STATE" || die "copies in the new volume do not share their blocks"
  say "created" ;;
migrate)
  size_ok "${2:-}"
  ! image_mounted || there_already
  not_a_mount
  begin migrate
  fits "$2"
  make_image "$2"
  NEW=$(mktemp -d "$(dirname "$STATE")/.sandredu-new.XXXXXX")
  attach "$NEW"
  copy_all "$STATE" "$NEW"
  chown --reference="$STATE" "$NEW"; chmod --reference="$STATE" "$NEW"
  shares "$NEW" || die "copies in the new volume do not share their blocks; nothing was switched"
  detach "$NEW"; rmdir "$NEW"; NEW=""
  stopped
  # the switch: from here on nothing stops it, and the volume's file is kept unless the old files are back. The unit is
  # there before the old files move, so a power loss after that finds the whole volume at the next boot
  trap '' INT HUP TERM PIPE
  MADE=""
  install_units
  mv "$STATE" "$OLD"
  if ! { mkdir "$STATE" && start_unit; }; then
    ! mounted || detach "$STATE"
    rmdir "$STATE" 2>/dev/null || true
    mv -T "$OLD" "$STATE"
    sync -f "$STATE"                  # the files back before the guard goes
    remove_units
    rm -f "$IMAGE"
    die "could not mount it; the old files are back in place"
  fi
  sync -f "$OLD"                      # what it says next holds after a power loss as well
  say "switched; the old files are in $OLD (remove them once the sandboxes run)" ;;
undo)
  if ! mounted && [[ -e "/etc/systemd/system/$UNIT" && -d "$STATE" ]] && ! empty "$STATE"; then
    ours || die "$STATE is not mounted and what is in it is not sandredu's: move it away, then systemctl restart $UNIT"
    alone
    remove_units
    release
    say "the plain directory was in place already; its unit is gone, $IMAGE stays until you remove it"
    [[ ! -e "$OLD" ]] || say "$OLD is there as well: see that $STATE has the sandboxes' files before you start anything"
    exit 0
  fi
  if ! image_mounted; then
    [[ -f "$IMAGE" && -e "/etc/systemd/system/$UNIT" ]] || die "$STATE is not on $IMAGE"
    die "$IMAGE is whole but not mounted (an undo that was killed?): systemctl restart $UNIT, then this again"
  fi
  begin undo
  room "$(used -BG)"        # each file whole: a plain directory shares nothing
  BACK=$(mktemp -d "$STATE.back.XXXXXX")
  copy_all "$STATE" "$BACK"
  chown --reference="$STATE" "$BACK"; chmod --reference="$STATE" "$BACK"
  stopped
  trap '' INT HUP TERM PIPE
  detach "$STATE"
  rmdir "$STATE"
  mv -T "$BACK" "$STATE"
  BACK=""
  sync -f "$STATE"                    # before the guard goes: see install_units
  remove_units
  say "back on a plain directory; the volume stays in $IMAGE until you remove it" ;;
copy-and-compare)          # copy_all's own, inside its limit
  cp -a --sparse=auto "$2/." "$3/"
  sync -f "$3"
  copied "$2" "$3" ;;
*) sed -n '2,13p' "$0"; exit 2 ;;
esac

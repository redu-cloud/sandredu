# Sandboxes' disks that share their snapshot's blocks

A sandbox has a disk of its own, made at its start from its template's or its snapshot's. Where the host's state
directory (`/var/lib/sandredu`) is on a filesystem whose copies can share blocks (XFS or btrfs), that copy writes nothing
but the filesystem's own records, whatever the disk's size: the kernel's `FICLONE`. What a sandbox writes later goes to
blocks of its own, and nobody else sees it. On ext4, Ubuntu's default, every start copies the disk whole.

For a template that hardly shows (about 70 MB). For a snapshot of a sandbox that holds gigabytes it does: every
sandbox started from it writes all of them to the host's disk, and with several starts in a row each waits for the ones
before it, as does every other program that uses that disk.

An agent says which it is: `capacity.shared_disks` in `GET /v1/hosts` (`true`, `false`, or null when it could not try),
and one WARNING at its start when it is `false`. Everything works with `false` too; but copies of snapshots go to hosts that
share blocks before those that do not ([snapshots-any-host.md](../snapshots-any-host.md)), and with `[seam] place_by_cpu`
(the default) so do new sandboxes from a snapshot, among the hosts that give them their CPU ([placement.md](../placement.md),
"Where a sandbox gets its CPU").

## What it changes and what it does not

Measured in a VM (`tools/check_shared_disks.py`; its disk held to 120 MB/s, eight sandboxes from a snapshot with a
397 MB disk), two runs of each:

| | ext4 (full copies, before) | the volume (shared blocks) |
|---|---|---|
| the eight starts, one after another | 26.2 and 25.9 s | 2.1 and 0.6 s |
| each start after the first | 1.7 to 4.6 s | 0.05 to 0.14 s |
| written to the host's disk by them | 3,292 and 3,294 MiB | 34 and 44 MiB |
| longest wait of another program's small synced write | 3.5 and 3.7 s | 0.2 s at most |
| the source sandbox paused while its snapshot was taken | 4.6 and 4.7 s | 2.3 and 2.5 s |
| the snapshot's size on disk, as reported when it was taken | its data | the same to the byte |
| a sandbox's first read of a 256 MB file | 2.7 and 2.5 s | 5.0 and 2.4 s |

Both times the volume took about 1% of the writes and half the pause; how much time it saves differs from run to run. The
size was read at the take in the second runs only. With this version on ext4, one run: 23.9 s, 3,057 MiB, paused 4.0 s, so
no slower than before there.

- A snapshot's size on disk is what a full copy's is: the blocks of zeros a shared copy has are given back after the
  sandbox goes on (`base.dig_holes`, `cp --sparse=always`'s own rule).
- Reads are not shared: each sandbox's first read of its disk comes from the host's disk, as its file has a cache of its
  own (a full copy was still in the host's memory from being written). What sandboxes write themselves is not less.
- A snapshot's sandboxes start only on the hosts that hold it or a copy of it
  ([snapshots-any-host.md](../snapshots-any-host.md)).
- The files of one snapshot are one set of blocks: `du` counts each file whole, `df` counts the blocks once.

## A new host

`sandredu_state_volume_gb: 200` (any size its disk has room for; 0, the default, makes none) in Kolla's `globals.yml`.
The deploy installs `/usr/local/sbin/sandredu-state-volume` and makes the volume: one file, `/var/lib/sandredu.xfs`,
with XFS in it, mounted at the state directory at every boot before sandredu's containers, which do not start without
it. No spare disk or partition is needed. All of its size is taken from the host's disk at once, so sandboxes can never
fill that disk past it, and it never runs out of what it was promised (`fstrim` is kept off it for the same reason).
Count what the host's snapshots, templates, suspended sandboxes and running sandboxes' own writes take; `state_disk` in
`GET /v1/hosts` then shows the volume. The host needs `xfsprogs`.

A host whose state directory is on an XFS (made with reflink, the default since 2018) or btrfs disk shares blocks
already. Mount an XFS one with `allocsize=4k`: with XFS' own choice files with holes take up to 7% more, and an elastic
sandbox's memory file is part of its snapshot's size.

## A host with sandboxes

It takes the maintenance of an upgrade: its running sandboxes are saved, and restored after it
([operator guide](operator-guide.md#3-hosts)). One host at a time, the least busy first.

1. The engine's release with this page on every host first (it shares blocks where it can, and copies elsewhere).
2. The tool on the host: the role's `files/sandredu-state-volume.sh` copied to `/usr/local/sbin/sandredu-state-volume`
   (mode 0755), or `sandredu_state_volume_gb` set for the host in Kolla's `host_vars` and `kolla-ansible genconfig -i
   <inventory> --playbook <share>/ansible/sandredu.yml` with this release's role, which writes files only.
3. `sandredu-state-volume check SIZE_GB`, with everything running: whether `mkfs.xfs` is there, the size holds the
   files, the disk has the room, and about how many minutes the copy and its comparing take. Saving the sandboxes adds
   their memory to the files, which it cannot count: choose the size with room for that too.
   **What else watches that disk's free space?** The tool keeps 20 GiB free, and does not know who needs
   more: a Ceph monitor whose data is on it, for example, warns below 30% free (`mon_data_avail_warn`). Give the least to
   keep, in GiB, to `check` and `migrate` both: `SANDREDU_STATE_KEEP_FREE_GB=125`. The old files count too until they are removed (step 7).
4. Save the host's sandboxes and stop `kolla-sandredu_agent-container` and `kolla-sandredu_vmm-container`.
5. `sandredu-state-volume migrate SIZE_GB`. It takes the space, copies the files at 60 MB/s
   (`SANDREDU_STATE_COPY_MBPS`; the host's other programs use the same disk), compares every one, and only then
   switches. It refuses while anything uses the files, and systemd refuses to start the two containers until it ends. Cut
   short before the switch, or failing, it leaves the old directory where it was and removes what it made; the switch
   itself ignores signals.
6. Start the two containers and restore the sandboxes; `sandredu-state-volume status` says `yes`, and
   `capacity.shared_disks` is `true`. While the host is still disabled, start a sandbox there, take a snapshot of it and
   start one from that, each with `host` ([operator guide](operator-guide.md#3-hosts), "Trying a host"); then enable it.
7. The old files stay in `/var/lib/sandredu.old`: remove them when the host has run well, they are not updated.

Back: save and stop as above, `sandredu-state-volume undo` (copies the files as they are now to a plain directory, whole,
compares them, and takes the mount and its unit away), start, restore. `/var/lib/sandredu.xfs` stays until it is removed
by hand. The engine needs no change either way.

### Its state directory is an ext4 disk of its own

`migrate` refuses it: that disk gets XFS itself. The tool on the host first (step 2 above; the last line asks it). With the
sandboxes saved and the two containers stopped, see first **who else has that disk**. A container that was started with the
host's `/` in it (a node exporter, cAdvisor) has a mount of the disk of its own, which no `umount` on the host reaches, and
`mkfs` then finds the disk in use:

```sh
for p in $(grep -lsE "^[0-9]+ [0-9]+ $(mountpoint -d /var/lib/sandredu) \S+ \S+ \S+ - " /proc/[0-9]*/mountinfo); do
  ps -o pid=,unit=,args= -p "$(echo "$p" | cut -d/ -f3)"
done
```

It prints nothing when nobody has. Stop what it names for the next step, and start it again after it. Then, with `COPY` a
directory on another disk with room for the files (`du -sh /var/lib/sandredu`):

```sh
S=/var/lib/sandredu; COPY=/var/tmp/sandredu-copy; DISK=$(findmnt -no SOURCE $S); M=$(systemd-escape -p --suffix=mount $S)
sums() {    # every file's bytes, then every entry: its kind, mode, owner, link target and name
  (cd "$1" && find . -type f -print0 | sort -z | xargs -0r b2sum && find . -mindepth 1 -printf '%y %m %U:%G %l %P\n' | sort)
}
guard() {   # the containers never start without the disk, now and at every boot; "guard hold": not at all
  for u in vmm agent; do
    D=/etc/systemd/system/kolla-sandredu_$u-container.service.d
    mkdir -p $D && printf '[Unit]\nAfter=%s\nAssertPathIsMountPoint=%s\n%s\n' \
      $M $S "${1:+AssertPathExists=/its-disk-is-being-changed}" > $D/state-disk.conf || return
  done
  sync -f /etc && systemctl daemon-reload
}
# one chain: each step runs only when the one before it worked, and mkfs erases the disk only after the copy is the same
guard hold && mkdir $COPY && cp -a --sparse=auto $S/. $COPY/ && sync -f $COPY &&
  sums $S > $COPY.disk && sums $COPY > $COPY.copy && cmp $COPY.disk $COPY.copy &&
  sed -i.before-xfs -E "\|^[^#]\S*\s+$S\s|{/nofail/! s|^(\S+\s+\S+\s+\S+\s+\S+)|\1,nofail|}" /etc/fstab && sync -f /etc &&
  umount $S && mkfs.xfs -q -f -L sandredu -m reflink=1 $DISK && udevadm settle &&
  sed -i "s|^[^#]\S*\s\+$S\s.*|LABEL=sandredu $S xfs noatime,allocsize=4k,nofail 0 2|" /etc/fstab &&
  systemctl daemon-reload && mount $S && cp -a --sparse=auto $COPY/. $S/ && sync -f $S && sums $S | cmp - $COPY.disk &&
  guard && sandredu-state-volume status && echo "DONE: start the containers"
```

(The line in `/etc/fstab` gets `nofail` before anything else, so that a host whose power goes between `mkfs` and the new
line still boots.) Without `DONE` at the end nothing after the step that failed was run, and systemd refuses to start the
containers. Look at what it says. If that was before `mkfs`, or `mkfs` itself saying that the disk is busy, the disk is as it
was: `cp /etc/fstab.before-xfs /etc/fstab`, `$S` mounted again, and `guard` alone lets them start. If it was after, the files
are in `$COPY`: finish the chain from there by hand, `guard` last. The two drop-in files stay:
they keep the containers off the bare directory whenever the disk is not mounted, at a boot as well. Remove `$COPY` and its
two lists when the host has run well.

## When something is wrong

- **The containers do not start**: `systemctl status kolla-sandredu_vmm-container sandredu-state-volume`. They never
  start on the bare directory under the volume (`AssertPathIsMountPoint`): sandboxes' snapshots would seem gone. When the
  volume did not mount, its unit says why; `systemctl restart sandredu-state-volume`, then start them. (A restart of that
  unit does not touch running containers.)
- **A `migrate` or `undo` was killed, or the power went**: the containers stay refused until the next boot or the next
  run of the tool. `sandredu-state-volume status`, then the same command again: after the switch it says "there already"
  and lets them start; before it, a `migrate` unmounts what the killed one left and names the
  unfinished `/var/lib/sandredu.xfs` to remove by hand, and the next one runs. A `/var/lib/sandredu.back.*` is a killed
  `undo`'s copy: remove it by hand once the containers run. The files were whole after each of these in the test machine.
- **`shared_disks` is false on a host with the volume**: the agent runs with another state directory, or was started
  before the move: restart its container.
- **The volume is full**: worse than a full ext4 disk with full copies. A sandbox that overwrites data it still shares
  needs a new block for it, so even writes to files that were there fail (measured), in every sandbox on the host whose
  disk shares blocks. Size it with room, alert on `state_disk` in `GET /v1/hosts` well before (at 80%), and delete
  snapshots or suspended sandboxes. It is not grown in place; `undo` and `migrate` with a larger size do it.

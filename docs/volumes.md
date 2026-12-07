# Cinder volumes for sandboxes

A sandbox can have Cinder volumes: storage that outlives it. A create names volumes of the caller's; each is
attached to the sandbox's host, put into the VM and mounted in the guest, and when the sandbox is deleted it is
unmounted, disconnected and detached, with its data, ready for the next sandbox (decision D11, 2026-11-12).

```sh
V=$(openstack volume create --size 10 work -f value -c id)
openstack sandbox create --template ubuntu-node --volume "$V:/work"     # or the API, below
```

```json
POST /v1/sandboxes
{"template": "ubuntu-node", "volumes": [{"id": "<volume id>", "mount_path": "/work"}]}
```

| Field | Meaning |
|---|---|
| `id` | a Cinder volume of the caller's project (admins: any), `available`, not encrypted, not multiattach; checked as the caller in Cinder before anything is claimed (unknown or hidden: 404; not available: 409). Each volume may come once, and the id is taken as Cinder spells it: Cinder finds a volume by its id in capitals too, and would attach one volume twice to one sandbox |
| `mount_path` | where the guest mounts it: absolute, outside the system's own directories (`/proc`, `/etc`, `/usr`, `/var`, `/tmp`, ...); default `/mnt/volumes/<id>` |
| `format` | default true: a volume that holds nothing at all (no filesystem or other signature, `blkid` finds none) is formatted as ext4 before the mount; one that holds anything is mounted as it is. False: a blank volume fails the create |

The sandbox's `volumes` field shows them with the guest's device (`vdc` for the first), whether it was formatted,
and a `status`. A create with volumes takes the cold path, and each volume adds Cinder's attachment and the host's
connection to it (for iSCSI a login) to the create.

## Attach and detach on a running sandbox

A running sandbox takes a volume and gives it back, also one made from a warm VM (every snapshot has the slots), so
a create can stay on the warm path and attach after:

```sh
openstack sandbox volume attach <sandbox> "$V" --mount-path /work   # --no-format: a blank volume fails instead
openstack sandbox volume list <sandbox>
openstack sandbox volume detach <sandbox> "$V"                       # --force: kill what uses it first
```

```
POST   /v1/sandboxes/{id}/volumes                 {"id": "<volume id>", "mount_path": "/work", "format": true}
DELETE /v1/sandboxes/{id}/volumes/{volume id}     ?force=true
GET    /v1/sandboxes/{id}/volumes
```

- **Attach** takes the fields of a create's volume and checks them the same way (as the caller in Cinder,
  `available`, not encrypted, not multiattach). The mount path is taken as the guest's kernel resolves it (`//work`
  and `/work/` are `/work`), and is refused when it is another volume's, inside one or around one (the volumes would
  stack, and a detach of one would take the other), or leads elsewhere through a symbolic link in the guest. The
  volume goes into the first free slot of the sandbox's VM and the call answers once it is mounted. It answers 409
  when the sandbox is paused by its owner or suspended (resume it first; one paused for idleness is woken), the
  volume is attached to it already (its id in any case), or every slot is taken (the API counts the host's
  `volume_slots`, the agent the VM's own). A sandbox with a volume attached cannot be suspended (detach it first).
- **Detach** syncs and unmounts the volume in the guest (every mount of its device, bind mounts too, deepest first),
  points the slot back at its placeholder, disconnects the host and deletes the attachment in Cinder: 204 once it is
  `available` again. It answers 409 and leaves the volume mounted and attached when something in the guest uses it: a
  process with a file open there, its working or root directory, its program or a mapped file (found by the volume's
  device numbers), or a process in another mount namespace that has the volume mounted (an unmount here would not see
  that copy, and the device would leave while it is in use there). The answer names them as `pid(name)`, and they are
  looked for before anything is unmounted; what a refused detach did unmount (a bind mount before a busy one) is
  mounted again where it was. `force=true` kills them (SIGKILL; never the guest agent that runs the unmount, nor PID
  1) and unmounts. Another filesystem mounted on the volume or under its mount path (a tmpfs over `/work/cache`; not
  one the volume itself was mounted over), a device built on it (device-mapper, md, a loop device over it) or swap on
  it makes a detach answer 409 also with force: unmounting or taking the volume would take those along; remove them
  first. The sandbox's delete detaches such filesystems itself and turns such swap off. The volume itself is never
  unmounted lazily: the device leaves the VM next, and a filesystem still in use would lose what it had not written.
  Its mounts, also of its partitions, are found by their device numbers, and on btrfs (which shows an anonymous
  number) by the device as their source, and the volume counts as out only once its filesystems are gone (their
  `/sys/fs` entries, for ext4, xfs, btrfs, f2fs, nilfs2 and erofs) and no device or swap is on it: what still holds a
  filesystem of it where no mount is listed (a process in a mount a lazy unmount took out of the tree) is named in a
  409, or with force killed; if the filesystem outlives its unmount with nothing to name (an overlay elsewhere with a
  layer on it, however its paths are written; a mount namespace no process is in any more), the detach mounts the
  volume again where it was and answers 409, also with force: remove that first. What a refused detach puts back goes
  back in an order the kernel's mount tree allows (a mount after the one it sits on, and before one mounted over it
  later; the kernel reuses mount ids), each by its device's number, not the source path it shows: a whole filesystem
  mounted where it was (where the kernel refuses that because the same filesystem is on top there, as for a self-bind,
  bound as a part is), a part of one (a bind mount of a directory or file in it) bound from a mount of its device in a
  directory of its own under the first of `/run`, `/tmp`, `/dev/shm` and `/dev` that no mount point of the volume is
  at or above; read-only where it was, or not at all (lazily if something uses it at once, where a later check still
  sees such a mount: ext4, xfs, btrfs, f2fs, nilfs2, erofs; otherwise, or if even that fails, the 502 says it is back
  writable). If a part of it cannot be mounted again (a bind of a file replaced since, as an editor's save does,
  cannot be: the answer says so) the detach fails (502) and the volume stays rather than leave from under it:
  attached, with status `error`, and later detaches answer 409 or 502 until the cause is gone (the sandbox's delete
  lets go of it). Of these the stock template's guest kernel (Firecracker's CI kernel 6.18.56) has ext4, xfs, loop and
  swap (measured: its embedded config, `docs/measurements/guest_kernel_6.18.56_volume_config.txt`); the rest counts
  for a template with a kernel of its own. Mount paths with a space work (mountinfo shows `/data 1` as `/data\0401`).
  The guest's mount and unmount run from `/` (the guest agent's own working directory, `/root`, may be a mount path),
  with only the guest agent's own `PATH`, `TMPDIR=/tmp` and `LC_ALL=C` (`env -i`): nothing of the `env` the sandbox
  was created with, which every other command in it gets (a `LD_PRELOAD` or `LD_LIBRARY_PATH` into the volume kept it
  busy for its own unmount, `LIBMOUNT_DEBUG` filled the answer, `MKE2FS_*` changed the format). The dynamic loader of
  `/usr/bin/env` still reads that env before `env -i` clears it, so both scripts first close the descriptors 3 to 9
  (`LD_DEBUG_OUTPUT` into the volume left one open on it), and each ends with a line of its own: one that exits 0
  without it did not run (`LD_TRACE_LOADED_OBJECTS` makes the loader list libraries and exit 0) and counts as failed,
  502, with the volume as it was.
- **Status.** Each of the sandbox's volumes has a `status`: `attaching`, `attached`, `detaching`, or `error` with a
  `fault`. An attach that fails lets go of the volume, but only once the owner process has it out of the VM (it
  unmounts it first if it got that far, as a sandbox's delete does: what holds it killed, swap on it turned off, other
  filesystems on it detached, nothing mounted again; as Nova detaches when Cinder's `attachment_complete` fails), and
  then leaves no entry. When the owner process does not confirm that, or Cinder or the host's disconnect fails,
  nothing more is let go of and the volume is `error`; a detach of it lets go of what is left, and the sandbox's
  delete does in any case. When the API stopped waiting for the agent (a timeout), the volume is `error` too: the
  agent may still be attaching it, and a detach afterwards takes it out. A detach refused before it began (in use,
  another filesystem on it, the VM paused meanwhile, another volume's attach or detach still running after 30 s)
  leaves the volume as it was, and an attach refused before Cinder was asked leaves no entry. The fault says what the
  answer said, no more.
- **One at a time.** The API records an attach or detach in the sandbox's row under the row's lock before it asks
  the agent (the `volumes` column, migration 0008; not `decision`, which other writers write back whole), so a second
  request for the same volume, or one volume more than the slots, answers 409 before Cinder is asked. An entry left
  `attaching` or `detaching` for ten minutes (an API process that stopped during the call) is taken over by a
  detach. The agent runs one attach or detach at a time per sandbox and marks it as it marks a start: a delete that
  comes meanwhile waits for it to end, then lets go of everything; an attach or detach after the delete is refused
  before Cinder. The agent waits for the owner process's part longer than the owner process can take (the guest's
  format and mount, 180 s at most, then its unmount on failure), and an attach it gave up on anyway never starts
  later: every detach the agent asks of the owner process cancels the volume's attachment there first, before it
  waits for its turn. A stuck guest can so hold an attach and the delete after it for up to about 16 minutes (the
  agent's two waits of 480 s). An API pause is refused while an attach or detach runs (the guest's mount or unmount
  would wait in a paused VM).
- Policy `sandredu:sandbox:volumes` (default admin or member) for attach and detach; the list is
  `sandredu:sandbox:get`. The event log has `volume.attached` and `volume.detached` (with the processes a forced
  detach killed).

## How it works

1. **The API** checks the volumes as the caller (`_volumes_request`, `sandredu/api/app.py`) and that some host running
   the template's engine has as many volume slots (`capacity.volume_slots` of its reports), then creates the
   sandbox on the cold path with the volumes in the sandbox row's `decision`. **The conductor** places it only on a
   host with that many slots (503 naming them when Placement offered only hosts with fewer).
2. **The agent**, right after the claim (`AgentManager._claim_then_volumes`), for each volume in turn:
   - creates the attachment in Cinder for this host (`POST /attachments` with os-brick's connector for this host;
     the instance is the sandbox's id; Cinder's attachments API as Nova uses it, microversion 3.54);
   - connects the host to it through os-brick (`connect_volume`: iSCSI, RBD or what else the volume's driver
     answers), which gives a block device;
   - writes the attachment to `<state_path>/volumes/<sandbox id>.json` (mode 0600, synced to disk) before anything
     else can fail;
   - has the owner process put the device into the VM's next volume slot and mount it, then completes the attachment
     in Cinder (`os-complete`: the volume shows `in-use`).
3. **The owner process** (`Shim.volume_attach`): the engine gives the VM the device (below), then the guest waits for
   the slot's new size, formats a blank volume when asked, and mounts it. A failure takes the device out of the slot
   again; the agent's cleanup lets go of what was attached. While it attaches or releases a volume, the VM is not
   paused for idleness (`Shim._held_awake`).
4. **Delete**: the guest syncs and unmounts each volume and the engine takes it out of its slot while the VM still
   runs (`Shim.volume_release_all`; a VM its owner paused is resumed for that), the VM stops, then the host
   disconnects (`disconnect_volume`) and Cinder deletes the attachment. The disconnect runs also for a record
   without the device's details (a connect that failed half way, or an agent that died during it, may have logged
   in): os-brick finds the sessions from the connection properties, as in Nova's iSCSI detach. A failed disconnect
   keeps the record and the attachment until the host let go; only a volume whose protocol has no os-brick
   connector on the host (so nothing there can have connected it) has its attachment deleted anyway. A failure
   there marks the cleanup failed, after the network part, and it runs again; after an agent restart the records in the state
   directory still say what to let go, and the garbage collection at agent start releases the volumes of sandboxes
   that are gone (`Volumes.garbage_collect`); what it cannot let go of yet (Cinder not up after a reboot) is a
   failed cleanup that the report loop tries again (for an hour, as every failed cleanup; after that at the next
   agent start). The disconnect asks os-brick to go on past a failed step and report the failures at the end
   (`force`, as Nova's detach), so a failed logout keeps the record. A cleanup the agent's report loop asks for during a start (its owner
   process gone) waits for the start to end, so it never lets go of volumes while the start attaches more.

## Engines

| Engine | Volumes | How |
|---|---|---|
| Firecracker | `[firecracker] volume_slots` (0 to 8; the Kolla role sets 2 when Cinder is enabled) | Firecracker has no block hotplug, but a running VM's drive may be pointed at another file or device: "a placeholder drive and then updates it with the real one" (firecracker@v1.17.0 `docs/api_requests/patch-block.md`). Every snapshot carries `volume_slots` drives on 4 KiB placeholder files after the scratch disk (the guest's `vdc`, `vdd`, ...), Writeback drives: the guest is offered flushes, and Firecracker answers one with an fsync of the volume's device (the default, Unsafe, offers none: firecracker@v1.17.0 `docs/api_requests/block-caching.md`); an attach makes a device node for the volume in the VM's directory (inside the jail, owned by the jailer's uid) and points the slot's drive at it (`PATCH /drives/vol<N>`), a detach points it back at the placeholder |
| Cloud Hypervisor, QEMU | 0 for now (the API refuses volumes for their templates) | both can hotplug a disk (`vm.add-disk`; QMP `device_add`); not built yet |

A snapshot's key includes its slots and their drive kind (`Engine.layout`, `vol<N>wb`), so a change of
`volume_slots` builds new snapshots on first use; a VM records the slots of the snapshot it came from, and an attach beyond them fails with that number
(`FirecrackerEngine.attach_volume`). Warm VMs are not used for creates with volumes (cold path).

## What the host needs

- Cinder in the cloud, and its volume driver's transport on the sandbox hosts. For iSCSI (Cinder's LVM driver, as in
  Kolla's all-in-one), Kolla runs `iscsid` on the hosts when Cinder uses iSCSI (`enable_iscsid`), and the role gives
  sandredu-agent its `iscsi_info` volume (`/etc/iscsi`), as nova_compute has. For Ceph RBD: the `rbd` command
  (ceph-common), the rbd kernel module, the cluster's `ceph.conf` and the keyring of the user Cinder's connections
  name (section "Ceph RBD" below; built 21 Nov 2026, not run against a Ceph cluster yet).
- os-brick and `iscsiadm` in the agent: Kolla's images have both (openstack-base installs os-brick, base installs
  open-iscsi; code: kolla `docker/openstack-base/Dockerfile.j2:111`, `docker/base/Dockerfile.j2:235`). A manual
  install adds `pip install os-brick` and the distribution's `open-iscsi`.
- `[cinder]`: the agent's service credentials (keystoneauth, like `[neutron]`) and `my_ip`, the host's address in
  the connector.
- A lock directory for os-brick (its locks around iSCSI logins and logouts). The agent calls `os_brick.setup()`,
  so `[os_brick] lock_path` follows `[oslo_concurrency] lock_path` (Kolla: `/var/lib/sandredu/tmp`); with neither
  set, the agent uses `<state_path>/lock`. A host that also runs nova-compute: os-brick asks for one lock directory
  for every service on a host that connects volumes (the help of `lock_path`, os-brick 7.1.1 `os_brick/opts.py`);
  the Kolla role does not share one with nova_compute yet.

## Measured

In the test VM (`sandredu-aio`, nested KVM), with Cinder's LVM driver over iSCSI on a 4 GB loop device and Kolla's
`iscsid` and `tgtd`, Firecracker with `volume_slots = 2`, the template `ubuntu-node-v2`, three runs: at 948eca0
and 2269661 (2026-11-12; the slots' drives still on Firecracker's default cache, Unsafe), and at 6b95a3c
(2026-11-13 UTC; Writeback, with the fixes of five reviews) (**measured**: `tools/check_volumes.py` run by
`scripts/vm/volume-checks.sh`; results in `docs/measurements/vm_volumes_*` and `vm_volumes_6b95a3c_*`; traces from
Cinder's API log, the agent's log and the event logs in `vm_volumes_trace.txt` and `vm_volumes_6b95a3c_trace.txt`):

- Every check passed in every run. A new 1 GB volume attached at create was formatted and mounted (`/dev/vdc /data
  ext4`) and showed `in-use` in Cinder. A file written there was still there in the next sandbox with the same
  volume, and that create did not format it. The volume was `available` again by the time each delete was done,
  the event log had one `volume.attached` and one `volume.detached`, and nothing was left after (no volume record
  on the agent; at 6b95a3c also no attachment in Cinder and no iSCSI session on the host).
- The guest's view of the volume's cache (`/sys/block/vdc/queue/write_cache`): `write through` at 2269661, which
  means the guest never sends a flush; `write back` at 6b95a3c, which means its syncs reach the volume.
- At 6b95a3c the API refused, with 400, a create that named one volume twice (once with its id in capitals) and a
  create with a multiattach volume (a volume type with `multiattach="<is> True"`, made and deleted for the check).
- A create with one volume took 3462, 3361 and 3621 ms with the format, 2374, 2200 and 2325 ms without (cold path).
  The parts of the create without the format:

  | Part | 948eca0 | 2269661 | 6b95a3c | Measured from |
  |---|---|---|---|---|
  | Cinder `POST /attachments` (the LVM driver exports the volume through tgtd) | 483 ms | 361 ms | 362 ms | Cinder's API log |
  | the host's iSCSI connect (os-brick: login, then the new SCSI device) | 1110 ms | 1124 ms | 1121 ms | the agent's log ("Trying to connect") to the owner process's start |
  | the owner process: the drive points at the volume, the guest sees its size, mounts | 133 ms | 130 ms | 171 ms | `volume.attached` `ms` |
  | Cinder `os-complete` | 16 ms | 16 ms | 19 ms | Cinder's API log |

  With the format, the owner process took 334, 329 and 611 ms (`mkfs.ext4` of 1 GB in the guest). Writeback made
  the format about 280 ms slower and the mount about 40 ms: that the guest's flushes, which now go through to the
  iSCSI volume, are those milliseconds is **inferred** (the cache mode is what changed on that path). The iSCSI
  connect is most of the cost. After the login, os-brick looks for the new SCSI device, and when it is not there
  yet it sleeps a full second before it looks again (**code**: os-brick 7.1.1, as installed in Kolla's agent image,
  `os_brick/initiator/connectors/iscsi.py:605-700`, the sleep at line 680). Nova's iSCSI attach calls the same
  `connect_volume` (**code**: nova@stable/2026.2 `nova/virt/libvirt/volume/iscsi.py:37-38,66`). That this one
  sleep is the second measured here is **inferred**; os-brick's DEBUG lines would settle it.
- The first create with a volume after an agent start also loads os-brick and builds the host's connector: 424, 415
  and 417 ms between the `vm.resumed` event (the end of the claim) and Cinder's `POST /attachments`, against 4 or 5
  ms for the next create.
- Deleting a sandbox with one volume took the agent 392 to 785 ms (6 deletes, the agent's log), against 77 ms for
  the sandbox without one in the run at 6b95a3c. That covers the guest's sync and unmount, the VM's stop, the iSCSI
  logout and Cinder's attachment delete, which was 211 to 295 ms of it (Cinder's API log).
- The warm path with two volume slots in every snapshot, 20 creates on a quiet host: median 55.8, 50.2 and 46.9 ms
  (p95 153.2, 146.9 and 121.3), against 60.8 ms (p95 233.2) without slots earlier on 2026-11-12
  (`vm_qemu_tcg_fc_20_settled.json`). The placeholder drives cost the warm path nothing visible at this size,
  Writeback ones neither.
- Before 2269661, os-brick warned on every attach: "Service needs to call os_brick.setup() before connecting
  volumes". After it, none. os-brick's lock files are in the agent's lock path, one empty file per volume connected
  (`os-brick-connect_to_iscsi_portal-<portal>-<iqn>`).

### Attach and detach on running sandboxes

In the same VM at 3c40f7e (2026-11-13 UTC; the fixes of the first review of 959dca9), `tools/check_volumes_running.py`
run by `scripts/vm/volume-checks.sh` (**measured**: `docs/measurements/vm_volumes_running_3c40f7e_*`; the parts from
Cinder's API log, the agent's log and the event logs in `vm_volumes_running_3c40f7e_trace.txt`):

- Three runs. The first failed its first creates on a Neutron that was down (below). The second passed every check
  but one the tool itself got wrong (it compared the holders with process ids not known yet when it asked; the
  guest had named both); with the tool fixed, the third (the running checks alone, `..._volumes_running_2.json`)
  passed every check. What they showed: a sandbox made from a warm VM took a new 1 GB
  volume at `/work`: formatted, `/dev/vdc /work ext4`, `in-use` in Cinder, `write back` in the guest. With one
  process working in `/work` and another holding a file open there, the detach answered 409 naming both (`held by:
  686(sleep) 689(sleep)`) and left the volume mounted and `in-use`; with `force=true` both ended with signal 9, the
  volume was unmounted and `available`, and the sandbox still ran commands. A tmpfs mounted on a volume made the
  detach answer 409 also with force, and its file was still there. A process in another mount namespace
  (`unshare -m`) that had a volume mounted made the detach answer 409 naming it; with force it was killed. The
  volume, attached to a second running sandbox, had the first one's file and was not formatted again. An attach of
  a volume in use by another sandbox, a third volume with two slots, and an attach to a paused sandbox answered
  409. The second sandbox's delete let go of the two volumes it had; its event log had three `volume.attached` and
  three `volume.detached`. Left after: no volume, record, attachment or iSCSI session.
- Times the client measured (the API's answer), and their parts:

  | Call | Total | Parts |
  |---|---|---|
  | attach, blank volume (formatted) | 2595 and 2598 ms | Cinder `POST /attachments` 368 to 474 ms; the iSCSI connect about 1.1 s as at create; the owner process 558 to 649 ms (`mkfs.ext4`, mount); `os-complete` 16 to 21 ms |
  | attach, volume with data | 2205 and 2111 ms | the owner process 49 to 122 ms |
  | detach | 630 and 647 ms | the owner process (sync, unmount, slot back) 211 ms; Cinder `DELETE` 229 to 322 ms; the rest the iSCSI logout |
  | detach with force | 1256 to 1303 ms | the owner process 730 and 797 ms in the second run (finding the holders, killing them, unmounting) |

- At 8c5c302 (the fixes of the second review: the guest scripts from `/`, the script's own ancestors never named,
  the mount table from `mountinfo`), every check passed in one run of `volume-checks.sh`
  (`docs/measurements/vm_volumes_running_8c5c302_*`): attach 3008 ms with the format and 2225 ms without, detach
  607 ms, forced 1216 and 1248 ms, the busy detach naming `685(sleep) 688(sleep)`; nothing left after; the warm
  path median 56.9 ms (p95 143.2). A volume attached at `/root` (the guest agent's own working directory) detached
  with 204 in 686 ms and left no mount (`..._root.json`).
- At 64c0019 (the fixes of the third review: a volume's mounts also found by their source, out only once its
  filesystem is gone), every check passed in one run again (`docs/measurements/vm_volumes_running_64c0019_*`): attach
  2936 ms with the format and 2288 ms without, detach 763 ms, forced 1205 and 1350 ms; the `/root` volume detached
  with 204 in 686 ms; nothing left after; the warm path median 48.4 ms (p95 126.4).
- At f5aade0 (the fourth to sixth reviews' fixes, the processes scanned in one batch), every check passed in one run
  (`docs/measurements/vm_volumes_running_f5aade0_*`), with a loop device, a swap file and an overlay on the volume
  (409 naming each) and a volume at `/data 1`: attach 2485 ms with the format and 2095 ms without, plain detaches
  731 and 528 ms, forced 949 and 745 ms; the `/root` volume detached with 204 in 1039 ms; nothing left after; the warm
  path median 54.4 ms (p95 96.2). The guest's unmount script on an idle volume took a median 112 ms (494 ms at
  fd14a43, whose scan before any unmount ran three commands per process; `..._f5aade0_unmount_time.json`).
- At 3bd4171 (a refused detach mounts again what it unmounted), every check passed in one run
  (`docs/measurements/vm_volumes_running_3bd4171_*`): an overlay on relative layers over the volume got 409 with
  force and the volume back at `/scratch`, the overlay still writing to it; plain detaches 691 and 618 ms, forced 925
  and 873 ms; the `/root` volume detached with 204 in 665 ms; nothing left after; the warm path median 46.1 ms (p95
  93.5).
- At e381d64 (the remount part by part from its own device; measured at a0b4ac0, which only adds to the check), every
  check passed in one run (`docs/measurements/vm_volumes_running_a0b4ac0_*`): under the overlay a part of the volume
  bound at `/bindtest` came back as `/up` with `/scratch`; plain detaches 683 and 541 ms, forced 934 and 839 ms; the
  `/root` volume detached with 204 in 623 ms; nothing left after; the warm path median 44.2 ms (p95 135.9).
- At a7bf08c (the ninth review's fixes: the volume scripts' own env, the remount's order and directories), every
  check passed in one run (`docs/measurements/vm_volumes_running_a7bf08c_*`): a second sandbox created with a `PATH`
  without the sbin directories and a `TMPDIR` on its volume got the volume attached (2252 ms), and a detach refused
  there answered 409 with the volume and a part of it bound at `/part2` mounted again; no directory or mount of the
  remount was left in either sandbox; plain detaches 550 and 522 ms, forced 830 and 806 ms; the `/root` volume
  detached with 204 in 646 ms; nothing left after; the warm path median 43.7 ms (p95 80.1). On e381d64's code the same
  env made the attach fail (502, blkid not found) and the refused detach fail with the volume out (502;
  `docs/measurements/vm_volume_env_e381d64_before.json`, after: `..._a7bf08c_after.json`).
- At 90dd26f (the tenth review's fixes: the volume scripts get nothing of the sandbox's env, a whole filesystem goes
  back as a part where the same filesystem is on top at its path), every check passed in one run
  (`docs/measurements/vm_volumes_running_90dd26f_*`): the second sandbox, created also with `LD_LIBRARY_PATH` into its
  volume (a copy of libmount there, which its own `umount` loads) and `LIBMOUNT_DEBUG`, got the volume attached (2083
  ms), its refused detach answered 409 with the volume and `/part2` mounted again, and its plain detach took 580 ms;
  a forced detach refused under an overlay put back `/scratch` twice (it was bound onto itself) and `/bindtest`;
  forced detaches 816 and 776 ms; the `/root` volume detached with 204 in 796 ms; nothing left after; the warm path
  median 54.4 ms (p95 91.7). On a7bf08c's code (`docs/measurements/vm_volume_env_a7bf08c_before.json`, after:
  `..._90dd26f_after.json`) the library path made the plain detach answer 409 with a libmount debug line as its
  reason and the forced one 502 with the volume left mounted, and the self-bind made a refused detach answer 502
  ("could not be mounted again at: /w"); at 90dd26f the plain detach took 748 ms and the refused one answered 409
  with `/w` mounted twice again.
- At 1e51031 (the eleventh review's fixes: the scripts close descriptors 3 to 9 first and must end with a line of
  their own), every check passed in one run (`docs/measurements/vm_volumes_running_1e51031_*`): plain detaches 617 and
  571 ms, forced 800 and 712 ms, attach with a format 2465 ms, the `/root` volume detached with 204 in 595 ms; nothing
  left after; the warm path median 41.3 ms (p95 81.6). On 90dd26f's code
  (`docs/measurements/vm_volume_env_90dd26f_before_ldenv.json`, `..._before_ldtrace.json`; after:
  `..._1e51031_after.json`) a sandbox created with `LD_DEBUG` and `LD_DEBUG_OUTPUT` into its volume got 409 for a
  plain detach and 502 with force, the volume left mounted; one created with `LD_TRACE_LOADED_OBJECTS` got an attach
  answered "attached" and a detach answered done while neither script ran (its commands printed libraries instead). At
  1e51031 the first detach took 668 ms, and the attach answered 502 saying the script did not run, the volume
  `available` after.
- The first run at 3c40f7e (`..._neutron_down_run.log`) failed its first creates: after the VM's boot Neutron's
  server stayed unhealthy on a stale `ovn_hash_ring` row (as after earlier reboots, RUNLOG 2026-11-07); after
  `scripts/vm/neutron-hash-ring-fix.sh` every create worked. The warm path afterwards, 20 creates: median 49.9 ms
  (p95 101.0), as before.

## Ceph RBD (21 Nov 2026; production's volumes)

**What failed on production** (measured by the coordinating session on 21 Nov: a create with a customer volume
answered 503 after about 5 s; the cause below is **inferred** from the code, its logs were not read). The agent
gave os-brick the RBD connection as Cinder answers it, and os-brick's RBD connector then opens the image through
librbd and answers a Python file object, not a device (os-brick@7.1.1:
`os_brick/initiator/connectors/rbd.py:254-271`), or fails first when the agent's image has no python3-rados; no VMM
can take either, so every attach failed, its cleanup let go of the attachment, and the create failed on each host.

**What the agent does now** (code: `Volumes.attach`, `Volumes._device_path`, `rbd_device` in
`sandredu/agent/volumes.py`):

- For a connection of type `rbd` it asks os-brick for its local attach (`do_local_attach` in the connection's data,
  written into the volume's record before the connect, so a release after an agent restart unmaps the same way): os-brick
  runs `rbd map <image> --pool <pool> --id <auth_username> --mon_host <monitors>` (rbd.py:192-252), and the host's
  kernel maps the image to `/dev/rbd<N>`, a block device the VMM's slot takes as it takes an iSCSI disk. Nova does the
  same with `[workarounds] rbd_volume_local_attach`; for its own disks it uses QEMU's librbd, which Firecracker and Cloud
  Hypervisor do not have.
- os-brick answers the udev name `/dev/rbd/<pool>/<image>`, which only Ceph's udev rules on the host create; a Kolla
  host runs none (os-brick warns of it: bug 1884114). The agent follows that name when it exists, and otherwise finds
  the device in sysfs (`/sys/bus/rbd/devices/<N>/pool`, `name`, no `pool_ns`, `current_snap` `-`: the kernel's
  `Documentation/ABI/testing/sysfs-bus-rbd`). No device there: the attach fails and lets go of what it made, as any
  failed connect.
- The release is os-brick's: `rbd showmapped` finds the device, `rbd unmap` ends the mapping (rbd.py:337-371); a
  device still open (the VM not gone) fails the unmap, and the record and the attachment stay for the next cleanup.

**What the hosts need** (the Kolla role does it when `sandredu_cinder_rbd` is true, which follows Kolla's
`enable_cinder` and `cinder_backend_ceph`): the rbd module loaded and persisted (`module-load`); `ceph-common` in the
agent's image (the `rbd` command; Kolla's nova-compute image has it too); `/etc/ceph/<cluster>.conf` and
`/etc/ceph/<cluster>.client.<user>.keyring` in the agent's container (owner root, 0600), copied from
`/etc/kolla/config/sandredu/` or, where they are not, from `/etc/kolla/config/nova/`, where nova-compute's copies are
(each first from a directory named after the host); `<cluster>` and `<user>` are Kolla's `ceph_cluster` and
`ceph_cinder_user`, the user Cinder's RBD connections name in `auth_username`.

**Operator steps for production (not applied):** build the agent image from this branch (`ceph-common` added), then
`kolla-ansible reconfigure -t sandredu` (or a deploy) with Cinder on Ceph in globals (it is, inferred from redu's
`ops/CONTROLLER_DISK_CEPH_RUNBOOK.md`); check on a sandbox host that `lsmod | grep rbd` shows the module and that
`docker exec sandredu_agent rbd --id cinder ls volumes` lists the pool (the keyring and monitors work from there).
Then, as a user: a sandbox with a 1 GB volume, a file written on it, the sandbox deleted, a second sandbox with the same
volume reads the file; `rbd showmapped` on the host empty after each delete.

**Only production can show**: that `rbd map` from the agent's container (privileged, the host's network and `/dev`)
completes with the host's udev answering it (inferred: the container shares the host's netlink, where the host's udev
announces the device; with no udev at all, `rbd map` waits for it), that the hosts' kernels map the images Cinder
creates (Cinder's default features: layering, exclusive-lock, object-map, fast-diff, deep-flatten; Ubuntu 24.04's
6.8 kernel takes them, inferred), the keyring's caps for `rbd map` (a `profile rbd` user can map), and the
attach time. Unit tests with fakes: `tests/unit/test_volumes_rbd.py`, `test_kolla_role_vars.py`,
`test_kolla_role_configs.py`.

## Not built yet

Read-only attachments (Firecracker cannot change a drive's read-only flag in a running VM); encrypted volumes; volumes
on Cloud Hypervisor and QEMU; a create with volumes on the warm path (it takes the cold path; a sandbox from a warm VM
attaches after its create instead); a sandbox booting from a volume. A volume with a file on it that a loop device uses
as its backing file does not detach: the unmount stays busy, 409, and 502 with force (no process holds it), and the
volume stays. A mount of the volume in a mount namespace that no process is in any more (kept by a bind mount of its
`/proc/<pid>/ns/mnt`) cannot be ended from the guest's side: a detach answers 409, also with force (the volume mounted
again in the sandbox), and the volume stays until the sandbox goes. Mounts put back after a refused detach keep only
read-only of their options (`noatime`, `nosuid` and the like are dropped), and not how they propagate (shared or slave
mounts; the stock guest makes none). A sandbox's delete does not stop what uses an
overlay with a layer on the volume (its files show the overlay's numbers, not the volume's): the volume's filesystem is
synced, but not cleanly unmounted, before the VM goes. A process with the volume's device itself open (a `dd` to
`/dev/vdc`, not a file on it) is not looked for: the detach goes ahead under it (the stock guest kernel lets no process
open a mounted device for writing, so that takes a volume its user unmounted). On btrfs only holders of the subvolumes
mounted from the volume are found, by what their mount points stat to: a holder in a nested subvolume keeps the unmount
busy (the detach answers 409 or, with force, 502), and a filesystem mounted over a directory above such a mount point
would be read in its place. Filesystems without a `/sys/fs` entry (vfat, exfat and the like) count as out once no mount
of them is listed. Building os-brick's connector when the agent starts, so the first create with a volume does not pay
for it (415 to 424 ms, above).

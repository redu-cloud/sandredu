# Snapshots that start on any host

A user snapshot holds a sandbox's memory, disk and CPU state. Without the options on this page it starts new sandboxes
only on the host it was taken on: its files are there, and a memory snapshot restores only on the CPU its guest was
started with. Two options take both limits away. No start waits for either of them.

- **One CPU for every sandbox** (`[firecracker] cpu_template`): every host gives its sandboxes the same CPU, the one that
  all of them have.
- **Copies made ahead** (`[snapshots] copies`): each new snapshot is copied to that many other hosts in the background. A
  sandbox from it starts on any host that has it, where it gets the most CPU. With one less than there are hosts, many
  sandboxes from one snapshot use the CPUs of all of them.

Firecracker only, as user snapshots are.

## Turning it on

1. On every sandbox host, in the agent's container: `sandredu-manage cpu show > <host>.json`. It only reads.
2. Anywhere: `sandredu-manage cpu common <host>.json ... > cpu-template.json`. It refuses hosts that cannot share a CPU
   (different vendors, or a difference it does not know), and says which leaf.
3. The same file on every host, named by `[firecracker] cpu_template`. With Kolla: put it at
   `/etc/kolla/config/sandredu/cpu-template.json` and set `sandredu_cpu_template: "yes"`.
4. `[snapshots] copies` on every host, the conductors' included, for example 1 (Kolla: `sandredu_snapshot_copies`). The
   data path has to be on (`[agent] data_path_port`, `[data_path] secret`).

**The template's change builds every template's snapshot anew** on each host, as a new Firecracker does. Warm VMs built
for the CPU before are replaced over the next warm plans, once their host says its new fingerprint: each warm VM's
row keeps the one it was built for (`decision.fingerprint`; a release that did not record it had only the hosts' own CPUs).

**Snapshots from before never get a copy.** Each keeps the CPU its sandbox was started with, so it starts on its own host
only, as before. The same goes for every snapshot taken later of a sandbox that started from one of them: the CPU goes along
from snapshot to snapshot. To have a snapshot that starts on any host, make its sandbox anew from a template and take the
snapshot of that.

`GET /v1/hosts` then shows the same `fingerprints` for every host (`fc<version>-cpu-<12 hex digits>`). A host that lacks
something of the template logs an error that names it and goes on with its own CPU and fingerprint: its sandboxes work,
and their snapshots start only there. `capacity.snapshot_copies` says whether a host makes and gives copies.

**Adding a host with a lesser CPU** needs a new template, made of all hosts again. A snapshot keeps the CPU it was taken
with, and starts where it did before, on every host that can still give that CPU. It gets no copy on the hosts that
came since.

## The CPU

`sandredu/engines/common_cpu.py` takes what KVM says it can give a guest on each host, and makes of it:

- every set of features (CPUID leaves 1, 6, 7, 0xd, 0x80000001 and so on): what all hosts have, each register whole;
- the last leaf, and the address widths: the least of them;
- the saved state (XSAVE) of the components left, and its size;
- the name (family, model, stepping): the host's with the fewest features;
- `IA32_ARCH_CAPABILITIES`: a CPU is called safe from a fault only when all of them are, and weaker when one is, so a guest
  protects itself for every host it may come to;
- no nested virtualization: what it can do differs by host, and Firecracker does not save its state;
- the clock, below.

A snapshot also has registers that some hosts' KVM does not know. One that the guest never used (it is 0) is left out at a
start there; with any other the start fails (Firecracker patch 0002), and a copy that fails so is never offered.

Leaves that only describe a CPU (caches, topology, frequencies) stay each host's own. A leaf it does not know that differs
is an error, never a guess.

What it costs: a feature that only some hosts have is in no sandbox, and mitigations that only one host's CPU needs are on
everywhere. Compare `cpu show` of the hosts before turning it on. Two that Intel's older CPUs lack: AVX-512, and SMAP,
which protects a guest's kernel from the guest's own programs (not one sandbox from another).

**Measure system calls on every host before turning it on.** When one host's CPU says that its return predictor may fall back
on the others (RSBA in `IA32_ARCH_CAPABILITIES`: Intel's Skylake generations), the shared one says so on every host. A
guest's kernel then counts it among those open to Retbleed and guards with IBRS, a register write at each entry, instead of
retpolines, on an older host too, which does not need it. On such an older one (kernel 6.18, 2 vCPUs, two runs of five
turns, the middle) a million small reads took 51 and 53 % longer than with the host's own CPU, 1,000 processes 55 and 56 %,
git 44 and 22 %, npm 19 and 14 %; hosts that guard that way already showed no difference beyond the noise.
`[firecracker] guest_boot_args = spectre_v2=retpoline`, alike on every host, brings the retpolines back: small reads 2 % less
than with the older host's own CPU, processes 7 %, git 10 % and npm 7 % more (two measurements of the same guards differed by
up to 8 %); on the others small reads 13 to 29 % less. On those the guard against Retbleed goes, and one against BHI comes,
which IBRS does not give ("BHI: Vulnerable" with it). The others stay ([operator guide](admin/operator-guide.md), "Cheaper
system calls in sandboxes").

**A guest knows a weakness by what the shared CPU says and by its model number**, which is that of the host with the fewest
features. One that Linux knows by the model alone, and only of a newer host's (ITS, for example), is not guarded against in
the guest. Compare what `grep . /sys/devices/system/cpu/vulnerabilities/*` says in a sandbox on each host before and after.

## The clock

Linux reads time from the CPU's cycle counter (the TSC) when the CPU says it keeps one rate for good. Two hosts' rates
differ, and only some CPUs can scale a guest's: a guest moved to another host would run its clock some percent fast or
slow. So, unless every host can scale (`tsc_scaling` in `cpu show`):

- the template takes the invariant TSC bit away (0x80000007 EDX bit 8), and Linux reads time from kvm-clock, which KVM
  adapts to each host. A read stays in user space (vDSO);
- the guest kernel gets `lapic=notscdeadline`, so that its timers are set in nanoseconds. It measures their rate once, in
  its first 100 ms or so, which a busy host can disturb: the build of a template reads what it found (`/proc/timer_list`)
  and boots again, five times at most, while it is more than 0.5 percent off;
- and `tsc=unstable`: it does not take the TSC for a clock at all. Else it would wake twice a second to compare it with
  kvm-clock, in idle sandboxes too;
- Firecracker (patch 0002) does not ask such a host to scale for a guest without that bit, which it otherwise does at a
  restore, and fails;
- Firecracker is not asked to move kvm-clock on by the snapshot's age (`clock_realtime`), which it is for other guests,
  whose clock does not follow it. So for every guest the time since its snapshot did not pass (`uptime`, timers), and its
  time of day is set when it starts.

A program that reads the TSC itself (`rdtsc`) and turns it into time with a rate it measured before is off by the hosts'
difference after its snapshot started on another host.

## The copies

Every 15 seconds the leading conductor (`copy_snapshots`) looks for available snapshots with fewer copies than
`[snapshots] copies`, the newest first. A copy goes to an enabled host with the snapshot's fingerprint: to one whose disks
share blocks before one that copies a whole disk for each start ([shared-disks.md](admin/shared-disks.md)), and of those to
the one with the most room. Each host makes or gives one at a time, and a snapshot waits for a host that shares blocks and
is only busy with another copy: a copy stays where it was made. A failed one is tried again after 5 minutes, then after
twice as long each time. A fork's snapshot, which lives for seconds, gets none.

- **Room.** A host gets no copy that leaves less than `copy_keep_free_percent` (35) of its state filesystem free. When 5
  percent less than that is free, it gives up its oldest copy, one each pass. The snapshot itself never goes, and a copy
  whose snapshot's own host is down stays, however short the room: it may be all there is.
- **Speed.** At most `copy_mb_s` (40) MB a second, written to the disk as it comes: 4.6 GB, a used sandbox of 4 GB, take
  about two minutes, and a second copy comes after the first. Until one is ready every start is on the snapshot's own host.
  Holes in the files stay holes, and the root filesystem is not sent when it is a Glance image: the new host links its own.
- **Ready** means tried: the new host loads the copy into a VM that never runs. Only then do starts go there. A copy whose
  files are gone from its host is made again, once the snapshot's own host is up.
- **Start.** A create from a snapshot goes to its own host or to one with a ready copy, whichever has the CPU for it
  ([placement.md](placement.md), "Where a sandbox gets its CPU"). With `[seam] place_by_cpu` off, or while a host does not
  say how busy it is, it goes to a copy only when the snapshot's own host is down, disabled or full. The host of a copy is
  asked first whether that still starts there (one that does not is left out, not removed), and one whose disks do not
  share blocks ([shared-disks.md](admin/shared-disks.md)), where every start writes a whole disk, is taken only while it has
  room.
- **Delete** removes the snapshot and every copy. A host that was down meanwhile removes its own once it reports it.
- **A decommissioned host** (`sandredu-manage host delete`): its snapshots with a ready copy live on there.
- **Usage**: `size_bytes` is the snapshot's, whatever copies there are.
- **`copies = 0` again** makes no new ones. Those there are stay, and go with their snapshot or when room is short.

Admins see the copies in `GET /v1/snapshots/{id}` (`copies`: `host`, `status` copying, ready or failed, `fault`), and start
the snapshot on the host of any of them by naming it (`{"snapshot": "<id>", "host": "<host>"}`): the way to see that each
works.

## Between two hosts

A snapshot has the memory of somebody's sandbox, so copies go over TLS only, also where the data path is plain HTTP:

- each agent makes a key and a certificate when it starts, in memory only, and serves them on its data path port to
  connections that begin with a TLS handshake. Where the data path has a certificate already, that one is used;
- the conductor asks the snapshot's host for it (over the message bus) and gives its sha256 to the new host, which talks
  to no other certificate, and sends nothing before it has checked it;
- the new host shows a token for this one copy, made from its own data path key. The snapshot's host gets only the
  token's hash, so what crosses the bus lets nobody who reads it have a snapshot (who can send on the bus can, as they
  can run a command in any sandbox). It ends with the snapshot, with the next offer of it, or after two hours;
- the host answers only for the files that the snapshot's `snapshot.json` names, and the new host writes only plain files
  of one new directory, no more bytes than it has room for, and gives up after a time that follows from the size. They are
  on its disk (`fsync`) before the copy counts.

## Going back

A release from before this page refuses the database (`db sync`: "Can't locate revision '0018_snapshot_copies'"). Before
its deploy, with this release's image: `sandredu-manage db stamp 0017_sandbox_warm_networks`. It changes no table; the
older release does not look at the one that is new, and `db sync` of this release takes it up again. Until then the older
conductor removes the copies as files it does not know: with a host down whose snapshots live only in their copies, delete
that host first (`sandredu-manage host delete`): its snapshots then belong to the hosts that have the copies, and stay.
Snapshots taken with a `cpu_template` start nowhere under the
older release; they are not lost, and start again after going forward.

## Tests

`tests/unit/test_common_cpu.py`, `tests/unit/test_snapshot_copies.py` (two agents, real TLS). With real VMs:
`tools/check_any_host.py`.

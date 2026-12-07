# Elastic sandboxes

Asked for on 2026-11-14 (D13): elastic sandboxes, scaled up and down. Read as: a running sandbox's own vCPUs and memory change after create, up and down (Q20 asks whether it meant
more than that). This page starts with what the engines and the guest can do; the design follows from it.

## What the engines can do

Code and docs at the refs pinned in `docs/upstream-refs.md`.

Firecracker v1.17.0:
- Memory: virtio-mem. The hotpluggable region (`total_size_mib`; blocks of 2 MiB, slots of 128 MiB by default) is
  set before `InstanceStart`, and a VM restored from a snapshot keeps the region saved in it
  (firecracker@29d66eb:docs/memory-hotplug.md:43,99-100). It is apart from the boot memory: only the region plugs and
  unplugs (:51). `PATCH /hotplug/memory` with `requested_size_mib` moves the target; the guest plugs or unplugs
  blocks on its own time and `GET /hotplug/memory` shows `plugged_size_mib` (:160-209). An unplug needs the guest's
  cooperation (:209). The guest needs x86_64 kernel 5.16 or later with `CONFIG_VIRTIO_MEM`, and
  `memhp_default_state=online_movable` on its command line for memory to come online and be removable (:28, :237).
- vCPUs: no hotplug. `/machine-config` is pre-boot only
  (firecracker@29d66eb:src/firecracker/swagger/firecracker.yaml:476); the device hotplug of v1.17.0 is for PCI virtio
  devices, as a developer preview (docs/device-hotplug.md:1).
- Balloon: inflated or deflated before or after start (swagger :108).

Cloud Hypervisor (v54.0, the agent image's; docs at main 9ba619f and v54.0):
- vCPUs: added and removed with `resize` (`desired_vcpus`) up to the `max` given at boot; the guest offlines removed
  vCPUs itself (cloud-hypervisor@9ba619f:docs/hotplug.md:26-43). **Measured** after a restore
  (`docs/measurements/vm_elastic_probe_ch_2026-11-14.json`, variant cpu-hotplug): the guest saw the added vCPU 16 ms
  after the call, brought it online in 275 ms, and a removal took it out within a second.
- Memory: `hotplug_size` at boot; with the ACPI method memory is only added (a reduction waits for a reboot), with
  virtio-mem it is added and removed, a removal possibly in part (:46-113). virtio-mem moves in 2 MiB blocks in a
  region aligned to 128 MiB (cloud-hypervisor@v54.0:virtio-devices/src/mem.rs:53-55); `vm.info` gives the guest's
  memory as `memory_actual_size`, the boot memory plus what is plugged, less any balloon (vmm/src/lib.rs:2868-2874).
- Restores: sandredu restores with `memory_restore_mode: CopyOnWrite` (`sandredu/engines/cloud_hypervisor.py`), and
  resizable RAM (`hotplug_size`, virtio-mem) makes Cloud Hypervisor fall back to copying the memory file
  (cloud-hypervisor@v54.0:docs/snapshot_restore.md:162-169); that copy reads only the file's data extents
  (vmm/src/memory_manager.rs `fill_saved_regions`, with `next_data_extent` of vmm/src/sparse.rs:24). **Measured** (the
  same file, 1 vCPU and 512 MiB, three restores each): a plain VM restored in 13 to 19 ms with 1 MiB private; one with
  a virtio-mem region in 116 to 924 ms with 513 MiB private (its log: "falling back to copy"); the same with the
  memory file made sparse after the snapshot (512 MiB, 57 MiB of data) in 30 to 34 ms with 73 MiB private. A balloon
  keeps the copy-on-write restore (17 to 25 ms, 7 MiB), but the guest booted at the top of its range has less of its
  memory (MemTotal 454 and 344 MiB available at 512, against 480 and 454), its resizes took 106 to 829 ms (virtio-mem
  21 ms), and a shrink under use (600 MiB in tmpfs at 1024 MiB, 512 asked, 10 s) took free pages until the guest
  killed a process and its agent's connection closed, where virtio-mem stopped at 768 MiB with the guest answering.

QEMU (8.2.2, Ubuntu's package in the agent's image; `docs/measurements/vm_elastic_probe_qemu_2026-11-14.json`,
q35, three boots each):
- vCPUs: `-smp 4` with `maxcpus=1` on the kernel's command line boots one vCPU online and four present; the guest
  brings one more online in 22 ms under KVM and 993 ms under TCG, and offline in 24 and 278 ms (**measured**).
- Memory: `-m 512M,maxmem=2048M` and a `virtio-mem-pci` device of 1536 MiB; `qom-set` of its `requested-size` plugs
  and unplugs in 23 ms under KVM and 44 to 108 ms under TCG, `qom-get` of `size` reads what is plugged, and the
  guest's MemTotal follows (**measured**). maxmem puts the device above 4 GiB, and the guest then maps a 64 MiB
  software IO TLB (bounce buffer): MemTotal 416 MiB at 512 against 480; `swiotlb=noforce` on the kernel's command line
  leaves it out (481). Its virtio devices do not use the DMA API (no `VIRTIO_F_ACCESS_PLATFORM`), so they need none
  (**inferred** from the guest kernel's virtio ring code, not pinned here). **Measured** with it through the API: an
  elastic QEMU template's VM passed `tools/check_engine_e2e.py` (DNS, an allowed HTTPS site 200, a refused one and the
  metadata address refused, files in and out; `docs/measurements/vm_e2e_904c614_qemu_tcg_elastic.json`).
- Boots: the elastic command line took about 100 ms longer under TCG (2164 to 2290 ms against 1946 to 2142) and KVM
  (574 to 720 against 536 to 652). There is no memory snapshot on this engine: every VM boots, so its range is on
  QEMU's command line at every boot.

## The guest

The stock template's kernel (vmlinux-6.18.56, its embedded config; **measured**,
`docs/measurements/guest_kernel_6.18.56_elastic_config.txt`): `CONFIG_VIRTIO_MEM`, `CONFIG_MEMORY_HOTPLUG`,
`CONFIG_MEMORY_HOTREMOVE`, `CONFIG_VIRTIO_BALLOON`, `CONFIG_HOTPLUG_CPU` and `CONFIG_ACPI_HOTPLUG_CPU` are on; new
memory stays offline by default (`CONFIG_MHP_DEFAULT_ONLINE_TYPE_OFFLINE`), so the template's boot arguments or the
guest agent have to bring it online.

## Sizes in sandredu

- A snapshot has one size. On Firecracker the machine config is set when the template boots
  (`sandredu/engines/firecracker.py:266`) and the snapshot keeps it, so every VM restored from it has that size; the
  agent builds one snapshot per template and size (and, for an elastic template, per range).
- Each VM's cgroup gets `cpu.max` = its vCPUs and `memory.max` = its memory plus overhead
  (`sandredu/engines/firecracker.py:172-173`, `cloud_hypervisor.py:134-135`, `qemu.py:208-210`).
- A create accepts 1 to 64 vCPUs and 128 MiB to 256 GiB (`sandredu/api/app.py:680-681`), the seam decides the size,
  quota is checked on it, and a warm VM is claimed only with the same template and size (`app.py:716`).

## Status

Built for Firecracker (2026-11-14): the template's range in `extra.elastic`, its build, the resize action through the
conductor (Placement), the agent and the owner process, the client, CLI and SDK (`docs/reference/api.md`, action
`resize`). One read-only review found ten defects (one high: a failure after the VM grew set the booking back while
the VM kept more), all fixed with tests that fail on the code before (RUNLOG 2026-11-14). A second review found four
low defects and three nits, fixed too. **Measured** in the test VM at 1e51031
(`docs/measurements/vm_elastic_1e51031.json`; Firecracker 1.17.0, the guest kernel 6.18.56, the template 1 vCPU and
512 MiB, its range up to 4 vCPUs and 2048 MiB): resized to 2 vCPUs and 1024 MiB in 350 ms (the guest saw 2 CPUs online
and MemTotal 992 MiB, from 480), back to 1 and 512 MiB in 390 ms (480 MiB again), memory alone to 1024 MiB in 159 ms;
Placement booked each size; with a CPU brought back online as root and two busy loops the guest got 1.0 CPU of time
(the cap holds); a size outside the range 400, a paused sandbox 409; creates from the elastic template took the warm
path (29.6 ms against the plain template's 17.7).

Built for Cloud Hypervisor and QEMU (2026-11-14, D13): the same range, API, owner process and Placement;
each engine's build and resize as in the design below (`tests/unit/test_elastic_engines.py`; the Firecracker engine's
resize moved to the shared `base.resize_vm`, its tests unchanged). **Measured** in the test VM through the API
(`tools/check_elastic.py`, the template 1 vCPU and 512 MiB made elastic up to 4 vCPUs and 2048 MiB,
`docs/measurements/vm_elastic_c1c15a8_*.json` and `vm_elastic_2929fb1_qemu_tcg.json`), every check passed on the three
engines: Cloud Hypervisor v54.0 grew to 2 vCPUs and 1024 MiB in 345 ms (the owner process's part 110 ms) and shrank
back in 216 ms; QEMU 8.2.2 under TCG (as on a course cloud without KVM) in 918 and 641 ms (its part 787 and 430 ms: a CPU
online takes most of a second under TCG); Firecracker again after the move, 365 and 409 ms. Each guest saw MemTotal
992 MiB at 1024 and 480 at 512 (QEMU too, with `swiotlb=noforce`), Placement booked each size, and the vCPU cap held
against root (0.98 to 1.04 CPU used). A shrink under use (600 MiB held in tmpfs at 1024 MiB, 512 asked) answered 502
after 20.2 s on each engine with 768 MiB reached, booked and on the sandbox's record, the guest answering; once the
file was gone, 200 at 512. Creates from the elastic templates took the warm path (Cloud Hypervisor 17.3 ms, QEMU 187
ms, Firecracker 150 ms on a host still filling its warm pools; the plain Firecracker template's 20 to 30 ms). Plain
Cloud Hypervisor and QEMU templates passed `tools/check_engine_e2e.py`. The live check found that QEMU could not start
at all next to Cloud Hypervisor's VMs of the same image (an image lock), fixed in 2929fb1. A read-only review of
da64612..c1c15a8 found one medium defect (Cloud Hypervisor refuses a request equal to the last one, so the read-back
after a failure counted the size asked, and a retry of a finished shrink was refused), three low (a size counted
without the VMM's answer was not asked again for that same size, on every engine; no size limit on the sparse rewrite;
the live check kept the agent's configuration, with its passwords, in its results directory) and two nits, all fixed
with tests that fail on the code before. Measured again at 904c614
(`docs/measurements/vm_elastic_904c614_cloud_hypervisor.json`): every Cloud Hypervisor check passed (up 263 ms, down
234 ms, the shrink under use 502 at 768 MiB, the cap 0.99 CPU). A second review, of the fixes, found no high or medium
defect (one low in the live-check script and four nits, fixed).

A range per sandbox (21 Nov 2026, D15; c9c5cff, "The range" below). **Measured** in the test VM through the API
(`tools/check_elastic_ranges.py`, `docs/measurements/vm_elastic_ranges_c9c5cff_firecracker.json`; Firecracker, a
template from ubuntu-node-v2's images with the limits 1 to 4 vCPUs and 512 to 8192 MiB, no warm VMs): created at 512
MiB a sandbox showed `resize` 512 to 2048 and its guest MemTotal 480 MiB; at 1024, 1024 to 4096 and MemTotal 984 (a
1024 MiB boot memory: a 512 MiB floor with 512 plugged shows 992); the first grew to 2 vCPUs and 2048 MiB (200 in
736 ms, MemTotal 2016) and back (1168 ms, 480); 2050 answered 400 naming 512 to 2048, 512 on the second 400 naming
1024 to 4096; the second grew to 2048 (312 ms) and its fork, at 2048, showed its parent's range (1024 to 4096) and
answered 8192 with a 400 naming it. 11 of its 12 checks passed: the fork's growth to its top, 4096, answered 409 (no
room for it in Placement on the test VM's 8 GiB: the range check had passed it). The template's view showed its
limits. Cleaned up (0 sandboxes, the template deleted).

## Design (proposal P27)

### The API

`POST /v1/sandboxes/{id}/action` with `{"action": "resize", "vcpus": N, "memory_mb": M}` (either or both), the action
Nova's servers have too. It answers 200 with the sandbox once the guest has the new size. Errors: 400 for a size
outside the sandbox's range; 409 when the sandbox is not running (paused or suspended: resume it first), still being handed over
from the warm pool, its template is not elastic (or its host built its VM without the range), or another resize or
volume operation runs on it; 409 when its host has no room (no move to another host); 413 over quota; 502 when the VM
did not reach the size (the answer names the size it has, which the sandbox keeps) or the owner process failed with
nothing changed; 500, 503 or 504 when the outcome is not known (the larger size stays booked and counted until the
next resize). `docs/reference/api.md` has the details. CLI `openstack sandbox resize <id> --vcpus N --memory M`, and
the client and SDK.

### The range

A template is elastic when its `extra.elastic` says how far its sandboxes may go: `max_vcpus`, `min_memory_mb` (the
floor) and `max_memory_mb` (the top), all three: the operator's limits. Without it a resize answers 409. A create may
ask any size inside them (vCPUs up to `max_vcpus`, memory from the floor to the top in whole 2 MiB blocks above the
floor), and each sandbox gets its own range from the size it is created at (approved on 21 Nov 2026, D15; code `sandbox_range`, `sandredu/engines/base.py`):

- vCPUs 1 to `max_vcpus`;
- memory up to min(the top, 4 x its create memory), from the lowest floor the 4x rule allows for that top: a quarter
  of it, rounded up to whole blocks above the template's floor, never under the template's floor and never over the
  create memory. The VM boots with that floor as its memory (everything above the boot memory is hot-plugged movable
  memory, which the guest kernel cannot use for itself, and the memory map of what is plugged comes out of the boot
  memory: "Lifting the 4x rule" below).

Under redu's limits for ubuntu-node (1 to 4 vCPUs, 512 to 8192 MiB):

| Created with | Its VM boots with | Its range | Memory plugged at the start |
|---|---|---|---|
| 512 MiB | 512 MiB | 512 to 2048 MiB | none |
| 1024 MiB | 1024 MiB | 1024 to 4096 MiB | none |
| 2048 MiB | 2048 MiB | 2048 to 8192 MiB | none |
| 4096 or 8192 MiB | 2048 MiB | 2048 to 8192 MiB | 2048 or 6144 MiB |

So a sandbox created at a quarter of the top or less can only grow, and one created above it can also shrink to a
quarter of the top. A template whose top is at most 4 times its floor (every elastic template before 21 Nov) gives
every sandbox the template's whole range, as before, with the same snapshot keys. The sandbox's view shows its range
as `resize` (`docs/redu.md` section 8), and a resize outside it answers 400 naming it. The range a sandbox has is the
one its VM was built with, as its host's agent reports it (a cold build's answer, from the snapshot's record; a warm
claim's answer), kept in the row's `decision.elastic`: a fork, or a sandbox made from a snapshot, has its source's
range (a sandbox created at 1024, grown to 2048 and forked: the fork is at 2048 with 1024 to 4096), and a warm VM built
before `set-elastic` changed the template keeps its range. A sandbox from before the range was recorded is checked
against its template's range at the template's own size, as before, and its view shows `resize: null`. The engines
need the range when the VM boots, and the snapshot of each size holds it:

- Firecracker: the template boots, for each size, with `max_vcpus` vCPUs and that size's floor (`min_memory_mb` of
  the range the agent passes the engine) as boot memory plus a virtio-mem region up to that range's top (in whole 128
  MiB slots), with `memhp_default_state=online_movable` on the kernel's command line. Before its warm-up and snapshot
  the guest gets `memory_mb - min_memory_mb` plugged and its vCPUs above `vcpus` offline, so every VM restored from it
  starts at that size, as before. A host whose
  Firecracker runs without the jailer's cgroup (`cgroup_limits`) builds its snapshots without the range: there the
  vCPU cap could not hold.
- Cloud Hypervisor: `cpus` boot and max `max_vcpus` with `maxcpus=<vcpus>` on the kernel's command line (the rest stay
  offline from the start), `memory` size `min_memory_mb` with `hotplug_method: VirtioMem` and `hotplug_size` the range
  above it in whole 128 MiB slots, and `memhp_default_state=online_movable`. Before the warm-up its own size is
  plugged (`vm.resize` `desired_ram`) and its vCPU count checked. After the snapshot its memory file is written again
  with its zero pages as holes: these VMs restore by a copy, which then reads only data (measured above: 30 to 34 ms
  and 73 MiB private per VM, against copy-on-write's 13 to 19 ms and 1 MiB). A resize sends no request equal to the
  last one (Cloud Hypervisor refuses it: cloud-hypervisor@v54.0:virtio-devices/src/mem.rs:223-227; the last request is
  in `vm.info`'s config, vmm/src/vm.rs:2130-2138). Without the cgroup limits (`[cloud_hypervisor] cgroup_limits`) it
  builds without the range.
- QEMU: every boot (each VM boots: there is no memory snapshot) gets `-smp <max_vcpus>`, `-m <min>M,maxmem=<min +
  region>M` and a `virtio-mem-pci` device of the region with `requested-size` the template's memory above the floor,
  and the kernel arguments `maxcpus=<vcpus> memhp_default_state=online_movable swiotlb=noforce`. A VM is handed out
  only once the guest has plugged that memory; the template's validation boot also checks its vCPU count. Without the
  cgroup limits (`[qemu] cgroup_limits`), or on the microvm machine (no PCI), it builds without the range.

### vCPUs

A resize sets the VM's cgroup `cpu.max` (the limit every VM already has) to N CPUs' worth of time, and brings guest
vCPUs above N offline or back online, through the guest agent as root and from an empty env, as the volume scripts
run. Every engine keeps `max_vcpus` vCPU threads and the offline ones stay idle. Root in the guest can bring a CPU
back online, but the cgroup still holds the sandbox to N CPUs of time: the cap is what enforces the size, and the
guest's online count is what `nproc` reports. Cloud Hypervisor's own vCPU hotplug works after a restore (measured
above), and was the first plan for it and QEMU (`device_add`); it is not used: the cap would still be what holds the
size, the guest's step is then a wait for the new CPU, an online that took 275 ms against 22 to 31 ms for a CPU that
was offline, and a removal that the guest finishes on its own time, and one path for the three engines keeps one set
of failure cases (the owner process's, reviewed twice for Firecracker).

### Memory

A resize sets virtio-mem's requested size to `M - min_memory_mb` and waits until the guest has plugged or unplugged
that much (Firecracker's `PATCH` and `GET /hotplug/memory`; Cloud Hypervisor's `vm.resize` `desired_ram` and `vm.info`
`memory_actual_size`; QEMU's `qom-set` and `qom-get` on the device), 20 s at most (the guest's vCPU step 10 s; a
resize that fails slowly can outlast the API's 60 s call, and then the larger size stays). The cgroup's `memory.max`
goes up before memory is plugged and down after it is unplugged. Shrinking needs the guest's cooperation: blocks
holding pages it cannot move stay plugged; the answer then gives the size reached, and the sandbox and its allocation
keep it.

### Placement, quota and the record

- A resize is taken under the sandbox's row (`resizing_at`, migration 0009; one at a time across API workers, one an
  API worker left behind taken over after 10 minutes), and the size is read under the take.
- Up: quota is checked for the difference (413), then the conductor books the larger size in the sandbox's allocation
  on the providers that hold it (`VCPU` and `MEMORY_MB` on Nova's compute node in shared mode, `MEMORY_MB` alone with
  `[placement] book_vcpus = false`; sandredu's own classes otherwise), as `grow_disk_allocation` does for disk; a
  host without room answers 409 and nothing changes. The larger size is written to the row at once, and quota is
  checked again with it: two growths at once could each pass alone; quota is checked again for what grew, and one or
  both give their growth back (413).
- Then the owner process changes the VM and answers with the size it has after. That size is booked and written,
  also when it is not the size asked (502 naming it): a shrink the guest could not finish, a growth it did not plug in
  time, or a failure after something changed (the guest's vCPU step failed after the caps grew: the count and the
  cap go back, the memory stays as it went).
- A failure that left the VM as it was (a refusal, or one before anything changed) gives the booking back. One whose
  outcome is not known (a timeout, an error inside the owner process) keeps the larger size, booked and counted, until
  the next resize sets it right; asking for the size the row says still goes to the VM, which may differ, and when the
  engine counted that size without the VMM's answer it asks the device again for it.
- A sandbox claimed from the warm pool is resized only once its allocation has moved to its project (the claim's
  move writes back what it read, over a booking made meanwhile): 409 until then, for a moment after the create.
- The sandbox's row holds its current `vcpus` and `memory_mb`; its event log gets `sandbox.resized` (from, to, the
  time it took, an error if any). One resize at a time per sandbox in the agent too, with its volume attaches and
  detaches.

### Not in the first build

- Creates at another size than the template's from an elastic template's warm VMs (claim, then resize): the warm
  pools stay per size.
- Scaling by load (a seam hook could ask for resizes later), and more or fewer sandboxes (horizontal, Q20).
- Moving a sandbox to another host when its own has no room.

## Making an existing template elastic (production's ubuntu-node, 21 Nov 2026)

redu's limits for ubuntu-node: 1 to 4 vCPUs and up to 8192 MB. Nothing here was applied to production.

**What makes a template resizable** (code): `extra.elastic` with all three of `max_vcpus`, `min_memory_mb` and
`max_memory_mb` (`base.elastic_setting` and `base.elastic_range`, `sandredu/engines/base.py`), checked at the
template's own size: `max_vcpus` from its `vcpus` to 64, `128 <= min_memory_mb <= memory_mb <= max_memory_mb`, the
memory sizes `min_memory_mb` apart by whole 2 MiB blocks (since 21 Nov no quarter rule at the template: each sandbox's
range keeps it, "The range" above); an engine that can resize (the API's
`check_elastic`); and, on each host, an engine instance that can hold the range (Firecracker with the jailer and
`[firecracker] cgroup_limits`, both on by default and in the Kolla role; a host without them builds without the range,
and its sandboxes answer a resize 409). A VM gets the range when it boots, so only VMs built after the template got it
are elastic.

**What production's ubuntu-node is** (inferred, not read from production: redu-webservice's
`ops/openstack-upgrade/production/sb-template.sh` created it without `--vcpus` or `--memory`, so at `[seam]`'s defaults,
1 vCPU and 512 MiB, which its WINDOW.md E10 confirms, "a 512 MB VM"; `sb-config.sh` sets Firecracker, the jailer on and
`sandredu_warm_per_template: 1`). Its kernel is vmlinux-6.18.56 (sha256 af348226...), the kernel every elastic
measurement above used, with virtio-mem and CPU hotplug on; Firecracker v1.17.0 is the agent image's pin, as measured.

**What the per-sandbox range gives it** (code, 21 Nov; the options A, B and C of the first version of this page are
replaced by it and by the measurement in "Lifting the 4x rule" below): the limits as they are, `--max-vcpus 4
--min-memory-mb 512 --max-memory-mb 8192`, with every create from 512 to 8192 MiB accepted, and each sandbox's range
from its create size (the table in "The range": 512 to 2048 for a sandbox created at 512, 2048 to 8192 for one created
at 2048 or more). The template's own size stays 512 MiB, so a create that names no size gets what it gets today.

**Operator steps for production (not applied; the rollout and its timing are the operator's).**

1. Deploy this branch's code to the API, conductor and agents before step 3 (the agents compute each size's range for
   its snapshot and report it; an agent older than the API would build ranges the API does not show). The owner
   processes, in the vmm container, answer a warm claim with their VM's range only once the vmm runs this code, and a
   vmm restart ends the sandboxes on its host, so it waits for a moment when none matters. Until then the API records
   the range it computes from the create size, which is the VM's except for a warm VM built before step 3 and claimed
   before its replacement (step 5): such a sandbox shows a range, and its resizes answer 409 "built without an elastic
   range" (redu's `RESIZE_NOT_AVAILABLE`).
2. Check that the agents can hold the range: in each agent container, `[firecracker]` in
   `/etc/sandredu/sandredu.conf` has `use_jailer = True` and no `cgroup_limits = False`.
3. Set the limits: `docker exec sandredu_conductor sandredu-manage template set-elastic ubuntu-node --max-vcpus 4
   --min-memory-mb 512 --max-memory-mb 8192`. It refuses (exit 1, naming them) while live sandboxes or snapshots of
   ubuntu-node are outside the limits (more than 4 vCPUs, or memory outside 512 to 8192 MiB): their forks, creates from
   their snapshots and resizes would be refused after it. Let them end, or add `--force`. It prints the template, its
   id (unchanged) and the limits.
4. Wait 20 s (API workers keep a template for `[api] template_cache_s`, 10 s, and refresh it in the background), then
   `openstack sandbox template show ubuntu-node` shows the limits in `elastic`.
5. The next warm plans (every `[conductor] warm_plan_interval`, 10 s) build a warm VM per host beside the old one; each
   host first builds the elastic snapshot of the warm size (512 MiB: a boot with 4 vCPUs and a 1536 MiB hotplug
   region, the range 512 to 2048), and the old warm VM goes once the new one is ready (conductor log: "was built for
   another elastic range: replaced"). A host with no room for both replaces its warm VM in place (one plan without
   it). `GET /v1/hosts` shows the warm counts. Other sizes build their snapshot at their first create, cold, as today
   (2048 MiB: a boot with 2048 MiB and a 6144 MiB region).
6. As a user, two sandboxes: one created with no size (`resize` in its view: 512 to 2048 MiB, 1 to 4
   vCPUs), resized to 2 vCPUs and 2048 MiB (`nproc` 2, MemTotal about 2000 MiB in the guest), to 4096 (400 naming its
   range), back to 1 and 512; one created with 2048 MiB (`resize`: 2048 to 8192), resized to 8192 (MemTotal about
   8100 MiB; its host needs 8 GiB free in Placement) and back to 2048. Delete both.
7. redu's side: `docs/redu.md` section 8 (its resize bounds from the sandbox's `resize`).
8. Back out: `sandredu-manage template set-elastic ubuntu-node --off`; the warm VMs are replaced the same way, and
   elastic sandboxes still running keep their VM and range (they still resize); new ones are plain.

**Only production can show**: that its agents build the elastic snapshot (their configuration and CPUs; measured only
in the test VM), the replacement's timing on its three hosts with `sandredu_agent_max_sandboxes: 10` (a warm VM beside
the old one for a moment), and a resize as a user there. Unit tests: `tests/unit/test_elastic_set.py`.

## Lifting the 4x rule (measured 21 Nov 2026): not lifted

D15 (2): lift the rule, so a sandbox created at 512 MiB can grow to 8192 and back, if the guest can keep the memory
map of what is plugged inside the plugged memory (`memory_hotplug.memmap_on_memory`) and a measurement shows it sound.
It cannot, and it is not: the rule stays, and `sandbox_range` keeps it for every sandbox.

**What the guest and the VMMs support** (code). Production's guest kernel, vmlinux-6.18.56 (sha256 af348226...), has
virtio-mem, `CONFIG_MHP_MEMMAP_ON_MEMORY=y` and no ACPI memory hot-plug (`# CONFIG_ACPI_HOTPLUG_MEMORY is not set`,
`docs/measurements/guest_kernel_6.18.56_elastic_config.txt`). Firecracker hot-plugs memory through virtio-mem
(firecracker@29d66eb:docs/memory-hotplug.md:1-14; its API has no other memory device); Cloud Hypervisor's other method, ACPI, cannot take memory away (above)
and needs that missing ACPI option; sandredu uses virtio-mem on all three engines. In the kernel, the memory map goes
into the added memory only for a caller that asks with `MHP_MEMMAP_ON_MEMORY` (linux@v6.18.56:mm/memory_hotplug.c:1566-1568):
ACPI memory hot-plug asks (drivers/acpi/acpi_memhotplug.c:214), virtio-mem does not
(drivers/virtio/virtio_mem.c:656-657, `MHP_MERGE_RESOURCE | MHP_NID_IS_MGID` only). So `memmap_on_memory=1` changes
nothing for virtio-mem's memory. (Firecracker's guide suggests `memory_hotplug.memmap_on_memory=1
memhp_default_state=online` when hot-removal is not needed and the region can be much bigger than the normal memory,
firecracker@29d66eb:docs/memory-hotplug.md:224-227; with this kernel's virtio-mem that does not apply either.) The
kernel's own guide puts the usual safe MOVABLE:KERNEL ratio at 3:1, "or even 4:1", and says the kernel can crash when
it runs out of memory for unmovable allocations while ZONE_MOVABLE still has plenty
(Documentation/admin-guide/mm/memory-hotplug.rst:574-580). Sources: four files of the stable tree at v6.18.56 read
from GitHub (gregkh/linux), sha256 in RUNLOG 2026-11-21.

**Measured** (`tools/probe_elastic_top.py`, `docs/measurements/vm_elastic_top_226afe6_firecracker.json`; the test VM,
Firecracker v1.17.0 with the engine code deployed there, 226afe6, without the jailer; production's kernel and
ubuntu-node's root filesystem; 2 vCPUs; one run per variant, 13:04 to 13:18 UTC). Each variant: a VM restored from a
snapshot built by `FirecrackerEngine.build_snapshot` with a 512 MiB boot memory and a region to 8192 (the quarter
variant: 2048 and a region to 8192, the 4x rule's VM for that top), grown to the top, loaded (1000 processes, 100,000
files on the scratch disk, memory in tmpfs and in a process, sized to what the test VM had free), asked for the floor
under the load (20 s, as a resize waits), unloaded, shrunk to the floor, then grown and shrunk once more idle. Times
are the device and guest part of a resize (Firecracker's `/hotplug/memory` until it reports the size), in the nested
test VM, which was swapping by the third variant (3.4 of its 4 GiB of swap in use):

| Variant | Kernel memory free, at the top idle / with the load | Grow to 8192 | Floor asked under the load | Shrink to the floor after the load / idle | Kernel log |
|---|---|---|---|---|---|
| movable (512 boot, `online_movable`, what sandredu builds) | 313 / 65 MiB of 466 (load: 899 MiB tmpfs, 458 process) | 1.39 s, 1.26 s idle | stopped at 1920 MiB, 16 MiB kernel memory free | 512 in 1.59 s / 12.2 s | clean |
| memmap (the same with `memory_hotplug.memmap_on_memory=1`, read back `Y`) | 313 / **3 MiB** of 466 (load: 1487 tmpfs, 752 process) | 1.58 s, 1.59 s idle | stopped at 2816 | 512 in 2.76 s / 13.0 s | clean |
| auto-movable (`memhp_default_state=online memory_hotplug.online_policy=auto-movable`) | 1439 + 405 / 1071 + 411 (1536 MiB of what was plugged onlined as kernel memory) | 1.47 s, 1.52 s idle | stopped at 4992 | **804 and 800**, not 512: stopped after 60 s, both times | clean |
| quarter (2048 boot, the 4x rule) | 1836 / 1470 of 1976 (load: 2048 tmpfs, 1025 process) | 1.30 s, 1.41 s idle | stopped at 4864 | 2048 in 3.43 s / 9.24 s | clean |

What it shows:

- The memory map stays in the boot memory with `memmap_on_memory=1`: at 8192 both 512 MiB variants had 120 MiB of
  memory map (`nr_memmap_pages`) and the same 313 MiB of kernel memory free, the parameter reading `Y`.
- With 512 MiB of boot memory under 7.5 GiB movable (15:1), every kernel allocation of the load (slab 166 to 229
  MiB, page tables 54 MiB, kernel stacks 16 MiB) came out of the 466 MiB boot zone: it ran down to 65 MiB free, and
  to 3 MiB with a larger load, while 5.1 to 6.0 GiB of movable memory was free. The guest survived both (no failure in
  its kernel log, answering, back to 512 after), at the edge the kernel's guide warns of; a load with more processes,
  files or sockets would meet allocation failures or the OOM killer with gigabytes free. Not sound.
- auto-movable keeps the kernel healthy at any size (it onlines part of what is plugged as kernel memory: 12 of 60
  blocks at 8192), but that part cannot always be given back: after the load, and again idle, the shrink to 512
  stopped at 804 and 800 MiB after 60 s. A sandbox grown to 8192 once could not come back to its floor, and every shrink
  towards it would wait out the resize's 20 s and answer 502. Not sound as it is; a possible option (the
  floor creeping up by what the kernel kept, measured once: 288 MiB) if "up to 8192 from a 512 MiB create" matters
  more than coming back all the way.
- Under the 4x rule (a sandbox created at 2048) the same load left 1470 MiB of kernel memory free; grow 1.3 s, shrink
  back 3.4 s after the load and 9.2 s idle (6 GiB, about 0.19 s per 128 MiB block in the nested VM: within the
  resize's 20 s, but a large shrink takes seconds).
- Unplugged memory goes back to the host (Firecracker's RSS 2024 MiB under the load, 493 after the shrink to 512;
  firecracker@29d66eb:docs/memory-hotplug.md:192-194).

Not measured: Cloud Hypervisor and QEMU (the same guest kernel decides; their virtio-mem drivers are the guest's), a
real `npm install`, open sockets, more than one run per variant, and loads that fill the whole 8192 MiB (the test VM
has 8 GiB in all). What would change the answer: a guest kernel whose virtio-mem driver adds memory with
`MHP_MEMMAP_ON_MEMORY` (none at v6.18.56), then this probe again with `memmap_on_memory=1`: the kernel memory free at
8192 should stay near its 437 MiB at 512 instead of dropping to 313.

### Order of work, and what is to be measured

1. Firecracker end to end (the template build, the engine, the owner process, agent, conductor, API, CLI, client and
   SDK), with unit tests; live in the test VM (done, 1e51031).
2. Cloud Hypervisor and QEMU: what they do measured first (`tools/probe_elastic_engines.py`), then built (above).

To measure: the restore time and memory of a template with more vCPUs and a hotplug region against one without; how
long the guest takes to plug and unplug memory per GiB; whether a guest under load gives memory back.

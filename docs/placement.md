# Placement: sharing a host with nova-compute without double booking

Refs are pinned in `docs/upstream-refs.md`. Labels: **code** (read at the cited line), **measured**, **inferred**.

## What has to be true

A sandbox and a Nova instance on the same host draw from the same CPUs and RAM. Placement must see both, so neither
scheduler can hand out capacity the other already took. sandredu must also be able to say "this host runs sandredu
with engine X" without fighting nova-compute over its own resource provider (RP).

## Facts from the code

F1. **Nova schedules on Placement capacity.** `select_destinations` asks Placement for allocation candidates and only
considers hosts that come back. code: `nova@stable/2026.2:nova/scheduler/manager.py:188` (definition), `:235` and
`:267` (`get_allocation_candidates`). So any allocation on the compute node RP reduces what Nova can place there.

F2. **nova-compute reports VCPU and MEMORY_MB on one root RP per compute node**, with `reserved` from
`reserved_host_cpus` / `reserved_host_memory_mb` and the configured allocation ratios. code:
`nova@stable/2026.2:nova/virt/libvirt/driver.py:9859-9879` (MEMORY_MB with `'reserved': CONF.reserved_host_memory_mb`
at `:9866`, VCPU with `CONF.reserved_host_cpus`); same shape at `nova@unmaintained/2025.1:nova/virt/libvirt/driver.py:9532`.
With Ceph, DISK_GB on each compute RP is the shared Ceph pool, not local disk (same function, the
`has_sharing_provider` note referencing bug 1784020).

F3. **nova-compute does not delete allocations it does not recognise.** In the periodic resource update, for a
consumer that is neither a tracked instance nor a migration, Nova looks the UUID up as an instance; on
`InstanceNotFound` it logs at INFO "has allocations against this compute host but is not found in the database" and
`continue`s. code: `nova@stable/2026.2:nova/compute/resource_tracker.py:1715` (function), `:1768` (log line);
`nova@master:...:1812/:1865`; `nova@unmaintained/2025.1:...:1684/:1737`.
Cost (inferred): one instance lookup in the cell DB plus one INFO line per sandbox per compute host per periodic run
(`[DEFAULT] update_resources_interval`, `nova@stable/2026.2:nova/conf/compute.py:1317`; the periodic also runs at its
default spacing when the option is 0).

F4. **`nova-manage placement audit --delete` DOES delete them.** Any consumer on a compute RP holding VCPU, MEMORY_MB,
DISK_GB (and a few more) that is not an instance or migration of that node is reported as orphaned and, with
`--delete`, its allocations are removed. The code carries `FIXME(sbauza): Possibly use consumer types once Placement
API supports them`. code: `nova@stable/2026.2:nova/cmd/manage.py:2644` (function), `:2661` (FIXME), `:2665`
(`NOVA_RCS`), `:2800` (`--delete`); same at `nova@master:...:2639/2656` and `nova@unmaintained/2025.1:...:2635/2652`.

F5. **Traits set by others on the compute node RP survive.** Nova merges "virt-owned traits plus any externally
defined traits set on the provider that aren't owned by the virt driver". code:
`nova@stable/2026.2:nova/compute/resource_tracker.py:1247-1285` (`_get_traits`; comment at `:1262`). New since
2025.1: nova also stamps `OWNER_NOVA` on providers it creates, code: `nova@stable/2026.2:...:1283`,
`nova@master:...:1315`, absent at `nova@unmaintained/2025.1`. `os-traits` has `OWNER_NOVA` and `OWNER_CYBORG`
(`os-traits@master:os_traits/owner/__init__.py`), "to solve the shared resource class (such as VGPU) problem by each
service recording that they created" (its release note).

F6. **Other services already hang child RPs under Nova's compute node RP: Cyborg.** It finds the root by name
(`GET /resource_providers?name=<hostname>`), creates a child with a deterministic UUID (`uuid3(NAMESPACE_DNS, name)`)
and `parent_provider_uuid` = the compute node RP, then sets inventory and traits on the child. code:
`cyborg@stable/2026.2:cyborg/conductor/manager.py:458` (`_get_root_provider`), `:470` (`_get_sub_provider`), `:480`
(`provider_report`); `cyborg@unmaintained/2025.1:...:382/392/403`. Nova keeps foreign children because it only removes
providers that disappear from the tree its own driver builds (`nova@stable/2026.2:nova/scheduler/client/report.py:1380`
`update_from_provider_tree`, deletions at `:1526-1530` limited to `uuids_to_remove`) (code for the mechanism;
inferred that the libvirt driver never drops a child it did not create, which Cyborg's deployments rely on).

F7. **Placement API is the same in 2025.1, 2026.2 and master: max microversion 1.39.** 1.38 adds a required
`consumer_type` on `PUT /allocations/{consumer}` and `POST /allocations`, returns it from `GET /allocations/{consumer}`,
and lets `GET /usages` filter and group by consumer type. code: `placement@{stable/2026.2,master,unmaintained/2025.1}:
placement/microversion.py:92,102`; `placement@stable/2026.2:placement/rest_api_version_history.rst:682-700`.
`GET /resource_providers/{uuid}/allocations` does NOT return `consumer_type` (only `consumer_generation`). code:
`placement@stable/2026.2:placement/handlers/allocation.py:120-150`.

F8. **Nova writes allocations at microversion 1.28, without a consumer type** (`CONSUMER_GENERATION_VERSION = '1.28'`,
`nova@stable/2026.2:nova/scheduler/client/report.py:48`), so its allocations show as `unknown` type in `GET /usages`.

F9. **Nova's unified-limits quota counts every Placement usage of the project**, regardless of consumer type
(`GET /usages?project_id=...` at 1.9). code: `nova@stable/2026.2:nova/scheduler/client/report.py:2606-2613`, used by
`nova@stable/2026.2:nova/limit/placement.py:41-45`. So, in a cloud that counts Nova quota from Placement
(`[quota] count_usage_from_placement` or the unified limits driver), sandbox allocations made under the tenant's
project count against the tenant's Nova cores and RAM. With the default DB quota driver they do not (inferred from the
option's help text, `nova@stable/2026.2:nova/conf/quota.py:255`).

## Design (proposal P7)

Per host, sandredu-agent keeps one child RP of its own under Nova's compute node RP, the Cyborg pattern (F6):

```
<compute node RP>            owned by nova: VCPU, MEMORY_MB, DISK_GB (Ceph or local), traits COMPUTE_NODE, OWNER_NOVA
  `-- <host>:sandredu        owned by sandredu-agent, uuid = uuid5(SANDREDU_NS, "<host>:sandredu")
        inventory:  CUSTOM_SANDREDU_DISK_GB   local disk for templates, overlays, memory snapshots
                    CUSTOM_SANDREDU_SLOT      max microVMs (per-VM host overhead: shim, VMM, jailer, TAP)
        traits:     CUSTOM_SANDREDU_HOST, CUSTOM_SANDREDU_ENGINE_<NAME> per enabled engine,
                    CUSTOM_SANDREDU_FP_<host fingerprint> per enabled engine (engine version + CPU model
                    and flags; snapshots restore only where the fingerprint matches)
```

Names as in the code: `sandredu/placement/client.py:20-33` (resource classes, `CUSTOM_SANDREDU_HOST`,
`engine_trait`, `fingerprint_trait`) and `:345-346` (the traits a host reports); the fingerprint is the engine's
`host_fingerprint()` (`sandredu/engines/firecracker.py:100-112`, `sandredu/engines/cloud_hypervisor.py:95-107`).
Measured in the VM: `CUSTOM_SANDREDU_FP_FCV1_17_0_12FE02BA5821` on the child provider (RUNLOG 00:48 to 00:50).

A sandbox is ONE Placement consumer (`consumer_type: SANDBOX`, consumer UUID = sandbox UUID) with allocations on two
providers of the same tree: `{compute RP: VCPU, MEMORY_MB}` and `{sandredu child RP: CUSTOM_SANDREDU_DISK_GB,
CUSTOM_SANDREDU_SLOT}` (no VCPU with `[placement] book_vcpus = false`: see [No vCPU booking](#no-vcpu-booking)). Candidates
come from one call:

```
GET /allocation_candidates?resources=VCPU:1,MEMORY_MB:512,CUSTOM_SANDREDU_DISK_GB:2,CUSTOM_SANDREDU_SLOT:1
    &required=CUSTOM_SANDREDU_ENGINE_FIRECRACKER&limit=N        (microversion 1.39)
```

Unsuffixed resources may come from several providers of one tree (nested-provider semantics), so the CPU and RAM come
from Nova's RP and the sandredu resources from the child. Nova never asks for `CUSTOM_SANDREDU_*`, so it can never
use the child.

Why this shape:
- **No double booking**: CPU and RAM come from the same inventory Nova schedules on (F1, F2). Measured in the VM
  (RUNLOG 04:05, `scripts/vm/placement-check.sh`): with 4 warm sandboxes holding 2048 MB on the compute node,
  `GET /allocation_candidates` offered exactly the remaining 5381 MB (5382 MB: no candidate).
- **No fight over Nova's RP**: sandredu writes only its own child (inventory, traits). It never edits Nova's
  inventory or traits (F5 says it could add traits, but owning a child is cleaner and needs no generation races with
  nova-compute).
- **Engine and host capabilities live on the child**, so the scheduler filters with `required=` and nothing else.

Capacity modes (config `[placement] capacity_mode`):
- `shared` (default, above): sandboxes and VMs share the host's CPU and RAM dynamically.
- `partition`: the operator carves a fixed slice out of Nova (`reserved_host_cpus`, `reserved_host_memory_mb` in
  nova.conf for that host) and sandredu reports the slice on its child as `CUSTOM_SANDREDU_VCPU` and
  `CUSTOM_SANDREDU_MEMORY_MB`. Custom classes, never VCPU/MEMORY_MB on the child: an unsuffixed Nova request could
  otherwise draw from the child (inferred from nested semantics; the reason is the same one that keeps sandredu's
  disk class custom). Zero interaction with Nova at run time.
- `dedicated`: no nova-compute on the host; the agent creates a root RP `sandredu:<host>` with the same custom
  classes. Same code path as `partition`.
- The slice comes from `[placement] partition_vcpus` and `partition_memory_mb`. `partition` without them is refused
  with an error in the agent log (Placement refuses totals below 1); `dedicated` with 0 takes every CPU and the
  host's memory minus `reserved_host_memory_mb` (code: `AgentManager.partition`, `sandredu/agent/manager.py`;
  unit-tested; neither mode has run on a real host yet).
- Hosts may use different modes (since 2026-11-08, issue #21). Each agent reports its mode with its host and puts
  the trait `CUSTOM_SANDREDU_MODE_<MODE>` on its child. The scheduler asks Placement once per mode its usable hosts
  use, maps each answer only to hosts of that mode, and books each host in its own classes; the allocation heal and
  `sandredu-manage host delete` use the host's mode too. Agents that report no mode (from before) count as the
  conductor's `capacity_mode`. Where several modes are in use, each query forbids the other modes' traits
  (`required1=...,!CUSTOM_SANDREDU_MODE_PARTITION,...`): a partition host also answers the shared request, the
  dedicated and partition requests are the same, and Placement cuts its answer at `limit` (50) in a fixed order, so
  other modes' hosts could fill it. The conductor makes the three mode traits first, since Placement answers 400 to
  a trait it does not know (code: placement@f4a89d38:placement/objects/research_context.py:111-113). A host without
  a mode trait (an older agent) matches every query, as before. Unit-tested with a fake Placement that cuts its
  answers; not yet run with two modes on real hosts.

Request groups: sandredu's own classes and the engine trait go in group `1`, so that one sandredu provider gives a
sandbox's disk and slot; in `shared` mode `VCPU` and `MEMORY_MB` stay in the unnumbered group, from Nova's compute
node. In one unnumbered group, a compute node with two sandredu providers (two agents under one Nova compute node,
as in the two-host check) gave disk from one and the slot from the other (measured: RUNLOG 2026-11-07 23:58 to
00:18). A question about one host (warm planning asks so) adds `in_tree1=<its child's UUID>`, so that the host
is in the answer whatever the limit. The UUID is the one the conductor computes from the host name: any
provider names its tree (code: placement@f4a89d38:placement/lib.py:72-73), while the root an agent reports
can be stale (a child is never moved to a new parent) or not a UUID (a second look at the review found
both). Placement answers an unknown provider with no candidates, not an error (code:
placement/objects/allocation_candidate.py:76-77). Names in the query are URL-quoted.

## No vCPU booking

Decided on 4 Dec 2026: stop booking CPU (decision D24 in decisions.md). `[placement] book_vcpus` is `true` by default: a
release with it changes nothing until an operator sets it to `false`. What keeps Nova's VMs first on the CPUs then:
[Nova's VMs first](#novas-vms-first).

**Why.** In shared mode every sandbox books `VCPU` from the compute node inventory Nova's VMs book from (at Nova's
`cpu_allocation_ratio`), so warm and idle sandboxes held room customer VMs could use.
Measured on a live cloud on 4 Dec 2026 (not measured here): a warm VM used
about 48 MiB and no CPU, a used one 274 MiB, while each booked 1 vCPU and 1024 MiB.

**`[placement] book_vcpus`** (read by the conductors; default `true`). With `false`, in shared mode, a sandbox books
`MEMORY_MB` on Nova's compute node and its disk and slot on sandredu's provider, and no `VCPU`: the candidates request
asks `MEMORY_MB` alone in its unnumbered group, and every booking the conductor writes leaves `VCPU` out, for creates
and both kinds of warm VMs (`request_groups`), resizes (a vCPU resize writes nothing on Nova's `VCPU`; a memory
resize still changes `MEMORY_MB`), suspends, resumes and the allocations the reconcile restores (`allocations_for`).
Partition and dedicated modes keep `CUSTOM_SANDREDU_VCPU` on sandredu's own provider, a slice the operator took from
Nova. code: `sandredu/placement/client.py` (`books_vcpus`, `resources_for`, `allocations_for`, `request_groups`,
`vcpus_shaped`, `PlacementClient.change_allocations`), `sandredu/conductor/manager.py` (`resize_allocation`,
`_heal_vcpu_shape`); unit-tested (`tests/unit/test_cpu_booking.py`).
What then holds a sandbox's CPU is its VM's own cgroup (Firecracker under the jailer: `cpu.max` of its vCPUs, code:
`sandredu/engines/firecracker.py` `_spawn`) and, for all of a host's sandboxes together, their weight below. Nova no longer
sees sandboxes in its `VCPU` usage, so it may fill a host's vCPUs with VMs while sandboxes run there (inferred from
F1): the weight is what gives its VMs the CPU then. Memory stays booked, so neither side can take the other's RAM.

**Bookings from before a change.** The reconcile (every `[conductor] reconcile_interval`, on the conductor that holds
its lease) reads each shared host's compute node allocations once and rewrites those of its warm, running and paused
sandboxes whose shape differs from the option: `VCPU` dropped, or booked again at the row's vCPUs when the option is
back on; memory, disk, slot, project and user as they are. Each rewrite is written at the consumer generation it read:
a resize, a claim's move or a delete in between makes it read again, so it never writes over them and never brings
back a deleted allocation. Sandboxes being built or claimed wait for the next pass. A resize also brings its own
sandbox's booking to the option's shape. With the option back on, a compute node whose vCPUs Nova's VMs filled
meanwhile refuses the `VCPU`: those sandboxes stay booked without it, and the reconcile logs one warning per host and
pass until there is room. With the default (`true`) on a cloud that never changed it, the reconcile makes one more
Placement read per shared host and pass (the compute node's allocations) and writes nothing.

**While conductors disagree** (a rollout, or a reconfigure that restarts them one by one):
- A conductor from before this release books `VCPU` at every create and resume and never rewrites shapes. Its resize
  needs both `VCPU` and `MEMORY_MB` in the allocation: on a sandbox booked without `VCPU` it answers 503 ("holds no
  vCPU and memory allocation to resize"; code: `resize_allocation` at e1ab48a). So `false` only once every conductor
  runs this release.
- Conductors of this release with different values: each writes its own shape on creates and resizes, and the
  conductor holding the reconcile lease rewrites the others' to its own at each pass. Nothing fails (a resize on
  either brings the booking to that conductor's shape). Once they agree, one pass settles every allocation and later
  passes write nothing (unit-tested).
- The APIs and agents do not read `book_vcpus`.

## Nova's VMs first

All of a host's sandboxes together use every CPU that nothing else on the host wants, and give way where it does: the VMs of
Nova come first. A fixed cap on all of them (`[agent] sandboxes_cpu_share`, below) holds them back however idle the host is:
eight sandboxes of 2 vCPUs stood at such a cap in most of their waves of work, while up to three times as many of their
threads wanted to run.

**What it does not do.** Without the cap the same eight do about 1.7 times as much there (calculated), the
work of three sandboxes that have their two cores each: four or five of 2 vCPUs at work fill a host of 8 to 12 threads. What
ends that is more hosts ([below](#where-a-sandbox-gets-its-cpu)).

**How.** sandredu-vmm puts the VMs into one cgroup at the top of the host's tree, `/sandredu`, beside libvirt's `/machine`
(Nova's VMs), `/machine.slice` (the containers) and `/system.slice`, and gives it the weight `[agent] sandboxes_cpu_weight`,
10 by default, against the 100 each of those has. The kernel divides a CPU by weight only while several want it, and only
between groups side by side: below the container's own group, where the VMs were before, a weight would set them against the
vmm alone. Each VM keeps the limit of its own vCPUs. The owner processes and the vmm stay in the container's group, with the
weight of any container.

- `[agent] sandboxes_cpu_weight` (0 to 10000; 0: `cpu.idle`, only what nothing else wants) goes to the vmm at every report,
  with the cap below: a change needs the agents' restart only. A group that the vmm has just made weighs 10, whatever is set,
  until the first report. `GET /v1/hosts` shows what is in effect as `capacity.sandboxes_cpu_weight`; null: the VMs are not
  in a group of their own there, and the first lines of the vmm's log say why.
- The group is asked for with `sandredu-vmm --vms-cgroup NAME`, or `SANDREDU_VMM_VMS_CGROUP`. In a container that needs the
  host's cgroup namespace and a writable `/sys/fs/cgroup`, as nova_libvirt has them. The Kolla role sets all three
  (`sandredu_vms_cgroup`, `sandredu` by default; empty: as before), the name by the environment, since the vmm of an older
  image would not start with an option it does not know. A change recreates `sandredu_vmm`, which ends the host's sandboxes.
- The group outlives the container. What ends the VMs with it is the container's own process namespace, and the next start
  removes the empty groups that were left.
- Without a container, under systemd, leave the option out: the tree is systemd's. `Slice=sandredu.slice` in
  `sandredu-vmm.service` and `CPUWeight=10` in that slice do the same for the vmm and its VMs together. **Measured** with two
  plain services of systemd on one CPU, not with the vmm: 0.09 of it for the one in such a slice, 0.89 for the other.

code: `sandredu/cmd/vmm.py` (`own_vms_cgroup`), `sandredu/common/cgroups.py` (`vm_parent`, `set_vms_cpu_weight`),
`sandredu/vmm/server.py` (op `cpu_cap`), `sandredu/agent/manager.py` (`_send_cpu_cap`). **Measured** as root
in a VM with Ubuntu 24.04's kernel 6.8, with the vmm, the jailer and Firecracker themselves: one thread of a sandbox and one of a VM in
`/machine` on the same CPU get 0.09 and 0.91 of it, the sandbox all of it once the other is idle; the end of the container
ends the VMs; with a cgroup namespace of the container's own the VMs run where they did before. The same with the container
made by podman 4.9.3 and crun 1.14.1 under systemd 255, with the options the role gives it, whatever systemd reloads.

**What it does** (**measured**, on two machines).

*Real microVMs* of 2 vCPUs, on a desktop (AMD, kernel 7.0) with 8 threads of 4 cores for them and for two VMs of 1 vCPU
beside them that are half busy. Seconds for one piece of work, all sandboxes at the same moment, under the cap and with the
weight, the middle of two runs of each (of five for compileall, git, npm and the wake-ups with one, two and four sandboxes):

| work | 1 sandbox | 2 | 4 | 8 |
|---|---|---|---|---|
| sha512, two threads | 0.49, 0.46 | 0.61, 0.62 | 1.24, 0.84 | 2.44, 1.81 |
| 1,000 processes | 0.34, 0.35 | 0.51, 0.42 | 0.77, 0.61 | 1.60, 1.24 |
| new memory | 0.15, 0.13 | 0.15, 0.15 | 0.26, 0.21 | 0.49, 0.33 |
| python compileall | 0.30, 0.29 | 0.34, 0.33 | 0.64, 0.50 | 1.32, 0.98 |
| git add and commit | 0.41, 0.41 | 0.42, 0.48 | 0.48, 0.52 | 0.87, 0.69 |
| npm | 0.31, 0.32 | 0.33, 0.37 | 0.67, 0.52 | 1.33, 1.03 |
| 300 MB to disk | 0.15, 0.14 | 0.15, 0.14 | 0.16, 0.16 | 0.31, 0.22 |
| 15,000 wake-ups between two processes | 0.23, 0.23 | 0.26, 0.26 | 0.57, 0.47 | 2.63, 1.52 |

With eight at once a piece took 21 to 42 % less time. Eight times two vCPUs on four cores cannot be as fast as one: a quarter
each is what the cores give. With four, npm, compiling and the wake-ups took 19 to 24 % less. Where the cap did not hold them
back, giving way may cost something: npm with two sandboxes took 14 % longer in the middle, git 12 % with two and 10 % with
four, but runs of the same differ as much (npm 2 to 23 % longer in the five pairs, git from 7 % less to 15 % more). One alone
took at most 5 % longer. ("npm" is `npm --version` six times, two at a time.) Each sandbox had done the piece once
before: the first time in a fresh one takes longer, as its files come from the disk and its memory is new.
`tools/check_burst.py` measures this, and since then also that first time and what the VMs beside them get done meanwhile.

*How much Nova's VMs keep*, on Ubuntu 24.04's kernel 6.8 in a VM of 8 threads of 4 cores. Programs in groups with the
same settings stand for the VMs; each sandbox hashes on two threads. The middle of 16 repeats of a second each (first and
last row: 3 to 8), every repeat in an order of its own, the VMs' work counted in the same second; half of a cell's repeats
lie within 3 points of each other, at most 14. Left out are 72 of 1,424 runs, during which other programs of the PC took more
than 5 % of these CPUs. A sandbox's speed against one alone, for 1, 2, 4 and 8 of them, and in brackets the work of the VMs
against the same alone (after a semicolon: of those among them that are always busy):

| the VMs | the cap of half | weight 10 | `cpu.idle` (weight 0) |
|---|---|---|---|
| none | 95, 88, 31, 16 % | 100, 87, 65, 32 % | 101, 92, 59, 31 % |
| light (14, together 1.6 CPUs) | 92, 81, 34, 17 % (98, 96, 91, 91) | 91, 81, 48, 24 % (98, 96, 93, 95) | 86, 76, 46, 23 % (98, 94, 92, 92) |
| two, half busy each | 103, 90, 33, 17 % (93, 84, 82, 84) | 103, 89, 59, 29 % (93, 84, 71, 75) | 106, 92, 57, 29 % (93, 84, 77, 76) |
| five, half busy each | 91, 76, 35, 18 % (95, 85, 76, 77) | 90, 75, 47, 23 % (93, 84, 71, 74) | 89, 69, 42, 22 % (94, 88, 81, 80) |
| light, and two always busy | 80, 66, 34, 17 % (98, 88, 84, 85; 89, 76, 58, 57) | 77, 64, 33, 17 % (98, 92, 93, 96; 88, 77, 72, 75) | 68, 53, 30, 15 % (97, 96, 96, 96; 92, 79, 77, 78) |
| light, and one always busy per thread | 56, 56, 29, 16 % (91, 83, 75, 70; 67, 45, 45, 46) | 29, 14, 9, 5 % (99, 101, 100, 101; 85, 87, 81, 78) | 3, 1, 1, 0 % \* (102, 103, 105, 105; 101, 100, 97, 98) |

\* From two repeats by themselves, while other programs took 20 to 30 % of these CPUs: in the others a sandbox's program had timed
its second from its own first turn on a CPU, which comes late there.

- Under the cap four sandboxes did about a third of one alone each and eight a sixth, however little the VMs did. With the weight
  it is 47 to 65 % and 23 to 32 %, where the VMs leave the CPU for it.
- VMs that are light lose nothing by it, and VMs that always want a CPU get more of it than under the cap.
- VMs that are half busy get less done while four or more sandboxes work: 71 to 75 % of the same alone, under the cap 76 to 84,
  with `cpu.idle` 76 to 81. The sandboxes use the second thread of their cores, which the cap left idle half of the time, and
  after a sleep such a VM waits a moment for a CPU. With five of them and four sandboxes a wake-up came 0.48 ms late on average
  and the latest 1 % 2.8 ms; under the cap 0.51 and 3.4, without sandboxes 0.07 and 0.08.
- On a host whose VMs want every CPU, sandboxes get less than under the cap and the VMs more. That is the point of it; placing
  by CPU (below) keeps new sandboxes away from such a host.
- A sandbox's start gives way as well, since its VM is in the group from its first moment. Beside eight VMs of 1 vCPU that
  always want a CPU, on the desktop's 8 threads with real microVMs, the middle one of 1, 4 and 8 starts at the same moment
  answered its first command after 512, 1,012 and 1,330 ms, and under the cap after 205, 465 and 717 (the desktop was
  busy with other programs too).
- Why 10 is the default and not 0: with 0, one or two sandboxes beside VMs that are always busy lose 9 to 11 points more, and
  on a full host they get next to nothing, so that what runs in them times out. And 0 does not spare VMs in everything:
  beside two to eight sandboxes the latest 1 % of light VMs' wake-ups came 1.4 to 2.6 ms late with it, 0.2 to 0.4 with 10 and
  0.2 to 1.2 under the cap. Where the work of busy VMs has to be spared the most, 0 is one setting.
- Weights of 1, 5, 25 and 100, a cap that a loop moves and a core kept free were measured too and were no better.

**`[agent] sandboxes_cpu_share`**, a cap (read by the agents; default `0`, none; more than 0 up to 1), for hosts where the
weight is not in effect. All sandboxes on a host together may use that share of its CPU threads (`os.cpu_count()`; 0.5 on 12
threads is 6 CPUs), also when nothing else runs there. The agent sends `{"op": "cpu_cap", "cpus": <share x threads>,
"weight": w}` to sandredu-vmm at every report, as it sends the standby size: the vmm reads no configuration, since a changed
command line or configuration makes Kolla restart it, which ends every sandbox on the host. The vmm writes the `cpu.max` of
the VMs' parent cgroup (the one above): `max 100000` for 0, else `<max(100000, cpus x 100000)> 100000` (never below one CPU),
only when that differs from what the file reads, and answers what is in effect. The agent reports that as
`capacity.sandboxes_cpu_max` (`GET /v1/hosts`): `"600000 100000"`, `"max 100000"` for no cap, or null while it is not known
(no vmm launcher, a vmm from before the op, a failed call). An agent whose vmm is older logs it once (a warning when a cap is
asked, debug otherwise) and goes on. code: `sandredu/agent/manager.py` (`sandboxes_cpus`, `_send_cpu_cap`),
`sandredu/vmm/server.py` (op `cpu_cap`), `sandredu/common/cgroups.py` (`cpu_max_for`, `set_vms_cpu_max`).

**Rollout order.**
1. The release on every API, conductor and agent host (the agent's image upgrade recreates `sandredu_vmm` with it).
2. In `GET /v1/hosts`, every host's `capacity.sandboxes_cpu_weight` is the weight (null: its vmm says in its log why it has
   no group of its own; missing: its agent is older). Where it cannot be, set `[agent] sandboxes_cpu_share`.
3. Only then `sandboxes_cpu_share = 0` where a cap was set, and `[placement] book_vcpus = false` on every conductor. Within a
   few minutes (inferred: the reconcile lease, three intervals plus 5 s, then one pass) no sandbox holds `VCPU` on a compute
   node: `openstack resource provider usage show <compute node uuid>` then counts Nova's VMs alone in `VCPU`.

So at no step are sandboxes unbooked with neither a weight nor a cap. Afterwards that holds as long as the weight is in effect.
A vmm that at a later start cannot make its group leaves its host's sandboxes with neither: its log says why, the agent warns,
`capacity.sandboxes_cpu_weight` is null, and `sandredu_host_cpu_gives_way` turns 0, for which
[admin/prometheus-alerts.yml](admin/prometheus-alerts.yml) has an alert. Back: `book_vcpus = true` books the `VCPU` again at the
next reconcile where there is room; a cap is in effect at the agents' next report.

## Where a sandbox gets its CPU

Where sandboxes book no CPU, Placement offers every host with memory for one. By free memory alone, and for a sandbox from a
snapshot by the snapshot's own host, eight sandboxes of 2 vCPUs from one snapshot all run on one host and do the work of four
while another host has nothing to do (measured).

**`[seam] place_by_cpu`** (default `true`; APIs and conductors alike). The order of the hosts Placement offers:

1. where the sandbox gets all the CPU it asks for. Else the host where the least is missing;
2. among those, for a sandbox from a snapshot, one that need not copy its whole disk first (`capacity.shared_disks`,
   [admin/shared-disks.md](admin/shared-disks.md)): several GB for a used one, seconds of that host's disk for every start;
3. one where every thread at work, everything on it counted, Nova's VMs too, has a CPU core of its own: no more than half of
   its threads. Beyond that the least busy one, since two sandboxes on two hosts have more of a core each than two on one;
4. while they have a core each, one with the template ready to start from (a snapshot of its booted guest at this size, or a
   warm VM). On another host the first start of a template boots its guest, after a download of its image if need be: seconds,
   once per host;
5. the least busy one;
6. the most free memory, then the name.

What a host has for its sandboxes is what its other work leaves of its threads, or their cap if one is set and is less
(`capacity.sandboxes_cpu_max`). What they want of it is what they used in the last minute, as the host measured it, and all
the vCPUs of those started in the last 90 seconds, whose use does not show yet; never more than all their vCPUs together, nor
less than a quarter of them. On a full host (its sandboxes use 90 % of what they can have there, and the new one does not
fit) what they use is only what they get, so all their vCPUs count: when every host is full, new ones go where each vCPU has
the largest part of a CPU, instead of all to one. code: `sandredu/common/hostcpu.py` (`after`, `rank`).

- **The hosts say it** in their reports: `capacity.cpu` = `{"threads", "busy", "sandboxes", "waiting"}` in CPUs, averages of
  the last minute; `waiting` is the part of that minute in which a thread of the sandboxes waited for a CPU, by the kernel's
  `cpu.pressure` of their cgroup (`GET /v1/hosts`; an alert is in
  [admin/prometheus-alerts.yml](admin/prometheus-alerts.yml)). It needs a vmm of this release, and is null for a moment after
  a start. While a host that is up and enabled does not say it, creates are placed as before (an alert is in the same file).
- **Creates of the same moment.** Eight at once would all choose the same host. Each writes its row before it books anything,
  with the chosen host's row locked and a count of the sandboxes there; when others came since it chose and another host is
  better by now, it goes there instead. For a host on which another create is being recorded at that very moment it does not
  wait: that one counts as one sandbox more there, and the next host that will do as well is tried; only when none will, it
  waits the few milliseconds. After three looks a host with one sandbox more than the best one will do, so that a large burst
  does not look for long. All of this is database reads (`sandredu/conductor/bycpu.py`, `db.sandbox_place`): each create asks
  Placement once and books once (again only when the host with a copy of its snapshot says that it cannot start it), and a
  refused booking takes the row along to the next host. With one host to choose from nothing is compared or locked. The order
  a remote policy gives (`[seam] driver = remote`) is taken as it is. A create that may go only where the sandbox gets its
  CPU (below) looks again under the host's lock, also with one host and with a policy's order.
- **Warm claims** choose the same way, by a count their own transaction reads: first the best four hosts, each with its row
  locked and passed over while another claim is being made there, then all others that give the sandbox its CPU. A warm VM on
  a host that lacks the CPU (its sandboxes would want a quarter more than they can have there, or beyond) is left there while
  another host has it and has the template ready: the create starts cold on that one (`cold_reason` `busy_host`), a moment
  later, and has its CPU for as long as it lives, but no direct command endpoint, as no cold create has
  ([direct.md](direct.md)). It takes that warm VM after all when no such host has room for it, or when the start there fails
  or takes more than half of the create's time (`cold_tried_first_ms` in its timings). code: `sandredu/common/hoststate.py`
  (`ByCpu`), `sandredu/api/app.py` (`_create`).
- **Warm sets that grow with demand** (`[seam] warm_max_per_template`): a create takes the warm VM there is, so where the
  next one is made is where the next sandbox runs. It is made where a sandbox should go by the order above, stays where it is
  while a core each is left there, and is not tried again for a minute where it found no room. Made on the first host by name,
  as before, all of eight sandboxes made one after the other ran on that one; now three and five on hosts of 8 and 12 threads.
  The sets on a project's network ([warm-networks.md](warm-networks.md), section 11) still go one per host first, and last to
  a host that lacks the CPU. Starts from a snapshot or with volumes are no demand for either: no warm VM can serve them.
- **Measured: where they go.** The conductor's own code, two equal hosts: 8 creates at once from one snapshot start 4 and 4,
  and 7 and 1 when each only looked whether threads were left. MariaDB 11.4 and 11.8, from several processes
  (`tools/check_place_concurrency.py`): 24 creates at once for 3 places: 3 taken in every one of 15 rounds; 24 at once on
  four equal hosts: the fullest got 6.5 to 6.9 on average and 7 at most; 24 at once that may go only where they get their
  CPU, with CPUs for 3 of them on one host and for 4 on another of four: 3 and 4 went there in every one of 10 rounds and no
  other found a place; 24 warm claims at once: none given twice, none missed, the fullest host gave 7.7 to 7.8 on average and
  8 at most.
- **Measured: what choosing takes**, in milliseconds, the middle and the last of a round (warm claims: the slowest tenth), on
  MariaDB 11.4 with four hosts; the database was on the same machine, so 0.4 ms were put in for each round trip and 3 ms
  for each commit. Three turns of each, in turns with the release before, their middle:

  | at the same moment | 1 | 8 | 24 | 48 | 100 |
  |---|---|---|---|---|---|
  | creates, a plain write of the row: before | 5 | 6, 6 | 7, 9 | 10, 14 | 16, 23 |
  | creates that choose among four equal hosts | 9 | 16, 28 | 37, 64 | 70, 117 | 147, 256 |
  | the same, on hosts of unequal size and load | 9 | 15, 26 | 45, 78 | 100, 172 | 216, 357 |
  | warm claims, before | 6, 6 | 6, 7 | 10, 13 | | 54, 145 |
  | warm claims that choose among four hosts | 7, 8 | 13, 16 | 24, 31 | | 87, 105 |

  With one host to choose from a create takes as long as before: the middle one of 1, 8, 24 and 100 at once 5.5,
  6.1, 8.5 and 18 ms, and 6.5, 6.1, 8.5 and 20 before, in the same turns.

- **Measured with real microVMs** (`tools/check_spread.py`; two hosts on one desktop, each held to 2 CPUs to be that small,
  sandboxes of 1 vCPU made at the same moment from a snapshot both hosts have, all of them hashing for 8 s; the middle of
  three runs each way, in turns). Four sandboxes: 42,093 rounds a second with it, two on each host, and 19,717 without it, all
  on the snapshot's own host; the slowest of them 10,286 and 4,667. One alone does 12,044 and 13,251, two 23,618 and 23,843.
- **Sandboxes from a snapshot** choose between its own host and those with a ready copy
  ([snapshots-any-host.md](snapshots-any-host.md)), so they need `[snapshots] copies`. Without copies all of them run on the
  host of the sandbox that the snapshot was taken of, and by its CPU that sandbox may have gone to the smallest host of all.
  Where many sandboxes start from one snapshot, turn the copies on first, and `place_by_cpu` off until then.
- A sandbox that runs is not moved when its host gets busy later.

## Known interactions and what to do about them

| # | Interaction | Effect | Mitigation now | Upstream change to propose |
|---|---|---|---|---|
| I1 | F3: nova-compute periodic looks up each sandbox UUID | 1 DB query + 1 INFO log per sandbox per host per period | document; acceptable at tens to hundreds per host | nova: skip consumers whose `consumer_type` is not INSTANCE/MIGRATION (needs I3) |
| I2 | F4: `nova-manage placement audit --delete` | deletes sandbox allocations (VMs keep running, Placement forgets them, double booking becomes possible) | the conductor's reconcile (60 s, one conductor) restores missing allocations of live sandboxes and removes those of deleted ones (measured in the VM: restored 39 s after a delete, RUNLOG 07:17); the agent re-asserts its provider every `[placement] heal_interval` | nova: resolve the FIXME at `manage.py:2661` using consumer types |
| I3 | F7: provider allocation listing lacks `consumer_type` | Nova cannot filter cheaply | per-consumer `GET /allocations/{uuid}` works today | placement 1.40: add `consumer_type` to `GET /resource_providers/{uuid}/allocations` |
| I4 | F9: unified-limits Nova quota counts sandboxes | a tenant's sandboxes use its Nova cores/RAM quota | `[placement] allocation_project = owner` (default, honest) or `service` (counts under sandredu's service project) | none needed; it is a policy choice for the operator |
| I5 | Nova's `ComputeNode` usage fields (`vcpus_used`, `memory_mb_used`) exclude sandboxes | `os-hypervisors` numbers and NUMA-aware filters do not see sandboxes | sandredu exposes its own per-host usage; avoid CPU pinning flavors on shared hosts | none for v1 |
| I6 | Generation conflicts: nova and sandredu both write to the same tree | `409 placement.concurrent_update` on writes | sandredu retries allocation writes (consumer generation) and child RP writes (RP generation) with backoff | none |

## Microversions sandredu uses

- 1.39 for `GET /allocation_candidates` (`required=in:` for "any of these engines"; numbered request groups
  from 1.25, forbidden traits from 1.22, `in_tree<N>` from 1.31), 1.38 for allocations
  (`consumer_type`), 1.14+ for `in_tree`, 1.28+ consumer generations. All present in 2025.1, so 2025.1
  needs nothing newer (F7).

## Differences 2025.1 vs 2026.2 vs master (placement area)

- Placement API: none (F7).
- Nova: `OWNER_NOVA` trait stamped on nova-created providers in 2026.2 and master, not in 2025.1 (F5). sandredu does
  not depend on it; it can use it to recognise Nova's root RP when names differ.
- Function line numbers move; behaviour of F3 and F4 is the same in all three refs (cited above).

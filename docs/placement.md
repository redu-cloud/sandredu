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
With Ceph (production), DISK_GB on each compute RP is the shared Ceph pool, not local disk (same function, the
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
CUSTOM_SANDREDU_SLOT}` (no VCPU with `[placement] book_vcpus = false`: see
[No vCPU booking, and one CPU cap per host](#no-vcpu-booking-and-one-cpu-cap-per-host)). Candidates come from one call:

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

## No vCPU booking, and one CPU cap per host

Decided on 4 Dec 2026: stop booking CPU, cap the total (decision D24 in
decisions.md). Two options, both off by default: a release with them changes nothing until an
operator sets them.

**Why.** In shared mode every sandbox books `VCPU` from the compute node inventory Nova's VMs book from (at Nova's
`cpu_allocation_ratio`, 4 on production as relayed), so warm and idle sandboxes held room customer VMs could use.
Measured on production on 4 Dec 2026 by redu's session and relayed to this run (not measured here): a warm VM used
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
`sandredu/engines/firecracker.py` `_spawn`) and, for all of a host's sandboxes together, the cap below. Nova no longer
sees sandboxes in its `VCPU` usage, so it may fill a host's vCPUs with VMs while sandboxes run there (inferred from
F1): the cap is what keeps the sandboxes to their share of the host's CPUs. Memory stays booked, so neither side can
take the other's RAM.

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

**`[agent] sandboxes_cpu_share`** (read by the agents; default `0`, no cap; more than 0 up to 1). All sandboxes on a
host together may use that share of its CPU threads (`os.cpu_count()`; 0.5 on 12 threads is 6 CPUs). The agent sends
`{"op": "cpu_cap", "cpus": <share x threads>}` to sandredu-vmm at every report, as it sends the standby size: the vmm
reads no configuration, since a changed command line or configuration makes Kolla restart it, which ends every sandbox
on the host. The vmm writes the `cpu.max` of the VMs' parent cgroup (`<vmm's cgroup>/sandredu`, which it made at its
start with the cpu controller on): `max 100000` for 0, else `<max(100000, cpus x 100000)> 100000` (never below one
CPU), only when that differs from what the file reads, and answers what is in effect. The agent reports that as
`capacity.sandboxes_cpu_max` (`GET /v1/hosts`): `"600000 100000"`, `"max 100000"` for no cap, or null while it is not
known (no vmm launcher, a vmm from before the op, a failed call). An agent whose vmm is older logs it once (a warning
when a cap is asked, debug otherwise) and goes on. code: `sandredu/agent/manager.py` (`sandboxes_cpus`,
`_send_cpu_cap`), `sandredu/vmm/server.py` (op `cpu_cap`), `sandredu/common/cgroups.py` (`cpu_max_for`,
`set_vms_cpu_max`); unit-tested with a cgroup directory of the test's own, not on a host. Only VMs are under that
parent: owner processes and the vmm itself are in its `vmm` leaf, template builds in the agent's cgroup (code:
`sandredu/cmd/vmm.py` `prepare_cgroups`). Measured on production on 4 Dec 2026 by redu's session (relayed): that
parent's `cgroup.subtree_control` is `cpu memory pids`, its parent's too, its own `cpu.max` reads `max 100000`,
root-owned, mode 644. That the vmm (root in its own cgroup namespace) can write it is inferred from that; the first
host it is switched on settles it (`capacity.sandboxes_cpu_max` shows the value, or the agent logs the vmm's error).

**Rollout order.**
1. The release on every API, conductor and agent host (the agent's image upgrade recreates `sandredu_vmm` with it).
2. `[agent] sandboxes_cpu_share` on the agents, then check in `GET /v1/hosts` that every host's
   `capacity.sandboxes_cpu_max` shows the cap (null: its vmm is older or the call failed, the agent's log says which;
   missing: its agent is older).
3. `[placement] book_vcpus = false` on every conductor. Within a few minutes (inferred: the reconcile lease, three
   intervals plus 5 s, then one pass) no sandbox holds `VCPU` on a compute node:
   `openstack resource provider usage show <compute node uuid>` then counts Nova's VMs alone in `VCPU`.

Step 2 before step 3, so that sandboxes are never unbooked and uncapped at once. Back: `book_vcpus = true` books the
`VCPU` again at the next reconcile where there is room; `sandboxes_cpu_share = 0` removes the cap at the next report.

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
  (`consumer_type`), 1.14+ for `in_tree`, 1.28+ consumer generations. All present in 2025.1, so production 2025.1
  needs nothing newer (F7).

## Differences 2025.1 vs 2026.2 vs master (placement area)

- Placement API: none (F7).
- Nova: `OWNER_NOVA` trait stamped on nova-created providers in 2026.2 and master, not in 2025.1 (F5). sandredu does
  not depend on it; it can use it to recognise Nova's root RP when names differ.
- Function line numbers move; behaviour of F3 and F4 is the same in all three refs (cited above).

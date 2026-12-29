# sandredu operator guide

How to run sandredu day to day on an OpenStack cloud, for an operator who knows Nova, Placement, Neutron with OVN,
Keystone, Glance, RabbitMQ and Kolla-Ansible. Installation is elsewhere: [by hand](../install/manual.md) or
[with Kolla-Ansible](../install/kolla.md). The REST API is in the [API reference](../reference/api.md).

Every claim carries a label, as the repository rules ask: **code** (read in code, cited as `path:line` in this
repository at the time of writing, `repo@ref:path:line` for upstream at the refs in
[upstream-refs.md](../upstream-refs.md), or a library version from the repository's `.venv` for oslo libraries not
pinned there), **measured** (run on the single-node test cloud, Kolla-Ansible 2026.2 or 2025.1 in a
nested VM; the record is named, mostly RUNLOG.md entries of 2026-11-07 by UTC time), or
**inferred** (reasoned, not checked; the label says what would settle it). sandredu has run on one host only
(measured: [report.md](../report.md) section 3), so every statement about several hosts is code or inferred.

Contents: [1. The services](#1-the-services), [2. Configuration](#2-configuration), [3. Hosts](#3-hosts),
[4. Templates](#4-templates), [5. Quotas](#5-quotas), [6. Capacity and Placement](#6-capacity-and-placement),
[7. Networking](#7-networking), [8. Observability](#8-observability), [9. Troubleshooting](#9-troubleshooting),
[10. Upgrades](#10-upgrades), [11. Backup and recovery](#11-backup-and-recovery),
[12. Security checklist](#12-security-checklist), [13. Production checklist](#13-production-checklist).

## 1. The services

| Service | Where | What it does | Kolla container | Manual install |
|---|---|---|---|---|
| sandredu-api | controllers | REST API on port 9070 under uWSGI: Keystone tokens, policy, quotas, warm claims | `sandredu_api` | `sandredu-api.service`, user `sandredu` |
| sandredu-conductor | controllers | warm planner (every 10 s), reconciler (every 60 s), cold creates, Placement allocations | `sandredu_conductor` | `sandredu-conductor.service`, user `sandredu` |
| sandredu-agent | every sandbox host | Placement provider, Neutron ports and namespaces, template files and snapshots, data path on port 9071, a report every 10 s | `sandredu_agent` (privileged) | `sandredu-agent.service`, root |
| sandredu-vmm | every sandbox host | parent of every owner process and VMM on the host, per-VM cgroups | `sandredu_vmm` (privileged, agent image) | `sandredu-vmm.service`, root |

Sources (code): `etc/systemd/sandredu-*.service`, `kolla/ansible/roles/sandredu/defaults/main.yml:2-62`, the loops in
`sandredu/conductor/manager.py:865-893` and `sandredu/agent/manager.py:789-797`.

- **Owner process** (`sandredu-shim`): one per sandbox, started by the vmm as
  `python -m sandredu.cmd.shim --config <state_path>/sandboxes/<id>.shim.json` (code: `sandredu/vmm/server.py:82-100`).
  It holds the VM, the guest connection, the event log, the rules and the egress proxy. On SIGTERM it destroys its
  sandbox and archives the event log first (code: `sandredu/cmd/shim.py:81-87`, `sandredu/shim/core.py:576-597`). A
  warm VM costs about 25 MB for the owner process plus 40 MB for Firecracker (measured: RUNLOG 01:15).
- **Needs.** API: database, RabbitMQ, Keystone with memcached, the agents. Conductor: database, RabbitMQ, Placement.
  Agent: RabbitMQ, Placement, Neutron and Glance (service credentials in `[placement]`, `[neutron]`, `[glance]`),
  `/dev/kvm`, cgroup v2, the host's Open vSwitch with `ovn-controller`, and `ip`, `nft`, `mkfs.ext4`, `ovs-vsctl`
  (code: `sandredu/cmd/agent.py:24-48`, `sandredu/agent/network.py:641-705`, `sandredu/agent/templates.py:65`).
  The vmm reads no configuration file, only its command line and `SANDREDU_VMM_*` variables (code: `sandredu/cmd/vmm.py`). It keeps
  `[agent] vmm_standby` (2) owner processes started ahead of need with sandredu imported, a number the agent sends it
  at every report, so a sandbox's owner process skips the interpreter's start and the imports: an owner start took
  22.8 ms instead of 79.9 ms on the bare host (measured, `tools/shim_start_bench.py --launcher vmm`, RUNLOG
  2026-11-07); each waiting one holds about 10 MB of private memory, and `0` turns it off. It is an agent option, not
  a vmm argument, because a changed vmm command line makes Kolla restart the vmm, which ends every sandbox on the
  host. The API
  runs `sandredu.wsgi.api:application` under uWSGI; the `sandredu-api` command is a development server (code:
  `sandredu/cmd/api.py:1`, `sandredu/wsgi/api.py:15-18`).

### What a restart does

| Action | Effect on sandboxes | Source |
|---|---|---|
| restart sandredu-api | none on the hosts; per-process caches (templates, quota limits, sandbox hosts) start empty | inferred from `sandredu/api/app.py:278-293`, `sandredu/common/quota.py:59-64` |
| restart sandredu-conductor | none on the hosts; cold creates in flight fail; with one conductor, warm planning and expiry wait for it; with several, another takes them over after three missed passes (their leases, section 1) | inferred from `run_if_leader`, `sandredu/conductor/manager.py` |
| restart sandredu-agent | running and warm sandboxes keep running; the agent re-attaches them at start | measured: RUNLOG 01:22 (Kolla); code for systemd: `KillMode=process`, `etc/systemd/sandredu-agent.service:11-12` |
| stop or restart sandredu-vmm | every sandbox on the host ends: running ones turn `error`, warm ones are rebuilt. Suspended ones too: their owner process ends with it, and their files go with their directory (status `error`). Unless they were saved first (section 3, "Maintenance without ending sandboxes"): then the agent restores them under the new vmm | measured: RUNLOG 02:50 to 02:59 (Kolla); code for systemd: `KillMode=control-group`, `etc/systemd/sandredu-vmm.service:11-12`; suspended: unit test `test_a_suspended_sandbox_whose_owner_process_is_gone_is_gone`; save and restore: section 3 |

Restart the agent whenever you like; restart the vmm only on a host whose sandboxes are saved, or drained
(section 3). This holds with
`[agent] shim_launcher = vmm`, the default. With `local` the owner processes are children of the agent (code:
`sandredu/agent/shims.py:96-106`) and die with its container (measured before the vmm existed: RUNLOG 00:51 to 01:04,
item 3).

- Kolla on podman runs each container as a systemd unit `kolla-<container>-container`. Use
  `systemctl restart kolla-sandredu_agent-container`, never a bare `podman restart`: systemd restarts the container
  again about 30 s later (measured: RUNLOG 01:14). Docker hosts were not tried.
- No sandredu daemon rereads its configuration on SIGHUP; they handle SIGTERM and SIGINT only (code:
  `sandredu/cmd/agent.py:51-52`, `sandredu/cmd/conductor.py:34-35`). After a change, restart the services that read
  the option. A manual API needs `systemctl restart sandredu-api`: uWSGI from the pyuwsgi wheel cannot reload itself
  (measured: RUNLOG 05:31 to 05:34).
- Kolla puts a conductor on every controller (code: `kolla/ansible/inventory-snippet.ini:3-10`). Every conductor
  serves RPC calls (creates, deletes, agent reports), but the warm planning and the reconciler run on one conductor at
  a time: before each pass a conductor takes or renews a lease row in the database, and the lease lasts three passes
  plus 5 s, so another conductor takes over after three missed passes (code: `run_if_leader`,
  `sandredu/conductor/manager.py`; `lease_acquire`, `sandredu/db/api.py`; unit test
  `test_lease_one_holder_until_it_expires` in `tests/unit/test_seam_and_db.py`). A claim, a delete or a host change
  wakes the planning of every conductor by fanout, and only the lease holder plans. Not yet run with more than one
  conductor (inferred from the code and the unit test; a run with three conductors would settle it).

## 2. Configuration

**Where.** Manual install: `/etc/sandredu/sandredu.conf` on every node, `policy.yaml` beside it. Kolla: every service
gets its own `sandredu.conf` in Kolla's config directory (`/etc/kolla/sandredu-<service>/` by Kolla's default), copied
into the container as `/etc/sandredu/sandredu.conf`. The role merges its template with
`/etc/kolla/config/global.conf`, `/etc/kolla/config/sandredu.conf`, `/etc/kolla/config/sandredu/<service>.conf` and
`/etc/kolla/config/sandredu/<host>/sandredu.conf` (code: `kolla/ansible/roles/sandredu/tasks/config.yml:82-97`).
Apply with `kolla-ansible reconfigure -i <inventory> --playbook <share>/ansible/sandredu.yml`. `sandredu_vmm` gets no
`sandredu.conf`, so a reconfigure never restarts it (code: same file, lines 85-86).

Defaults below are those of [etc/sandredu/sandredu.conf.sample](../../etc/sandredu/sandredu.conf.sample) (code;
generated from `sandredu/conf/__init__.py`). "Read by" says where an option must be set. Quota options are in section 5.

### Warm sets

| Option | Default | Read by | Notes |
|---|---|---|---|
| `[seam] driver` | `default` | API, conductor | `remote` lets a model service decide (redu.md) |
| `[seam] warm_per_template` | `2` | conductor | warm VMs per template and host; a template's `--warm N` wins (code: `sandredu/seam/default.py`, `DefaultSeam.warm_targets`) |
| `[seam] warm_max_per_template` | `0` (off) | conductor | grow warm sets with demand up to this many per host (proposal P21, opt-in): over the hosts that are up and hold the template, the fewest warm VMs in all whose Erlang loss at the template's load is within `warm_cold_share`, shared out over those hosts, never fewer than the fixed count on each, and where it does not come out even one more where a sandbox should go by its CPU ([placement.md](../placement.md#where-a-sandbox-gets-its-cpu)); a set grows to at most two more than are ready, and one above its target stays while demand lasts; see "How many warm VMs" below |
| `[seam] warm_cold_share`, `warm_window_s`, `warm_refill_s` | `0.05`, `300`, `2.0` | conductor | the cold share to aim for; the window over which warm planning counts a template's creates in the database (warm claims and cold creates of its own size on the default network, every conductor's; also what a remote seam gets as `recent_claims` and `recent_misses`); about how long a claimed warm VM takes to come back |
| `[seam] default_vcpus`, `default_memory_mb`, `default_disk_gb` | `1`, `512`, `4` | API, conductor | size when neither the request nor the template gives one |
| `[conductor] warm_plan_interval` | `10` | conductor | seconds between warm plans |
| `[conductor] warm_retry_max_s` | `300` | conductor | longest pause after failed builds of one host, template and size; then one probe at a time (code: `sandredu/conductor/manager.py:498-538`) |
| `[agent] prefault` | `true` | agent | run the template's last warm-up command in each clone before it is paused |
| `[agent] prefault_cold` | `false` | agent | also run the warm-up command in a VM made for a cold create, before the create answers. Off by default since 2026-11-07: on 2026.2 a cold create took 463.3 ms (on) against 326.9 ms (off) and its first command (`node -v`, the warm-up command itself) 21.9 against 111.5 ms (medians, 11 each, on, off, on; RUNLOG 2026-11-07 22:45, issue #15) |
| `[agent] prefault_memory_mb` | `0` (off) | agent | MiB of free guest memory each warm VM writes once at warm fill (not on cold creates), so the first commands after a claim find their pages backed; costs that much host memory per warm VM. Measured on 2025.1 with 64: create plus first command 39.1 ms median against 45.8 and 43.8 ms off (A-B-A, 100 runs each), for 66 MiB more RSS per warm Firecracker VM (RUNLOG 2026-11-07 11:01). Worth it where warm VMs are few and memory is spare |

Warm VMs exist only in the template's own size and on the default sandbox network: a create with another `vcpus`,
`memory_mb` or `network_id` takes the cold path (code: `sandredu/api/app.py:479-481`, `sandredu/seam/default.py:32-58`).
Every active template, public or private, gets a warm set on every enabled host that runs its engine, and every warm
VM holds Placement capacity (code: same lines; section 6). Prefault halved the first command on the bare host, from
18.2 to 8.3 ms (measured: RUNLOG 00:24).

**How many warm VMs.** A claimed warm VM is replaced by a new fill, and a create that comes while every warm VM of
its template on the host is taken or still refilling goes cold. In the second 2025.1 soak (two clients, each
creating, using and deleting one sandbox after another: 1.48 creates a second, `warm_per_template = 2`), 4478 of
10221 creates in a 1.92-hour window went cold, 43.8 % (measured: RUNLOG 2026-11-07 15:16 to 15:20). That share is what
Erlang's loss formula gives for 2 warm VMs at an offered load of 2.25, so a warm VM took about 1.52 s from its claim
to being ready again in that nested, loaded test VM (inferred: fitted to that one number, not checked at another
warm count yet). The refill time grows with the load: after the delete fixes the same two clients made 1.70 creates
a second, and 1112 of 2075 creates went cold, 53.6 % (measured: RUNLOG 2026-11-07 20:56), where the formula with a
1.52 s refill gives 48.3 %; about 1.76 s fits (inferred: more cold builds at once share the CPUs). To size a
template's warm set per host, take its peak creates per second times the refill time (the load A) and read the
warm count for the cold share you accept (with `[seam] warm_max_per_template` set, the default seam does this
itself from the last `warm_window_s` of creates, every warm plan; code: `sandredu/seam/default.py`, `erlang_b`,
`warm_for`; unit tests reproduce this table):

| Load A (creates/s x refill s) | cold share with 2 / 4 / 6 / 8 warm VMs | warm VMs for at most 5 % / 1 % cold |
|---|---|---|
| 0.5 | 7.7 / 0.2 / 0.0 / 0.0 % | 3 / 4 |
| 1 | 20.0 / 1.5 / 0.1 / 0.0 % | 4 / 5 |
| 2.25 (the soak) | 43.8 / 12.2 / 1.9 / 0.2 % | 6 / 7 |
| 5 | 67.6 / 39.8 / 19.2 / 7.0 % | 9 / 11 |
| 10 | 82.0 / 64.7 / 48.5 / 33.8 % | 15 / 18 |

Each warm VM costs host memory (an idle Firecracker clone of the 512 MiB template: 40 to 42 MiB RSS, plus about
25 MB for its owner process; measured: RUNLOG 2026-11-07 01:15 and 07:31) and holds its size in Placement. Several
hosts each keep a warm set, so a template's create rate is shared between them.

### Capacity

| Option | Default | Read by | Notes |
|---|---|---|---|
| `[DEFAULT] host` | the host name | all | on a sandbox host: the compute node provider's name and the OVN chassis host name |
| `[DEFAULT] state_path` | `/var/lib/sandredu` | agent | local disk for images, snapshots, sandboxes, jails; never shared by two deployments (section 9) |
| `[agent] max_sandboxes` | `200` | agent | `CUSTOM_SANDREDU_SLOT` inventory |
| `[agent] disk_gb` | `100` | agent | `CUSTOM_SANDREDU_DISK_GB` inventory |
| `[placement] capacity_mode` | `shared` | agent, conductor | `shared`, `partition` or `dedicated` (section 6); only `shared` has run on a real host. Hosts may use different modes: each agent reports its own, and the conductor asks Placement once per mode its usable hosts use and books each host in its own classes (issue #21; before it the conductor used its own mode for every host, so a host in another mode was never offered). Agents put `CUSTOM_SANDREDU_MODE_<MODE>` on their provider, and with several modes in use each query forbids the others (docs/placement.md). An agent from before that reports no mode and counts as the conductor's; upgrade every agent before mixing modes |
| `[placement] book_vcpus` | `true` | conductor | shared mode: `false` books a sandbox's memory, disk and slot and no `VCPU` on Nova's compute node (decision D24), so sandboxes leave the node's vCPUs to Nova's VMs; the reconcile rewrites older bookings. Set it alike on every conductor, only once all of them run a release that has it, and after `[agent] sandboxes_cpu_weight` is in effect on every host ([placement.md](../placement.md#no-vcpu-booking)) |
| `[agent] sandboxes_cpu_weight` | `10` | agent | what all of a host's sandboxes together get of a CPU that others want too, against the 100 each of Nova's VMs, the containers and the host's services: they use all the CPU those leave and give way to them ([placement.md](../placement.md#novas-vms-first)). In effect where sandredu-vmm has the VMs in a cgroup of their own (`--vms-cgroup`, as the Kolla role does); `GET /v1/hosts` shows it as `capacity.sandboxes_cpu_weight`, null where it is not |
| `[agent] sandboxes_cpu_share` | `0` (no cap) | agent | for hosts where the weight is not in effect: all of a host's sandboxes together at most this share of its CPU threads (0.5 of 12 threads: 6 CPUs), never less than one CPU, also when nothing else runs there: the cpu.max of the VMs' parent cgroup, which sandredu-vmm writes when the agent reports; `GET /v1/hosts` shows it as `capacity.sandboxes_cpu_max` (null: not known, such as with a vmm from before it). Needs `shim_launcher = vmm` |
| `[seam] place_by_cpu` | `true` | API, conductor | a new sandbox goes where it gets the CPU it asks for, if it can where the template is ready and every thread at work has a core of its own, else to the least busy host ([placement.md](../placement.md#where-a-sandbox-gets-its-cpu)); one from a snapshot chooses so between the snapshot's host and those with a copy. `false`: a warm VM, then free memory decides, and a snapshot's own host. Alike on both |
| `[placement] partition_vcpus`, `partition_memory_mb` | `0` | agent | the slice for `partition` (required) and `dedicated` (0: the whole host); `CUSTOM_SANDREDU_VCPU` has allocation ratio 4 |
| `[placement] reserved_host_memory_mb` | `4096` | agent | `dedicated` with `partition_memory_mb = 0`: memory kept for the host |
| `[placement] allocation_project` | `owner` | conductor | `owner` or `service`: who owns a claimed sandbox's allocation (section 5) |
| `[placement] compute_node_name` | empty, meaning `[DEFAULT] host` | agent | Nova's compute node provider name |

### Data path, its secret and TLS

| Option | Default | Read by | Notes |
|---|---|---|---|
| `[api] data_path` | `rpc` | API | `direct`: HMAC-signed HTTP to the agents for claim, exec, files, actions and events |
| `[data_path] secret` | empty | API, conductor | the master secret (`openssl rand -hex 32`); empty turns the data path off and leaves host reports unsigned |
| `[data_path] host_key` | empty | agent | this host's own key, `sandredu-manage data-path host-key <host>` (Kolla writes it); requests are verified and reports signed with it. An agent with the secret instead derives it and also accepts requests signed with the secret; `sandredu-status` warns |
| `[data_path] previous_host_keys` | empty | agent | keys also accepted while the secret is rotated |
| `[agent] data_path_bind`, `data_path_port` | `127.0.0.1`, `0` | agent | port 0 is off; Kolla uses the API interface and 9071 |
| `[agent] data_path_url` | empty | agent | URL the agent advertises; default `http://<bind>:<port>`, `https` with a certificate |
| `[data_path] cert_file`, `key_file`; `ca_file` | empty | agent; API | TLS on the listener; the CA bundle the API verifies it with |
| `[data_path] previous_secrets` | empty | API, conductor (agents holding the secret) | also accepted while the secret is rotated (below) |
| `[data_path] max_skew_s` | `60` | agent | larger clock differences are refused |
| `[data_path] connect_timeout` | `2.0` | API | seconds to connect before falling back to RPC |

Each agent holds only its own key, `HMAC-SHA256(secret, "sandredu-datapath:" + host)`; the API signs each request
with the key of the host it calls, and the conductor takes a host's report only when that host's key signed it (no
older than twice `max_skew_s`, newer than the last one). So a compromised host can neither sign requests other agents
accept nor report as another host and draw the API's calls to itself (issue #11; `sandredu/common/datapath.py`,
`ConductorManager._report_ok`; unit tests in `tests/unit/test_signed_reports.py` and `test_datapath.py`).

Rotating the secret without failed calls: on every agent set the key derived from the new secret as `host_key` and
the current one in `previous_host_keys`, and restart them; then set the new secret, and the old one in
`previous_secrets`, on the API and conductor hosts and restart them; then remove `previous_host_keys` and
`previous_secrets`. Kolla derives the keys at deploy time from `sandredu_data_path_secret`.

Upgrading from a release before per-host keys: agents first (configured with the secret they derive their key and
still accept requests signed with it), then the API and conductor hosts; then replace the secret on each agent with
its `host_key`. Until then the conductor drops reports an old agent sends unsigned, and that host stops getting new
work after `[conductor] host_down_after_s` (its sandboxes still answer: before the API refuses a call to a host whose
reports stopped, it checks that the agent does not answer either; section 3).

The API learns an agent's URL from the agent's host report and caches it for 30 s, and only a failed connection falls
back to RPC (code: `agent_url`, `sandredu/agent/datapath_client.py:148`, with the host rows cached by `get` in
`sandredu/common/hoststate.py`; `AgentAPI._call`, `sandredu/agent/rpcapi.py`). Measured gain: warm create plus
first command 46.9 ms instead of 64.7 ms on Firecracker (report.md section 2).

### Engines and confinement

| Option | Default | Read by | Notes |
|---|---|---|---|
| `[agent] engines` | `firecracker` | agent | `firecracker,cloud-hypervisor` for both; `qemu` where there is no KVM (below) |
| `[firecracker] use_jailer` | `false` | agent | chroot, uid 42500, seccomp and a cgroup per VM; turn it on |
| `[firecracker] cgroup_limits`, `memory_overhead_mb` | `true`, `128` | agent | with the jailer only: `cpu.max` = vCPUs, `memory.max` = guest + overhead |
| `[firecracker] volume_slots` | `0` | agent | Cinder volumes one sandbox can have: placeholder drives in every snapshot (a change builds new snapshots); the Kolla role sets 2 when Cinder is enabled. With `[cinder]` (the agent's service credentials, `my_ip`): [../volumes.md](../volumes.md) |
| `[firecracker] guest_boot_args` | none | agent | added to every sandbox kernel's command line, after the template's own (a change builds new snapshots of the templates): "Cheaper system calls in sandboxes" below |
| `[firecracker] jailer_uid`, `jailer_gid`, `chroot_base` | `42500`, `42500`, `$state_path/jail` | agent | the uid is also an unprivileged Cloud Hypervisor's |
| `[cloud_hypervisor] landlock`, `cgroup_limits`, `unprivileged` | `false`, `false`, `false` | agent | turn all three on (section 12) |
| `[cloud_hypervisor] memory_restore_mode` | `CopyOnWrite` | agent | clones share the snapshot's page cache |
| `[qemu] accel` | `tcg` | agent | `tcg` is software emulation and needs no KVM; `kvm`, or `auto` (KVM when `/dev/kvm` opens) |
| `[qemu] qemu_bin`, `machine`, `boot_timeout`, `tcg_tb_size_mb` | `qemu-system-x86_64`, `q35`, `120`, `64` | agent | the guest agent must answer within `boot_timeout` seconds; the translation cache (MiB) counts toward the VM's `memory.max` |
| `[qemu] seccomp`, `cgroup_limits`, `memory_overhead_mb`, `unprivileged` | `true`, `false`, `256`, `false` | agent | turn `cgroup_limits` and `unprivileged` on (the Kolla role does); unprivileged runs QEMU as the jailer's uid |

**The qemu engine** is for hosts without KVM: VMs without nested virtualization, test and CI machines (decision
D9). It needs QEMU (Ubuntu's `qemu-system-x86`, in the Kolla image) and the `vhost_vsock` module (the Kolla role
loads and persists it when `qemu` is among `sandredu_engines`), and a template asks for it with `--engine qemu`.
Every VM boots: there is no memory snapshot, so a cold create is a boot under emulation and each warm VM holds its
own memory. Measured in a VM without KVM, medians: warm create to first command 168.3 ms, cold 2791.1 ms, exec
`true` 36.75 ms, about 278 MiB resident per paused warm VM of 512 MiB, against 60.8, 433.6 and 9.3 ms for
Firecracker with KVM the same day ([engines.md](../engines.md), QEMU; RUNLOG 2026-11-12, D2). Not for production
speed: for clouds and tests where KVM is not there.

The agent writes the engine options into each owner process's config file (code: `sandredu/agent/shims.py:79-85`), so
a change reaches VMs started after the agent restart; warm VMs keep the old setting until they are replaced (section
3). The old section names `[engine_firecracker]` and `[engine_cloud_hypervisor]` still work (code:
`sandredu/conf/__init__.py:331-334`).

### Timeouts and lifetimes

| Option | Default | Read by | Notes |
|---|---|---|---|
| `[conductor] default_timeout_s` | `3600` | API, conductor | lifetime when the create gives no `timeout_s`, cut to `[api] max_lifetime_days` |
| `[api] max_lifetime_days` | `365` | API | the longest a sandbox lives, counted from its claim or create: the largest `timeout_s` a create may ask for (31536000 s by default; more answers 400) and the end no extend goes past. 30 days until 30 Nov 2026 (decision D18). Lower it to keep sandboxes shorter: a sandbox that already ends later keeps its end. 0: no cap (decision D20): a create may ask for no end (`timeout_s` 0, its `expires_at` null) and an extend with `timeout_s` 0 takes an end away; see "Sandboxes with no end" below. At most 24855 (so that `timeout_s` fits its column) |
| `[conductor] warm_plan_min_gap_s` | `0.5` | conductor | claims, deletes and host updates wake the warm planning at once (a fanout cast; the lease holder plans); passes stay this far apart. Warm VMs used by a claim are refilled without waiting for `warm_plan_interval` |
| `[conductor] build_timeout` | `600` | conductor | sandboxes in `building` longer than this are deleted; a sandbox in `claiming` is deleted after `[api] create_timeout` plus `[api] rpc_timeout` plus 120 s (240 s by default) |
| `[conductor] delete_timeout` | `300` | conductor | deletes still in `deleting` after this are finished by the reconciler (a conductor stopped in the middle of one) |
| `[conductor] reconcile_interval` | `60` | conductor | expiry, stuck builds and deletes, allocation healing, template cleanup on hosts |
| `[api] create_timeout` | `60` | API | how long a cold create waits |
| `[api] max_exec_timeout_ms` | `3600000` | API | largest `timeout_ms` an exec may ask for (at most 24 h) |
| `[api] max_execs_per_project` | `4` | API | execs one project may wait for at once per API process, long polls of background commands included (each holds a worker thread until it ends); one more waits up to `exec_slot_wait_ms` for a slot, then gets 429, a long poll what there is by then. More uWSGI threads do not help much: they crowd more of a project's polls into one process |
| `[api] exec_slot_wait_ms` | `2000` | API | how long that exec waits: a burst of short commands queues instead of failing (10 at once from one project got 429 before, RUNLOG 2026-11-07 11:50). At most half of `max_execs_per_project` (at least 1) wait per project; more get 429 at once, so waiters cannot take every thread. A long poll of a background command waits as long, then answers what there is; with `0` nothing waits and it gets 429 too |
| `[agent] max_execs_per_sandbox` | `16` | agent | execs one sandbox may run at once on its host; more get 429 (over RPC each holds a thread of the pool every sandbox on the host shares) |
| (background commands) | | owner process | `"wait": false` execs: at most `max_execs_per_sandbox` running per sandbox (429, code `busy`), each on a guest connection of its own and a thread of the owner process; the last 1 MiB of each output stream kept per command, and the last 32 that ended (`Shim.BG_KEEP_BYTES`, `BG_FINISHED_KEPT`); a `GET .../execs/{id}` long poll waits at most 20 s and counts against `[api] max_execs_per_project` while it waits (starting one does not). A running one keeps the sandbox from idle pause. All of it goes with the sandbox |
| `[agent] egress_non_tcp` | `dns` | agent | `dns`: besides TCP through the egress proxy, only DNS to the subnet's resolver leaves a sandbox; `all`: UDP and ICMP are routed out too, unlogged and past the rules |
| `[oslo_middleware] max_request_body_size` | `16777216` (sandredu's default; oslo.middleware's is 114688) | API | larger request bodies get 413 before the API reads them; a file upload is also capped at 12 MiB less 64 KiB by the guest protocol frame |
| `[data_path] max_connections` | `512` | agent | connections the data path listener keeps open at once, one thread each; more are closed at once |
| `[api] rpc_timeout` | `60` | API, conductor | RPC and data path calls; exec waits its own `timeout_ms` plus 30 s |
| `[api] warm_claim_timeout_s` | `5.0` | API | a create's claim of a warm VM; past it the VM is deleted beside the cold path and the answer's `timings` carry `warm_claim_failed` and `cold_reason` |
| `[api] default_exec_timeout_ms` | `60000` | API | exec kill deadline |
| `[api] max_output_bytes` | `1048576` | API | stdout and stderr are cut there and flagged `stdout_truncated`, `stderr_truncated` |
| `[agent] report_interval` | `10` | agent | host reports, `last_seen` |

Sources (code): `sandredu/api/app.py:462,663-674`, `AgentAPI.exec` (`sandredu/agent/rpcapi.py:130`),
`sandredu/conductor/manager.py:658-718`.

**Sandboxes with no end** (decision D20, 1 Dec 2026). With `[api] max_lifetime_days = 0` a create may ask for no end
(`"timeout_s": 0`): its `expires_at` is null, and it lives until it is deleted (or its owner's rules or the egress
proxy end it). Only the API reads the option; set it on every API once every API runs this release (an API from
before answers 400 to `timeout_s` 0). What was checked for lives without an end:

- The end is a database time, not a timer: the conductor's reconcile deletes only rows whose `expires_at` is past, never
  a null one (code: `ConductorManager.reconcile`; unit test `test_the_reconcile_never_ends_a_sandbox_with_no_end`). No
  owner process, agent or guest agent reads a sandbox's lifetime.
- `timeout_s` is an `Integer` column, a 32-bit INT on MariaDB: with no cap a create or an extend asks for at most
  2147483647 s (68 years), and an extend's `timeout_s` is kept within it (code: `db.sandbox_extend`).
- Usage totals are 64-bit floats: decades of seconds with milliseconds fit in a double's 15 digits (inferred from IEEE
  754, not measured over decades).
- The secrets CA is renewed with the same key every 30 days (once 370 or fewer of its 400 days are left), so a
  program in the guest that loaded it keeps trusting it at least 370 days from its start (code: `CA_RENEW_LEFT_DAYS`,
  `Shim._renew_secrets_ca`; docs/secrets.md).
- The live event log (`<id>/events.jsonl` on the host) is read in bounded parts: an events call reads from an index
  line before `since` (`<id>/events.jsonl.idx`, one line per MiB of log), at most about 1 MiB more than it returns,
  and an owner process that opens it again (a restore) reads its index and its last line, never the whole log (code:
  `EventLog.read`, `EventLog._recover`; measured in `tests/unit/test_eventlog_bounded.py`: a reopen of a 20 MB log read
  under 136 KB). A sandbox with no end has its live log closed into a part at each UTC day (named by the conductor
  about an hour after its create at most): a part whose day ended more than `[agent] no_end_log_full_days` (30) ago
  is replaced by one summary record (hourly counts, sizes and durations, no content), and summaries older than
  `[agent] no_end_log_days` (730) are merged into one trimmed record (P39). So its log on the host grows by about a
  summary a day after its first 30 days; the 30 days in full can still be large for a busy sandbox: watch
  `state_disk`. A rollback to a release before P39 reads and archives only `events.jsonl`: the earlier days stay in
  `<id>/events.parts/`, out of events calls, and are deleted with a sandbox deleted while rolled back (copy that
  directory first, or roll forward).
- A sandbox stays on its host, so maintenance must keep it: save the host's sandboxes before a sandredu_vmm image change
  or a planned reboot, and they are restored after (section 3, "Maintenance without ending sandboxes"). A crash, an
  unplanned reboot or a vmm stop without a save still ends them (their memory and disk are lost), as for any machine
  on local disk.
- Such a sandbox that its owner process lost shows `error` (fault `owner process gone on the host`) until someone
  deletes it: with no end, nothing else does. It books nothing then (its Placement allocation is deleted when the
  conductor finds it gone; quotas do not count `error` rows). redu should delete such sandboxes or tell their owners.

### Retention and garbage collection

| Option | Default | Read by | Notes |
|---|---|---|---|
| `[agent] events_guest_max_mb` | `64` | agent | guest events (process starts and exits, advisory) written to one sandbox's log; beyond it they are counted in `events.guest_dropped` records, not written. Rules still see every event |
| `[agent] events_guest_rate` | `200` | agent | guest events per second written to one log (ten seconds' burst); argv is kept to 4 KiB and other fields to 1 KiB per record |
| `[agent] events_retention_hours` | `168` | agent | archived event logs (`sandboxes/archive/<UTC day>/`, removed a whole day at a time); `0` keeps them. The jail cleanup runs either way (section 4). Not for sandboxes of `long_retention_projects` |
| `[agent] long_retention_projects` | empty | agent, conductor | project ids whose destroyed sandboxes' event logs get the long retention: in full for `long_retention_full_days`, then a summary without content until `long_retention_days`, under `sandboxes/archive-long/<UTC day>/`; their deleted rows stay as long, cleared (section 8, "Event log retention for listed projects"). Empty: every sandbox as before |
| `[agent] long_retention_full_days` | `30` | agent | days after a listed sandbox's end its log is kept in full, then replaced by its summary (whole days: up to a day longer) |
| `[agent] long_retention_days` | `730` | agent, conductor | days after a listed sandbox's end its summary is deleted (whole days: up to a day longer); its deleted row goes a day later |
| `[agent] no_end_log_full_days` | `30` | agent | days a sandbox with no end keeps its live log's records in full: its log is closed into a part at each UTC day, and an older part is replaced by one summary record (hourly counts, sizes and durations, no content; P39). Sandboxes with an end keep one whole log |
| `[agent] no_end_log_days` | `730` | agent | days after which those summaries are merged into one trimmed record (its seq range and counts); `0` keeps them for the sandbox's life |
| `[agent] template_gc_min_age_s` | `600` | agent | files of deleted templates and stale snapshots go once older than this |
| `[conductor] purge_deleted_after_days` | `30` | conductor | rows of sandboxes deleted longer ago go, about once an hour, in batches of 1000, at most 100000 a pass (one conductor at a time); `0` keeps them for `sandredu-manage db purge` |
| `[agent] snapshot_unused_hours` | `72` | agent | a snapshot nobody started a VM from for this long goes; `0` keeps them |

Fixed in code, not options: the agent prunes every 600 s, removes an owner process's leftover config and log once they
are older than 3600 s and its sandbox directory is gone, and removes jails older than 300 s (code:
`sandredu/agent/manager.py:641`, `sandredu/agent/shims.py:223`, `sandredu/engines/firecracker.py:452`). The long
retention's summaries and deletions run with that prune, in a thread of their own (code:
`AgentManager._long_retention_in_background`).

### Network and port pool

| Option | Default | Read by | Notes |
|---|---|---|---|
| `[neutron] sandbox_network_id` | empty | API, conductor, agent | empty: only creates that name a network get a NIC, and none is warm |
| `[neutron] device_owner` | `sandredu:sandbox` | agent | the agent's port cleanup matches on it |
| `[agent] network_enabled` | `true` | agent | |
| `[agent] port_pool_size` | `2` | agent | ready Neutron ports per host for cold creates; `0` is off |
| `[agent] port_recycle` | `true` | agent | a deleted sandbox's port on the shared sandbox network goes back into the pool while it holds fewer than twice `port_pool_size`, instead of a Neutron delete now and a create later (1.27 s median under load on 2025.1); the rename and any delete run off the delete's path, in order per port |
| `[agent] park_pool_ports` (Kolla `sandredu_park_pool_ports`) | `false` | agent | with `port_recycle`, a recycled port keeps its OVS interface (named `sp<port>`), parked down, without addresses and unbound from OVN in the namespace `sbpark` (OVN flushes the port's conntrack zone when it releases it and when it assigns one), and the next sandbox that gets the port binds it again and moves it in: no network device leaves the host's root namespace for that sandbox. Turn it on where Nova runs beside sandredu with libvirt 10.0 (Kolla's Ubuntu Noble `nova_libvirt`), which starts an `mdevctl` thread for every such device (issue #19, section 13). Parked interfaces of ports the pool does not hold go at agent start, and all of them when it is off |
| `[agent] rename_pool_ports` | `false` (since P24) | agent | `true`: a pool port taken by a sandbox is renamed to it in Neutron and renamed back when it returns (two port updates per sandbox). `false`: a recycled port costs Neutron no call and goes back into the pool once OVN has released its conntrack zone (the agent reads OVN's `ct-zone-<port>` keys on `br-int`; a port whose zone stays 10 s is deleted). For hosts with sandbox churn, where every port call waits behind the others (issue #20): on 2026.2 with two clients, cold creates 490.2 ms median without the renames against about 3.5 s with them, 3.1 times as many cycles, less Neutron CPU (RUNLOG 2026-11-08 09:21; the default since proposal P24); ports then keep their pool name and owner, so `openstack port list --device-id <sandbox>` finds nothing. Needs OVN. Kolla: `sandredu_rename_pool_ports` |
| `[agent] gateway_check_s` | `2.0` | agent | once OVN marked a port on the shared sandbox network installed, the agent asks the subnet's gateway for its MAC (ARP) from the sandbox's namespace and waits this many seconds for the answer: a pool port without one is deleted and the sandbox gets a new port; a new port without one is used with a warning and not recycled; after two ports in a row without one, the port is used and the check rests on that network for a minute (the gateway or the host's OVN is silent). Only where a Neutron port holds the gateway's address (a router). A recycled pool port once gave every sandbox that got it no egress while OVN showed it bound (Kolla 2026.1, 2026-11-15; `docs/network.md` step 6). `0` turns it off |
| `[agent] egress_proxy`, `egress_port` | `true`, `15001` | agent | guest TCP through the owner process |

### Tuning for speed

Where a create's time goes is in its response (`timings`: the path, warm or cold, and each part of the cold path:
`port_create_ms`, `plug_ms`, `ovn_installed_ms`, the owner process's start) and on the sandbox row;
`tools/create_timings.py` sums them over a soak. What to turn, by what you see:

| You see | Turn | Measured effect | Cost |
|---|---|---|---|
| many creates on the cold path under steady demand | a template's `--warm N`, `[seam] warm_per_template`, or `[seam] warm_max_per_template` to size warm sets from demand ("How many warm VMs" above) | 43.8 % cold with 2 warm VMs at the 2025.1 soak's load, 1.9 % with 6 (Erlang's formula fitted to that soak; inferred for other counts) | per warm VM 40 to 42 MiB RSS and about 25 MB for its owner process, and its size held in Placement |
| cold creates waiting for Neutron (`port_create_ms` of seconds, `port_from_pool` false) | a larger `[agent] port_pool_size`; `[agent] rename_pool_ports = false` (the default since P24) | the port step fell from 350 to 390 ms to 2 to 3 ms with a pool port (RUNLOG 2026-11-07 04:30); under churn on 2026.2 `port_create_ms` was 2900.6 ms median over 679 cold creates, of which 140 found a pool port (issue #20); without the renames every cold create found a pool port and took 490.2 ms median against 3528.2 and 3510.4 ms with them (A-B-A, two clients, RUNLOG 2026-11-08 09:21) | ports held in Neutron and in sandredu's service project quota |
| the first command of a cold create slower than the create | `[agent] prefault_cold = true` | create 463.3 against 326.9 ms, first command 21.9 against 111.5 ms (on against off, 2026.2, RUNLOG 2026-11-07 22:45) | the create answers later |
| the first commands after a warm claim slower than later ones | `[agent] prefault_memory_mb` | 39.1 ms against 45.8 and 43.8 ms off (2025.1, RUNLOG 2026-11-07 11:01) | that much host memory per warm VM |
| claims and execs slower than the data path allows | `[api] data_path = direct` (Kolla's default), TLS on the data path where the network is not trusted | exec over TLS 5.74 ms median against 5.42 plain (2026.2, RUNLOG 2026-11-07 23:34) | a port per agent; certificates |
| cold creates paying the owner process's interpreter start | `[agent] vmm_standby` (2) | an owner start took 22.8 ms instead of 79.9 on the bare host | about 10 MB per waiting owner process |
| libvirtd threads climbing on hosts shared with Nova | `[agent] park_pool_ports = true`, and `mdevctl` out of the `nova_libvirt` image | no pile-up without `mdevctl` (RUNLOG 2026-11-07 21:47); parking moves no device for sandboxes on pool ports | none known |
| 429 from exec under many parallel commands | `[api] max_execs_per_project`, uWSGI processes (more threads each help little: they crowd more of a project's commands into one process) | with 8 commands followed at once some polls got 429 with 4 per project and process; now a poll that finds no slot answers what there is | API threads held by long commands |
| clients' calls paying a new TCP (and TLS) connection to the API each | first the client's kept connections (redu: `SANDREDU_KEEP_ALIVE=true`); then Kolla `sandredu_api_keepalive: true`, which also keeps HAProxy's connections to the API's HTTP router (`http-keepalive`, without Kolla's `Connection: close` and `http-raw-body`) | on this PC with Kolla's HAProxy settings (Ubuntu's HAProxy 2.8.30) and the role's uWSGI settings (pip's uWSGI 2.0.31), `tools/check_api_keepalive.py`: HAProxy keeps a client's connection even while the router answers `Connection: close` (only its own connection to the router is new for each request); a request on a kept TLS connection took 0.38 ms (p50) against 14.78 ms on a new one; with `sandredu_api_keepalive` HAProxy's connection to the router is kept too, 0.28 against 0.36 ms on loopback; no failed request (RUNLOG 2026-12-02) | the timeouts stay in this order: the client's idle limit (redu: 4 s) < `haproxy_sandredu_api_keepalive_timeout` (10 s) < `sandredu_api_keepalive_idle_s` (3660 s). HAProxy 2.8 keeps the last idle connection to the router until the router closes it, so a request it sends at that very instant gets a 502 (not seen in the check). An API or HAProxy restart ends kept connections: a client may see a connection lost under a request |

### Cheaper system calls in sandboxes

A sandbox's kernel guards itself against faults of the CPU (Meltdown, Spectre, MDS, Retbleed and others), as every Linux
does, and pays for it at each system call, new process and page fault. These guards keep a program in the sandbox that is
not root from reading the sandbox's kernel or another user's programs. Every command in a sandbox runs as root ([user
guide](../user/guide.md)), so they protect little there: a program that gave up root, a container started in it. What
protects the host and the other sandboxes is the host's kernel and KVM, which this does not touch; a template's owner can bring
a kernel or boot arguments of their own anyway.

`[firecracker] guest_boot_args`, alike on every host, turns one or more of them off in every sandbox:

- `spectre_v2=retpoline`: only the one against Retbleed, and only on CPUs that need it (Intel's Skylake generations): their
  kernel guards with a register write at each entry (IBRS), and with this by retpolines, as on older CPUs. For hosts that
  share a CPU ([snapshots-any-host.md](../snapshots-any-host.md), "The CPU") while one of them is older than that.
- `mitigations=off spectre_v2=retpoline`: all but one. That one keeps what runs on the other thread of the same core,
  which may be another VM, from steering the sandbox kernel's indirect jumps, as far as retpolines do.
- `mitigations=off`: that one too.

**Measured** on a desktop (AMD Zen 3; a sandbox of 2 vCPUs, its kernel 6.18), nine turns with other programs
running beside, with `mitigations=off spectre_v2=retpoline`: a million small reads took 47 % less time; 1,000 processes
31 %, new memory 30 % and `git add` with a commit 13 % less CPU; npm 7 %; compiling and hashing the same. `mitigations=off`
alone gave no more than that. Another CPU has other guards, older Intel ones more and dearer: measure it on the hosts it is for. What it gives up is by the kernel's
documentation, no attack was tried.

What each guard is for: the kernel's
[attack vector controls](https://docs.kernel.org/admin-guide/hw-vuln/attack_vector_controls.html); what a sandbox has:
`grep . /sys/devices/system/cpu/vulnerabilities/*` in it. The templates' snapshots are built anew. Warm VMs from before are
used up first; running sandboxes, and those made from users' snapshots, keep what they were started with. For one template
alone its own `--boot-args` do it.

### Idle pause

`[agent] idle_pause_s` (`0`, off) pauses a claimed sandbox after that many idle seconds. A sandbox can set its own value
with `metadata.idle_pause_s` (0 to 86400) or `openstack sandbox create --idle-pause <seconds>`. Idle means no API call,
no egress, no guest process event and VM CPU under 5% of one CPU over 5 s. The next call or an inbound packet resumes
it, background jobs inside are frozen meanwhile, and the database status stays `running` (code:
`sandredu/shim/core.py:480-538`, `sandredu/api/app.py:105-112`). The first exec after an idle pause took 73.1 ms on
Firecracker and 12.2 ms on Cloud Hypervisor (measured: RUNLOG 04:00 to 04:01).

### Suspend to disk

A member suspends a sandbox with the action `suspend` (decision D14, item 4; Firecracker): its owner process writes the
VM's memory and state to `<state_path>/sandboxes/<id>/suspended/` and moves its scratch disk there, and the VM ends.
What that costs and frees on the host:

- **Disk:** the memory file is the VM's whole memory (Firecracker's full snapshot writes every byte of it: 1.09 GB on
  disk for a 1 GiB sandbox, measured), plus the scratch disk as it was. They stay while it is suspended, go with its delete, and the memory file stays mapped
  by the VM after a wake until the VM ends (the wake links the files into the VM, never copies them). Keep the state
  path's filesystem sized for the memory of the sandboxes you let suspend.
- **Memory:** the VM's whole process; the owner process stays (about 25 MB: measured, RUNLOG 01:15, section 1).
- **Placement:** the conductor rewrites the sandbox's allocation without `VCPU` and `MEMORY_MB` (or
  `CUSTOM_SANDREDU_VCPU` and `CUSTOM_SANDREDU_MEMORY_MB` outside shared mode), so the host may give them to other
  sandboxes or, in shared mode, to Nova; the disk and the slot stay booked. A wake books them again on the same host
  first, and answers 409 while they do not fit there (the sandbox stays suspended). The allocation heal restores a
  suspended sandbox's disk and slot only (code: `ConductorManager.suspend_allocation`, `resume_allocation`,
  `_heal_allocations`).

A suspended sandbox wakes on `resume` or on its next exec or file call, and, when idle pause had put it to sleep, on
inbound traffic (below). It ends at its `expires_at` like any other.
Its owner process ends with the vmm (section 1), so a vmm restart ends suspended sandboxes too, unless the host's
sandboxes were saved first (section 3): a saved suspended sandbox stays suspended after the restore, held for
inbound traffic as before.

**Paused sandboxes suspended after an idle time** (`[agent] idle_suspend_s`, 21 Nov 2026; 0, off, by default): a paused
sandbox still holds its host's memory. With the option set, each agent looks every `report_interval` for claimed
sandboxes paused at least that long (by their owner, a rule or idle pause: the owner process's `paused_s`) and hands
each to the conductor, signed as its reports are; the conductor suspends it as the action does (code:
`AgentManager.idle_suspends`, `ConductorManager.idle_suspend`): under the row's take, the owner process suspends only
while it is still paused that long (one resumed since the agent looked goes on running), then the unbook and the
status `suspended`; the event log's `vm.suspended` says `reason: idle`. A sandbox that cannot be suspended now (a
volume, a background command, a command running, an engine that cannot) stays paused and is asked about again 5
minutes later. It wakes as any suspended sandbox does, on a resume or its next command, and also on inbound traffic
when idle pause had put it to sleep (next paragraph). Set it on the agents (the conductor also reads it, as a floor)
only once every conductor and API is from this release or later. Unit tests: `tests/unit/test_idle_suspend.py`; not
measured on a cloud.

**Inbound traffic wakes a suspended sandbox that idle pause put to sleep** (`[agent] wake_suspended_on_traffic`, 23 Nov
2026; on by default; [wake-on-traffic.md](../wake-on-traffic.md)). Without it, nobody holds a suspended sandbox's TAP
and its namespace refuses a new connection with ICMP host unreachable after about 3 s (measured: a Linux client's
connect failed with `EHOSTUNREACH` after 3.08 s, `tests/functional/test_traffic_wake_netns.py`). With it, the owner
process of a sandbox that idle pause paused and the idle suspend then suspended holds its TAP: it answers ARP for the
guest, holds the first IPv4 packets (64 frames, 256 KiB), writes `<state_path>/sandboxes/.wake/<id>` and logs
`vm.wake_requested`. The agent looks for these files every 0.25 s and casts `traffic_wake` to the conductor (signed as
its reports are, at most once every 10 s for a sandbox), which wakes it as the API's wake does: the owner process must
say it asked; the row's take; its vCPUs and memory booked again (no room: it stays suspended, logged
`stays suspended although inbound traffic came for it`); the resume with reason `inbound traffic`; the status
`running`. The owner process lets go of the TAP right before the restore and sends the held packets to the guest after
it, so the first request is answered without the client sending it again (measured in that test with a wake of 0.3 s:
the client connected after 0.49 s; 1.04 s without the held packets, its own second SYN). A wake that has not come 20 s
after it was asked for lets the traffic go (`vm.wake_unanswered`; refused as without it) for 60 s. A pause or suspend
its owner or a rule asked for is not woken by traffic, as a pause is not today, nor is one whose owner turned idle
pause off while it was suspended; what the egress proxy sends on the guest's own connections wakes nothing. The agent
hands on at most 2 wakes a second per host (bursts of 10), each only after asking the owner process whether it still
waits. It costs a thread and an open TAP in
each such owner process, and the agent's look into `.wake` every 0.25 s. Owner processes read the option as they
start: those started before the rollout (running sandboxes and warm VMs) never hold their TAP, and turning it off
stops new ones only; the agent hands on what any owner process asks for. Needs conductors from this release (one from
before drops the cast with an error in its log). Unit tests: `tests/unit/test_traffic_wake.py`; not measured on a
cloud.
An idle suspend never fills the host's disk (release review of 2026-11-21): it writes a sandbox's memory only when the
state filesystem keeps at least max(10 % of its size, 2 GiB) free after it, counting the memory of the sandboxes asked
about before it in the same run, and the owner process checks again as it writes (`shim.core.idle_suspend_disk_short`).
Otherwise the sandbox stays paused (booked, as before), is checked again at the next run, and the agent logs one WARNING
for it (`stays paused, not suspended to disk`), not one a run. A suspend asked through the API is not checked. Watch
`state_disk` in `GET /v1/hosts` to alert before a host gets there. Unit tests: `tests/unit/test_idle_suspend_disk.py`.

Measured in the nested test VM (`tools/check_suspend.py`, seven runs, RUNLOG 2026-11-18 11:37 to 14:08): a 1 GiB
sandbox suspended in 1.6 to 11.7 s (the slowest with the PC short of memory) and gave back what its VM held (306 to
354 MB idle, 732 to 1,015 MB with Docker running in it); a command woke it in 0.31 to 0.37 s (a resume in 0.20 to 0.50
s), with a Docker container still running. The memory comes back from the file as the guest touches it: 300 MB it
held took 4.0 to 18.0 s to read right after a wake, 0.19 to 0.24 s before the suspend. A suspend soon after a wake
writes the memory the guest has not touched yet from that file, and took 2.2 to 25.8 s.

### Messaging, locks and tokens

- `[oslo_messaging_rabbit]`: the same queue settings as the cloud's other services. Kolla 2026.2 uses quorum queues:
  `use_queue_manager`, `rabbit_quorum_queue` and `rabbit_transient_quorum_queue` all `true` (code:
  `kolla/ansible/roles/sandredu/templates/sandredu.conf.j2:132-144`).
- `[oslo_concurrency] lock_path`: required with `use_queue_manager = true`. Manual install: `/run/sandredu`, which the
  units create (`RuntimeDirectory=sandredu`); Kolla: `/var/lib/sandredu/tmp` (code:
  `etc/systemd/sandredu-conductor.service:11-13`, `kolla/ansible/roles/sandredu/templates/sandredu.conf.j2:146-147`).
- `[keystone_authtoken] memcached_servers` needs the `python-memcached` package (code: `requirements.txt:16-17`).
  `[api] auth_strategy` stays `keystone` (section 12).

### Options that do nothing, and one that must match

- `[placement] heal_interval` is now read: the agent re-asserts its provider, inventory and traits at that interval,
  and the conductor's reconcile restores missing sandbox allocations and removes those of deleted sandboxes
  (measured in the VM, RUNLOG 2026-11-07 07:17).
- `[conductor] workers` and the `[service_user]` group were removed (nothing read them); conductor processes are
  set by the deployer (Kolla: one per controller, coordinated by leases).
- `[agent] vmm_socket` (default `$state_path/vmm.sock`) is read by the agent only. The vmm takes `--socket`, default
  `/var/lib/sandredu/vmm.sock`, and the unit and the Kolla role pass that path (code: `sandredu/cmd/vmm.py:47`,
  `etc/systemd/sandredu-vmm.service:7`, `kolla/ansible/roles/sandredu/templates/sandredu-vmm.json.j2:2`). If you move
  `state_path`, set both.

### Policy

Defaults live in code, written for the secure-RBAC personas (code: `sandredu/common/policies.py:8-75`). Every rule is
in [etc/sandredu/policy.yaml.sample](../../etc/sandredu/policy.yaml.sample).

| Rule | Default |
|---|---|
| `sandredu:sandbox:create`, `delete`, `exec`, `files`, `action` | admin, or `member` of the sandbox's project |
| `sandredu:sandbox:list`, `get`, `events` | admin, or `reader` of the project |
| `sandredu:sandbox:list:all_projects`, `sandredu:sandbox:create:host`, `sandredu:host:list`, `sandredu:host:update` | admin |
| `sandredu:template:create`, `delete` | admin, or `member` (private templates) |
| `sandredu:template:get` | admin, or `reader` |
| `sandredu:template:publicize` (also guards `local_path`) | admin |

Override rules in `/etc/sandredu/policy.yaml`; on Kolla, put the file at `/etc/kolla/config/sandredu/policy.yaml` and
reconfigure (code: `kolla/ansible/roles/sandredu/tasks/config.yml:22-49`). The API rereads a changed policy file on the
next request (code: oslo.policy 6.0.1 in the repository's `.venv`, `oslo_policy/policy.py:1005` and `:946`).

Who counts as admin is the `context_is_admin` rule (default `role:admin`, overridable in `policy.yaml` like the
others; code: `sandredu/common/policies.py:17`, `policy.is_admin` in `sandredu/common/policy.py`). Another project's
sandbox answers 404 unless the caller passes that rule, as Nova does for servers (code: `API._sandbox`,
`sandredu/api/app.py`). The same rule decides who gets a sandbox's `host`, the name of the host it runs on (P29), and
its `fault_details`, the whole error behind its one-line `fault`, with the agent's traceback (P28; code:
`sandbox_view`, `sandredu/api/app.py`). Error answers are the same for every caller (P30): the first line of a
sandredu error names no host, the API logs its later lines (the host, the hosts Placement offered) under the
request id, and a failed build keeps them in `fault_details`. An admin reaches any project's template by id or
name, and lists every project's templates and sandboxes with `?all_projects=1` (`openstack sandbox list
--all-projects`; code: `API._template_scope`, `API.template_list` and `API.sandbox_list`, `sandredu/api/app.py`).

Consider `"sandredu:template:create": "role:admin"`. A member's private template gets warm VMs on every host, owned by
the service project and outside the member's quota. A member may lower its warm count (`extra.warm`, `--warm`) but not
raise it above `[seam] warm_per_template` (2): that answers 403; admins may set up to 1000 (code: `API.template_create`,
`sandredu/api/app.py`; changed in b5ef99a). Template builds boot the member's own images confined like clones
(Firecracker under the jailer, Cloud Hypervisor as the VM uid without capabilities and with Landlock), but without
cgroup limits, since they run inside the agent (code: `FirecrackerEngine.build_template`,
`sandredu/engines/firecracker.py:186-189`; `sandredu/engines/cloud_hypervisor.py:190-200`; changed in 5cb7f77;
measured: RUNLOG 06:54 and 06:59).

## 3. Hosts

```
openstack sandbox host list    # admin: name, disabled, engines, sandboxes, warm, warm_building, last_seen
openstack sandbox host set <host> --disable    # or --enable
sandredu-manage [--config-file <file>] host list            # straight from the database, no API needed
sandredu-manage [--config-file <file>] host disable <host>  # or: enable <host>
sandredu-manage [--config-file <file>] host delete <host>   # decommission (below)
```

- `sandboxes` counts the host's sandboxes in `running`, `paused`, `suspended` and `claiming`; `warm` and `warm_building` map
  `<template id>:<vcpus>c<memory>m` to ready warm VMs and to warm VMs still building (code: `API.host_list`,
  `sandredu/api/app.py`; `HOST_LIST`, `sandredu/osc/v1/templates.py:14`). `GET /v1/hosts` also returns `warm_backoff`
  (targets whose warm builds are paused after failures: failures in a row and `retry_at`, written by the planning
  conductor), `data_url`, `fingerprints` and the provider UUIDs, which the table leaves out.
- `last_seen` moves with every agent report (code: `sandredu/db/api.py:212-223`). `sandredu-manage` reads
  `/etc/sandredu/sandredu.conf` unless given `--config-file` (code: `sandredu/cmd/manage.py:124-158`).

**What disabled means** (code: `Scheduler.candidates`, `sandredu/scheduler/scheduler.py:25-27`;
`ConductorManager.plan_warm`, `sandredu/conductor/manager.py:563-568,623-630`; unit test `test_disable_host_drains_it`
in `tests/unit/test_api_flow.py`):

- no cold create is placed there, except an administrator's that names the host (below);
- no new warm VMs, and the warm plan deletes the warm VMs it has: the update wakes the planning at once, so this
  happens within `warm_plan_min_gap_s`, not at the next `warm_plan_interval` (code: `API.host_update`);
- running sandboxes keep working until they are deleted or expire (`expires_at`, one hour after create by default;
  code: `ConductorManager.reconcile`);
- until that warm plan runs, a create can still claim one of its warm VMs: the claim does not look at `disabled`
  (code: `_claim_warm_once`, `sandredu/db/api.py:408-446`).

**Drain for maintenance.**

1. `openstack sandbox host set <host> --disable`.
2. Wait until `openstack sandbox host list` shows `0` sandboxes on it, or delete the rest
   (`openstack sandbox list --all-projects` has a host column).
3. Do the work: restart sandredu-vmm, upgrade, reboot.
4. Try it (below), then `openstack sandbox host set <host> --enable`. The planner refills the warm sets; after an agent
   restart the refill took 16 s (measured: RUNLOG 01:35 to 01:44).

**Trying a host before it takes sandboxes.** While a host is disabled, an administrator's create may name it, and nobody
else's sandbox goes there meanwhile: `openstack sandbox create --template <template> --host <host>`, or `host` in the body
of `POST /v1/sandboxes`, also with `snapshot`, and of a fork. The sandbox starts there, cold, or nowhere (503). Run a
command in it, take a snapshot, start that there, delete all, and enable the host. No other host has to be taken out for it.
The same field starts a snapshot on a host that has a copy of it ([snapshots-any-host.md](../snapshots-any-host.md)).

**Maintenance without ending sandboxes** (decision D20, 1 Dec 2026). Before a sandredu_vmm
image change (every agent image change brings one: the vmm runs the agent's image) or a planned reboot, save the host's
sandboxes; they are restored after, with the same id, port, address, secrets and event log, and running ones carry on
from where they were (their processes and memory as they were), after a pause of the maintenance's length.

```
openstack sandbox host set <host> --disable       # nothing new lands there during the save
openstack sandbox host save <host> [--wait 30]    # POST /v1/hosts/<host>/action {"action": "save"}; exit 2 if any was not saved
# the maintenance: kolla-ansible upgrade --limit <host> (the vmm recreated), or a reboot
openstack sandbox host restore <host>             # usually already done by the agent; exit 2 while any failed or waits
openstack sandbox host list                       # saved_sandboxes 0 on <host>
openstack sandbox host set <host> --enable
```

- **Save** (code: `AgentManager.save_sandboxes`, `Shim.save`): each claimed sandbox's owner process writes its VM as a
  suspend does (its memory as Firecracker's full snapshot file, its scratch disk moved beside it, in
  `<state_path>/sandboxes/<id>/suspended/`; a suspended sandbox's are already there) and what it holds in
  `<id>/saved.json` (mode 0600: owner, rules, settings, secrets with their CA's key, SSH host keys, background commands,
  usage, byte counts), then ends; its namespace, port and event log stay. Disk: the memory of every running and paused
  sandbox, as for a suspend (keep the state filesystem sized for it; `state_disk` in `GET /v1/hosts`). Calls that need a
  VM answer 503 (code `saved`) from the save's start; those already running get `--wait` seconds to end. Background
  commands are not waited for: their output is no longer collected (status `lost`, with the reason), the commands go
  on in the guest. Terminals, SSH sessions and open TCP connections through the egress proxy end. Not saved, and ended
  by the maintenance as before: a sandbox with a volume attached (detach it first), and sandboxes whose owner process
  started before this release (it does not know `save`: the first rollout of this release ends them; drain those
  hosts as before). Warm VMs are not saved: the pool makes them again. The save waits up to 60 s for starts and claims
  under way, and from its start the agent starts no sandbox on the host (claims, cold builds and warm fills are
  refused) while saved sandboxes wait for their maintenance; one whose restore failed does not hold the host. With no
  answer from the vmm nothing is saved (the restore could not tell that vmm from the next one): try again once it
  answers.
- **Restore** (code: `AgentManager.restore_sandboxes`, `Shim.restore_saved`): the agent does it at its start and from
  its report loop, but only once the maintenance happened: the vmm that answers is not the one the sandboxes were saved
  under (its pid, start time and the host's boot id), or the host booted again. Kolla may restart the agent before it
  recreates the vmm, and a restore under the old vmm would end again a moment later, unsaved. A sandbox whose record
  does not show either waits. `restore --force` restores under the same vmm (the maintenance did not happen). A save
  covers one step: after a reboot the agent restores the sandboxes, so a reboot followed by an image upgrade needs a
  save before each.
  After a reboot the agent first makes each sandbox's network again on its own Neutron port (`NetworkManager.replug`:
  namespace, TAP, OVS interface, addresses and nft tables, as at its start; the port must still exist and be bound
  to the host; Open vSwitch and OVN must be up). Running ones run on, paused ones are paused, suspended ones stay
  suspended. The time saved counts as paused and suspended time in their usage. A VM that cannot come back (a
  Firecracker that cannot load the snapshot an older one wrote) leaves its sandbox suspended with its files
  (`restored.error` in the answer): a resume or its next command tries again, and rolling the image back restores it.
  A restore that fails before that (its network, its owner process) keeps everything on disk and is tried again,
  waiting 30 s, then twice as long each time, up to 10 minutes.
- While saved, a sandbox's row keeps its status (the agent reports it live), its events are read from its log where it
  is, and a delete removes it with its files. A rollback to a release before this one ends saved sandboxes: restore
  first.
- Measured with real Firecracker, owner processes and a sandredu-vmm on this PC (`tools/check_save_restore.py`,
  RUNLOG 2026-12-01); not yet under Kolla (a real image change) or with a real reboot (OVS and OVN re-plugging).

**When an agent stops answering.** After `[conductor] host_down_after_s` (60 s) without a report the host counts as
down: no cold create is placed there and no warm VMs are built there, and `GET /v1/metrics` shows
`sandredu_host_up{host="<host>"} 0` (code: `host_is_up`, `sandredu/common/hoststate.py`, used by
`Scheduler.candidates` and `ConductorManager.plan_warm`; changed in 790a22a). "Down" only means that no conductor
accepted a report: a conductor backlog, a report dropped for clock skew (more than twice `[data_path] max_skew_s`)
or an agent stuck in its report loop look the same. So before anything is refused, the API (or the conductor) asks
the agent for its status, with a 5 s timeout, once per 15 s per host. When the agent answers, calls go on as usual
and the log says `its reports are not getting through`. When it does not, nothing waits for it: a call to one of
its sandboxes tries the data path (refused at once, or after `[data_path] connect_timeout`, 2 s, when the host is
unreachable) and answers 503 `AgentUnavailable` saying how long the host has been silent (not which host: the
API's log names it under the request id, P30), instead of waiting `[api] rpc_timeout` (60 s) for a 504. A create
that claims one of its warm VMs drops that VM (deleted in the background) and goes cold at once, and a delete
finishes without the agent. The agent destroys the VM when it
reports again: the conductor destroys every sandbox in a report that the database had deleted before the report was
built (code: `AgentAPI._check_up` and `_answers`, `sandredu/agent/rpcapi.py`; `ConductorManager._finish_delete`
and `_just_deleted`; unit tests in `tests/unit/test_host_down.py` and `tests/unit/test_cleanup_once.py`). Before
this change such a create waited 60 s for the claim and up to 60 s more for the conductor's delete. The data path is
tried first because reports travel over RabbitMQ: during a RabbitMQ outage every host looks silent while its agent
still answers directly. In the first `host_down_after_s` after an agent stops, calls still wait for the RPC timeout,
which lets an agent that restarts within it answer them. The API reads `host_down_after_s` too: set it to the same
value in the API's configuration as in the conductor's.

**Refreshing warm VMs** after a change only new VMs see (engine options, the network, prefault): disable the host, wait
one warm plan, enable it. The trim deletes the old warm VMs and the planner builds new ones (inferred from
`sandredu/conductor/manager.py:623-630`; not run for this purpose).

### Removing a host

To decommission a host: disable it, wait until it has no sandboxes, stop `sandredu-agent` and `sandredu-vmm` there,
then `sandredu-manage host delete <host>`. It refuses while the database still places live sandboxes on the host,
removes the host's sandredu provider from Placement (and sandredu's own root in dedicated mode) and its row
(code: `host_delete`, `sandredu/cmd/manage.py`; unit-tested). A host whose agent still runs registers itself again.
A host whose agent stopped reporting gets no new sandboxes or warm VMs after `[conductor] host_down_after_s` (60 s),
and calls to its sandboxes answer 503 once its agent does not answer a status call either (section 3, when an agent
stops answering).

## 4. Templates

A template is a database row that points at two Glance images: a raw ext4 root filesystem whose init is
`/sbin/sandredu-guest`, and an uncompressed `vmlinux` stored as `aki` ([glance.md](../glance.md); code for the default
boot arguments: `sandredu/api/app.py:76-77`). `scripts/build-template.sh` builds an Ubuntu 24.04 and Node.js one;
`templates/desktop-browser/build.sh` builds one with a desktop and Firefox reached through noVNC on port 6080
(2 vCPUs, 2048 MiB; its [README](../../templates/desktop-browser/README.md) has the steps to add it).

```
openstack image create --disk-format raw --container-format bare --file rootfs.ext4 <rootfs name>
openstack image create --disk-format aki --container-format aki --file vmlinux <kernel name>
openstack sandbox template create <name> --rootfs <image id> --kernel <image id> \
    [--engine cloud-hypervisor | qemu] [--vcpus 1] [--memory 512] [--disk 4] [--boot-args <args>] \
    [--warmup "node -v"] [--warm 2] [--public]
openstack sandbox template list | show <template> | delete <template> [<template> ...]
```

- `--public` needs admin (`sandredu:template:publicize`). Names are unique per project; a second one answers 409 (code:
  `sandredu/db/models.py:40`, `sandredu/api/app.py:822-823`). A name resolves to the caller's own template first, then
  to a public one (code: `sandredu/db/api.py:88-100`).
- `--warmup` (repeatable): every command runs once in the template boot before the snapshot and must exit 0 within
  120 s; with `[agent] prefault` the last one runs again in each warm clone before it waits for a claim (code:
  `sandredu/agent/templates.py:107-113`, `sandredu/agent/manager.py:247-250`).
- `--engine` is checked against the engines the hosts reported: once any host has reported, an engine no host
  runs answers 400 (code: `API.template_create`, `sandredu/api/app.py`). Before any host reports there is nothing
  to check against; such a template gets no warm VMs and its creates answer 503 until a host runs the engine.
- There is no template update: register a new template and delete the old one. Two exceptions. Its images:
  `sandredu-manage template set-image <template> --rootfs <image> [--kernel <image>]` replaces the root filesystem
  (and kernel) of an active template in place, keeping its id and name; a new image must be an active Glance image
  the template's project could use, and a template built from a container image is refused. Each
  host's snapshot key then carries the new images' generation, so the next warm fill or cold create there builds a
  new snapshot from the new image, and the conductor's warm plans replace the warm VMs built from the old one;
  running sandboxes, their snapshots and forks keep the image they started from. Rolling back is `set-image` with the
  old ids (rollout-step2.md, section 2). Its range for live
  resizes: `sandredu-manage template set-elastic <template> --max-vcpus N --min-memory-mb M --max-memory-mb X`
  (or `--off`) changes `extra.elastic` in place, keeping the template's id, so its sandboxes' forks and creates from
  their snapshots keep working (a delete would orphan them: a sandbox made from a snapshot needs its template
  active). It refuses a range that live sandboxes or snapshots of the template are outside unless `--force`, and the
  conductor's next warm plans replace the template's warm VMs built for the range before, beside them, one target at
  a time ([../elastic.md](../elastic.md), "Making an existing template elastic").

`sandredu-manage template register --name <n> --project-id <p> (--rootfs-image-id <id> --kernel-image-id <id> |
--local-path <dir>) --boot-args <args> [--public] [--engine ...] [--warmup '[["node","-v"]]'] [--warm N]` writes the row
straight to the database (code: `sandredu/cmd/manage.py:30-46,101-114`). `--local-path` is for hosts that already hold
`vmlinux`, `rootfs.ext4` and `scratch.ext4` there (code: `sandredu/agent/templates.py:73-75`). Like the API it falls
back to the default boot arguments when neither `--boot-args` nor a `template.json` with `boot_args` in the local path
gives them (code: `sandredu/cmd/manage.py:36-42` and `sandredu/api/app.py:76-77`).

**On the host** (code: `sandredu/agent/templates.py:29-130`):

- At the first warm fill each Glance image is downloaded once per host into `<state_path>/images/<image id>/`, and one
  sparse 4 GiB scratch image `<state_path>/images/scratch-4096M.ext4` serves every template (measured: RUNLOG 03:47 to
  03:51).
- One snapshot per template, size, network and host fingerprint, in `<state_path>/snapshots/`. The first create of a
  new size builds one: 3.3 s with the build, 0.9 s for the next create (measured: RUNLOG 04:12).
- The fingerprint is the CPU model and flags plus the engine version, so a Firecracker or Cloud Hypervisor upgrade
  rebuilds every snapshot on first use (code: `sandredu/engines/firecracker.py:100-113`,
  `sandredu/agent/templates.py:185`).
- On the qemu engine the "snapshot" is a validation boot that records the files and boot arguments, and its
  fingerprint names only the QEMU version and the acceleration (`qemu8.2.2-tcg`): nothing restores from memory
  (code: `QemuEngine.build_snapshot`, `host_fingerprint` in `sandredu/engines/qemu.py`).

**Delete** is soft: status `deleted`, renamed `<name>.deleted.<id prefix>` so the name is free again (code:
`API.template_delete`, `sandredu/api/app.py`). `sandredu-manage db purge` removes the row once no sandbox row refers to
it (section 11). Running sandboxes of the template keep running. The next warm plan
deletes its warm VMs (measured: RUNLOG 02:07); a later reconcile removes its files from the hosts (below). For another
project's private template, an admin needs a token scoped to that project (section 2, Policy).

**Garbage collection on hosts.**

- Every reconcile (`reconcile_interval`, 60 s) the conductor sends each agent the templates and images still in use
  (code: `sandredu/conductor/manager.py:720-727`). The agent removes images no live template uses, snapshots of deleted
  templates or of a fingerprint it no longer has, and snapshots unused for `snapshot_unused_hours`; never a snapshot a
  live sandbox started from, and nothing younger than `template_gc_min_age_s` (code:
  `sandredu/agent/manager.py:504-520`, `sandredu/agent/templates.py:140-198`). Measured: 4 templates and 4 snapshots
  pruned, the 2 active ones kept (RUNLOG 03:27).
- Every 600 s the agent deletes archived event logs older than `events_retention_hours` and orphan owner-process files,
  then runs the engines' cleanup: Firecracker jails, and their cgroups, of VMs that are gone and older than 5 minutes.
  The same cleanup runs at agent start (code: `sandredu/agent/manager.py:641-651,777`,
  `sandredu/engines/firecracker.py:452-474`). Measured: 75 stale jails removed, 23 GB down to 2.3 GB (RUNLOG 04:16).
- An archived event log takes about 8 KB on disk (measured: 42899 logs in 339 MB after the 2025.1 soak, RUNLOG
  20:43), so the default 168 hours (plus up to a day, since whole days go) hold about 8 GB per host at that soak's
  5350 sandboxes an hour (inferred from those numbers). Size `state_path` for it, or lower the retention.
- With `events_retention_hours = 0` only the event log pruning is skipped; the jail cleanup still runs every 600 s
  (code: `AgentManager.report`, `sandredu/agent/manager.py`; changed in 1c951bf, before which `0` stopped both).

## 5. Quotas

sandredu checks each create against Keystone unified limits through oslo.limit and counts usage from its own database,
so Nova's allocations never count against sandbox limits (code: `sandredu/common/quota.py:1-17,67-71`). The API reads
`[quota] driver` (`noop`; Kolla sets `unified_limits`), `[quota] limits_cache_s` (`60`) and `[oslo_limit]`: service
credentials plus `endpoint_service_type = sandbox`, `endpoint_region_name`, `endpoint_interface` (code:
`sandredu/common/quota.py:34-52`, `kolla/ansible/roles/sandredu/templates/sandredu.conf.j2:95-112`).

A create adds 1 to `sandboxes` and its size to `sandbox_vcpus`, `sandbox_memory_mb` and `sandbox_disk_gb` (the scratch
disk, counted since 2026-11-07: a cloud that upgrades must register this limit first, or every create is refused,
as oslo.limit treats a missing registered limit as 0). Usage counts sandboxes in
`claiming`, `building`, `running` and `paused`; warm VMs belong to no project and do not count (code:
`sandredu/common/quota.py:54,204-205`, `sandredu/db/api.py:491-502`).

```
openstack registered limit create --service sandredu --region RegionOne --default-limit 20 sandboxes
openstack registered limit create --service sandredu --region RegionOne --default-limit 40 sandbox_vcpus
openstack registered limit create --service sandredu --region RegionOne --default-limit 40960 sandbox_memory_mb
openstack registered limit create --service sandredu --region RegionOne --default-limit 400 sandbox_disk_gb
openstack limit create --service sandredu --region RegionOne --project <project> --resource-limit 50 sandboxes
openstack registered limit list --service sandredu
```

Kolla's role keeps the four registered limits in step with `sandredu_registered_limits` (20, 40, 40960, 400) at every
deploy or reconfigure: it creates the missing ones and updates those whose default changed, in the region
`openstack_region_name` (code: `kolla/ansible/roles/sandredu/tasks/register_limits.yml:51-121`,
`kolla/ansible/roles/sandredu/defaults/main.yml:251-255`; changed in 65692e0 and 4290235). Project limits
(`openstack limit create`) are left alone.

- A resource without a registered limit counts as limit 0, so every create answers 413; `-1` means unlimited (code:
  `sandredu/common/quota.py:227-229`).
- Every limit needs the region `[oslo_limit] endpoint_region_name` names: a limit without one is invisible and counts
  as 0 (measured: RUNLOG 02:15 to 02:22).
- Over a limit, the create answers 413 with oslo.limit's message, for example
  `Resource sandboxes is over limit of 1 due to current usage 1 and delta 1` (measured: RUNLOG 02:15 to 02:22).

**How fast a change applies.** Each API process uses a project's limits for `limits_cache_s` (60 s); then the next
create still uses them while a background thread fetches new ones, and after 10 times `limits_cache_s` without a fetch
the create waits for fresh limits (code: `sandredu/common/quota.py:141-163`). So a new limit applies within about a
minute plus one create on each API process; restart the API to apply it at once, or set `limits_cache_s = 0`. The cache
brought the quota check from 86.8 ms to 3.2 ms per create (measured: RUNLOG 02:29 to 02:48). The `strict-two-level`
model skips this cache (code: `sandredu/common/quota.py:214-220`).

**Nova quotas.** With `allocation_project = owner`, a Nova that counts usage from Placement counts the tenant's
sandboxes against its cores and RAM; `service` avoids that (code:
`nova@stable/2026.2:nova/scheduler/client/report.py:2606-2613`; [placement.md](../placement.md) F9 and I4).

## 6. Capacity and Placement

Per host, the agent keeps one child provider `<host>:sandredu` under Nova's compute node provider, found by name
(`[placement] compute_node_name`, else `[DEFAULT] host`) (code: `sandredu/placement/client.py:319-348`): inventory
`CUSTOM_SANDREDU_DISK_GB` = `[agent] disk_gb` and `CUSTOM_SANDREDU_SLOT` = `[agent] max_sandboxes`; traits
`CUSTOM_SANDREDU_HOST`, `CUSTOM_SANDREDU_ENGINE_<ENGINE>` per engine and `CUSTOM_SANDREDU_FP_<fingerprint>`. Measured:
`sandredu-aio:sandredu` under `sandredu-aio` with those traits (RUNLOG 00:48 to 00:50).

A sandbox is one Placement consumer (its own UUID, consumer type `SANDBOX`) holding `VCPU` and `MEMORY_MB` on the
compute node provider (no `VCPU` with `[placement] book_vcpus = false`) and the two custom classes on the child
(code: `sandredu/placement/client.py:198-297`). Warm VMs hold allocations too, under sandredu's service project; a
claim moves the allocation to the owner's project when `allocation_project = owner` (code:
`sandredu/conductor/manager.py:195-221,584-598`).

**Why there is no double booking with Nova**: CPU and RAM come from the inventory Nova schedules on, and Nova never asks
for `CUSTOM_SANDREDU_*`. Measured: with 4 warm sandboxes holding 2048 MB, allocation candidates offered exactly the
remaining 5381 MB of the compute node and nothing for 5382 MB (RUNLOG 04:05). Nova's own usage numbers
(`os-hypervisors`) leave sandboxes out (inferred: they come from Nova's instances; [placement.md](../placement.md) I5).

Check it with osc-placement (the commands of `scripts/vm/placement-check.sh:9-28`, measured in the VM):

```
export OS_PLACEMENT_API_VERSION=1.39
openstack resource provider list --name <host>
openstack resource provider list --name <host>:sandredu
openstack resource provider inventory list <provider uuid>
openstack resource provider usage show <compute node uuid>
openstack resource provider show <compute node uuid> --allocations
openstack allocation candidate list --resource MEMORY_MB=<mb>
```

- **Capacity modes**: `shared` (default) is the one measured. `partition` reports a slice that the operator also
  reserves from Nova (`[placement] partition_vcpus` and `partition_memory_mb`; `partition` without them is refused
  with an error in the agent log, because Placement refuses totals below 1); `dedicated` (no nova-compute on the host)
  puts the same classes on a root provider `sandredu:<host>` and with 0 takes every CPU and the host's memory minus
  `[placement] reserved_host_memory_mb` (code: `AgentManager.partition`, commit 78bea70 for issue #1; unit-tested,
  neither mode has run on a real host; `docs/placement.md`).
- **No vCPU booking** (decision D24, off by default): `[placement] book_vcpus = false` on the conductors stops
  shared-mode sandboxes booking `VCPU` (their memory, disk and slot stay booked). What keeps them from taking CPU from
  Nova's VMs is then their weight (`[agent] sandboxes_cpu_weight`): have it in effect on every host first. The
  reconcile rewrites older bookings within a few minutes. The rollout order: [placement.md](../placement.md#novas-vms-first);
  what conductors that disagree do: [placement.md](../placement.md#no-vcpu-booking).
- **Inventory changes**: the agent re-asserts its provider, inventory and traits every `[placement] heal_interval`
  (60 s), so changes of `disk_gb`, `max_sandboxes` or `engines` apply without a restart and a provider deleted by
  hand comes back (code: 78bea70; unit-tested).
- **Disk**: every scratch disk starts as a sparse copy of one 4 GiB image (code: `sandredu/agent/templates.py:59-67`).
  A sandbox whose size asks for more (`disk_gb` of the template or of the request) gets it grown at the claim, online:
  the VMM grows the device, the guest agent the filesystem, and for a warm VM Placement books the larger disk first
  (code: `_grow_scratch`, `sandredu/shim/core.py:351-373`; `ConductorManager.grow_disk_allocation`; changed in 7d17299
  and 4290235). A size below 4 GiB still gets 4 GiB, so a guest can write more than Placement booked for it. What
  fills `<state_path>` is images, snapshot memory files, written blocks and jails: 26 GB, 17 GB of it stale jails
  before the jail cleanup existed (measured: RUNLOG 04:14). The warm planner stops at the disk inventory (measured:
  RUNLOG 01:17).
- **`nova-manage placement audit --delete`** deletes sandbox allocations as orphans (code:
  `nova@stable/2026.2:nova/cmd/manage.py:2644,2800`). The conductor's reconcile restores missing allocations of live
  sandboxes and removes those of deleted ones (`ConductorManager._heal_allocations`; measured in the VM: restored
  39 s after a delete, RUNLOG 07:17), so the window of possible double booking is up to one `[conductor]
  reconcile_interval`. Still, do not run it with `--delete` on sandbox hosts; a Nova patch is drafted in
  [upstream-patches](../upstream-patches/README.md).

## 7. Networking

Each sandbox gets a network namespace `sbx-<first 11 hex digits of its id>` holding the VM's TAP (`tap0`, guest
169.254.0.2) and an OVS internal port `sb<same digits>` on `br-int` that carries the Neutron port's MAC and IP; nftables
in the namespace translates between the two (code: `sandredu/agent/network.py:517-729`; design in
[network.md](../network.md)). Ports have `device_owner sandredu:sandbox` and `binding:host_id` = `[DEFAULT] host` (code:
`sandredu/agent/network.py:122-136`).

The sandbox network, once per cloud, with a router to an external network and a DNS server on the subnet:

```
openstack network create sandredu-sandboxes
openstack subnet create --network sandredu-sandboxes --subnet-range 10.250.0.0/22 \
    --dns-nameserver <resolver> sandredu-sandboxes-subnet
openstack router create sandredu-router
openstack router set --external-gateway <external network> sandredu-router
openstack router add subnet sandredu-router sandredu-sandboxes-subnet
```

Put its ID in `[neutron] sandbox_network_id` on the API, conductor and agent nodes (Kolla:
`sandredu_sandbox_network_id`).

- **DNS**: the guest's resolver is 169.254.0.1 (code: `scripts/build-template.sh:55`), and the namespace forwards port
  53 to the subnet's first `dns_nameservers` entry. A subnet without one leaves sandboxes without DNS (code:
  `sandredu/agent/network.py:661-669`). The test cloud's subnet has one (code: `scripts/vm/sandredu-deploy.sh:73-75`).
- **MTU**: the agent reads the network's `mtu` (1442 when absent) for the TAP and the OVS port, the owner process writes
  it into the guest at warm fill, and a TCP MSS clamp is the second guard (code:
  `sandredu/agent/network.py:637,699-704`, `sandredu/shim/core.py:243-252`). Guests report 1442 on Geneve (measured:
  RUNLOG 02:59).
- **Egress** is open by default (questions.md Q5). Every guest TCP connection except DNS goes through
  the owner process's egress proxy, which logs it and applies the sandbox's rules. Other traffic is dropped except DNS
  to the subnet's resolver (`[agent] egress_non_tcp = dns`, the default; `all` routes UDP and ICMP out unlogged, as
  before 2026-11-07); code: `sandredu/agent/network.py`, `prepare`. The proxy moved about 60 MB/s in the nested VM (measured: RUNLOG
  01:30).
- **Inbound**: on a network of the owner's (`network_id`), the port is the owner's: floating IPs and security groups
  work on it as on any port (`port_id` in `GET /v1/sandboxes/{id}`), and a create can name groups (`security_groups`)
  or the owner's own port (`port_id`, released and never deleted when the sandbox goes). On the cloud's sandbox
  network the ports are sandredu's, with `[neutron] security_groups`: no floating IPs, no traffic between sandboxes.
  [../network.md](../network.md), "The two kinds of sandbox network".
- **Port pool**: `port_pool_size` ports per host with `device_owner sandredu:pool`, adopted or trimmed at agent start
  (code: `sandredu/agent/network.py:214-485`); list them with `openstack port list --device-owner sandredu:pool`. A cold
  create plus first command took 522 ms median with the pool, 850 to 920 ms without (measured: RUNLOG 04:24 to 04:31).
- **Neutron port quota**: warm VMs' and pool ports are created without a project, so they belong to sandredu's service
  project (code: `sandredu/agent/network.py:122-133`, `sandredu/agent/manager.py:243-244`). That project's port quota must
  cover every warm VM and pool port of every host (inferred: Neutron gives a port without `project_id` the token's
  project; listing the ports' project would settle it).

**When a sandbox has no network**, check in this order:

1. `[agent] network_enabled = true` on the agent and `[neutron] sandbox_network_id` on the conductor, which gives warm
   VMs their network (code: `sandredu/conductor/manager.py:613`, `sandredu/agent/manager.py:235`).
2. The host's OVN chassis name equals `[DEFAULT] host`; otherwise Neutron cannot bind the port and
   `openstack port show <port_id>` shows a failed binding (inferred from N1 in [network.md](../network.md)).
3. `ovs-vsctl get Interface sb<digits> external_ids:ovn-installed` says `"true"`. The agent waits up to 30 s for it,
   then goes on without it and logs `OVN did not mark port <id> installed within 30 s`; a cold create's response
   shows it in `timings.conductor.agent.network.ovn_installed`. For a port taken from the pool, the agent asks
   Neutron after 2 s whether the port still exists; if it does not, the sandbox is unplugged and gets a new port,
   with the ERROR line `pool port <id> no longer exists in Neutron` (code: `NetworkManager.prepare`,
   `sandredu/agent/network.py`; unit test `test_a_pool_port_deleted_meanwhile_is_replaced`). Before 2026-11-07 a
   cleanup racing a port's return to the pool could delete a pooled port, and 11 sandboxes of the 2025.1 soak got
   such a port: 30 s creates without network (RUNLOG 2026-11-07 13:26).
4. DNS and MTU as above: the event log's `vm.net_config` record shows the MTU written and whether it worked;
   `ip netns exec sbx-<digits> nft list ruleset` shows the namespace's rules.
5. The router has an external gateway (egress), and the port's security group allows what you expect (inbound).

## 8. Observability

**Logs.**

- Kolla: in the `kolla_logs` volume, at `/var/log/kolla/sandredu/` inside the containers: `sandredu-api.log`,
  `sandredu-conductor.log`, `sandredu-agent.log` (code: `kolla/ansible/roles/sandredu/templates/sandredu.conf.j2:3-10`)
  and uWSGI's `sandredu-api-uwsgi.log` (code:
  `kolla-ansible@stable/2026.2:ansible/roles/service-uwsgi-config/defaults/main.yml:4-5`). sandredu_vmm writes only to
  its container output (`podman logs sandredu_vmm`): one line at start with the result of its cgroup delegation (code:
  `sandredu/cmd/vmm.py:62`; measured: RUNLOG 01:35).
- Manual install: `/var/log/sandredu/`; with only `log_dir` set, oslo.log names each file after the program (code:
  oslo.log 8.3.2 in the `.venv`, `oslo_log/log.py:102-104`). The vmm's line is in `journalctl -u sandredu-vmm`.
- Per sandbox, on its host under `<state_path>/sandboxes/`: `<id>.shim.log` (the owner process's stdout and stderr:
  start failures, tracebacks; kept while not empty), `<id>.shim.json` (its config), `<id>/events.jsonl` (the live event
  log), and after a destroy `archive/<UTC day>/<id>.events.jsonl` (the archived log; whole days are removed after
  `[agent] events_retention_hours`), or for a sandbox of `[agent] long_retention_projects`
  `archive-long/<UTC day>/<id>.events.jsonl` and later `<id>.summary.jsonl` in its place (below) (code: `sandredu/vmm/server.py:86-100`, `sandredu/shim/eventlog.py`,
  `sandredu/agent/shims.py:160-246`). The VMM's own log (`firecracker.log`, `cloud-hypervisor.log`) sits in the VM's
  directory, the jail root under the jailer, and goes with the sandbox; when Firecracker dies before its API is up, the
  tail of that log is part of the error (code: `sandredu/engines/firecracker.py:156-164`).

Log lines worth an alert (logger names are module names; code: the files named):

| Logger | Message starts with | Means |
|---|---|---|
| `sandredu.agent.manager` | `placement report failed; will retry` | no Placement provider for the host (section 9) |
| `sandredu.agent.manager` | `owner process of <id> does not answer`, `... exited` | a sandbox ended without a delete |
| `sandredu.agent.manager` | `warm fill <id> failed` | a warm VM could not be built |
| `sandredu.conductor.manager` | `warm VMs of template ... failed builds in a row` | warm builds paused for that template, size and host |
| `sandredu.conductor.manager` | `warm target ... not placeable` | Placement has no room on that host |
| `sandredu.conductor.manager` | `sandbox <id> (...) is gone from <host>` | the database and the host disagreed; cleaned up |
| `sandredu.api.app` | `claim of warm VM <id> failed` | a broken warm VM; the create went cold |
| `sandredu.agent.rpcapi` (API process) | `data path of <host> unreachable` | data path down, RPC used |
| `sandredu.agent.datapath` | `data path: rejected` | wrong secret, clock skew or a replay |

**Event log.** `openstack sandbox event list <sandbox> [--since <seq>] [--limit <n>]` lists one sandbox's ordered,
hash-chained log: API calls, egress connections, rule decisions, engine events and guest process events (advisory,
`trust: guest`) (code: `sandredu/shim/eventlog.py:1-10`; record kinds in the [API reference](../reference/api.md)
section 7). The command cuts `data` to 200 characters; `GET /v1/sandboxes/{id}/events?since=<seq>&limit=<n>` returns
full records, at most 10000 per call (code: `sandredu/osc/v1/sandboxes.py`, `sandredu/api/app.py`).
`openstack sandbox event export <sandbox> [-o <file>]` saves the whole log as JSON lines, hash chain included, and
checks the chain while it writes (exit 1 when it is broken); `sandredu-manage events verify <file>` checks it again
later (unit test `test_event_export_writes_the_chain_and_checks_it`).

- A deleted sandbox's log stays readable while its host keeps the archive (`events_retention_hours`). The API asks the
  host's agent, so that agent must be up (code: `sandredu/agent/manager.py:569-579`).
- A sandbox that ends without a clean destroy (vmm restart, host reboot, crash) keeps its log too: when its owner
  process is gone, the agent's destroy moves the log to the archive before it removes the sandbox directory (code:
  `ShimSupervisor.destroy`, `sandredu/agent/shims.py:160-187`; changed in 17d4d08). Archives live under
  `<state_path>/sandboxes/archive/<UTC day>/` and are removed a whole day at a time (code: `archive_path` and
  `prune_archives`, `sandredu/shim/eventlog.py`).
- Logs stay on the host; nothing ships them elsewhere. Check a file's hash chain on the host with
  `sandredu.shim.eventlog.verify(<path>)` (code: `sandredu/shim/eventlog.py:109-120`); the API reference has a check for
  records fetched over the API.

**Event log retention for listed projects.** `[agent] long_retention_projects` names projects whose sandboxes' logs
are kept longer, and with less in them: for redu, the one project that holds every sandbox bought by card (its paid
sandboxes' terms promise connection and command logs in full for 30 days, then without their content for up to 24
months). Every other project's sandboxes keep the short archive above, unchanged. Code: `sandredu/shim/eventlog.py`
(`keep_long`, `route_long`, `summarise`, `retain_long`), `ShimSupervisor.destroy`, `AgentManager.events` and
`_long_retention_in_background`, `db.purge`; tests: `tests/unit/test_long_retention.py`.

- Where: at a sandbox's destroy, once its log is archived, the agent moves it from `archive/<UTC day>/` to
  `archive-long/<UTC day>/` (the same day) when the project in the log's own `sandbox.claim` record is listed (the
  host's record of the claim; the owner process reads no configuration, so the agent decides). `events_retention_hours`
  never reaches that root. A rule's `kill` ends the VM in its owner process, which archives the log at once; the sandbox
  is then deleted at the agent's next report (`[agent] report_interval`, 10 s by default; 30 s later when the first ask
  could not be served; at most 2 a second per host, in bursts of 10), and that delete moves the log. An agent restart,
  or the owner process dying, between the kill and the delete leaves the sandbox `error` and unbooked until it expires,
  as for any owner process that dies (code: `sandredu/conductor/manager.py:876-885`; its log is then moved by the sweep
  below). Without the jailer the engine's destroy removes the sandbox's directory, control socket included, so the agent
  reaches the owner process only over the connections it holds; a delete that finds none takes it for gone, as above,
  and the last usage reading is lost. For a log no destroy moved in time (a conductor from before 30 Nov 2026 drops that
  request, and the sandbox then waits for its expiry; logs archived before this release or before their project was
  listed), every run (600 s) the agent also sweeps the short archive's past UTC days (not today's, still being written)
  for logs of listed projects: each day is read once after the agent starts and again after each change, within a run of
  the day's end, long before `events_retention_hours` (168 h) prunes it. It reads each log up to its claim record; a log
  it cannot read is logged ("could not read the event log") and its day read again at the next run. Only a day already
  due for pruning when the agent starts can go before it is read.
- When: in full until `long_retention_full_days` (30) after the end, then a summary replaces it, which is deleted
  `long_retention_days` (730) after the end. Whole UTC days, as the short archive: in full for 30 to 31 days, the
  summary until 730 to 731 days, checked every 600 s. Logs kept go on to their summary and deletion on schedule also
  after their project leaves the list (but see Rows). With `long_retention_days` at or under
  `long_retention_full_days` a log is deleted in full, with no summary.
- What a summary keeps, per record: `seq`, `t_ns` (the time), `sandbox_id`, `source`, `kind` and `trust`, and of
  `data` only finite numbers of at most 2^53 under these keys: byte sizes (`bytes`, `bytes_up`, `bytes_down`,
  `in_bytes`, `out_bytes`, `stdout_bytes`, `stderr_bytes`, `from_bytes`, `want_bytes`, `memory_mb`), durations
  (`duration_ms`, `took_ms`, `ms`, `host_round_trip_ms`, `waited_s`, `idle_s`) and the seq of the record it answers
  (`seq`, `request_seq`: an `exec.result`'s request, an `egress.close`'s connection). All of these are measured by the
  host. Everything else goes: argv and command lines, output, paths, host names, addresses, ports, headers, owners,
  rules and their messages, reasons, errors, file hashes, and the numbers the guest itself reports (an exec's
  `guest_duration_us`, a grown disk's `to_bytes`: a guest with root can write any number there, and a number of
  thousands of digits holds text). A guest record keeps no data at all, and its kind only when it is `proc.exec` or
  `proc.exit` (else `guest.other`: the guest chose that text). `mono_ns` goes too.
- Modes: a summary has at most 10000 records and its last one. One per record of the full log while there are no
  more (`"summary": "event"`); else one per UTC hour, source and kind while those are no more (`"hour"`: `t_ns` the
  hour's start, `data` the `count`, `first_seq`, `last_seq` and the sums of the sizes and durations; seqs 1, 2, 3
  ...); else the same per UTC day (`"day"`). Measured on this PC (`tools/measure_event_summary.py`, RUNLOG 2026-11-30
  17:21): an agent's session of 9998 records, 451 bytes a record in full, became a summary of 318 bytes a record (the
  hash chain is most of it), 3.2 MB, the most event mode keeps; 12002 records, 9 hour records (3251 bytes); a sandbox
  alive 30 days with 15 kinds in every hour (10800 hour buckets), 451 day records (158865 bytes). So a summary stays
  within about 3.5 MB.
- Integrity: a summary's records form a hash chain of their own from the genesis value, so editing or dropping one
  shows. Its last record, `log.summarised` (source `engine`), says the mode, how many records the full log had,
  whether the full log's own chain verified when it was summarised (`verified`, `first_bad_seq`), how many of its lines
  could not be read (`unreadable_lines`, skipped) and the full log's last hash (`head`): whoever kept that hash from a
  read of the full log can tell the summary came from it. The summary is written whole and renamed into place before
  the full log is removed; a log that cannot be summarised (a full disk) stays in full, is logged ("could not
  summarise the event log"), and is tried again in 600 s.
- Reading: `GET /v1/sandboxes/{id}/events` reads the full log, then the summary (in event mode with the full log's
  seqs, so paging with `since` works across). `openstack sandbox event export` and `sandredu-manage events verify
  <file>` check a summary's own chain, say it is one, and exit 1 when its last record says the full log's chain was
  broken when it was summarised, as they do for a broken chain.
- Cost: the summaries and the sweep run in the agent's process, in a thread of their own that the agent's shutdown
  does not wait for: measured 27 to 35 microseconds a record in event mode, 17 to 18 in hour and day mode, so a day of
  a million listed records costs the agent about half a minute of CPU when that day's turn comes. Each run also lists
  the directories of the days whose summaries are kept (up to 730).
- Rows: the API finds a deleted sandbox's host through its database row, which the conductor removes after
  `[conductor] purge_deleted_after_days` (30). For listed projects it keeps the row until `long_retention_days` plus a
  day, and once `purge_deleted_after_days` passed it clears the row's name, metadata, decision, volumes, fault,
  timings, addresses, network and port (once; the id, project, user, host, template, size, status and times stay).
  `sandredu-manage db purge` does the same. So set these options where every service reads them
  (`/etc/kolla/config/sandredu.conf` with Kolla), or the conductor removes the rows after 30 days and the summaries can
  no longer be read over the API; the same happens to a project taken off the list (its logs still go on schedule on
  the hosts). Effects of the kept rows: a deleted template they name stays in the database until they go (the purge
  removes only templates no row names), and after the usage row's purge (`purge_usage_after_days`, 90)
  `GET /v1/sandboxes/{id}/usage` of such a sandbox answers zero totals from the kept row instead of 404, as it does
  for any deleted row without a usage row. Each hourly purge pass reads the kept rows once or twice (the index on
  deleted rows does not hold the project; inferred, not measured on MariaDB): about 70 ms for 70000 kept rows at a
  million rows a second (inferred).
- Limits: the logs live on the host's `state_path`, as the short archive does: reinstalling or removing a host loses
  them unless `<state_path>/sandboxes/archive-long/` is copied first, and while a host's agent is down the API cannot
  read that host's logs. Root on the host reads the full logs during their 30 days. With `purge_deleted_after_days = 0`
  rows are never removed or cleared.

**Health checks.**

- API: `GET /healthcheck` answers without a token through oslo.middleware's healthcheck and its `[healthcheck]`
  options: `backends = disable_by_file` with `disable_by_file_path = <file>` answers 503 while the file exists, which
  takes one API process out of a load balancer (code: `sandredu/api/app.py:945-954`; oslo.middleware 8.2.0 in the
  `.venv`, `oslo_middleware/healthcheck/__init__.py:69`). `GET /` and `GET /v1` answer without a token too; Kolla's
  health check and HAProxy use `GET /` (code: `sandredu/api/app.py:939-944`,
  `kolla/ansible/roles/sandredu/defaults/main.yml:19-21,103`). None of them touches the database or RabbitMQ (code:
  `sandredu/api/app.py:431-440`): they show the process is up.
- Agent: `curl http://<host>:9071/healthcheck` answers `{"ok": true}` without authentication when `data_path_port` is
  set; it shows the listener is up (code: `sandredu/agent/datapath.py:100-102`). Liveness is `last_seen` (section 3).
- Kolla's container checks: conductor and agent need a connection to RabbitMQ's port, the vmm its socket (code:
  `kolla/ansible/roles/sandredu/defaults/main.yml:111,119,160`).

**Timings.** `POST /v1/sandboxes` returns `timings`: `path` (`warm` or `cold`), `checks_ms` and `checks_detail_ms`
(`policy`, `template`, `seam`, `quota`), `warm_db_claim_ms`, `agent_claim_ms` and `shim` on the warm path, `conductor`
with the network steps on the cold path, `cold_reason` (and `warm_claim_failed` after a failed warm claim) on
the cold path, and `api_total_ms` (code: `sandredu/api/app.py:483-562`). Exec returns
`duration_ms` (inside the guest) and `timings` with `api_total_ms` and `shim_round_trip_ms` (code:
`sandredu/api/app.py:672-677`). `GET` returns no timings. Medians on the test cloud: checks 3.3 ms, warm database claim
3.8 ms, agent claim 7.6 ms (measured: report.md section 2, Firecracker, data path on).

**Notifications.** `sandbox.create.end` and `sandbox.delete.end` with project, user, template, host, size, `claimed_at`
and `deleted_at`, through `[oslo_messaging_notifications]`; Kolla turns them on with Ceilometer (code:
`ConductorManager.create_sandbox`, `post_claim`, `_finish_delete`; `kolla/ansible/roles/sandredu/templates/sandredu.conf.j2`).
For billing: each sandbox gets one `create.end` and one `delete.end`. A warm claim's `create.end` is sent by the
conductor that takes its post-claim work with a compare-and-set (migration 0006); only when a conductor stops after
sending it and before recording it does another send it again, after 15 minutes. A sandbox deleted while it is
created gets a `delete.end` and no `create.end`. So key usage by sandbox id and keep the first of each event (code
and unit tests: `post_claim`, `test_two_takeovers_of_a_stale_post_claim_send_one_create_end`).

**Usage for billing by busy time (decision D14).** Each agent sends `sandbox.usage` for every claimed sandbox on its
host every `[agent] usage_interval_s` (3600 by default, 300 with the Kolla role; 0 sends no periodic ones), and a last
one with `final: true` as the sandbox is destroyed: `cpu_seconds` (its VM's CPU time, read from the VMM process's user
and system time, so the VMM's own small overhead too, over every VM process it had: a wake from a suspend starts a new
one), `paused_seconds` (paused by the API, a rule or an idle pause, or suspended: its vCPUs stop either way),
`suspended_seconds` (the part of those it was suspended to disk and held no memory) and `wall_seconds`, all counted from
the claim (a warm VM's boot, warm-up and wait are never counted), with `since`, `at`, project and user, and `period`
(the same four for the time since this sandbox's previous `usage`, from `period.start` to `period.end`). The totals are
what to bill from: an agent that restarts keeps them right, and its next period then starts at the claim. A resize that
changes a sandbox's size sends `sandbox.resize.end` with the size the database now holds (what quota counts) and `from`,
so billing by size follows every change after the create (code: `AgentManager.emit_usage`, `_final_usage`, `Shim.usage`,
`API._resize`; unit tests: `tests/unit/test_usage.py`).

**Usage in the database and over the API (decision D14, item 3; migration 0014).** The same totals also reach the
database, so a billing system can read them instead of listening to notifications: `GET /v1/sandboxes/{id}/usage` (one
sandbox, deleted ones too) and `GET /v1/usage?since=<ISO 8601>` (the caller's project; an admin may add
`project_id=`), policy `sandredu:usage:get` (admin or project reader) and `sandredu:usage:list:project_id` (admin);
the fields and the `since` rule are in the [API reference](../reference/api.md) (Usage, section 2). How they get
there:

- At every usage tick the agent sends its sandboxes' totals to the conductor in one cast (`record_usage`), signed with
  its host key like its reports (with `[data_path] secret` set; a replay changes nothing). At a destroy the agent's
  answer carries the owner process's last reading, which the conductor writes (final) before it records the delete;
  the agent also casts that reading from its sender thread.
- The conductor writes a reading only for a sandbox the database places on that host, for the owner the database
  holds, into `sandbox_usage` (one row per sandbox). Each total keeps the larger of the stored value and the reading's,
  and `at` the later, so readings that arrive late or twice, two agents at once, or a restarted agent never lower them;
  a suspended and woken sandbox keeps counting across its VM processes (`Shim.usage`). A final row takes no more
  periodic readings.
- No reading counts past a sandbox's delete. Once its row is `deleting` or `deleted`, its edge is `deleted_at` (the
  delete's start while deleting, its end once deleted) plus 2 x `[data_path] max_skew_s` (the clock difference a
  signed message may have; 120 s by default). A reading taken after the edge, periodic or final, comes from a VM that
  outlived the delete (its host was down or cut off, or the agent's destroy failed, and the host destroyed it when it
  reported again); it is cut back to the edge before it is written: `at` becomes the edge, wall time at most the time
  from the claim to the edge (paused and suspended at most that), and CPU time at most every vCPU busy for that wall
  and at most the stored CPU time plus every vCPU busy from the stored reading to the edge. So the CPU time the last
  tick had not seen yet still counts, and the hours a cut-off host kept the VM do not (code: `db.usage_edge`,
  `_clamp_at_delete`; review of 971255b, where a host back 5 h after a delete added 5 h of wall time).
- When a deleted sandbox's final reading never came (its host was down at the delete), the reconciler freezes its row
  with the last reading an hour after the delete (`final_by` = `conductor` in the table). The freeze keeps `at` (when
  the totals were read) and writes `recorded_at`, so `final` turns true at the same `at`: a reader that keeps the last
  `at` it saw must take `final` at an equal `at` (redu does), and `GET /v1/usage?since=` returns the frozen row to a
  `since` at or before its `at` or before the freeze. A final reading that still comes later is taken, through the
  same cut at the delete, and can only raise the totals.
- Freshness is the tick: `at` is about `[agent] usage_interval_s` old at most while the agent runs (the Kolla role sets
  `sandredu_agent_usage_interval_s: 300`; sandredu's own default is 3600). Usage between a sandbox's last tick and a
  host crash that took its owner process is not counted (at most one interval).
- Final rows are removed `[conductor] purge_usage_after_days` (90) after they became final, by the conductor's hourly
  purge; they outlive the sandbox rows' purge (`purge_deleted_after_days`, 30) on purpose. 0 keeps them.
- `GET /v1/usage?since=` reads only the rows it answers, not the project's 90 days of final rows: a UNION of the
  project's open rows, its final rows read since and its final rows written since, each a range of
  `sandbox_usage_project_at_idx` (`project_id`, `final`, `at`) or `sandbox_usage_project_recorded_idx` (`project_id`,
  `final`, `recorded_at`) (migration 0015; `db.usage_list_query`). Measured on MariaDB 11.8 with 250,000 rows: 45 rows
  read, against the whole table for the query before it (`docs/measurements/usage_list_plan_mariadb_2026-11-19.txt`).

Upgrading to it (section 10's order): the database sync adds `sandbox_usage` (migration 0014) and its two list
indexes (migration 0015) before any new service starts. While agents are new and conductors not yet, an old conductor logs an error for each `record_usage` cast (no
such method) and drops it; nothing else changes, and the first tick a new conductor takes has the complete totals,
since they are cumulative. Until the APIs are new, `GET /v1/usage` answers 404 (no route). The `sandbox.usage`
notifications are unchanged (code:
`ConductorManager.record_usage`, `_record_final_usage`, `reconcile`, `purge_usage`; `db.usage_record`, `usage_list`,
`usage_list_query`, `usage_freeze`, `usage_purge`; `API.usage_show`, `usage_list`; unit tests: `tests/unit/test_usage_api.py`).

### Metrics

`GET /v1/metrics` (admin, `sandredu:metrics:get`) gives Prometheus text format (code: `API.metrics`,
`sandredu/api/app.py`; changed in d45d308):

| Metric | Labels | Meaning |
|---|---|---|
| `sandredu_sandboxes` | `status`, `engine` | sandboxes by status, warm VMs included |
| `sandredu_warm_vms` | `host`, `template`, `vcpus`, `memory_mb` | ready warm VMs |
| `sandredu_warm_vms_on_networks` | `host` | ready warm VMs already on projects' own networks (`[seam] warm_on_networks`, docs/warm-networks.md section 11), which `sandredu_warm_vms` leaves out |
| `sandredu_host_up` | `host` | 1 when the agent reported within `[conductor] host_down_after_s` |
| `sandredu_host_disabled` | `host` | 1 when the host is disabled |
| `sandredu_host_cpu` | `host`, `of` | CPUs in the host's last minute: `threads` it has, `busy` with all it runs, used by `sandboxes`; none while its agent does not say ([placement.md](../placement.md#where-a-sandbox-gets-its-cpu)) |
| `sandredu_host_cpu_waiting` | `host` | the part of that minute, 0 to 1, in which a thread of the sandboxes there waited for a CPU (the kernel's `cpu.pressure`); none where the kernel does not count it |
| `sandredu_host_cpu_gives_way` | `host` | 1 when the sandboxes there give way to the host's other work by their weight (`[agent] sandboxes_cpu_weight`), or have a cap; 0 when neither, so that they take CPU from Nova's VMs like any program; none while the vmm does not answer |
| `sandredu_warm_build_failures` | `host`, `template`, `size` | failed warm builds in a row of a target whose builds are paused |
| `sandredu_templates` | | templates that are not deleted |

The values come from the database, so any API process can be scraped and all answer the same. Nothing is pushed to
Prometheus or statsd. Example alerting rules on these metrics (a host down, warm builds failing, no warm VMs,
sandboxes in error, the metrics missing) are in [prometheus-alerts.yml](prometheus-alerts.yml). Notifications (`sandbox.create.end`, `sandbox.delete.end`, `sandbox.usage`, `sandbox.resize.end`) carry the per-sandbox usage for
billing, and `GET /v1/usage` answers the same totals from the database.

**Thread dumps.** `kill -USR2 <pid>` makes the agent, the conductor, the vmm or an owner process write the stack of
every thread to its stderr, on the signal Nova's Guru Meditation report answers: the journal under systemd, `podman
logs <container>` under Kolla, and `<state_path>/sandboxes/<id>.shim.log` for an owner process (code:
`sandredu/common/debug.py`, Python's faulthandler; unit test `test_usr2_dumps_every_thread`). The API runs under
uWSGI, which has its own signals, and does not take it. Owner processes and the vmm get it when the vmm restarts
(section 10).

**Memory reports.** `kill -USR1 <pid>` makes the same processes write a memory report: RSS, threads and open
descriptors; glibc's bytes in use and bytes free inside its arenas; Python objects by type. Each report compares with
the one before it, so two reports an hour apart show what grew in that hour. The agent and the conductor log it at
INFO (lines start with `memory report:`), the vmm and owner processes on stderr. With `PYTHONTRACEMALLOC=1` in the
service's environment, the report also lists the source lines whose live allocations grew most; that costs CPU and
memory, so set it only while looking for a leak, and restart without it after. RSS that grows while Python's objects
and traced bytes stay flat points at the allocator (free bytes kept in malloc's arenas), not at sandredu's code. The
report holds the interpreter while it counts objects (up to about a second in a large process). Code:
`sandredu/common/debug.py`; unit tests in `tests/unit/test_debug.py`. The API under uWSGI does not take it. A process
started from an older version ends on USR1 (the signal's default action): the vmm and owner processes take it only
after the vmm restarts (section 10), so check what a process runs before signalling it.

## 9. Troubleshooting

| Symptom | Cause | Fix | Source |
|---|---|---|---|
| the agent logs `port <id>: OVN did not release its conntrack zone within 10 s; deleting the port instead of reusing it` | with `[agent] rename_pool_ports = false`, a returned port joins the pool only once the integration bridge's `ct-zone-<port>` key is gone; it stayed (ovn-controller down or slow, or `[agent] ovs_bridge` is not OVN's integration bridge) | check that ovn-controller runs on the host and that `ovs-vsctl get Bridge br-int external_ids` lists `ct-zone-` keys; the port is deleted and the pool makes new ones, so creates go on, slower | code: `PortPool._check_zones`, `NetworkManager.zones_released`, `sandredu/agent/network.py` |
| the agent logs `port <id> (<address>) got no ARP answer from its gateway <address> within 2 s although OVN marked it installed (OVS interfaces with its id here: ...)` | the port carries no traffic on this host although OVN marked it installed: two OVS interfaces with its id (the log lists them; ovn-controller binds the port to only one of them), or the port's flows or binding are wrong, or, after an upgrade to Neutron 2026.1, the port is on a second OVN `Logical_Switch` of the network that has no router port (Neutron bug 2162974, [network.md](../network.md) step 6); with `; 2 ports in a row got none, so the gateway or this host's OVN is silent` the gateway or the host's OVN is silent (router down, ovn-controller stuck) and the check rests for 60 s | a pool port is deleted and replaced on its own; for a silent gateway check the router and `ovn-controller` on the host (`ovn-appctl -t ovn-controller debug/dump-local-bindings`); two `Logical_Switch` rows named `neutron-<network id>` in OVN's northbound database are the Neutron bug: remove the twin and run Neutron 2026.2; `[agent] gateway_check_s = 0` turns the check off | code: `NetworkManager._plug`, `NetworkManager.gateway_answers`, `sandredu/agent/network.py` |
| `sandredu-status upgrade check`: `Capacity modes` warns that hosts report no capacity mode | agents from before 0.1.0 among hosts in several modes; they count as the checking configuration's mode | upgrade those agents before mixing modes (section 10) | code: `sandredu/cmd/status.py` |
| the API answers 500 after a manual install with `memcached_servers` set | keystonemiddleware's memcached cache imports `memcache` | install `python-memcached` (in `requirements.txt` now) | measured: RUNLOG 05:07 to 05:16, `requirements.txt:16` |
| API or conductor fails on its first RPC call: `value required for option lock_path in group [oslo_concurrency]` | `use_queue_manager = true` takes an external lock | set `[oslo_concurrency] lock_path` to a directory the service user can write | measured: RUNLOG 05:07 to 05:16; code: oslo.concurrency 7.6.1 in the `.venv`, `oslo_concurrency/lockutils.py:230-233` |
| RabbitMQ refuses a queue: `PRECONDITION_FAILED ... inequivalent arg 'x-queue-type'` | sandredu declares classic queues where the cloud has quorum queues, or the reverse | copy `[oslo_messaging_rabbit]` from `nova.conf` | inferred from RabbitMQ's rules; noted in `scripts/vm/manual-install-test.sh:10` |
| no warm VM comes up; owner-process log: `Failed to write to .../sandredu-agent.service/sandredu/cgroup.subtree_control: Not supported` | `[agent] shim_launcher = local` under systemd: owner processes in the agent's cgroup | `shim_launcher = vmm`, the default since commit ca48416 | measured: RUNLOG 05:22 |
| sandredu-vmm prints `cgroup delegation not possible here (...)`; jailed or confined VMs fail | no writable cgroup v2 subtree (no `Delegate=yes`, or cgroup v1) | the shipped unit on cgroup v2, then restart the vmm on a drained host; or `cgroup_limits = false`, losing the limits | code: `sandredu/cmd/vmm.py:41-42`, `etc/systemd/sandredu-vmm.service:9-10` |
| a warm VM fails with `firecracker exited with N before its API came up: <log tail>` | the jailer or Firecracker refused to start; the tail says why | read the conductor's `warm VM ... failed` line or `<id>.shim.log` | code: `sandredu/engines/firecracker.py:156-164` |
| qemu engine: `the guest agent did not answer within 120 s` | the guest booted too slowly under emulation (a busy host) or not at all | read `serial.log` in the VM's directory (the guest console); raise `[qemu] boot_timeout` on a slow host | code: `QemuEngine._wait_guest`, `sandredu/engines/qemu.py` |
| qemu engine: `qemu did not start: ... vhost-vsock ...`, or no `/dev/vhost-vsock` | the `vhost_vsock` module is not loaded (the engine retries 8 random context ids when one is taken) | `modprobe vhost_vsock`; the Kolla role loads and persists it when `qemu` is among `sandredu_engines` | code: `QemuEngine._start`; `kolla/ansible/roles/sandredu/tasks/config.yml` |
| `No host can run this sandbox: engine <name> is not enabled on the host this sandbox was placed on`; the next line (API log, `fault_details`) is `host <host> runs <engines>` | a plan made before the host's engines changed (the conductor reads them from the agent's last report, every 60 s) | none: the next plan uses the new report | measured: RUNLOG 2026-11-12, D2; code: `AgentManager._start_vm` |
| sandredu-agent exits at start, logging `this host cannot run sandredu-agent as configured: ...` (CRITICAL) | the host lacks what an enabled engine or the network needs: a binary, `/dev/kvm`, `/dev/vhost-vsock`, cgroup v2, an OVN chassis of the agent's name, an IPv4 sandbox network, x86_64 | what each line names; the agent has reported and started nothing | code: `sandredu/agent/hostcheck.py`; measured: RUNLOG 2026-11-12 |
| `Neutron could not bind port <id> to the sandbox's host (binding:vif_type binding_failed)`; the next line (agent and conductor logs, API log, `fault_details`) is `host <host>: it must be an OVN chassis of that name, ...` | no OVN chassis of that name: ML2/OVS, ovn-controller down, or a chassis named otherwise | one name for the chassis and `[DEFAULT] host`; `openstack network agent list` shows the chassis | code: `Neutron.create_port` |
| `network <id> has no IPv4 subnet` | the sandbox network has only IPv6; or, for one create, Neutron answered the agent's subnet lookup with no subnets (once, 4 s after Neutron's server restarted) | add an IPv4 subnet; if the network has one, create again: the agent asks Neutron again for every port until it finds the subnet, then keeps it a minute | code: `Neutron.create_port`, `Neutron.ipv4_subnet`; inferred (Neutron logs no requests): RUNLOG 2026-11-13, 21:29:26 |
| sandredu-agent exits at start: `[neutron] security_groups is empty, so the shared sandbox network's ports get ...` | no isolating group for the cloud's sandbox network | set `[neutron] security_groups` (Kolla: `sandredu_sandbox_security_group`, `sandredu-sandboxes` by default) | code: `NetworkManager.host_problems` |
| create answers 409 `port <id> is in use (device_owner ..., device_id ...)` | the port belongs to a server, a router or another sandbox | a free port of the caller's | code: `_network_request`, `sandredu/api/app.py` |
| create answers 400 `security_groups apply to sandboxes on a network of yours` | groups were asked for on the cloud's sandbox network | add `network_id` (a network of the caller's) | code: `_network_request` |
| create answers 400 `a sandbox of engine <e> can have 0 volume(s) on this cloud` | `[firecracker] volume_slots` is 0 on the hosts (Cinder off), or the engine cannot attach volumes yet | set the slots (Kolla: with `enable_cinder`) | code: `API._check_volume_slots` |
| a create with volumes fails: `Cinder POST /attachments: ...` or an os-brick error | Cinder refused the attachment, or the host could not reach the volume (iSCSI: `iscsid`, the `iscsi_info` volume) | the agent's log; nothing stays attached (the cleanup lets go) | code: `sandredu/agent/volumes.py` |
| create answers 503 `... only hosts this create cannot use (fewer than <n> volume slot(s) for <engine>)` | the hosts with that many slots are full, disabled or down; Placement offered only hosts with fewer (the API log's line for the request names them: `offered: <hosts>`) | `openstack sandbox host list`; set `[firecracker] volume_slots` alike on every host | code: `Scheduler.select`, `ConductorManager.create_sandbox` |
| create answers 400 `volume <id> is multiattach` | the volume's type allows several attachments at once, and two sandboxes would mount one filesystem | a volume of a type without multiattach | code: `_volumes_request`, `sandredu/api/app.py` |
| a volume detach answers 409 `... is in use in the sandbox ...; held by: <pid>(<name>)` | processes in the guest have files, a working directory or a program on the volume | stop them, or detach with `force=true` (kills them) | code: `VOLUME_UNMOUNT`, `sandredu/shim/core.py` |
| a sandbox's volume shows `status: error` with a `fault` | an attach or detach failed half way and could not let go of everything (Cinder or the host's connection failed) | detach it again (it lets go of what is left), or delete the sandbox; the agent's log says what failed | code: `API._volume_failed`, `sandredu/api/app.py` |
| `cgroup limits are on (...) but VM <id> cannot get its own cgroup at ...` | the cpu and memory controllers were not delegated to sandredu-vmm | the vmm's log line `cgroup delegation not possible here`; or turn the limits off | code: `_make_cgroup` in `sandredu/engines/qemu.py` and `cloud_hypervisor.py` |
| template create answers 400 `image <id> has disk_format qcow2` | the root filesystem must be `raw`, the kernel `aki` or `raw` | upload them again in those formats ([glance.md](../glance.md)) | code: `check_template_images`, `sandredu/common/glance.py` |
| confined Cloud Hypervisor VMs: `Permission denied` on the API socket or the snapshot state | uid 42500 cannot reach its directory | `<state_path>` 0750 root:42500; the agent sets it when `unprivileged` is on, the Kolla role sets the group | measured: RUNLOG 03:16 to 03:21; code: `sandredu/agent/manager.py:586-598` |
| a working template's snapshots vanish and get rebuilt | two deployments with different databases share one `state_path`; each agent's cleanup deletes the other's files | give each deployment its own `state_path` | measured: RUNLOG 05:34 to 05:42 |
| `placement report failed; will retry` with `no compute node provider named <name>` | provider name differs from `[DEFAULT] host`, or no nova-compute | set `[placement] compute_node_name`; a host without nova-compute needs `[placement] capacity_mode = dedicated` (section 6) | code: `sandredu/placement/client.py:326-329` |
| a template has no warm VMs in `host list` | engine not in `[agent] engines`; host disabled; no Placement room (`not placeable`); builds failing and paused; `--warm 0`; agent down | per cause; `GET /v1/hosts` shows `warm_building` and `warm_backoff`, metrics `sandredu_warm_build_failures` | code: `sandredu/seam/default.py:32-58`, `sandredu/conductor/manager.py:556-632`; measured: RUNLOG 01:17 |
| creates take half a second or more | cold path: another size or network than the template's, or an empty warm set | use the template's size on the default network; raise `--warm` | code: `sandredu/api/app.py:479-481`; measured: report.md section 2 |
| 504 `a sandredu service (conductor or host agent) did not answer in time` | agent or conductor down, RabbitMQ trouble, or a call longer than `rpc_timeout` | check `last_seen` (or `sandredu_host_up`) and the agent log; section 3, when an agent stops answering | code: `_remote_error`, `sandredu/api/app.py` |
| 503 `The sandbox's host agent did not answer: its host has not reported for <n> s and its agent does not answer` | no conductor accepted a report from the host for more than `[conductor] host_down_after_s`, and the agent did not answer a status call within 5 s | find the host: the API log's WARNING for that request id (`answered 503 AgentUnavailable: ... \| host <host>, ...`), or `openstack sandbox show <id>` as admin; bring its agent back (agent log, `systemctl status sandredu-agent` or the container); its sandboxes answer again once a report gets through | code: `AgentAPI._check_up`; unit tests `tests/unit/test_host_down.py` |
| log `host <host> has not reported for <n> s, but its agent answers` | the agent works but its reports do not reach a conductor or are dropped: conductors down or behind, the agent's clock off by more than twice `[data_path] max_skew_s`, an unsigned report from an old agent, or a report loop stuck on Placement | conductor log (`report from <host> dropped: ...`), NTP, the agent log; meanwhile the host gets no new sandboxes | code: `AgentAPI._answers`, `ConductorManager._report_ok` |
| 503 `a service sandredu depends on (Placement, Neutron, Glance, Keystone or the database) did not answer` | one of them is down or unreachable from the API or conductor | the API or conductor log has the class and the address (`a service sandredu depends on did not answer: ConnectFailure: ...`) | code: `_remote_error`, `sandredu/api/app.py`; unit test `test_a_dependency_that_does_not_answer_is_a_503_without_its_url` |
| 503 `No host can run this sandbox: Placement returned no host ...` | no capacity, no host with the engine's trait, host disabled, or no provider | section 6 commands | code: `sandredu/scheduler/scheduler.py:19-63` |
| 413 `... over limit of 0 ...` on every create | no registered limit, or limits without a region | registered limits with `--region` | code: `sandredu/common/quota.py:227`; measured: RUNLOG 02:15 to 02:22 |
| 500 `unexpected Unauthorized`; API log `Unauthorized: agent refused the data path request: <reason>` | `bad signature` (the agent's `host_key` is not the one derived from the API's secret for that host name), `clock skew too large`, `replayed request` | `sandredu-manage data-path host-key <host>` on a controller and the agent's `host_key` must match; NTP on all nodes | code: `sandredu/agent/datapath_client.py:143-144`, `sandredu/common/datapath.py:73-107` |
| 500 `unexpected SSLError` on exec or create (the API log has the message) | the API cannot verify the agent's certificate | `[data_path] ca_file` on the API | code: `DataPathClient._conn`, `sandredu/agent/datapath_client.py` |
| API log `data path of <host> unreachable ... using RPC` | data path port blocked or off | open port 9071 on the internal network; agent log `data path listening` | code: `sandredu/agent/rpcapi.py:58-60`, `sandredu/agent/datapath.py:226-231` |
| agent log `... host_key (or secret) is empty; the data path stays off (the API uses RPC)` | no key on that agent | set `[data_path] host_key` (`sandredu-manage data-path host-key <host>`), restart the agent | code: `sandredu/cmd/agent.py` |
| HTTPS from sandboxes hangs while small requests work | guest MTU above the network's | `vm.net_config` in the event log; the network's `mtu` | measured: RUNLOG 00:51 to 01:04 (item 4), 02:59 |
| no DNS inside sandboxes | subnet without `dns_nameservers` | `openstack subnet set --dns-nameserver <ip> <subnet>`, then refresh warm VMs (section 3) | code: `sandredu/agent/network.py:661-669` |
| a cold create answers 5xx and leaves the sandbox `error` with a one-line `fault`, or `<Class>: unexpected error` | the build failed on the host; members get the class and the first line of sandredu's own errors, the class alone of others (P28) | as admin, `openstack sandbox show <id>` has `fault_details`: the whole error with the agent's traceback (up to 2000 characters, its start and end); the agent's and the conductor's logs have it whole (`Exception during message handling`) | code: `ConductorManager.create_sandbox`, `sandredu/common/faults.py`, oslo.messaging 18.3.1 `oslo_messaging/rpc/server.py:190-192`; unit tests `tests/unit/test_faults.py` |
| sandboxes in `error`, fault `owner process gone on the host` | vmm restart, crash, host reboot | delete them, or let the reconciler delete them when they expire (since 71fcffc); drain before vmm restarts | code: `ConductorManager.report_host` and `reconcile` |
| new owner-process code not in use after an upgrade | sandredu_vmm still runs its old image | drain, then restart sandredu_vmm | measured: RUNLOG 02:50 to 02:59 |
| `<state_path>/jail/firecracker/` keeps growing | jails of VMs that died with their vmm | restart the agent or wait 10 minutes (the cleanup runs every 600 s whatever `events_retention_hours` says, since 1c951bf) | measured: RUNLOG 04:14 to 04:16 |
| nova-compute INFO `has allocations against this compute host but is not found in the database` | sandbox allocations | none needed | code: `nova@stable/2026.2:nova/compute/resource_tracker.py:1768` |
| a deleted sandbox still runs on its host | deleted while its agent was down: the row is marked deleted even when the destroy failed | none: when the agent reports again, the conductor destroys every sandbox the host runs that the database has deleted or never had (log: `runs on <host> but is deleted or unknown in the database; destroying it`; since 0b6fd84). By hand: `ps -eo pid,args \| grep '[s]andredu.cmd.shim.*<id>'` on the host, then `kill -TERM <pid>` | code: `ConductorManager.report_host`, `sandredu/conductor/manager.py:421-441`; unit-tested |
| every RPC call (cold creates, deletes) takes at least half a second; API log lacks `using a blocking wait instead` | oslo.messaging 14.8.0 to 18.1.x (OpenStack 2024.1 to 2026.1) polls for replies every 0.5 s; sandredu replaces the wait at `rpc.init()` and logs that line once per process | check the line in the API, conductor and agent logs; `tools/measure_rpc.py` in the API container times bare calls (13 ms expected) | measured: RUNLOG 2026-11-07 11:20 to 11:29 |
| an exec longer than a minute ends with a closed connection or 504 | a proxy on the way ends idle requests after 60 s: uWSGI's HTTP router (`http-timeout`), HAProxy (`timeout client`, `timeout server`) | the Kolla role sets all three to `sandredu_api_request_timeout` (3660 s); a manual install's load balancer needs the same; `tools/check_long_exec.py` checks a 75 s exec | measured: RUNLOG 2026-11-07 11:21, 11:30 |
| 429 `... execs of this project are running in this API process` | the project had `[api] max_execs_per_project` execs running or followed in one API process and none ended within `exec_slot_wait_ms`, or half as many waited for that already | retry; raise the cap or the API's processes if the project needs more at once | code: `API._exec_slot`; measured: RUNLOG 2026-11-07 11:50 |
| a create answers 500 `DBDeadlock ... Deadlock found when trying to get lock` | MariaDB chose the create's transaction as a deadlock victim | since 8f553e7 writers retry deadlocks; an older version needs the retry or a client retry | measured on MariaDB 10.11: RUNLOG 2026-11-07 11:08 |
| every 4th exec or claim takes about 40 ms more | an agent from before ee94af3: its data path wrote headers and body in two sends without TCP_NODELAY | upgrade the agent | measured: RUNLOG 2026-11-07 11:00 to 11:06 |
| `GET .../files` answers 413 or 501 | 413: the file is longer than one answer (8 MiB), read it with `Range`; 501: a part after offset 0 from a template whose guest agent predates ranged reads | the Python client and `openstack sandbox file get` read in parts; rebuild old templates for parts | code: `API.file_get`; measured: RUNLOG 2026-11-07 11:53 |
| agent WARNING `vmm standby: ...` | the agent could not tell the vmm how many owner processes to keep started ahead of need: the vmm did not answer, or is older than the agent (that one logs at DEBUG) | check `sandredu_vmm` (`podman logs`, its socket); cold creates and warm fills then start Python as before, only slower | code: `AgentManager.report`; RUNLOG 2026-11-07 |
| every create and delete answers 500 `unexpected PermissionError`; the API log: `Permission denied: b'/var/lib/sandredu/tmp/oslo_read_shm_<host>_uwsgi'` | `[oslo_concurrency] lock_path` in the API container was made by root (a script run with `podman exec` before the API's first RPC call), so oslo.messaging's reply-queue manager cannot make its lock file (its counter in `/dev/shm/<host>_<process>_qmanager` too) | `podman exec sandredu_api chown -R sandredu: /var/lib/sandredu/tmp`, and the same for a root-owned `/dev/shm/*_qmanager`; images built from 784794e on make the directory for `sandredu` and fix its owner at start; run debug scripts with `--user sandredu` | measured: RUNLOG 2026-11-07 22:24 |
| nova-compute `Error updating resources ... Error creating thread: Resource temporarily unavailable` or `cannot fork child process`; `libvirtd.log` full of `failed to create mdevctl thread` | libvirt 10.0.0 (Kolla's Ubuntu Noble `nova_libvirt`) starts an `mdevctl-thread` for every network device that leaves the root namespace, one per sandbox, and they reached the container's process limit (2048) | restart `nova_libvirt` (the threads go), then take `mdevctl` out of its image where no mediated devices are used, or use a newer libvirt | measured: RUNLOG 2026-11-07 21:29; issue #19 |
| agent WARNING `owner process of <id> does not answer (vmm restart or crash); cleaning up`, the same id again every 20 s, for sandboxes already deleted | a sandbox's directory `<state_path>/sandboxes/<id>/` left holding only `shim.sock`: with the jailer, the code from eca403c to 6844654 removed the jail but not that directory | upgrade to 038ba87 or later; the agent's restart cleans each such directory up once | measured: RUNLOG 2026-11-07 20:51 |
| conductor WARNING `no post_claim since its claim at ... (taken at ..., not finished)` | a conductor took a warm claim's post-claim work and stopped before it finished (a restart, a crash) | nothing: the reconciler takes it over after 15 minutes; `create.end` may then reach billing twice for that sandbox (key by sandbox id, section 8) | code: `ConductorManager.post_claim`, `POST_CLAIM_STALE_S` |
| agent WARNING `delete port ...: ...; trying again in a minute`, INFO `trying the failed cleanup of ... again` | Neutron, or the vmm, did not answer when a sandbox was cleaned up | check Neutron (or `sandredu_vmm`); the agent tries again once a minute for an hour, then the next agent start's garbage collection finds what is left | code: `NetworkManager.retry_failed_deletes`, `AgentManager._retry_failed_cleanups` |
| owner process logs (`<state_path>/sandboxes/<id>.shim.log`) kept after their sandbox ended | a non-empty log is kept for an hour: a traceback, or `memory report:` lines if someone sent USR1 | read it; `prune` removes it an hour later | code: `ShimSupervisor.destroy`, `prune` |

## 10. Upgrades

Before and after an upgrade, `sandredu-status upgrade check` (oslo.upgradecheck, like `nova-status upgrade check`)
reports the database schema against the code, the data path secret and TLS, whether an agent still holds the shared
data path secret, whether the vmm socket is where the agent looks, isolation settings (`[neutron] security_groups`,
the owner-process launcher, the auth strategy), hosts that stopped reporting, agents that report no capacity mode
among hosts in several modes, and a JSON policy file. Exit code 0: all
passed, 1: warnings, 2: a failure (code: `sandredu/cmd/status.py`; unit-tested, the CLI against a migrated database).

**Order** (both install methods; why each step comes where it does):

1. Back up the database (section 11) and run `sandredu-status upgrade check`.
2. Schema first: `sandredu-manage db sync`. The migrations so far only add tables, columns and indexes, and widen
   one column (0012: `snapshots.size_bytes` to a 64-bit integer, which MariaDB does by copying the small `snapshots`
   table)
   (`0002_host_data_url`, `0003_leases`, `0004_host_warm_backoff`, `0005_sandbox_deleted_idx`,
   `0006_sandbox_post_claim_at`, `0007_sandbox_claimed_idx`, `0008_sandbox_volumes`, `0009_sandbox_resizing_at`,
   `0010_snapshots`, `0011_sandbox_floating_ip`, `0012_snapshot_size_fork`,
   `0013_sandbox_floating_ip_keep`, `0014_sandbox_usage`, `0015_sandbox_usage_list_idx`, `0016_template_builds`),
   which older code does not read, so the old services keep working on the new schema (code:
   `sandredu/db/migration/versions/`; inferred for the old services, which select only the columns they map). 0008
   also copies a sandbox's volumes out of its `decision`, where only main between 0.1.0 and 0008 kept them (never
   0.1.0). `sandredu-manage db version` prints the revision, `0016_template_builds` today. On
   a large `sandboxes` table the indexes take a while to build; MariaDB builds it online, without blocking writes (inferred from InnoDB's online
   DDL; not timed on a large table). 0006 copies the post-claim mark of rows that are not deleted from their
   `decision` into its new column, and new conductors write and read both, so neither an old nor a new conductor
   runs again a post-claim the other finished; only two new conductors are kept from running one at the same moment
   (an old one does not take the column).
3. Sandbox hosts next, when a release changes how the API and agents authenticate (0.1.0 does: per-host keys and
   signed reports, issue #11). A new agent that still holds the secret accepts requests signed with it (older APIs)
   and with its own key, and signs its reports, which an older conductor stores like any other field (code:
   `sandredu/agent/datapath.py:agent_keys`, `sandredu/conductor/manager.py:report_host`).
4. Then the API and conductor hosts. A new conductor drops unsigned reports, so do this after every agent is new,
   or those hosts stop getting work after `[conductor] host_down_after_s`. Conductors before APIs from 0013 on: a new
   API accepts `keep_on_delete` for a floating IP, and a conductor from before it deletes that floating IP with its
   sandbox instead of detaching it (review of a88dd73; the manual install's order, conductor then API, is the safe
   one, and with Kolla upgrade the conductor hosts first with `--limit`). **Suspend to disk:** a conductor from before
   it destroys a suspended sandbox as an orphan at its host's next report (its files with it), refuses its delete and
   never expires it; it also lacks the two calls a new API makes (`suspend_allocation`, `resume_allocation`). An API
   from before it answers 500 to an exec, a file call or a resume of a suspended sandbox. And Kolla restarts the API
   before the conductor on a host that runs both, so "conductors first" cannot hold there. So: before the upgrade, set
   `"sandredu:sandbox:suspend": "!"` in the policy file of every API (nobody may suspend; it takes effect without a
   restart), upgrade, and remove it once every conductor and every API is new. With Kolla the file is
   `/etc/kolla/config/sandredu/policy.yaml`, copied into the containers at each deploy: keep it, with no rules left,
   and reconfigure (deleting it leaves the copies). Write "no rules" as YAML that is not JSON (`{}` under a comment
   line): a bare `{}` is also JSON, and `sandredu-status upgrade check` then fails its "Policy File JSON to YAML
   Migration" check (measured on a live cloud, 2026-11-18). Sandboxes whose owner process started
   before the upgrade (all that ran then, and warm VMs filled before it) cannot be suspended: they answer 409 and
   say so; new ones can.
5. Then give each agent its own key and remove the secret from it (`sandredu-manage data-path host-key <host>`;
   Kolla writes it on every deploy), and restart the agent. `sandredu-status` warns until this is done.
6. Owner processes run the code of the vmm that started them: warm VMs filled after the upgrade get the new code,
   running sandboxes keep the old. Where the code changes in place under a running vmm (a manual install's
   virtualenv), the owner processes it keeps in standby (`[agent] vmm_standby`, two by default) have the old code imported and
   still serve the next two starts. To move a host completely, drain it (section 3) and restart sandredu-vmm, which
   ends its sandboxes (measured: RUNLOG 02:50 to 02:59; question Q11). RPC targets are all version 1.0 without version
   caps (code: `sandredu/common/rpc.py`), so keep the time with mixed versions short (inferred).
7. Hosts in different `[placement] capacity_mode`s (issue #21) work once every agent and the conductor run 0.1.0:
   an older agent reports no mode and counts as the conductor's, and an older conductor asks Placement in its
   own mode only (code: `pclient.host_mode`, `Scheduler.candidates`). Change a host's mode only drained, and
   remove it with `sandredu-manage host delete` first: its provider is not moved to a new parent.

**Manual install**: install the new version into `/opt/sandredu` on each host in that order, run
`su -s /bin/sh -c "/opt/sandredu/bin/sandredu-manage db sync" sandredu` once, and restart `sandredu-agent`, then
`sandredu-conductor` and `sandredu-api`. Sandboxes keep running through agent restarts.

**Kolla.**

- `kolla-ansible upgrade -i <inventory> --playbook <share>/ansible/sandredu.yml` writes the configuration, recreates
  containers whose image changed and runs `sandredu-manage db sync` in a bootstrap container (code:
  `kolla/ansible/roles/sandredu/tasks/upgrade.yml`, `kolla/docker/sandredu/sandredu-api/extend_start.sh`; measured:
  the deploy of 2026-11-07 09:36 applied `0004_host_warm_backoff`, RUNLOG 09:35). Upgrading the sandbox hosts first
  with `--limit <hosts>` follows the order above; one run over all hosts restarts API and agents within seconds of
  each other, and data path calls can fail between an agent's restart and the API's (inferred).
- sandredu_vmm runs the agent image, so a new image recreates it, which ends every sandbox on the host unless they were
  saved: save each sandbox host's sandboxes before its upgrade, and they are restored after (section 3, "Maintenance
  without ending sandboxes"; [kolla.md](../kolla.md)). The first upgrade to this release cannot save sandboxes whose
  owner process started before it: drain those hosts as before.
- A reconfigure restarts API, conductor and agent, never sandredu_vmm (code:
  `kolla/ansible/roles/sandredu/tasks/config.yml`, the `when` on "Copying over sandredu.conf").
- New quota resources need their registered limits before the code that counts them: the role creates missing ones on
  every deploy (`tasks/register_limits.yml`); by hand, `openstack registered limit create` first (section 5).
- Dev mode (`kolla_dev_mode` or `sandredu_dev_mode`) installs the source at container start, so a container keeps its
  code until it restarts (measured: RUNLOG 02:50 to 02:59).
- The role writes its own uWSGI file on every release (`templates/sandredu-api-uwsgi.ini.j2`), so
  `sandredu_api_threads` and `sandredu_api_request_timeout` work on 2025.1 too, whose `service-uwsgi-config` has
  neither ([kolla.md](../kolla.md)). OpenStack 2025.1 with Kolla-Ansible 20.6.0 was deployed and measured in the test
  VM (measured: RUNLOG 2026-11-07 10:00 to 10:27 and later; report.md section 3). A new engine in the image rebuilds
  the snapshots (section 4).

## 11. Backup and recovery

Old rows: the conductor removes rows of sandboxes deleted more than `[conductor] purge_deleted_after_days` (30) ago,
and deleted templates that no remaining row refers to, about once an hour (code: `ConductorManager.purge_deleted`;
unit-tested). With the option at 0, `sandredu-manage db purge --before-days 30` does the same by hand, as
`nova-manage db purge` does. Sandboxes are short-lived, so
these rows pile up fast (the 2025.1 soak, two creates in flight, deleted 2000 sandboxes in its first 1258 s, about
5700 an hour): the purge goes in transactions of 1000 rows found through the index `sandboxes_deleted_idx` (code:
`purge`, `sandredu/db/api.py`; unit-tested). An archived event log can be
checked with `sandredu-manage events verify <state_path>/sandboxes/archive/<day>/<id>.events.jsonl` (exit 1 when
its order or hash chain is broken).

| Back up | Where | Why |
|---|---|---|
| the `sandredu` database | MariaDB | templates, hosts' `disabled` flags, which sandbox runs where and for whom |
| configuration | `/etc/sandredu/`, or `/etc/kolla/globals.d/` and `/etc/kolla/config/sandredu*` | settings and policy |
| secrets | `sandredu.conf`, or Kolla's `passwords.yml` keys `sandredu_database_password`, `sandredu_keystone_password`, `sandredu_data_path_secret` | database, Keystone and data path access (code: `kolla/ansible/passwords-snippet.yml`) |
| service, endpoints, user, registered and project limits | Keystone | quotas and the catalog |
| template images | Glance | hosts download them again when they need them |

Rebuilt by sandredu itself: warm VMs (the planner), snapshots and local image copies (the agent, on first use), the
Placement child providers (agent start), pool ports, and cleanup of leftover ports, namespaces and jails (agent start)
(code: sections 3, 4, 6 and 7).

Lost for good: the memory and disk state of running sandboxes when their host reboots or its vmm restarts,
archived event logs past `events_retention_hours`, and for `[agent] long_retention_projects` a log's content past
`long_retention_full_days` (its summary stays) and its summary past `long_retention_days`; the long retention's logs
are on the host's `<state_path>/sandboxes/archive-long/` only (back it up before reinstalling a host). The event logs of sandboxes that ended that way are archived when
they are deleted (section 8).

**After a host reboot** (measured on the test VM: all containers healthy and the warm VMs back, RUNLOG 04:47 to 05:04;
code for the steps):

1. Owner processes, VMs, namespaces and cgroups are gone; images and snapshots on local disk stay.
2. At start the agent removes stale sandbox directories, namespaces, OVS ports, Neutron ports (its `device_owner`,
   bound to the host) and jails (code: `sandredu/agent/manager.py:742-778`, `sandredu/agent/network.py:805-841`); its
   first run in the test cloud removed 9 namespaces, 8 OVS ports and 10 Neutron ports (measured: RUNLOG 00:51 to 01:04).
3. When two reports from the agent in a row (taken by the same conductor) do not list them, the conductor marks the
   host's running sandboxes `error` with fault `owner process gone on the host`, drops their allocations and deletes
   the warm ones; the planner refills the warm sets (code: `ConductorManager.report_host`; one report is not enough
   since the sixth review of 2026-11-07, as a start may begin after the report was built). Users delete the `error` sandboxes, or the
   reconciler deletes them when they expire. `GET /v1/sandboxes/{id}` and `openstack sandbox show` show `fault` (code:
   `sandbox_view`, `sandredu/api/app.py`; `SANDBOX_COLUMNS`, `sandredu/osc/v1/sandboxes.py:13-14`; changed in
   571a7f5).

**After restoring an older database copy** (inferred from code and its unit test, not run on a cloud): sandboxes
created after the backup run on their hosts, unknown to the database, until each agent's next report; the conductor
then destroys every sandbox a host runs that the database has deleted or never had (code:
`ConductorManager.report_host`; changed in 0b6fd84). Their Placement allocations go too: the reconciler removes an
allocation on sandredu's provider whose consumer has had no sandbox row for 5 minutes (a create allocates only a
moment before it writes its row) (code: `ConductorManager._heal_allocations`, `ROWLESS_GRACE_S`; unit test
`test_an_allocation_without_a_row_goes_after_the_grace`). Sandboxes deleted after the backup come back as rows
whose host no longer runs them, and the second report that does not list them marks them `error`.

## 12. Security checklist

- [ ] **Data path keys**: the secret (`openssl rand -hex 32`) only on API and conductor hosts; each agent gets its own
  `[data_path] host_key` (`sandredu-manage data-path host-key <host>`; Kolla does this). An agent holding the secret
  works, but a compromised host could then sign requests every agent accepts; `sandredu-status upgrade check` warns
  (code: `sandredu/agent/datapath.py:agent_keys`; measured: RUNLOG 09:27 to 09:30). Rotate with `previous_secrets` and
  `previous_host_keys` as in section 2. Keep clocks in sync: more than `max_skew_s` of skew refuses every call and every
  host report.
- [ ] **Data path TLS**: without it HMAC authenticates but does not encrypt, so exec input and output and file contents
  cross the internal network in clear (users' Keystone tokens do not: they stay at the API). Set `[data_path]
  cert_file` and `key_file` on the agents and `ca_file` on the API (Kolla: `kolla_enable_tls_backend`); built and
  unit-tested, not deployed on the test cloud (report.md section 3). Bind the listener to the internal network.
- [ ] **Firecracker jailer on**: `[firecracker] use_jailer = true`. `sandredu.conf` defaults to off; the Kolla role
  turns it on (`sandredu_use_jailer`). Without it the VMM runs as root, with no chroot and no cgroup limits (code:
  `sandredu/engines/firecracker.py`). With it: uid 42500, NoNewPrivs, seccomp, a cgroup per VM (measured: RUNLOG 01:44).
- [ ] **Cloud Hypervisor confined**: `landlock`, `cgroup_limits` and `unprivileged` all `true`. All three default to off
  in `sandredu.conf`; the Kolla role turns them on (`sandredu_ch_*`). Confined: uid 42500, no capabilities, Landlock
  refusals (measured: RUNLOG 03:16 to 03:26), at 33.3 ms median create plus first command (report.md section 2).
- [ ] **Template builds** boot the member's image confined like any clone (jailer, or Landlock and the VM uid; issue
  #4), and the host handles every file a VMM could write without following links (security review finding 9, code:
  `sandredu/engines/base.py`). Still, consider who may create templates (`sandredu:template:create`, section 2). Never
  run `[api] auth_strategy = noauth` outside tests: it takes project, user and roles from request headers.
- [ ] **Sandbox to sandbox traffic**: set `[neutron] security_groups` to an egress-only group (Kolla creates
  `sandredu-sandboxes`); without it sandboxes on the shared sandbox network get the service project's `default` group,
  which accepts traffic from its other members (measured: reachable before, isolated after, RUNLOG 06:30 to 06:40;
  `tools/check_sandbox_isolation.py` repeats the check).
- [ ] **Egress**: only TCP through the owner process's proxy and DNS to the subnet's resolver leave a sandbox
  (`[agent] egress_non_tcp = dns`, the default; `all` also routes UDP and ICMP, unlogged and past the rules). The
  proxy checks the name a connection claims (SNI, Host) with that resolver, so rules on `host` cannot be passed with a
  forged name; rules can also match `dst_ip` (measured: RUNLOG 09:02 to 09:05). Egress is otherwise open (Q5); a
  sandbox's `metadata.rules` can deny ([API reference](../reference/api.md) section 5).
- [ ] **Limits on untrusted input**: request bodies (`[oslo_middleware] max_request_body_size`, 16 MiB), execs
  (`[api] max_execs_per_project`, `[agent] max_execs_per_sandbox`, `[api] max_exec_timeout_ms`), guest events
  (`[agent] events_guest_max_mb`, `events_guest_rate`), egress connections (256 open, 50 new a second per sandbox),
  and disk (`sandbox_disk_gb` quota, larger disks booked in Placement first). Keep the defaults unless measured.
- [ ] **Quotas on**: `[quota] driver = unified_limits` with registered limits for `sandboxes`, `sandbox_vcpus`,
  `sandbox_memory_mb` and `sandbox_disk_gb` (section 5). The code default is `noop`; Kolla sets unified limits.
- [ ] **File modes**: `sandredu.conf` 0640 root:sandredu on a manual install (as `scripts/vm/manual-install-test.sh`
  does), 0600 in Kolla's containers (code: `kolla/ansible/roles/sandredu/templates/sandredu-api.json.j2`). The vmm
  and owner-process sockets are 0600 (code: `sandredu/vmm/server.py`, `sandredu/shim/server.py`).
- [ ] **Service user**: it has `admin` in the service project for Placement and port binding, and its password is on
  every sandbox host (code: `kolla/ansible/roles/sandredu/defaults/main.yml`; [manual](../install/manual.md)).
- [ ] **Guest records** in the event log (`trust: guest`) are advisory: a guest with root can forge them (code:
  `sandredu/shim/eventlog.py`). Host records (API, network, rules, VM lifecycle) are not; export and verify logs you
  need to keep (`openstack sandbox event export`, section 8).

## 13. Production checklist

What to set and watch beyond the security checklist, each with the section that explains it.

- [ ] **Warm sets sized for the demand**: `[seam] warm_per_template` (2) or a template's `--warm` (admins may set
  more than the default), or `[seam] warm_max_per_template` to let the default seam size them from demand. At 2, two clients creating sandboxes one after another took the cold path for 1718 of 3888
  creates in the 2025.1 soak, 780.5 ms median against tens of ms warm (RUNLOG 2026-11-07 13:26). Each warm VM holds
  Placement room and host memory (section 6; proposal P21 would grow the sets with demand).
- [ ] **Port pool**: `[agent] port_pool_size` (2) ports ready per host for cold creates; returned ports may take it to
  twice that (section 7). Raise it where cold creates come in bursts.
- [ ] **Host capacity**: `[agent] disk_gb` (100) and `max_sandboxes` (200) are what Placement offers per host; set
  them to the host's real local disk and the sandbox count you want (section 6).
- [ ] **One value of `[conductor] host_down_after_s`** (60) for the API and the conductor: both read it (section 3).
- [ ] **Clocks in sync** on every node (NTP): a skew over `[data_path] max_skew_s` (60) refuses data path calls, over
  twice that drops host reports, and such a host gets no new sandboxes (sections 2 and 3).
- [ ] **Monitoring**: scrape `GET /v1/metrics` (admin) and alert on `sandredu_host_up == 0`, on
  `sandredu_warm_build_failures > 0`, and on warm counts at 0 for templates in use (example rules:
  [prometheus-alerts.yml](prometheus-alerts.yml)); alert on 503 and 504 rates at the load balancer (section 8). `kill -USR2 <pid>` dumps a stuck service's threads, `kill -USR1 <pid>` reports what
  grew in a process's memory since the last report (section 8).
- [ ] **Nova's libvirt on shared hosts**: where Nova runs beside sandredu with Kolla's Ubuntu Noble `nova_libvirt`
  (libvirt 10.0.0), libvirtd starts a thread that runs `mdevctl` for every sandbox, because each sandbox's network
  device leaves the root namespace. In the test VM they piled up to the container's 2048-process limit within an
  hour at 1.5 sandboxes a second, and then libvirtd could not fork and nova-compute failed (measured: RUNLOG
  2026-11-07 21:29; issue #19). On hosts without vGPUs or other mediated devices, take `mdevctl` out of the
  `nova_libvirt` image (measured: no pile-up, RUNLOG 21:47), or use one with a newer libvirt; and turn on
  `[agent] park_pool_ports`, so that sandboxes whose port comes from the pool raise no such device event at all
  (section 2). Watch libvirtd's thread count. Kolla installs `mdevctl` by name in the `nova-libvirt` image and lets
  a template override remove it (code: kolla@f1061fd `kolla/docker/nova/nova-libvirt/Dockerfile.j2:52, 87`); not built
  in this run:

  ```
  # template-overrides.j2, then: kolla-build --template-override template-overrides.j2 nova-libvirt
  {% extends parent_template %}
  {% set nova_libvirt_packages_remove = ['mdevctl'] %}
  ```

  Check the image afterwards (`podman run --rm --entrypoint which <image> mdevctl` finds nothing): another package
  could still pull it in.
- [ ] **Logs**: in normal operation the agent and conductor write few warnings; a burst of `owner process ... exited`,
  `not reported for`, `dropped`, `did not release its conntrack zone` or (with `[agent] rename_pool_ports = true`)
  `renaming pool port ... failed` lines means something is wrong (section 9; `tools/log_warnings.py` counts them by
  kind).
- [ ] **Database growth**: rows of deleted sandboxes go after `[conductor] purge_deleted_after_days` (30); archived
  event logs (about 8 KB per sandbox) after `[agent] events_retention_hours` (168) on each host's `state_path`
  (sections 2, 4 and 11). Sandboxes of `[agent] long_retention_projects` keep their rows (cleared) and logs for
  `long_retention_days` (730): their full logs for 30 days, then summaries of at most about 3.5 MB each (section 8).
- [ ] **API capacity**: uWSGI processes and threads (`sandredu_api_workers`, `sandredu_api_threads`, 8) bound
  concurrent requests, and a synchronous exec holds a thread for its whole run; `[api] max_execs_per_project` keeps
  one project from taking them all. That cap counts per API process (`sandredu/api/app.py:568-575`): with several
  controllers behind HAProxy a project gets up to controllers x processes x the cap at once, and whether one more
  exec gets 429 depends on the process HAProxy picks, so set it for one process's share. Likewise a deleted
  template leaves only the deleting process's cache at once; the others may create from it for up to
  `[api] template_cache_s` (10 s) more (`sandredu/api/app.py:384-416`; review for issue #14, 2026-11-12). Keep
  `sandredu_api_request_timeout` (3660 s) above `[api] max_exec_timeout_ms`, and the same timeouts on any load
  balancer in front (sections 2 and 9).
- [ ] **RabbitMQ**: copy `[oslo_messaging_rabbit]` from `nova.conf` (quorum queues and the rest must match the
  cloud's); with OpenStack 2024.1 to 2026.1 check that the services log `using a blocking wait instead` once at start
  (section 9).
- [ ] **Upgrades and vmm restarts**: drain a host before anything restarts its vmm, which ends its sandboxes; run
  `sandredu-status upgrade check` before and after (section 10). Back up the database (section 11).

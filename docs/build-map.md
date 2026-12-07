# sandredu build map

What it takes to build sandredu as a proper OpenStack service on the latest OpenStack (2026.2, master kept working,
production on 2025.1), deployed with Kolla-Ansible. Every upstream reference is `repo@ref:path:line` at the commits
in `docs/upstream-refs.md`. Labels: **code**, **measured** (with where), **inferred**. Area notes:
`placement.md`, `network.md`, `keystone.md`, `glance.md`, `engines.md`, `kolla.md`, `decision-seam.md`;
measurements in `docs/measurements/`.

## 1. The shape of the service

```
                 Keystone (token, catalog: service type "sandbox")
                         |
   client --HTTP--> sandredu-api (uWSGI, WebOb+Routes)  ---- MariaDB (sandboxes, templates, hosts)
                         |  hot path: DB compare-and-set claim of a warm VM, then one signed HTTP call
                         |  straight to the agent (P14; RPC through RabbitMQ is the fallback)
                         v
     RabbitMQ  <--> sandredu-conductor (warm planning via the seam, cold creates, deletes, reconciliation)
                         |                    \
                         v                     Placement (allocation candidates, allocations, child providers)
   sandredu-agent (one per compute host, privileged container)
        |  Glance (template images)   Neutron/OVN (ports, binding:host_id)   OVS (iface-id)   Placement (child RP)
        v
   sandredu-shim (one owner process per sandbox): event log + rules + guest connection
        |
   Firecracker microVM (snapshot restored, paused until claimed) -- vsock -- sandredu-guest (Rust, PID 1)
        |
   netns sbx-*: tap0 <-> nft NAT + MSS clamp <-> OVS internal port bound to a Neutron port (OVN)
```

The backbone (P1, P2): only the agent's own work is on the critical path. Boot, placement, network and sizing
happen before the claim; a create is a DB claim plus `resume`; every crossing lands in one ordered, hash-chained log
in the sandbox's owner process, where the rules run.

The data path (P14): with `[api] data_path = direct`, claim, exec, files, actions and events go from the API to the
agent on the sandbox's host over HMAC-signed HTTP, and over RPC when the agent advertises no data path or cannot be
connected to (code: `sandredu/agent/rpcapi.py:42-63`). The Kolla role sets `direct`
(`kolla/ansible/roles/sandredu/defaults/main.yml:223`); the code default is `rpc` (`sandredu/conf/__init__.py:51-55`).
Control calls (warm fill, build, destroy, reports) stay on RPC. Measured in the VM: create to first command 46.9 ms
(Firecracker) and 38.0 ms (Cloud Hypervisor) medians, from 64.7 and 59.6 ms over RPC (RUNLOG 03:09 to 03:13).

## 2. Modules in this repo (status: tested / built / stub)

| Module | Role | Status |
|---|---|---|
| `guest/` (Rust) | `sandredu-guest`: PID 1 init (mounts, overlay root on a scratch disk, loopback, reaper) and vsock server (exec, files, claim with clock + entropy reseed, shutdown) | tested on real Firecracker (host and VM) |
| `sandredu/engines/base.py` | engine interface, capabilities, snapshot/handle types | tested |
| `sandredu/engines/firecracker.py` | Firecracker engine: template snapshot, clone restore (private memory mapping, vsock/network overrides, clock fallback), pause/resume, a snapshot of a running VM for fork (the API refuses fork with 501 for now), destroy | tested (host + VM); jailer path measured in the VM: uid 42500, chroot and per-VM cgroup limits (RUNLOG 01:44), warm path 49.8 ms median over 30 runs (RUNLOG 01:45) |
| `firecracker/` | patch 0001 to Firecracker v1.17.0 (95f868c), `src/vmm/src/builder.rs`: the virtio-mem region at 512 GiB where the host reaches it, else (PCI off) in the empty 64-bit MMIO window at 256 GiB, for a host CPU with 39 physical address bits; `build-release.sh`; the agent image replaces the release `firecracker` with the pinned binary | tested: a 39-bit and a 48-bit VM, release binary and the release 1.17.0 side by side; 56 of Firecracker's unit tests; one review (RUNLOG 21 Nov, `firecracker/README.md`) |
| `sandredu/engines/cloud_hypervisor.py` | Cloud Hypervisor v54 engine: REST over a Unix socket, snapshot/restore with copy-on-write memory, same guest agent and owner process (`engines.md`) | tested (host and VM) |
| `sandredu/engines/kernelless.py` | interface stub, mapping checked in `engines.md` | stub |
| `sandredu/common/datapath.py`, `sandredu/agent/datapath.py`, `sandredu/agent/datapath_client.py` | direct data path API to agent (P14): HMAC-signed HTTP, keep-alive, optional TLS, RPC fallback | tested (unit, whole stack over HTTP) and measured in the VM |
| `sandredu/agent/templates.py` | local template files per Glance image, snapshots per template/size/fingerprint, GC of deleted templates and stale snapshots | tested; GC measured in the VM |
| `PATCH /v1/hosts/<name>` | host drain (`disabled`), honoured by scheduler, warm planner and conductor | tested (unit) |
| `sandredu/guest_client.py` | host side of the guest protocol over hybrid vsock (Firecracker and Cloud Hypervisor) | tested |
| `sandredu/shim/` | owner process: `core.py` (state machine, event log, rules), `eventlog.py` (ordered, hash chain), `rules.py`, `server.py`/`client.py` (control socket) | tested |
| `sandredu/agent/` | `manager.py` (RPC endpoints, startup GC, reports), `templates.py` (Glance cache, snapshot builds), `shims.py` (owner process supervision), `network.py` (Neutron port, netns, OVS, nft) | tested in VM |
| `sandredu/conductor/manager.py` | cold create, delete, warm planning through the seam, reconciliation (expired, stuck, vanished) | tested |
| `sandredu/scheduler/scheduler.py` | Placement candidates + seam ranking | tested (fake Placement) and in VM |
| `sandredu/seam/` | THE decision seam (`DecisionSeam`: size, place, warm_targets, observe) and the open default | tested |
| `sandredu/placement/client.py` | Placement client (1.38/1.39), child provider reporting | tested (fake) and in VM |
| `sandredu/api/app.py`, `sandredu/wsgi/api.py` | REST API v1 (sandboxes, exec, files, actions, events, templates, hosts) | tested (in-process) and in VM |
| `sandredu/common/` | context, exceptions, RPC (threading executor), policies (secure RBAC), quota (oslo.limit), framing, long Unix socket paths | tested |
| `sandredu/db/` | models, compare-and-set API, Alembic baseline | tested (SQLite) and in VM (MariaDB) |
| `sandredu/cmd/` | `sandredu-api`, `-conductor`, `-agent`, `-shim`, `-manage` | in VM |
| `kolla/docker/sandredu/` | Kolla image templates | built in VM with kolla-build |
| `kolla/ansible/` | Kolla-Ansible role, play, group vars, inventory and password snippets, installer | deployed in VM |
| `scripts/`, `tools/` | VM lifecycle, template build, measurements, client | used |
| `tests/` | unit tests (the whole stack in one process with fakes, the data path over real HTTP and TLS, the remote seam against a fake model service) + 5 functional tests on real Firecracker and Cloud Hypervisor (they skip without `/dev/kvm` and the host artifacts) | 100 passed with the 2026.2 and 2025.1 library sets (RUNLOG 06:00 to 06:10) |

## 3. Every upstream touch point

### 3.1 Placement (docs/placement.md)

| What | How | Upstream change? | Refs |
|---|---|---|---|
| Find Nova's compute node provider | `GET /resource_providers?name=<host>` (Cyborg does the same) | no | `cyborg@stable/2026.2:cyborg/conductor/manager.py:458` |
| Own child provider per host with `CUSTOM_SANDREDU_DISK_GB`, `CUSTOM_SANDREDU_SLOT`, engine and CPU-fingerprint traits | `POST /resource_providers` with `parent_provider_uuid`, inventories, traits | no | Cyborg pattern `:470-495`; nested providers survive Nova (`nova@stable/2026.2:nova/scheduler/client/report.py:1526-1530`) |
| Allocate a sandbox | one consumer, two providers (VCPU/MEMORY_MB on Nova's RP, custom classes on the child), `consumer_type: SANDBOX` | no (1.38 exists since Xena) | `placement@stable/2026.2:placement/rest_api_version_history.rst:682-700` |
| Nova keeps foreign allocations | yes, logs INFO per periodic | optional nova patch (skip non-INSTANCE/MIGRATION consumers) | `nova@stable/2026.2:nova/compute/resource_tracker.py:1715,1768` |
| `nova-manage placement audit --delete` deletes sandbox allocations | yes (orphan detection by resource class) | **nova patch proposed**: resolve the FIXME with consumer types | `nova@stable/2026.2:nova/cmd/manage.py:2644,2661` |
| Provider allocation listing lacks `consumer_type` | blocks the cheap nova fix | **placement patch proposed**: microversion 1.40 adds it | `placement@stable/2026.2:placement/handlers/allocation.py:120-150` |
| Nova unified limits count Placement usage of the project | sandboxes count against Nova quota when allocated under the tenant | none (policy choice, Q4) | `nova@stable/2026.2:nova/scheduler/client/report.py:2606-2613` |
| Measured in the VM | child provider `sandredu-aio:sandredu` under Nova's RP with the expected inventory and traits; Nova's RP untouched and stamped `OWNER_NOVA` | | RUNLOG 00:48-00:50 |

### 3.2 Nova

Nothing in Nova is required. Interactions: I1 to I6 in `placement.md`. On hyperconverged hosts nova-compute and
sandredu-agent share CPU and RAM through Placement; Nova's own `ComputeNode` usage fields do not include sandboxes
(inferred impact: NUMA-pinned flavors on shared hosts).

### 3.3 Neutron and OVN (docs/network.md)

| What | How | Upstream change? | Refs |
|---|---|---|---|
| Port per sandbox | `POST /v2.0/ports` with `binding:host_id`, `device_owner: sandredu:sandbox`, `device_id` | no | bind: `neutron@stable/2026.2:neutron/plugins/ml2/drivers/ovn/mech_driver/mech_driver.py:1226,1303,1392,1403`; 2025.1 `:1139,1144,1212,1222` |
| Local plug | OVS internal port with `iface-id`, `attached-mac`, `vm-uuid`, moved into the sandbox netns | no (os-vif contract) | `os-vif@stable/2026.2:vif_plug_ovs/ovsdb/ovsdb_lib.py:166,209-212` |
| Pinning to the host | `requested-chassis` set from the binding host | no | `.../ovsdb/ovn_client.py:575` |
| No Nova traffic | vif-plugged events only for `compute:*` owners | no | `neutron@stable/2026.2:neutron/notifiers/nova.py:44,106` |
| MTU | MSS clamp in the netns (guest stays at 1500) | no | measured: HTTPS hung without, 200 with (RUNLOG 01:04 area) |
| Measured in the VM | ovn-controller set `ovn-installed=true` on every sandbox port; port create 342 ms, plug 91 ms, installed 5.5 ms after plug (medians of 20) | | `docs/measurements/vm_create_to_first_command_cold_21.json` |

### 3.4 Keystone (docs/keystone.md)

Service type `sandbox` (proposed for service-types-authority), service user `sandredu` with `admin` in `service`
(Kolla `service-ks-register`), keystonemiddleware in front of the API, oslo.policy defaults on the secure-RBAC
personas (roles exist in both releases, `keystone@stable/2026.2:keystone/cmd/bootstrap.py:39-51`), quotas through
oslo.limit (registered limits required first; Kolla has no task for them anywhere: to be added in the role).

### 3.5 Glance (docs/glance.md)

Rootfs `raw/bare`, kernel `aki/aki` (both in Glance's default formats, `glance@stable/2026.2:glance/common/config.py:94,100-102`),
downloaded once per host per template into local disk; snapshots never leave local disk. No Glance change.

### 3.6 Kolla and Kolla-Ansible (docs/kolla.md)

Images `sandredu-{base,api,conductor,agent}` built out of tree with `kolla-build --docker-dir`; role modelled on
cyborg (api under uWSGI via `service-uwsgi-config`, conductor, privileged agent in the compute group); run with
`kolla-ansible deploy --playbook`. Measured end to end in the VM (RUNLOG 00:47-00:50). Upstream patch set listed in
`kolla.md` (role, site.yml play, group_vars, inventories, passwords, users.py uid 42496, sources entry).

### 3.7 oslo and friends

oslo.config, oslo.log, oslo.messaging (threading executor; eventlet is imported by oslo.messaging through
oslo.service but never monkey-patched), oslo.db (enginefacade), oslo.policy, oslo.limit, oslo.context,
oslo.middleware, keystonemiddleware, keystoneauth1, stevedore, WebOb, Routes, SQLAlchemy 2, Alembic, all within the
2026.2 upper-constraints (`requirements@stable/2026.2:upper-constraints.txt`).

## 4. Proposed upstream changes (none needed to run; each removes a known rough edge)

Drafts with tests are in `docs/upstream-patches/` (README there has the test results).

1. **nova**: `nova-manage placement audit` skips consumers whose type is not INSTANCE or MIGRATION (resolves the FIXME
   at `nova@stable/2026.2:nova/cmd/manage.py:2661`); optionally the resource tracker skips them too (`:1715`).
   Draft: `nova-0001-audit-skip-foreign-consumer-types.diff`, its new test fails without it and passes with it.
2. **placement**: microversion 1.40, `consumer_type` in `GET /resource_providers/{uuid}/allocations`. Draft:
   `placement-0001-rp-allocations-consumer-type.diff`, full placement suite green (1734 passed).
3. **service-types-authority**: register `sandbox` (project sandredu).
4. **os-traits** (optional): `OWNER_SANDREDU` next to `OWNER_NOVA`/`OWNER_CYBORG` (`os-traits@master:os_traits/owner/__init__.py`).
5. **kolla**: `sandredu` images, `sources.yaml` entry, `users.py` uid/gid 42496.
6. **kolla-ansible**: `sandredu` role, site.yml play, group_vars file, inventory groups, passwords, docs, a
   registered-limits task.
7. **kolla** (found in this run, not sandredu-specific): kolla 23.0.0 on PyPI builds Ubuntu images against the
   Ubuntu Cloud Archive suite `noble-updates/hibiscus`, which returned 404 on 2026-11-07; `stable/2026.2` at
   f1061fdf hardcodes `gazpacho`. Worth a stable release (RUNLOG 00:43-00:47).

## 5. Differences 2025.1 vs 2026.2 vs master

| Area | 2025.1 (production) | 2026.2 / master | Effect |
|---|---|---|---|
| Placement API | max 1.39 | max 1.39 | none (code: `placement@*/placement/microversion.py:92,102`) |
| Nova foreign allocations / audit | same behaviour | same | same mitigations |
| Nova `OWNER_NOVA` trait | absent | stamped on Nova's providers | none (sandredu does not need it) |
| Neutron OVN binding path | same functions (other lines) | same | none |
| Keystone roles / oslo.limit | same | same | none |
| Kolla images tree / sources | `docker/`, `sources.py` | `kolla/docker/`, `sources.yaml` | template and source paths |
| Kolla-Ansible group_vars | one `all.yml` | `all/*.yml` | installer handles both |
| API service model | services run their own server (cyborg-api) | uWSGI via `service-uwsgi-config` | sandredu ships a WSGI module; the role uses uWSGI on both |
| quay.io test images | no precheck | `--use-test-images` precheck | local deploy flag only |
| Zun role, Redis role | present | removed | none for sandredu; Redis to Valkey on the upgrade path |
| OVN metadata agent image | `neutron-ovn-metadata-agent` | `neutron-metadata-agent` | none |
| Kolla image macros | no `kolla_enable_base_repos`, `kolla_cleanup_repos` | present | sandredu's templates call them only when defined (measured: the 2025.1 build failed before, 2026-11-07) |
| Published 2025.1 base images | OCI manifest with mixed Docker and OCI layer media types | consistent | podman 4.9 cannot build on them; build on a flattened copy (`scripts/vm/flatten-image.sh`, measured) |
| ansible-collection-kolla branch | `stable/2025.1` gone (unmaintained; tag `2025.1-eom`) | maintained | pin the tag for `install-deps` (measured) |
| CLI credentials in the toolbox | `openstack_auth` dict only | `openstack_auth_cloud`, `openstack_auth_cloud_system` (clouds.yaml) | the role builds explicit arguments on 2025.1 (measured) |
| `kolla_toolbox` module | dict only, values written as `key='value'` text | JSON playbook, lists pass | the role uses `<engine> exec kolla_toolbox` on 2025.1 (measured) |
| oslo.limit endpoint lookup by service type | fails with openstacksdk 4.4.1 (`len()` of a generator, oslo.limit 2.6.1) | works | sandredu sets `[oslo_limit] endpoint_id` from the catalog when it happens (measured) |

## 6. Build order: done and open

Done, from the earlier plan (each with where it was checked):

1. Owner processes in their own long-lived container (`sandredu_vmm`, P9): a running sandbox kept its file across
   an agent restart (measured, RUNLOG 01:22).
2. Egress proxy in the owner process (P2's network crossing): SNI/Host of every guest TCP connection in the event
   log, rules inline (measured, RUNLOG 01:30).
3. Jailer per VM and cgroup v2 limits per sandbox (P5): uid 42500, chroot, cpu.max and memory.max per VM (measured,
   RUNLOG 01:44); warm path with jailed VMs 49.8 ms median over 30 runs (RUNLOG 01:45).
4. Registered limits task in the Kolla role (`kolla/ansible/roles/sandredu/tasks/register_limits.yml`). The role sets
   `[quota] driver = unified_limits` (`kolla/ansible/roles/sandredu/defaults/main.yml:216`); the code default stays
   `noop` (`sandredu/common/quota.py:35`). An over-quota create returned 413 (measured, RUNLOG 02:15 to 02:22).
5. Guest MTU from the network at warm fill: guests report 1442 (measured, RUNLOG 02:50 to 02:59).
6. Cloud Hypervisor confinement (Landlock, cgroup limits, unprivileged uid): measured in the VM (RUNLOG 03:14 to
   03:26, and again after the Landlock fix for the TAP, 05:34 to 05:42).
7. Upstream proposals: drafts with tests for items 1 and 2 of section 4 and for a Kolla-Ansible podman fix
   (`docs/upstream-patches/`). None was sent (D7: no upstream issues or PRs).
8. Burst numbers: 10 creates at once, 276 ms median (measured, RUNLOG 03:50); CPU and GIL bound in the 4-vCPU
   nested VM (inferred there).

Built besides, not in that plan: the direct data path (P14), a pool of ready Neutron ports (P15), idle pause (P5),
the `remote` seam plugin (P6), host drain, garbage collection of templates, snapshots and jails, and the manual
install path (D8). RUNLOG has each with its time.

Still open:

1. Template build from OCI images inside the service (the serverless path needs it too) and Glance image signature
   verification (`docs/glance.md`).
2. A Rust owner process for the kernelless engine, which is a stub (`docs/engines.md`).
3. Warm sets sized per demand by default. Built opt-in on 2026-11-08 (`[seam] warm_max_per_template`, proposal P21:
   Erlang's loss formula over the creates counted in the database, `sandredu/seam/default.py:60-103`); off by
   default, which keeps a fixed count per template (`sandredu/seam/default.py:32-58`); the default is the operator's call.
   The `remote` plugin can also ask a model service (`sandredu/seam/remote.py:1-19`).
4. Fork end to end: the API refuses it with 501 until then (`docs/report.md` section 3).
5. A fair concurrency number on bare metal, more than one host, and a deploy on 2025.1 (`docs/report.md` section 3).
6. Upstream proposals 3 to 7 of section 4: no drafts yet (the image and role content for 5 and 6 is in `kolla/`);
   sending any is the maintainers' call (D7).

## 7. redu's side

The seam plugin (one model): [decision-seam.md](decision-seam.md). redu's own side (MCP tools, per-second sandbox
billing fed by sandredu notifications, Temporal for long template builds and sandbox-backed jobs) is in redu's
own repository.

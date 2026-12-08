# sandredu

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![OpenStack 2025.1, 2026.2](https://img.shields.io/badge/OpenStack-2025.1%20%7C%202026.2-red.svg)](docs/install/README.md)
[![Engines: Firecracker, Cloud Hypervisor, QEMU](https://img.shields.io/badge/engines-Firecracker%20%7C%20Cloud%20Hypervisor%20%7C%20QEMU-orange.svg)](docs/engines.md)

<a href="https://www.producthunt.com/posts/redu-cloud-sandboxes?utm_source=badge-featured&utm_medium=badge"><img src="https://api.producthunt.com/widgets/embed-image/v1/featured.svg?post_id=1348010&theme=light" alt="redu.cloud Sandboxes - Featured on Product Hunt" width="250" height="54"></a>

**Sandboxes for AI agents as an OpenStack service.** sandredu creates microVM sandboxes in tens of milliseconds by
handing out a VM that was restored from a snapshot ahead of time, and runs them on the same hosts, networks and
identity as the rest of an OpenStack cloud: Keystone for auth and quotas, Placement for capacity (shared with Nova,
without double booking), Neutron/OVN for networking, Glance for templates. It deploys with Kolla-Ansible or by hand.

It runs every sandbox of [redu.cloud](https://redu.cloud/sandboxes). There, on 7 December 2026, a new sandbox ran
its first command 28.2 ms after the create call at the median, and sandredu's own part of a create took 16.95 ms at
the median (100 runs; the conditions are below).

```
$ openstack sandbox create --template ubuntu-node
$ openstack sandbox exec <id> -- node -v
```

## Numbers

### In production at redu.cloud, 7 December 2026

sandredu runs redu.cloud's sandboxes on OpenStack 2026.2 deployed with Kolla-Ansible: its API on three controllers
behind HAProxy, sandboxes on four hosts, Firecracker. Measured by redu's sandbox benchmark right after the build
cd65563 went live: redu's TypeScript SDK 0.2.0 in a sandbox on a private network, 100 runs 5 s apart. Each run creates
a sandbox from `ubuntu-node` with `true` as its first command, runs a command in it on a connection already open,
then pauses it and times its resume.

| 7 Dec 2026, 12:10 to 12:21 UTC | Median | p90 | p99 | Fastest | Slowest |
|---|---|---|---|---|---|
| Create to first command | **28.2 ms** | 37.2 | 51.6 | 23.1 | 58.1 |
| Command on a running sandbox, direct | **3.1 ms** | 4.0 | 7.2 | 2.5 | 10.9 |
| Resume after a pause, direct | **1.75 ms** | 2.6 | 4.7 | 1.3 | 4.8 |

100 of 100 runs ok; percentiles by nearest rank. "Direct": the client sandbox sends the command or the resume
straight to the sandbox's own endpoint on their private network, not through an API. Creates go through redu's API
to sandredu's: sandredu's own time for each create (its request timer, the claim and the first command included) was
16.95 ms at the median, and redu's API took 24.6 ms from receiving a create to answering it, its call to sandredu
included.

The same build with every call through redu's API (12:35 to 12:46 UTC, 100 of 100 ok): create to first command
27.4 ms, command 21.6 ms, resume 17.05 ms (medians). From a computer outside redu, over the internet, every call
through the API (the build before, 874569a, 7 Dec 2026 00:53 to 01:04 UTC, 100 of 100 ok): 47.3, 41.65 and
37.75 ms, about 20 ms more for each call than inside redu.

Raw data: [direct](docs/measurements/prod_cd65563_benchmark_direct.json) (with each create's split,
[prod_cd65563_benchmark_direct_split.json](docs/measurements/prod_cd65563_benchmark_direct_split.json)),
[through the API](docs/measurements/prod_cd65563_benchmark_api.json),
[from outside](docs/measurements/prod_874569a_benchmark_outside.json).

### On a single-node test cloud, November 2026

Before production: a single-node cloud deployed with Kolla-Ansible (nested KVM in a 4-vCPU VM on a desktop), create
request to the first command (`node -v`) succeeding, the ComputeSDK way. OpenStack 2025.1, what redu ran then, was
measured with the fixes of the morning of 2026-11-07. 2026.2 was measured on 306dece late that day, with cold
creates no longer running the warm-up command (`[agent] prefault_cold`, now off by default), and on the final
code (f74ac4c, default settings) on 2026-11-08 after the soaks, while neutron-server still worked off the A-B
runs (its uWSGI at 66.7 % of a CPU in a `top` snapshot as the runs began), so that column is slower across the board:

| Path | 2025.1 median (p95) | 2026.2 median (p95) | 2026.2, final code | Runs |
|---|---|---|---|---|
| Warm create + first command, Firecracker (jailer, egress proxy, guest events, quotas), quiet host | **39.0 ms** (76.9) | 47.5 ms (125.8) | 54.3 ms (133.1) | 100 |
| Warm create + first command, Cloud Hypervisor (Landlock, cgroup limits, unprivileged), quiet host | **38.7 ms** (55.1) | 45.4 ms (85.5) | 49.8 ms (97.4) | 100 |
| The same with the previous create's warm VM still being rebuilt, Firecracker / Cloud Hypervisor | 45.0 / 45.1 ms | **40.8 / 38.4 ms** | 50.5 / 52.1 ms | 100 each |
| Cold create + first command (no warm VM, snapshot built, Neutron port from the pool) | 477.2 ms | 451.5 ms | 514.1 ms | 10 |
| 10 creates at once, warm | 239.2 ms (353.3) | 295.6 ms (455.8) | 301.8 ms (453.2) | 50 (2025.1: 47 ok, one 429 since fixed) |
| Exec on a running sandbox (`true`), Firecracker / Cloud Hypervisor | **5.89 / 5.04 ms** (13.1 / 9.8) | 6.83 / 6.06 ms (15.1 / 14.6) | 8.71 / 7.62 ms (17.1 / 12.7) | 200 each |
| First exec after an idle pause, Firecracker / Cloud Hypervisor | 13.5 / 13.0 ms | 15.5 / 14.9 ms | 20.8 / 16.0 ms | 10 each |
| A larger disk at the claim (4 to 10 GiB, grown online), Firecracker / Cloud Hypervisor | | 106.6 to 160.2 / 104.9 to 169.7 ms | | 2 to 3 each |

"Quiet host" waits before each create until the previous claim's warm VM is rebuilt; claims rebuild it at once, so
the next row shows creates that share the 4 vCPUs with that rebuild. On 2026.2 the quiet-host runs came out slower
than those (not explained; neutron-server used most of a CPU throughout, issue #20). The first cold create of a
template also builds its snapshot (2.8 to 3.0 s). Before the day's fixes the same 2025.1 cloud had every 4th exec at
about 45 ms, cold creates at 1033.5 ms and every RPC call at about 0.5 s (oslo.messaging's reply poll), and cut execs
longer than 60 s: [docs/report.md](docs/report.md), section 2.

Over hours: two clients creating, running `node -v`, writing and reading a file and deleting, one cycle after
another. 8 hours on 2025.1: 42798 cycles without a failure. 8 hours on 2026.2 on the release code (2026-11-08):
28322 cycles without a failure and without a warning in any sandredu log, no trend in any window's medians, deletes
123.9 ms median in the conductor, and Nova's libvirtd steady at 20 threads with `[agent] park_pool_ports` on.
Under that churn most cold creates waited about 3 s for Neutron to make a port. Without the port renames
(`[agent] rename_pool_ports = false`, the default since proposal P24) every one found a pool port and took 490.2 ms
median instead of about 3.5 s, and the two clients ran 3.1 times as many cycles (A-B-A). 4 hours that way on
2026.2: 42211 cycles without a failure or a warning, every cold create from the pool, 498.5 ms median
([report](docs/report.md), section 2).

How these were measured, and why they are not yet a like-for-like comparison with hosted sandbox services, is in
[docs/report.md](docs/report.md). Raw data: [docs/measurements/](docs/measurements/).

## How it works

```mermaid
flowchart LR
  client([client / agent]) -->|Keystone token| api[sandredu-api<br/>uWSGI]
  api -->|claim, exec, files<br/>signed HTTP| agent
  api -->|create, delete<br/>oslo.messaging| conductor[sandredu-conductor]
  conductor -->|warm plans, cold builds| agent[sandredu-agent<br/>per host]
  conductor --> placement[(Placement)]
  agent --> neutron[(Neutron / OVN)]
  agent --> glance[(Glance)]
  agent --> vmm[sandredu-vmm]
  vmm --> shim[owner process<br/>one per sandbox]
  shim -->|REST or QMP over a Unix socket| engine[Firecracker, Cloud<br/>Hypervisor or QEMU]
  shim <-->|vsock| guest[guest agent<br/>Rust, PID 1]
  seam{{decision seam}} -.-> api
  seam -.-> conductor
```

- **Warm path.** The conductor keeps a few VMs per template and host restored from a snapshot (left running for
  templates an admin published, paused otherwise). A create claims one in the database, and the guest agent sets
  clock, entropy and identity: no boot, no image copy, no network setup on the critical path.
- **One owner process per sandbox.** API calls, network flows (through an egress proxy) and in-guest process events
  cross one process that stamps them into one hash-chained event log and applies the sandbox's rules inline
  (allow, deny, log, pause, kill).
- **Engines are plugins.** Firecracker and Cloud Hypervisor are implemented behind one interface, and QEMU with
  software emulation for hosts without KVM (slower: measured in [docs/engines.md](docs/engines.md)); a kernelless
  (Hyperlight-style) engine is specified. Each VMM is confined, template builds included (Firecracker's jailer;
  Landlock, cgroups and an unprivileged uid for Cloud Hypervisor; seccomp, cgroups and an unprivileged uid for QEMU).
- **One decision seam.** Every size, placement and warm-set decision goes through one plugin interface, so a
  provider can plug in its own model ([docs/decision-seam.md](docs/decision-seam.md)).

More: [architecture](docs/architecture.md), [build map](docs/build-map.md), decisions.

## Install

- **Kolla-Ansible**: [docs/install/kolla.md](docs/install/kolla.md) (images built out of tree with `kolla-build`, the role run with `kolla-ansible deploy --playbook`).
- **By hand** on an existing OpenStack, shaped like the OpenStack Installation Guide: [docs/install/manual.md](docs/install/manual.md).
- Configuration reference: [etc/sandredu/sandredu.conf.sample](etc/sandredu/sandredu.conf.sample) (generated by `oslo-config-generator`), policy: [etc/sandredu/policy.yaml.sample](etc/sandredu/policy.yaml.sample).

## Use

The API is a plain REST API under the Keystone service type `sandbox`: [docs/reference/api.md](docs/reference/api.md).
The [user guide](docs/user/guide.md) walks through it for agent developers: commands, files, rules, the event log,
errors and limits.

```
TOKEN=$(openstack token issue -f value -c id)
SANDREDU=$(openstack endpoint list --service sandbox --interface public -f value -c URL)
curl -s -X POST $SANDREDU/v1/sandboxes -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"template": "ubuntu-node"}'
curl -s -X POST $SANDREDU/v1/sandboxes/<id>/exec -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
     -d '{"argv": ["node", "-v"]}'
```

From Python, with openstacksdk:

```python
import openstack
from sandredu.sdk import SandboxService

conn = openstack.connect(cloud="mycloud")
conn.add_service(SandboxService(service_type="sandbox"))
sb = conn.sandbox.create_sandbox(template="ubuntu-node")
print(conn.sandbox.execute(sb, ["node", "-v"])["stdout"])
conn.sandbox.delete_sandbox(sb)
```

## Documentation

| | |
|---|---|
| Overview | [architecture](docs/architecture.md), [run report](docs/report.md), decisions, [changelog](CHANGELOG.md), [glossary](docs/glossary.md) |
| Install | [Kolla-Ansible](docs/install/kolla.md), [manual](docs/install/manual.md) |
| Operate | [operator guide](docs/admin/operator-guide.md), [for Nova operators](docs/admin/for-nova-operators.md), [configuration](etc/sandredu/sandredu.conf.sample), [security](SECURITY.md) |
| Use | [user guide for agent developers](docs/user/guide.md) |
| Reference | [API](docs/reference/api.md), [OpenAPI](docs/reference/openapi.yaml), [policy](etc/sandredu/policy.yaml.sample) |
| Design notes | [Placement](docs/placement.md), [network](docs/network.md), [Keystone](docs/keystone.md), [Glance](docs/glance.md), [engines](docs/engines.md), [Kolla](docs/kolla.md) |
| Extend | [engine plugins](docs/contributor/engine-plugins.md), [decision seam](docs/decision-seam.md), [contributing](CONTRIBUTING.md) |

All docs: [docs/README.md](docs/README.md).

## Status

Version 0.2.0, a release candidate, not released ([release notes](docs/release-notes/0.2.0.md)); 0.1.0 was
released 2026-11-12 ([release notes](docs/release-notes/0.1.0.md)). In production at redu.cloud since the
OpenStack 2026.2 window of 16 November 2026, on OpenStack 2026.2 deployed with Kolla-Ansible, now on four hosts:
redu deploys builds of this repository's release line, tagged `0.2.0-d14-<commit>`, and runs cd65563 since
7 December 2026 (its changes since the candidate: [CHANGELOG](CHANGELOG.md), Unreleased).
There is no GitHub CI: it was removed on 2026-11-19, as GitHub Actions had started no job for this repository since
2026-11-07 (the account's billing). The checks run locally with `scripts/ci-local.sh` and the test suite before each
push. Before production it was deployed with Kolla-Ansible and measured on OpenStack 2025.1 and 2026.2, each on a
single node, and on 2025.1 in three VMs on one PC. A security review on 2026-11-07 found 12 issues; all are fixed and
checked ([report](docs/report.md), section 7). Nineteen code reviews of changes up to 2026-11-12 found more problems;
every one is fixed with a test that fails on the code before, except a few named gaps (report section 7). Soaks of create, command, file and delete cycles at two clients: 8 hours on 2025.1 (42798
cycles) and 8 hours on 2026.2 (28322), then 4 hours each on 2026.2 without port renames (42211) and with
`[DEFAULT] malloc_arena_max = 2` (41135), all without a failure ([report](docs/report.md), section 2). Open work
is in the GitHub issues; what works, what does not, and how each claim was checked:
[docs/report.md](docs/report.md).

## License

[Apache License 2.0](LICENSE).

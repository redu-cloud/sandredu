# Security policy

## Reporting a vulnerability

Report vulnerabilities privately, never in an issue or a pull request. While the repository is private, write to
the maintainers who gave you access. Once it is public, use GitHub's private vulnerability reporting (the
repository's **Security** tab, **Report a vulnerability**); GitHub offers it only for public repositories on the
current plan. Include what you found, how to reproduce it, and the commit you tested. A fix is coordinated with you
before anything is published.

## Supported versions

sandredu is pre-release (0.1). Fixes go to `main` only.

## Security model in short

sandredu runs untrusted code (what AI agents write and run) in microVMs on hosts that also run other workloads. The
boundaries, from the inside out, and where each one is implemented:

| Boundary | What it does | Where |
|---|---|---|
| KVM microVM | the sandbox's code runs in a guest kernel, not on the host | engines (`sandredu/engines/`) |
| Firecracker jailer | each VMM in its own chroot, as uid 42500, in the sandbox's network namespace, in its own cgroup v2 with `cpu.max` and `memory.max`, with Firecracker's default seccomp filter | code: `sandredu/engines/firecracker.py:125-137`; on in the Kolla role (`sandredu_use_jailer`) and in the manual guide |
| Cloud Hypervisor confinement | Landlock (the VMM can open only its VM's files and directory), its own cgroup v2 with limits, uid 42500 with no capabilities and `no_new_privs` | code: `sandredu/engines/cloud_hypervisor.py`; measured: `scripts/vm/ch-confinement-check.sh` (RUNLOG.md, 2026-11-07, entry 05:34 to 05:42) |
| Files a VMM can write | the host treats them as hostile: it chowns, chmods and grows them only through descriptors opened without following links, and refuses anything that is not a regular file (or, where it matters, has other hard links) | `sandredu/engines/base.py` (`open_regular`, `own_file`, `own_dir`, `grow_file`) |
| Owner process | one process per sandbox sits between the API, the network and the VM: it applies the sandbox's rules (allow, deny, log, pause, kill) inline and writes every crossing into the event log; guest events, egress connections and their log records are bounded per sandbox | `sandredu/shim/core.py` |
| Network | a Neutron port per sandbox on the sandbox network, a network namespace and TAP per sandbox, egress through the owner process's proxy; only TCP (through the proxy) and DNS to the subnet's resolver leave the namespace (`[agent] egress_non_tcp`); names claimed in SNI or Host are checked with that resolver before rules see them; an egress-only security group (`[neutron] security_groups`) keeps sandboxes from reaching each other | `sandredu/agent/network.py`, `sandredu/shim/egress.py`, [docs/network.md](docs/network.md) |
| API | Keystone tokens (keystonemiddleware), secure RBAC policy defaults, a project sees only its own sandboxes and templates it may use, quotas through Keystone unified limits | `sandredu/api/app.py`, `sandredu/common/policies.py`, `sandredu/common/quota.py` |
| API to agent data path | every request signed with HMAC-SHA256 over time, nonce, method, path and body with the target host's own key (agents never hold the shared secret); clock skew over 60 s and replayed nonces are refused; the length and signature header are checked before a body is read, and connections are capped; TLS when certificates are configured; users' Keystone tokens never leave the API |
| Host reports | each agent signs its reports with its own key; the conductor drops unsigned, stale, replayed and wrongly signed ones, so one host cannot report as another (issue #11) | `sandredu/conductor/manager.py` (`_report_ok`) | `sandredu/common/datapath.py`, `sandredu/agent/datapath.py` |

The event log is a hash chain (each record carries the hash of the previous one), so editing or dropping a record
breaks verification from that point on (code: `sandredu/shim/eventlog.py:1-12`). Records the guest reports are
labeled `trust: guest`: they come from inside the VM and the host does not vouch for them. Host-side records (API
calls, network crossings, VM lifecycle) are `trust: host`.

## Operating it safely

- Keep `/etc/sandredu/sandredu.conf` readable by root and the `sandredu` group only (0640): it holds the database,
  RabbitMQ and Keystone credentials and the data path secret. Kolla generates the secrets into `passwords.yml`.
- Use one random data path secret per cloud (`openssl rand -hex 32`) on the API and conductor hosts only. Each
  agent gets its own key derived from it (`sandredu-manage data-path host-key <host>`, `[data_path] host_key`;
  Kolla does this), so one compromised host cannot sign requests or reports for another (issue #11). Turn on TLS for
  the data path on networks you do not fully trust: Kolla does it with its backend TLS
  certificates; by hand, set `[data_path] cert_file`, `key_file` (agents) and `ca_file` (API hosts).
- Keep the jailer on (Firecracker) and the three confinement options on (Cloud Hypervisor: `landlock`,
  `cgroup_limits`, `unprivileged`).
- Set `[neutron] security_groups` to an egress-only group (Kolla creates `sandredu-sandboxes`): with the service
  project's default group, sandboxes of different projects can reach each other on the shared sandbox network.
- `[api] auth_strategy = noauth` is for tests only: it trusts identity headers from the client.
- Policy overrides go to `/etc/sandredu/policy.yaml`; the defaults follow the OpenStack secure RBAC personas.

## Known limits

- Tested on one host (Kolla all-in-one and a manual install on it); multi-host deployments have not run yet.
- The data path uses TLS only when certificates are configured (the HMAC signature is always on).
- The event log is tamper-evident within a host, not signed or anchored outside it.
- The guest kernel used in the tests comes from Firecracker's CI bucket, for which no checksum is published;
  build your own guest kernel for production.

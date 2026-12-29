# sandredu architecture

sandredu is an OpenStack service that gives AI agents sandboxes: small virtual machines that a request gets in tens
of milliseconds, on the same hosts, networks and identity as the rest of the cloud. This page explains how it is
built, for a reader who knows Nova, Placement, Neutron with OVN, Keystone, Glance and oslo.messaging. It describes
what the code does today; the reasons are in the design notes linked from each section, the decisions in
decisions.md and every upstream touch point in [build-map.md](build-map.md).

**Labels.** As `CONTRIBUTING.md` asks, every claim is one of three kinds. A statement that cites `path:line` and carries no
other label is **code**, read in this repository; the line numbers were checked against the code of release 0.1.0
(2026-11-12, `tools/check_citations.py`), except where a sentence names another commit. Upstream code is cited as
`repo@ref:path:line` at the commits in [upstream-refs.md](upstream-refs.md). **measured** marks something that was
run, with where the result is recorded. **inferred** marks reasoning nobody has run yet, with what would settle it.

**Scope of the evidence.** Everything measured ran on one node, a Kolla-Ansible all-in-one inside a 4-vCPU nested
VM ([report.md](report.md) section 1): OpenStack 2026.2 first, where the manual install was also run (RUNLOG 05:07 to
05:30), then OpenStack 2025.1 (RUNLOG 2026-11-07 10:00 onwards). The code is written for many
hosts (Placement candidates, one agent per host, RPC addressed by host name, a database lease for the periodic
tasks), and a unit test runs two agents against one conductor, but it has not run on more than one host
([report.md](report.md) section 3).

## 1. The idea

A create must not boot anything. For every template, sandredu keeps a few VMs per host that were restored from a
memory snapshot and wired to a Neutron port: the warm VMs, left running for templates an admin published and paused
otherwise (`[agent] keep_warm_running`, P16). A create claims one with a compare-and-set in the database and asks its
host to hand it over (resuming it if it was paused); the guest agent then sets the clock, entropy and identity
(`sandredu/api/app.py:479-540`, `sandredu/shim/core.py:289-332`). Image download, snapshot, Neutron port, network
namespace and Placement allocation all happened earlier, when the conductor planned that warm VM
(`sandredu/conductor/manager.py:556-632`). When no warm VM of the requested shape exists, the create takes the cold
path: Placement allocation, network, restore and claim while the client waits (`sandredu/conductor/manager.py:122-188`).

Each sandbox has one owner process on its host. Every crossing into the sandbox passes it: API calls, every TCP
connection the guest opens (through an egress proxy), and process events reported by the guest. Each crossing is
written to one ordered, hash-chained log, and the sandbox's rules run in the same process before the crossing goes on
(`sandredu/shim/core.py:1-8`).

measured: from the create request to the first command (`node -v`) succeeding, warm path, 100 runs each: 46.9 ms
median on Firecracker and 40.6 ms on Cloud Hypervisor; cold path with a ready Neutron port: 522 ms median over 6 runs
([report.md](report.md) section 2).

## 2. Processes and where they run

| Process | Where, how many | What it does | Code |
|---|---|---|---|
| `sandredu-api` | controllers, under uWSGI (processes x threads) | REST API, Keystone auth, policy, quotas, the warm claim, template and host administration | `sandredu/api/app.py`, `sandredu/wsgi/api.py:15-29` |
| `sandredu-conductor` | controllers; Kolla puts one on every control host (`kolla/ansible/inventory-snippet.ini:3-10`) | warm-set planning through the decision seam, cold creates, Placement allocations, deletes, reconciliation, notifications | `sandredu/conductor/manager.py` |
| `sandredu-agent` | every sandbox host, root, one per host | its host's Placement provider, Neutron ports, namespaces and OVS ports, template files and snapshots, owner process supervision, the data path HTTP server, host garbage collection | `sandredu/agent/manager.py`, `sandredu/cmd/agent.py` |
| `sandredu-vmm` | every sandbox host, root, one per host | parent of every owner process on the host; delegates cgroup v2 controllers so each VM gets its own limits | `sandredu/vmm/server.py`, `sandredu/cmd/vmm.py:14-72` |
| owner process (`sandredu-shim`) | sandbox host, child of `sandredu-vmm`, one per sandbox and per warm VM | owns the VM: engine calls, event log, rules, egress proxy, guest connections, idle pause | `sandredu/shim/`, `sandredu/cmd/shim.py` |
| VMM (Firecracker or Cloud Hypervisor) | sandbox host, child of the owner process, one per VM | the microVM | `sandredu/engines/` |
| guest agent (`sandredu-guest`, Rust) | inside each VM, PID 1 | init (overlay root, mounts, reaper) and a vsock server: exec, files, claim, time, entropy, process events | `guest/src/main.rs`, `guest/src/events.rs` |

| From, to | Channel | Code |
|---|---|---|
| client, API | REST over HTTP, Keystone token, service type `sandbox`, port 9070 | `sandredu/api/app.py:296-313`, `sandredu/conf/__init__.py:29` |
| API, conductor | oslo.messaging on topic `sandredu-conductor`: `create_sandbox` and `delete_sandbox` calls, `post_claim` cast | `sandredu/conductor/rpcapi.py:14-28` |
| API, agent | the direct data path (HMAC-signed HTTP) or oslo.messaging on topic `sandredu-agent`, server = the host's `[DEFAULT] host` | `sandredu/agent/rpcapi.py:42-63`, `sandredu/common/rpc.py:20-21` |
| conductor and agent, both ways | oslo.messaging: `fill_warm` and `prune_templates` casts, `build_sandbox` and `destroy` calls; back: `report_host` every `[agent] report_interval` (10 s), `warm_ready`, `warm_failed` casts | `sandredu/agent/rpcapi.py:109-118`, `:151-157`, `sandredu/conductor/rpcapi.py:30-37` |
| agent, `sandredu-vmm` and owner processes | length-prefixed JSON over Unix sockets: `vmm.sock` (`spawn`, `list`) and each sandbox's `shim.sock` (mode 0600) | `sandredu/vmm/server.py:7-13`, `sandredu/shim/server.py:1-5`, `:109`, `sandredu/common/framing.py:1-5` |
| owner process, VMM | HTTP over the VMM's Unix socket (`fc.sock`, `ch.sock`) | `sandredu/engines/uds_http.py:1-11` |
| owner process, guest agent | hybrid vsock (`CONNECT 1024`, then `OK`), length-prefixed JSON, frames up to 16 MiB | `sandredu/guest_client.py:1-10`, `:60-79`, `guest/src/proto.rs:1-11` |

The owner processes belong to `sandredu-vmm`, not to the agent, when `[agent] shim_launcher = vmm`, the default
(`sandredu/conf/__init__.py:94-98`): the agent asks the vmm to spawn each one (`sandredu/agent/shims.py:96-99`,
`sandredu/vmm/server.py:86-100`) and then talks to its control socket directly. An agent restart therefore leaves
sandboxes running, as QEMU in `nova_libvirt` outlives a `nova_compute` restart (decision P9). measured: a running
sandbox kept a file and answered after `systemctl restart kolla-sandredu_agent-container` (RUNLOG 01:22). Every
service uses oslo.messaging's threading executor; nothing uses eventlet (`sandredu/common/rpc.py:1`, `:104-109`).

An owner process's start is on the path of every cold create and warm fill, and most of it came before its control
socket was bound: the interpreter's start, the imports and loading the engine (about 80 % on the bare host, issue
#16). So the vmm keeps owner processes started ahead of need (`[agent] vmm_standby`, 2, which the agent sends it at
every report: on the vmm's command line a change would make Kolla restart it): each has sandredu imported
and waits for one line on a pipe naming the sandbox's config and log, and a spawn hands one over and starts another
(`Registry.spawn`, `sandredu/vmm/server.py`; `--standby` in `sandredu/cmd/shim.py`). measured on the bare host: an
owner start through the vmm took 22.8 ms median instead of 79.9 ms (RUNLOG 2026-11-07).

```mermaid
flowchart LR
  client(["client<br/>Keystone token"])
  ks[("Keystone")]
  db[("MariaDB")]
  pl[("Placement")]
  nt[("Neutron and OVN")]
  gl[("Glance")]
  subgraph ctl["controllers"]
    api["sandredu-api<br/>uWSGI"]
    cond["sandredu-conductor"]
  end
  subgraph host["each sandbox host"]
    agent["sandredu-agent"]
    vmm["sandredu-vmm"]
    shim["owner process<br/>one per sandbox"]
    vmmproc["Firecracker or<br/>Cloud Hypervisor"]
    guest["sandredu-guest<br/>PID 1 in the VM"]
  end
  client -->|REST| api
  api --> ks
  api -->|warm claim| db
  api -->|"create, delete (RPC)"| cond
  cond --> db
  cond -->|allocations| pl
  cond -->|"fill_warm, build, destroy (RPC)"| agent
  agent -.->|"reports (RPC casts)"| cond
  api ==>|"claim, exec, files, actions, events<br/>signed HTTP, RPC fallback"| agent
  agent -->|"provider, traits"| pl
  agent -->|"ports, OVS, namespaces"| nt
  agent -->|images| gl
  agent -->|spawn| vmm
  vmm -.->|parent of| shim
  agent -->|control socket| shim
  shim -->|"REST over a Unix socket"| vmmproc
  shim -->|vsock| guest
  vmmproc --- guest
```

RPC goes through RabbitMQ; the thick arrow is the direct data path (section 3.3).

## 3. Request paths

### 3.1 Warm create

Before anything is claimed, the API checks policy, looks the template up (a per-process cache of
`[api] template_cache_s`, 10 s), validates the body including `metadata.rules` and `metadata.idle_pause_s`, asks the
seam for the size and checks the quota (`sandredu/api/app.py:443-472`, `:384-411`). The warm claim is tried only when
the request names no network or the default sandbox network (`sandredu/api/app.py:479-481`). It takes one `warm` row
with the template and the exact vCPUs and memory the seam chose: on MariaDB a `SELECT ... FOR UPDATE SKIP LOCKED
LIMIT 1`, then `UPDATE ... WHERE status = 'warm'`, so two API workers never take the same VM
(`sandredu/db/api.py:376-446`). The row is now `claiming` and carries the owner, expiry and metadata. The host was
chosen when the warm VM was planned: the claim takes the first free warm VM of that shape on any host, and the seam's
`place()` is not called on this path (`sandredu/db/api.py:421-430`).

```mermaid
sequenceDiagram
  participant C as client
  participant A as sandredu-api
  participant D as MariaDB
  participant G as sandredu-agent
  participant S as owner process
  participant V as VMM
  participant Q as sandredu-guest
  participant K as sandredu-conductor
  C->>A: POST /v1/sandboxes (template)
  A->>A: policy, template, seam size, quota
  A->>D: take one warm VM of this shape (compare-and-set), now claiming
  A->>G: claim (signed HTTP or RPC)
  G->>S: claim (control socket)
  S->>S: log sandbox.claim, apply the owner's rules
  S->>V: resume the vCPUs (only a paused warm VM)
  S->>Q: claim over vsock: clock, entropy, hostname, env
  Q-->>S: claimed
  S-->>G: running, timings (vm.resumed logged when it was paused)
  G-->>A: result
  A->>D: status running (only if still claiming)
  A-)K: post_claim (RPC cast)
  A-->>C: 201, sandbox and timings
  K->>K: move the allocation to the owner, notify, seam observe
```

The owner's rules and idle-pause setting travel with the claim, because a warm VM starts before it has an owner
(`sandredu/shim/core.py:295-298`). The guest claim carries the host's wall clock, 64 random bytes, hostname and
environment (`sandredu/guest_client.py:168-177`); the guest sets the clock, writes the bytes to `/dev/urandom` and
forces a CRNG reseed (`guest/src/main.rs:290-305`, `:363-375`). After the claim the API sets `running` and casts
`post_claim`; the conductor moves the Placement allocation from sandredu's service project to the owner's project
(with `[placement] allocation_project = owner`), sends `sandbox.create.end` and tells the seam
(`sandredu/conductor/manager.py:195-239`). If the agent's claim fails, the API marks the row `error`, has the
conductor delete it and falls through to the cold path (`sandredu/api/app.py:509-527`).

measured, medians of 100 runs, Firecracker / Cloud Hypervisor, data path on: API checks 3.3 / 3.0 ms, warm database
claim 3.8 / 3.6 ms, agent claim call 7.6 / 4.6 ms (16.7 / 13.8 ms over RPC), create seen by the client 27.3 / 21.5 ms,
first command 17.9 / 15.6 ms ([report.md](report.md) section 2).

### 3.2 Cold create

The API takes the cold path when no warm VM fits or the request names another network (`sandredu/api/app.py:542-552`).
It waits for the conductor's answer up to `[api] create_timeout`, 60 s (`sandredu/conf/__init__.py:35`). When it left a warm VM
where it is because that host lacks the CPU, the conductor starts the sandbox only on a host that has it, in half of that time,
and the API takes the warm VM if that is not possible.

```mermaid
sequenceDiagram
  participant C as client
  participant A as sandredu-api
  participant K as sandredu-conductor
  participant P as Placement
  participant D as MariaDB
  participant G as sandredu-agent
  participant S as owner process
  C->>A: POST /v1/sandboxes
  A->>A: same checks, no warm VM fits
  A->>K: create_sandbox (RPC call)
  K->>P: GET /allocation_candidates with the engine trait
  K->>K: seam place orders the hosts
  K->>P: PUT /allocations for the sandbox id, first host that accepts
  K->>D: insert the sandbox, status building
  K->>G: build_sandbox (RPC call, as long as the API still waits)
  G->>G: snapshot (built first if missing), port, namespace, TAP, OVS port, nftables
  G->>S: start through sandredu-vmm, not paused
  S->>S: restore, guest connect, MTU, prefault, event stream, egress proxy
  G->>S: claim
  S-->>G: running
  G-->>K: port, IP, timings
  K->>D: status running, then notify and seam observe
  K-->>A: sandbox
  A-->>C: 201
```

Code: `sandredu/conductor/manager.py:122-188` (size from the API or the seam, allocation, row, build),
`sandredu/agent/rpcapi.py:115-118` (300 s at `da77f2e`), `sandredu/agent/manager.py:199-271`, `:321-328` (start, then
claim). Since 7e7881b the API sends `deadline_unix` (when it stops waiting, `[api] create_timeout` less 2 s) and the
build call gets only the time left, at least 5 s; a failed or timed-out build marks the row `error` with the fault
(one line for whoever sees the sandbox, the whole error with the agent's traceback for admins: P28), deletes the
allocation and asks the agent to destroy what it built, off the error path (`ConductorManager.
create_sandbox`, `sandredu/conductor/manager.py:146-173` at HEAD).
measured: 810 ms median without the port pool (20 runs, `vm_create_to_first_command_cold_21.json`), 522 ms with it
(6 runs, RUNLOG 04:31); before the pool, Neutron's port create was 350 to 390 ms of it (RUNLOG 04:24 to 04:27).

### 3.3 Exec, files, actions and events: the data path or RPC

The calls on a sandbox's critical path are `claim`, `exec`, `write_file`, `read_file`, `action` and `events`
(`sandredu/agent/rpcapi.py:120-149`). They go over the direct data path when `[api] data_path = direct`, `[data_path]
secret` is set and the host advertised a data path URL in its reports (stored in `hosts.data_url`, cached 30 s by
each API process) (`sandredu/agent/rpcapi.py:42-63`, `sandredu/agent/datapath_client.py:148-152`,
`sandredu/agent/manager.py:627-633`). Control calls stay on RPC: `fill_warm`, `prune_templates`, `build_sandbox`,
`destroy`, `status` (`sandredu/agent/rpcapi.py:109-118`, `:151-157`). The code default is `rpc`; Kolla sets `direct`
(`sandredu/conf/__init__.py:51-55`, `kolla/ansible/roles/sandredu/defaults/main.yml:223`). The API checks the
database status only on its first call for a sandbox; later calls use its per-process host cache, and the owner
process's state decides (`sandredu/api/app.py:370-382`; [the API reference](reference/api.md) section 8, point 5).

```mermaid
sequenceDiagram
  participant C as client
  participant A as sandredu-api
  participant M as RabbitMQ
  participant G as sandredu-agent
  participant S as owner process
  participant Q as sandredu-guest
  C->>A: POST /v1/sandboxes/ID/exec (argv or command)
  A->>A: host of the sandbox (per-process cache), policy
  alt data path on, URL known, TCP connect works
    A->>G: POST /v1/call/exec with X-Sandredu-Auth (keep-alive)
    G->>G: check the MAC, clock skew and nonce
  else no data path, no URL, or connect failed
    A->>M: RPC call exec, topic sandredu-agent, server = host
    M->>G: exec
  end
  G->>S: exec (control socket)
  S->>S: log exec.request, run the rules
  S->>Q: exec over vsock
  Q-->>S: exit code, stdout, stderr
  S-->>G: result (exec.result logged with sizes and the stdout SHA-256)
  G-->>A: HTTP response or RPC reply
  A-->>C: 200 exit_code, stdout, stderr
```

- **Fallback.** The API falls back to RPC only when the TCP connect fails, because then nothing was sent and nothing
  can run twice (`sandredu/agent/datapath_client.py:1-5`, `:102-109`, `sandredu/agent/rpcapi.py:58-61`). A timeout
  becomes `MessagingTimeout`, which the API answers with 504; a TLS error is raised, not retried
  (`sandredu/agent/datapath_client.py:104-106`, `:129-131`, `sandredu/api/app.py:132-133`).
- **Authentication.** Each request carries `X-Sandredu-Auth: v1 <unix time> <nonce> <HMAC-SHA256>` over the time,
  nonce, method, path and the body's SHA-256, keyed with the target host's own key (`derive_host_key`: HMAC of the
  secret and the host name; agents hold only theirs, issue #11). The agent rejects a wrong MAC, a clock skew above
  `[data_path] max_skew_s` (60 s) and a nonce it has seen inside that window (`sandredu/common/datapath.py`). Agents
  sign their reports with the same key, and the conductor drops any report the named host's key did not sign. With Kolla's
  backend TLS on, the agent serves TLS with its backend certificate and the API checks it against Kolla's CA
  (`kolla/ansible/roles/sandredu/templates/sandredu.conf.j2:23-29`, `sandredu/agent/datapath.py:175-182`): built and
  unit-tested, not deployed ([report.md](report.md) section 3). Without TLS the HMAC authenticates but does not
  encrypt (decision P14).
- **Why.** measured: one oslo.messaging call costs 10 to 12 ms in the test VM with Kolla's quorum queues (RUNLOG
  02:49); the data path took the Firecracker warm path from 64.7 to 46.9 ms median (RUNLOG 03:09 to 03:13). On
  2025.1 (oslo.messaging 16.1.2) a call cost 504.9 ms until sandredu replaced the library's 0.5 s reply poll
  (`sandredu/common/rpc.py:fix_reply_wait`, 13.1 ms after; RUNLOG 2026-11-07 11:20 to 11:29). The data path's HTTP
  server answers in one write with TCP_NODELAY: two writes without it cost a 40 ms delayed-ACK stall per call.
- **Limits.** Exec output is cut at `[api] max_output_bytes` (1 MiB) with `stdout_truncated` and `stderr_truncated`
  flags (`sandredu/api/app.py:669-674`). The exec deadline is the request's `timeout_ms` or `[api]
  default_exec_timeout_ms` (60 s); the guest kills the process group when it passes (`sandredu/api/app.py:663-664`,
  `guest/src/main.rs:440-449`). A file read answers at most 8 MiB; longer files are read in parts with `Range`
  (`API.file_get`, guest `Op::ReadFile` with `offset`).

### 3.4 Delete

```mermaid
sequenceDiagram
  participant C as client
  participant A as sandredu-api
  participant K as sandredu-conductor
  participant D as MariaDB
  participant G as sandredu-agent
  participant S as owner process
  participant P as Placement
  C->>A: DELETE /v1/sandboxes/ID
  A->>K: delete_sandbox (RPC call, 120 s)
  K->>D: status deleting (compare-and-set)
  K->>G: destroy (RPC call)
  G->>S: destroy
  S->>S: stop the egress proxy, log vm.destroyed, archive the log
  S->>S: engine destroy: kill the VMM, remove its files, jail, cgroup
  S-->>G: destroyed, then the owner process exits
  G->>G: delete the OVS port, the namespace and the Neutron port
  K->>P: DELETE /allocations for the sandbox id
  K->>D: status deleted, then notify and seam observe
  A-->>C: 204
```

Code: `sandredu/api/app.py:639-643`, `sandredu/conductor/manager.py:307-344`, `sandredu/agent/manager.py:330-423`,
`sandredu/shim/core.py:576-597`, `sandredu/shim/server.py:59-62`. The archived log is
`<state_path>/sandboxes/archive/<UTC day>/<id>.events.jsonl` (until 2026-11-07
`<state_path>/sandboxes/<id>.events.jsonl`, next to the live sandboxes, which made every scan of that directory grow
with the deletes); the agent serves it to
`GET .../events` after the delete and removes whole days after `[agent] events_retention_hours` (168 h)
(`sandredu/shim/eventlog.py:archive_path`, `find_archive`, `prune_archives`). A sandbox of a project in
`[agent] long_retention_projects` has its log moved to `<state_path>/sandboxes/archive-long/<UTC day>/` by the agent's
destroy (`keep_long`) or, for a log the destroy did not move, by its sweep of the short archive's past days
(`route_long`), where it is kept in full for 30 days, then as a summary without content until 730 days after its end
(`summarise`, `retain_long`; operator guide, section 8).

### 3.5 Pause, resume and idle pause

```mermaid
sequenceDiagram
  participant C as client
  participant A as sandredu-api
  participant S as owner process
  participant V as VMM
  participant Q as sandredu-guest
  C->>A: POST /v1/sandboxes/ID/action (pause or resume)
  A->>S: action, through the agent (data path or RPC)
  S->>V: pause or resume the vCPUs, log vm.paused or vm.resumed
  S->>Q: after a resume: set_time (the clock moved while paused)
  A->>A: database status paused or running
  Note over S,V: idle pause, only when idle_pause_s is above 0
  S->>S: no API call, egress, guest event or VMM CPU use for idle_pause_s
  S->>V: pause, log vm.paused reason idle (the database still says running)
  C->>A: POST /v1/sandboxes/ID/exec
  A->>S: exec, through the agent
  S->>V: resume (an inbound packet on the TAP also wakes it)
  S->>Q: set_time, then the exec
```

Code: `sandredu/api/app.py:748-761`, `sandredu/shim/core.py:540-567` (pause, resume), `:456-538` (idle pause). Idle
pause is off by default (`[agent] idle_pause_s = 0`, `sandredu/conf/__init__.py:170-173`) and a sandbox can set
`metadata.idle_pause_s`. Busy means an API call, egress, a guest event or more than 5 percent of a CPU used by the VMM
over 5 s (`sandredu/shim/core.py:480-504`). measured: on both engines a sandbox with `idle_pause_s: 3` paused within
10 s and the next exec resumed it, `node -v` returning in 73.1 ms on Firecracker and 12.2 ms on Cloud Hypervisor
(RUNLOG 04:00 to 04:01). The `fork` action answered 501 until decision D14 (2026-11-18): now a snapshot taken and
used at once on Firecracker (`API._fork`), 409 on the other engines.

## 4. Warm sets and templates

### 4.1 Templates

A template is a database row: engine, a Glance root filesystem (`raw`) and kernel (`aki`) or a pre-seeded
`local_path` (admins only), boot arguments, warm-up commands, default vCPUs, memory and disk, and visibility
(`sandredu/db/models.py:19-40`, `sandredu/api/app.py:771-824`). Delete is soft: the status becomes `deleted` and the
name is freed (`sandredu/api/app.py:844-852`). Root filesystems are built outside the service by
`scripts/build-template.sh` (Ubuntu, Node.js, the guest agent as `/sbin/sandredu-guest`, lines 3 and 52) and
uploaded to Glance ([glance.md](glance.md)). On a host, each Glance image is downloaded once into
`<state_path>/images/<image id>/` and shared by every template that uses it (`sandredu/agent/templates.py:45-57`),
with the service user's credentials. At `da77f2e` nothing checked the download (`sandredu/agent/manager.py:47-57`);
since b5ef99a the download is checked against Glance's `os_hash_value` (sha512 by default) and a mismatch leaves no
file behind (`download`, `sandredu/common/glance.py`). Glance image signatures are not checked.
An empty, pre-formatted 4096 MiB scratch disk is made once per host (`sandredu/agent/templates.py:59-68`).

### 4.2 Snapshots

There is one snapshot per template, vCPUs, memory, NIC or not, and engine fingerprint, in
`<state_path>/snapshots/<template id, 8 characters>-<v>c<m>m-<n|x>-<hash>/` (`sandredu/agent/templates.py:88-93`). The
agent builds it on first use, one build per key at a time: the engine cold-boots the template (with a NIC, inside a
throwaway namespace `sbt-*` that holds only `tap0`), waits for the guest agent, runs the warm-up commands, syncs,
pauses and writes the snapshot (`sandredu/agent/templates.py:95-130`, `sandredu/agent/network.py:565-573`,
`sandredu/engines/firecracker.py:179-273`, `sandredu/engines/cloud_hypervisor.py:183-281`). The template VM is a
child of the agent and boots an image a member may have supplied, so it is confined like a clone: Firecracker's runs
under the jailer when the agent runs as root with `use_jailer` (`sandredu/engines/firecracker.py:186-189`), Cloud
Hypervisor's as the VM uid without capabilities and with Landlock when it is on
(`sandredu/engines/cloud_hypervisor.py:190-200`, `:220-224`). Neither gets cgroup limits, since it runs in the agent
(section 9; changed in 5cb7f77, measured: RUNLOG 06:54 and 06:59). measured: a confined Cloud Hypervisor template
build first worked once Landlock allowed the TAP (RUNLOG 05:34 to 05:42); on the bare host a template booted to its
guest agent in 0.66 s and a 512 MiB snapshot took 0.71 s (RUNLOG 00:18).

Clones share the snapshot's files. Firecracker hardlinks the root filesystem (under the jailer also the state and
memory files) and maps the memory file privately; Cloud Hypervisor hardlinks state and memory into a per-clone
`restore/` directory, rewrites `config.json` to the clone's paths and restores with `CopyOnWrite`; every clone gets a
sparse copy of the scratch disk (`sandredu/engines/firecracker.py:282-296`, `:319-327`,
`sandredu/engines/cloud_hypervisor.py:286-312`, `:376-378`). The guest mounts the shared root filesystem read-only
under an overlay whose upper layer is its scratch disk (`guest/src/main.rs:126-149`).

### 4.3 Warm VMs per template and host

Every `[conductor] warm_plan_interval` (10 s), and at once after a claim, a delete or a host update (a fanout
cast, `kick_warm_plan`; passes at least `[conductor] warm_plan_min_gap_s` apart), the conductor builds a view
(hosts, templates, warm and building counts per host and shape, recent claims and misses) and asks the seam for
targets; disabled hosts are dropped whatever the seam answers (`sandredu/conductor/manager.py:77-79`, `:556-568`). For each missing VM it allocates on that host in
Placement under sandredu's service project, inserts a `building` row with no project and casts `fill_warm`
(`sandredu/conductor/manager.py:589-616`). The agent builds the VM in a thread and casts `warm_ready` (the row becomes
`warm`) or `warm_failed` (`sandredu/agent/manager.py:274-294`, `sandredu/conductor/manager.py:483-525`). Extra warm
VMs, and warm VMs no target asks for (deleted template, disabled host), are deleted
(`sandredu/conductor/manager.py:617-630`). When the builds of one host, template and size keep failing, that target
pauses: from `warm_plan_interval`, doubling up to `[conductor] warm_retry_max_s` (300 s), then one probe VM at a time
until a build succeeds (`sandredu/conductor/manager.py:498-553`, `:584-588`). measured need: 412 failed builds in
7 minutes with `warm_plan_interval = 2` before this (RUNLOG 05:34 to 05:42).

The default seam asks for `[seam] warm_per_template` (2), or the template's `extra.warm`, on every enabled host that
runs the template's engine, at the template's vCPUs and memory (`DefaultSeam.warm_targets`, `sandredu/seam/default.py`).
With `[seam] warm_max_per_template` above that count (opt-in, proposal P21), it sizes each host's set from demand:
the fewest warm VMs whose Erlang loss at the host's load (its share of the template's creates per second over
`[seam] warm_window_s`, times `[seam] warm_refill_s`) is within `[seam] warm_cold_share` (`erlang_b`, `warm_for`); one more,
where they do not come out even, on the hosts that have the CPU for it ([placement.md](placement.md)).
Warm planning counts a template's warm claims and cold creates of its own size on the default network over that
window in the database (`ConductorManager.recent_creates`, migration 0007's index on `claimed_at`), so every
conductor's creates count; the remote seam receives the same counts. Warm VMs have no
project until claimed (`sandredu/conductor/manager.py:610-614`), so they count against no quota
(`sandredu/db/api.py:491-502`). A warm VM is complete before any claim: owner process running, guest MTU set, event
stream and egress proxy up, VM paused or running (`sandredu/shim/core.py:229-287`); the fill also runs the template's last
warm-up command once in the clone (`[agent] prefault`, `sandredu/agent/manager.py:247-250`). measured: prefault took
claim plus first `node -v` from 18.2 to 8.3 ms on the bare host (RUNLOG 00:24); each warm VM holds about 40 MB of
Firecracker RSS plus 25 MB for its owner process (RUNLOG 01:15).

Warm VMs of public templates stay running until claimed (`[agent] keep_warm_running`, default `public`): the claim
then skips the resume (measured 36.4 against 46.3 ms create plus first command, P16); private templates' warm VMs
stay paused, so a member's image cannot run code nobody pays for.

### 4.4 Garbage collection

| What | Removed when | By, how often | Code |
|---|---|---|---|
| Glance image copies | no live template uses the image and the copy is older than `[agent] template_gc_min_age_s` (600 s) | agent `prune_templates`, cast by every conductor reconcile (60 s) | `sandredu/agent/templates.py:165-170`, `sandredu/conductor/manager.py:720-727` |
| Old per-template files (`templates/<id>`) | older than 600 s | same | `sandredu/agent/templates.py:158-164` |
| Snapshots | template deleted, fingerprint no longer this host's, a dead `.building` directory, or no VM started from it for `[agent] snapshot_unused_hours` (72 h); never one a live sandbox uses, never younger than 600 s | same | `sandredu/agent/templates.py:171-197`, `sandredu/agent/manager.py:504-520` |
| Archived event logs; owner process files without a sandbox directory | older than `[agent] events_retention_hours` (168 h); older than 1 h | agent, at most every 600 s | `sandredu/agent/shims.py:223-246`, `sandredu/agent/manager.py:641-649` |
| Event logs of `[agent] long_retention_projects` (`archive-long/`) | in full past `long_retention_full_days` (30): replaced by a summary; past `long_retention_days` (730): deleted, whole days | agent, at most every 600 s, in a thread | `eventlog.retain_long`, `AgentManager._long_retention_in_background` |
| Firecracker jails of VMs that are gone | not live and older than 5 minutes | agent at start, then with the 600 s prune | `sandredu/engines/firecracker.py:452-472`, `sandredu/agent/manager.py:651`, `:777` |
| Namespaces, OVS ports and Neutron ports of sandboxes that are not live | at agent start | agent | `sandredu/agent/network.py:805-841`, `sandredu/agent/manager.py:742-778` |
| Unwanted warm VMs | the next warm plan (10 s) | conductor | `sandredu/conductor/manager.py:617-630` |
| Expired sandboxes | `expires_at` passed (`timeout_s`, default `[conductor] default_timeout_s`, 3600 s) | conductor reconcile | `sandredu/conductor/manager.py:663-671` |
| Rows left in `deleting` (a conductor stopped in the middle of a delete) | the delete began more than `[conductor] delete_timeout` (300 s) ago | conductor reconcile | `sandredu/conductor/manager.py:672-684` |
| Rows stuck in `building` or `claiming` | `building`: older than `[conductor] build_timeout` (600 s); `claiming`: older than `[api] create_timeout` plus `[api] rpc_timeout` plus 120 s (240 s by default) | conductor reconcile | `ConductorManager.reconcile` |

measured: in the test VM the template GC removed 4 templates' files and 4 snapshots and kept the 2 active ones
(RUNLOG 03:27); the jail GC removed 75 stale jails, 77 down to 2 (RUNLOG 04:16).

### 4.5 Port pool

The agent keeps `[agent] port_pool_size` (2) Neutron ports ready per host on the default sandbox network, in
sandredu's service project, with `device_owner = sandredu:pool`, bound to the host (`sandredu/agent/network.py:214-485`).
Every start on that network, warm fill or cold create, takes a ready port, renames it to the sandbox in the background
(only with `[agent] rename_pool_ports = true`; by default, since P24, a recycled port costs Neutron no call and is
reused once OVN has released its conntrack zone, `PortPool._check_zones`; [network.md](network.md) item 5)
and refills the pool, which the agent's periodic report also tops up (`sandredu/agent/network.py:594-607`, `:732-737`,
`sandredu/agent/manager.py:637-640`). At agent start the host's pool ports are adopted or trimmed, skipping any port
an OVS interface already uses (`sandredu/agent/network.py:448-485`, `sandredu/agent/manager.py:766-770`). measured:
the port step of a cold create fell from 350 to 390 ms to 2 to 3 ms (RUNLOG 04:30 to 04:31). Design: P15 in
decisions.md.

## 5. Placement

sandredu shares hosts with nova-compute through Placement, in the Cyborg pattern; the facts, Nova interactions and
upstream patches are in [placement.md](placement.md).

```
<compute node provider>       owned by Nova: VCPU, MEMORY_MB, DISK_GB
  `-- <host>:sandredu         owned by sandredu-agent: CUSTOM_SANDREDU_DISK_GB, CUSTOM_SANDREDU_SLOT
                              traits CUSTOM_SANDREDU_HOST, CUSTOM_SANDREDU_ENGINE_<NAME>, CUSTOM_SANDREDU_FP_<fingerprint>
```

- **The child provider.** The agent finds Nova's compute node provider by name (`[placement] compute_node_name`,
  default `[DEFAULT] host`) and creates the child `<host>:sandredu` with a deterministic UUID, inventory
  `CUSTOM_SANDREDU_DISK_GB = [agent] disk_gb` (100) and `CUSTOM_SANDREDU_SLOT = [agent] max_sandboxes` (200), and the
  traits above (`sandredu/placement/client.py:18-52`, `:319-348`). It writes them at agent start and again every
  `[placement] heal_interval` (60 s), so a provider deleted by hand comes back and inventory changes apply without a
  restart (since 78bea70, `AgentManager.report`; unit-tested), and never writes Nova's provider.
- **Requests.** In the default `shared` mode a sandbox asks for `VCPU`, `MEMORY_MB`, `CUSTOM_SANDREDU_DISK_GB` and one
  `CUSTOM_SANDREDU_SLOT`, with `required1=CUSTOM_SANDREDU_ENGINE_<engine>`, at microversion 1.39 and `limit=50`
  (`sandredu/placement/client.py:171-192`, `:294-316`, `sandredu/scheduler/scheduler.py:42-44`). CPU and memory come
  from Nova's provider and the custom classes from the child, so Nova and sandredu draw on the same inventory. Each
  allocation request maps to a host through its child provider, disabled hosts and hosts whose agent has not reported
  within `[conductor] host_down_after_s` (since 790a22a) are skipped, and the seam orders the rest
  (`sandredu/scheduler/scheduler.py:19-69`; `Scheduler.candidates` at HEAD). measured: with 4 warm sandboxes
  holding 2048 MB, allocation candidates offered exactly the 5381 MB left and nothing for 5382 MB (RUNLOG 04:05).
- **Allocations belong to the conductor.** One consumer per sandbox (consumer UUID = sandbox id, `consumer_type
  SANDBOX`, microversion 1.38), written with up to 12 retries on `concurrent_update` with jittered backoff
  (`sandredu/placement/client.py:198-232`). The conductor writes them for warm fills under the service project and
  for cold creates under the owner or the service project, moves warm ones to the owner after a claim, and deletes
  them on delete, failed fills and vanished sandboxes (`sandredu/conductor/manager.py:134-135`, `:195-221`, `:326-329`,
  `:511`, `:416`). The agent writes only its provider's inventory and traits.
- **Capacity modes.** `[placement] capacity_mode` is `shared` (default), `partition` (a slice reserved from Nova,
  reported as `CUSTOM_SANDREDU_VCPU` and `CUSTOM_SANDREDU_MEMORY_MB` on the child) or `dedicated` (no nova-compute;
  a root provider `sandredu:<host>`) (`sandredu/conf/__init__.py`, `report_host` in `sandredu/placement/client.py`).
  Since 2026-11-08 each agent reports its mode and puts `CUSTOM_SANDREDU_MODE_<MODE>` on its provider, and the
  scheduler asks Placement once per mode in use, with sandredu's own classes in request group `1` and, where
  several modes are in use, the other modes' traits forbidden (issue #21; [placement.md](placement.md)).
  At `da77f2e` the agent passed no slice size, so those inventories got a total of 0, which Placement's schema refuses
  (`placement@stable/2026.2:placement/schemas/inventory.py:26-30`). Since 78bea70 the slice comes from
  `[placement] partition_vcpus` and `partition_memory_mb`; `partition` without them is an error in the agent log, and
  `dedicated` with 0 takes every CPU and the host's memory minus `reserved_host_memory_mb` (4096)
  (`AgentManager.partition`; unit-tested). measured: a second agent in `dedicated` mode registered its root and
  child in the VM but was never offered before issue #21's fix (RUNLOG 2026-11-07 23:58 to 00:18); with the fix,
  not yet run (planned after the release soak).
- **Healing.** Since 9370692 every reconcile compares, per host, the allocations sandredu's provider holds with the
  sandboxes the database places there: a live sandbox whose allocation is missing (for example after
  `nova-manage placement audit --delete`, interaction I2 in [placement.md](placement.md)) gets it back, and an
  allocation of a deleted or failed sandbox is removed. An allocation whose consumer has no row at all is left alone
  for 5 minutes, since a create allocates a moment before it writes its row, then removed (a write a timeout hid, a
  database restored from a backup) (`ConductorManager._heal_allocations`; measured in the VM, operator guide section
  6; the 5 minutes since the second review of 2026-11-07, unit-tested).

## 6. Networking

Neutron and OVN do routing, security groups and floating IPs for sandboxes as for any port; sandredu adds no Neutron
or OVN code. Design and the upstream facts: [network.md](network.md).

```
guest eth0 169.254.0.2/30, MAC 06:00:a9:fe:00:02 (the same in every clone)
  | virtio-net
tap0 169.254.0.1/30 in namespace sbx-<11 hex of the sandbox id>
  | nftables: DNAT port IP to 169.254.0.2, SNAT back, DNS to the subnet's server,
  | guest TCP redirected to the owner process's egress proxy (15001), MSS clamp
OVS internal port sb<11 hex> moved into the namespace: Neutron port MAC, fixed IP, MTU, default route
  | br-int, external_ids iface-id, attached-mac, iface-status, vm-uuid, sandredu=1
ovn-controller binds the logical port (binding:host_id = this host)
```

- **Port.** `POST /v2.0/ports` with `binding:host_id`, `binding:vnic_type normal`, `device_owner sandredu:sandbox`,
  `device_id` the sandbox id and name `sandredu-<8 characters>` (`sandredu/agent/network.py:122-136`). Warm VMs and pool
  ports belong to sandredu's service project; a cold create on another network creates the port in the caller's
  project (`sandredu/agent/manager.py:243-244`, `sandredu/agent/network.py:588-604`).
- **Namespace and OVS port.** Built before the claim, so a claim touches nothing on the network
  (`sandredu/agent/network.py:575-729`). The agent waits up to 30 s for `ovn-installed` on the OVS interface, then
  goes on and records the result in the timings (`sandredu/agent/network.py:710-711`, `:786-803`). measured:
  `ovn-installed` 5.5 ms after the plug, median of 20 (RUNLOG 01:15).
- **Guest side.** The template boots with a static `ip=169.254.0.2::169.254.0.1:255.255.255.252::eth0:off` and
  `nameserver 169.254.0.1` (`sandredu/engines/firecracker.py:41-42`, `:208-210`, `scripts/build-template.sh:55`).
  Firecracker attaches each clone's `tap0` with `network_overrides`; Cloud Hypervisor starts inside the namespace,
  where the TAP is always `tap0` (`sandredu/engines/firecracker.py:328-329`, `sandredu/engines/cloud_hypervisor.py:225-229`).
- **MTU.** The agent reads the network's MTU from Neutron (1442 when it gives none) and sets it on the TAP and the OVS
  port; the owner process writes it into the guest at warm fill through `/sys/class/net/eth0/mtu`
  (`sandredu/agent/network.py:637`, `:645`, `:657`, `sandredu/shim/core.py:243-252`). The MSS clamp stays as a
  second guard for TCP (`sandredu/agent/network.py:699-704`). measured: guests on the Geneve network report 1442
  (RUNLOG 02:50 to 02:59).
- **Egress proxy.** Threads of the owner process enter the namespace with `setns`, read the original destination
  (`SO_ORIGINAL_DST`), peek the TLS SNI or HTTP Host for up to 0.3 s, log `net egress.connect`, apply the rules, then
  connect upstream from the namespace and log `egress.close` with byte counts (`sandredu/shim/egress.py:235-373`).
  Only TCP is redirected; DNS is DNATed to the subnet's resolver, and a forward filter with `policy drop` stops other
  UDP and ICMP (`[agent] egress_non_tcp`, `sandredu/agent/network.py`, `prepare`). The proxy checks the name a
  connection claims with that resolver and connects to one of the name's addresses (`EgressProxy._check_name`).
  measured: `https://pypi.org` through the proxy returned 200 and was logged with its SNI, a deny rule reset
  `https://example.com`, about 60 MB/s through the proxy (RUNLOG 01:30).
- **Other networks.** A create that names a network other than the default goes cold (`sandredu/api/app.py:479-481`).
  The agent creates the port with the service user's credentials (`sandredu/agent/network.py:122-136`), so the API
  checks the network first: since b5ef99a only the caller's own networks and shared ones are allowed (admins: any),
  asked of Neutron with the caller's token, and an unknown or hidden network answers 404 (`_check_network`,
  `sandredu/api/app.py`; unit-tested).

Ports sandredu creates on the shared sandbox network get `[neutron] security_groups` (Kolla: an egress-only group
`sandredu-sandboxes`), so sandboxes of different projects cannot reach each other (measured before and after,
RUNLOG 06:30 to 06:42). A create may name another network only if it is the caller's own or shared.

## 7. Identity, policy and quotas

- **Pipeline.** `request_id`, then `http_proxy_to_wsgi`, then oslo.middleware's `sizelimit` (bodies over
  `[oslo_middleware] max_request_body_size`, 16 MiB by sandredu's default, are refused before the API reads them;
  since b3e22c5), then `GET /healthcheck` without a token (oslo.middleware's healthcheck and its `[healthcheck]`
  options; since 27784e8), then keystonemiddleware `auth_token`, then the API. `GET /` and `GET /v1` answer without a
  token: version discovery, and Kolla's health check (`build_app`, `sandredu/api/app.py`). `[api] auth_strategy =
  noauth` is for tests (`sandredu/conf/__init__.py:30-33`).
- **Policy.** oslo.policy defaults in code on the secure-RBAC personas, `scope_types = project`: admin or project
  `member` for create, delete, exec, files, actions and template create and delete; admin or project `reader` for
  get, list, events and templates; admin only for `all_projects`, hosts and public or `local_path` templates
  (`sandredu/common/policies.py:8-75`), overridable in `policy.yaml`; a sandbox's `host` and `fault_details` go only
  to callers that pass `context_is_admin` (P29, P28)
  ([policy.yaml.sample](../etc/sandredu/policy.yaml.sample)). Another project's sandbox answers 404, not 403
  (`sandredu/api/app.py:362-368`).
- **Service user.** `sandredu` with `admin` in the `service` project (Kolla:
  `kolla/ansible/roles/sandredu/defaults/main.yml:189-193`) talks to Placement, Neutron and Glance through the
  keystoneauth sections `[placement]`, `[neutron]` and `[glance]` (`sandredu/conf/__init__.py:350-365`). Because the
  agent downloads template images with those credentials, which read every image, the API checks since b5ef99a that
  the caller's project could use each image itself (public, community, its own, or shared with it and accepted)
  before it registers a template (`check_template_images`, `sandredu/common/glance.py:61`; unit-tested).
- **Quotas.** Keystone unified limits through oslo.limit for `sandboxes`, `sandbox_vcpus`, `sandbox_memory_mb` and
  `sandbox_disk_gb`,
  counted from sandredu's database (`claiming`, `building`, `running` and `paused` rows), not from Placement
  (`sandredu/common/quota.py:54`, `sandredu/db/api.py:491-502`). The code default is `[quota] driver = noop`; Kolla
  sets `unified_limits` and creates the registered limits (`sandredu/common/quota.py:35-38`,
  `kolla/ansible/roles/sandredu/tasks/register_limits.yml`). One Enforcer per process, rebuilt hourly; each project's
  limits are cached for `[quota] limits_cache_s` (60 s) and refreshed in the background; usage is counted live; a
  resource without a limit counts as 0, -1 is unlimited, an excess answers 413, and strict-two-level is left to
  oslo.limit uncached (`sandredu/common/quota.py:1-17`, `:94-163`, `:201-237`). measured: about 3 ms per create, and
  an over-quota create got 413 (RUNLOG 02:15 to 02:48, [keystone.md](keystone.md)). The check and the claim are
  separate steps without a lock. Since 532b429 the API rechecks after the create when the project was near a limit at
  the check (fewer than `[quota] recheck_headroom`, 10, creates of that size left) and deletes its own sandbox with a
  413 when concurrent creates overran the limit, as Nova does with `[quota] recheck_quota` (`recheck`,
  `sandredu/common/quota.py:190-198`; `API.sandbox_create`; unit-tested).

## 8. The event log and rules

- **Records.** One JSON line per crossing in `<workdir>/events.jsonl`, written only by the owner process, so the order
  is total: `seq`, `t_ns`, `mono_ns`, `sandbox_id`, `source`, `kind`, `trust`, `data`, `prev` and `h`, where `h` is the
  SHA-256 of the record without `h` and `prev` is the previous record's `h` (64 zeros first); `verify()` checks order
  and chain (`sandredu/shim/eventlog.py:1-11`, `:59-82`, `:109-120`). The chain has no key or signature
  (`sandredu/shim/eventlog.py:25-27`), so it shows a record edited or removed inside the file, not a log cut at the
  end or rewritten whole. Records are line-buffered and fsynced only when the log closes
  (`sandredu/shim/eventlog.py:40`, `:95-99`); inferred: a host crash can lose the last records.
- **Sources and trust.** `engine`, `api`, `net` and `rule` records are stamped by the host (`trust host`); `guest`
  records (process exec and exit from the kernel's process connector) are advisory (`trust guest`), since a guest
  with root can stop or forge them (`sandredu/shim/core.py:195-226`, `guest/src/events.rs:1-3`, `:121-131`). The log
  keeps sizes and the SHA-256 of stdout and file content, never the content (`sandredu/shim/core.py:414-418`, `:428`).
  The record kinds are listed in [the API reference](reference/api.md) section 7.
- **Bounded reads** (decision D20, P37). A log past 1 MiB gets `events.jsonl.idx` beside it, one line `<seq> <byte
  offset>` per MiB, appended by the same writer. An events call reads from the index line before `since`; an owner
  process that opens the log again (a restore after a host's maintenance) reads the index and the last line, read
  back from the end, and cuts off a last line its writer never finished (`log.tail_dropped`). The index moves with the
  log to the archive and the long retention (`move_log`); a summary has none (`EventLog`, `read_log`,
  `sandredu/shim/eventlog.py`).
- **Day parts of a sandbox with no end** (P39). Named by the conductor once an hour (`mark_no_end`), its owner process
  closes the live log into `events.parts/<first>-<last>.jsonl` at each UTC day; a part older than
  `[agent] no_end_log_full_days` becomes one `log.summarised` record (`summary` `part`), and summaries older than
  `no_end_log_days` one `log.trimmed` record. Such a record's `prev` is what the first record it stands for had, the
  next record names its `data.head`, and its own hash is named by the `log.parts_aged` record appended before it
  replaced anything, so the chain checks whole across them and an edited one fails (`Chain`,
  `EventLog.retain_parts`). A read opens the current file with its snapshot of the parts (a day's close is a rename);
  a destroy or a move cut short takes the parts after their log; an aging run first removes what a stopped one left.
- **Rules.** A list in `metadata.rules`, checked before anything is claimed, delivered with the claim (warm path) or
  at owner process start (cold path) (`sandredu/api/app.py:225-238`, `sandredu/shim/core.py:295-296`,
  `sandredu/agent/manager.py:258-259`). A rule matches `source` and `kind` with shell globs and `data` fields with
  regular expressions; actions are `allow`, `deny`, `log`, `pause` and `kill`; the first matching rule other than
  `log` wins and no match allows (`sandredu/shim/rules.py:1-18`, `:45-52`, `:71-80`). Decisions are made inline,
  before the crossing goes on. What each action does depends on the crossing:

| Crossing | `deny` | `kill` | `pause` | `log` |
|---|---|---|---|---|
| `api sandbox.claim` | claim refused | claim refused, no destroy | allowed, no pause | not recorded |
| `api exec.request` | not run, `rule.deny` | not run, sandbox destroyed | runs, then paused | `rule.match` |
| `api file.write`, `file.read` | refused | refused, no destroy | allowed, no pause | not recorded |
| `net egress.connect` | connection closed, `rule.deny` | closed, sandbox destroyed | allowed, no pause | not recorded |
| `guest` events | `rule.match` only (it already happened) | sandbox destroyed | sandbox paused | not recorded |

Code: `sandredu/shim/core.py:301-304`, `:401-407`, `:419-420`, `:429-433`, `:445-449`, `:211-219`,
`sandredu/shim/egress.py:310-316`. measured: rules on exec, egress hosts and guest process events, and verified chains
(RUNLOG 00:24, 01:30, 02:07). "Sandbox destroyed" ends the VM in the owner process, which then leaves
`<state_path>/sandboxes/.ended/<id>`; the agent's report hands it to the conductor, signed as reports are, and the
conductor deletes the sandbox as an API delete does once the owner process says destroyed (`Shim._end_itself`,
`AgentManager.ended_sandboxes`, `ConductorManager.sandbox_ended`). Before 30 Nov 2026 the sandbox stayed running in
the database, booked, until it expired.

## 9. Engines and confinement

The engine interface is `sandredu/engines/base.py:200-253`; third-party engines load through stevedore from
`sandredu.engines` (`setup.cfg`), the built-in ones directly by their module (`load_engine`,
`sandredu/engines/__init__.py`: a stevedore lookup cost each owner process 12 ms at start). The agent holds one instance per `[agent] engines` entry
for fingerprints and snapshot builds; each owner process builds its own from its config file
(`sandredu/agent/manager.py:155-156`, `sandredu/cmd/shim.py:71-78`). Only `resume` is on the warm path; `restore` runs
at warm fill or on the cold path; `build_snapshot` once per shape and host; `snapshot` serves user snapshots and fork
(decision D14, Firecracker only). Where each method is called, and how to write an engine: [contributor/engine-plugins.md](contributor/engine-plugins.md);
design notes and measured comparisons: [engines.md](engines.md).

- **Firecracker** (`sandredu/engines/firecracker.py`). Restore is `PUT /snapshot/load` with a `File` memory backend,
  `vsock_override`, `network_overrides` and `clock_realtime`; a snapshot taken in a nested VM lacks the realtime clock
  data, so the engine retries without it in a fresh process and jail and the guest claim sets the clock
  (`sandredu/engines/firecracker.py:319-369`).
  measured: that retry failed in a reused jail until it started from a clean one (RUNLOG 04:05 to 04:12). With
  `[firecracker] use_jailer = true` (false in code, true in Kolla's role: `sandredu/conf/__init__.py:198`,
  `kolla/ansible/roles/sandredu/defaults/main.yml:206-207`) each VM runs under the jailer: chroot
  `<chroot_base>/firecracker/<id>/root`, uid and gid 42500, the sandbox namespace, Firecracker's default seccomp
  filter, and with `cgroup_limits` a cgroup v2 below the vmm's with `cpu.max` = vCPUs and `memory.max` = guest memory
  plus 128 MiB (`sandredu/engines/firecracker.py:115-139`, `sandredu/conf/__init__.py:198-205`). measured in the VM:
  uid 42500, NoNewPrivs 1,
  Seccomp 2, `cpu.max` and `memory.max` as configured (RUNLOG 01:44).
- **Cloud Hypervisor** (`sandredu/engines/cloud_hypervisor.py`). REST calls `vm.create`, `vm.boot`, `vm.pause`,
  `vm.snapshot`, and `vm.restore` with `memory_restore_mode` (`CopyOnWrite` by default)
  (`sandredu/engines/cloud_hypervisor.py:183-281`, `:358-393`). It
  has no jailer; confinement is three options: Landlock limited to the clone's directory plus `/dev/net/tun` and
  `/sys/devices/virtual/net` for the TAP (`:220-224`, `:302-303`, `:314-330`); a per-VM cgroup with the same limits,
  entered before exec (`:113-131`, `:145-148`); and `setpriv` to the jailer's uid plus the KVM group with no
  capabilities and `no_new_privs`, the snapshot files staying root-owned and read-only to that group (`:139-142`,
  `:305-311`, `:345-356`). The options are off in code; Kolla's role turns all three on, the uid option following
  `sandredu_use_jailer` (`sandredu/conf/__init__.py:218-226`, `kolla/ansible/roles/sandredu/defaults/main.yml:210-212`).
  measured in the VM: uid 42500, CapEff 0, NoNewPrivs 1, the cgroup limits, and Landlock refusing a file outside the
  sandbox directory, at 40.6 ms median warm create to first command (RUNLOG 03:16 to 03:26, [report.md](report.md)).
- **Kernelless** (`sandredu/engines/kernelless.py:12-38`): a stub that declares capabilities and raises
  `Unsupported`; it needs an owner process in Rust ([engines.md](engines.md)).
- **Capabilities.** At `da77f2e` nothing outside the engines and a unit test read them. Since f717922 they say what
  each engine does, and the API refuses a template whose `vcpus` or `memory_mb` is above the engine's `max_vcpus` or
  `max_memory_mb` (400), and an engine no reporting host offers (`capabilities_of`, `sandredu/engines/__init__.py:33`;
  `API.template_create`; unit-tested).
- **Guest agent and cgroups.** The same guest agent serves both engines: PID 1 sets up the overlay root, mounts,
  hostname and loopback, and runs the vsock server on port 1024, restarting it if it dies; each exec gets its own
  session and the claim's environment (`guest/src/main.rs:33-52`, `:151-185`, `:378-449`). `sandredu-vmm` moves
  itself into a leaf `vmm`, enables `cpu`, `memory` and `pids` below it and creates `sandredu/`, where VMs get
  `sandredu/<vm id>`, in a container with a cgroup namespace of its own or under systemd with `Delegate=yes`; with
  `--vms-cgroup`, as in Kolla, the VMs are in `/sandredu/<vm id>` at the top of the host's tree instead, where a weight sets them
  against Nova's VMs ([placement.md](placement.md#novas-vms-first); `sandredu/cmd/vmm.py`, `sandredu/common/cgroups.py`). measured on the manual install: per-VM cgroups
  under `/sys/fs/cgroup/system.slice/sandredu-vmm.service/sandredu/<id>` (RUNLOG 05:28 to 05:30).

Template builds are confined like clones (measured, RUNLOG 06:54 and 06:59): Firecracker builds run under the
jailer, Cloud Hypervisor builds as uid 42500 without capabilities and with Landlock (rules for the TAP included);
builds get no cgroup limits because they run in the agent. A claim that asks for more than the template's 4 GiB
scratch disk grows it online: the VMM grows the device, the guest agent the filesystem (`grow_scratch`).

## 10. The decision seam

Every size, placement and warm-set decision goes through one object, so a provider can plug in its own model without
a second prediction path (decision D4). The interface is `DecisionSeam` with `size()`, `place()`, `warm_targets()`
and `observe()` (`sandredu/seam/base.py:82-100`), loaded from the stevedore namespace `sandredu.seam` by
`[seam] driver` (`sandredu/seam/__init__.py:10-29`, `setup.cfg:35-37`).

| Call | Where | Code |
|---|---|---|
| `size()` | the API on every create; the conductor for a cold create without a size | `sandredu/api/app.py:468-469`, `sandredu/conductor/manager.py:132` |
| `place()` | the scheduler, cold creates and warm fills; it may only order the hosts Placement returned | `sandredu/scheduler/scheduler.py:64-69` |
| `warm_targets()` | every warm plan; disabled hosts are removed afterwards | `sandredu/conductor/manager.py:563-568` |
| `observe()` | after creates and deletes | `sandredu/conductor/manager.py:187`, `:230`, `:341` |

- **`default`** (`sandredu/seam/default.py`): size from the request, else the template, else `[seam]` defaults;
  the hosts where the sandbox gets its CPU first, and the most free memory between equal ones: the whole order is in
  [placement.md](placement.md#where-a-sandbox-gets-its-cpu); the warm targets of section 4.3.
- **`remote`** (`sandredu/seam/remote.py`): a model service decides over HTTP within sandredu's latency budget. `size()`
  applies a policy fetched every 30 s in the background and never waits for the network; `place()` and `warm_targets()` ask
  with 200 ms and 2 s timeouts and fall back to the default; `observe()` posts batches from a bounded queue; its order is
  taken as it is, also for creates of the same moment; requests are HMAC-signed like the data path
  (`sandredu/seam/remote.py:1-19`, `:42-50`, `:109-179`). Unit-tested against a fake model service ([report.md](report.md)
  section 1). How redu's model plugs in: redu.md.

## 11. Failure handling and recovery

| Event | What the code does | Evidence |
|---|---|---|
| `sandredu-agent` restarts | Owner processes keep running under `sandredu-vmm`. At start the agent asks each one for its status, destroys those that do not answer, removes namespaces, OVS ports and Neutron ports of sandboxes that are not live, adopts pool ports and collects engine leftovers (`sandredu/agent/manager.py:742-778`, `sandredu/agent/network.py:805-841`). Control sockets are re-attached on first use (`sandredu/agent/shims.py:131-141`). | measured: a running sandbox survived and startup re-attached 13 live sandboxes (RUNLOG 01:22) |
| A sandbox created before an agent restart is deleted after it | The agent keeps port ids in memory; when it no longer knows a sandbox's port, the cleanup finds it in Neutron by the sandbox id it carries as `device_id` (`NetworkManager.cleanup`, `sandredu/agent/network.py`). | unit test (commit `91e6e2a`) |
| A host's maintenance: its sandboxes saved, then the vmm recreated or the host rebooted (decision D20) | Each owner process writes its sandbox to the host's disk (`Shim.save`: the VM as a suspend writes it, and `saved.json`) and ends; the agent reports saved sandboxes live, never destroys them at its start, and starts no new sandbox on the host. Once the vmm that answers is another than the save's (pid, start time, boot id), the agent restores each one with a new owner process (`AgentManager.restore_sandboxes`, `Shim.restore_saved`), after a reboot first making its network again on its own Neutron port (`NetworkManager.replug`) | unit tests `tests/unit/test_save_restore.py`; measured live with Firecracker, the vmm and owner processes on one PC, the network a stand-in (`tools/check_save_restore.py`, RUNLOG 2026-12-01); not under Kolla |
| `sandredu-vmm` restarts or stops without a save | Every owner process and VM on the host ends with it. The agent's next report finds control sockets that no longer answer and cleans each sandbox up (`sandredu/agent/manager.py:678-682`, `sandredu/agent/shims.py:276-296`); after two reports in a row that do not list them, the conductor deletes vanished warm VMs, marks running, paused or suspended ones `error` and drops their allocations (`ConductorManager.report_host`); the planner refills. Firecracker jails go with the engine GC. | measured: dead warm VMs cleaned up and refilled 16 s after the agent restart (RUNLOG 01:35 to 01:44); 75 stale jails removed (RUNLOG 04:16); a vmm restart in Kolla takes 0.4 s since its SIGTERM fix, 60 s before (RUNLOG 05:31 to 05:34) |
| One owner process dies | `sandredu-vmm` reports it as exited and the agent cleans up; the conductor marks the row as above. The VMM runs in its own session, so the cleanup asks the vmm to kill it (`kill_vmms`, `sandredu/vmm/server.py`) and keeps the event log (`ShimSupervisor.destroy`, `sandredu/agent/shims.py`). | measured: the VMM was gone 4 s after its owner process was killed (RUNLOG 08:07) |
| `sandredu-conductor` is down | Warm creates still work, since the API claims and calls the agent itself; cold creates and deletes are RPC calls that end in 504. With several conductors (one per controller in Kolla), each periodic task has a database lease; another conductor takes it three passes after the holder stops (`run_if_leader`, `sandredu/conductor/manager.py`; migration `0003_leases`). The seam's claim counters and the warm-build pauses are in memory and start empty. | lease: unit tests and measured in the VM (RUNLOG 07:00 to 07:07); the takeover itself: unit test |
| RabbitMQ is unreachable | With the data path on, claim, exec, files, actions and events use HTTP; creates (the `post_claim` cast, the cold path), deletes, warm fills and agent reports need RabbitMQ (`sandredu/conductor/rpcapi.py`, `sandredu/agent/rpcapi.py`). | inferred; not run |
| A host's agent stops reporting | After `[conductor] host_down_after_s` (60 s) the scheduler and the warm planner skip it (`host_is_up`, `sandredu/common/hoststate.py`); its warm VM rows stay, so their processes are not orphaned when it returns. `GET /v1/metrics` shows `sandredu_host_up`. Once a 5 s status call to the agent fails too, calls to its sandboxes answer 503, a claim of one of its warm VMs fails at once and goes cold, and deletes finish without it; an agent that answers keeps being called (`AgentAPI._check_up`). | unit tests (790a22a, 2ef7594, 379c26f) |
| A sandbox is deleted while its VM starts (a cold build, a warm fill) | The agent defers the destroy to the end of the start, a cold build's claim included, then cleans up, also when the start failed; the start answers `SandboxDestroyed` (409); a cold build's row stays deleted, also when the delete comes after the agent answered and before the conductor wrote `running` (`AgentManager.destroy`, `_start`; `ConductorManager.create_sandbox`). | unit tests (a2aa75c, 7a232b5, the sixth review's fixes) |
| A cleanup on the host fails (the vmm or Neutron did not answer) | It is recorded as failed: a start of that id is refused, a destroy waiting for it runs it again and its caller sees the error, and the report loop tries it again once a minute for an hour, with the port id kept; a cleanup counts as failed when the vmm could not be reached to stop the VMMs a dead owner process left, or Neutron to find the port of a sandbox from before an agent restart. Port deletes off the delete's path that fail are tried again the same way by the network part. The report loop's cleanups run four at a time on daemon threads, so a slow one holds neither the report nor a stopping agent (`AgentManager._run_cleanup`, `destroy`, `_cleanup_in_background`, `_retry_failed_cleanups`, `NetworkManager.retry_failed_deletes`). | unit tests (the sixth and seventh reviews' fixes) |
| A pool port was deleted in Neutron while pooled | After 2 s without `ovn-installed` the agent asks Neutron; a port that is gone is unplugged and replaced (`NetworkManager.prepare`). Seen 11 times in the 2025.1 soak before the cause was fixed (RUNLOG 13:26). | unit test (6ff1566) |
| A delete happened while the agent was down, or the database was restored | On every report the conductor asks the host to destroy sandboxes it runs that the database has deleted or never had (`report_host`, `sandredu/conductor/manager.py`). | measured: destroyed 18 s after its row was marked deleted (RUNLOG 07:07) |
| Placement lost a sandbox's allocation (`nova-manage placement audit --delete`), or a failed create left one | Each reconcile compares what every host's sandredu provider holds with the database: missing allocations of live sandboxes come back, allocations of deleted ones go (`_heal_allocations`). | measured: restored 39 s after a delete, same resources, project and user (RUNLOG 07:17) |
| A warm claim fails | Row `error`, then the conductor's delete (synchronous, so the cold path finds its room; in the background when the agent is down or timed out) and the cold path (`API.sandbox_create`). | unit tests |
| A warm claim asks for more disk than its host has | The larger disk is booked in Placement before the agent grows it (`grow_disk_allocation`, `sandredu/conductor/manager.py`); when it does not fit, the VM goes back to the warm set (`sandbox_unclaim`) and the create takes the cold path, which looks at every host. When Placement times out the create answers 503 and the growth is taken back by the generation its write was sent at, while the same claim still holds the VM: the old size goes back if the write landed, and is written at that generation if it has not, so a late write fails (`take_back_allocations`). | unit tests `test_a_warm_claim_books_a_bigger_disk_in_placement_first`, `test_a_disk_growth_whose_write_timed_out_answers_503_and_puts_the_old_size_back` |
| A delete or a `kill` rule interrupts a running exec or file call | The destroy records its reason first, and the interrupted call answers 409 naming it instead of a 500 (`sandredu/shim/core.py:375-387`, `:580`). | unit tests (commits `fccac86`, `fc83efe`) |
| A warm fill or a cold build fails | Fill: the agent cleans up and casts `warm_failed`; the conductor drops the allocation and the row and pauses that target with exponential backoff. Build: bounded by the time the API still waits; on failure row `error` with the fault, allocation deleted, and the agent is asked to destroy what the build produced. | unit tests (commits `ca48416`, `7e7881b`) |
| A build hangs, or an API request fails after the agent claimed its VM | `building` rows older than `[conductor] build_timeout` (600 s) and `claiming` rows older than the API's timeouts plus 120 s (240 s by default) are deleted (`ConductorManager.reconcile`). | unit tests `test_reconciler_removes_stuck_builds`, `test_reconciler_removes_abandoned_claims_sooner_than_builds` |
| A conductor stops in the middle of a delete (restart, crash) | The row stays `deleting` with its Placement allocation; reconcile finishes deletes that began more than `[conductor] delete_timeout` (300 s) ago: agent destroy again, allocation removed, row `deleted`, one `delete.end` (`sandredu/conductor/manager.py:307-344`, `:672-684`). | measured: four rows left `deleting` by a redeploy held 2 GiB of Placement memory until a burst of 10 found no room (RUNLOG 08:20); unit tests `test_reconcile_finishes_deletes_a_conductor_left_half_done`, `test_a_delete_finished_twice_notifies_once` |
| A conductor stops after taking a warm claim's post-claim work (moving the allocation to the owner, `create.end`) | The take is a compare-and-set on `post_claim_at` (migration 0006), so no other conductor runs it meanwhile; the mark in `decision`, written last, says it finished. The reconciler takes over a take older than 15 minutes without that mark, again with a compare-and-set (`ConductorManager.post_claim`, `POST_CLAIM_STALE_S`). A conductor that stopped after sending `create.end` and before writing the mark makes that one claim's `create.end` go out twice. | unit tests `test_a_post_claim_left_unfinished_by_a_stopped_conductor_is_done_by_the_reconciler`, `test_two_takeovers_of_a_stale_post_claim_send_one_create_end` |
| A host reboots | Kolla's containers come back, the agent's startup GC runs and the planner refills. | measured: after the test VM's reboot, once its hosts file and OVN state were fixed, sandredu was back at 4 warm VMs (RUNLOG 04:47 to 05:04) |
| Owner-process code is upgraded | New code reaches a host only when `sandredu-vmm` is recreated, which ends its owner processes: save the host's sandboxes first and the agent restores them under the new code (row above; D20 answers Q11). Owner processes from before D20 cannot be saved: drain those hosts (`PATCH /v1/hosts/<name>`). | measured (RUNLOG 02:50 to 02:59); save and restore: row above |

Timeouts: the API waits 60 s for a cold create (`[api] create_timeout`) and sends that deadline, so the conductor
gives the agent's build only the time left; other RPC calls wait
`[api] rpc_timeout`, 60 s, deletes 120 s (`sandredu/common/rpc.py:95-101`, `sandredu/conductor/rpcapi.py:27-28`); a
data path connect waits 2 s before RPC; an owner process gets 30 s to come up, a guest 10 s, a VMM API 10 s, a
template boot 60 s and each warm-up command 120 s (`sandredu/agent/shims.py`, `sandredu/shim/core.py`,
`sandredu/engines/firecracker.py`, `sandredu/agent/templates.py`).

## 12. State

**Database** (`sandredu/db/models.py`, Alembic migrations in `sandredu/db/migration/versions/`):

| Table | Holds | Notes |
|---|---|---|
| `templates` | engine, Glance image ids or `local_path`, boot args, warm-up, default size, visibility, status, `extra` | unique `(project_id, name)`; delete is soft (`sandredu/db/models.py:19-40`) |
| `hosts` | engines, fingerprints, both provider UUIDs, capacity, snapshot names, `data_url`, `disabled`, `last_seen` | written by the agents' reports through the conductor (`sandredu/db/models.py:43-59`, `sandredu/db/api.py:212-223`) |
| `sandboxes` | one row per sandbox and per warm VM: owner, template, engine, host, size, status, network, port, IP, timeout and expiry, metadata, the seam's decision, fault, timings | statuses `warm`, `building`, `claiming`, `running`, `paused`, `suspended`, `deleting`, `deleted`, `error`; index for the warm claim (`sandredu/db/models.py:62-95`) |

Ownership changes are compare-and-set updates (`sandredu/db/api.py:319-341`).

**Host** (`[DEFAULT] state_path`, default `/var/lib/sandredu`; local disk by design, decision P5):

```
images/<Glance image id>/rootfs.ext4 or vmlinux   one copy per image, shared by templates
images/scratch-4096M.ext4                         empty scratch disk
snapshots/<key>/                                  snapshot.json, template_id, last_used, the engine's files
snapshots/<key>.building/                         a build in progress (or a dead one, collected)
sandboxes/<sandbox id>/                           shim.sock, events.jsonl (events.jsonl.idx past 1 MiB), the clone's
                                                  disks and VMM sockets; suspended/ while suspended or saved;
                                                  saved.json and saved-agent.json while saved (D20); events.parts/
                                                  for a sandbox with no end (P39)
sandboxes/<sandbox id>.shim.json                  owner process config written by the agent
sandboxes/<sandbox id>.shim.log                   owner process output (kept when not empty)
sandboxes/archive/<UTC day>/<id>.events.jsonl    archived event log of a destroyed sandbox (since efe1de4)
sandboxes/archive-long/<UTC day>/<id>.events.jsonl  the same for [agent] long_retention_projects, in full
sandboxes/archive-long/<UTC day>/<id>.summary.jsonl its summary, after long_retention_full_days
jail/firecracker/<vm id>/root/                    Firecracker jails ([firecracker] chroot_base)
vmm.sock                                          sandredu-vmm control socket ([agent] vmm_socket)
```

Code: `sandredu/agent/templates.py:29-39`, `:45-68`, `:88-130`, `sandredu/agent/shims.py:69-85`,
`sandredu/shim/core.py:587-594`, `sandredu/engines/firecracker.py:115-117`, `sandredu/conf/__init__.py:104`, `:201`.
Outside the state directory: namespaces `sbx-*` and `sbt-*`, OVS interfaces with `external_ids:sandredu=1`, and
cgroups `/sandredu/<vm id>` or `<vmm cgroup>/sandredu/<vm id>` (`sandredu/agent/network.py:518-573`, `:654`,
`sandredu/common/cgroups.py:40-42`).

**Placement**: the child provider per host and one `SANDBOX` consumer per sandbox, warm VMs included (section 5).
**Neutron**: one port per sandbox and warm VM (`device_owner sandredu:sandbox`) and the pool ports
(`sandredu:pool`) (section 6). **Memory only**: the API's template, sandbox-host, data-path-URL and quota-limit caches,
the agent's map of Neutron port ids, and the conductor's warm-build pauses
(`sandredu/api/app.py:282-293`, `sandredu/common/hoststate.py:14-15`, `sandredu/common/quota.py:62`,
`sandredu/agent/manager.py:166`, `sandredu/conductor/manager.py:52-54`).

## 13. Configuration and deployment

All services but the vmm read one oslo.config file, `/etc/sandredu/sandredu.conf` (the WSGI module takes
`SANDREDU_CONFIG`), with sandredu's groups (`[api]`, `[conductor]`, `[agent]`, `[firecracker]`, `[cloud_hypervisor]`,
`[placement]`, `[neutron]`, `[glance]`, `[seam]`, `[seam_remote]`, `[data_path]`, `[quota]`) plus the standard oslo and
keystoneauth groups (`sandredu/conf/__init__.py:336-388`, `sandredu/wsgi/api.py:15-26`). Every option is in
[sandredu.conf.sample](../etc/sandredu/sandredu.conf.sample) (generated by `oslo-config-generator`), every policy in
[policy.yaml.sample](../etc/sandredu/policy.yaml.sample). `sandredu-manage` runs the database sync and operator
helpers (`sandredu/cmd/manage.py:117-185`); `openstack sandbox ...` comes from the client plugin (`setup.cfg:38-56`).
`sandredu-vmm` takes its socket, its log directory and the VMs' cgroup on its command line or from its environment, and owner processes get their engine options
from the JSON file the agent writes (`sandredu/cmd/vmm.py:45-53`, `sandredu/agent/shims.py:79-85`).

| Process | Kolla-Ansible container | systemd unit (manual install) |
|---|---|---|
| `sandredu-api` | `sandredu_api`, uWSGI through `service-uwsgi-config`, `sandredu_api_threads` 8 and a database pool of the same size | `sandredu-api.service` with [sandredu-api-uwsgi.ini](../etc/sandredu/sandredu-api-uwsgi.ini) |
| `sandredu-conductor` | `sandredu_conductor` | `sandredu-conductor.service` |
| `sandredu-agent` | `sandredu_agent`, privileged, `/dev`, `/run/netns`, `/run/openvswitch` and the state directory mounted | `sandredu-agent.service`, root, `KillMode=process` |
| `sandredu-vmm` | `sandredu_vmm`, privileged, the agent's image, the host's cgroup namespace, no `sandredu.conf`, so a reconfigure never restarts it | `sandredu-vmm.service`, root, `Delegate=yes`, `KillMode=control-group` |

Code: `kolla/ansible/roles/sandredu/defaults/main.yml:2-62`, `:135-160`, `:176-179`,
`kolla/ansible/roles/sandredu/tasks/config.yml:64-86`, `etc/systemd/sandredu-agent.service:8-12`,
`etc/systemd/sandredu-vmm.service:6-12`. Kolla's inventory puts the API and the conductor on every control host and
the agent and vmm on every compute host (`kolla/ansible/inventory-snippet.ini:3-13`). At `da77f2e` the conductor's
warm planning and reconciliation loops had no leader election (`sandredu/conductor/manager.py:315-326`). Since
c97f98d each pass first takes a lease row in the database, so one conductor at a time runs each periodic task and
another takes over after three missed passes (`run_if_leader`, `lease_acquire`; unit-tested). inferred: running two
conductors would show it; not done yet. Install guides: [install/README.md](install/README.md) (which
path to pick), [install/kolla.md](install/kolla.md), [install/manual.md](install/manual.md); Kolla design notes:
[kolla.md](kolla.md); day-to-day operation: [admin/operator-guide.md](admin/operator-guide.md).

Operations: `sandredu-status upgrade check` (oslo.upgradecheck), `sandredu-manage db sync|version|stamp|purge`,
`host list|disable|enable|delete`, `events verify`; `GET /healthcheck` (no token) and `GET /v1/metrics`
(Prometheus text, admin); openstacksdk support in `sandredu.sdk`.

## 14. Not built

- Fork and user snapshots exist since decision D14 (2026-11-18) on Firecracker only; Cloud Hypervisor and QEMU have
  no `snapshot()` of a running VM yet ([engine-plugins.md](contributor/engine-plugins.md) section 16).
- The kernelless engine (stub), capability-based refusals beyond engine and size checks, and warm sets of booted
  VMs for engines without snapshots (section 9).
- The `partition` and `dedicated` modes have their slice and allocations are healed, but neither mode has run on a
  real host (section 5).
- Template builds from an OCI image inside the service, and Glance image signature checks (downloads are checked
  against Glance's hash; section 4.1).
- In-guest file events (`guest/src/events.rs:1-3`); owner processes that outlive `sandredu-vmm` (Q11); a run on more
  than one host ([report.md](report.md) section 3).

## 15. Further reading

Every document is listed in [docs/README.md](README.md). The design notes behind this page: [placement.md](placement.md),
[network.md](network.md), [keystone.md](keystone.md), [glance.md](glance.md), [engines.md](engines.md),
[kolla.md](kolla.md), redu.md. The API: [reference/api.md](reference/api.md). The evidence:
[report.md](report.md), RUNLOG and [measurements/](measurements/).

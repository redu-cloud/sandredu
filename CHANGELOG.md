# Changelog

All notable changes to sandredu. Measured numbers come from the single-node test cloud (OpenStack 2026.2 by
Kolla-Ansible in a 4-vCPU libvirt VM on a desktop) unless an entry says otherwise; how each was measured is in
RUNLOG.md and [docs/report.md](docs/report.md).

## Unreleased

### Nova's VMs first on a host's CPUs, and sandboxes use all they leave (on in the Kolla role)
- A host's sandboxes had one fixed cap together, so several that worked at once were slow on an idle host too. Now their VMs
  run in a cgroup of their own beside Nova's, with a weight of 10 against 100 (`[agent] sandboxes_cpu_weight`, `sandredu-vmm
  --vms-cgroup`): a CPU nothing else wants is theirs, and where one of their threads and one of a VM of Nova's want the same
  CPU, the VM's gets up to ten parts of eleven. With 0 they get only what nothing else wants (`cpu.idle`). With eight real
  microVMs at work at once each piece of work took 21 to 42 % less time than under a cap of half the host's CPUs, and one
  alone at most 5 % longer; light work of two or four that the cap did not hold back took up to 14 % longer in the middle of
  five runs, which differ by as much. Of Nova's VMs those that are half busy get less done while four or more sandboxes work:
  71 to 75 % of the same alone, under the cap 76 to 84; light ones lose nothing by it, and those that always want a CPU gain.
  Starts of sandboxes give way too: beside VMs that want every CPU, and beside two that are half busy, one takes about twice
  as long as under the cap (1.8 to 2.5 times, measured on a busy desktop).
- What a host does not have no weight can give: four or five sandboxes of 2 vCPUs at work fill one of 8 to 12 threads. More
  at work at once need more hosts, which the next entry is about.
- `sandredu_host_cpu_gives_way` in `/metrics` and the alert `SandreduSandboxesDoNotGiveWay`, for a host where neither the
  weight nor a cap is in effect; the agent logs a warning there.
- The Kolla role gives `sandredu_vmm` the host's cgroup namespace and `/sys/fs/cgroup` for it, as `nova_libvirt` has them
  (`sandredu_vms_cgroup`; empty: as before). A deploy recreates that container, as every new image does: save or drain the
  host's sandboxes first.
- `[agent] sandboxes_cpu_share` stays, for hosts without that cgroup. Where it is set, the cap still holds: check
  `capacity.sandboxes_cpu_weight` in `GET /v1/hosts` on every host, then take it away. docs/placement.md, "Nova's VMs first".

### A sandbox goes where it gets its CPU (`[seam] place_by_cpu`, on by default)
- Sandboxes book no CPU, so by free memory alone they piled up on one host and slowed each other down while others had
  nothing to do. A new sandbox now goes to a host where it gets all the CPU it asks for: of those to one that has its
  template ready while every thread at work there has a core of its own, else to the least busy one (the first start of a
  template on a further host takes seconds, once); free memory decides between equal ones. A sandbox made from a snapshot
  chooses so between the snapshot's own host and those with a copy (`[snapshots] copies`); hosts that copy its whole disk for
  each start, since their disks share no blocks, come after the others. When every host is full they spread by how many share
  each.
- Starts of the same moment see each other, creates and claims of warm VMs alike: eight at once from one snapshot start four
  and four on two equal hosts. A create writes its row with the host's row locked before it books, so Placement is asked and
  booked once as before; a claim counts and chooses in its own transaction. The database part of a create takes 9 ms instead
  of 5 (alone), 16 instead of 6 (the middle one of 8 at once), 37 instead of 7 (24) and 147 instead of 16 (100); a claim 7,
  13 and 24 instead of 6, 6 and 10 (four equal hosts, MariaDB, 0.4 ms put in for each round trip and 3 ms for each commit).
- Warm VMs are where the CPU is. The next one of a set that grows with demand (`[seam] warm_max_per_template`) is made on the
  host where the next sandbox should run, no longer on the first by name, where sandboxes made one after the other all ran.
  One on a host that lacks the CPU is left there while the sandbox can start on another that has it and has its template
  ready (`cold_reason` `busy_host`); when there is no such host, or that start fails, the sandbox takes it after all. Started
  cold, a sandbox has no direct command endpoint (docs/direct.md). Starts from a snapshot and with volumes, which no warm VM
  can serve, no longer make sets grow.
- `capacity.cpu` in `GET /v1/hosts` (threads, busy, what the sandboxes use, how much of the time one of them waited for a
  CPU), `sandredu_host_cpu` and `sandredu_host_cpu_waiting` in `/metrics`, the alerts `SandreduSandboxesWaitForCpu` and
  `SandreduHostDoesNotSayItsCpu`.
- It begins once every host that is up says what its CPUs do (its agent and its sandredu-vmm run this version); until then,
  and with `sandredu_place_by_cpu: "no"` in the Kolla role, the order is the old one. docs/placement.md, "Where a sandbox
  gets its CPU".

### Many background commands followed at once
- A long poll of a background command that finds all of the project's `[api] max_execs_per_project` slots taken answers after
  `[api] exec_slot_wait_ms` with what there is, as at the end of any wait, where it got 429 before: with eight followed at
  once some polls were refused, and the client paused for seconds each time. Starting a background
  command needs no slot any more. More polls than may wait for a slot still get 429, and so does an exec that is waited for.

### An administrator names the host of a sandbox
- `host` in a create, in a start from a snapshot and in a fork, and `openstack sandbox create --host`: the sandbox starts on
  that host or nowhere, also while the host is disabled. So a host is tried before it takes anybody's sandboxes, where all
  the others had to be disabled for it, and a snapshot is started where a copy of it is. For admins only (new policy
  `sandredu:sandbox:create:host`). docs/admin/operator-guide.md, section 3.

### The CLI's terminal says why it was refused
- A message that came in one packet with the server's answer to the websocket's upgrade was read only with the next one, or
  lost: "too many terminals" showed as "connection lost". The CLI reads it now.

### Cheaper system calls in sandboxes (off by default)
- `[firecracker] guest_boot_args`: added to the kernel command line of every template's VM. With `mitigations=off
  spectre_v2=retpoline` a sandbox's kernel no longer guards itself against CPU faults at every system call, which protects
  little where every command runs as root: a million small reads took 47 % less time on an AMD desktop, 1,000 processes 31 %
  less CPU, compiling and hashing the same. What it gives up, and what is not measured: docs/admin/operator-guide.md,
  "Cheaper system calls in sandboxes".

### Snapshots that start on any host (both options off by default)
- `[firecracker] cpu_template`: the sandboxes of every host get one CPU, what all of the hosts have. `sandredu-manage cpu
  show` prints what a host can give, `sandredu-manage cpu common` makes the template of all of them. A host that lacks
  something of it says so and keeps its own CPU. The guest's clock is kvm-clock then, right on every host, and a template
  whose guest measured its timer wrong at boot (a busy host) is booted again. A change builds
  the templates' snapshots anew, and replaces the warm VMs built for the CPU before; snapshots taken before start on their
  own host, as before.
- `[snapshots] copies`: each user snapshot is copied to that many other hosts in the background (`copy_mb_s`,
  `copy_keep_free_percent`), over TLS with a certificate each agent makes for itself, tried there once; hosts whose disks
  share blocks get them before the others. Sandboxes start on the snapshot's own host or on one with a copy, wherever they
  get their CPU (above). No start waits for a copy. Deletes remove every copy, `size_bytes` stays the snapshot's,
  `sandredu-manage host delete` keeps the snapshots that have a copy.
- Snapshots from before `cpu_template`, and every snapshot taken of a sandbox that started from one of them, keep their own
  host's CPU: they start there only and never get a copy. Take them anew from a sandbox made of a template.
- Migration `0018_snapshot_copies` (one new table, one index on `sandboxes`). `sandredu-manage db stamp REVISION`, for going
  back to a release that does not know it (docs/snapshots-any-host.md, "Going back"). `capacity.snapshot_copies` in `GET
  /v1/hosts`; `copies` for admins in `GET /v1/snapshots/{id}`.
- Firecracker patch 0002 (`firecracker/README.md`): a restore on a host that cannot scale the TSC, or whose KVM has fewer
  registers, and elastic sandboxes' memory region where a 39-bit CPU reaches it. The version it reports is the same.
- Kolla role: `sandredu_cpu_template`, `sandredu_snapshot_copies`, `sandredu_snapshot_copy_mb_s`,
  `sandredu_snapshot_copy_keep_free_percent`. Every agent and conductor has to run this version before they are turned on.
- docs/snapshots-any-host.md.

### Sandboxes' disks share their snapshot's blocks where the filesystem can
- A start from a snapshot (or a template), and a snapshot of a running sandbox, make the disk with the kernel's
  `FICLONE` on XFS and btrfs: no data is copied, whatever its size. On ext4, and wherever the kernel says no, the full
  copy as before. Same API, same files, same snapshot size on disk: the blocks of zeros a shared copy
  has are given back once the sandbox goes on. A running sandbox's written data is brought to the disk before it is
  paused for its snapshot, so the pause does not wait for it. A file in the place of a copy is replaced, never written
  into, and a copy onto its own source is refused.
- `capacity.shared_disks` in `GET /v1/hosts` (true, false, null: could not be tried), and one WARNING at an agent's start
  when it is false.
- For hosts on ext4: `sandredu_state_volume_gb` in the Kolla role (0, off) makes a volume for the state directory on a new
  host, one file on its own disk with XFS in it; `sandredu-state-volume` (installed by the role) does the same for a host
  with sandboxes, its VMs saved first (`migrate`), and goes back (`undo`). docs/admin/shared-disks.md.
- Measured in a VM with its disk held to 120 MB/s, eight starts in a row from one snapshot: about 26 s and 3,290 MiB
  written before, 0.6 to 2.1 s and 34 to 44 MiB after (two runs of each).

### Sandboxes without a vCPU booking, and one CPU cap per host (4 Dec 2026, decision D24, both off by default)
- `[placement] book_vcpus` (conductors, `true`): `false` makes shared-mode sandboxes book `MEMORY_MB` on Nova's
  compute node and their disk and slot, and no `VCPU`, in creates, warm VMs, resizes, suspends, resumes and restored
  allocations, so they leave the node's vCPUs to Nova's VMs. The reconcile rewrites bookings made before a change of
  it (either way), each at the consumer generation it read, and then writes nothing. Partition and dedicated modes
  keep `CUSTOM_SANDREDU_VCPU`. With the default it makes one more Placement read per shared host and pass.
- `[agent] sandboxes_cpu_share` (agents, `0`: no cap): all of a host's sandboxes together at most that share of its
  CPU threads, never less than one CPU: the agent sends it to sandredu-vmm at every report (new vmm op `cpu_cap`), which
  writes it as the `cpu.max` of the VMs' parent cgroup when it changes; `GET /v1/hosts` shows it in effect as
  `capacity.sandboxes_cpu_max`. A vmm from before the op is logged once.
- Upgrade order: every API, conductor and agent (with its vmm) first, then the share on the agents, then
  `book_vcpus = false` on every conductor: a conductor from before refuses resizes of sandboxes booked without `VCPU`
  (docs/placement.md, section "No vCPU booking").

### Warm VMs already on a project's own network (2 Dec 2026, `[seam] warm_on_networks`, off by default)
- While a project has a live sandbox on a network of its own and creates there, the warm planning keeps warm VMs of
  the template, size and security groups it creates there most often already plugged into that network, their ports
  in that project (`[seam] warm_per_network`, 2 per set, at most `[seam] warm_network_max_per_host`, 4, on a host,
  at most `[seam] warm_network_max_per_project`, 4, for one project, only at the template's own size, only on hosts
  whose agents report `warm_on_networks`). A create there with that template, size and groups claims one
  with no move and no port create; the decision says `"preplugged": true`, the timings `preplugged`. Another project,
  other groups or a create on the sandbox network never gets one: the claim's SELECT (migration 0017:
  `sandboxes.warm_project_id`, `warm_groups`, index `sandboxes_warm_net_idx`) and the agent, which hands such a VM only
  to a claim of its project that asks for it (`AgentManager._hand_over`; after an agent restart, by a mark beside the
  VM) and never moves one onto another network. The sets go when the project's last live
  sandbox on the network ends (the next planning pass, which that delete starts), and with the option off. Unclaimed
  VMs are never billed (docs/redu.md). docs/warm-networks.md section 11.
- `[api] caller_check_cache_s` (0, off): an API process keeps, per project, Neutron's answers that found the network
  and the security groups (by id) a create named, so a create on a network of the caller's no longer asks Neutron
  about them every time (never an admin's answers); a network or group made unusable since passes those checks for up
  to that long.
- Upgrade order: agents, then APIs and conductors, then the option; turn it off and wait one planning pass before
  rolling any of them back.

### A no-end sandbox's live log: 30 days in full, then summaries (1 Dec 2026, P39)
- The conductor names each host's sandboxes with no end once an hour; their live event log is closed into a part at
  each UTC day, a part older than `[agent] no_end_log_full_days` (30) is replaced by one summary record (hourly counts,
  sizes and durations, no content), and summaries older than `[agent] no_end_log_days` (730; 0 never) are merged into
  one trimmed record. The hash chain checks whole across them; reads by `since` stay in order. Sandboxes with an end
  keep one whole log. Owner processes from before refuse the naming, and their logs stay whole. Each aging run names
  the hashes of the records it is about to write in a `log.parts_aged` record first, so the check also fails a
  summary edited and hashed again. A rollback to a
  release before it reads and archives only `events.jsonl`: the earlier days stay in `events.parts/` and are deleted
  with a sandbox deleted while rolled back.

### Sandboxes with no end, kept through a host's maintenance (1 Dec 2026, decision D20)
- **No end.** `[api] max_lifetime_days = 0` is no cap (0 to 24855; 365 stays the default). A create may then ask for
  no end with `"timeout_s": 0`: `expires_at` null and `timeout_s` 0 in reads, never deleted by the reconciler. An extend
  with `timeout_s` 0 takes a sandbox's end away; an extend of a sandbox with no end changes nothing. With a cap, 0
  answers 400 as before. Without a cap a lifetime may be up to 2147483647 s. An API from before answers 400 to 0; a
  conductor from before gives a cold create the default lifetime, which the new API takes away again.
- **Save and restore.** `POST /v1/hosts/{name}/action {"action": "save"}` (admin; the host disabled first) writes
  every claimed sandbox on the host to its disk, as a suspend does, plus its owner process's state in `saved.json`
  (owner, rules, settings, secrets with their CA's key, SSH host keys, background commands, usage and byte counts),
  ends the owner processes, and starts no new sandbox on the host. After the host's `sandredu_vmm` is recreated (an
  image change) or the host rebooted, the agent restores them at its start or from its report loop (only under another
  vmm than the save's), with the same id, port, address, secrets and event log; after a reboot it first makes each
  sandbox's network again on its own Neutron port. Running ones carry on, paused ones are paused, suspended ones stay
  suspended; the time saved counts as paused and suspended. `{"action": "restore", "force": true}` restores under the
  same vmm. CLI: `openstack sandbox host save | restore`. While saved, calls answer 503 with code `saved`;
  `GET /v1/hosts` shows `saved_sandboxes` and `maintenance`. Not kept: open connections through the egress proxy,
  terminals and SSH sessions, the output of background commands (status `lost`; the commands run on); a sandbox with
  a volume attached is not saved. Owner processes from before this release cannot be saved: the first rollout of it
  ends their sandboxes as before.
- **The secrets CA renewed.** Every 30 days (once 370 or fewer of its 400 days are left) the CA's certificate is made
  again with the same key and written into the guest; programs that loaded the one before keep trusting it.
- **The event log in bounded parts.** A log past 1 MiB gets `events.jsonl.idx` beside it (a line per MiB): an events
  call reads from where the caller is, and an owner process that opens the log again reads its index and last line,
  never the whole log; a last line never finished is cut off (`log.tail_dropped`). The index moves with the log to the
  archive and the long retention.
- Upgrade notes: set `[api] max_lifetime_days = 0` only once every API runs this release. From this release on, save a
  host's sandboxes before each `sandredu_vmm` change or planned reboot instead of draining it (operator guide, section
  3); this release's own rollout cannot save the sandboxes running before it.

### A rule's `kill` deletes the sandbox (30 Nov 2026)
- A sandbox a rule's `kill` ends (exec, terminal or SSH open, egress, guest events) is deleted as
  `DELETE /v1/sandboxes/{id}` does, at the host agent's next report (`[agent] report_interval`, 10 s by default; 30 s
  later when the first ask could not be served; at most 2 a second per host, in bursts of 10): status `deleted`, its
  vCPUs, memory and slot unbooked, `delete.end` sent. Callers see it gone (404) where they saw it `running` and calls
  answered 409: before, its VM ended but the sandbox stayed booked until it expired, up to 30 days. The owner process
  leaves `<state_path>/sandboxes/.ended/<id>`, the agent hands it to the conductor signed, and the conductor deletes
  the sandbox once the owner process says destroyed. A conductor from before drops the request (an error in its log
  every 30 s while it waits), and owner processes started before the upgrade never write one (with Kolla the vmm is
  recreated with the agent's image); either way the sandbox is deleted when it expires, as before. An agent restart,
  or the owner process dying, between the kill and the delete leaves the sandbox `error` and unbooked until it
  expires, as for any owner process that dies.

### Event logs of listed projects kept longer, then without content (30 Nov 2026)
- `[agent] long_retention_projects` (empty by default: nothing changes), `long_retention_full_days` (30) and
  `long_retention_days` (730), for redu's paid sandboxes (docs/decisions.md D16 and P33; operator guide, section 8).
  A listed project's destroyed sandbox has its event log moved by the agent to
  `<state_path>/sandboxes/archive-long/<UTC day>/`, which `events_retention_hours` never prunes: at its destroy, and
  by a sweep of the short archive's past days every 600 s for logs the destroy did not move (a sandbox its own rule
  ended, logs from before this release). It is kept in full for 30 days after the sandbox's end, then replaced by a
  summary that keeps each record's seq, time, source, kind and trust and only the byte sizes, durations and seq
  references the host measured (no argv, output, paths, hosts, addresses or ports; no number the guest reports;
  nothing of guest records but `proc.exec` and `proc.exit` as kinds). A summary has at most 10000 records and its
  last: per UTC hour and kind, or per day, when the log has more. It is deleted 730 days after the end. Whole UTC
  days, so up to a day longer each. A summary has a hash chain of its own and ends with `log.summarised` (whether the
  full log verified, its last hash).
- `GET /v1/sandboxes/{id}/events` reads the full log, then the summary. The conductor keeps the deleted rows of listed
  projects as long, so the API still finds the host, with their name, metadata, decision, volumes, fault, timings,
  addresses, network and port cleared once `[conductor] purge_deleted_after_days` passed; `sandredu-manage db purge`
  does the same. Set the options where the agents and the conductor both read them.
- `sandredu-manage events verify` and `openstack sandbox event export` check a summary by its own chain, say it is
  one, and exit 1 when the full log's chain was broken when it was summarised. The configuration sample now also has
  `[agent] egress_host_allow` (missing since f1d5978).

### Sandbox lifetimes up to 365 days (30 Nov 2026)
- A sandbox may live up to 365 days from its claim or create, extends included (30 days before): a create's
  `timeout_s` and the action `extend` take up to 31536000 s. The cap is the new `[api] max_lifetime_days` (365 by
  default, 1 to 365; decision D18, proposal P34), read by the API only. Lower it to keep sandboxes shorter (`30` is
  the old cap); a sandbox that already ends later keeps its end. More than the cap in one `timeout_s` answers 400, as
  before; an extend that would end later is cut to the cap (`"capped": true`). redu holds its own per-product limits
  (`docs/redu.md`, section 18).
- A create without `timeout_s` gets `[conductor] default_timeout_s` cut to the cap; the default was never checked
  against the 30 days.
- The OpenAPI document's create `timeout_s` has a maximum (31536000); the extend's went from 2592000 to 31536000.
- What a year-long sandbox means on its host (the live event log has no size bound and is read from its first line on
  each events call; a reboot or a `sandredu_vmm` restart ends it): operator guide, section 2, "Year-long sandboxes".

### For redu's paid sandboxes (29 Nov 2026)
- A sandbox's bandwidth cap, `net_rate_mbit` at create (docs/net-rate.md): whole Mbit/s from 1 to 10000, the same
  each way on its NIC, by Firecracker's rate limiters. Set before the VM runs on every path it starts by: a cold create
  and a wake from a suspend load the VM paused, set the limiters and resume it; a warm VM gets its owner's cap at the
  claim while still paused; a fork keeps its parent's unless its body names one (null: none); a create from a snapshot
  has only the cap it names. Shown in every read as `net_rate_mbit`. Absent: no cap, and nothing changes (no extra
  request to Firecracker). Engines other than firecracker refuse it (400). A create with a cap is answered only with
  its cap: on a host whose owner processes, agent or conductor are from before it fails, and an owner process given
  no cap keeps the one its snapshot carries. An API worker from before answers 201 without the field, so callers
  check `net_rate_mbit` in the answer.
- `traffic` in `GET /v1/sandboxes/{id}`: `sent_bytes` and `received_bytes`, the bytes through the sandbox's NIC from
  the guest's side, read live from its tap0's counters in its namespace (`/proc/<VMM pid>/net/dev`, or `ip` while it
  is suspended), counted since its start (a warm VM: its claim), only ever growing, through pause, suspend and wake.
  Everything through the NIC: open connections, replies to connections from outside, DNS. Null in lists and other
  answers, and when the host does not answer within 3 s. For a data cap.
- `net egress.bytes` in the event log: the bytes the egress proxy carried for the sandbox since its start (a warm
  VM's since its claim), every connection's, open ones included, written each time the totals grow by 256 MiB and
  otherwise at most once a minute while they grow, and at the end. An `egress.close` carries a connection's bytes only once it ends, which a data cap
  cannot wait for.

### From a rollout (27 Nov 2026)
- `[agent] egress_host_allow` (Kolla: `sandredu_agent_egress_host_allow`): `ADDRESS:PORT` pairs of the host's own
  addresses a sandbox may reach all the same. The egress proxy refuses every address of the host, so
  a sandbox placed on a host whose public address carries the cloud's entry point (its public names)
  reached none of them. Exact pairs only: the host's other ports and addresses, loopback, link-local and the proxy's
  own port stay refused; an address the list names has only its listed ports on every host; the deny list and the
  sandbox's rules apply after.
- An SSH stream through the engine carries the connection's bytes and nothing else: the proxy sent a terminal's text
  `{"type": "ready", ...}` on SSH streams too, and ssh through websocat (redu's ProxyCommand) failed "banner
  exchange: ... invalid format". `openstack sandbox ssh proxy` no longer waits for that message (with
  the fixed proxy it would have failed "the SSH path through the engine did not open"); it skips any text, so it works
  with proxies from before and after.
- Kolla role: `kolla-ansible genconfig` writes files only. Three config tasks notified restart handlers directly, which
  had no guard for kolla_action `config`, so a genconfig restarted the conductors and started sandredu_wsproxy; the container check restarts what changed on deploy, reconfigure and upgrade, as Kolla's roles do.
- Kolla role: sandredu_wsproxy's container health check asks its `/healthcheck` with `healthcheck_curl`, as the API's
  does (the listen check never passed).
- Template builds connect to a registry as RFC 8305's happy eyeballs does: both address families in turn, a new
  attempt every 0.25 s while none has connected, at most two under way, 5 s for each, at most 16, every address still
  checked first; an address whose socket cannot be made is skipped. Where IPv6 TCP got no answer, one 60 s
  connect per address (IPv6 first) left a Docker Hub build in "pulling" for minutes; an address that never answers
  now costs 0.25 s.

### Found while releasing those (27 Nov 2026)
- An idle suspend (`[agent] idle_suspend_s`) is no longer refused for a rounding. The owner process said how long a
  sandbox had been paused rounded to 0.1 s, and the conductor asks it to suspend only while paused at least that long:
  at 700.06 s it said 700.1, and its own check refused when the round trip took under 0.04 s (the agent asks again
  only after 300 s); at 599.95 s it said 600.0, so the agent asked too early. It now rounds down. Found by a test that
  failed in 2 of 7 full runs here, traced to that refusal.

### Rollout step 2 (27 Nov 2026, docs/admin/rollout-step2.md)
- SSH: a revoke now ends the command a session runs. With OpenSSH 9.6 (measured in a microVM of each public template)
  the guest's script ended the connection but `ssh <sandbox> 'sleep 300'` left `sleep` running, since OpenSSH runs a
  session's command in a session of its own; the script now ends every process under the sandbox's sshd, in the
  sessions they started and their children (never sshd's own session, its own, or pid 1): each pass reads every
  process once and stops what it finds, then all are killed; `DELETE` removes the keys file first. From its review:
  the first version's sweep never ended while a session kept starting processes (and `DELETE` failed open then), used
  pids it had seen long before, and read a process's stat line by line (a name could forge its parent).
- `sandredu-manage template set-image <template> --rootfs <image> [--kernel <image>]` replaces a live template's
  images in place (same id and name): the hosts' snapshot keys carry the images' generation, so each host builds a new
  snapshot from the new image, and the warm plans replace warm VMs built from the old one. Templates never swapped keep
  their snapshot keys. It refuses templates built from container images, and new images the template's project could
  not use. A warm VM that a claim gives back keeps its record (`decision.built`), so it is not built again.
- The public templates rebuilt with the guest agent's `pty` and `connect` operations and openssh-server (docker and
  desktop-browser gain it; no host key in any image); the agents template writes `template.json`;
  `scripts/build-template.sh` writes `rootfs_sha256` and uses the main checkout's `.cache`;
  `tools/check_live_template.py` boots a template's root filesystem on Firecracker and checks PTY and a real SSH login
  and revoke.
- Kolla role: HAProxy's tunnel timeout for terminals is `14700s` (HAProxy takes one number and one unit; `4h5m` was
  read as 4 h with a warning that newer versions make an error); `sandredu_template_builds_deny_cidrs` writes
  `[template_builds] deny_cidrs`; the playbook's grouping play is tagged `always`, as site.yml's (with `--tags`, every
  play matched no host before).

### From redu's security and money review (23 Nov 2026)
- The action `end_sessions` ends a sandbox's terminal and SSH sessions through the engine on demand (all, one kind,
  or one by id), without waking it.
- Template builds: the project's cap counts each template's own root filesystem (`extra.source.rootfs_bytes`, set by
  builds only), so forgetting builds no longer frees room; a registry's login is followed only on its own host or a
  known login host (`[template_builds] auth_hosts`, `registry=login` pairs, adds more), and never redirects off
  them; what happens on other hosts, also what they send, is told in fixed words. From the review of these fixes: a
  build checks the caps again when it registers its template; built images belong to sandredu's service project;
  a terminal or ssh token handed out before `end_sessions` no longer opens.

### The smallest sandbox
- `[seam] min_memory_mb` (default 0): creates get at least it, warm VMs are built at it for smaller templates (so
  creates at it are warm hits), a driver's smaller warm targets are raised, resizes do not shrink below it; a
  snapshot's sandbox keeps its size.

### Inbound traffic wakes a suspended sandbox (docs/wake-on-traffic.md)
- A sandbox that idle pause put to sleep and the idle suspend then suspended wakes on inbound traffic, as an
  idle-paused one does: its owner process holds its TAP while it is suspended (`sandredu/shim/traffic.py`), answers
  ARP for the guest, holds the first IPv4 packets and asks for a wake (`<state_path>/sandboxes/.wake/<id>`,
  `vm.wake_requested`); the agent casts `traffic_wake` to the conductor, which books the sandbox and wakes it as the
  API's wake does; the held packets reach the guest right after the restore. Before, the namespace refused a new
  connection with ICMP host unreachable after about 3 s (measured: `EHOSTUNREACH` after 3.08 s; with the hold and a
  0.3 s wake the client connected after 0.49 s). `[agent] wake_suspended_on_traffic` (default true). A wake that does
  not come in 20 s lets the traffic go for 60 s. A pause or suspend its owner or a rule asked for is not woken.
- From its security review: only the idle suspend's sleep wakes on traffic (not its owner's suspend of an idle-paused
  sandbox; turning idle pause off stops it); the egress proxy's traffic on the guest's own connections wakes nothing;
  the TAP's offloads are off while it is held (the replayed first packet was dropped otherwise); the request's
  fallback timer starts first and stale requests are removed; the resume checks under the owner process's lock that
  the traffic still waits; at most 2 wakes a second per host; requests name their kind in their signature.

### A living sandbox's idle pause
- The action `idle_pause` (`{"action": "idle_pause", "idle_pause_s": N}`, 0 to 86400, 0 = never) changes
  `metadata.idle_pause_s` of a running, paused or suspended sandbox in its owner process and its row: counted from
  the change, the idle loop started when it is turned on, an idle-paused VM woken when it is turned off. The idle loop
  no longer pauses a sandbox whose idle pause is 0.

### SSH into a sandbox (docs/ssh.md)
- `PUT/GET/DELETE /v1/sandboxes/{id}/ssh_keys`: a sandbox's authorized keys (plain public keys) written by the guest
  agent, the template's own sshd started with sandredu's keys-only configuration and host keys of its own, revoked
  (sessions ended) by removing a key. `POST /v1/sandboxes/{id}/ssh` answers a one-time token for sandredu-wsproxy whose
  websocket carries a TCP connection to the sandbox's 127.0.0.1:22 (new guest operation `connect`), for private
  sandboxes; `openstack sandbox ssh proxy` is the ProxyCommand. Policy `sandredu:sandbox:ssh`; the event log gets
  `ssh.keys`, `ssh.open`, `ssh.close`. The agents template gets openssh-server.
- From its security review: host keys made by the owner process (never read from the guest); the sandbox's rules
  decide setting keys (`ssh.open`, else root's login shell as a command); a fork or a snapshot's sandbox starts with
  no SSH (`ssh.reset`); a revoked key ends the engine's SSH streams; no agent forwarding; `known_hosts` names the
  public address; a `PUT` needs 1 to 32 keys; a suspended sandbox wakes for its keys and its secrets; the CLI refuses
  a private key file.

### Secrets bound to hosts (docs/secrets.md)
- A create's `secrets` and the action `secrets` give a sandbox API keys it uses but never holds: the guest gets a
  placeholder in the env variable of each secret's name and trusts a CA of the sandbox's own (name-constrained to the
  bound hosts, its key only in the owner process); the egress proxy ends TLS to a bound host on 443, replaces the
  placeholder in the requests' header values, and connects upstream with the host's certificate verified. Requests
  with another `Host`, a non-origin-form target or an ambiguous framing are refused; other hosts are spliced as
  before. Values are never stored, logged or written into the guest. Policy `sandredu:sandbox:secrets`. HTTP/1.1 only
  on intercepted connections.

### Templates from container images (docs/oci-templates.md, off until an operator turns them on)
- `POST /v1/templates/builds` builds a private template of the project from a container image (OCI or Docker, a
  registry's or Docker Hub's, anonymous or with credentials used once): a conductor pulls the linux/amd64 image,
  computes its final tree in memory (whiteouts, opaque directories, links resolved inside the image), writes it
  without following any link on the host and makes the root filesystem with `mke2fs -d` under fakeroot (owners and
  setuid bits kept, no root), adds the guest agent and the image's env, uploads it to Glance as the project's private
  image and registers the template. Nothing of the image runs. Builds reach public addresses only; limits on layers,
  download, unpacked size, bytes read, files, root filesystem and time; a log and one-line errors; cleanup on failure;
  cancel and forget with `DELETE`. Migration 0016 (`template_builds`), policy `sandredu:template:build`, options
  `[template_builds]`, the conductor image gets e2fsprogs and fakeroot.
- `sandredu-manage template build-oci` makes the same root filesystem from an OCI archive or a registry, for operators;
  `templates/agents/` builds an image with Claude Code, Codex and OpenCode and converts it that way (not built here).
- The guest agent reads `/etc/sandredu/image.env` (a built template's image env) before the sandbox's own env.

### Terminals for any sandbox (docs/terminal.md, off until an operator turns them on)
- `POST /v1/sandboxes/{id}/terminal` answers a one-time token for sandredu-wsproxy, a new websocket proxy (console
  script `sandredu-wsproxy`, Kolla container `sandredu_wsproxy` with `enable_sandredu_wsproxy`, port 9072), which
  carries a PTY session to the sandbox over the agents' signed data path: private sandboxes too, nothing started in
  the sandbox. Policy `sandredu:sandbox:terminal`; options `[wsproxy]`, `[terminal]`, `[agent] max_streams` and
  `max_streams_per_sandbox`. Needs a template built with this guest agent (operation `pty`); an older one closes
  with 4501.
- Idle timeout per session (900 s by default), one session per token, input wakes an idle-paused sandbox, a snapshot
  or a suspend is refused while a terminal is open, a delete ends it; the event log gets `terminal.open` and
  `terminal.close` without the session's bytes.
- New dependencies: wsproto (and h11) and cryptography, both in OpenStack's upper constraints.

### Ready ports on networks of owners (stage 2 of docs/warm-networks.md, off by default)
- With `[agent] ready_ports` on, a host keeps at most one Neutron port ready per project and network of the owner's
  while a sandbox of that project has its port on that network there (running, paused or suspended): made in the
  background after a create onto that network was answered (moved or cold), in the project, with the security groups
  Neutron reported on that create's port, bound to the host, `device_id` `sandredu-ready`. The next move (`[api]
  warm_network_attach`) or cold create onto that network for that project asking for the same groups (or none, as
  that create did) takes it after one read in Neutron instead of a port create; one gone or changed meanwhile is not
  used, and the create makes its port as before. A create on the owner's own port (`port_id`) never takes or makes
  one. It is deleted with the last such sandbox on the host and at the agent's start, only by its own code, and only
  while Neutron says it still carries the mark, the engine's device_owner and the host. `timings.network.ready_port`
  says whether the port was one.
- Costs: each ready port counts against the project's port quota, holds an address of its subnet and keeps its groups
  in use while it waits; it keeps the network from being deleted only while a sandbox of the project is on it there,
  which does that already. Groups a create names get a ready port only once the create before it on that network
  there named the same groups, so redu's own group per sandbox gets none (for redu, turn the option on only together
  with its shared closed group); a hit saves about half a second on a live cloud (inferred: a bound port create there,
  594 ms median, less one port read, not timed).
- From the security review of the first build (one medium, four lows): ready ports an earlier run of the agent left
  are purged from the report loop until a pass completes when the start could not (each port on its own, never one
  in use or made by this run); a failed make's port is looked for until a look succeeds (an hour at most), with no make
  for its project and network meanwhile; no ready port without port security; every delete of one reads it first and
  is sent at that revision (`If-Match: revision_number`), the start-up purge's too; a make's name carries a whole
  uuid4. From the review of those fixes: a purge pass does nothing once the purge is no longer due and none is queued
  while one is queued or running (a stale pass took this run's ports for an earlier run's); the purge is given up after
  an hour, with the names it protects; a port Neutron refuses to delete at a revision that is still its own is
  deleted after a new read (the Neutron measured answers 412 only to a stale revision, 22 Nov 2026).
- Agents only: no API, conductor or database change.

### Warm VMs for creates on a network of the owner's (stage 1 of docs/warm-networks.md, off by default)
- With `[api] warm_network_attach` on, a create that names a network of the owner's (`network_id`, with or without
  `security_groups` or `port_id`), with no volumes and not from a snapshot, takes a warm VM of its template and size:
  its agent makes the owner's port as a cold create would (or binds the owner's own port), plugs it into the VM's
  namespace, switches the addresses, route and nft tables (the IPv6 drop among them) over in one `ip -batch` and one
  nft transaction, flushes the namespace's conntrack table (a flush that fails fails the move), and lets the VM's old
  port go back to the pool through the conntrack zone check. Only on hosts whose agent reports `network_attach`, and
  only VMs their owner process holds as warm and without an owner. The move is an agent call of its own
  (`attach_network`, under `[api] warm_network_attach_timeout_s`, 35 s by default), before the usual claim under
  `warm_claim_timeout_s`: a move refused with nothing changed gives the VM back and the create goes cold; any other
  failure, or no answer in time, deletes the VM and the create goes cold. The create's answer has
  `timings.network_attach_ms` and the move's own timings in `timings.network`; `cold_reason` says
  `network_attach_refused`, `network_attach_failed` or `no_attach_host`.
- The egress proxy's exception to `[agent] egress_deny_cidrs` for the sandbox's own subnet follows the move: the owner
  process takes the new subnet right after the switch, and again at the claim; a connection being decided meanwhile
  checks the deny list again under the proxy's lock. A warm VM whose owner process predates this is not moved. Ports
  with port security off or with allowed address pairs are moved onto as any other (22 Nov 2026): every move's flush,
  whose failure fails the move, ends the flows from before it, so the guard that sent them cold went.
- Every refused move first removes what may name the sandbox on the owner's network; when Neutron cannot say, the VM
  is deleted rather than given back. Every failed or refused move's network is swept again by the VM's id, at its
  cleanup and once Neutron can no longer commit what the agent gave up on (twice `[neutron] timeout`, 60 s at least),
  so no port in an owner's project outlives the VM.
- A refused or failed move's errors say fixed words first: what Neutron or the kernel said goes to the API's log
  only, and a create on the owner's own port is answered without an owner process's internal text (`MoveFailed`).
  The agent's refusal of a VM its owner process does not hold as warm and unowned names no sandbox in its first
  line either: that VM may be another claim's, so its id and state are in the details, for the log only.
- Measured in the test VM: with 5 s of quiet between creates, 148 to 228 ms off a create's median and 223 to 340 ms
  off create to first command's; back to back, moved creates were slower than cold ones (1136.6 ms median against
  807.0 and 845.8): their port create waited behind the previous sandbox's port delete and was served while Neutron
  handled the warm refill's port status, in the test VM's single Neutron API process (RUNLOG 2026-11-22,
  docs/warm-networks.md section 8).
- Upgrade: agents first (they report the capability), then APIs and conductors, then the option (both the API's and
  the conductor's file).
- `tools/measure_first_command.py --network`, `--gap-s`, and each record's `start_unix` and `delete_unix`;
  `tools/neutron_overlap.py`.

### Each elastic sandbox has its own resize range (2026-11-21)
- A template's `extra.elastic` is its limits (`max_vcpus`, the floor, the top), with no quarter rule of its own; each
  sandbox's range comes from the size it is created at: its VM boots with the memory it was created with and can
  grow to min(top, 4 x that), the floor the lowest the 4x rule allows. Under 512 to 8192 MiB: created at 512, 512 to
  2048; at 2048 or more, 2048 to 8192. Templates whose top is at most 4 times their floor work as before.
- A sandbox's view has `resize` (`min_vcpus`, `max_vcpus`, `min_memory_mb`, `max_memory_mb`, `memory_step_mb`, or
  null), the range its VM was built with as its agent reports it (a fork has its parent's); a resize outside it
  answers 400 naming it. Measured through the API in the test VM.
- The 4x rule stays: `memory_hotplug.memmap_on_memory` does not apply to virtio-mem's memory, and at 512 MiB under
  8192 the guest's kernel memory ran down to 3 MiB free under a load (`docs/elastic.md`, "Lifting the 4x rule").

### Template boot hooks; the docker and desktop-browser templates (2026-11-21)
- The guest's init starts a template's boot hooks, the executable files in `/etc/sandredu/boot.d` (run-parts names,
  name order, not waited for), at every boot of the VM, each in its own session with a clean environment and its
  output in `/run/sandredu-boot/<name>.log` (`start_boot_hooks`, `guest/src/main.rs`). A root filesystem without the
  directory boots as before; one with it needs a guest agent built since.
- `templates/docker/`: Docker (Ubuntu's docker.io 29.1.3, buildx, compose) started at every boot by a boot hook, its
  data on the scratch disk's ext4 (never the overlay root), a local busybox image loaded in every sandbox so
  containers run with egress closed. `templates/desktop-browser/`: started by a boot hook too, and port 6080 opens only
  once the desktop is ready. Booted as microVMs in the test VM (`docs/template-boot-test.md`).

### Egress rules of a running sandbox can be changed (2026-11-21)
- The action `egress_rules` (`{"action": "egress_rules", "rules": [...]}`, policy `sandredu:sandbox:egress_rules` as
  well as `sandredu:sandbox:action`) replaces a running or paused sandbox's egress rules (source `net`, kind
  `egress.connect`) and keeps its other rules: in its owner process, atomically for its egress proxy (each
  connection decided on one list; open connections the new rules refuse are closed), in its event log
  (`api egress.rules`) and in its row's `metadata.rules`, which a fork copies. 409 with `code` `invalid_state`,
  `no_egress_proxy`, `in_progress` or `unsupported` (an owner process from before it). Unit tests only; not run on a
  cloud yet.
- A rule whose `source` or `kind` is not a string, or whose `match` is not an object of strings, is refused with 400
  when a create's rules load (a `match` string answered 500).

### A platform deny list for sandbox egress (2026-11-21)
- `[agent] egress_deny_cidrs` (Kolla: `sandredu_egress_deny_cidrs`, empty by default): IPv4 networks every sandbox's
  egress proxy refuses before the sandbox's own rules, also when a name the guest sent resolves into them, never within
  the subnet of the sandbox's own port. Refusals are counted in `egress.refused` with `reason: platform`. The agent
  refuses to start with an entry that is not an IPv4 network with its host bits zero, or with a list and the egress
  proxy off. UDP and ICMP are not covered when `egress_non_tcp = all`. Unit tests only.
- Kolla: `sandredu_agent_idle_suspend_s` writes `[agent] idle_suspend_s` (0 by default).

### Paused sandboxes suspended to disk after an idle time (2026-11-21)
- `[agent] idle_suspend_s` (0, off, by default): each agent hands the conductor its claimed sandboxes paused that long
  (by their owner, a rule or idle pause; the owner process's status has `paused_s` now), signed as its reports are,
  and the conductor suspends each as the action `suspend` does: under the row's take, the owner process's suspend
  with `if_paused_s` (refused for one resumed since the agent looked), the unbook, the status. A sandbox that cannot
  be suspended now is asked about again after 5 minutes. It wakes on a resume or its next command, not on an inbound
  packet. Unit tests only.

### Cinder volumes on Ceph RBD (2026-11-21)
- An RBD volume is mapped by the host kernel's RBD client (os-brick's local attach, `rbd map`), a block device for the
  VMM's slot; before, os-brick answered a librbd file object no VMM can take, which is the inferred cause of the 503
  a create with an RBD volume answered (21 Nov 2026). The local attach is recorded with the volume, so a
  release after an agent restart unmaps it the same way, and the device is found in sysfs where the host has no Ceph
  udev rules (os-brick's `/dev/rbd/<pool>/<image>` name missing).
- Kolla role: with Cinder on Ceph (`sandredu_cinder_rbd`, from `enable_cinder` and `cinder_backend_ceph`) the rbd
  module is loaded and persisted, and the agent gets `/etc/ceph/<cluster>.conf` and the Cinder user's keyring from
  `/etc/kolla/config/sandredu/` or nova's. The agent image installs `ceph-common`.
- Unit tests with fakes only; not run against a Ceph cluster.

### An existing template made elastic in place (2026-11-21)
- `sandredu-manage template set-elastic <template> --max-vcpus N --min-memory-mb M --max-memory-mb X` (or `--off`)
  changes a template's `extra.elastic` keeping its id (a delete and a create under the same name would leave its
  sandboxes' forks and creates from their snapshots refused: they need their template active), checked as a
  template's create checks it, and refused while live sandboxes or snapshots of the template are outside the new
  range unless `--force`.
- The conductor's warm plans replace warm VMs built for another range than their template has now (each warm VM's row
  records the range it was built for), building each replacement beside the old one and removing the old one once
  it is ready; a host without room for both replaces one per plan.
- A template's view has `elastic`: its range, or null.
- Fixed on the way: a warm target the host had no room for reused the name `key`, which the code after the build loop
  read as the target's.
- docs/elastic.md: an ubuntu-node of 1 vCPU and 512 MiB can be elastic up to 4 vCPUs and 2048 MiB under
  the code's 3:1 rule; 8192 MiB needs a 2048 MiB floor or a measured relaxation (options A, B, C there).

### A failed warm claim no longer adds 60 s or 120 s to a create (2026-11-20)
- `[api] warm_claim_timeout_s` (default 5 s) bounds a create's claim of a warm VM, on the data path and over RPC;
  it waited `[api] rpc_timeout` (60 s) before the cold path (code). A healthy claim takes milliseconds (measured:
  agent claim 7.6 ms median, docs/report.md section 2).
- A claim that failed with its agent answering deleted the VM synchronously (up to 120 s, the conductor's delete
  timeout) before the cold build; the delete now runs beside the cold path, as it did after a timeout. A cold create
  that then finds no host waits for that delete and tries once more, so a full host still gets the freed room.
- The create's `timings` carry `cold_reason` on the cold path and `warm_claim_failed` (`ms`, `error`) after a failed
  claim, so a pool miss, a failed claim and a warm create can be told apart.

### GitHub CI removed (2026-11-19)
- `.github/workflows/ci.yml` and the README's CI badge are removed (it is not set up and would always
  fail; GitHub Actions had started no job since 2026-11-07). The checks run locally with
  `scripts/ci-local.sh` before each push.

### Suspend to disk (decision D14, item 4)
- The action `suspend` writes a running or paused sandbox's memory and disks to its host's disk and ends its VM
  (Firecracker): status `suspended`, no memory held, its vCPUs and memory unbooked in Placement (its disk and slot
  stay). It keeps its id, network and floating IP, files, rules, event log and lifetime, and wakes on `resume` or on
  its next exec or file call, on the same host, once its vCPUs and memory fit there again (409 and still suspended
  while they do not). The scratch disk is moved for the suspend and linked back for the wake, never copied.
- Refused as a snapshot is (a volume, a background command or a command running); one resize, suspend or wake at a
  time per sandbox. A failed suspend leaves it running as it was; a failed wake leaves it suspended with its files.
- `sandbox.usage` carries `suspended_seconds` (a part of `paused_seconds`); `cpu_seconds` goes on across the wake's
  new VM process. CLI `openstack sandbox suspend`; client `sandbox_suspend`; SDK `suspend_sandbox`.
- Upgrade: conductors before APIs (two new conductor calls).

### A floating IP for a sandbox: the review of b574558 (decision D14)
- `keep_on_delete` (migration 0013, `sandboxes.floating_ip_keep`): the sandbox's delete detaches the floating IP and
  leaves it in the owner's project, instead of deleting it, for an owner that gives the address names: a deleted
  address goes back to the pool, and a name still forwarding there served the next project to draw it.
- Neutron's 409 OverQuota is answered 413, not 409. A floating IP sandredu already made on the port (a create whose
  answer was lost, or two at the same moment) is found by its description and recorded, never made twice or left
  booked; one of the caller's own on the port is refused. A rollback delete that fails leaves the id on the row for
  the reconciler, and the purge keeps a deleted row that still holds a floating IP.
- Its second review (a88dd73): the record is a compare-and-set (never over another floating IP, never turning
  `keep_on_delete` off); a request whose sandbox went meanwhile deletes only a floating IP it made itself and nobody
  recorded, never one another request recorded and answered; a rollback delete that raises is treated as failed; the
  conductor handles the floating IP before it destroys the sandbox and forgets only the id it handled; OverQuota and a
  5xx are looked up for one made at the same moment; Neutron's not-found for an external network the subnet cannot
  reach is answered 409 with its reason. The upgrade order says conductors before APIs.

### A floating IP for a sandbox (decision D14)
- `POST /v1/sandboxes/{id}/floating_ip` makes one on the port of a sandbox on a network of the owner's, with the
  owner's token (their project and quota), from `[neutron] floating_network_id` (Kolla
  `sandredu_floating_network_id`) or the body's; asking again answers it; `DELETE` takes it away; the sandbox's
  delete deletes it as the service, and the reconciler tries again when that failed. The sandbox's view gains
  `floating_ip_id` and `floating_ip_address` (migration 0011). Policy `sandredu:sandbox:floating_ip`. `openstack
  sandbox floating ip create|delete`, the client. A name for the address is the deployer's (redu's DNS).

### A sandbox made from a snapshot had no network for its first 40 s (decision D14)
- tap0, the guest's gateway (169.254.0.1), has the same MAC in every sandbox's namespace (06:00:a9:fe:00:01), as the
  guest's own is the same in every clone. A sandbox made from a user snapshot, or forked, kept the neighbour entry of
  the sandbox it was taken of, whose tap0 had a random MAC: its frames to the gateway went nowhere until the entry went
  stale. Measured in the test VM: the first two DNS lookups timed out at 20 s each, then answered in milliseconds;
  after the fix the first answered in 15 ms (`tools/check_restore_dns.py`).

### Snapshots and fork: the review of d3b45e6 (decision D14)
- `snapshots.size_bytes` is a 64-bit integer (migration 0012): every snapshot of a VM of 2 GiB or more failed after its
  files were written and left its row in `creating` (strict SQL mode). An answer the row cannot take now deletes the
  row and sends a delete of the files to the host.
- The files a VMM can write in its jail (its scratch disk, the snapshot's state and memory) are copied and moved out
  only through descriptors opened without following links, and the root filesystem is linked from the file the VM
  started from: a VMM that put a link in its jail had root copy any file it can read into a snapshot, and into every
  sandbox made from it.
- The guest's event stream is opened again after a snapshot (Firecracker resets the guest's connections when it writes
  one): the parent's guest events, and the guest rules on them, stopped. A snapshot is refused while a call holds a
  connection to the guest.
- The API waits 600 s for a snapshot, longer than the agent (540 s); a failed one sends a delete of its files; a host's
  snapshot directories with no row are removed when it reports them; rows a stopped API worker left in `creating` or
  `deleting` are finished by the conductor after 15 minutes (`snapshots.updated_at`, migration 0012). A snapshot in
  error, and a fork's (`snapshots.fork`), are not counted against the limit, which is checked again after the row is
  written.
- The snapshot records the size the VM has, and Firecracker's snapshot call waits 30 s plus a second per 100 MiB of
  memory (10 s before).

### Snapshots and fork (decision D14)
- `POST /v1/sandboxes/{id}/snapshots`: a snapshot of a running or paused sandbox, its memory and disks, kept on its
  host; `GET` and `DELETE /v1/snapshots[/{id}]`; `POST /v1/sandboxes` with `snapshot` starts a sandbox from one, on
  that host, with its template and size; the action `fork` takes one, starts a sandbox from it and deletes it.
  `openstack sandbox snapshot create|list|show|delete`, `openstack sandbox fork`, the client. Policies
  `sandredu:snapshot:create|get|delete` and `sandredu:sandbox:fork`; `[api] max_snapshots_per_project` (10).
  Migration 0010 (`snapshots`). Fork answered 501 before.
- Firecracker writes the snapshot inside the VM's jail under names of its own and moves it out: the jail's `vmstate`
  and `mem` are links to the template's snapshot files, and the old fork code wrote host paths a jailed VMM cannot
  reach. Cloud Hypervisor and QEMU cannot snapshot yet (409).

### Docker inside a sandbox (decision D14)
- Measured in the test VM through the API (Firecracker under the jailer, 1 vCPU, 1024 MiB): Docker 29.1.3 from
  Ubuntu's archive installed in 30.1 s, `dockerd` ready in 1.1 s with overlay2 on the scratch disk's ext4 and cgroup
  v2, a container run in 0.30 s, a container's own network through Docker's NAT and the sandbox's egress in 0.37 s,
  a Dockerfile built in 0.63 s. How, in the user guide's section 13; the check is `tools/check_docker_inside.py`.

### Usage for billing by busy time (decision D14)
- `sandbox.usage` notifications from each agent: for every claimed sandbox every `[agent] usage_interval_s` (3600 by
  default, 0 for none) and a last one (`final: true`) as it is destroyed, with its VM's `cpu_seconds`,
  `paused_seconds` and `wall_seconds` counted from the claim (never the warm pool's), and the same for the `period`
  since its previous one. The owner process counts paused time at every change of state (API, rule, idle pause).
- `sandbox.resize.end` when a resize changes the size the database holds, with `from`: a resize sent no notification
  before, so billing by size missed every change after the create.

### Extend a sandbox's lifetime (decision D14)
- `POST /v1/sandboxes/{id}/action` with `{"action": "extend", "timeout_s": N}`: a running or paused sandbox ends N
  seconds from now, never sooner than it already would, and at most 30 days after it began (its claim, or its
  create). `expires_at` takes the later value in one statement, so two extends at once never shorten it; repeated, it
  moves the end to N seconds from the repeat (an agent's keep-alive), and a retry after a lost answer is safe.
  `openstack sandbox extend --timeout`, the client (`sandbox_extend`) and the SDK (`extend_sandbox`).
- The reconciler's delete of an expired sandbox now takes the row only while it is still expired, so an extend that
  lands after the reconciler read the row wins (a unit test that fails on the code before).

## 0.2.0 (candidate, not released)

### Engines
- A third engine, `qemu`: QEMU with software emulation (TCG), so sandredu runs on hosts without KVM, such as VMs
  without nested virtualization (decision D9). q35 machine, the guest channel over the kernel's vhost-vsock, every VM
  booted (no memory snapshots: `snapshot_restore` and `fork` declared false), warm VMs booted ahead and paused;
  seccomp, a cgroup per VM and an unprivileged uid. `[qemu] accel = kvm` or `auto` uses KVM where it is there.
- Measured in a VM without KVM against Firecracker with KVM the same day (medians): warm create to first command
  168.3 against 60.8 ms, cold 2791.1 against 433.6 ms, exec 36.75 against 9.3 ms ([docs/engines.md](docs/engines.md)).
- Deployable: a `[qemu]` section, QEMU from Ubuntu's packages in the Kolla agent image, the role loads `vhost_vsock`
  and requires `/dev/kvm` only for engines that use it; the manual install guide covers it.
- QEMU takes no image lock on the shared read-only root filesystem of a Glance image: beside Cloud Hypervisor's VMs
  of the same image, whose read locks on that file made every QEMU start fail (found by a live check).

### Cinder volumes
- A create can name Cinder volumes of the caller's (`volumes`, `openstack sandbox create --volume <id>[:<path>]`):
  each is attached in Cinder for the host (the attachments API), connected through os-brick, put into one of the
  VM's volume slots and mounted, a blank one formatted as ext4; on delete it is unmounted, disconnected and detached
  with its data. Firecracker only for now: `[firecracker] volume_slots` placeholder drives in every snapshot
  (Writeback, so the guest's flushes reach the volume), which an attach points at the volume (`PATCH /drives`).
  Sandboxes go only to hosts with enough slots; multiattach volumes are refused. `docs/volumes.md`.
- Volumes attach to and detach from running sandboxes, also those made from warm VMs:
  `POST /v1/sandboxes/{id}/volumes` (the first free slot, mounted when it answers), `DELETE .../volumes/{volume_id}`
  (the guest unmounts first: 409 naming the processes that use it, or `force=true` kills them), `GET` lists them;
  `openstack sandbox volume attach|detach|list`, the client and the SDK. The sandbox's `volumes` carry a `status`.
  They are kept in their own column, changed under the row's lock (migration 0008), and the agent runs one attach
  or detach at a time per sandbox: a delete meanwhile waits for it. Policy `sandredu:sandbox:volumes`.
- The event log records `volume.attached` and `volume.detached`. Sandbox hosts need os-brick and `iscsiadm`:
  Kolla's images have both; a manual install adds `pip install os-brick` and the distribution's `open-iscsi`
  ([docs/volumes.md](docs/volumes.md), what the host needs).

### Elastic sandboxes (decision D13)
- A running sandbox's vCPUs and memory change up and down within its template's range, on its host: a template is
  elastic when its `extra.elastic` sets `max_vcpus`, `min_memory_mb` and `max_memory_mb`, and
  `POST /v1/sandboxes/{id}/action` with `{"action": "resize", "vcpus": ..., "memory_mb": ...}` resizes it (policy
  `sandredu:sandbox:resize`; `openstack sandbox resize --vcpus --memory`, the client and the SDK). Memory moves by
  virtio-mem in 128 MiB slots, vCPUs by the VM's cgroup cap and the guest's CPUs going offline or online. Quota
  counts what a resize grows by; the conductor books the larger size in Placement before the VM grows (no room: 409,
  nothing changed) and the size reached after it shrinks; a guest that gives back less answers 502 naming the size
  it reached. One resize at a time per sandbox (migration 0009). The event log records `sandbox.resized`, and
  `sandbox.resize_cpus_left` when a failed resize could not put the guest's CPUs back. Firecracker, Cloud
  Hypervisor (an elastic snapshot's memory file is written sparse: it restores resizable memory by a copy) and QEMU.
- Measured in the test VM through the API (a template of 1 vCPU and 512 MiB with a range up to 4 vCPUs and
  2048 MiB): to 2 vCPUs and 1024 MiB and back in 365 and 409 ms on Firecracker, 345 and 216 ms on Cloud Hypervisor
  (263 and 234 ms after the review's fixes), 918 and 641 ms on QEMU under TCG ([docs/elastic.md](docs/elastic.md)).
  Not built: creates at other sizes from an elastic template's warm VMs, scaling by load.

### Background commands (issue #13)
- `POST /v1/sandboxes/{id}/exec` with `"wait": false` starts a command and answers 202 at once;
  `GET /v1/sandboxes/{id}/execs[/{exec_id}]` lists it or reads its output from byte offsets, waiting up to 20 s for
  more (streaming by long poll); `DELETE .../execs/{exec_id}` signals its process group. The owner process keeps the
  last 1 MiB of each stream and logs `exec.request`, `exec.result` and `exec.kill`; a running one keeps the sandbox
  from idle pause. In the CLI: `openstack sandbox exec --background`, `sandbox exec list|show|output --follow|kill`;
  in the Python client `exec_start`, `exec_follow`, `exec_kill`.

### Networking
- Security groups at create (`security_groups`, names or IDs) for a sandbox on a network of the owner's, and the
  owner's own port (`port_id`, as Nova's `--port`: fixed IP, groups, QoS, address pairs), bound to the host and
  released, never deleted, when the sandbox goes. Both are checked as the caller in Neutron.
- The agent refuses to start, and the Kolla precheck refuses, a cloud sandbox network without an isolating security
  group (an empty `[neutron] security_groups` let sandboxes of different projects reach each other).
- Sandbox lists filter by status, name, template and metadata, and page with `limit` and `marker`
  (`sandboxes_links`), in the API, `openstack sandbox list` and the SDK.

### Several hosts (issue #14)
- From a review for one-machine assumptions: the playbook runs the role's loadbalancer tasks (HAProxy's frontends
  and, with ProxySQL, sandredu's database user; a deploy with ProxySQL stopped at the database sync); one host name,
  `sandredu_host` (Nova's node name), for `[DEFAULT] host`, the compute node name and the data path key, with a
  precheck against the OVN chassis and Nova's hypervisor; a stopping conductor gives up its leases (the warm
  planning moved only after they expired, 35 s); warm build outcomes go to the conductor that plans warm VMs; warm
  claims go only to hosts that report, and a claim whose data path refuses waits 10 s for RPC instead of 60 s.
- Warm claims skip disabled hosts: a create about a second after `openstack sandbox host set --disable` claimed
  that host's warm VM (found on the coordinating session's course cloud). The API worker that disables a host
  forgets it at once, the others within 5 s.
- `sandredu-status upgrade check` warns when `[neutron] sandbox_network_id` is not set (the API and the conductor
  give it to creates without a network and to warm VMs, so the controller needs it too) and about hosts without a
  Placement provider (such as a dedicated-mode host with less memory than `[placement] reserved_host_memory_mb`).
- The Kolla role's ProxySQL rule, which Kolla-Ansible 2025.1 refused (issue #22).
- A runbook for three machines (kept privately; Kolla-Ansible
  2025.1 multinode in `kolla/three-node/`, `tools/serial_console.py`), run in three VMs on one PC with KVM hidden
  (the qemu engine): issue #14's checks a to e passed, and six runbook steps that would have stopped were fixed
  (issue #23). `kolla/three-node/sandredu-official-sources.j2` builds sandredu's images from Ubuntu's signed archive
  and PyPI over HTTPS, since quay.io's 2025.1 base image keeps OpenDev CI's package sources (issue #24).

### Unsupported setups refused early
- The Kolla precheck refuses Neutron other than ML2/OVN, agent hosts that are not x86_64, and cgroup v1 while per-VM
  cgroup limits are on. The images refuse to build on an rpm-based Kolla base or for another architecture.
- sandredu-agent checks its host when it starts (x86_64; each enabled engine's binaries, `/dev/kvm` or
  `/dev/vhost-vsock` and cgroup v2; an OVN chassis of its name with `br-int`; an IPv4 sandbox network; Python 3.12
  or newer for networked sandboxes, whose egress proxy and gateway check call `os.setns`) and refuses to
  start, naming each problem. Engines report what they need through `Engine.host_problems()`.
- Ports get an IPv4 address only and the agent uses it (a dual-stack network used to break the sandbox's network
  setup); a port Neutron could not bind is refused at once instead of a sandbox without a network.
- Template create refuses Glance images in formats sandredu cannot boot (a qcow2 root filesystem used to fail at the
  first warm VM). A VM whose cgroup cannot be made says why; the vmm no longer says VMs run without limits.

### Security
- A failed build's `fault` no longer shows the agent's traceback (file paths in its container, code lines) to
  everyone who can see the sandbox: `fault` is one line of at most 255 characters, the class and the first line of
  the message of sandredu's own errors and the class alone of others; admins also get `fault_details`, the whole
  error, when it says more than that line (proposal P28; found 2026-11-14). A volume's `fault` never carried a
  traceback (checked, with a test).
- A sandbox's `host`, the internal name of the sandredu host it runs on, goes to admins only (the `context_is_admin`
  rule), as Nova shows a server's host; project readers and members got it in every create, list, show and resize
  answer (proposal P29; found 2026-11-14). `openstack sandbox show` and `list` leave out the host row and column
  when the answer has no `host`.
- Error texts no longer name sandredu's hosts to project members. A call refused because the sandbox's host stopped
  reporting (also the agent's data path address), a create no host could take, a resize its host has no room for,
  a port Neutron could not bind and a volume attach on a host without volume slots say "its host" on the line every
  caller reads (an answer's `detail`, a failed build's `fault`) and name the host on the next line, which the API
  logs under the request id and admins read in `fault_details`. Admins get the same `detail` as members (proposal
  P30; found 2026-11-14).

### Fixes
- The agent refuses a plan for an engine it does not run with NoValidHost naming the engine (it was a bare
  `KeyError` right after a host's engines changed).
- The Kolla role writes its log directories' mode as `"0o2775"`: Kolla 2026.1's `kolla_set_configs` read `"2775"` as
  `"2o775"` and the bootstrap container stopped with a `ValueError` (seen on an upgrade to 2026.1; 2025.1 skips these
  entries and 2026.2 reads both forms). A deploy, reconfigure or upgrade now ends only once the API answers at its
  internal endpoint.
- The Kolla role gives `sandredu_vmm` container dimensions of its own (`sandredu_vmm_dimensions`). It used the
  agent's, and it holds every owner process and VMM of the host, so a memory limit set for the agent would have
  capped all the host's sandboxes together.
- A port OVN marked installed is checked before its sandbox gets it: the agent asks the subnet's gateway for its
  MAC (ARP) from the sandbox's namespace (`[agent] gateway_check_s`, 2 s). A pool port without an answer is
  deleted and replaced; a new one is used with a warning and not recycled; two ports in a row without an answer
  rest the check for a minute. A pool port OVN never marked installed while another OVS interface carries its
  id is replaced too. A create's network timings carry the check's time and result (`gateway_ms`,
  `gateway_answered`). A recycled pool port had given every sandbox that got it no egress while Neutron and OVN
  showed it bound (seen on a Kolla 2026.1 cloud; most likely Neutron bug 2162974, `docs/network.md` step 6).
- The agent no longer keeps a missing IPv4 subnet of the sandbox network for a minute: right after Neutron's server
  restarted, one lookup without subnets refused every create and port pool fill on the host for that minute (503
  HostMisconfigured). Each port asks Neutron again until the subnet is found; a subnet found is still kept a minute.

### Tools
- `tools/check_engine_e2e.py` (end to end on one template, any engine), `scripts/vm-nested.sh` (the test VM without
  KVM), `scripts/vm/qemu-e2e.sh`.
- `tools/check_elastic.py` and `scripts/vm/elastic-engines-check.sh` (elastic sandboxes, live),
  `tools/probe_elastic_engines.py` (what each engine's resize does), `scripts/vm/second-conductor.sh` (a lease
  failover), `tools/check_sandbox_isolation.py --ids` (sandboxes on chosen hosts).
- Live checks for the test VM: `tools/check_volumes.py`, `tools/check_volumes_running.py` and
  `scripts/vm/volume-checks.sh` (volumes), `scripts/vm/cinder-lvm-setup.sh` (Cinder on LVM over iSCSI),
  `tools/check_background_exec.py` and `scripts/vm/background-exec-checks.sh`, `tools/check_network_integration.py`
  and `scripts/vm/network-integration-checks.sh`, `tools/check_host_disable.py`, `scripts/vm/unsupported-checks.sh`;
  probes `tools/probe_volume_env.py`, `tools/probe_stacked_volume.py` and `tools/probe_unmount_time.py`; for the
  three-node test `scripts/three-node/` (three VMs on one PC) and `tools/serial_console.py`.

### Upgrade notes
- Migrations `0008_sandbox_volumes` (a sandbox's volumes in their own column) and `0009_sandbox_resizing_at` only add
  nullable columns, which 0.1.0's services neither map nor read (**code**, at 0.1.0): run `sandredu-manage db sync`
  first, as before.
- Migration `0010_snapshots` (decision D14) only adds the `snapshots` table, which older services never read: run
  `sandredu-manage db sync` first, as before.
- New policies `sandredu:sandbox:volumes` and `sandredu:sandbox:resize` (admin, or a member of the sandbox's project),
  and (decision D14) `sandredu:snapshot:create|get|delete` and `sandredu:sandbox:fork`.
- What project members read changed: a sandbox's `host` goes to admins only (P29), a failed build's `fault` is one
  line of at most 255 characters with the whole error in the admin-only `fault_details` (P28), and errors name no
  host on their first line (P30). New in answers: a sandbox's `volumes` and lists' `sandboxes_links`. The API's
  version stays 1.0: none of this is behind a microversion.
- `[agent] gateway_check_s` is new and on (2 s; see Fixes). It enters the sandbox's namespace with `os.setns`
  (Python 3.12, which the agent now needs for networked sandboxes); where that fails the agent logs once that ports
  go unchecked.
- `[firecracker] volume_slots` is new and 0; the Kolla role sets 2 with `enable_cinder` (`sandredu_volume_slots`).
  Snapshots with slots have keys of their own, so each template's Firecracker snapshot is built again on first use
  once the slots change (code: `sandredu/agent/templates.py:88-99`, `sandredu/engines/firecracker.py:134-136`).
- The agent refuses to start where 0.1.0 started: a cloud sandbox network without an isolating security group, a
  host that is not x86_64, an enabled engine's binaries, `/dev/kvm` or `/dev/vhost-vsock` missing, cgroup v1 with
  per-VM limits on, no OVN chassis of its name, no IPv4 sandbox subnet, a Python older than 3.12 with networked
  sandboxes (it names each problem). The Kolla precheck refuses Neutron other than ML2/OVN.
- Kolla: `sandredu_host` (the node name by default) names the host for `[DEFAULT] host`, the compute node and the
  data path key, and must match Nova's hypervisor and the OVN chassis (a precheck). The playbook runs the role's
  loadbalancer tasks. Also new: `sandredu_volume_slots`, `sandredu_qemu_accel`, `sandredu_qemu_cgroup_limits`,
  `sandredu_qemu_unprivileged`, `sandredu_api_wait_retries` and `sandredu_api_wait_delay` (how long a play waits
  for the API to answer), and `sandredu_vmm_dimensions` (see Fixes). New `[cinder]` and `[qemu]` sections.
- Owner-process code changed (background commands, volumes, resize): drain a host before its vmm restarts, as
  before. 0.1.0's RPC methods keep their arguments and 0.2.0 only adds methods (**code**: `sandredu/agent/rpcapi.py`,
  `sandredu/conductor/rpcapi.py`), so the new calls work once the agents and conductors run 0.2.0: a resize also
  calls the conductor's new `resize_allocation`, and `warm_outcome` goes from one conductor to another. Upgrade the
  API and conductors together, after the agents (**inferred**; mixed versions not run).

## 0.1.0 (2026-11-12)

The first version: an OpenStack service for AI-agent sandboxes, built and measured in one run (2026-11-06 to
2026-11-08).

### Service
- REST API under the Keystone service type `sandbox` (uWSGI), conductor, per-host agent and `sandredu-vmm`, with one
  owner process per sandbox that writes a hash-chained event log and applies the sandbox's rules inline.
- Warm path: VMs restored from a template snapshot ahead of time and claimed in the database; warm VMs of public
  templates stay running until claimed (`[agent] keep_warm_running`).
- Engines: Firecracker (jailer, cgroup v2 limits) and Cloud Hypervisor (Landlock, cgroup limits, an unprivileged
  uid), behind one plugin interface; template builds are confined like clones.
- A direct, HMAC-signed HTTP data path from the API to agents (RPC as the fallback), TLS optional, secret rotation.
- OpenStack integration: Keystone tokens and unified-limit quotas (with a recheck near the limit), Placement (a child
  provider under Nova's compute node, shared capacity without double booking, allocations healed both ways),
  Neutron/OVN ports with an egress-only security group and a port pool, Glance templates with hash-checked downloads,
  oslo.messaging notifications, secure RBAC policy defaults.
- Disk size: a claim that asks for more than the template's scratch disk grows it online.
- Operations: `sandredu-status upgrade check`, `sandredu-manage db sync|version|purge`, `host list|disable|enable|
  delete`, `events verify`, `data-path host-key`, `openstack sandbox event export` (the whole log with its hash
  chain), `GET /healthcheck`, `GET /v1/metrics` (Prometheus text), conductor leases for running several conductors,
  an orphan sweep, host liveness from agent reports, warm-build pauses in the hosts API and metrics, interrupted
  deletes finished by the reconciler.
- Clients: an `openstack sandbox ...` OSC plugin, a Python client, and openstacksdk support (`sandredu.sdk`).
- Deployment: a Kolla image set and Kolla-Ansible role (out of tree), and a manual install guide with systemd units.

### Security
- Reviewed on 2026-11-07; all 12 findings fixed and checked (docs/report.md, section 7): the data path checks the
  length and signature before reading a body and caps connections; a warm claim books a larger disk in Placement
  first and disk counts against a `sandbox_disk_gb` quota; only TCP through the egress proxy and DNS leave a
  sandbox, and names claimed in SNI or Host are checked; guest events, egress connections, execs and request bodies
  are bounded; users' Keystone tokens stay at the API; engines never follow links in files a VMM can write; a
  requested network is checked as the caller sees it; each agent holds only its own data path key and signs its
  reports, so one compromised host cannot act for another (issue #11).
- The egress proxy refuses link-local destinations, such as the cloud's metadata service at 169.254.169.254,
  except DNS to the sandbox's resolver, also when a name in Host or SNI resolves to one (found after the review,
  2026-11-07; the name case by a second review of the day's changes).

### Reliability and speed (found by deploying, measuring and soaking on 2025.1, and by code reviews)
- A delete that lands as a cold build ends leaves the row deleted and the create answers 409; a deferred destroy is
  carried out also when the start fails; a destroy waits for a cleanup another thread runs and runs it again if it
  failed; a sandbox counts as gone from its host only when two reports in a row miss it; a disk growth whose write
  timed out writes the old size back (sixth code review of 2026-11-07). From the seventh: that take-back only
  undoes its own write, a failed cold build is destroyed also when Placement fails, a destroy waits less than its
  caller, the report loop's cleanups run four at a time and failed ones are tried again once a minute for an hour.
  From the eighth: the take-back goes by the generation the timed-out write was sent at and only while the same
  claim holds the VM (a late write fails on it), and failed Neutron port lookups, port deletes and vmm calls are tried
  again instead of only logged. From the ninth: a failed warm fill is reported also when its cleanup fails, the
  take-back checks the claim before each write, and a cleanup that failed at agent start is tried again.
- Owner processes start about 23 ms sooner on the bare host (cold owner start 73.5 to 73.7 ms median, against 96.7
  ms): built-in engines load without a stevedore entry point lookup (12 ms), and the VMM API client no longer imports
  http.client (8.7 ms). And sandredu-vmm keeps two owner processes started ahead of need (`[agent] vmm_standby`,
  Kolla `sandredu_vmm_standby`, which the agent sends the vmm): an owner start through the vmm took 22.8 ms instead
  of 79.9 ms on the bare host.
- The agent's data path answered each keep-alive call after a 40 ms Nagle and delayed-ACK stall (41 ms per call on
  loopback, every 4th exec on 2025.1): one write per response and TCP_NODELAY on both ends (0.27 ms on loopback).
  The egress proxy sets TCP_NODELAY on both sides for the same reason.
- Database writers retry deadlocks (oslo.db `wrap_db_retry`); a warm claim that found every warm VM locked by other
  claims tries again before going cold. MariaDB 10.11 deadlocked 1 of 50 creates in a 10-wide burst, and a claimed
  VM then stayed in `claiming` for 10 minutes; abandoned claims are now cleaned after about 4 minutes.
- Errors rebuilt by oslo.messaging keep their own name and lose the remote traceback in API answers (a cold
  create's `NoValidHost` showed as `NoValidHost_Remote` with the conductor's traceback).
- Claims, deletes and host updates wake the warm planning at once, so used warm VMs are refilled and a drained
  host's warm VMs removed without waiting for the planning interval.
- RPC calls on OpenStack 2024.1 to 2026.1: oslo.messaging before 18.2.0 waits for replies in 0.5 s steps, so every
  call took at least half a second (504.9 ms median on 2025.1); sandredu now waits on the reply queue as 18.2.0 does
  (12.8 ms). Cold creates plus first command went from 1033.5 to 477.2 ms median on 2025.1.
- Execs longer than a minute: the Kolla role sets uWSGI's `http-timeout` and HAProxy's client and server timeouts
  for sandredu to an hour and a minute (a 75 s exec was cut after 60.3 s), and request threads on 2025.1 too.
- File reads in parts: `Range` requests answer 206 with `Content-Range`; a plain read of a file longer than one
  answer (8 MiB) answers 413 instead of a cut body; the Python client and `openstack sandbox file get` read any
  size (issue #12, checked live on 2025.1 with a 20 MiB file).
- An exec that finds its project's slots in an API process taken waits up to `[api] exec_slot_wait_ms` (2 s) for
  one before answering 429, so a burst of short commands queues instead of failing; at most half the cap waits per
  project, so waiters cannot take every thread.
- Deletes log where their time went (conductor and agent).
- A host whose agent stopped reporting and does not answer a 5 s status call is not waited for: calls to its
  sandboxes answer 503 `AgentUnavailable` within 5 s instead of a 504 after the RPC timeout, a create that claims one
  of its warm VMs goes cold at once (it waited 60 s, then up to 60 s more for the delete), and a delete finishes
  without it; the host destroys the VM when it reports again. An agent whose reports are late or dropped but that
  answers keeps being called, and the data path is still tried first, so a RabbitMQ outage does not stop direct
  calls. Placement, Neutron and Glance calls now time out (30, 30 and 60 s); keystoneauth sets none by default, so
  only a load balancer's timeout ended a hung call (Kolla's HAProxy: 1 minute).
- A sandbox is cleaned up once on its host: the vmm reports every exited owner process, also the ones the agent
  destroyed for an API delete, and each such report cost a second cleanup with a Neutron port lookup (1947 for
  1951 sandboxes in the 2025.1 soak). A report built just before a delete finished no longer names the sandbox an
  orphan (the conductor waits a minute; 15 false warnings in 25 minutes).
- Deletes no longer wait for Neutron: a returned port may take the port pool to twice its size so that refills
  reuse it, a port that does not fit is deleted in the background, and each port's renames and delete run in
  order (a delete racing a pending rename caused 22 PortNotFound warnings). Measured before: the network part was
  303 ms median of a 340 ms agent destroy.
- A destroyed sandbox's directory is removed with it also when its owner process carried the destroy out. With
  the jailer the engine removes the jail, not `<state_path>/sandboxes/<id>/`, where the owner process leaves its
  control socket; the second cleanup removed it until cleanups ran once, and then the agent warned `does not
  answer` every 20 s for each sandbox deleted in the last hour (554 directories 5 minutes into a soak on
  2025.1). The agent also keeps the event log when the owner process could not move it, and reads a deleted
  sandbox's events from the archive when a stale socket refuses the connection (such reads failed on jailed
  hosts while the directories were left).
- Kolla images make `[oslo_concurrency] lock_path` (`/var/lib/sandredu/tmp`) for the service user, and the start
  hook fixes its owner: a root process that needed it first (a script run with `podman exec` before the API's
  first RPC call) left it root's, and every create and delete of the API then answered 500 (oslo.messaging's
  reply-queue manager could not make its lock file).
- `[seam] warm_max_per_template` (default 0, off; proposal P21): the default seam sizes warm sets from demand,
  the fewest warm VMs over the hosts that hold the template whose Erlang loss is within
  `[seam] warm_cold_share` (5 %), from the creates of the last `[seam] warm_window_s` counted in the database
  (migration 0007 indexes `claimed_at`). The conductor's in-memory claim and miss counts for the seam (they only
  grew, per conductor) are gone; the remote seam gets the database's counts.
- `[agent] rename_pool_ports` (default `false`, proposal P24): `false` takes the two Neutron port renames off every recycled
  port, and a returned port goes back into the pool as soon as OVN has released its conntrack zone
  (issue #20). On 2026.2 with two clients: cold creates 490.2 ms median instead of about 3.5 s, every one with
  a pool port, 3.1 times as many cycles in the same time, less Neutron CPU (proposal P24). The agent's start-up garbage collection no longer deletes a port an OVS interface uses,
  and a cleanup without a handle also finds the port through its interface.
- `[DEFAULT] malloc_arena_max` (default 0, off; proposal P25): caps glibc malloc's arenas in the API, conductor
  and agent (`mallopt(M_ARENA_MAX)`). With 2 in a 4-hour soak on 2026.2 the conductor's free memory in its arenas
  stayed at 4 to 7 MiB instead of 40 to 51 and its RSS about 40 MB lower and nearly flat, at 2.5 % fewer cycles;
  the API's RSS grew faster (issue #17).
- Hosts in different `[placement] capacity_mode`s work together: each agent reports its mode, and the scheduler
  asks Placement once per mode in use and books each host in its own classes; before, the conductor used its own
  mode for every host, so a host in another mode was never offered (found with a second host, issue #21). And
  sandredu's own classes go in one Placement request group, so one sandredu provider gives a sandbox's disk and
  slot (with two under one compute node, Placement split them and the sandbox was booked on the wrong host).
  Agents put `CUSTOM_SANDREDU_MODE_<MODE>` on their provider; with several modes in use each query forbids the
  other modes' traits, so their hosts cannot fill Placement's answer (cut at 50). A question about one host (warm
  planning) stays in its tree (`in_tree1`, named by the child's UUID the conductor computes), so a host is never
  left out of a cut answer. A reported mode that is
  not one counts as the conductor's, and `sandredu-manage host delete` removes a root provider only if it is the
  one sandredu made for that host.
- Deleted rows are purged: the conductor removes rows of sandboxes deleted more than 30 days ago about once an
  hour (`[conductor] purge_deleted_after_days`, 0 to keep them), in batches through a new index (migration 0005);
  the 2025.1 soak deleted about 5700 sandboxes an hour, and their rows stayed until an operator purged them.
- A warm sandbox deleted right after its create no longer leaves its Placement allocation behind: the move of the
  allocation to its owner, sent after the create's answer, wrote it again when the delete had removed it (seen
  twice in the 2025.1 soak's first hour; the reconciler removed them within a minute).
- From a second review of the day's fixes: a destroy that reaches a host while the sandbox is still starting is
  carried out when the start ends (it found nothing to stop, and later destroys were skipped for an hour while the VM
  ran); two destroys at once clean up once; reports list sandboxes being started, so a late report no longer marks a
  new sandbox gone; a warm VM whose claim failed is deleted before the cold path (it needs the room) unless its host
  is down; post_claim runs once, taken with a compare-and-set on a new column (migration 0006), so two conductors
  never both send create.end for one warm claim, and one a stopped conductor left unfinished is taken over after 15
  minutes; the liveness probe sends once per host at a time and fails at once with the broker down; a Placement
  timeout answers 503 and takes back a write it may have hidden, and allocations without a sandbox row go after 5
  minutes.
- Fewer messages: the conductor that holds the warm-planning lease wakes its own planning instead of sending a
  fanout on every claim and delete; the others send at most one fanout a second (about 2.5 a second in the 2025.1
  soak, which RabbitMQ's stream fanout queues keep for their retention time).
- From a fifth review: a sandbox deleted during its cold build stays deleted (it came back as error and billing got
  two delete.end), and the create answers 409 `SandboxDestroyed`; a failing delete after a failed claim no longer
  ends the create; reports and the conductor's "gone" check no longer race starts; a Placement outage during a disk
  growth answers 503.
- No more sandboxes with a dead port: a cleanup racing a port's return to the pool could delete the pooled port, and
  the next sandbox that took it waited 30 s for OVN and had no network (11 of the 3888 sandboxes the 2025.1 soak had
  created when its rows were read). Ports in the pool are never deleted by a cleanup that looks up a sandbox's port, a
  repeated destroy of a destroyed sandbox does nothing, and a pool port that Neutron no longer has is replaced after
  2 s.


- When Placement, Neutron, Glance, Keystone or the database does not answer, the API answers 503 (retry later)
  instead of a 500 whose detail named the internal address; the log keeps the details. Other unexpected errors
  answer 500 with the error's class only, as Nova does; their message stays in the log under the request id.
- `kill -USR2 <pid>` writes every thread's stack to the stderr of the agent, conductor, vmm or an owner process,
  on the signal Nova's Guru Meditation report answers (Python's faulthandler, no new dependency). `kill -USR1 <pid>`
  writes a memory report that compares with the one before it: RSS, malloc's free bytes, Python objects by type, and
  the allocation sites that grew when the service runs with `PYTHONTRACEMALLOC=1`.

### Upgrade notes
- `[agent] prefault_cold` defaults to `false`: a cold create answers without running the template's warm-up
  command (about 140 ms sooner on 2026.2), and its first command takes about 90 ms longer when it is that same
  command (issue #15). Set it to `true` to keep the old behaviour.
- `[agent] park_pool_ports` is new and off; see Known limits for when to turn it on.
- `[agent] rename_pool_ports` is new and off: recycled pool ports are no longer renamed in Neutron, so a sandbox's
  port keeps its pool name and `openstack port list --device-id <sandbox>` finds nothing; set it to `true` to keep
  the renames. `[seam] warm_max_per_template` is new and 0 (the old behaviour). `[DEFAULT] malloc_arena_max` is new
  and 0 (glibc's default).
- Migration `0007_sandbox_claimed_idx` adds an index on `sandboxes.claimed_at`: run `sandredu-manage db sync`.
- Hosts in different `[placement] capacity_mode`s need every agent and the conductor on 0.1.0; agents now put
  `CUSTOM_SANDREDU_MODE_<MODE>` on their provider (`sandredu-status upgrade check` warns about agents that
  report no mode).

### Documentation
- A user guide for agent developers (`docs/user/guide.md`) and an OpenAPI 3.1 description of the API
  (`docs/reference/openapi.yaml`, kept in step with the code by unit tests).
- Troubleshooting rows for the day's findings; release differences for 2025.1 in the Kolla guides; drafted
  upstream patches for oslo.messaging (a 2025.1 backport of the reply-wait fix) and Kolla-Ansible (`http-timeout`).
- A page for Nova operators (`docs/admin/for-nova-operators.md`), a production checklist and a contents list in the
  operator guide, a glossary (`docs/glossary.md`), and indexes of the scripts and tools.
- 30 statements that later changes had made untrue were corrected against the code; a link and anchor check
  (`tools/check_docs.py`) runs in CI.
- A configuration reference (`docs/reference/config.md`) and a CLI reference (`docs/reference/cli.md`), generated
  from the code and checked by CI; every `openstack sandbox` option has a help text.
- Line citations of sandredu's own code in the docs were moved to where their lines are now, and checked against the
  sentences where the code had changed; `tools/check_citations.py` follows each citation from the commit that
  added it.
- Issue #19's advice (`park_pool_ports`, `mdevctl`) in the manual install guide and the page for Nova operators.
- Tools: `tools/soak_compare.py` (two soaks' RSS slopes), `tools/release_body.py` (a release body with links at
  the tag), and `tools/create_timings.py` shows what the timed parts of a cold create leave over (issue #16: 0.5 ms
  median of 267 ms in a 4-hour soak).
- P24's safety on 2025.1: OVN 25.03.1 releases a port's conntrack zone with the same code as 26.03.0 (read in the
  code, `docs/network.md`; not checked live on 2025.1).

### Measured (single node, nested KVM)
Create to the first command (`node -v`) succeeding, medians (p95), as the README's table gives them with their
conditions: OpenStack 2025.1 with the fixes of the morning of 2026-11-07, 2026.2 on 306dece late that day.
- Warm, quiet host: 39.0 ms (76.9) Firecracker and 38.7 ms (55.1) Cloud Hypervisor on 2025.1; 47.5 ms (125.8) and
  45.4 ms (85.5) on 2026.2 (100 runs each). With the previous claim's warm VM still being rebuilt: 45.0 / 45.1 ms on
  2025.1, 40.8 / 38.4 ms on 2026.2.
- Cold, the template's snapshot built: 477.2 ms on 2025.1, 451.5 ms on 2026.2 (10 runs).
- 10 creates at once, warm: 239.2 ms (353.3) on 2025.1, 295.6 ms (455.8) on 2026.2.
- Exec on a running sandbox: 5.89 / 5.04 ms on 2025.1, 6.83 / 6.06 ms on 2026.2 (200 runs each).
- On the final code (f74ac4c, 2026.2, default settings, 2026-11-08, neutron-server still busy after the A-B runs):
  warm 54.3 / 49.8 ms on a quiet host and 50.5 / 52.1 ms with the refill in flight, cold 514.1 ms, 10 at once
  301.8 ms, exec 8.71 / 7.62 ms.
- Under churn on 2026.2 (two clients, A-B-A): `[agent] rename_pool_ports = false` took cold creates from about
  3.5 s to 490.2 ms median and ran 3.1 times as many cycles. 4 hours that way (`park_pool_ports` on): 42211 cycles,
  no failure, no warning in any sandredu log, every cold create from the pool (498.5 ms median in the conductor).
- On main before the release (b3bd4cd, 2026.2, quiet host, 2026-11-12): cold create plus `node -v` 438.6 ms
  (Firecracker) and 446.0 ms (Cloud Hypervisor) median, 20 runs each.
- 8 hours on 2025.1 at two clients: 42798 create, command, file and delete cycles, no failure.
- 8 hours on 2026.2 at two clients on the release code: 28322 cycles, no failure, no warning in any sandredu log;
  deletes 123.9 ms median in the conductor; Nova's libvirtd at 20 threads with `[agent] park_pool_ports` on.
- 4 hours on 2026.2 at two clients with `[DEFAULT] malloc_arena_max = 2`: 41135 cycles, no failure, no warning.

### Known limits
- Tested on one machine: two agents ran side by side in one VM, two machines have not. OpenStack 2025.1 and 2026.2 were both deployed with
  Kolla-Ansible and measured in the test VM.
- Fork answers 501 until it works end to end; the kernelless engine is specified, not built.
- Exec is synchronous (a long command holds an API worker; capped per project and per sandbox).
- Upgrading owner-process code on a host ends its sandboxes; drain the host first.
- On a host where Nova runs with libvirt 10.0 (Kolla's Ubuntu Noble `nova_libvirt`), each sandbox's network
  device that leaves the host's namespace makes libvirtd start an `mdevctl` thread; in the test VM they piled up
  until libvirtd could not fork and nova-compute failed (issue #19). Without vGPUs, take `mdevctl` out of the
  `nova_libvirt` image (no pile-up in the test VM), and `[agent] park_pool_ports` (new, off by default) keeps a
  recycled port's OVS interface so that sandboxes on pool ports raise no such event.

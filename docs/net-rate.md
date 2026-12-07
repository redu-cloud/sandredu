# A sandbox's bandwidth cap, and counting its traffic (29 Nov 2026)

Asked for redu's paid sandboxes (29 Nov 2026): an agent with no account pays
for a sandbox with open outbound internet and public URLs, so each paid sandbox needs a bandwidth cap (100 Mbit/s by
default) and a data cap (5 GB, counted from the engine's egress log). This note is the engine's part: the cap, and
what the egress log counts. redu's side is in redu.md, section 16.

## The option

- `net_rate_mbit` in `POST /v1/sandboxes`: a whole number of Mbit/s (1 Mbit = 1,000,000 bits), from 1 to 10000, the
  same each way on the sandbox's NIC. `null` or absent: no cap, and the sandbox is made exactly as before, with no
  extra request to Firecracker (code: `sandredu/api/app.py` `_net_rate`, `sandredu/engines/base.py` `net_rate_mbit`).
- Refused with 400 before anything is claimed: a value that is not such a number (`0`, `10001`, `"100"`, `true`,
  `2.5`), or a template whose engine cannot cap. Of the built-in engines only `firecracker` can
  (`sandredu/engines/__init__.py` `can_limit_net`).
- Recorded as the sandbox's `decision.net_rate_mbit` (a warm claim's once its owner process said its VM has it, a
  cold create's when its row is made, before the build that sets it), and shown in every read of the sandbox as
  `net_rate_mbit` (`null`: none). A create answers 201 only when the owner process said its VM has the cap.
- A fork keeps its parent's cap unless the fork's body names `net_rate_mbit` (`null` for none), as it keeps the
  parent's rules and idle pause: leaving the field out never uncaps a fork. A create from a saved snapshot has only the
  cap its body names: absent means none, whatever the snapshot's sandbox had (the restore removes the cap the snapshot
  carries). Whoever writes the body decides the cap, so a reseller sets the field itself and never passes on its
  customer's.
- A running sandbox's cap cannot be changed (no action for it yet).
- Inside the engine, an owner process given no cap at all (an agent from before caps writes no key, a conductor from
  before passes none) keeps the cap its snapshot carries, none for a template's; only an explicit `null` removes one
  (`sandredu/shim/core.py` `SNAPSHOT_CAP`).

## How it holds (Firecracker)

Firecracker has a rate limiter per direction on a network interface: `rx` limits what the guest receives, `tx` what
it sends. Each is a token bucket of bytes that refills `size` tokens every `refill_time` ms
(firecracker@v1.17.0:src/firecracker/swagger/firecracker.yaml:1798-1827). The engine gives both the same bucket
(code: `sandredu/engines/firecracker.py` `rate_limiter`):

- `refill_time` 100 ms and `size` 100 ms of traffic at the cap: 1,250,000 bytes at 100 Mbit/s. The rate is exact
  (`size / refill_time` = mbit x 125 bytes a millisecond).
- Under 11 Mbit/s the refill time grows instead, so the bucket never holds less than 128 KiB. A frame larger than the
  bucket (the net device charges up to 65,562 bytes at once, `src/vmm/src/devices/virtio/net/mod.rs:11`) empties it
  and is logged as an error every time (`src/vmm/src/rate_limiter/mod.rs`, `reduce()`). 1 Mbit/s: 131,125 bytes every
  1049 ms.
- The bucket starts full, so a burst of `size` bytes passes at once, then the cap holds. No `one_time_burst`.

When the cap is set, by path (code: `sandredu/engines/firecracker.py` `restore`, `set_net_rate`;
`sandredu/shim/core.py` `Shim.start`, `Shim.claim`, `Shim._wake_from_disk`):

| Path | When | How |
|---|---|---|
| Cold create from a template | before the VM runs | `PUT /snapshot/load` with `resume_vm: false`, `PATCH /network-interfaces/eth0`, `PATCH /vm` `Resumed` |
| Warm VM claimed by a create | at the claim, before the claim resumes it and before the guest's claim | `PATCH /network-interfaces/eth0`. A warm VM waits paused, or runs idle where `[agent] keep_warm_running` keeps it running (public templates by default); either way no code of the owner's runs before the guest's claim |
| Fork, create from a snapshot | before the VM runs | as a cold create; without a cap, a cap the snapshot carries is removed the same way (a bucket of size 0) |
| Wake from a suspend (owner, idle suspend, inbound traffic) | before the VM runs again | as a cold create |
| Pause, resume, resize, a warm VM's move onto the owner's network | nothing to do | the limiters live in the Firecracker process |
| Template build | never | its snapshot would carry a limiter into every clone, capped or not |

Why a PATCH (code, firecracker@v1.17.0):

- A snapshot load cannot set a limiter: `network_overrides` takes `iface_id` and `host_dev_name` only
  (`src/firecracker/swagger/firecracker.yaml:1697-1713`).
- The net device comes back with the limiters its snapshot holds (`src/vmm/src/devices/virtio/net/persist.rs:96-97`):
  none in a template's snapshot, the sandbox's cap in a user or suspend snapshot. The engine records that cap in the
  snapshot's meta (`net_rate_mbit`), so a restore knows what it starts with.
- `PATCH /network-interfaces/{id}` is post-boot only and answered whatever the vCPUs' state
  (`src/firecracker/swagger/firecracker.yaml:736-763`; `src/vmm/src/rpc_interface.rs:838`). It swaps the token
  buckets and nothing else (`src/vmm/src/rate_limiter/mod.rs:475-486`), so it needs no system call that Firecracker's
  seccomp filters would refuse (measured too, below).
- A sandbox without a NIC needs no limiter: nothing passes. Its cap is recorded all the same.

What the cap covers: every frame through the sandbox's NIC, whatever its protocol and whoever opened the connection
(the guest's TCP through the egress proxy, DNS, UDP and ICMP where `[agent] egress_non_tcp = all`, and replies on
connections to the sandbox's address, such as a public URL served through its floating IP). It does not cover the
guest channel (vsock): commands, files, terminals and SSH through the engine's proxy go through the owner process,
not the NIC (**inferred** from the code: `sandredu/shim/core.py` `stream_serve` relays over the guest agent's vsock
connection; a transfer over SSH while capped would settle it).

## Never answered without the cap it asked for

With every component on this release, no path runs a capped sandbox without its cap (code above; the review of
55a9bfc..80b9ea5 found none). During a rollout or a rollback some are older, and then (code):

- **An API worker from before** ignores the field: it answers 201 with no cap and no `net_rate_mbit` key, and its fork
  drops the parent's cap. Nothing in the engine can catch that, so the caller compares `sandbox.net_rate_mbit` in the
  201 with what it asked, and deletes the sandbox and retries when they differ (docs/redu.md, section 16).
- An owner process from before caps (an old `sandredu_vmm` image) ignores the cap; its start and claim answers then
  lack `net_rate_mbit`, and the agent fails the start or the claim (`sandredu/agent/manager.py`). A cold start fails
  before the claim, so no env or command reaches the VM; a warm claim fails after the old owner process resumed the VM
  and passed the env, and the API deletes the VM.
- An agent from before refuses a claim that names `net_rate_mbit` (an unknown argument, over RPC and the data path
  alike). A cold build by it answers without the field, and the conductor fails and destroys that build; its VM
  meanwhile has the cap its snapshot carries (`SNAPSHOT_CAP`), none for a template.
- A conductor from before builds without the cap: the owner process keeps the cap the snapshot carries (a fork's
  parent's), and the API deletes the sandbox and answers 500.
- A warm claim that fails goes to the cold path, as any failed claim does, and its warm VM is deleted; on such a host
  the cold path fails too. Capped creates sent before every host runs the release therefore use up warm VMs there,
  which the warm plans then refill. Send caps only once the release is on every host.
- So the engine answers a create with a cap only when the VM has it, but during a rollout a VM may run without it,
  with no command of the caller's, until it is deleted. Creates without a cap are not affected.
- An engine that cannot cap refuses before anything runs. One that says it caps but restores without the cap has its
  VM ended before it is handed out (`Shim._net_rate_held`).

## Counting a sandbox's traffic (the egress log)

The question: with redu's egress policy `default_action: allow` and one deny rule on ports 25, 465 and 587, does the
egress log count every outbound TCP connection, or only those a rule matched?

**Every one** (code, `sandredu/shim/egress.py` at 47ad679; measured by
`tests/unit/test_net_rate.py::test_with_default_allow_every_connection_is_logged_and_counted_not_only_rule_matches`):

- The sandbox's namespace redirects every TCP connection the guest opens, except DNS to its resolver, to the owner
  process's proxy (`sandredu/agent/network.py` `nft_rules`).
- The proxy writes `net egress.connect` for each before the rules decide (`EgressProxy._handle`), so whether a rule
  matched does not matter. With no rule matching, the default is allow.
- An allowed connection is spliced, and its `net egress.close` carries `bytes_up` and `bytes_down` (TCP payload, not
  wire bytes). A connection to 25, 465 or 587 gets `rule.deny` and moves no byte.

**But** an `egress.close` is written only when the connection ends. A data cap summing them waits for connections to
close, and one connection can move gigabytes first (5 GB in about 7 minutes at 100 Mbit/s). So the proxy now also
writes **`net egress.bytes`**: `{"bytes_up", "bytes_down", "open"}`, the bytes it carried for the sandbox, every
connection's, open ones included (code: `EgressProxy._count`, `_write_note`, `reset_totals`):

- Counted from the sandbox's start, and for a warm VM from its claim: what a warm VM's own programs sent while it
  waited in the pool is not its owner's, and a record of 0 follows at the claim when an earlier record said more.
- Written each time the totals have grown by 256 MiB since the last record, otherwise at most once a minute while they
  grow, and once more when the proxy stops (the sandbox's delete; bytes in its last moments, after that record, are
  not in it).
- Each record holds the whole total and records never go down, except to 0 at a warm claim, so a reader that misses
  one loses nothing: the latest record is the sandbox's count.
- TCP payload as the proxy carries it; a connection whose TLS the proxy ends (secrets bound to hosts) counts its
  plaintext, as its `egress.close` does.
- A slow event log never holds up a connection: the totals are counted under one lock and written under another.
- It is no activity for idle pause. redu's egress log drops kinds it does not know, so nothing changes there until
  redu reads it.

What the egress log does not count, and a data cap built on it misses (code):

1. Traffic on connections to the sandbox: replies a public URL or SSH to its floating IP sends. The namespace DNATs
   those to the guest and forwards them past the proxy (`nft_rules`, chain `pre`).
2. DNS to the subnet's resolver (UDP and TCP port 53, DNATed before the proxy's redirect). DNS tunnels are slow, but
   uncounted.
3. UDP and ICMP where `[agent] egress_non_tcp = all` (they are routed out unlogged). The default, `dns`, drops them.
4. The guest channel (vsock): commands, files, terminals, SSH through the engine's proxy. Not the NIC.

Items 1 to 3 cross the NIC, so the live byte count below counts them; a data cap reads that.

## A live byte count (`traffic`, asked by the coordinating session on 29 Nov 2026)

`GET /v1/sandboxes/{id}` answers `"traffic": {"sent_bytes": N, "received_bytes": M}`: the bytes through the sandbox's
NIC from the guest's side, read when the request comes (code: `sandredu/shim/core.py` `Shim.net_bytes`, `_tap_bytes`;
`sandredu/api/app.py` `API._net_bytes`).

- **Source:** tap0's counters in the sandbox's namespace, as the kernel keeps them. The owner process reads
  `/proc/<VMM pid>/net/dev` (the VMM runs in that namespace, so a file read, no process); with no VMM (a suspended
  sandbox) it asks `ip -s -j link show`. Not Firecracker's metrics: those start again with every VMM process, which a
  suspend ends.
- **Direction:** `sent_bytes` is what tap0 received (the guest sent it), `received_bytes` what tap0 transmitted (the
  guest was given it). Whole frames, Ethernet headers included: everything through the NIC, the proxied TCP, DNS, ARP,
  replies on connections to the sandbox, UDP and ICMP where `egress_non_tcp = all`. Not the guest channel (commands,
  files, terminals, SSH through the engine).
- **Counted from:** the sandbox's start, its namespace and tap0 being its own, made for it (`agent/network.py`
  `prepare`). A warm VM's from its claim: the claim reads the counters (one file read) and takes them off.
- **Only ever growing:** a counter that reads lower than before (its device made again) has what it had counted kept.
- **Pause and resume:** tap0 is untouched; nothing passes while paused. **measured** (below): equal before, during and
  after.
- **Suspend and wake:** tap0 stays in the namespace while the VM is gone, and the woken VM takes it again. **measured**:
  unchanged through the suspend, read with `ip` meanwhile.
- **Snapshot restore:** a sandbox made from a snapshot, or a fork, is a new sandbox with a namespace and tap0 of its
  own: its count starts at 0 and its parent's goes on. **measured** with a new tap0, as each sandbox has on a host:
  90 bytes received at its start (one frame from the host's side).
- **The owner process restarting:** the counters are the kernel's, kept by tap0, not by the owner process, so a new
  reader would find them where they were; only the warm claim's base lives in the owner process (lost, the count
  would also hold what passed while that VM waited in the pool). An owner process does not restart on its own: it ends
  with its VM, and recreating `sandredu_vmm` ends its host's sandboxes. A restart of the agent changes nothing.
- **When it is null:** in lists and in other answers (create, actions), for a sandbox not running, paused or
  suspended, and when its host does not answer within 3 s (`AgentAPI.NET_BYTES_RPC_S`): an agent or owner process from
  before this release, a host down. The read itself never fails for it. A sandbox without a NIC reads 0 and 0.
- **Cost:** one agent call per read of one sandbox (the data path or RPC), then a file read in its owner process.

## Measured

Not measured on production; nothing rolled out. **measured** on this PC (RUNLOG.md, 2026-11-29 00:07 UTC) with
`tools/check_live_net_rate.py`: production's Firecracker build (v1.17.0-redu1, sha256 as in
`firecracker/firecracker-v1.17.0-redu1-x86_64.sha256`), ubuntu-node's kernel and root filesystem, 512 MiB, no jailer,
in a user and network namespace of the tool's own (tap0 made there, no root on the host). The tool runs the real
owner process code (`Shim`) and times TCP transfers between Node.js in the guest and tap0's side. Cap 100 Mbit/s, 50
MiB each way; Mbit/s of TCP payload after the first 5 MiB (over the whole transfer in brackets, the bucket's burst
included):

| Path | Guest sends (tx) | Guest receives (rx) |
|---|---|---|
| Warm VM given the cap at its claim | 98.4 (101.3) | 96.4 (99.4) |
| Cold start with the cap | 98.3 (101.1) | 98.1 (100.9) |
| That sandbox suspended to disk and woken | 99.0 (100.6) | 98.8 (101.6) |
| No cap (200 MiB) | 17,461.8 | 7,546.0 |
| A snapshot of the capped sandbox restored without a cap (200 MiB) | 20,620.1 | 7,171.1 |

- Run again on the final code (0b32799, RUNLOG.md 2026-11-29 00:49 UTC; the engine's code unchanged since the first
  run): the capped paths 96.2 to 98.6 both ways, no cap 7,289.3 to 22,360.6, the snapshot restored without a cap
  7,306.5 to 23,596.2, the snapshot's meta 100 again, no bucket errors.
- The cap holds within 4% under it on every capped path, both ways (frame headers count against the bucket, the
  measurement counts payload). Without a cap the guest moved 7 to 20 Gbit/s on this PC, and the snapshot's cap was
  removed at its restore.
- The user snapshot's meta said `net_rate_mbit: 100`; the template's has no such key. The event logs had
  `vm.net_rate` `{"mbit": 100, "at": "claim"}` and `{"mbit": 100, "at": "start"}`, none for the sandboxes without a cap.
- No Firecracker log said a frame was larger than the bucket ("tokens from bucket").
- Cost, one run each: the PATCH at a warm claim 0.094 ms (that claim's resume took 0.260 ms against 0.036 to 0.043
  without a cap); a capped restore's PATCH and resume after the load 0.390 ms, a cap removed 0.409 ms, a capped wake
  0.218 ms.
- Firecracker's seccomp filters were on: it installs its default filters without the jailer too
  (firecracker@v1.17.0:src/firecracker/src/main.rs:380-384, docs/seccomp.md:3-4), and the redu1 build has the release
  filters compiled in (`firecracker/build-release.sh:3-4`). So the PATCH passed the filters production runs (code and
  this run).
- Not covered: the jailer's chroot, uid and cgroup (production runs them), a host's real NIC and OVN, the egress proxy
  in the path (this namespace has no `nft` redirect), and long runs.
- The live byte count (RUNLOG.md, 2026-11-29 00:59 UTC; the same tool, which gives each new sandbox a new tap0): in
  the direction of each transfer it counted 1.0011 to 1.0018 times the TCP payload (the headers), the other way 16,644
  to 119,728 bytes (the ACKs). The owner process's reading equalled `ip`'s (52,501,954 and 52,540,914 both). Pause:
  equal before, paused and after. Suspend: equal before and while suspended (read with `ip`), 90 bytes more received
  at the wake. A warm VM: tap0 had 0 and 90 before its claim, its count 0 and 0 right after. A sandbox from the
  snapshot: 0 and 90 at its start. The cap held as before (96.2 to 98.6 Mbit/s after 5 MiB).

## Rollout

- One engine release: images for `sandredu_api`, `sandredu_conductor`, `sandredu_agent` and `sandredu_vmm` (the owner
  processes set the cap and write `egress.bytes`; recreating `sandredu_vmm` ends that host's sandboxes, so drain it
  first). No migration, no new configuration option, no Kolla role change.
- Until every host runs it, a create with `net_rate_mbit` can fail (see above); creates without it are not affected.
  So redu sends the field only once the release is on every host, or treats such a failure as retryable.
- Sandboxes created before keep running as they were (no cap).

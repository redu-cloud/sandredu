# sandredu run report

Run started 2026-11-06 23:47 UTC on the development PC; this report written 2026-11-07 02:03 UTC and updated as work lands
(last update 2026-11-12 13:58 UTC, after the 0.1.0 release). Everything below is labelled **measured** (with where the raw data is),
**code** (cited in the area docs), or **inferred**. Pushed as work goes to `redu-cloud/sandredu` (D7). Its checks
run locally with `scripts/ci-local.sh` and the test suite.

## At a glance

- **Runs** on OpenStack 2025.1 (what redu runs) and 2026.2, deployed with Kolla-Ansible in a single-node test VM, and
  by hand next to it (section 1). Numbers: create to the first command about 39 to 48 ms warm, 450 to 480 ms cold,
  exec 5 to 7 ms ([README](../README.md#numbers), section 2).
- **Soaked**: 8 hours on 2025.1, 42798 cycles, no failure; 8 hours on 2026.2 on the release code (2026-11-08 00:22 to
  08:22, `park_pool_ports` on), 28322 cycles, no failure, no warning in any sandredu log, no trend (section 2).
- **Reviewed**: a security review (12 findings, all fixed) and nineteen code reviews (section 7).
- **Needs a decision** (section 4): Q17 (Nova's libvirt 10.0 under sandbox churn), Q15 (oslo.messaging's reply wait on
  redu's 2025.1), Q14 (asynchronous exec), Q18 and the proposals' defaults (P21 off, P24 on, P25 off).
- **After the soak**: a second host in dedicated mode ran in the VM (issue #21's fix, live). Without Neutron port
  renames (`rename_pool_ports = false`) cold creates under churn took 490.2 ms median instead of about 3.5 s, with
  3.1 times the throughput; a 4-hour soak that way ran 42211 cycles without a failure or a warning, so proposal
  P24 made it the default (section 2).
- **2026-11-12** (`docs/next-tasks.md` T1 to T6): P24 holds on 2025.1 in code (OVN 25.03.1 releases zones like
  26.03.0); `[DEFAULT] malloc_arena_max = 2` kept the conductor's RSS nearly flat in a 4-hour soak (P25, built off);
  on a quiet host a cold create plus `node -v` took 438.6 and 446.0 ms (Firecracker, Cloud Hypervisor), the
  guest's connect after the restore its largest part; 0.1.0 released (section 2, RUNLOG 2026-11-12).
- **Not yet run**: two machines (issue #14).

## 1. What works, and how it was checked

| Piece | Status | How it was checked |
|---|---|---|
| OpenStack 2026.2 single node | running | Kolla-Ansible 23.0.0, podman, OVN, in the libvirt VM `sandredu-aio` (8 GB, 4 vCPU, nested KVM): keystone, glance, placement, nova, neutron/OVN up; deploy took 8 min after a 4 min pull (RUNLOG 00:20) |
| OpenStack 2025.1 single node | running | Kolla-Ansible 20.6.0 and kolla 20.6.0 in the same VM (what redu runs): deployed 09:47 to 10:26 after four release differences were handled, sandredu's role ok=32 failed=0, then measured before and after the day's fixes; a first soak from 11:53 was stopped on purpose at 12:38 after 3500 cycles and 0 failures to soak the latest code, and a second ran 8 h from 12:42 with 42798 cycles and 0 failures (RUNLOG 09:47 on, 20:43) |
| sandredu deployed BY KOLLA | running | images built with `kolla-build --docker-dir`, role run with `kolla-ansible deploy --playbook`: API (uWSGI), conductor, agent, vmm containers; PLAY RECAP failed=0 (RUNLOG 00:48 to 00:50, 01:22) |
| Keystone | working | catalog entry `sandredu`/`sandbox`; every call through keystonemiddleware with a real token; version discovery unauthenticated (Kolla health check); quotas through unified limits (registered limits created by the role; over-quota create returned 413, RUNLOG 02:22, again 02:37 and 02:43 with sandredu's limits cache); quota cost on the create path 3 ms median (RUNLOG 02:43 to 02:48) |
| Placement | working | child provider `sandredu-aio:sandredu` under Nova's compute node with custom inventory and traits; sandbox allocations typed `SANDBOX` on both providers; capacity enforced (the warm planner stopped at the local-disk limit) (RUNLOG 00:48, 01:17); no double booking with Nova: allocation candidates offered exactly the memory the sandboxes left free (RUNLOG 04:05) |
| Neutron / OVN | working | a Neutron port per sandbox bound to the host, OVS internal port in the sandbox netns, `ovn-installed=true`; HTTPS from inside the guest (RUNLOG 01:04) |
| Glance | working | template rootfs (raw) and kernel (aki) in Glance, pulled once per image to local disk by the agent and shared by the templates using it (RUNLOG 03:47 to 03:51) |
| Firecracker engine | working | snapshot/restore, pause/resume, jailer + per-VM cgroup v2 limits, VMGenID kernel 6.18 (functional test on the host; RUNLOG 01:44 in the VM). Fork is off: the API refuses it with 501 until it works end to end (`sandredu/api/app.py:752-755`, unit test `test_fork_is_refused_until_it_works`; section 3) |
| Cloud Hypervisor engine | working | same interface, guest agent, owner process, network and event log as Firecracker; host comparison 30 runs each; in the VM a CH template serves warm claims, `node -v`, HTTPS egress and all event sources (RUNLOG 02:24 to 02:29) |
| Cloud Hypervisor confinement | working | Landlock, per-VM cgroup v2 limits, uid 42500 without capabilities; in the VM: uid, CapEff 0, NoNewPrivs, seccomp, cpu.max/memory.max checked on a claimed sandbox, Landlock refused a world-readable file outside the sandbox directory (RUNLOG 03:16 to 03:26) |
| Host drain and template GC | working | `PATCH /v1/hosts/<name> {"disabled": true}` drains a host (unit test); deleted templates' files and snapshots are removed from hosts (VM: 4 templates and 4 snapshots pruned, the 2 active kept, RUNLOG 03:27) |
| Direct data path (P14) | working | API to agent over HMAC-signed HTTP for claim, exec, files, actions, events; RPC fallback; unit tests including the whole stack over HTTP; deployed by Kolla and measured in the VM (RUNLOG 03:04 to 03:13); over TLS (`sandredu_enable_tls_backend`, a test CA) deployed by Kolla on 2026.2 and checked: the agent serves HTTPS only, exec 200 of 200 at 5.74 ms median against 5.42 plain, no fallback to RPC; reverted after (RUNLOG 2026-11-07 23:34 to 23:58) |
| Two sandbox hosts | checked in one VM | a second agent and vmm beside the first, as host `sandredu-aio-2` in shared mode under the same Nova compute node, without a sandbox network (`scripts/vm/two-hosts-run.sh`): warm sets on both, a burst of 4 creates split 2 and 2, a drained host's warm VMs gone in 4.0 s, a stopped agent's host down after 56.5 s with creates going to the other, back 2.1 s after it started (RUNLOG 2026-11-07 23:58 to 00:18). Two machines have not run. It found two scheduler faults, fixed on main and not yet checked live: allocations split between two sandredu providers under one compute node (a110e7d), and hosts in another `capacity_mode` than the conductor's never offered (3f73c23, issue #21) |
| Guest MTU | working | guests on the Geneve network report MTU 1442, set at warm fill (RUNLOG 02:59) |
| Guest agent (Rust) | working | PID 1 with overlay root; exec, files, clock and entropy at claim, over vsock |
| Owner process + event log + rules | working | API, network and in-guest crossings in one hash-chained, ordered log; rules on exec, egress hosts and guest process events (kill); verified chains (RUNLOG 00:24, 01:30, 02:07) |
| Egress proxy | working | SNI/Host of every guest TCP connection logged, rule `no-example` refused example.com (RUNLOG 01:30) |
| Survive agent restarts (P9) | working | `sandredu_vmm` owns the VMs; a running sandbox kept its file and answered after `systemctl restart kolla-sandredu_agent-container` (RUNLOG 01:22) |
| The seam (D4) | working | all size, placement and warm-set decisions go through `DecisionSeam`; default plugin from config; a `remote` plugin lets a model service decide (size from a pushed policy, place and warm sets with timeouts and fallback, batched observations), unit-tested against a fake model service (`docs/redu.md` §1) |
| Tests | passing | 353 tests at 3f73c23 (2026-11-08 00:33; 328 at 5473bc3 on 2026-11-07 18:22, when the coverage below was measured): unit tests of the whole stack in-process with fakes (real oslo.messaging fake driver, the data path over real HTTP and TLS, the owner process over its real socket, the remote seam against a fake model service, a guard that nothing is kept per sandbox), and 7 functional tests with real Firecracker and Cloud Hypervisor on the host, one of them the agent through the vmm and its standby; line coverage 81 % of `sandredu/`; CI on Python 3.10 (2025.1 constraints) and 3.12 (2026.2, master) |
| Security review | 12 of 12 fixed | a read-only review on 2026-11-07 reported 12 findings (1 high); each was checked before its fix, and the fixes that touch the running system were measured in the VM before and after (section 7) |
| Code reviews | fixed, gaps named | nineteen read-only reviews of later changes and one of the deploy itself; every finding fixed with a test that fails on the code before, except named gaps: two rare ones (fifteenth review), one inferred point (eighteenth), and three small ones in opt-in P21 (nineteenth); from the tenth to the seventeenth none found anything blocking, and the eighteenth and nineteenth found medium problems in commits not yet deployed, fixed before deploying (section 7) |
| Upstream patches | drafted + tested | nova audit fix (new test fails without, passes with); placement 1.40 (full suite 1734 passed); Kolla-Ansible podman volume comparison (new test fails without, 138 podman worker tests pass with); later: an oslo.messaging backport of the reply-wait fix for 2025.1 (clean cherry-pick, tests not run) and a Kolla-Ansible `http-timeout` option (template rendered) (`docs/upstream-patches/`) |

## 2. The numbers

Create to first command, the ComputeSDK way (wall clock from the create request to `node -v` succeeding), one at a
time, through the full service in the VM.

**Current, OpenStack 2025.1** (what redu runs: the same VM redeployed with Kolla-Ansible 20.6.0, MariaDB 10.11;
2026-11-07 with every fix of the day, deployed 11:28 and 11:49; raw files `vm_2025.1_post_fix_*.json`, index in
`docs/measurements/README.md`). "Quiet host": each create waits until the previous claim's warm VM is rebuilt;
"refill in flight": each create follows the previous one at once, so it shares the 4 vCPUs with that rebuild
(claims refill the warm set at once since 140e16e).

| Case | n | median | p95 | raw |
|---|---|---|---|---|
| warm, Firecracker, quiet host | 100 | **39.0 ms** | 76.9 ms | `..._fc_100_settled.json` |
| warm, Cloud Hypervisor, quiet host | 100 | **38.7 ms** | 55.1 ms | `..._ch_100_settled.json` |
| warm, Firecracker / Cloud Hypervisor, refill in flight | 100 each | 45.0 / 45.1 ms | 109.2 / 76.1 ms | `..._fc_100.json`, `..._ch_100.json` |
| cold, port from the pool | 10 | 477.2 ms | (the first also built the snapshot: 2820 ms) | `..._cold_10.json` |
| 10 at once, 5 rounds | 47 of 50 ok | 239.2 ms | 353.3 ms | `..._burst_10x5.json` (one 429, since fixed, and its leaked sandbox: RUNLOG 11:50) |
| exec `true`, Firecracker / Cloud Hypervisor | 200 each | **5.89 / 5.04 ms** | 13.11 / 9.75 ms | `..._exec_fc.json`, `..._exec_ch.json` |
| first exec after an idle pause, Firecracker / Cloud Hypervisor | 10 each | 13.5 / 13.0 ms | | `..._idle_resume_*.json` |
| bare RPC call, API to conductor | 30 | 12.8 ms | | `..._rpc.json` |

The same cloud before the day's fixes (10:32 to 11:21, `vm_2025.1_pre_fix_*.json`): warm 45.8 / 45.6 ms on a quiet
host; every 4th exec took about 45 ms (p95 46.2 / 48.9 ms), a Nagle and delayed-ACK stall on the data path;
cold 1033.5 ms and every RPC call 504.9 ms, oslo.messaging's 0.5 s reply poll; a 75 s exec was cut after 60.3 s by
uWSGI's HTTP router; a burst had a deadlock answer 500. Section 5 has the general lessons.

**Over hours, OpenStack 2025.1** (8 h at concurrency 2 on 71fcffc, 2026-11-07 12:42 to 20:42, raw files
`vm_2025.1_soak2_*`, RUNLOG 20:43): 42798 cycles of create, `node -v`, a file written and read back, and delete, with
0 failures. 24217 creates were warm and 18581 cold: a warm set of 2 VMs does not keep up with 1.5 creates a second
([warm set sizing](admin/operator-guide.md#warm-sets)). Medians per 2500-cycle window: create 37.6 to 61.1 ms (p95 2.5 to 2.7 s, the
cold creates that waited for Neutron), first command 25.8 to 29.9 ms, files 37.1 to 43.0 ms, delete 423 to 527 ms;
no trend over the 8 hours. After the first 15 minutes the agent's memory grew 9.9 MB/h, the API's 4.8 MB/h and the
conductor's 0.7 MB/h, with threads and descriptors flat (section 3). Deletes then cleaned every sandbox up twice
on the host and waited for a Neutron port delete. The fixes were deployed after the soak, and a 20-minute soak at
the same concurrency followed (raw files `vm_2025.1_postfix_*`, RUNLOG 20:56 and 21:10): 2075 cycles, 0 failures;
deletes 137.6 ms median in the conductor (440.0 before) with the network part at 30.0 ms (331.6), no sandbox
cleaned twice, no false orphan, no cold create left without a network (97 before), no fanout message. It also
found a regression of those fixes: with the jailer every deleted sandbox left its directory behind, and the agent
warned about each every 20 s (fixed in 038ba87 and a31dc3f, RUNLOG 20:51). Half its creates were cold: faster
deletes let the two clients create faster than a warm set of 2 refills.

**Over hours, OpenStack 2026.2, the release soak** (8 h at concurrency 2 on 306dece with `[agent] park_pool_ports` on
and a port pool of 6, 2026-11-08 00:22 to 08:22, raw files `vm_2026.2_release_soak_*`, RUNLOG 2026-11-08 08:22):
28322 cycles, 0 failures, and no WARNING or ERROR line in the agent's, conductor's or API's log. 12343 creates were warm
and 15979 cold (56.4 %). Medians per 1500-cycle window, with no trend over the 8 hours: create 337.4 to 409.4 ms (p95
4.7 to 5.0 s), exec 104.8 to 108.8 ms (the first command of a cold sandbox, now that `prefault_cold` is off, is most of
it: warm 27 ms, cold 123 to 129 ms), files 34.6 to 38.0 ms, delete 148.5 to 166.1 ms. Cold creates took 3375.7 ms
median, 2933.3 ms of it the port step (only 3658 of 15979 found a pool port; issue #20); warm claims spent 6.0 ms in
the API's checks, 6.2 ms in the database and 5.1 ms in the agent. Deletes took 123.9 ms median in the conductor (p99
231.0), no sandbox was destroyed twice, and the end state held exactly the warm VMs' allocations and ports. Nova's
libvirtd stayed at 20 to 21 threads with at most one `mdevctl` thread (2025.1 without parking reached the
container's 2048-process limit in 41 minutes). After the first 15 minutes the API's memory grew 7.5 MB/h over its 7
processes, the conductor's 2.8 MB/h and the agent's 2.6 MB/h, threads and descriptors flat; the memory reports put
the conductor's and agent's growth in memory malloc keeps in its arenas after it is freed, with Python's tracked
objects flat (section 3, issue #17).

**After the release soak, on its final code (f74ac4c, 2026-11-08 08:25 to 09:55, two clients, 15 minutes per arm,
`park_pool_ports` on; RUNLOG 09:21 and 09:55).** `[agent] rename_pool_ports` on, off, on: 884, 2728 and 843 cycles,
none failed; 134 of 504, 1349 of 1349 and 127 of 481 cold creates found a pool port; the cold port step 3053.8, 0.5
and 3101.8 ms median and cold creates 3528.2, 490.2 and 3510.4 ms; neutron-server 956.0, 657.9 and 927.7 CPU seconds,
so without the renames about a quarter of the Neutron CPU per cycle. In every arm `tools/check_zone_flush.py` found
each port's conntrack entries (DNS and an established TLS connection) gone once OVN had removed the zone's key (0.27
to 0.95 s after the delete). Warm sets from demand (`[seam] warm_max_per_template = 8`, proposal P21): 45.9 % cold
with renames and 39.4 % without, against about 57 % and 49.5 % with the fixed set of 2.

**4 hours without the port renames (f74ac4c, 2026-11-08 10:09 to 14:09, two clients, `park_pool_ports` on, a pool
of 6; RUNLOG 14:15, files `vm_2026.2_renames_off_soak_*`).** 42211 cycles, none failed (21592 warm, 20619 cold),
against 28322 in the 8-hour release soak with renames. Every cold create took a recycled pool port (port step 0.6 ms
median) and the conductor's cold create took 498.5 ms median (p90 655.8), against 3375.7 (4765.6) with renames. No
WARNING or ERROR in any sandredu log, no port whose conntrack zone stayed, and the zone checks before and after (3
rounds each) found every entry gone once the zone's key was. libvirtd stayed at 20 to 21 threads. After the first 15
minutes the API's memory grew 6.8 MB/h, the conductor's 2.7 and the agent's 5.2, at about 3 times the release soak's
cycles per hour and with the same pattern (issue #17). Warm creates took about 36 ms median against 28 in the
release soak, with the CPU busier (93.3 % against 67.2 % median; **inferred** cause). The shipped defaults (renames
off and `park_pool_ports` off; every earlier run in this VM had parking on, issue #19) then ran 5 minutes at two
clients on 9a86cd5: 797 cycles, none failed, 396 of 396 cold creates from the pool at 592.5 ms median, no warning,
the zone check clean, and libvirtd at 20 to 21 threads with at most one `mdevctl` thread (RUNLOG 14:21 to 14:37).

**Where a cold create's owner start goes** (the 20619 cold creates of that soak, medians, RUNLOG 14:45; issue #16,
closed). The agent's whole owner start took 267.0 ms: plugging the interface 60.0, `ovn-installed` 7.8, the port
0.6, the vmm's spawn 3.4, the owner's socket 5.2 and its start call 180.7, with 0.5 ms (p90 1.6) not covered by a
timer. Inside the owner's start: the restore 55.6, the guest agent's connect and first ping 88.1 (the client retries every
2 ms, `sandredu/guest_client.py:60-79`, so this is time in the guest after the restore; timed at
`sandredu/shim/core.py:238-241`), the MTU 17.0, and 12.6 left over. On a quiet host (2026-11-12, main b3bd4cd, 20
cold creates per engine, RUNLOG 2026-11-12 13:53, files `vm_2026.2_t6_*`): the owner start took 163.8 ms on
Firecracker and 179.4 on Cloud Hypervisor, the restore 31.1 and 38.7, the guest's connect and first ping 50.5 and
65.2, the MTU 11.0 and 7.6, the plug 49.0 and 44.1; cold create plus `node -v` 438.6 and 446.0 ms median (20 of 20
each). So the soak's busy CPU (about 93 %) stretched every part by about 1.6 to 1.8 times, and the guest's connect
is the largest part on a quiet host too. Neither prefault option can shorten it: both run guest commands after it
(`sandredu/shim/core.py:253-256`). What the guest does in those 50 ms (resuming its vCPUs, faulting in pages,
handling the vsock reset) is **inferred**; timing inside the guest would settle it.

**OpenStack 2026.2 on the release code** (306dece, measured 23:10 to 23:20 on an idle host, `prefault_cold` off,
raw files `vm_2026.2_release_*`, RUNLOG 23:10; the day's fixes on 7b9a82e at 22:29 to 23:07 in
`vm_2026.2_final_*`, RUNLOG 23:07):

| Case | n | median | p95 | raw |
|---|---|---|---|---|
| warm, Firecracker / Cloud Hypervisor, refill in flight | 100 each | **40.8 / 38.4 ms** | 79.5 / 85.6 ms | `..._fc_100.json`, `..._ch_100.json` |
| warm, Firecracker / Cloud Hypervisor, quiet host | 100 each | 47.5 / 45.4 ms | 125.8 / 85.5 ms | `..._fc_100_settled.json`, `..._ch_100_settled.json` |
| cold, port from the pool, no warm-up command | 10 | 451.5 ms | (the first also built the snapshot) | `..._cold_10.json` |
| 10 at once, 5 rounds | 50 of 50 | 295.6 ms | 455.8 ms | `..._burst_10x5.json` |
| exec `true`, Firecracker / Cloud Hypervisor | 200 each | 6.83 / 6.06 ms | 15.13 / 14.59 ms | `..._exec_fc.json`, `..._exec_ch.json` |
| first exec after an idle pause | 10 each | 15.5 / 14.9 ms | | `..._idle_resume_*.json` |
| bare RPC call, API to conductor (beside a running chain) | 30 | 16.7 ms | | `vm_2026.2_final_rpc_as_sandredu.json` |

On 2026.2 the quiet-host runs came out slower than the runs with a refill in flight, twice (49.9 / 51.3 ms on
7b9a82e), where 2025.1 had it the other way round; not explained. neutron-server used most of a CPU through these
runs (38.9 CPU-minutes in about 65 minutes), on its own work for each sandbox's port (issue #20). The A-B-As on the
cold path (11 each): without the warm-up command the create took 326.9 ms against 463.3 and 473.7 ms, the first
command 111.5 against 21.9 and 23.6 ms, so `prefault_cold` is off by default now (issue #15 closed); owner processes
from the vmm's standby were ready 5.1 ms after the spawn against 67.5 ms, but the owner's own start was slower from
standby and the whole owner start shrank by about 14 ms (issue #16). A 20-minute soak (1216 cycles, 0 failures, no
warning in any sandredu log) had cold creates at 3471.2 ms median, 2900.6 ms of it a Neutron port create: the pool
was mostly empty (140 of 679).

**OpenStack 2026.2** (2026-11-07 08:10 to 08:38, before the fixes above, current defaults then: warm VMs of public
templates left running, data path, quotas, egress proxy, guest events, jailer / confinement):

| Case | n | median | p95 | raw |
|---|---|---|---|---|
| warm, Firecracker (after the liveness fix) | 100 | **38.4 ms** | 90.1 ms | `vm_final_fc_100.json` |
| warm, Cloud Hypervisor | 100 | **33.3 ms** | 69.8 ms | `vm_final_ch_100.json` |
| cold, no warm VM, snapshot built, port from the pool | 9 | 480.8 ms | max 527.1 ms | `vm_final_cold_10.json` (its first create also built the snapshot: 3047 ms) |
| 10 at once, warm, 5 rounds | 50 | 365.8 ms | 684.6 ms | `vm_final_burst_10x5.json` |
| exec `true` on a running sandbox, Firecracker / Cloud Hypervisor | 200 each | **5.17 / 4.6 ms** | 12.64 / 7.16 ms | `vm_final_exec_fc_true_200.json`, `vm_final_exec_ch_true_200.json` |

The two 100-run warm rows were measured before the claim fix of 08:36, which reads the claimed row back by primary
key (one more database query per create; to be measured again). The burst is slower than the 276 ms of 03:50
because 14 running VMs share the 4 vCPUs with the API (inferred, not measured apart; at 03:50 warm VMs were
paused). Before the claim fix of 08:36 the same burst had 21 of 50 creates fail
(RUNLOG 08:34 to 08:39). A first command after a claim costs about 4 ms more guest time than a repeat (10.8 against
6.3 ms); a 64 MiB memory touch in the guest first brought it to 6.8 ms (inferred cause: host page faults on guest
memory not touched since the restore; RUNLOG 08:27 to 08:31).

How it got there:

| Case | n | median | p95 | raw |
|---|---|---|---|---|
| warm path (claim a restored, paused VM) | 100 | **62.0 ms** | 99.6 ms | `vm_create_to_first_command_100.json` |
| warm path, jailed VMs | 30 | **49.8 ms** | 76.4 ms | `vm_create_to_first_command_jailed_30.json` |
| warm path, everything on (jailer, egress proxy, guest events, prefault) | 100 | **65.4 ms** | 89.3 ms | `vm_create_to_first_command_v2_all_features_100.json` |
| same, plus Keystone quotas (limits cached per project) | 100 | **64.7 ms** | 97.7 ms | `vm_create_to_first_command_fc_100_quota.json` |
| same, plus the direct data path (P14): **current Firecracker** | 100 | **46.9 ms** | 87.1 ms | `vm_create_to_first_command_fc_100_datapath.json` |
| Cloud Hypervisor, egress proxy, guest events, prefault, quotas | 100 | **59.6 ms** | 100.6 ms | `vm_create_to_first_command_ch_100.json` |
| same, plus the direct data path | 100 | **38.0 ms** | 81.2 ms | `vm_create_to_first_command_ch_100_datapath.json` |
| same, confined (Landlock, cgroup limits, unprivileged): **current Cloud Hypervisor** | 100 | **40.6 ms** | 89.2 ms | `vm_create_to_first_command_ch_100_confined.json` |
| Firecracker after the stop-path, Landlock and backoff fixes (06:22) | 30 | 54.7 ms | 144.3 ms | `vm_create_to_first_command_fc_30_timings.json` |
| same, conductor cast sent beside the answer (06:26): **latest Firecracker** | 30 | **48.6 ms** | 133.0 ms | `vm_create_to_first_command_fc_30_after_answer.json` |
| exec on a running sandbox, `true`, Firecracker (06:23) | 200 | **5.27 ms** | 14.5 ms | `vm_exec_latency_fc_true_200.json` |
| exec on a running sandbox, `true`, Cloud Hypervisor (06:23) | 200 | **5.71 ms** | 11.7 ms | `vm_exec_latency_ch_true_200.json` |
| exec of `node -v` on a running sandbox, Firecracker (06:23) | 50 | 7.88 ms | 13.7 ms | `vm_exec_latency_fc_node_50.json` |
| cold path (no warm VM: Neutron port, restore, connect) | 20 | 810 ms | 918 ms | `vm_create_to_first_command_cold_21.json` |
| cold path with a pool of ready Neutron ports (create plus first command) | 6 | 522 ms | (n too small) | RUNLOG 04:31 |
| 10 creates at once, warm, 1 API process | 50 | 396 ms | 475 ms | `vm_burst3_10x5.json` |
| 10 creates at once, warm, 4 API processes | 50 | 347 ms | 604 ms | `vm_burst4_10x5_4workers.json` |
| 10 creates at once, warm, data path, quotas, caches fixed | 50 | 276 ms | 525 ms | `vm_burst9_10x5_caches.json` |

Where the warm-path time goes now (medians, Firecracker / Cloud Hypervisor, data path on, measured): API checks
(policy, template, seam, quota) 3.3 / 3.0 ms; warm DB claim 3.8 / 3.6 ms; agent claim call 7.6 / 4.6 ms (over RPC
it was 16.7 / 13.8 ms: each oslo.messaging call through Kolla's quorum queues costs 10 to 12 ms here); create seen
by the client 27.3 / 21.5 ms; first command (exec of `node -v`) 17.9 / 15.6 ms, of which the guest runs `node -v`
for about 10 ms. Earlier breakdowns and the steps that got here are in RUNLOG (quota cost 02:29 to 02:48, data
path 03:09 to 03:13).

Latest Firecracker breakdown (06:22 and 06:26, 30 runs each, measured): the API spent 26.1 ms = checks 3.5 +
database claim 5.0 + agent claim 8.5 (resume 2.2, guest claim 5.1, of which the guest's own work 1.4) + database
update to running 3.5 + conductor cast 4.9. Sending the cast beside the answer brought it to 22.9 ms (client create
30.8 to 26.1 ms). A repeated command costs 5.3 ms on a running sandbox, so the first command's 18 ms is mostly the
guest running `node -v` for the first time after the claim (10.5 ms against 4.4 ms on a repeat).

**Against Blaxel's 0.25 s** (ComputeSDK, 7 Aug 2026, one at a time): sandredu's warm path is about 6.5 to 7.5 times
faster in this setup (33 to 38 ms median), BUT the comparison is not like for like and must not be published
as is:
- ComputeSDK's client calls the provider over the internet (TLS, tens of ms of round trips); here the client ran in
  the same VM as the API (no TLS, no WAN). The fair statement today: "create 15 to 16 ms and first command 17 to
19 ms, measured next to the API".
- Single node, nested KVM on a desktop Ryzen, an idle cloud. Production hosts are bare metal (no nesting penalty,
  more cores) but carry real load.
- Concurrency: 10 at once gives 366 ms median now (276 ms with paused warm VMs); the API processes are
  CPU and GIL bound in the 4-vCPU VM, which also runs MariaDB, RabbitMQ, OVN and the microVMs. ComputeSDK's "100 at
  once" column was not run (would need 100 warm VMs: ~6.5 GB here).
- To publish: run the same harness from outside (another region) against a redu host, with TLS, at 1 and 100 at once.

Engine-level on the bare host (no OpenStack, no network): warm claim + first `node -v` 15.5 ms median; through the
owner process with prefault 8.3 ms (RUNLOG 00:18, 00:24).

## 3. What does not work or was not done

- Kernelless engine: interface checked in code (`docs/engines.md`), stub only (needs a Rust owner process).
- Data path TLS: deployed by Kolla-Ansible and checked on 2026.2 (RUNLOG 2026-11-07 23:34): with a test CA and an
  agent certificate in Kolla's backend TLS places, the agent served HTTPS only, the API's 200 execs went over it
  (5.74 ms median against 5.42 ms plain) and none fell back to RPC; then reverted, as the test cloud runs without
  backend TLS. Without it, HMAC authenticates but does not encrypt.
- Upgrading owner-process code on a host ends its sandboxes (Q11); drain first with the host API.
- Not explained yet: in the nested VM the owner-process claim is about 3 ms slower for Firecracker (5.9 ms) than
  for Cloud Hypervisor (3.4 ms). On the bare host Firecracker's is the faster one (1.6 vs 2.1 ms); per-VM cgroup
  limits and guest clock handling on pause were ruled out (RUNLOG 03:23, 03:52).
- Accounted for since the deploy: about 240 ms of a cold create's owner-process start in the 2025.1 soak (median
  575.8 ms; the network took about 81 and the owner's own start 251) went to starting Python and its imports. On
  the bare host (**measured**, `tools/shim_start_bench.py`) four fifths of an owner's start came before its control
  socket was bound: imports, a stevedore lookup for the engine (12 ms) and http.client (8.7 ms); both gone
  (7d7370f, bc0189a), and the vmm now keeps owner processes started ahead of need (`[agent] vmm_standby`, c0429a1).
  In the VM on 2025.1 after the deploy, 1112 cold creates: spawned from standby in 3.4 ms, the socket ready 5.2 ms
  later, then the owner's own work, 392.9 ms: prefault 187.1, guest connect 94.6, restore 57.4, guest MTU 16.5
  (medians, **measured**, RUNLOG 21:10; issue #16). On 2026.2, standby on, off, on (11 cold creates each, RUNLOG
  2026-11-07 22:45): the owner's socket was ready 5.1, 67.5 and 5.1 ms after the spawn, but its own start was 221.4,
  179.8 and 199.5 ms, so the whole owner start shrank by only about 14 ms with standby; why a process from standby
  starts its VM slower is not known (inferred: pages of a process that waited idle in a VM with swap in use).
- Memory over hours, partly explained: in the second 2025.1 soak (71fcffc), after its first 15 minutes, the agent's
  RSS grew 10.9 MB/h and the API's 6.1 MB/h, threads and descriptors flat (**measured**, RUNLOG 14:53 to 14:58).
  About 12.0 of the agent's 21.0 MB in that window are fill threads it kept (5743 fills at 2189 bytes each, both
  **measured**; fixed in 379c26f), and the API kept sandbox-to-host cache entries in every uWSGI process but the
  one that served the delete (**measured** in process: three API objects over one stack, each sandbox created in
  one, used in the second and deleted in the third, kept 20 entries each for 30 deleted sandboxes; capped at 20000
  entries per process since then, about 7.6 MB, **inferred** from the entry size). On the bare host the
  current agent keeps nothing per sandbox over 300 cold builds or 300 warm fills with a claim, a command and a
  destroy each: +1 Python object, malloc in use unchanged at 16.1 MiB (**measured**, `tools/agent_host_soak.py`; no
  network or Placement there). In the 2026.2 release soak (8 h, RUNLOG 2026-11-08 08:22) the memory reports put the
  rest in the allocator: from 00:37 to 08:24 the conductor's malloc in-use memory stayed at 34.4 to 35.2 MiB and
  Python's tracked objects at 123560 to 123533 while the free memory malloc kept in its arenas grew from 27.1 to
  50.4 MiB; the agent's in use went 25.7 to 30.8 MiB, free in arenas 3.9 to 12.4, tracked objects 119274 to
  118547 (**measured**). Holding RSS flat with `MALLOC_ARENA_MAX` or a periodic `malloc_trim` is **inferred**,
  not tried (issue #17).
- Burst numbers are CPU-bound in the 4-vCPU nested VM (10 at once: 366 ms median with running warm VMs, 276 ms
  with paused ones); a fair concurrency number needs a bare-metal host.
- Exec is synchronous: a long command holds an API worker thread; capped per project and per sandbox (finding 6),
  an asynchronous exec is not built.
- In-guest events: process exec/exit are streamed (built, RUNLOG 02:07); file changes are not.
- Idle pause: off by default. Exercised in the VM on both engines after two fixes (RUNLOG 03:54 to 04:01): the
  first exec after an idle pause cost 73 ms on Firecracker against 12 ms on Cloud Hypervisor then (2026.2, not
  investigated). On 2025.1 after the day's fixes it was 13.5 ms and 13.0 ms (10 each, RUNLOG 11:30 to 11:47), on
  2026.2 on the release code 15.5 and 14.9 ms (section 2).
- Template build from an OCI image inside the service: not built (`scripts/build-template.sh` builds offline).
- Fork: the API answers 501 until fork works end to end (`sandredu/api/app.py:752-755`, RUNLOG 05:05). The
  Firecracker engine can snapshot a running VM, and the functional test on the host restored a copy that saw the
  parent's file (RUNLOG 00:25 to 00:40). But that snapshot has no `snapshot.json` an owner process could start from
  (`sandredu/engines/firecracker.py:400-421`), and under the jailer it is written outside the VM's chroot (comment at
  `sandredu/api/app.py:753-754`).
- Snapshots of a shape nobody uses any more (a one-off size) are removed once no VM was started from them for
  `[agent] snapshot_unused_hours` (default 72) and no live sandbox uses them (`sandredu/conf/__init__.py:154-156`,
  `sandredu/agent/templates.py:186-193`; unit test `test_unused_snapshot_shapes_are_pruned`). Deployed to the agent
  in the VM at 04:20, but not yet seen removing a snapshot there: the one-off snapshots of the cold-path tests were
  younger than 72 h (RUNLOG 04:20).
- Scale beyond one host: the code is multi-host (Placement candidates, per-host agents, RPC by host); two agents
  ran side by side in one VM (section 1), two machines have not, and neither has a second host with its own
  sandbox network. Hosts in another `capacity_mode`: fixed on main (3f73c23, ab246c8, 5127bee), unit-tested and
  reviewed; the live check with a dedicated second host follows the release soak.
- The cold path under churn waited for Neutron while pool ports were renamed: in the 2026.2 soaks most cold creates
  found the port pool empty (140 of 679 found a pool port) and their port step was 2900.6 ms median, pool hits
  included (issue #20). Two changes target it and the cold share: `[agent] rename_pool_ports = false` (no Neutron
  call for a recycled port; the default since P24) and `[seam] warm_max_per_template` (opt-in, warm sets sized from
  demand, proposal P21); both measured after the
  release soak (section 2): the first took cold creates from about 3.5 s to 490 ms, the second about 10 points off
  the cold share. P21's known limits (inferred): its growth step limits how fast a set grows under churn, a host
  that cannot place its share leaves the pool short, and the first hosts in name order carry the extra warm VM.
- 2025.1 (production): deployed with Kolla-Ansible 20.6.0 and measured on 2026-11-07 (section 2); the release
  differences it showed are in `docs/install/kolla.md` and `docs/build-map.md`. Only one node, as for 2026.2.
- Not measured: the cost of the Python owner process at hundreds of sandboxes per host (25 MB each), egress proxy
  throughput above ~60 MB/s, cold path with tenant networks other than the shared sandbox network.

## 4. What needs a decision

- **Q17, the most urgent**: on a host where Nova runs beside sandredu with Kolla's Ubuntu Noble `nova_libvirt`
  (libvirt 10.0.0, both 2025.1 and 2026.2 images), sandbox churn made libvirtd start an `mdevctl-thread` per
  sandbox; they reached the container's 2048-process limit 41 minutes into a soak, and from then on libvirtd
  could not fork and nova-compute's resource updates failed (468 times; **measured**, RUNLOG 21:29, issue #19).
  If redu's compute hosts run that image, sandredu there needs one of: `mdevctl` taken out of the image (no
  vGPUs; a Kolla template override, operator guide section 13), a newer libvirt, or sandredu's
  `[agent] park_pool_ports` (built tonight, off by default). Measured in the test VM: once piled up, libvirtd
  burns about one CPU even with no churn, a restart clears it, and without `mdevctl` no pile-up came in 5
  minutes (RUNLOG 21:47); with parking a sandbox whose port came from the pool raised no device event, but the
  pool was mostly empty under this Neutron, so device events fell only by about a quarter (RUNLOG 23:21).
- Questions in `docs/questions.md` (none blocks the code; each says what was assumed). Most relevant beyond this
  repository: **Q15**, redu's own 2025.1 cloud, where every synchronous RPC call of every service waits at least
  0.5 s for its reply (oslo.messaging 16.1.x; measured for sandredu: 504.9 ms per call; inferred for the others from
  the library code); a backport is drafted in `docs/upstream-patches/`. Also Q14 (asynchronous exec, proposal P17).
- Proposals P18 to P25 in `docs/decisions.md`: prefault off by default (measured trade), immediate warm refills
  (measured trade), sandredu patching oslo.messaging's reply wait in its own processes, warm sets that grow with
  demand (P21: built opt-in on 2026-11-08, off by default; the default is the operator's call), the conductor purging deleted
  rows after 30 days (built), `prefault_cold` off by default (P23, built), and `[agent] rename_pool_ports` off by
  default (P24, built after its 4-hour soak; the Neutron names or the speed is the operator's call), and `[DEFAULT]
  malloc_arena_max` (P25, built off by default; whether to turn it on for the conductor and agent is the operator's call).
- Downloads (Q12, answered): the Firecracker CI bucket, nodejs.org, the Ubuntu archive and crates.io were approved
  afterwards; every download's sha256 is in RUNLOG or `docs/downloads/`.
- `scripts/host-setup.sh`: **not needed**. Nothing in this run required root on the host (libvirt via the `libvirt`
  group, KVM via the `kvm` group, rootfs built in a user namespace).
- Push: pushed as work goes to `git@github.com:redu-cloud/sandredu.git` (D7); never force-pushed.
- Licence (Q7): Apache-2.0 is written in README and setup.cfg as an assumption.
- Disk: the test VM's thin disk takes 44.7 GiB on the host (host free space 40 GB at 04:20 UTC). When the VM is no
  longer needed, `scripts/vm-destroy.sh --yes` removes it and its volumes (only libvirt objects named sandredu-*).

## 5. Findings worth knowing beyond sandredu

- libvirt 10.0.0 (Ubuntu Noble, so Kolla's Ubuntu `nova_libvirt` for 2025.1 and 2026.2) starts a new
  `mdevctl-thread` 100 ms after every removal of a device its node device driver knows, network devices
  included, and each runs `mdevctl` twice under one lock (code: libvirt@v10.0.0
  `src/node_device/node_device_udev.c:1477-1478, 2072-2087`). Any workload that moves many network devices out
  of the root namespace (sandboxes here; containers with veth pairs would do the same, inferred) piles the
  threads up: 2046 threads at the container's 2048-process limit after 41 minutes at 1.5 sandboxes a second,
  then libvirtd cannot fork and nova-compute fails (measured: RUNLOG 21:29). libvirt reworked this on
  2024-04-23 (b56458d443, 23df65de2f: a worker pool, no thread per event); the cost of running `mdevctl` per
  removal remains there (code: libvirt master `node_device_udev.c:1647`).
  Keeping recycled ports' interfaces out of the root namespace avoids it for those sandboxes: in sandredu's 8-hour
  release soak with `[agent] park_pool_ports` on, libvirtd stayed at 20 to 21 threads with at most one `mdevctl`
  thread (measured: RUNLOG 2026-11-08 08:22).
- kolla 23.0.0 on PyPI builds Ubuntu images against the Cloud Archive suite `noble-updates/hibiscus`, which returned
  404 on 2026-11-07; `stable/2026.2` hardcodes `gazpacho`. Any 2026.2 Ubuntu image that installs packages fails to
  build from the PyPI release today (RUNLOG 00:43 to 00:47).
- Kolla-Ansible 2026.1+ refuses quay.io images in prechecks without `--use-test-images`.
- Kolla runs podman containers as systemd units: a bare `podman restart` makes systemd restart the container again
  about 30 s later (cut a measurement run, RUNLOG 01:14).
- `nova-manage placement audit --delete` deletes allocations other services make against compute nodes (code; patch
  drafted).
- Firecracker snapshots taken inside a nested VM lack KVM_CLOCK_REALTIME data, so `clock_realtime` restores fail
  there (measured; handled). Under the jailer the retry needs a fresh jail: the jailer refuses one it already
  populated (`/dev/net/tun` "File exists"), which made the first create of every new snapshot fail until fixed
  (RUNLOG 04:05 to 04:12).
- InnoDB `FOR UPDATE SKIP LOCKED` locks every row it examines: an ORDER BY outside the index made concurrent warm
  claims skip free VMs (measured in the burst test; fixed).
- oslo.limit caches only limits that exist (`oslo.limit@stable/2026.2:oslo_limit/limit.py:591-618`): with registered
  limits and no project limit, every `enforce` asks Keystone once per resource even with `cache=True` (measured
  40 ms per create here). This is deliberate upstream: a test expects a project limit added later to be seen by
  the same Enforcer (`oslo.limit@master:oslo_limit/tests/unit/test_limit.py:753-786`), and Nova builds an Enforcer
  per request anyway. A service with a latency budget needs its own limits cache (sandredu's: 3 ms per create);
  an upstream fix would be an opt-in cache with a time to live.
- Kolla 2026.2 sends RPC requests and replies through quorum queues (`rabbit_quorum_queue`,
  `rabbit_transient_quorum_queue`, as in `ansible/roles/nova/templates/nova.conf.j2:151-155`): one call costs 10 to
  12 ms in this nested VM (measured), which is why the critical path moved to the direct data path (P14).
- Anything a VMM leaves outside its sandbox directory needs its own garbage collection: owner processes that die
  with their container never run destroy, and Firecracker jails kept hardlinks to deleted snapshots (17 GB in 77
  stale jails in this run, removed by the new engine GC, RUNLOG 04:14 to 04:16).
- Kolla dev mode: the source is pip-installed (copied) at container start, so a long-lived container keeps old code
  until it restarts (measured with `sandredu_vmm`); and a dev-mode volume built as
  `kolla_dev_repos_directory ~ '/<project>'` (Kolla's own cyborg role does this) gives `/opt/stack//<project>`,
  which podman records as `/opt/stack/<project>`, so `kolla_podman_worker.py:379-441` reports a change and recreates
  the container on every deploy (measured; fixed in sandredu's role; upstream patch drafted and tested).

- OpenStack 2025.1 today (deployed 2026-11-07 in the test VM, RUNLOG 09:47 to 10:32), relevant to any new 2025.1
  deploy host: Kolla-Ansible 20.6.0's `install-deps` fails because `stable/2025.1` of ansible-collection-kolla is
  gone from opendev (pin the tag `2025.1-eom`); the published `openstack-base:2025.1-ubuntu-noble` image lists Docker
  and OCI layer media types in one OCI manifest, so podman 4.9 runs it but cannot build on it; oslo.limit 2.6.1 with
  openstacksdk 4.4.1 (both 2025.1's own versions) cannot find its endpoint by service type (`len()` of a generator):
  the `unmaintained/2025.1` branch has the fix (`list(services)`, code at 20ef97e) but no release carries it, so a
  2025.1 service using unified limits that way needs `[oslo_limit] endpoint_id`; 2025.1's `kolla_toolbox` module
  writes module_args as `key='value'` text, so argument lists do not reach the module intact.

- Python's `http.server` with `protocol_version = "HTTP/1.1"` (keep-alive) writes a response's headers and body in
  two sends on an unbuffered socket, and leaves Nagle on. A client that reuses the connection then waits for its own
  delayed ACK before the body arrives: 41 ms per call on loopback (199 of 200 calls, measured with sandredu's
  agent data path server), and every 4th exec in the 2025.1 test cloud. `wbufsize = -1` (one write per response,
  flushed by `handle_one_request`) and `disable_nagle_algorithm = True` brought it to 0.27 ms (ee94af3). The same
  holds for any TCP proxy that forwards chunks: set TCP_NODELAY on both sides (c387f93).
- oslo.messaging rebuilds an allowed remote exception as a subclass of the original class, named `<Name>_Remote`,
  whose `str()` ends with the remote traceback. An API that maps errors with `except MyServiceException as e:` and
  `type(e).__name__`, `str(e)` therefore shows `<Name>_Remote` and the remote service's traceback to its callers.
  sandredu did this for a cold create's `NoValidHost` (in the burst files of both releases, for example
  `docs/measurements/vm_burst_10x5_claim_regression.json`; fixed in 76351d3).
- Concurrent warm claims (`SELECT ... FOR UPDATE SKIP LOCKED` on a secondary index, then an update of the status in
  that index) and the compare-and-set update to `running` deadlocked on MariaDB 10.11.19 (1 of 50 creates in a
  10-wide burst, RUNLOG 11:08); MariaDB 11.4.13 on 2026.2 showed none in the same burst. Writers need a deadlock
  retry, as OpenStack services have with oslo.db's `wrap_db_retry(retry_on_deadlock=True)` (8f553e7).

- oslo.messaging 14.8.0 to 18.1.x wait for an RPC reply by polling the reply queue every 0.5 s
  (`_drivers/amqpdriver.py`, `ReplyWaiters.get`, commit b62208a), so every `call` that is not answered within a
  millisecond or two takes at least half a second. These are the versions of OpenStack 2024.1 to 2026.1; upstream
  reverted the change in 18.2.0 (commit 40eb4af, bug 2147539), and the 2024.1 to 2026.1 branches still poll.
  Measured on 2025.1 (16.1.2): 504.9 ms median per call, with the reply at the client after about 10 ms; 10 to 12
  ms per call on 2026.2. sandredu replaces the wait at start (dcaf8bf); other services on those releases pay it
  for every RPC call.
- Kolla-Ansible's uWSGI template sets no `http-timeout`, so uWSGI's HTTP router ends a request that sends nothing
  for 60 s (measured: a 75 s exec ended after 60.3 s on 2025.1), and Kolla's HAProxy defaults are `timeout client
  1m` and `timeout server 1m`. A service with long requests needs both raised (Kolla's Glance role raises
  HAProxy's for uploads; sandredu's role raises both, 4b146c5).
- keystoneauth sets no request timeout by default, and Nova adds none for its Placement, Neutron and Glance clients
  (`nova@stable/2026.2:nova/conf/utils.py:45-48` sets only interfaces and service type); Kolla's `nova.conf` sets
  none either. Behind Kolla's HAProxy a hung call ends after its `timeout server` (1 minute); without a load balancer
  nothing ends it. sandredu now sets 30, 30 and 60 s (379c26f).
- On 2025.1 Kolla, oslo.messaging's fanout queues are RabbitMQ streams (`x-queue-type: stream`, `x-max-age: 1800s`):
  a stream keeps what its consumers read until whole segments age out, so `rabbitmqctl list_queues` shows a growing
  "ready" count that is not a backlog (measured: 19015 messages, one consumer, none unacknowledged, RUNLOG 14:08).
  A service that fans out per request (sandredu did, once per claim and delete) fills it at that rate.

## 6. How to reproduce

- Unit and functional tests: `.venv/bin/python -m pytest -q -p no:cacheprovider tests` (functional tests need
  /dev/kvm and the host artifacts below; they skip otherwise).
- Host artifacts: `scripts/fetch-downloads.sh` (Firecracker, Ubuntu image, Cloud Hypervisor, each checked against
  its published checksum), `scripts/build-template.sh`, then `tools/fc_host_bench.py --iterations 30` and
  `tools/fc_host_bench.py --engine cloud-hypervisor --iterations 30`.
- Owner process on the host: `tools/shim_smoke.py --n 6 --prefault [--engine cloud-hypervisor] [--hold-s 20]`
  (prints claim timings inside the owner process).
- Single node: `scripts/vm-create.sh` (checks free memory first), `scripts/vm/kolla-aio-setup.sh` (in the VM), then
  `scripts/vm/sandredu-deploy.sh buildenv images role network deploy template`; register templates with
  `tools/sbx.py template-create` (`--warm N` for a larger warm set). OpenStack 2025.1 instead of 2026.2: the same two
  scripts with `RELEASE=2025.1`; `scripts/vm/switch-back-2026.2.sh` goes back.
- Measure in the VM (after `source /opt/kolla-venv/bin/activate; export OS_CLOUD=kolla-admin`):
  `tools/measure_first_command.py --template <name> --iterations 100 --wait-warm` (or `--wait-settled` for a quiet
  host), bursts with `--burst 10 --iterations 5`; the whole set: `scripts/vm/measure-set.sh`. Cloud Hypervisor
  confinement: `scripts/vm/ch-confinement-check.sh`.
- Checks against the deployed cloud: `tools/check_long_exec.py`, `tools/check_file_ranges.py`,
  `tools/check_egress_local.py`, `tools/check_sandbox_isolation.py`, `tools/check_host_down.py` (stops and starts the
  agent); `tools/README.md` lists them all.
- Soak: `scripts/vm/soak-run.sh <hours> <venv> [concurrency]` in the VM (a sampler beside it, a consistency check
  after), then `tools/soak_report.py`, `tools/delete_timings.py`, `tools/create_timings.py` and
  `tools/log_warnings.py` on its files and the service logs (`scripts/post-soak2.sh` does this for the second
  soak).
- Keep `scripts/mem-watchdog.sh` running while the VM runs (memory and host disk floors).

## 7. Security review (2026-11-07)

A helper agent reviewed the code read-only at 23927e3 and reported 12 findings; all 12 are fixed. Each was checked against the code
(and where it could be, reproduced) before it was fixed; the RUNLOG entries from 08:2x on have the details.

| # | Finding | Fix | Checked |
|---|---|---|---|
| 1 (high) | the agent's data path read a body of any size before the signature check (`Content-Length: -1`) | length and signature header checked first, a budget for unverified bodies, connection cap (d726a70) | unit tests; live: length -1 got 400 in 0.5 ms, a 64 MiB request with a bad signature 401 unread |
| 2 | a warm claim grew the disk past what Placement and quota knew | Placement books the larger disk first, the VM goes back to warm if it does not fit; `sandbox_disk_gb` quota (4290235) | live: 10 GB booked before the growth, 100 GB refused with the VM back in the warm set |
| 3 | UDP and ICMP left the sandbox past the proxy and rules; a forged SNI passed host rules | forward filter with policy drop (DNS to the resolver only); claimed names resolved and the connection sent to the name's address (3433411) | live before and after: UDP and ping went out, then did not; a forged SNI reached pypi.org's own address |
| 4 | guest events filled the host's event log without limit | records bounded, per-sandbox budget and rate, rules still see every event (8a6a969) | unit tests |
| 5 | the egress proxy had no limit on connections or idle time, and could connect to itself | caps, rate, idle timeout, local targets refused (c62ec1a) | unit tests |
| 6 | long execs could hold every API worker and the agent's RPC pool | per-project and per-sandbox caps, 1 h longest exec by default (6ce6463) | unit test |
| 7 | a bad `env` value cost a shared warm VM and a failing cold build | env, stdin and cwd checked before the claim (b3e22c5) | unit test |
| 8 | users' Keystone tokens went to agents and into notifications | contexts leave the API without tokens (4c5e77a) | unit test |
| 9 | root followed links in files and directories a VMM could write | no-follow descriptors, regular files only (78fcc55) | unit tests; live: fresh builds, claims and disk growth on both engines |
| 10 | no limit on API request bodies | oslo.middleware sizelimit, 16 MiB default; files capped at what one guest frame carries (b3e22c5) | unit test |
| 11 | one compromised host can act for every host (shared data path secret, reports trusted by name) | per-host keys derived from the secret, the API signs with the target host's key, agents sign their reports (53446e3, issue #11) | unit tests; live: the agent holds only its key, data path and reports work, four forged reports dropped |
| 12 | the requested network was checked with the service user's view of `shared` | checked with the caller's token (28c4f1c) | live before and after: a member used a network shared only with the service project, then got 404 |

Two bugs of my own were found while measuring: a warm claim change of mine (07:2x) made concurrent claims lock more
rows than they used (fixed in 23eda38, measured 10 of 10 claims again), and a conductor restart in the middle of a delete
left rows in `deleting` with their Placement allocations (fixed in 24ba7af, four stuck rows finished in the VM).

**A second review, of the day's own changes (2026-11-07 12:00 to 12:15).** A read-only helper reviewed everything
changed since the morning (`git diff 1bbf692..HEAD`) and reported six defects in it; all six are fixed, each with a
unit test that fails on the old code (RUNLOG 12:16 to 12:27):

| # | Defect | Fix | Checked |
|---|---|---|---|
| 1 | the new link-local egress block checked only the address the guest connected to; a name in Host or SNI that resolves to 169.254.169.254 still reached the metadata service | the name's address is checked too (f5b5a52) | the reviewer's scratch test, kept as a regression test |
| 2 | the new exec slot wait let any number of waiters hold API threads | at most half the cap waits per project (50d96ae) | unit test |
| 3 | ranged reads could still cut a file without notice with templates from before them, and stopped after one part for `/proc` files | no claimed end the guest did not report; 501 from older agents; the client refuses a 200 after parts (8e5f097) | the reviewer's scratch test case, unit tests |
| 4 | 120 s for abandoned claims left no margin for a disk grow | create_timeout + rpc_timeout + 120 s (04498ac) | unit test |
| 5 | the deadlock retry also retried MySQL lock wait timeouts | true deadlocks only (27e3479) | unit test |
| 6 | the buffered data path held "100 Continue" | flushed at once (4d0ccb0) | unit test with a signed request |

**A third review, of the afternoon's fixes (71fcffc..0ce816a).** A read-only helper reported 7 points; each was
checked against the code, and every fix has a unit test (RUNLOG 13:26 onwards, commit 379c26f):

| # | Defect | Fix |
|---|---|---|
| 1 | a repeated destroy could still delete a port on its way back to the pool | already closed by 6ff1566 (destroy skips cleaned sandboxes, the device_id lookup skips pool ports) |
| 2 | "down" only means no report was accepted (conductor backlog, clock skew, a stuck report loop): a healthy agent would get 503s | refuse only when a 5 s status call also fails; a failed claim's delete off the create's path |
| 3 | the orphan check counted from when the conductor got the report | it compares with when the agent built it (`signed_at`) |
| 4 | the cleanup record and finished warm-fill threads were never pruned with some launchers | pruned at every report and as fills start |
| 5 | one hung Neutron call stalled a queue of port work (keystoneauth sets no timeout) | session timeouts 30, 30, 60 s for Placement, Neutron, Glance |
| 6 | tests passed partly for the wrong reason (an inline agent's empty live list; the stack's direct agent client) | a dead agent simulated explicitly; a conductor destroy through the real client |
| 7 | stale citations and statements in the docs | fixed |

**A fourth review, of those fixes (0ce816a..78ac421).** 8 points, the first two confirmed by the reviewer's own
tests; each fix has a test that fails on the code before (RUNLOG 14:08 to 14:18, commit a2aa75c):

| # | Defect | Fix |
|---|---|---|
| 1 (high) | a destroy that reached the agent before a slow fill had started the VM counted as done; later destroys returned early for an hour while the VM ran | a destroy during a start is carried out when it ends; a start refuses a destroyed sandbox; one cleanup per sandbox at a time |
| 2 | a report built before a cold create's VM went live made the conductor mark it gone | reports list sandboxes being started |
| 3 | the failed claim's delete in the background let the cold path miss the room on a full host, and could duplicate create.end | synchronous unless the host is down; post_claim runs once |
| 4 | probes were not single-flight, and their send retried forever with the broker down | one per host at a time, `retry=0` |
| 5 | the heal pass took back a restored allocation of a VM being claimed | only for deleting, deleted or error rows |
| 6 | a Placement timeout ended a create and could leave an allocation no pass removed | PlacementUnavailable: 503, the write taken back; rowless allocations go after 5 minutes |
| 7 | a fill thread could be pruned before it started | started under the pruning lock |
| 8 | P22's status | checked: built, open |

**A fifth review, of the fourth's fixes (a2aa75c and d22e7ad).** Two real problems and three smaller ones, the
main ones confirmed by the reviewer's own tests; each fix has a test that fails on the code before:

| # | Defect | Fix |
|---|---|---|
| 1 | a delete during a cold build: the build's error path set the deleted row to error, it was deleted again at its expiry with a second delete.end; and the new "destroyed" exception crossed RPC as an unknown error (500) | the error status only for a row still building; `SandboxDestroyed` in an allowed module (409) |
| 2 | the synchronous delete after a failed claim could end the create (a 504 after the conductor timed out) | wrapped; in the background also when the agent timed out the claim |
| 3 | a start that ended during the report's scan was in neither list; a report built just before a start began made the conductor mark the new sandbox gone | the starting set read before the scan; rows created less than 30 s before the report was built are not judged by it |
| 4 | destroy checked and acted under separate lock holds, so a start could slip in between | one lock hold decides and claims the cleanup |
| 5 | the report loop could wait 120 s for a cleanup another thread ran | it does not wait |
| 6 | a Placement timeout during a disk growth was taken for "does not fit" | re-raised: 503 |

**A sixth review, of the fifth's fixes (7a232b5 alone).** One high finding and two medium, confirmed by the
reviewer's own tests at the pinned commit; three low; and three of the fifth review's fixes had no test that failed
when they were undone (the reviewer's mutation runs). Each fix has a test that fails on the code before; the three
mutants each fail their new test (**measured**: 12 of the 13 new or changed tests fail on 7a232b5's agent and
conductor; the thirteenth guards the lock hold already there, and fails when destroy is split into two holds):

| # | Defect | Fix |
|---|---|---|
| 1 | high: a delete just after a cold build's VM start ended ran beside the claim; the conductor then wrote the deleted row back as running, answered 201 and sent create.end after delete.end | the claim runs inside the start window (a destroy waits for its end, then the build answers 409); the conductor writes `running` only over `building` |
| 2 | destroy returned at once while another thread's cleanup ran, and nothing recorded or retried that cleanup if it failed | destroy waits and runs it again; a failed cleanup is recorded, and a start of that id is refused |
| 3 | a destroy deferred during a start was dropped when the start failed (a slow cold build whose conductor had stopped waiting kept its VM) | carried out also when the start fails |
| 4 | the report loop ran a dead owner process's cleanup itself (Neutron calls), and an error while listing owner processes skipped the report | those cleanups run on threads of their own; the listing is wrapped |
| 5 | the guard against calling a just-started sandbox gone used the agent's clock unbounded: 30 s ahead turned it off; a start held in the RPC queue longer than 30 s was not covered | the report time is kept within 2 x `max_skew_s` of the conductor's clock and never after it; a sandbox is gone only when two reports in a row miss it |
| 6 | a disk growth whose write timed out after Placement applied it left the warm VM booking the larger disk | the old size is written back (best effort) before the 503 |
| 7 | no test failed when destroy went back to separate lock holds, when the report loop waited again, or when the write-side re-raise of 6 in the fifth review was removed | a test for each, checked against the mutant |

**A seventh review, of the sixth's fixes and of the post-claim take (ddd45be, 640fcb5).** Two medium findings on
ddd45be and one on 640fcb5, confirmed by the reviewer's own tests; the rest low or by reading. Each fix has a test
that fails on the code before (**measured**: the 6 new tests fail on 7c7ca84's agent, conductor, database and
Placement client code):

| # | Defect | Fix |
|---|---|---|
| 1 | the take-back of a timed-out disk growth wrote the old size over whatever was there, also over another claim's later growth of the same VM | it writes only while the allocation is still this growth's (read, compare, write with that generation) |
| 2 | a cold build whose Placement delete failed got no destroy (the delete ran first), and its claimed VM ran on unbooked | the destroy starts first; a Placement failure there is logged |
| 3 | a destroy waited up to 120 s for another thread's cleanup while its caller waits 60 s | it waits `[api] rpc_timeout` less 10 s |
| 4 | the orphan check still took the report's time as given: an agent clock an hour behind kept deleted sandboxes' VMs running that long | the time is kept within 2 x `max_skew_s` below the conductor's clock |
| 5 | the report loop's cleanups had no limit, a failed one was never tried again (the vmm reports an exit once), and its port id was dropped before the network part | four at a time; the report loop tries failed ones again once a minute for an hour, with the port id kept |
| 6 | a post-claim take whose conductor stopped was never run again (fixed in 1242f1a); the take-over after 5 minutes could send a second create.end while a notification waited for RabbitMQ | the take-over waits 15 minutes; a release names its own take, so it cannot clear a take-over's |

**An eighth review, of the seventh's fixes and of the faster owner start (452ded1, 7d7370f, ca88cf3).** Two
findings on the disk-growth take-back (one a regression the seventh's fix brought), confirmed by the reviewer's
tests; the cleanup retry missed the failures it was written for; three low points. Each fix has a test that fails
on the code before (**measured**: the 7 new tests fail on c0429a1's agent, network, owner-process supervisor,
conductor, Placement client and VMM API client code):

| # | Defect | Fix |
|---|---|---|
| 1 | the take-back compared resources only, so it undid another claim's later growth to the same size | it goes by the generation the timed-out write was sent at (`take_back_allocations`), and only while the database still shows the same claim |
| 2 | regression: a growth write that landed after the take-back's read stayed booked (the blind write before it had made such a write fail) | the old size is written at that generation, so a late write fails on it |
| 3 | the cleanup retry never saw Neutron or vmm failures: a failed port lookup counted as "no port", failed background deletes and an unreachable vmm were only logged | the lookup raises; failed port deletes are tried again by the network part once a minute for an hour; an owner-process cleanup that could not reach the vmm raises after the network part ran |
| 4 | the report loop's cleanup pool was an executor, whose threads are joined at exit: a stuck cleanup held a stopping agent | daemon threads, four at a time |
| 5 | the take-back gave up after 5 generation conflicts and then logged the wrong reason | 12, as for every other write, and an error when they do not stop |
| 6 | the VMM API client let a malformed length escape as ValueError (not caught by the engines' API waits) and buffered a whole chunk before checking its size | both are connection errors; the size is checked first |

**A ninth review, of the owner processes in standby and the eighth's fixes (c0429a1, b81f605).** One regression
the eighth's fixes brought and one design flaw in the standby pool, both before any deploy; each fix has a test that
fails on the code before (**measured**: the 7 new tests fail on b81f605's agent, vmm, owner process, conductor,
Placement client and configuration code):

| # | Defect | Fix |
|---|---|---|
| 1 | regression: a warm fill whose cleanup raised (the vmm or Neutron did not answer, which b81f605 made count) never sent warm_failed, so its row stayed building for 10 minutes with its allocation | the cleanup's failure is logged and recorded, warm_failed always goes out |
| 2 | the standby size was on the vmm's command line: a change, the first deploy included, makes Kolla restart the vmm, which ends every sandbox on the host | it is `[agent] vmm_standby`, which the agent sends the vmm at every report; the vmm's command is as before |
| 3 | the disk-growth take-back checked the claim once before up to 12 slow Placement round trips | it asks again right before each write |
| 4 | a cleanup that failed at agent start (the vmm did not answer) was not tried again | it is recorded for the report loop's retries |
| 5 | the host-down check found owner processes by command line, which one from standby does not carry, so its orphan check passed without testing; the soak sampler counted waiting ones as owners | both go by the process's stdout (the sandbox's log, or standby.log while waiting) |
| 6 | a USR1 or USR2 to every owner process ended the waiting ones; a worker thread that could not start left its work counted, and every drain waited its whole timeout | the handlers are installed before waiting; such work is not counted |

**A tenth review, of the ninth's fixes (83f71b9).** Nothing that blocks a deploy; five low points, each confirmed
by the reviewer's tests and fixed with a test that fails on 83f71b9 (**measured**: 5 of 5): a vmm that did not answer
cost each report two timeouts (now one: the list first); a warm fill that failed after its row was deleted set the
deleted row to error, deleted it again and counted a failed build (now only a row still building changes); a shrink
of the standby pool while it refilled left more waiting than the size, and the ones it let go stayed zombies until
the vmm's next start of a process (now trimmed and reaped); a drain waiting on work that could not start was not
woken. **An eleventh review, of those fixes (a81afdd)**, again found nothing blocking and three minor points, each
fixed with a test that fails on a81afdd (**measured**: 3 of 3): `warm_failed` also removes a `warm` row (the agent
sends it after trying to destroy that VM, when its `warm_ready` cast failed after going out; a cleanup that failed is
retried by the agent, and the orphan sweep destroys a VM a report still lists); work whose worker
thread could not start runs on the caller's thread instead of being dropped; a trim drops ended standby processes
before it takes the newest off. A twelfth review, of those (27eafac), found nothing blocking: its stress probe of
the worker pool (600 trials of concurrent submits with failing thread starts) showed no double run, no lost work
and no miscount; the wording above and the order of the standby dismissal (every stdin closed before any reaper
thread starts) were corrected after it.

**A review of the deploy itself (71fcffc to 1e7347c's parent, 2026-11-07 17:47 to 18:12).** Nothing in the service
code; five risks in the scripts that deploy and measure, all fixed in 1e7347c: only a committed tree is deployed and
its commit recorded in the VM (the sync sends the working tree), the schema is checked to be the code's before
anything runs, the short soaks' own files are kept where the fetch finds them, owner processes waiting in standby are
not counted as sandboxes, and the sampler's "vmm" was Kolla's dumb-init. **A thirteenth review, of the guest client's
closed-connection fix (df9d947)**, found nothing in it and two points beside it, both fixed with tests that fail
before: the event reader ends quietly on a frame that is not a JSON object (the guest's output is untrusted), and
closing the client wakes a reader waiting for the next event.

**A fourteenth review, of the fix for a regression the deploy showed (038ba87), and a short look at its follow-up
(a31dc3f).** After eca403c made every sandbox's cleanup run once, the directory a jailed sandbox leaves behind was
no longer removed by the second cleanup, and the agent warned about each every 20 s (found in the post-deploy soak,
RUNLOG 20:51). Nothing blocking. The reviewer confirmed with its own tests that the fix also repairs event reads of
deleted sandboxes on jailed hosts (the stale socket's `ConnectionRefusedError` was no `ShimError`, so the read never
reached the archive). Two points taken in a31dc3f, each with a test that fails on 038ba87: the event log is archived
on both destroy paths, and event reads fall back to the archive on `OSError`. A third, pre-existing point became
issue #18.

**A fifteenth review, of issue #18's fix (a97a945), and a short look at the change it led to.** A sandbox directory
that exists again after its cleanup (an owner process that started after the agent gave up waiting for it) is now
cleaned up again, where every destroy of it returned early for an hour. Nothing blocking. Its main point, taken
before the commit: a directory the cleanup cannot remove (a read-only filesystem, an immutable flag) would have been
cleaned again at every report, each time with a Neutron lookup; such a directory is now recorded as it is and
left alone while it does not change. Two rare gaps are known and left: an owner process binding into an
append-only directory inside the cleanup's window, and an entry added within one clock tick of the record on a
kernel with coarse ctime. The reviewer's two scenarios (a late owner still starting, the vmm's list) are tests now.

**A sixteenth review, of `park_pool_ports` (before 33e13ed), and a second look at its fixes.** Nothing blocked
trying it in the test VM. Five points, all taken in 33e13ed, each with a test that fails with its part of the fix
disabled (four mutants, RUNLOG 2026-11-07 22:37 to 22:47): the interface was labelled after its move into the
sandbox's namespace and unchecked, so a failed write left a running sandbox's interface marked parked, and the next
agent start pruned it (confirmed by the reviewer's test); a cleanup without a handle removed the per-sandbox OVS row
name, not the per-port one; a parked port stayed claimed in OVN, so its conntrack zone was never flushed and the next
sandbox on that address could get replies to the last one's connections through the security group (security,
inferred; parked interfaces are now unbound from OVN, and OVN v26.03.0 queues a flush when a zone is released and
when one is assigned, code: ovn@v26.03.0 `controller/ct-zone.c:484-527`); a port deleted meanwhile would not show as
dead; a failed OVS listing at start pruned and adopted as if there were no interfaces. The second look found nothing
blocking. One risk is left, a guess: an unbind and a rebind that one busy ovn-controller pass sees together would
flush nothing that time. Its one untested path (a failed unbind) has a test (fc71289).

**A seventeenth review, of the two scheduler fixes from the two-host check (a110e7d, 3f73c23), with a second and a
third look at its fixes (2026-11-08).** Nothing that breaks claims, deletes or upgrades. Two points, taken in ab246c8:
Placement cuts its answer at `limit` (50) in a fixed order, and other modes' hosts match a mode's query, so in a
mixed cloud a mode's hosts could be crowded out (shown with the reviewer's scratch fake that cuts answers); and,
older, a question about one host (warm planning) could miss that host in a cloud of more than 50 trees. Agents now
put `CUSTOM_SANDREDU_MODE_<MODE>` on their provider, each query forbids the other modes' traits where several modes
are in use (the conductor makes the three traits first: Placement answers 400 to an unknown trait), and a question
about one host adds `in_tree1`. The second point: `host_mode` trusted the reported shape (a mode that is not a
string made every cold create raise), and host delete removed whatever root a "dedicated" report named; both are
checked now. The second look found two problems with `in_tree1` as first written (the agent's reported root: stale
when a child stays under an old parent, and put into the URL unchecked); 5127bee uses the child's UUID as the
conductor computes it and quotes the query's values. The third look found nothing wrong, and confirmed with
Placement's code that `in_tree1` with a child's UUID keeps each mode's candidates (code: placement@f4a89d38
`placement/objects/research_context.py:117-124`, `379-409`, `447-494`). Every fix has a test that fails on the code
before (eight mutants); the fake Placement now cuts answers, forbids traits, honours `in_tree<N>` and answers one
candidate per provider, as Placement does. Not yet run with two modes on real hosts (planned after the release
soak).

**An eighteenth review, of `[agent] rename_pool_ports` (a791f96), and a second look at its fixes (2026-11-08).** The
OVN zone claim holds (every zone removal goes through the flush; Open vSwitch reconnects resend pending flushes:
code ovn@v26.03.0 `controller/ct-zone.c:495`, `557`, `controller/ofctrl.c:803-815`) and the quarantine's locking is
consistent. One medium finding, confirmed by the reviewer's scratch test, in the default mode too: a cleanup without
a handle deleted every port its interfaces named, and a leftover row of a sandbox whose unplug failed unseen could
name a port the pool had since given to the next sandbox. Four smaller ones: adopted pool ports skipped the zone
check at agent start (with ovn-controller down across the restart, the zone comes back unflushed); a start that
failed after taking its port left the port until the next agent start; a cleanup without a handle forgot the ports
it found once their interfaces were gone; and a missing zone key can also mean "not written yet". All taken in
db29a16. The second look found them fixed and one narrow window left (a port lent to a starting sandbox, before its
interface exists, was neither held by the pool nor visible on the host), taken with a restart of a zone checker that
could not start at adoption. Every fix has a test that fails on the code before (ten mutants). Open, inferred: a
port OVN installed whose zone key is not committed yet would read as released; `tools/check_zone_flush.py` counts
running sandboxes without a key, and the A-B after the release soak runs it.

**A nineteenth review, of proposal P21 opt-in (714a876), with a second and a third look at its fixes
(2026-11-08).** The Erlang math was right and the option off changed nothing. Six points: each conductor counted only
the creates it handled while only the lease holder plans, and a restart reset the counts; creates no warm VM could
serve (another size or network) counted as demand; zero demand asked a VM of a `--warm 0` template; the target
flipped near a step (simulated: 49 changes in 2 hours); the in-memory counter pruned only when read; hosts that were
down took a share, and per-host Erlang ignored that a claim takes any host's warm VM. All taken in c7060a2: demand is
counted in the database (migration 0007 indexes `claimed_at`), only for the template's own size on the default
network, and only when the option is set or a remote seam is in use; the sets are sized over the hosts that are up,
pooled; at most two more a pass and a dead band of one while demand lasts. The second look found two sizing problems
(each share rounded up, so any demand put a VM on every host; the step counted builds in flight), taken in 3bc4cd8;
the third found both closed. Left as they are and named: trims take ready VMs while builds count (older), a failed
warm claim counts twice, and a host that cannot place its share leaves the pool short (inferred). Every fix has a
test that fails on the code before (fifteen mutants). Measured live after the release soak.

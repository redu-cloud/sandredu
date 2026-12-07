# Measurements

Raw output of the measurement tools (`tools/measure_first_command.py`, `tools/measure_exec.py`) and the host
benchmarks, each file with its start and finish time in UTC. How each run was set up, and what changed between runs,
is in RUNLOG.md under the same times; [docs/report.md](../report.md) puts them together.

## The final set (2026-11-07, single node, OpenStack 2026.2 by Kolla-Ansible in a 4-vCPU nested VM)

Current defaults: warm VMs of public templates left running, data path over signed HTTP, quotas on, egress proxy
and guest events on, Firecracker under the jailer, Cloud Hypervisor confined.

| File | What | Result |
|---|---|---|
| `vm_final_fc_100.json` | Firecracker, 100 warm creates, create to first `node -v` (08:27 to 08:29, after the liveness fix) | 100 of 100 ok, median 38.4 ms, p95 90.1 |
| `vm_final_ch_100.json` | Cloud Hypervisor, the same (08:10 to 08:12) | 100 of 100 ok, median 33.3 ms, p95 69.8 |
| `vm_final_cold_10.json` | 10 creates with no warm VM, ports from the pool (08:16) | 10 of 10 ok; the first also built the snapshot (3047 ms); the other nine 444.7 to 527.1 ms, median 480.8 |
| `vm_final_burst_10x5.json` | 10 creates at once, 5 rounds, after the claim fix (08:37 to 08:38) | 50 of 50 ok, all warm, median 365.8 ms, p95 684.6 |
| `vm_final_exec_fc_true_200.json`, `vm_final_exec_ch_true_200.json` | `true` on a running sandbox, 200 each (08:12 to 08:13) | median 5.17 ms (Firecracker), 4.6 ms (Cloud Hypervisor) |
| `vm_burst_10x5_claim_regression.json` | the same burst before the claim fix (08:29) | 29 of 50 ok: concurrent claims found no warm VM (RUNLOG 08:34 to 08:39) |

## OpenStack 2025.1 (2026-11-07, the same VM redeployed with Kolla-Ansible 20.6.0)

Before the fixes of 11:00 to 11:28 (data path TCP_NODELAY, deadlock retries, oslo.messaging reply wait, uWSGI and
HAProxy timeouts), same defaults as the final set; warm VMs came back every 10 s (no `warm_plan_interval = 2` in
that deploy, and no planner kick yet), so each create met a quiet host:

| File | What | Result |
|---|---|---|
| `vm_2025.1_pre_fix_fc_100.json` | Firecracker, 100 warm creates (10:32 to 10:40) | 100 of 100 ok, median 45.8 ms, p95 87.2 |
| `vm_2025.1_pre_fix_ch_100.json` | Cloud Hypervisor, the same (10:40 to 10:49) | 100 of 100 ok, median 45.6 ms, p95 79.6 |
| `vm_2025.1_pre_fix_exec_fc.json`, `vm_2025.1_pre_fix_exec_ch.json` | `true`, 200 each (10:49) | median 5.42 / 7.46 ms, p95 46.19 / 48.93: every 4th exec took about 45 ms (the data path stall) |
| `vm_2025.1_pre_fix_cold_10.json` | 10 cold creates (10:49) | 10 of 10 ok, median 1033.5 ms: each RPC call waited for the 0.5 s reply poll |
| `vm_2025.1_pre_fix_burst_10x5.json` | 10 at once, 5 rounds (10:49 to 11:00) | 47 of 50 ok: 1 deadlock (500); 2 found no warm VM and no room for a cold one (503): Placement was full, so rounds 4 and 5 started with fewer than 10 warm VMs (inferred, RUNLOG 11:45) |
| `vm_2025.1_pre_fix_fc_100_prefault64.json` | Firecracker with `[agent] prefault_memory_mb = 64` (11:02 to 11:10) | median 39.1 ms, p95 70.6; 108.0 MiB RSS per warm VM against 42.1 |
| `vm_2025.1_pre_fix_fc_100_prefault0_again.json` | the baseline again, A-B-A (11:11 to 11:19) | median 43.8 ms, p95 77.4 |

After the fixes (deployed 11:28; `scripts/vm/measure-2025.1-fixed.sh`). Claims now refill the warm set at once
(140e16e), so each create and its first command overlap the previous create's refill on the VM's 4 vCPUs:

| File | What | Result |
|---|---|---|
| `vm_2025.1_post_fix_rpc.json`, `vm_2025.1_post_fix_rpc_after.json` | 30 bare conductor RPC calls from the API container, before and after the set (11:30, 11:46) | median 12.84 and 10.94 ms (504.9 ms before the reply-wait fix) |
| `vm_2025.1_post_fix_fc_100_settled.json` | Firecracker, 100 warm creates on a quiet host (`--wait-settled`: each after the previous refill, 11:49 to 11:51) | 100 of 100 ok, median 39.0 ms, p95 76.9 (create 19.1, first command 18.7) |
| `vm_2025.1_post_fix_ch_100_settled.json` | Cloud Hypervisor, the same (11:51 to 11:52) | 100 of 100 ok, median 38.7 ms, p95 55.1 (create 19.8, first command 18.0) |
| `vm_2025.1_post_fix_fc_100.json` | Firecracker, 100 warm creates (11:31 to 11:32) | 100 of 100 ok, median 45.0 ms, p95 109.2 (refills in flight) |
| `vm_2025.1_post_fix_ch_100.json` | Cloud Hypervisor, the same (11:32 to 11:33) | 100 of 100 ok, median 45.1 ms, p95 76.1 |
| `vm_2025.1_post_fix_exec_fc.json`, `vm_2025.1_post_fix_exec_ch.json` | `true`, 200 each (11:33) | median 5.89 / 5.04 ms, p95 13.11 / 9.75 (no more 45 ms execs) |
| `vm_2025.1_post_fix_cold_10.json` | 10 cold creates (11:33) | 10 of 10 ok, median 477.2 ms (the first also built the snapshot: 2820 ms) |
| `vm_2025.1_post_fix_burst_10x5.json` | 10 at once, 5 rounds (11:33 to 11:44) | 47 of 50 ok, median 239.2 ms, p95 353.3; one exec got 429 from the per-project cap (it waits for a slot since 9427b5b) and its sandbox, never deleted by the tool, then left too little room: two creates found no warm VM and no room (503) |
| `vm_2025.1_post_fix_idle_resume_fc.json`, `vm_2025.1_post_fix_idle_resume_ch.json` | first exec after an idle pause, 10 each (11:45 to 11:46) | median 13.5 ms (Firecracker), 13.0 ms (Cloud Hypervisor); the next exec 11.3 / 10.3 ms |

2026.2 on the day's code (7b9a82e, deployed 22:21; `scripts/vm/after-soak-2026.2.sh` with `SKIP_SWITCH=1`, RUNLOG 23:07):

| File | What | Result |
|---|---|---|
| `vm_2026.2_final_fc_100.json`, `..._ch_100.json` | warm with the refill in flight, 100 each | 41.3 ms (p95 94.9) and 38.7 ms (p95 99.7) median |
| `vm_2026.2_final_fc_100_settled.json`, `..._ch_100_settled.json` | warm on a quiet host, 100 each | 49.9 ms (p95 119.8) and 51.3 ms (p95 115.1), cause of the gap not known |
| `vm_2026.2_final_exec_fc.json`, `..._exec_ch.json` | `true` 200 times | 5.71 ms (p95 13.33) and 5.22 ms (p95 14.04) |
| `vm_2026.2_final_cold_10.json`, `..._burst_10x5.json` | 10 cold; 10 at once, 5 rounds | 505.2 ms; 321.6 ms (p95 442.8), 50 of 50 |
| `vm_2026.2_final_idle_resume_fc.json`, `..._idle_resume_ch.json` | first exec after an idle pause, 10 each | 27.9 and 35.1 ms |
| `vm_2026.2_final_cold_prefault_*.json` | cold create plus `node -v`, `prefault_cold` on, off, on, 11 each | create 463.3, 326.9, 473.7 ms; first command 21.9, 111.5, 23.6 ms (issue #15) |
| `vm_2026.2_final_cold_standby_*.json` | the same, `vmm_standby` 2, 0, 2 | socket ready 5.1, 67.5, 5.1 ms; whole owner start 305.6, 314.2, 294.4 ms (issue #16) |
| `vm_2026.2_final_rpc_as_sandredu.json` | bare RPC to the conductor, 30 calls, beside the chain | 16.7 ms median |
| `vm_2026.2_final_soak_*`, `..._delete_timings.json`, `..._create_timings.json`, `..._log_warnings.json`, `..._memory_reports.txt` | a 20-minute soak from 22:43:29 | 1216 cycles, 0 failed, no warning; deletes 101.1 ms; cold creates 3471.2 ms median, the Neutron port create 2900.6 of it (140 of 679 from the pool) |
| `vm_2026.2_final_host_down.json` | the silent-agent check | ok: exec 503 in 5.06 s, create 503 in 5.31 s, delete in 5.01 s without the agent |

Network plumbing for `[agent] park_pool_ports` (issue #19):

| File | What | Result |
|---|---|---|
| `vm_2026.2_park_check.txt` | `scripts/vm/park-check.sh`: an OVS internal port moved between namespaces that are not the host's, on a bridge of its own (22:20) | no device event in the host's namespace (udevadm's header line was counted as 1 there), ofport kept, ping 2 of 2; a new port moved out of the host's namespace: 2 events |
| `vm_2025.1_libvirt_samples.txt`, `..._soak_with_mdevctl.log`, `..._soak_without_mdevctl.log` | `scripts/vm/libvirt-mdevctl-check.sh`: Nova's libvirtd without churn, after a restart under a 5-minute soak, and with `mdevctl` renamed (21:47 to 22:02) | piled up: 173 failed thread starts a second and about one CPU without churn; restarted: a few percent of a CPU; without `mdevctl`: 2.3 %, no pile-up |

The 2026.2 release soak (306dece, `[agent] park_pool_ports` on, pool 6, 8 h at concurrency 2 from 2026-11-08 00:22:39,
`scripts/vm/final-soak.sh`, fetched by `scripts/post-release-soak.sh`; RUNLOG 2026-11-08 08:22):

| File | What | Result |
|---|---|---|
| `vm_2026.2_release_soak_soak_soak.log`, `..._soak_soak.json` | `tools/soak.py`, a window every 500 cycles | 28322 cycles, 0 failed; 12343 warm, 15979 cold; no trend |
| `vm_2026.2_release_soak_report.txt` | `tools/soak_report.py` over the soak's files | windows, growth rates, the consistency check |
| `vm_2026.2_release_soak_soak_samples.jsonl` | the sampler, 98 samples | after the first 15 minutes API +7.5 MB/h, conductor +2.8, agent +2.6; threads and descriptors flat |
| `vm_2026.2_release_soak_soak_consistency.txt`, `..._soak-run.txt` | metrics, sandboxes, allocations, ports and sandbox directories after it | 4 warm VMs, 4 allocations, 4 sandbox ports, 12 pool ports, no user sandbox left |
| `vm_2026.2_release_soak_create_timings.json` | `tools/create_timings.py` over the rows' timings | cold 3375.7 ms median, the port step 2933.3; 3658 of 15979 cold creates with a pool port; warm checks 6.0, database 6.2, agent 5.1 ms |
| `vm_2026.2_release_soak_delete_timings.json` | `tools/delete_timings.py` | conductor 123.9 ms median (p99 231.0), agent destroy 81.2; none destroyed twice |
| `vm_2026.2_release_soak_log_warnings.json` | `tools/log_warnings.py` | no WARNING or ERROR line in the agent, conductor or API log |
| `vm_2026.2_release_soak_libvirt.txt` | Nova's libvirtd every 10 minutes | 20 to 21 threads, at most one `mdevctl` thread |
| `vm_2026.2_release_soak_memory_reports.txt` | the agent's and conductor's memory reports (`kill -USR1`) at the start, after 15 minutes and every 2 hours | growth held in malloc's arenas, Python objects flat |
| `vm_2026.2_release_soak_fanout.txt`, `..._final-soak.log` | the conductor's fanout queue before and after; the run's own log | 7 and 7 |

After the release soak, on the final code (f74ac4c, 2026-11-08 08:25 to 10:08, `scripts/vm/after-release-soak.sh`
and `mixed-modes-cold.sh`, fetched by `scripts/post-after-release.sh`; `tools/ab_table.py` tabulates the arms; RUNLOG
08:28 to 10:10):

| File | What | Result |
|---|---|---|
| `vm_2026.2_two_hosts_dedicated_*` | `two-hosts-run.sh` with the second host in dedicated mode (issue #21) | warm sets on both, 4 creates 2 and 2, drain 2.1 s, down after 56.5 s, back 2.1 s, its root removed by host delete |
| `vm_2026.2_rename_ab_arm1-renames-true_*`, `..._arm2-renames-false_*`, `..._arm3-renames-true_*` | `rename-ab.sh`: settings, soak, create timings, warnings, the zone check, per arm (15 minutes) | 884, 2728 and 843 cycles; cold creates 3528.2, 490.2 and 3510.4 ms; zone checks clean |
| `vm_2026.2_warm_demand_arm1-cap8-renames-true_*`, `..._arm2-cap8-renames-false_*` | `warm-demand-run.sh`: P21 with a cap of 8, the ready warm count every 30 s | 45.9 % and 39.4 % cold |
| `vm_2026.2_release2_*` | `release-measure.sh` on the final code: quiet-host runs, the measurement set, idle resume, `top` | warm 54.3 / 49.8 ms quiet, cold 514.1, exec 8.71 / 7.62 |
| `vm_2026.2_mixed_modes_cold.txt` | `mixed-modes-cold.sh`: cold creates with a dedicated second host beside the shared one | the partition trait made, 4 creates on the shared host, both hosts' queries answered (Placement's log) |

The data path over TLS and two sandbox hosts, on 2026.2 (306dece, RUNLOG 2026-11-07 23:34 to 2026-11-08 00:18):

| File | What | Result |
|---|---|---|
| `vm_2026.2_tls_check.log` | `scripts/vm/tls-data-path-check.sh`: a test CA and an agent certificate, `sandredu_enable_tls_backend` deployed by Kolla, then the checks | the agent served HTTPS only, plain HTTP got no answer, no call fell back to RPC |
| `vm_2026.2_tls_exec_plain.json`, `..._exec_tls.json` | `tools/measure_exec.py`, 200 execs each, before and with TLS | 5.42 ms median (p95 11.11) plain, 5.74 ms (p95 13.68) over TLS |
| `vm_2026.2_two_hosts_shared_check.log`, `..._agent2-start.log` | `scripts/vm/two-hosts-run.sh` with the second host in shared mode under the same Nova compute node, no sandbox network (00:08) | warm sets on both after 6.1 s; 4 creates split 2 and 2; drain 4.0 s; the second host down after 56.5 s, its sandbox's exec 503 in 5075.2 ms; back 2.1 s after its agent started; 6 sandboxes deleted |

2025.1 soaks (`tools/soak.py` through `scripts/vm/soak-run.sh`, two clients creating, running a command, writing
and reading a file, deleting, one cycle after another; a sampler beside them every 300 s):

| File | What | Result |
|---|---|---|
| `vm_2025.1_soak1_soak.log` | the first soak on the code of 11:49, 11:53:27 until stopped on purpose at 12:38:13 to soak the latest code (RUNLOG 12:38) | 3500 cycles, 0 failed; last window: create 42.4 ms median (p95 2388.2, the cold creates), exec 24.9, files 37.0, delete 808.4 |
| `vm_2025.1_soak1_samples.jsonl` | memory, threads and descriptors of the sandredu services, namespaces, OVS ports, state size, 11 samples 11:53 to 12:39 | API 511.3 to 522.1 MB RSS over 7 processes |
| `vm_2025.1_soak1_consistency.txt` | metrics, listed sandboxes and Placement allocations after it | 1 `error` and 1 `running` sandbox left (deleted afterwards, RUNLOG 12:38), 4 warm VMs, 5 allocations on sandredu's provider |
| `vm_2025.1_soak2_soak.json`, `vm_2025.1_soak2_soak.log` | the second soak on 71fcffc, 8 h from 12:42:33 to 20:42:36 (RUNLOG 20:43) | 42798 cycles, 0 failed, 24217 warm and 18581 cold creates; per window: create 37.6 to 61.1 ms median (p95 2458 to 2702), exec 25.8 to 29.9, files 37.1 to 43.0, delete 423 to 527 |
| `vm_2025.1_soak2_samples.jsonl` | the sampler, 98 samples 12:42 to 20:44 | after the first 15 minutes: agent RSS +9.9 MB/h, API +4.8 MB/h, conductor +0.7 MB/h; threads and descriptors flat |
| `vm_2025.1_soak2_consistency.txt` | metrics, listed sandboxes, allocations and ports after it | 4 warm VMs, 4 allocations, 4 sandbox ports, 3 pool ports, no user sandbox left |
| `vm_2025.1_soak2_report.txt` | `tools/soak_report.py` over the three files above | the windows and growth rates |
| `vm_2025.1_soak2_delete_timings.json` | `tools/delete_timings.py` over the conductor and agent logs | conductor 440.0 ms median (p90 1073.4), agent destroy 375.8 ms (network 331.6); all 42798 sandboxes cleaned up twice, 301 false orphans |
| `vm_2025.1_soak2_create_timings.json` | `tools/create_timings.py` over the sandbox rows' `timings` | warm: checks 5.5 ms, database claim 10.5, agent claim 5.9; cold: 841.7 ms median, 10439 of 18581 with a pool port, 97 without `ovn-installed` after 30 s |
| `vm_2025.1_soak2_log_warnings.json` | `tools/log_warnings.py`: warnings by kind | agent 42798 `owner process exited`, 334 pool port `PortNotFound`, 9 urllib3 pool full; conductor 301 orphans, 3 stale allocations |

2025.1 after the fixes made during the second soak (6844654, deployed 20:44; `scripts/vm/after-soak2-2025.1.sh`, RUNLOG 20:56):

| File | What | Result |
|---|---|---|
| `vm_2025.1_postfix_soak_soak.log`, `..._soak_soak.json` | a 20-minute soak at concurrency 2 from 20:46:37 | 2075 cycles, 0 failed, 963 warm and 1112 cold; per window: create 525 to 563 ms median (half the creates cold), exec 34.6 to 35.5, files 48.9 to 49.9, delete 174 to 179 (p95 247 to 280) |
| `vm_2025.1_postfix_soak_samples.jsonl`, `..._soak_consistency.txt`, `..._soak-run.txt` | the sampler, the end state | namespaces and br-int ports back to 5 and 6; 4 warm VMs, 4 allocations, 4 sandbox ports, 5 pool ports, 2 Firecracker processes |
| `vm_2025.1_postfix_delete_timings.json` | `tools/delete_timings.py` | conductor 137.6 ms median (p99 255.4), agent destroy 75.5 ms (network 30.0); no sandbox cleaned twice, no false orphan |
| `vm_2025.1_postfix_create_timings.json` | `tools/create_timings.py` | cold 960.2 ms median in the conductor; no create without `ovn-installed`; owner process from standby: spawn 3.4 ms, socket ready 5.2 |
| `vm_2025.1_postfix_log_warnings.json` | `tools/log_warnings.py` | agent: 69577 `does not answer` (the leftover directories, fixed in 038ba87), nothing else; conductor: none |
| `vm_2025.1_postfix_fanout.txt` | the conductor's fanout stream before and after | 74033 and 74033: no fanout cast |
| `vm_2025.1_postfix_memory_reports.txt` | `kill -USR1` reports of the agent and conductor at 0, 5 and 22 minutes | tracked Python objects fell in the last 17 minutes; RSS rose with malloc |
| `vm_2025.1_postfix_host_down.json` | `tools/check_host_down.py` | ok: exec 503 in 5.0 s, create 503 in 89.6 ms, delete 204 in 5.0 s while the agent was stopped; the deleted sandbox gone 0.1 s after the agent was back |
| `vm_2025.1_postfix_exec_fc_true_200.json` | `true` 200 times on a running Firecracker sandbox, quiet host (21:16) | median 6.71 ms, p95 15.95 |

2025.1 after the leftover-directory fix (9ace821, deployed 21:22; RUNLOG 21:38):

| File | What | Result |
|---|---|---|
| `vm_2025.1_fix2_soak_soak.log`, `..._soak_soak.json`, `..._soak_samples.jsonl`, `..._soak_consistency.txt`, `..._soak-run.txt` | a 20-minute soak from 21:24:26, medians by path in each window | 2054 cycles, 0 failed, 939 warm and 1115 cold; warm create 39.1 to 41.1 ms, first command 31.5 to 34.8; cold create 950 to 1012 ms, first command 31.7 to 36.0; 4 sandbox directories at the end, all answering |
| `vm_2025.1_fix2_delete_timings.json`, `..._create_timings.json`, `..._log_warnings.json`, `..._fanout.txt`, `..._memory_reports.txt` | the same summaries as above | deletes 136.3 ms median in the conductor; no warning in the agent or the conductor; no fanout message |

## The rebuilt public templates (2026-11-27, the build PC's Firecracker v1.17.0, rootless)

`tools/check_live_template.py` on each template of rollout step 2 (docs/admin/rollout-step2.md, section 1), one after
the other, each finished at the time given (UTC, the file's time). Each line is one step; `ok` is the step's verdict.
The check's stderr held one line each, the relay refusing the login tried after the revoke (`InvalidState: the
sandbox's SSH server is not running`), which is the expected answer.

| File | What | Result |
|---|---|---|
| `pc_template_check_20261127_ubuntu-node.jsonl` | ubuntu-node at 1 vCPU and 1024 MiB (14:48:57) | every step ok: snapshot 2.29 s, restore and claim 15.6 ms, PTY 44.0 ms, SSH login 0.24 s, revoke ended the client in 1.33 s |
| `pc_template_check_20261127_docker.jsonl` | docker at 2 vCPUs, 2048 MiB, warm-up `docker-start` (14:49:17) | every step ok: snapshot 4.98 s, 20.5 ms, PTY 25.5 ms, SSH 0.25 s, revoke 1.37 s; Docker 29.1.3 ran a busybox container |
| `pc_template_check_20261127_desktop-browser.jsonl` | desktop-browser at 2 vCPUs, 2048 MiB, warm-up `desktop-start` (14:54:49) | every step ok: snapshot 6.47 s, 15.7 ms, PTY 19.1 ms, SSH 0.24 s, revoke 1.38 s; noVNC 200, Firefox 161.0 |
| `pc_template_check_20261127_agents.jsonl` | agents at 2 vCPUs, 2048 MiB (14:59:21 to 14:59:32) | every step ok: snapshot 3.52 s, 14.7 ms, PTY 19.9 ms, SSH 0.24 s, revoke 1.30 s; Claude Code 2.1.332, codex-cli 0.172.0, OpenCode 1.19.6 |

After the security review's fixes (the sweep rewritten: one reading of every process per pass, SIGSTOP, then KILL),
the same four checks again, 15:45:35 to 15:46:25, on a busier PC (other programs running: boot and claim times
higher than above, not comparable):

| File | What | Result |
|---|---|---|
| `pc_template_check_20261127_final_<name>.jsonl` (ubuntu-node, docker, desktop-browser, agents) | the same checks with the final script | every step ok in all four; the revoke ended the client 0.04, 0.05, 0.06 and 0.04 s after it (1.30 to 1.38 s above, with the first fix's TERM, 1 s, KILL); no `sleep` left, a new login refused, sshd stopped |

Earlier files trace the work that led there: the first warm measurements, the burst fixes, the data path, quota
caching and the running warm VMs.

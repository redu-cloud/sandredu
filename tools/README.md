# Tools

Measurement and check scripts. Each file's docstring has its usage. The ones that talk to a deployed cloud take
`--cloud` (default `OS_CLOUD`, else `kolla-admin`) and find sandredu in the Keystone catalog (service type
`sandbox`); the VM scripts in `scripts/vm/` run them inside the test VM. Results of the runs so far are in
`docs/measurements/` and `RUNLOG.md`.

## Measure

| Tool | What it measures | Runs against |
|---|---|---|
| `measure_first_command.py` | create to the first command succeeding, the ComputeSDK way; one at a time or `--burst N` at once; `--wait-warm` / `--wait-settled`; `--network`, `--gap-s` | a deployed API |
| `neutron_overlap.py` | each create's port create split into Neutron's own time and the wait before it, the requests Neutron served meanwhile and its own port status lines (`docs/warm-networks.md` section 8) | a `measure_first_command.py` run and the files `scripts/vm/neutron-window.py` cuts |
| `measure_exec.py` | exec latency on one running sandbox, N times | a deployed API |
| `measure_idle_resume.py` | the first exec after an idle pause (the resume), per engine | a deployed API |
| `measure_rpc.py` | bare oslo.messaging round trips to the conductor with the service's configuration; exits 1 when no call reached the conductor | inside the API container, as `sandredu` (`podman exec --user sandredu`): run as root it leaves root-owned lock files the API then cannot open |
| `probe_rpc_options.py` | RPC round trips to an in-process server, with one RabbitMQ option changed at a time | inside the API container, as `sandredu` |
| `soak.py` | create, exec, files, delete for hours; failures and timings per window | a deployed API |
| `delete_timings.py` | where a delete's time goes, from the conductor's and agent's timing lines: each part's median, p90 and p99, destroys by reason, the RPC overhead | the conductor and agent log files |
| `create_timings.py` | where creates spent their time, from the `timings` stored on sandbox rows: warm and cold counts, each part's median and p90, pool misses, ports OVN never installed | a JSON-lines export of the rows |
| `soak_compare.py A B` | two soaks' memory trends side by side: RSS slope per hour of the API, conductor and agent by least squares after the first 15 minutes, and cycles per hour | two `soak_samples.jsonl` files (and their `soak.json`) |
| `log_warnings.py` | WARNING and ERROR lines of oslo.log files counted by message (ids and numbers taken out): how noisy normal operation is | the service log files |
| `shim_start_bench.py` | an owner process's cold start on this host in the parts the agent times (spawn, until its socket accepts, the status call) and its own start timings: Firecracker without the jailer, no OpenStack; `--launcher vmm --standby N` starts them through a vmm server with N in standby (issue #16) | a snapshot from `fc_host_bench.py`, `/dev/kvm` |
| `warm_age_vs_latency.py` | whether quiet-host warm creates that claimed a just-filled VM were slower: each run's total against its warm VM's age (medians by half and quarter, rank correlation) | a `measure_first_command.py` JSON and the ages TSV `scripts/vm/release-measure.sh` writes |
| `ab_table.py` | a Markdown table of the A-B arms after the release soak (`rename-ab.sh`, `warm-demand-run.sh`): cold share, port and cold-path times, per-cycle medians, CPU of Neutron, MariaDB and OVN, the zone check | the files `scripts/post-after-release.sh` copies into `docs/measurements` |
| `soak_report.py` | a summary of a soak directory: windows over time (with cold creates per window), per-service memory, threads and descriptors per hour, over the whole soak and after its first 15 minutes | a copied soak directory |
| `check_shared_disks.py` | sandboxes started one after another from a snapshot on this state directory: time, bytes written, what another program's synced write waits, and that every disk stays its own (`docs/admin/shared-disks.md`); exit 1 on any failure | a test machine as root, `/dev/kvm`; never a host that serves sandboxes |
| `fc_host_bench.py` | Firecracker restore, claim and exec on the host, no OpenStack | the host, `/dev/kvm` |
| `probe_elastic_top.py` | a Firecracker VM grown live from its boot memory to a top (default 512 to 8192 MiB) and back, under a load, per kernel setting (`docs/elastic.md`, "Lifting the 4x rule"): the guest's zones, memory map, kernel log, each resize's time | the test VM's vmm container, as root |
| `shim_smoke.py` | owner processes as separate processes, each with a warm VM, and their timings | the host, `/dev/kvm` |

## Check

| Tool | What it checks | Runs against |
|---|---|---|
| `check_sandbox_isolation.py` | one sandbox cannot connect to another on the sandbox network | a deployed API |
| `check_egress_local.py` | a sandbox cannot reach link-local addresses (the metadata service), while DNS and HTTPS work | a deployed API |
| `check_engine_e2e.py` | end to end on one template, any engine: create with rules, a command (and the guest's CPU), a file written and read, DNS, an allowed and a refused HTTPS site, the metadata address refused, a refused command, delete; one JSON line | a deployed API |
| `check_network_integration.py` | sandboxes on a network of the project's: default and chosen security groups, the project's own port (`port_id`) with a fixed IP and a floating IP reached from this machine, the port released after the delete, list filters and pages; one JSON line, removes what it made | a deployed API with Neutron, run where the external network is reachable |
| `check_background_exec.py` | background commands: a line a second streamed by long polls (when each arrived), TERM and group kills, 4 MB of output against the 1 MiB kept, no idle pause while a quiet one runs, the list and the event log; one JSON line, deletes its sandbox | a deployed API |
| `check_volumes.py` | Cinder volumes on sandboxes: a blank volume formatted and mounted, a file still there in the next sandbox, the volume available after each delete, create times with and without, the event log; one JSON line, deletes what it made | a deployed API with Cinder |
| `check_long_exec.py` | an exec longer than a minute comes back through every proxy on the way | a deployed API |
| `check_elastic_ranges.py` | each sandbox's own resize range from its create size (`resize` in its view, 400s naming it, a fork keeping its parent's) | a deployed API |
| `check_file_ranges.py` | file reads in parts: 413 for a plain read of a long file, 206 parts, the whole file through the client | a deployed API, a template with the 2026-11-07 guest agent |
| `check_two_hosts.py` | with a second agent in the test VM (`scripts/vm/second-agent.sh`): warm sets on both hosts, creates on both, a drain, a silent host, back again (issue #14; written, not run yet) | a cloud with two sandbox hosts |
| `check_host_down.py` | with the agent stopped (the vmm keeps sandboxes running): exec answers 503 at once, a create and a delete do not wait, and after the restart the deleted sandbox is destroyed | inside the test VM (stops and starts the agent) |
| `check_claim_concurrency.py` | N concurrent warm claims each get their own warm VM, against the real database | inside the API container |
| `agent_host_soak.py` | the agent's own memory over hundreds of sandboxes on this host (cold builds, or warm fills with `--warm`, each with a claim, a command and a destroy), with the vmm as its own process: Python objects and malloc before and after (issue #17) | `/dev/kvm`, Firecracker and a template |
| `check_docs.py` | every relative link in the Markdown files points at a file that exists, and every `#anchor` at a heading | the repository (CI runs it) |
| `gen_cli_ref.py` | writes `docs/reference/cli.md` from the `openstack sandbox` commands' argument parsers; `--check` fails when the file is not current | the repository (CI runs `--check`; `tox -e gencli` writes it) |
| `gen_config_ref.py` | writes `docs/reference/config.md` from the options sandredu registers; `--check` fails when the file is not current | the repository (CI runs `--check`; `tox -e genconfig` writes it) |
| `check_zone_flush.py` | a recycled port's conntrack entries are gone once OVN deleted its zone's key (`[agent] rename_pool_ports`, issue #20) | inside the test VM (sudo for Kolla's `openvswitch_vswitchd`) |

## Other

- `sbx.py`: a minimal client (Keystone session, endpoint from the catalog) for manual checks.
- `serial_console.py --port DEV run|push|prepare`: drives a logged-in shell on a serial console for the three-machine
  test: one command at a time with its exit code and output, Ctrl-C after a
  timeout, file pushes in base64 chunks checked by sha256; refuses a console at a login or password prompt.
- `release_body.py NOTES TAG`: a release notes file with its relative links pointing at the repository at TAG, for
  the body of a GitHub release (`gh release create TAG --notes-file`), which does not resolve relative links.

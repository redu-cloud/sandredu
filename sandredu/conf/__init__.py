"""Configuration options (oslo.config). One module so `oslo-config-generator --namespace sandredu` sees all."""

from __future__ import annotations

import socket

from keystoneauth1 import loading as ks_loading
from oslo_config import cfg

CONF = cfg.CONF

default_opts = [
    cfg.StrOpt("host", default=socket.gethostname(), sample_default="<current hostname>",
               help="Name of this host. On hosts shared with nova-compute it must equal the compute node's "
                    "resource provider name and the OVN chassis hostname."),
    cfg.StrOpt("state_path", default="/var/lib/sandredu", help="Top-level directory for sandredu state."),
    cfg.IntOpt("malloc_arena_max", default=0, min=0,
               help="At the API's, conductor's and agent's start, cap glibc malloc's arenas at this many (mallopt "
                    "M_ARENA_MAX, as the MALLOC_ARENA_MAX environment variable does); 0 leaves glibc's default (8 "
                    "per CPU on 64-bit). Threaded services keep memory they freed in per-thread arenas: in the "
                    "2026.2 release soak the conductor's and agent's growth was such memory, not objects kept "
                    "(issue #17). With 2 in a 4-hour soak the conductor's free memory in its arenas stayed at 4 to "
                    "7 MiB instead of 40 to 51, its RSS about 40 MB lower and nearly flat, at 2.5 % fewer cycles; "
                    "the API's RSS grew faster (proposal P25)."),
]

api_opts = [
    cfg.HostAddressOpt("bind_host", default="0.0.0.0", help="Address the API listens on (standalone mode)."),
    cfg.PortOpt("bind_port", default=9070, help="Port of the sandredu API."),
    cfg.StrOpt("auth_strategy", default="keystone",
               choices=[("keystone", "keystonemiddleware validates every request's token"),
                        ("noauth", "no authentication (tests only)")],
               help="How the API authenticates requests."),
    cfg.IntOpt("max_output_bytes", default=1024 * 1024, help="Largest stdout/stderr returned by exec."),
    cfg.IntOpt("create_timeout", default=60, help="Seconds a synchronous create waits for the sandbox."),
    cfg.IntOpt("rpc_timeout", default=60, help="Seconds for API to agent/conductor RPC calls."),
    cfg.FloatOpt("warm_claim_timeout_s", default=5.0, min=0.1,
                 help="Seconds a create waits for the agent to claim a warm VM (data path or RPC) before it drops "
                      "that VM and takes the cold path. A healthy claim takes milliseconds; a claim that also grows "
                      "the scratch disk (disk_gb above the template's) takes longer. Read by the API."),
    cfg.IntOpt("template_cache_s", default=10, help="Seconds an API process caches a template lookup."),
    cfg.IntOpt("default_exec_timeout_ms", default=60000,
               help="Kill deadline for exec when the request gives none (the guest kills the process group)."),
    cfg.IntOpt("max_snapshots_per_project", default=10, min=0,
               help="Snapshots a project may hold at once (decision D14); taking one more answers 413. A fork's "
                    "snapshot is not counted: it is deleted once its sandbox runs. 0: none may be taken."),
    cfg.IntOpt("max_lifetime_days", default=365, min=0, max=24855,
               help="Longest a sandbox may live, in days, counted from when it began (its claim, or its create): the "
                    "largest timeout_s (in seconds) a create may ask for, and the end no extend goes past. A create "
                    "without timeout_s gets [conductor] default_timeout_s, cut to this. Lowering it shortens no "
                    "sandbox that already has a later end; it holds for creates and extends from then on. 0: no "
                    "cap (decision D20): a create may also ask for no end (timeout_s 0, its expires_at null), and "
                    "an extend with timeout_s 0 takes a sandbox's end away. At most 24855, so that timeout_s fits "
                    "its 32-bit column. Read by the API."),
    cfg.IntOpt("max_exec_timeout_ms", default=3600000, min=1000, max=86400000,
               help="Largest timeout_ms an exec may ask for. An exec holds an API worker thread until it ends, so "
                    "long ones also count against max_execs_per_project."),
    cfg.IntOpt("max_execs_per_project", default=4, min=0,
               help="Execs one project may wait for at once in one API process (uWSGI process), and long polls of its "
                    "background commands, which count alike; one more waits up to exec_slot_wait_ms for a slot, then "
                    "gets 429 (a long poll: what there is by then). Keeps one project's long commands from holding "
                    "every worker thread. 0: no limit."),
    cfg.IntOpt("exec_slot_wait_ms", default=2000, min=0, max=60000,
               help="Milliseconds an exec waits for a slot when its project has max_execs_per_project running in "
                    "this API process, before 429 (a long poll of a background command: before it answers what there "
                    "is). Lets a burst of short commands queue instead of failing. At most half of "
                    "max_execs_per_project (at least 1) wait per project; more get 429 at once. 0: none waits."),
    cfg.StrOpt("data_path", default="rpc",
               choices=[("rpc", "oslo.messaging only"),
                        ("direct", "HMAC-signed HTTP to the agent's data path ([data_path] secret), and RPC when "
                                   "the agent has no data path or cannot be reached")],
               help="How the API reaches agents for claim, exec, files, actions and events."),
    cfg.BoolOpt("warm_network_attach", default=False,
                help="A create on a network of the owner's (network_id other than [neutron] sandbox_network_id), with "
                     "no volumes and not from a snapshot, takes a warm VM of its template and size and moves it onto "
                     "a port of that network at the claim, on hosts whose agent reports that it can "
                     "(docs/warm-networks.md); off: such creates take the cold path. Read by the API and, for the "
                     "warm sets' demand, the conductor: set the same value for both. Turn it on once every agent "
                     "runs a release that has it (older agents report nothing, and their hosts are skipped)."),
    cfg.IntOpt("caller_check_cache_s", default=0, min=0, max=300,
               help="Seconds an API process keeps what Neutron answered a project about a network and a security "
                    "group (by id) that a create named, instead of asking again with the caller's token on every "
                    "create (about a round trip each; docs/warm-networks.md section 11). Only answers that found "
                    "the network or group are kept, per project. A network or group deleted, unshared or made "
                    "unusable since still passes this check in that process for up to this long (the port create "
                    "fails for one that is gone). 0: asked on every create. Read by the API."),
    cfg.BoolOpt("direct_state_ops", default=False,
                help="Direct pause and resume (docs/direct-pause-resume.md): a create that asks for its direct endpoint "
                     "may ask its token to carry pause and resume too (direct_ops), and POST /v1/direct/leases, the "
                     "front service's leases that let an owner process answer them, is served. Off: no new token gets "
                     "them, and that route is refused (403 direct_state_off), so within 7 s every lease lapses and every "
                     "token loses pause, resume and the wake of an idle-paused sandbox, while exec on running sandboxes "
                     "goes on. The revoke of a token (the action direct_revoke) and the events reads are served either "
                     "way. Read by the API."),
    cfg.FloatOpt("warm_network_attach_timeout_s", default=35.0, min=1.0,
                 help="Seconds a create waits for the agent to move a claimed warm VM onto a port of the owner's "
                      "network ([api] warm_network_attach): Neutron's port create and OVN's install, up to 30 s, a "
                      "call of its own before the claim, which warm_claim_timeout_s bounds. A move refused with "
                      "nothing changed gives the VM back; one with no answer in time deletes it; either way the "
                      "create takes the cold path (docs/warm-networks.md, section 5a). Read by the API."),
]

conductor_opts = [
    cfg.IntOpt("warm_plan_interval", default=10, help="Seconds between asking the seam for warm-set targets."),
    cfg.FloatOpt("warm_plan_min_gap_s", default=0.5, min=0,
                 help="Claims and deletes wake the warm planning early (warm VMs are refilled at once, not at the "
                      "next warm_plan_interval); passes stay at least this many seconds apart."),
    cfg.IntOpt("host_down_after_s", default=60, min=0,
               help="A host whose agent has not reported for this long gets no new sandboxes and no new warm VMs "
                    "(its running ones stay; agents report every [agent] report_interval), and calls to its "
                    "sandboxes answer 503 at once when its agent does not answer a status call either. Read by "
                    "the conductor and the API: set the same value for both. 0: never."),
    cfg.IntOpt("warm_retry_max_s", default=300, min=0,
               help="Longest pause before building warm VMs again for a host, template and size whose last builds "
                    "failed. The pause starts at warm_plan_interval and doubles with each failure in a row; after "
                    "failures one VM is built at a time, and the first success ends the pause."),
    cfg.IntOpt("reconcile_interval", default=60, help="Seconds between DB/agent/Placement reconciliation runs."),
    cfg.IntOpt("purge_usage_after_days", default=90, min=0,
               help="About once an hour one conductor removes the usage rows (GET /v1/usage) of sandboxes whose "
                    "totals were final and last written more than this many days ago. They outlive the sandbox "
                    "rows' purge (purge_deleted_after_days) on purpose: billing reads them after the sandbox is gone. "
                    "0: never."),
    cfg.IntOpt("purge_deleted_after_days", default=30, min=0,
               help="About once an hour one conductor removes the rows of sandboxes deleted more than this many "
                    "days ago, and deleted templates no row refers to, in batches (what sandredu-manage db purge "
                    "does). Sandboxes are short-lived, so their rows pile up fast. 0: never; purge with "
                    "sandredu-manage db purge instead."),
    cfg.IntOpt("default_timeout_s", default=3600,
               help="Sandbox lifetime in seconds when the create gives no timeout_s, cut to [api] max_lifetime_days "
                    "(365 days by default; with no cap, kept as it is). Read by the API, which passes the value on "
                    "to the conductor."),
    cfg.IntOpt("build_timeout", default=600,
               help="Seconds a sandbox may stay in building/claiming before the reconciler deletes it (an agent "
                    "that crashed mid-build never reports back)."),
    cfg.IntOpt("delete_timeout", default=300, min=30,
               help="Seconds a sandbox may stay in deleting before the reconciler finishes the delete (a conductor "
                    "that stopped in the middle of one never does, and the row keeps its Placement allocation)."),
]

agent_opts = [
    cfg.ListOpt("engines", default=["firecracker"],
                help="Engines enabled on this host: firecracker, cloud-hypervisor, qemu (the last one also runs "
                     "without /dev/kvm, by software emulation; see [qemu])."),
    cfg.StrOpt("shim_mode", default="process",
               choices=[("process", "one owner process (sandredu-shim) per sandbox (production)"),
                        ("inline", "the owner logic runs inside the agent (tests)")],
               help="Where each sandbox's owner logic runs."),
    cfg.StrOpt("shim_python", default="", help="Python interpreter for shims; empty = the agent's own."),
    cfg.StrOpt("shim_launcher", default="vmm",
               choices=[("vmm", "children of sandredu-vmm: they survive agent restarts, and their VMs get "
                                "per-VM cgroups below the vmm's delegated cgroup (production)"),
                        ("local", "children of the agent (development without sandredu-vmm)")],
               help="Which process starts the owner processes ([agent] shim_mode = process)."),
    cfg.IntOpt("vmm_standby", default=2, min=0,
               help="Owner processes sandredu-vmm keeps started ahead of need with sandredu imported, so a cold "
                    "create's or a warm fill's owner process skips the interpreter's start and the imports (22.8 "
                    "instead of 79.9 ms on a bare host). About 10 MB of memory each; 0 turns it off. The agent "
                    "tells the vmm at every report."),
    cfg.FloatOpt("sandboxes_cpu_share", default=0.0, min=0.0, max=1.0,
                 help="The share of this host's CPU threads (os.cpu_count()) all its sandboxes together may use: "
                      "0.5 on 12 threads is 6 CPUs, never less than one. 0 = no cap. Written as the cpu.max of the "
                      "sandboxes' parent cgroup, over the cap each VM's own cgroup puts on it (its vCPUs). The "
                      "agent sends it to sandredu-vmm at every report and the vmm writes it (the vmm reads no "
                      "configuration: a change there would restart it and end every sandbox on the host); GET "
                      "/v1/hosts shows what is in effect as capacity.sandboxes_cpu_max (null: not known, such as "
                      "with a vmm from before it). Needs shim_launcher = vmm and an engine with cgroup limits "
                      "([firecracker] cgroup_limits). Meant for [placement] book_vcpus = false (docs/placement.md) on "
                      "hosts where sandboxes_cpu_weight is not in effect: a cap also stops sandboxes from using CPU "
                      "that nothing else on the host wants."),
    cfg.IntOpt("sandboxes_cpu_weight", default=10, min=0, max=10000,
               help="What all of this host's sandboxes together get of a CPU that others on the host want too: this "
                    "weight against the 100 each of Nova's VMs, the containers and the host's services (cgroup v2 "
                    "cpu.weight). What none of those wants is theirs, all of it. The kernel divides each CPU by itself: "
                    "with 10, a VM's thread gets up to ten parts of eleven of a CPU it shares with a thread of a sandbox "
                    "(about half while VMs want every CPU and one thread of one sandbox is all there is beside them), and on "
                    "a host whose VMs want every CPU all sandboxes together get a tenth to a fifth of it. 0 = only what "
                    "none of those wants (cpu.idle), so next to nothing on such a host. The agent sends it to sandredu-vmm "
                    "at every report. In effect where the vmm has the VMs in a cgroup of their own at the top of the host's "
                    "tree (sandredu-vmm --vms-cgroup; the Kolla role does): GET /v1/hosts shows it as "
                    "capacity.sandboxes_cpu_weight, null where it is not (docs/placement.md, \"Nova's VMs first\")."),
    cfg.StrOpt("vmm_socket", default="$state_path/vmm.sock", help="sandredu-vmm control socket."),
    cfg.StrOpt("keep_warm_running", default="public",
               choices=[("none", "pause every warm VM until it is claimed"),
                        ("public", "keep warm VMs of public templates (admins publish them) running and pause the "
                                   "rest: a member's private image cannot burn CPU in warm VMs nobody pays for"),
                        ("all", "keep every warm VM running (only for clouds whose templates are all trusted)")],
               help="Warm VMs left running are claimed faster: no resume and an awake guest (measured: create plus "
                    "first command 36.4 ms against 46.3 ms median, about 1 MiB more memory and 0.05 % of a CPU per "
                    "idle VM over 10 minutes; docs/report.md)."),
    cfg.BoolOpt("prefault", default=True,
                help="Run the template's warm-up command in each warm clone before pausing it (measured: halves "
                     "the first command on the critical path, RUNLOG 2026-11-07 00:24)."),
    cfg.BoolOpt("prefault_cold", default=False,
                help="Also run the warm-up command in a VM made for a cold create, before the create answers. Off "
                     "since 2026-11-07: measured on 2026.2 (cold create plus `node -v`, 11 each, on, off, on) the "
                     "create was about 140 ms faster without it and the first command about 90 ms slower, even with "
                     "the warm-up command as the first command (issue #15)."),
    cfg.IntOpt("prefault_memory_mb", default=0, min=0, max=4096,
               help="MiB of free guest memory each warm VM writes once at warm fill (in /dev/shm, at most half the "
                    "guest's memory), so the first commands after a claim find their pages already backed on the "
                    "host. Costs that much host memory per warm VM, kept until the VM ends. 0: off."),
    cfg.IntOpt("report_interval", default=10, help="Seconds between state reports to the conductor."),
    cfg.HostAddressOpt("data_path_bind", default="127.0.0.1",
                       help="Address of the agent's data path listener (the host's internal API address)."),
    cfg.PortOpt("data_path_port", default=0, help="Port of the agent's data path listener; 0 turns it off."),
    cfg.StrOpt("data_path_url", default="",
               help="URL the API uses to reach this agent's data path; default http://<data_path_bind>:<port>."),
    cfg.IntOpt("port_pool_size", default=2, min=0,
               help="Neutron ports kept ready on this host for cold creates on the sandbox network (a port "
                    "create costs about 350 ms, 1.3 s under load on 2025.1). 0 turns the pool off."),
    cfg.BoolOpt("port_recycle", default=True,
                help="A deleted sandbox's port on the shared sandbox network goes back into the port pool when it "
                     "has room (renamed in Neutron off the delete's path) instead of being deleted. The next "
                     "sandbox on this host may get the same address."),
    cfg.BoolOpt("ready_ports", default=False,
                help="Keep one Neutron port ready on this host per project and network of the owner's while a "
                     "sandbox of that project has its port on that network here (running, paused or suspended): made "
                     "in the background after a create onto that network was answered here, in the project, with the "
                     "security groups Neutron reported on that create's port, bound to this host. The next move "
                     "([api] warm_network_attach) or cold create onto that network for that project that asks for the "
                     "same groups (or none, as that create did) takes it after one look at it in Neutron, instead of a "
                     "port create; a port gone or changed meanwhile is not used. Groups a create names get a ready port "
                     "only once a later create on that network here named the same groups, and a port without port "
                     "security never is one. Deleted with the last such sandbox here and at the agent's start. Never "
                     "on the sandbox network, never for a create on the owner's own port (port_id). Each ready port "
                     "counts against the project's port quota, holds an address of its subnet and keeps the groups it "
                     "carries in use while it waits; it keeps the network from being deleted only while a sandbox of "
                     "the project is on it here, which does that already (docs/warm-networks.md, section 9). For redu: "
                     "turn it on only together with redu's shared closed group (one group per rule set): with its "
                     "group per create no create repeats its groups, so no ready port is ever made or taken. Off: no "
                     "ready ports."),
    cfg.BoolOpt("park_pool_ports", default=False,
                help="When a sandbox's port goes back into the port pool, keep its OVS interface too: down, without "
                     "addresses, in the network namespace sbpark, and move it into the next sandbox's namespace "
                     "instead of making a new one. A sandbox whose port comes from the pool then moves no network "
                     "device out of the host's root namespace, which Nova's libvirt 10.0 answers with an mdevctl "
                     "thread each (issue #19), and its port is already plugged and installed by OVN."),
    cfg.BoolOpt("rename_pool_ports", default=False,
                help="Rename a pool port in Neutron to the sandbox that takes it (name, device_owner, device_id) and "
                     "back to a pool port when it returns. Off: a recycled port costs Neutron no call, and a "
                     "returned port can be taken again as soon as OVN has released its conntrack zone (the zone's "
                     "flush confirmed), not after a rename, which waits behind every other port call under churn "
                     "(issue #20). Ports then keep their pool name and owner while sandboxes use them, so "
                     "`openstack port list --device-id <sandbox>` finds nothing; the agent finds a sandbox's port "
                     "through its OVS interface. Needs OVN. Off by default since 0.1.0 (proposal P24: under churn "
                     "on 2026.2 cold creates took 490 ms median without the renames and about 3.5 s with them); true "
                     "keeps the Neutron names."),
    cfg.FloatOpt("gateway_check_s", default=2.0, min=0,
                 help="Seconds a sandbox's port on the shared sandbox network ([neutron] sandbox_network_id) may take "
                      "to get an ARP answer from its subnet's gateway, asked from the sandbox's namespace once OVN "
                      "marked the port installed. A pool port that gets none is deleted and the sandbox gets a new "
                      "port; a new port that gets none is used anyway (a warning) and is not recycled. Once two ports "
                      "in a row got none, the gateway or the host's OVN is taken to be silent: the port is used, and "
                      "the check pauses on that network for a minute. Checked only when a Neutron port holds the "
                      "gateway's address (a router). A recycled pool port once gave every sandbox no egress while OVN "
                      "showed it bound (reported from a Kolla 2026.1 cloud, 2026-11-15). 0 turns the check off."),
    cfg.IntOpt("snapshot_unused_hours", default=72, min=0,
               help="A snapshot nobody started a VM from for this long, and no live sandbox uses, is removed "
                    "(it is rebuilt on the next request for that shape). 0 keeps them."),
    cfg.IntOpt("template_gc_min_age_s", default=600, min=0,
               help="Local files of a deleted template, and stale snapshots, are removed once older than this."),
    cfg.IntOpt("events_guest_max_mb", default=64, min=1,
               help="MiB of guest events (process starts and exits reported from inside the VM, advisory) written to "
                    "one sandbox's event log; beyond it they are counted, not written. Host records are not "
                    "limited. Untrusted code decides how many guest events there are."),
    cfg.IntOpt("events_guest_rate", default=200, min=1,
               help="Guest events per second written to one sandbox's event log (a burst of ten seconds' worth is "
                    "allowed); the rest are counted, not written. Rules see every event either way."),
    cfg.IntOpt("events_retention_hours", default=168, min=0,
               help="Hours an archived event log of a destroyed sandbox (<state>/sandboxes/archive/<UTC day>/"
                    "<id>.events.jsonl) is kept on the host at least; whole days are removed, so up to a day "
                    "longer. 0 keeps them forever. Not for sandboxes of long_retention_projects."),
    cfg.ListOpt("long_retention_projects", default=[],
                help="Project ids whose destroyed sandboxes' event logs get the long retention instead of "
                     "events_retention_hours: kept in full for long_retention_full_days, then as a summary (times, "
                     "event kinds, byte sizes and durations; no commands, paths, output, hosts, addresses or ports) "
                     "until long_retention_days after the sandbox's end, then deleted. Such a log is archived under "
                     "<state>/sandboxes/archive-long/<UTC day>/, which events_retention_hours never prunes. The "
                     "deleted rows of these projects' sandboxes stay in the database as long, with their name, "
                     "metadata and addresses cleared once purge_deleted_after_days passed, so GET "
                     "/v1/sandboxes/{id}/events still finds the host. Read by the agent and the conductor: set the "
                     "same value for both (/etc/kolla/config/sandredu.conf). Empty: every sandbox as before."),
    cfg.IntOpt("long_retention_full_days", default=30, min=1,
               help="Days after a sandbox's end its event log is kept in full, for long_retention_projects; then it "
                    "is replaced by its summary. Whole days, so up to a day longer."),
    cfg.IntOpt("long_retention_days", default=730, min=1,
               help="Days after a sandbox's end its event log's summary is deleted, for long_retention_projects "
                    "(counted from the end, not from the summary). Whole days, so up to a day longer. At or under "
                    "long_retention_full_days the log is deleted in full at this age, with no summary. Read by the "
                    "agent and the conductor: set the same value for both."),
    cfg.IntOpt("no_end_log_full_days", default=30, min=1, max=36500,
               help="Days a sandbox with no end keeps the records of its live event log in full (decision D21's "
                    "default, P39): its log is closed into a part at each UTC day, and a part whose day ended more "
                    "than this many days ago is replaced by its summary, one record of hourly counts, sizes and "
                    "durations without content. Sandboxes with an end keep their live log whole, as before. The "
                    "conductor names the sandboxes with no end to their hosts once an hour; owner processes read the "
                    "value when told. Read by the agent."),
    cfg.IntOpt("no_end_log_days", default=730, min=0, max=36500,
               help="Days after which those summaries are merged into one trimmed record (its seq range, how many "
                    "records and parts it stands for, and the hash the next record names; no content), as "
                    "long_retention_days ends an MPP log's summary. 0: the summaries are kept for the sandbox's life. "
                    "Read by the agent."),
    cfg.IntOpt("idle_pause_s", default=0,
               help="Pause a claimed sandbox after this many seconds without API calls, egress, guest process "
                    "events or VM CPU use; the next call or an inbound packet resumes it. 0 = off. A sandbox can "
                    "set metadata.idle_pause_s. Background jobs inside a paused VM are frozen."),
    cfg.IntOpt("idle_suspend_s", default=0, min=0,
               help="Suspend to disk a claimed sandbox that has been paused this many seconds (by its owner, a rule or "
                    "idle pause), as the action suspend does: its memory and disks to this host's disk, its VM "
                    "ended, its vCPUs and memory unbooked. It wakes on a resume or its next command (an exec, a "
                    "file), and, when idle pause had put it to sleep, on inbound traffic (wake_suspended_on_traffic). "
                    "Only engines that can suspend "
                    "(Firecracker); a sandbox with a volume, a background command or a command running stays paused "
                    "and is tried again later, as does one whose memory would leave the state filesystem with less "
                    "than max(10 % of it, 2 GiB) free. The agent checks every report_interval. 0 = off. Turn it on "
                    "only once "
                    "every conductor and API is from this release or later (one from before suspend destroys a "
                    "suspended sandbox as an orphan)."),
    cfg.BoolOpt("wake_suspended_on_traffic", default=True,
                help="A sandbox that idle pause put to sleep wakes on inbound traffic also once the idle suspend "
                     "suspended it, as an idle-paused one does: its owner process holds its TAP while it is "
                     "suspended, answers ARP for the guest, holds the first IPv4 packets (64 frames, 256 KiB) and "
                     "asks for a wake, which this agent hands to the conductor (it looks every 0.25 s); the guest "
                     "gets the held packets once it runs. A wake that has not come 20 s later lets the traffic go "
                     "(refused, as without this) for 60 s. A pause or suspend its owner or a rule asked for is not "
                     "woken by traffic. Read by owner processes as they start (warm VMs too): off, new ones do not "
                     "hold their TAP, and the agent still hands on what those started while it was on ask for. "
                     "Needs conductors from this release (one from before drops the request). "
                     "docs/wake-on-traffic.md"),
    cfg.IntOpt("usage_interval_s", default=3600, min=0,
               help="Seconds between sandbox.usage notifications for each claimed sandbox on this host: its VM's CPU "
                    "seconds, its seconds paused and its seconds since its claim, all counted from the claim (a "
                    "warm VM's are never counted). A last one, final=true, is sent as the sandbox is destroyed. 0 = "
                    "no periodic ones (the last one is still sent). For billing by busy time; decision D14. The "
                    "same totals go to the conductor, which keeps them in the database for GET /v1/usage: this is "
                    "how fresh those are (their `at`)."),
    cfg.IntOpt("max_sandboxes", default=200, help="CUSTOM_SANDREDU_SLOT inventory of this host."),
    cfg.IntOpt("max_execs_per_sandbox", default=16, min=0,
               help="Execs one sandbox may have running at once on this host; more get 429. Over RPC each one holds "
                    "a thread of the agent's pool, which every sandbox on the host shares. 0: no limit."),
    cfg.IntOpt("max_streams", default=128, min=0,
               help="Streams (terminals, docs/terminal.md) open at once on this host's data path; more are refused "
                    "(the proxy closes with 4429). Each holds a data path connection and a thread for its life, so "
                    "keep it well below [data_path] max_connections. 0: no terminals on this host."),
    cfg.IntOpt("max_streams_per_sandbox", default=4, min=0,
               help="Streams one sandbox may have open at once; more are refused. 0: no limit."),
    cfg.IntOpt("max_streams_per_project", default=32, min=0,
               help="Streams one project may have open at once on this host; more are refused. 0: no limit."),
    cfg.IntOpt("disk_gb", default=100, help="CUSTOM_SANDREDU_DISK_GB inventory (local disk for sandboxes)."),
    cfg.BoolOpt("network_enabled", default=True, help="Give sandboxes a NIC wired to OVN (docs/network.md)."),
    cfg.StrOpt("ovs_bridge", default="br-int", help="OVN integration bridge."),
    cfg.BoolOpt("egress_proxy", default=True,
                help="Route the guest's TCP through the owner process's egress proxy (event log + rules, P2)."),
    cfg.PortOpt("egress_port", default=15001, help="Port of the egress proxy inside each sandbox namespace."),
    cfg.IntOpt("direct_port", default=0, min=0, max=65535,
               help="TCP port of each sandbox's direct command endpoint on a network of its owner's (docs/direct.md): "
                    "its owner process serves POST /exec there, inside the sandbox's namespace, to whoever holds the "
                    "sandbox's token, which only the create's answer carries, and only to a caller that may run "
                    "commands. A client on that network (another sandbox of the project, a VM there) then runs a "
                    "command without the API. Never on the cloud's sandbox network, whose security group lets nothing "
                    "in. The namespace's rule that keeps the port from the guest is written when the namespace is made "
                    "or moved, so a VM built before this was set gets no endpoint. 0: off."),
    cfg.ListOpt("egress_deny_cidrs", default=[],
                help="IPv4 networks (CIDR, host bits zero) no sandbox's TCP connection may reach: each sandbox's egress "
                     "proxy refuses them before the sandbox's own rules, also when a name the guest sent resolves into "
                     "them, except within the subnet of the sandbox's own port (its attached network). For the "
                     "cloud's internal ranges (control plane, storage, other tenants' floating ranges). Refusals are "
                     "counted in the event log's egress.refused, reason platform. Needs egress_proxy on (the agent "
                     "refuses to start otherwise); with egress_non_tcp = all, UDP and ICMP are not covered. Read when "
                     "a sandbox's owner process starts (warm VMs: when they are built)."),
    cfg.ListOpt("egress_host_allow", default=[],
                help="ADDRESS:PORT pairs (IPv4) a sandbox's TCP connection may reach although the address is one of "
                     "the host's own, which the egress proxy refuses otherwise: an exact address and port. An address "
                     "the list names is taken for the cloud's entry point: on every host, its other ports are "
                     "refused. For a public entry point the cloud serves on a host's own address, for example "
                     "203.0.113.20:443 where every *.example.com name resolves to that host. Loopback, link-local and "
                     "the proxy's own port are never allowed; the platform's deny list and the sandbox's own rules "
                     "still apply after. Read when a sandbox's owner process starts (warm VMs: when they are built); "
                     "a removed entry stays allowed for sandboxes started before, until they end."),
    cfg.StrOpt("egress_non_tcp", default="dns",
               choices=[("dns", "only DNS to the sandbox subnet's resolver leaves the sandbox besides TCP through the "
                                "proxy; other UDP and ICMP are dropped"),
                        ("all", "UDP and ICMP are routed out as well, not logged and not subject to rules")],
               help="What leaves a sandbox besides TCP, which always goes through the egress proxy (with "
                    "[agent] egress_proxy on). The rules and the event log see only what passes the proxy."),
    cfg.StrOpt("ovs_vsctl", default="ovs-vsctl", help="ovs-vsctl command (Kolla: run in the agent container "
                                                      "with /run/openvswitch mounted)."),
]

engine_firecracker_opts = [
    cfg.StrOpt("firecracker_bin", default="/usr/local/bin/firecracker",
               help="Firecracker binary (a release from github.com/firecracker-microvm/firecracker)."),
    cfg.IntOpt("volume_slots", default=0, min=0, max=8,
               help="Cinder volumes one sandbox can have (docs/volumes.md): every snapshot carries this many empty "
                    "placeholder drives that an attached volume takes over (Firecracker has no block hotplug). 0: "
                    "no volumes. A change builds new snapshots on first use; warm VMs from older ones take no "
                    "volumes."),
    cfg.StrOpt("cpu_template", default="",
               help="File with the CPU every host's sandboxes get (Firecracker's CPU template JSON, made of what all "
                    "hosts have by sandredu-manage cpu common; the same file on every host): their snapshots then start "
                    "on any of them (docs/snapshots-any-host.md). A host that lacks something of it logs that and goes "
                    "on with its own CPU. Empty: each host's own CPU. A change builds new template snapshots."),
    cfg.StrOpt("guest_boot_args", default="",
               help="Added to the kernel command line of every template's VM, after the template's own. Empty: nothing. With "
                    "mitigations=off a sandbox's kernel does not guard itself against CPU faults (Meltdown, Spectre and "
                    "others), which makes system calls and new processes much cheaper; what that gives up is in "
                    "docs/admin/operator-guide.md, \"Cheaper system calls in sandboxes\". A change builds the templates' "
                    "snapshots anew; sandboxes, warm VMs and users' snapshots keep what they were started with."),
    cfg.StrOpt("jailer_bin", default="/usr/local/bin/jailer", help="Firecracker's jailer binary (same release)."),
    cfg.BoolOpt("use_jailer", default=False, help="Run each VM under the Firecracker jailer (needs root)."),
    cfg.IntOpt("jailer_uid", default=42500, help="Unprivileged uid VMMs run as (jailer, unprivileged Cloud Hypervisor)."),
    cfg.IntOpt("jailer_gid", default=42500, help="Group of that uid; it also gets traverse rights to the state directory."),
    cfg.StrOpt("chroot_base", default="$state_path/jail", help="Where the jailer builds one chroot per VM."),
    cfg.StrOpt("log_level", default="Warning", help="Firecracker's own log level (Error, Warning, Info, Debug)."),
    cfg.BoolOpt("cgroup_limits", default=True,
                help="With the jailer: per-VM cgroup v2 with cpu.max = vCPUs and memory.max = guest + overhead."),
    cfg.IntOpt("memory_overhead_mb", default=128, help="Memory allowed on top of guest memory per VM process."),
]

engine_cloud_hypervisor_opts = [
    cfg.StrOpt("ch_bin", default="/usr/local/bin/cloud-hypervisor",
               help="Cloud Hypervisor binary (the static release from github.com/cloud-hypervisor)."),
    cfg.StrOpt("memory_restore_mode", default="CopyOnWrite",
               choices=[("Copy", "copy all snapshot memory into the VM before it runs"),
                        ("OnDemand", "fault snapshot pages in on first access (userfaultfd)"),
                        ("CopyOnWrite", "map the snapshot memory file copy-on-write: clones of one template "
                                        "share its page cache")],
               help="How a clone gets its memory from the template snapshot (Cloud Hypervisor's "
                    "memory_restore_mode)."),
    cfg.BoolOpt("landlock", default=False,
                help="Landlock: the VMM can reach only its VM config's paths and its sandbox directory."),
    cfg.BoolOpt("cgroup_limits", default=False,
                help="Per-VM cgroup v2 with cpu.max = vCPUs and memory.max = guest + memory_overhead_mb (needs "
                     "the controllers delegated, as sandredu_vmm does)."),
    cfg.IntOpt("memory_overhead_mb", default=128, help="Memory allowed on top of guest memory per VM process."),
    cfg.BoolOpt("unprivileged", default=False,
                help="Run the VMM as [firecracker] jailer_uid/jailer_gid plus /dev/kvm's group, without "
                     "capabilities (setpriv). The sandbox TAP is then owned by that uid."),
]

engine_qemu_opts = [
    cfg.StrOpt("qemu_bin", default="qemu-system-x86_64",
               help="QEMU's x86_64 system emulator (Ubuntu's qemu-system-x86 package)."),
    cfg.StrOpt("accel", default="tcg",
               choices=[("tcg", "software emulation: needs no KVM, much slower"),
                        ("kvm", "hardware virtualization through /dev/kvm"),
                        ("auto", "KVM when /dev/kvm can be opened, else TCG")],
               help="How QEMU runs the guest. tcg is the reason for this engine: hosts without /dev/kvm, such as VMs "
                    "without nested virtualization."),
    cfg.StrOpt("machine", default="q35",
               help="QEMU machine type: q35 (virtio over PCI) or microvm (virtio over MMIO); both boot the template's "
                    "kernel directly (PVH). microvm crashed the template's 6.18 kernel early in about four boots of "
                    "five under TCG with QEMU 8.2.2; q35 booted every time (measured on 2026-11-12)."),
    cfg.IntOpt("boot_timeout", default=120, min=5,
               help="Seconds a VM may take from its start until its guest agent answers. Every VM of this engine "
                    "boots (there is no memory snapshot); under TCG a boot took 1 to 4 s on a desktop, more with "
                    "several at once."),
    cfg.IntOpt("tcg_tb_size_mb", default=64, min=8,
               help="TCG's translation cache per VM in MiB, kept small so each VM costs little host memory."),
    cfg.BoolOpt("seccomp", default=True,
                help="QEMU's seccomp sandbox (-sandbox on with obsolete, elevateprivileges, spawn and resourcecontrol "
                     "denied)."),
    cfg.BoolOpt("cgroup_limits", default=False,
                help="Per-VM cgroup v2 with cpu.max = vCPUs and memory.max = guest + memory_overhead_mb + "
                     "tcg_tb_size_mb (needs the controllers delegated, as sandredu_vmm does)."),
    cfg.IntOpt("memory_overhead_mb", default=256, help="Memory allowed on top of guest memory per QEMU process."),
    cfg.BoolOpt("unprivileged", default=False,
                help="Run QEMU as [firecracker] jailer_uid/jailer_gid plus the groups of /dev/vhost-vsock and "
                     "/dev/kvm, without capabilities (setpriv). The sandbox TAP is then owned by that uid."),
]

placement_opts = [
    cfg.StrOpt("capacity_mode", default="shared",
               choices=[("shared", "sandboxes take VCPU (while book_vcpus is on) and MEMORY_MB from Nova's compute "
                                   "node provider, so sandboxes and Nova VMs share the host without double booking"),
                        ("partition", "a fixed slice reserved from Nova (nova.conf reserved_host_*), reported as "
                                      "CUSTOM_SANDREDU_VCPU and CUSTOM_SANDREDU_MEMORY_MB on sandredu's child "
                                      "provider"),
                        ("dedicated", "no nova-compute on the host: the same custom classes on a root provider "
                                      "sandredu:<host>")],
               help="Where a host's sandbox capacity comes from in Placement (docs/placement.md). Each agent "
                    "reports its own, and hosts may use different modes; the conductor's value counts for agents "
                    "that report none (from before 2026-11-08)."),
    cfg.BoolOpt("book_vcpus", default=True,
                help="shared mode: each sandbox books its vCPUs as VCPU on Nova's compute node provider, beside its "
                     "MEMORY_MB. False: sandboxes book memory, disk and a slot, and no VCPU, so they leave the "
                     "compute node's vCPUs to Nova's VMs; their CPU is held by each VM's cgroup and, with [agent] "
                     "sandboxes_cpu_share, by a cap on all of a host's sandboxes together. Read by the conductors "
                     "(creates, warm VMs, resizes, suspends and resumes), whose reconcile rewrites allocations made "
                     "before a change in the new shape. Set it alike on every conductor, and only once all of them "
                     "run a release that has it (docs/placement.md). partition and dedicated modes always book "
                     "CUSTOM_SANDREDU_VCPU."),
    cfg.StrOpt("allocation_project", default="owner",
               choices=[("owner", "the sandbox's project (its Nova unified-limits quota counts sandboxes)"),
                        ("service", "the sandredu service user's project")],
               help="Project that owns sandbox allocations in Placement (docs/placement.md I4)."),
    cfg.IntOpt("heal_interval", default=60, min=10,
               help="Seconds between re-asserting this host's provider, inventory and traits in Placement: a "
                    "deleted provider comes back and configuration changes apply without an agent restart."),
    cfg.IntOpt("partition_vcpus", default=0, min=0,
               help="partition and dedicated modes: vCPUs this host gives sandboxes (CUSTOM_SANDREDU_VCPU, "
                    "allocation ratio 4). dedicated with 0: every CPU of the host."),
    cfg.IntOpt("partition_memory_mb", default=0, min=0,
               help="partition and dedicated modes: MiB this host gives sandboxes (CUSTOM_SANDREDU_MEMORY_MB). "
                    "dedicated with 0: the host's memory minus reserved_host_memory_mb."),
    cfg.IntOpt("reserved_host_memory_mb", default=4096, min=0,
               help="dedicated mode with partition_memory_mb = 0: memory kept for the host itself."),
    cfg.StrOpt("compute_node_name", default="", help="Nova compute node RP name; empty = [DEFAULT] host."),
]

neutron_opts = [
    cfg.StrOpt("sandbox_network_id", default="", help="Default network for sandboxes (operator-created)."),
    cfg.StrOpt("floating_network_id", default="",
               help="The external network floating IPs come from when POST /v1/sandboxes/{id}/floating_ip names none "
                    "(decision D14). Empty: the caller must name one."),
    cfg.StrOpt("device_owner", default="sandredu:sandbox",
               help="device_owner of the Neutron ports of sandboxes (the agent's garbage collection matches on it)."),
    cfg.ListOpt("security_groups", default=[],
                help="Security groups (names or IDs, in sandredu's service project) for the ports sandredu creates "
                     "on the sandbox network: warm VMs, the port pool and cold creates. Required with "
                     "sandbox_network_id: the agent refuses to start without it, since Neutron's default group of "
                     "the service project lets every member reach every other member, so sandboxes of different "
                     "projects could reach each other. A group with egress rules and no ingress rules isolates them. "
                     "Ports on a tenant's own network get that tenant's groups (security_groups at create, else the "
                     "project's default group)."),
]

# [glance] holds only the keystoneauth options (below); template files live in $state_path/images
glance_opts: list[cfg.Opt] = []

seam_opts = [
    cfg.StrOpt("driver", default="default", help="Decision seam plugin (stevedore namespace sandredu.seam). "
                                                 "Every size, placement and warm-set decision goes through it."),
    cfg.IntOpt("default_vcpus", default=1, help="default seam: vCPUs when neither the request nor the template says."),
    cfg.IntOpt("default_memory_mb", default=512, help="default seam: memory (MiB) likewise."),
    cfg.IntOpt("min_memory_mb", default=0, min=0, max=262144,
               help="The cloud's smallest sandbox, in MiB, whatever the seam driver: a create that asks less, or "
                    "names no size and has a template that is smaller, gets this much; the seam sees each template "
                    "at least this size, so warm VMs are built at it and such creates are warm hits; warm targets a "
                    "driver names below it are raised to it; a resize cannot shrink a sandbox below it (one already "
                    "below may grow). A create from a snapshot (a fork too) keeps the snapshot's size. 0 = none. "
                    "Set it alike on the APIs and the conductors."),
    cfg.IntOpt("default_disk_gb", default=4, help="default seam: scratch disk (GiB) likewise."),
    cfg.BoolOpt("place_by_cpu", default=True,
                help="A new sandbox goes to a host where it gets all the CPU it asks for: of those to one that has its "
                     "template ready while every thread at work there has a core of its own, else to the least busy one "
                     "(docs/placement.md, \"Where a sandbox gets its CPU\"); one from a snapshot chooses so between the "
                     "snapshot's host and those with a copy. It needs what the agents report of their CPUs; while a host "
                     "that is up and enabled does not say it, the order is as with false: a warm VM, then free memory, "
                     "and a snapshot's own host first. Set it alike on the APIs and the conductors."),
    cfg.IntOpt("warm_per_template", default=2, help="default seam: warm VMs per (template, host)."),
    cfg.IntOpt("warm_max_per_template", default=0, min=0,
               help="default seam: grow a template's warm sets with demand, up to this many VMs per host "
                    "(proposal P21); 0 keeps them at warm_per_template or the template's own count. The load is the "
                    "template's creates per second over the last warm_window_s (warm claims and cold creates of its "
                    "own size on the default network, counted in the database) times warm_refill_s; the sets are the "
                    "fewest warm VMs in all, over the hosts that are up and hold the template, whose Erlang loss at "
                    "that load is within warm_cold_share, shared out over those hosts and never fewer than the fixed "
                    "count on each (where it does not come out even, one more where a sandbox should go by its CPU, see "
                    "place_by_cpu). A set grows to at most two VMs more than are ready; one above its target stays "
                    "while demand lasts, and the extra VMs go when demand stops."),
    cfg.FloatOpt("warm_cold_share", default=0.05, min=0.001, max=0.5,
                 help="default seam with warm_max_per_template: the share of creates allowed to find no warm VM "
                      "and take the cold path."),
    cfg.IntOpt("warm_window_s", default=300, min=10,
               help="Seconds of creates warm planning counts per template for the seam (the view's "
                    "recent_claims and recent_misses, from the database, with warm_max_per_template set or a seam "
                    "driver other than default), and over which the default seam measures demand."),
    cfg.FloatOpt("warm_refill_s", default=2.0, min=0.1,
                 help="default seam with warm_max_per_template: about how long a claimed warm VM takes to be "
                      "rebuilt (1 to 3 s under churn in the test cloud)."),
    cfg.BoolOpt("warm_on_networks", default=False,
                help="Warm VMs already plugged into a project's own network (docs/warm-networks.md, section 11): "
                     "while a project has a live sandbox on a network that is not the sandbox network and created "
                     "there within warm_window_s, the warm planning keeps warm VMs of the template, size and security "
                     "groups it created there most often in that time (the most recent among equals) on that network, "
                     "with their ports in that project, and a "
                     "create there with that template, size and groups claims one with no move and no port create. "
                     "Read by the conductors (planning, release), the APIs (the claim) and the default seam. Upgrade "
                     "every agent, API and conductor before turning it on: an agent hands such a VM only to a claim "
                     "of its project that asks for it, and older APIs know nothing of them."),
    cfg.IntOpt("warm_per_network", default=2, min=0,
               help="With warm_on_networks: warm VMs per (project, network, template, size, groups), in all, over up "
                    "to that many hosts."),
    cfg.IntOpt("warm_network_max_per_host", default=4, min=0,
               help="With warm_on_networks: at most this many warm VMs on projects' networks on one host, whatever "
                    "the project or network."),
    cfg.IntOpt("warm_network_max_per_project", default=4, min=0,
               help="With warm_on_networks: at most this many warm VMs on one project's networks in all, whatever "
                    "the number of its networks (they are never billed and never count against its quota)."),
]

data_path_opts = [
    cfg.StrOpt("secret", secret=True, default="",
               help="Shared secret for HMAC-signed requests between sandredu-api and sandredu-agent (P14). Empty "
                    "turns the direct data path off (the API then uses RPC)."),
    cfg.StrOpt("host_key", secret=True, default="",
               help="Agent: this host's own key, derived from the secret for this host's name "
                    "(sandredu-manage data-path host-key <host>; Kolla writes it). Requests are verified and reports "
                    "signed with it, so the host never holds the shared secret (issue #11). Empty with [data_path] "
                    "secret set: the agent derives its key itself, and also accepts requests signed with the secret "
                    "(APIs older than per-host keys); sandredu-status warns about that."),
    cfg.ListOpt("previous_host_keys", secret=True, default=[],
                help="Agent: keys also accepted while the secret is rotated (this host's key derived from the "
                     "previous secret)."),
    cfg.ListOpt("previous_secrets", secret=True, default=[],
                help="Agents also accept requests signed with these secrets, so the secret can be rotated without "
                     "failed calls: set the new secret and the old one here on every agent, then the new secret on "
                     "the API hosts, then remove the old one."),
    cfg.IntOpt("max_skew_s", default=60, min=1, help="Largest accepted clock difference between API and agent."),
    cfg.IntOpt("max_connections", default=512, min=8,
               help="Agent: most connections its data path listener keeps open at once (one thread each); more are "
                    "closed at once. The API keeps up to one connection per worker thread per agent."),
    cfg.FloatOpt("connect_timeout", default=2.0, help="Seconds to connect to an agent before falling back to RPC."),
    cfg.StrOpt("cert_file", default="", help="Agent: TLS certificate of the data path listener (Kolla backend TLS)."),
    cfg.StrOpt("key_file", default="", help="Agent: TLS key of the data path listener."),
    cfg.StrOpt("ca_file", default="", help="API: CA bundle to verify agents' data path certificates (https URLs)."),
]

# Copies of user snapshots on other hosts (docs/snapshots-any-host.md); read by the conductor and the agents
snapshots_opts = [
    cfg.IntOpt("copies", default=0, min=0,
               help="How many other hosts get a copy of each user snapshot, made in the background, so that sandboxes "
                    "start from it there too. Only a host that gives sandboxes the same CPU gets one ([firecracker] "
                    "cpu_template), and only over the data path ([agent] data_path_port, [data_path] secret). 0: none, a "
                    "snapshot starts on its host only. Set the same value on every host."),
    cfg.IntOpt("copy_mb_s", default=40, min=1, help="Megabytes a second a host fetches copies at, one copy at a time."),
    cfg.IntOpt("copy_keep_free_percent", default=35, min=0, max=99,
               help="A host gets no copy that would leave less of its state filesystem free than this, and gives up "
                    "its oldest copies when it has 5 percent less than this."),
]

# Terminals (docs/terminal.md): the websocket proxy, and the sessions the API hands out
wsproxy_opts = [
    cfg.HostAddressOpt("bind_host", default="0.0.0.0", help="Address sandredu-wsproxy listens on."),
    cfg.PortOpt("bind_port", default=9072, help="Port sandredu-wsproxy listens on (the agent data path is on 9071)."),
    cfg.StrOpt("base_url", default="",
               help="API: the proxy's URL as clients reach it, for example wss://sandbox.example.com:9072 (Kolla's "
                    "external endpoint). A terminal request answers this URL with its path; empty: the cloud offers no "
                    "terminals (501)."),
    cfg.IntOpt("token_ttl_s", default=60, min=10, max=600,
               help="Seconds a terminal's token may wait before its websocket is opened, at most [data_path] "
                    "max_skew_s less 15 (the agent checks the signed request inside it against that). A token opens "
                    "one session."),
    cfg.StrOpt("token_key", secret=True, default="",
               help="sandredu-wsproxy: the token key, HMAC-SHA256([data_path] secret, \"sandredu-wsproxy-token\") in "
                    "hex (sandredu-manage data-path token-key; Kolla writes it). The proxy needs nothing else of the "
                    "cloud's secrets: the API signs each stream request and seals it in the token. Empty: derived from "
                    "[data_path] secret when the proxy has it (development)."),
    cfg.ListOpt("previous_token_keys", secret=True, default=[],
                help="sandredu-wsproxy: token keys also accepted while [data_path] secret is rotated."),
    cfg.BoolOpt("allow_plain_agents", default=False,
                help="Let terminals go to agents whose data path is plain HTTP. After the upgrade a terminal's bytes "
                     "carry no signature, so anyone on the path between the proxy and the agent could read and type "
                     "into it: leave off unless that network is trusted (Kolla: sandredu_enable_tls_backend)."),
    cfg.StrOpt("cert_file", default="", help="sandredu-wsproxy: TLS certificate of its listener (empty: plain)."),
    cfg.StrOpt("key_file", default="", help="sandredu-wsproxy: TLS key of its listener."),
    cfg.IntOpt("max_sessions", default=1000, min=1, help="Sessions one proxy process carries at once."),
    cfg.IntOpt("max_sessions_per_project", default=50, min=1,
               help="Sessions of one project one proxy process carries at once."),
    cfg.IntOpt("ping_interval_s", default=30, min=5,
               help="Seconds between websocket pings to a client; one that answers none of two is closed."),
]

terminal_opts = [
    cfg.IntOpt("idle_timeout_s", default=900, min=60,
               help="Seconds without a byte either way after which a terminal closes, when its request names none."),
    cfg.IntOpt("max_idle_timeout_s", default=14400, min=60, max=86400,
               help="Longest idle timeout a terminal request may ask for."),
]

# Templates built from container images (docs/oci-templates.md): run by the conductors
template_builds_opts = [
    cfg.BoolOpt("enabled", default=False,
                help="Whether projects may build templates from container images (POST /v1/templates/builds); off: "
                     "501. Needs guest_agent_path and kernel_image_id, and e2fsprogs and fakeroot on the conductors."),
    cfg.StrOpt("work_dir", default="$state_path/template-builds",
               help="Conductor: where builds unpack (a build's directory goes when it ends); give it room for the "
                    "largest image twice over."),
    cfg.StrOpt("guest_agent_path", default="/var/lib/sandredu/sandredu-guest",
               help="Conductor: the guest agent binary (static, x86_64 musl; guest/ in sandredu's tree) every built "
                    "template gets as /sbin/sandredu-guest."),
    cfg.StrOpt("kernel_image_id", default="",
               help="The Glance image of the guest kernel built templates use (a public image, as the cloud's own "
                    "templates have)."),
    cfg.StrOpt("engine", default="firecracker", help="The engine of built templates."),
    cfg.IntOpt("max_concurrent", default=1, min=1, help="Conductor: builds it runs at once."),
    cfg.IntOpt("max_layers", default=64, min=1, help="Most layers an image may have."),
    cfg.IntOpt("max_download_mb", default=4096, min=1, help="Most MiB of layers a build downloads."),
    cfg.IntOpt("max_unpacked_mb", default=8192, min=1, help="Most MiB of files an image's final tree may hold."),
    cfg.IntOpt("max_read_mb", default=16384, min=1,
               help="Most MiB a build reads out of an image's layers (against decompression bombs)."),
    cfg.IntOpt("max_files", default=500000, min=100, help="Most files and directories an image may hold."),
    cfg.IntOpt("max_rootfs_gb", default=20, min=1, help="Largest root filesystem a build makes."),
    cfg.IntOpt("max_build_s", default=3600, min=60,
               help="Longest a build may take, and the CPU seconds its child process may use; it is killed after."),
    cfg.IntOpt("max_memory_mb", default=3072, min=512,
               help="Address space of a build's child process (it pulls and converts the image): an image that "
                    "needs more fails, the conductor goes on."),
    cfg.IntOpt("max_templates_per_project", default=10, min=1,
               help="Templates built from images a project may have at once (their root filesystems are in Glance "
                    "as the project's images, uploaded by sandredu's service user, outside Glance's quotas)."),
    cfg.IntOpt("max_gb_per_project", default=50, min=1,
               help="Gigabytes of root filesystems built from images a project may have at once."),
    cfg.ListOpt("allowed_registries", default=[],
                help="Registries builds may pull from (host[:port], docker.io for Docker Hub); empty: any registry on "
                     "a public address."),
    cfg.ListOpt("deny_cidrs", default=[],
                help="Networks a build never connects to, besides every address that is not public (the cloud's own "
                     "public ranges, for example)."),
    cfg.ListOpt("auth_hosts", default=[],
                help="Login hosts a registry may send builds to besides its own host, as registry=login-host pairs, "
                     "host names without ports "
                     "(a few public registries are known already: Docker Hub's auth.docker.io, GitLab's gitlab.com, "
                     "NVIDIA's authn.nvidia.com, Elastic's docker-auth.elastic.co). A registry naming another login "
                     "host fails its build: the login URL comes from the registry, so any host would let a tenant "
                     "make the control plane fetch it."),
    cfg.IntOpt("keep_per_project", default=20, min=1,
               help="Finished builds kept per project (their log and error); older ones are forgotten."),
]

# One section per engine, as Nova has [libvirt]. Until 2026-11-07 these were [engine_firecracker] and
# [engine_cloud_hypervisor]; those names still work (deprecated).
for _old, _opts in (("engine_firecracker", engine_firecracker_opts),
                    ("engine_cloud_hypervisor", engine_cloud_hypervisor_opts)):
    for _o in _opts:
        _o.deprecated_opts.append(cfg.DeprecatedOpt(_o.name, group=_old))

# Cinder volumes for sandboxes (docs/volumes.md): the agent's service credentials towards Cinder (keystoneauth,
# below) and the host's address for os-brick's connector
cinder_opts = [
    cfg.StrOpt("my_ip", default="127.0.0.1",
               help="This host's address in the connector os-brick gives Cinder for an attachment (Nova's my_ip; the "
                    "Kolla role sets the host's API interface address)."),
]

GROUPS = {
    None: default_opts,
    "api": api_opts,
    "conductor": conductor_opts,
    "agent": agent_opts,
    "firecracker": engine_firecracker_opts,
    "cloud_hypervisor": engine_cloud_hypervisor_opts,
    "qemu": engine_qemu_opts,
    "placement": placement_opts,
    "neutron": neutron_opts,
    "glance": glance_opts,
    "cinder": cinder_opts,
    "seam": seam_opts,
    "data_path": data_path_opts,
    "snapshots": snapshots_opts,
    "wsproxy": wsproxy_opts,
    "terminal": terminal_opts,
    "template_builds": template_builds_opts,
}

_KS_GROUPS = ("placement", "neutron", "glance", "cinder")
_KS_TIMEOUTS = {"placement": 30, "neutron": 30, "glance": 60, "cinder": 60}


def register_opts(conf: cfg.ConfigOpts = CONF) -> None:
    for group, opts in GROUPS.items():
        conf.register_opts(opts, group=group)
    for group in _KS_GROUPS:
        ks_loading.register_session_conf_options(conf, group)
        ks_loading.register_auth_conf_options(conf, group)
        ks_loading.register_adapter_conf_options(conf, group, include_deprecated=False)
        # keystoneauth sets no timeout by default (Nova adds none either, nova@stable/2026.2:nova/conf/utils.py:
        # 45-48); behind Kolla's HAProxy its `timeout server` (1 min) ends a hung call, without it nothing does. A
        # hung Neutron call stalled a queue of port work, and a hung Placement call the agent's report loop (review
        # of 2026-11-07). The timeout is per socket operation, so a long image download that keeps receiving goes on.
        conf.set_default("timeout", _KS_TIMEOUTS[group], group=group)


def list_opts():
    """Every option sandredu reads, for oslo-config-generator (namespace `sandredu`)."""
    import copy

    from sandredu.common import quota
    from sandredu.seam import remote

    out = {g: list(o) for g, o in GROUPS.items()}
    out["quota"] = list(quota.quota_opts)
    out["seam_remote"] = list(remote.opts)
    # service credentials towards Placement, Neutron, Glance and Cinder (keystoneauth), as Nova lists them
    ks = (ks_loading.get_session_conf_options() + ks_loading.get_auth_common_conf_options()
          + ks_loading.get_auth_plugin_conf_options("password")
          + ks_loading.get_adapter_conf_options(include_deprecated=False))
    for group in _KS_GROUPS:
        opts = copy.deepcopy(ks)
        for o in opts:
            if o.dest == "timeout":
                o.default = _KS_TIMEOUTS[group]          # as register_opts sets it
        out[group] = out.get(group, []) + opts
    return [(g, o) for g, o in out.items()]


register_opts()

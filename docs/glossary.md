# Glossary

The words sandredu's documents use, one line each, with where each is explained.

| Term | Meaning | More |
|---|---|---|
| sandbox | A microVM that runs commands for one project, with a lifetime (`timeout_s`, one hour by default) | [user guide](user/guide.md) section 3 |
| template | What a sandbox is made from: a root filesystem and a kernel in Glance, a default size, warm-up commands, an engine | [operator guide](admin/operator-guide.md) section 4 |
| engine | The VMM a template runs on: Firecracker or Cloud Hypervisor, behind one plugin interface | [engines.md](engines.md) |
| snapshot | A template booted once, warmed up and saved (memory and disks) on a host; every VM of that template, size and host fingerprint is restored from it | [architecture](architecture.md) section 4 |
| fingerprint | The CPU model and flags plus the engine version: snapshots restore only where they match | [architecture](architecture.md) section 4 |
| warm VM | A VM restored from a snapshot ahead of time, with its Neutron port, waiting for a create (running for public templates, paused otherwise); it belongs to sandredu's service project | [architecture](architecture.md) section 1 |
| warm set, warm planning | The warm VMs kept per template, size and host (`[seam] warm_per_template`, a template's `--warm`), and the conductor's pass that keeps them filled | [operator guide](admin/operator-guide.md) section 2 |
| claim | Taking a warm VM for a create: a compare-and-set in the database, then the host hands the VM to its owner | [architecture](architecture.md) section 1 |
| warm path, cold path | A create that claims a warm VM (tens of milliseconds), and one that finds none and builds a VM while the client waits (about half a second) | [user guide](user/guide.md) section 3 |
| owner process | One process per sandbox on its host (`sandredu-shim`) that every call, network connection and guest event crosses; it writes the sandbox's event log and applies its rules | [architecture](architecture.md) sections 1 and 8 |
| sandredu-vmm | The long-lived parent of a host's owner processes, so restarting the agent leaves sandboxes running (as QEMU outlives nova-compute) | [operator guide](admin/operator-guide.md) section 1 |
| owner process in standby | One the vmm started ahead of need with sandredu imported (`[agent] vmm_standby`, 2 per host), handed the next sandbox, so its start skips the interpreter's | [architecture](architecture.md) section 1 |
| guest agent | `sandredu-guest`, PID 1 in every VM, written in Rust; runs commands and moves files over vsock | [architecture](architecture.md) section 9 |
| data path | The API's signed HTTP connection to each agent for claims, commands, files, actions and events (RPC remains the fallback) | [operator guide](admin/operator-guide.md) section 2 |
| event log | Each sandbox's ordered, hash-chained record of its API calls, network connections, rule decisions, VM events and guest process events | [API reference](reference/api.md) section 7 |
| rules | Per-sandbox checks the owner process applies inline to commands, egress and guest events (allow, deny, log, pause, kill) | [API reference](reference/api.md) section 5 |
| egress proxy | The owner process's proxy that every TCP connection from the guest goes through, logged and checked against the rules | [network.md](network.md) |
| idle pause | Pausing a sandbox after a time without calls (`metadata.idle_pause_s`); the next call resumes it | [user guide](user/guide.md) section 6 |
| port pool | Neutron ports a host keeps ready for cold creates; deleted sandboxes' ports go back into it | [network.md](network.md) |
| decision seam | The one plugin interface every size, placement and warm-set decision goes through, so a provider can use its own model | [decision-seam.md](decision-seam.md) |
| child provider | `<host>:sandredu`, sandredu's Placement resource provider under Nova's compute node, holding its own resource classes and traits | [placement.md](placement.md) |
| capacity mode | How a host's capacity is shared with Nova in Placement: `shared` (default), `partition` or `dedicated` | [placement.md](placement.md) |
| host down | No conductor accepted a report from the host's agent within `[conductor] host_down_after_s` (60 s): no new work goes there, and calls to its sandboxes answer 503 once a status call fails too | [operator guide](admin/operator-guide.md) section 3 |
| drain | Disabling a host so it gets no new sandboxes and its warm VMs go, then waiting for its sandboxes to end | [operator guide](admin/operator-guide.md) section 3 |
| reconcile | The conductor's periodic pass that ends expired sandboxes, finishes interrupted deletes and claims, and heals Placement allocations | [architecture](architecture.md) section 11 |
| lease | A row in the database that lets one conductor at a time run a periodic task (warm planning, reconcile, purge) | [operator guide](admin/operator-guide.md) section 1 |
| purge | Removing rows of sandboxes deleted long ago (`[conductor] purge_deleted_after_days`, `sandredu-manage db purge`) | [operator guide](admin/operator-guide.md) section 11 |
| prefault | Running a template's last warm-up command in a fresh VM before it is handed out, so the first command finds its pages backed | [operator guide](admin/operator-guide.md) section 2 |
| soak | Hours of create, command, file and delete cycles against the test cloud, with resources sampled, to find what only shows over time | [report](report.md) section 2 |

# Warm VMs for sandboxes on a network of the owner's

A design note (2026-11-20; item (2), a warm pool on customer networks). Labels
as in `CONTRIBUTING.md`: **code** (read at commit 71ba87a, the code production's cde3abd plus the CI removal), **measured**
(with where the numbers are), **inferred** (with what would settle it).

**Stage 1 is built** (2026-11-22), on branch
`engine/warm-customer-networks`, rebased onto the engine's main (a7c070c, what production runs), with section 5a's
two calls and what the security review of the first build found (end of section 5); local, not pushed, off by
default, nothing on production. Section 5 says what was built and where (code references in this note's sections 5,
5a and 7 are to that branch), section 7 where each isolation property is held and which test covers it, section 8
what was tested and measured.

**Stage 2 is built too** (2026-11-22), on
branch `engine/warm-ready-ports` from the engine's main 5286dc5 (stage 1), local, not pushed, off by default (`[agent]
ready_ports`), nothing on production: ready ports per project and network, only while a sandbox of that project is on
that network on that host (section 9, with its own code references, tests and costs, and what the security review of
the first build changed).

## The answer

A create that names a network of the owner's (`network_id`, with or without `security_groups` or `port_id`) takes a
**warm VM from the shared warm pool** and moves its namespace onto a port of the owner's network **at the claim**
(option (a) below). The guest needs nothing for that: its address, route and resolver are the same in every sandbox
and live behind the namespace's NAT. What stays on the create's path is Neutron's port create, made exactly as a cold
create makes it today; what leaves it is the conductor, Placement, the VM's restore and the owner process's start.
Built (stage 1, 2026-11-22) behind `[api] warm_network_attach` (off by default) and an agent capability,
`network_attach`, so nothing changes until an operator turns it on. In the test VM, with 5 s of quiet between
creates, it took 148 to 228 ms off a create's median and 223 to 340 ms off create to first command's; back to back
the moved creates were slower than cold ones (1136.6 ms median against 807.0 and 845.8), because their port create
waited behind the previous sandbox's port delete and was served while Neutron handled the warm refill's port status,
in the test VM's single Neutron API process (**measured**, section 8).

The note was written on 20 Nov at 71ba87a and re-read on 21 Nov against `engine/batch-e`, which carries the 5 s bound
on a warm claim (24633c6, 4843946): section 5a says what that bound means for this design, and the build follows it.

Built since as section 11 (2 Dec 2026, off by default, `[seam] warm_on_networks`): warm VMs already on a project's
network, bounded and kept only while the project has a live sandbox there, for redu's shared closed group. What the note
said on 20 Nov: warm VMs per network (option (b)) book a template's vCPUs and memory per network and host while idle,
and redu gives every sandbox a security group made just before its create, so even a VM waiting on the right network
needs a Neutron update at the claim.

Built since as stage 2, off by default (`[agent] ready_ports`, section 9): ready ports per network (option (c)),
which take the port create off the path too. So that no network is kept from being deleted by them, a host keeps
one only while a sandbox of that project is on that network there (whose own port keeps it already); and so that no
port needs a Neutron update at the claim, a create takes one only when it asks for exactly the groups the port
carries. For redu's private-network sandboxes today, whose group is new for every create, that is never: the gain
needs creates that repeat their groups (none named, or redu's group per rule set, section 10). A hit saves about half
a second on production (**inferred**: a bound port create there less one port read, section 9).

## 1. How the warm pool works today (code)

- **Planned**: the conductor's lease holder asks the decision seam for warm targets per (host, template, vCPUs,
  memory) and fills or trims to them (`ConductorManager.plan_warm`, `sandredu/conductor/manager.py:792`). Every warm
  VM row is made with `network_id` = `[neutron] sandbox_network_id`, the cloud's sandbox network (`:849`). Demand
  for a bigger set counts only creates a warm VM could have served: the template's size on that network
  (`recent_creates`, `:85`).
- **Filled**: the agent's `fill_warm` runs `_start_vm` (`sandredu/agent/manager.py:281`): the template snapshot,
  then `NetworkManager.prepare` (`sandredu/agent/network.py:832`): a port from the host's pool on the sandbox
  network (sandredu's service project, `[neutron] security_groups`, which lets nothing in), the namespace
  `sbx-<id11>` with `tap0`, the OVS internal port moved into it, the port's MAC, IP and default route, the nft NAT,
  proxy redirect, egress filter and MSS clamp, the wait for `ovn-installed`, the gateway check (`_plug`, `:906`).
  Then the owner process restores the VM, writes the network's MTU into the guest and pauses it (or keeps it
  running for public templates) (`Shim.start`, `sandredu/shim/core.py:771`).
- **Claimed**: `API.sandbox_create` (`sandredu/api/app.py:798`) tries the warm path only when `network_id` is absent
  or the sandbox network, with no volumes and no snapshot (`:877`): a compare-and-set on a warm row of the template's
  shape (`db.sandbox_claim_warm`, `sandredu/db/api.py:645`), then the agent's `claim` (`manager.py:804`), which asks
  the owner process to resume the VM and hand it over (`Shim.claim`, `core.py:831`).
- **A network of the owner's**: always the cold path. The conductor books Placement and makes a `building` row, the
  agent's `build_sandbox` runs `_start_vm` with the owner's project: `prepare` makes a port in the owner's project
  with the groups the create named, or the project's default group (`Neutron.create_port`, `network.py:230`), or
  binds the owner's own port (`bind_user_port`, `:274`); then the restore and the claim.
- **What the guest knows of its network**: nothing that differs between sandboxes. Its address is 169.254.0.2/30 with
  169.254.0.1 as gateway (`GUEST_NET`, `sandredu/engines/firecracker.py:52`), its resolver is 169.254.0.1
  (`scripts/build-template.sh:55`), and the namespace DNATs and SNATs between that and the port's address, and DNATs
  DNS to the subnet's resolver (`_plug`). Only the MTU is written into the guest (`core.py:785-794`).

So a warm VM is network-agnostic: one template snapshot serves every network (docs/network.md, P8). What ties a
sandbox to a network is its namespace's port, addresses, route and NAT rules, all on the host.

## 2. What a create on a network of the owner's costs today

| Part | Time | Source |
|---|---|---|
| Neutron's port create (only on demand: no pool on these networks) | 342 ms median, 350 to 390 ms (quiet test VM, 2025.1); 1.27 s median under the 2025.1 soak; about 3 s (2900.6 ms median) under 2026.2 churn with port renames | **measured**: RUNLOG 2026-11-07 01:15, 04:24, 12:10; docs/network.md step 5 |
| The rest of a cold create (conductor, Placement, plug, OVN, restore, owner start, claim) | 498.5 ms median (p90 655.8), cold creates whose port came from the pool, 2026.2 | **measured**: RUNLOG 2026-11-08 14:15, `docs/measurements/vm_2026.2_renames_off_soak_*` |
| of which the agent's owner start | 267.0 ms median = plug 60.0, `ovn-installed` 7.8, port 0.6, the vmm's spawn 3.4, the owner's socket 5.2, its start 180.7 (restore 55.6, guest connect 88.1, MTU 17.0) | **measured**: RUNLOG 2026-11-08 14:41, 20619 cold creates |
| A warm create plus the first command, sandbox network | 39.0 ms median (2025.1), 47.5 to 54.3 ms (2026.2) | **measured**: README table |
| On production | seconds (the coordinating session's figure); one warm create took 2.7 s right after the 18 Nov deploy | not measured here; RUNLOG 2026-11-18 15:00 |

So today a create on the owner's network is about one Neutron port create plus half a second, against tens of
milliseconds on the sandbox network.

## 3. The options

### (a) Move a warm VM onto the owner's network at the claim

At the claim the agent makes the owner's port as the cold path does (or binds the owner's port), plugs its OVS
interface into the warm VM's namespace, waits for OVN to install it while the old port still holds the namespace,
then switches in one `ip -batch` and one nft transaction, and lets the old port go back to the sandbox network's pool.

- **What the guest must do**: nothing for its address, routes or DNS (section 1). Its MTU is written again only when
  the two networks' MTUs differ (13 to 17 ms measured for that write at warm fill: RUNLOG 2026-11-07 02:59). Its
  neighbour entry for 169.254.0.1 stays right: `tap0` is not touched and has the same MAC in every namespace
  (`TAP_MAC`, `network.py`).
- **How long**: the port create stays (table above). Added to a warm claim: one `ovs-vsctl` and one move for the new
  interface, OVN's install (7.8 ms median for a fresh plug, measured), one `ip -batch` and one `nft -f` for the switch,
  one `ip -batch` and one `ovs-vsctl` to park or remove the old interface (**inferred** from the plug's 55 to 60 ms,
  which also made the namespace and `tap0`: about 60 to 110 ms in all). Taken off the path: the conductor's round
  trip, Placement, the restore and the owner process's start, about 500 ms of the 498.5 ms median above
  (**inferred**: not measured end to end; section 8 says what would). Measured since, in the test VM (section 8): the
  move's own parts took 102 ms median and a cold create's own part about 290 ms there, so 119 to 154 ms came off a
  create with quiet between creates.
- **Isolation risks** and how each is held: section 7. In short, the warm VM has served nobody (it was never
  claimed, and on the sandbox network nothing can reach it), it is handed to one owner once and destroyed after, the
  port is the owner's own as on the cold path, and the old port goes back to the pool through the same conntrack
  zone check every returned port passes.
- **Idle cost**: none beyond today's warm VMs.

### (b) Warm VMs per network

The conductor would keep warm VMs already plugged into the networks that create often.

- **Speed**: the best case, a claim that only resumes, but not for redu: redu makes a new security group for every
  public or private-network sandbox just before its create (`groups.ts ensureOwnGroup`, `prepareSandboxPublic` in
  redu-webservice's `temporal/activities/sandbox.ts`, read 2026-11-20), so no port made earlier can carry it, and the
  claim needs a Neutron port update anyway.
- **Cost of the idle VMs**: each one books its template's vCPUs, memory and disk in Placement while it waits (warm
  VMs hold real allocations: "four warm VMs kept 2 GiB of the host's memory booked", RUNLOG 2026-11-07), per network,
  template, size and host. In host memory a paused warm VM is about 40 MB of Firecracker plus 25 MB of owner process
  (**measured**, RUNLOG 2026-11-07 01:15; a running one grew 41 to 42 MiB and used 0.30 s of CPU in 10 idle
  minutes, P16), but Placement keeps the whole booking from other sandboxes and VMs, and capacity is redu's
  constraint. With N networks in use, T templates and H hosts, up to N x T x H bookings that nobody uses until a
  create comes.
- **Who pays**: warm VMs belong to sandredu's service project and are never billed (docs/redu.md, section 3), so
  redu would carry each customer's idle capacity unless a product charged for it (a price decision, the operator's).
- **Network deletion**: each waiting VM holds a port on the customer's network, which then cannot be deleted (next
  item).

### (c) Ready ports per network, and other ideas found in the code

- **Ready ports per (project, network) on each host**, plugged and installed by OVN while they wait, moved into a
  warm VM's namespace at the claim. This takes Neutron's port create off the path, and costs no memory or Placement
  booking. But:
  - Neutron refuses to delete a network or a subnet while any port other than its DHCP, distributed or agent
    gateway ports is on it (**code**: neutron@stable/2026.2 `neutron/db/db_base_plugin_v2.py:572-581`,
    `neutron/common/_constants.py:85-87`), and redu refuses `DELETE /v1/private_network/:id` while any `sandredu:`
    port is on it (`networkInUse.ts portKeepsNetwork`, read 2026-11-20). A port waiting on a customer's network makes
    that network undeletable for as long as it waits. The device owners Neutron deletes with a network are the
    network's own (`network:dhcp`, `network:distributed`, `network:floatingip_agent_gateway`); Neutron treats
    `network:` owners as trusted and gives them no port security, so a sandbox port must never carry one.
  - redu's per-sandbox group (above) means a waiting port must be updated at the claim (`PUT` its
    `security_groups`). Neutron applies that in one northbound transaction that keeps the port in its drop group and
    adds the group's allow rules (**code**: neutron@stable/2026.2 `ovn_client.py:863-879`; a port made with no groups
    is in the drop group only, `:694-703`), so a port waiting with no groups is closed and only opens to what the
    create asked for. Whether that update is much cheaper than a create on production's Neutron is not known
    (section 9).
  - A variant that adds no new blocking: ports only for a (project, network) that has a sandbox running on that host,
    deleted with the last one. It helps only creates that follow another on the same network while it runs.
- **Change a port's network**: not possible, a Neutron port's `network_id` cannot be updated.
- **Ports of sandredu's project on customers' networks**: the network would have to be shared with sandredu's
  project, the port would not be the owner's (no floating IP, no groups of theirs), and it still blocks the network's
  delete. Not pursued.
- **Start the port create earlier in the API**: it already starts as early as is safe, right after the API checked
  the network and the groups as the caller and claimed the VM.

## 4. The choice

(a) now, (c) next (built since as stage 2, off by default: section 9), (b) not.

- (a) removes the part of a create on the owner's network that sandredu itself controls (conductor, Placement,
  restore, owner start), with no idle cost, no new Neutron object outside a sandbox's life, and no change to how a
  network is deleted. It keeps every isolation property of today's paths (section 7) and can be built and tested
  here: the agent's network code is tested against a fake `sh` and a fake Neutron, the API and agent paths through
  the test stack, and the namespace commands for real in an unprivileged user namespace (section 8).
- (c) is where the rest of the time is (Neutron's port create), and (a) is the mechanism it needs: a ready port is
  one more way to get the port that the switch then plugs in. Built as stage 2 (section 9), off by default.
- (b) costs the most (booked capacity per network) and does not avoid the Neutron update for redu.

## 5. The design (stage 1, built)

Built as designed below (**code**, branch `engine/warm-customer-networks` on a7c070c): the options in
`sandredu/conf/__init__.py:63` and `:70`; `API._create` (`sandredu/api/app.py:856-1154`: the decision at `:928`, the
move and its failures at `:1011-1047`, the claim with `net` at `:1053`, the answer's network at `:1089`),
`_for_port_create` (`:642`) and `_attach_refused` (`:655`); `hoststate.attach_hosts`
(`sandredu/common/hoststate.py:91`, one read of the hosts for both lists, `_read_up` at `:63`);
`AgentManager.attach_network`, `_as_start` and `_move` (`sandredu/agent/manager.py:876-963`), its `claim` with `net`
(`:852`), the sweeps of failed moves off the report loop (`_sweep_moves`, `:738-771`; called at `:1432`) and the
capability in the report (`:1486`); `AgentAPI.attach_network` with its own bound (`sandredu/agent/rpcapi.py:143`)
and the call in the signed data path's list (`sandredu/agent/datapath.py:43`); `NetworkManager.attach`
(`sandredu/agent/network.py:1136`) with `_refused`, `_sweep_owner_ports`, the record of failed moves and its sweeps
(`_note_move`, `sweep_moves`, `moves_due`), `_drop_port`, `_drop_new` and `_let_go` (`:1273-1422`), the sweep at a
VM's cleanup (`:1627`), `conntrack_flush` (`:156`) and `nft_rules` (`:81`), which
`_plug` calls too, with `REPLACE_TABLES` (`:142`); `Shim.claim` with `net`, `set_egress_own`, `_own_at_claim` and
`_net_at_claim` (`sandredu/shim/core.py:884`, `:999`, `:1016`, `:1029`), its status's `net_at_move` (`:2092`) and
its dispatch (`sandredu/shim/server.py:39-41`); `EgressProxy.set_own_cidrs` and the deny list checked again under
its lock (`sandredu/shim/egress.py:413`, `:390`); `exception.AttachRefused` and `MoveFailed`
(`sandredu/common/exception.py:101`, `:110`), in a module oslo.messaging rebuilds exceptions from; the demand count
(`sandredu/conductor/manager.py:90-101`). What building it added to the design, and what the security reviews of
22 Nov changed, is at the end of this section.

**API** (`sandbox_create`). With `[api] warm_network_attach` on, a create whose network is not the sandbox network,
with no volumes and no snapshot, claims a warm VM of its template and shape on a host whose agent reports
`network_attach` and counts as up and enabled (`hoststate.attach_hosts`). The row's decision carries the network
request (`network`: the groups' ids or the owner's port, checked as the caller as today) and `network_attach: true`.
The agent's `attach_network`, called before its claim and under its own bound (section 5a; the 20 Nov text put it
in the claim), gets `network` = {`network_id`, `project_id` (the owner's), `request`}. On success the row gets
the network, port and address the agent answers, and the claim that follows, under `warm_claim_timeout_s`, carries
`net` = {`network_id`, `cidr`, and `mtu` when it changed}; a claim that fails after a move deletes the VM. If the
agent answers `AttachRefused` (nothing on the host was changed and nothing of the owner's names the VM: Neutron
refused or failed the port, its interface could not be made, or the port could carry old flows out), the VM goes back
to the warm set (`sandbox_unclaim`, as for a larger disk that does not fit) and the create takes the cold path; any
other failure, and no answer in time, deletes the VM and takes the cold path, as a failed warm claim does today.

**Agent** (`AgentManager.attach_network`, then its `claim`). The move is marked as a start is (a destroy meanwhile
waits for its end, `_start` and `_volume_op` do the same), takes the VM's network handle, refuses a VM its owner
process does not hold as warm and without an owner (one owner, once, held here too and not only by the API), and one
whose owner process is from before this change (its status has no `net_at_move`), runs `NetworkManager.attach`,
keeps the new handle, gives the owner process the new port's subnet at once (`set_egress_own`; a failure fails the
move: `MoveFailed`) and answers the network, port, address, subnet and MTU. The claim passes `net` on to the owner
process. The report says `network_attach: true` in `capacity` when the host has networking on and a sandbox network
(warm VMs have a namespace); from the report loop the agent also sweeps the networks of failed moves (below).

**Network** (`NetworkManager.attach`), in this order:

1. The port: `bind_user_port` for an owner's port, else `create_port` in the owner's project with the requested
   groups or the project's default group, bound to this host: what `_prepare` does on the cold path. A failure here
   changed nothing on the host: `AttachRefused`. A port with port security off or with allowed address pairs is
   moved onto as any other (22 Nov 2026): the guard that sent it cold stood behind a flush that failed (step 3), and
   such a flush now fails the move, so it went, as the review of 16150ef advised.
2. Its interface, named after the port (`sp` and 12 hex digits, as a parked one), made in OVS with the port's
   `iface-id`, `attached-mac`, `vm-uuid` = the sandbox, `sandredu=1` (and `sandredu-user-port` for an owner's port),
   moved into the namespace and left down. Then the wait for `ovn-installed` (30 s, as `_plug`; a port OVN did not
   install by then is used with a warning, as a cold create's new port is, since the cold path would only wait
   again). A failure here removes the interface and the port (released, for an owner's): `AttachRefused`.
   Before every `AttachRefused` the agent sweeps the owner's network for what may name the sandbox: ports it made
   there (by `device_id`) are deleted, the owner's own port is released only when it names this sandbox. When Neutron
   cannot say, the answer is `Conflict` instead, and the API deletes the VM rather than giving it back. The first
   line of either is fixed text; what Neutron said goes in its `details`, which the API logs and never answers with.
   Every failed or refused move leaves its network to sweeps by the VM's id later: at the VM's cleanup (its handle's
   port kept), and from the report loop once Neutron can no longer commit a create or bind the agent gave up on
   (twice `[neutron] timeout`, 60 s at least), a live VM held as a start meanwhile and the port it has then kept.
3. The switch, one `ip -batch` in the namespace: the old interface down and its addresses flushed (its routes go
   with it), the new one's MAC, MTU, address and default route, `tap0`'s MTU when it changes. Then one `nft -f` that
   replaces `table ip sandredu`, `table inet sandredu_filter`, `table inet sandredu_mss` and `table ip6
   sandredu_v6` (the IPv6 forward drop) in one transaction, with the same rules `_plug` writes (one function makes
   both). Then the namespace's conntrack table is flushed (a ctnetlink delete with no tuple, on a socket made in the
   namespace), so no flow from before the claim goes on with the old address. A failure of the switch is raised as it
   is, one of the flush as `MoveFailed` (fixed words, the namespace and the errno in `details`): the API deletes the
   VM, and the cleanup frees both ports (the new one is removed before the error is raised).
4. The old port lets go as at a sandbox's delete, but without the namespace: parked (with `park_pool_ports`, unbound
   from OVN) or removed, then back to the pool through its conntrack zone check, or deleted. Failures here are logged
   and do not fail the move (the old interface is already down and without addresses).

**Owner process** (`Shim.set_egress_own` at the move, `Shim.claim` with `net`). Right after the switch, while the VM
is warm, the egress proxy's exception to the deny list (`[agent] egress_deny_cidrs`) for the sandbox's own subnet
becomes the new network's subnet, under the proxy's decision lock, and open connections the new list denies are cut
(an `egress.own` record); a connection being decided meanwhile checks the list again under that lock. The claim sets
the exception again, then writes the new MTU into the guest when it changed, and records `vm.net_config` with the
network, the subnet and what the proxy held, so the owner's event log shows the move. An owner process from before
this change would take neither and keep the exception on the sandbox network's subnet, so the agent does not move its
VM (above).

**Demand** (`recent_creates`). With the option on, creates on other networks count too: they can be served warm now.

**Upgrade order**: agents first (they report the capability), then APIs and conductors, then the option. An API that
finds no agent reporting it takes the cold path, as before. Warm VMs whose owner processes started before the
upgrade are not moved (above): each such create deletes that VM and goes cold, and the warm planning replaces it.

**What building it added** (**code**; the unit tests of section 8 cover each, the measurement tool aside):

- *A refused move whose claim grew the disk booking* (`disk_gb` above the warm VM's, `grow_disk_allocation`) deletes
  the VM instead of giving it back: given back, it would wait in the warm set with a larger disk booked than its
  template's, and the next owner's row would carry it.
- *The owner's own port and a failure that is not `AttachRefused`*: the API marks the VM error and deletes it as
  before, but answers the create with the error instead of taking the cold path. The port may still be bound to that
  VM, whose cleanup releases it off the delete's path (a queued release, or one after a claim still running when the
  call timed out); a cold create binding the same port at once could have it released under the new sandbox. A
  create once the VM is gone binds it. `AttachRefused` still goes cold: the agent released the port before it
  answered.
- *A warm VM without a network handle* (filled before its agent's last start: handles live in the agent's memory) has
  its handle made again inside the move when it is a sandbox network VM (redu's speed plan of 4 Dec 2026, S6;
  `AgentManager._handle_again`, `NetworkManager.handle_again`): only when it has no preplugged mark, its one OVS
  interface names a port and is not an owner's, its namespace is there, and Neutron says the port is on the sandbox
  network, in sandredu's own project, made by sandredu for a sandbox or its pool, bound to this host, with the MAC the
  interface carries. The handle is of no project and not recyclable (the old port is deleted after the move, never
  pooled), and kept as the VM's; the owner process's check (warm, no owner) still follows. It costs one OVS read and
  one Neutron port read on that create (the subnet and network reads are cached for a minute), against about 400 ms
  for the cold create it replaces (run 26, inferred). Run 26's slowest create was one of these, cold, at 1543 ms. When
  the handle cannot be made, the VM is refused with `Conflict`, so the API deletes it: given back, the next such
  create would take it again; deleted, the warm planning replaces it with one that has a handle. Tests:
  `tests/unit/test_warm_networks_attach.py` (`test_a_lost_handle_*`, every condition broken on its own) and
  `tests/unit/test_warm_networks_claim.py` (`test_a_warm_vm_whose_handle_was_lost_*`, `test_a_handle_*`).
- *A cold create wakes the warm planning* (`ConductorManager.create_sandbox`, S6): it makes its project live on its
  network for the warm sets, so the planning runs now rather than at its next pass, rate-limited as the claims' and
  deletes' kicks (`_kick_all`), and the next create there finds a warm VM (about 1.2 s saved on run 26's second
  create, inferred). Test: `test_a_cold_create_wakes_the_warm_planning_after_its_running_write`.
- *Neutron may have done what it did not answer* (a timeout, not an error answer, to the port create or bind): so
  before every `AttachRefused` the agent looks for what may name the sandbox on the owner's network and deletes it
  (the warm VM's own port carries the same id with `rename_pool_ports`, but on the sandbox network), or releases the
  owner's port only when it names this sandbox (step 2 above). The first build swept only after a timeout; the
  security review made it every refusal (below).
- *Step 2's rollback is done at once, not queued*: the port deleted, or the owner's released, before `AttachRefused`
  leaves, since the cold create that follows binds the same owner's port again.
- *The switch*: the default route is set with `route replace default via <gateway> dev <new interface>`, which holds
  whether or not the old one went with the old interface; the `nft -f` file declares,
  deletes and then writes each table (`REPLACE_TABLES`), so the filter table also goes when the configuration writes
  none (`[agent] egress_non_tcp = all`).
- *The owner process* answers a claim with `net` with a `net` key (what it did), and records `vm.net_config` with
  `{"interface", "network_id", "at": "claim", "cidr", "egress_own"}` (the proxy's open and cut connections) and,
  when it wrote one, `{"mtu", "ok", "error"}`; the agent warns when an answer to a claim that carried an MTU has no
  `net`.
- *The create's answer* carries `timings.network_attach_ms` (the move as the API timed it) and the move's own timings
  as `timings.network`: `port_create_ms`, `plug_ms`, `ovn_installed_ms`, `ovn_installed`, `switch_ms`,
  `old_port_ms`, `mtu_changed`, `conntrack_flushed` (true: a move whose flush fails is a failed move); a failed move
  gives `timings.network_attach_failed` (its error's class: `MoveFailed` for one that failed after the namespace was
  touched) and `cold_reason` `network_attach_refused` or `network_attach_failed`, and a create with no host able to
  move a VM `no_attach_host` (docs/reference/api.md, section 4). `tools/measure_first_command.py --network <id>`
  makes every create on that network.

**What the security review of 22 Nov changed** (of 5e125f5..5c7f3c8, the first build; **code**, each with a test
that fails when its half is broken, section 8):

- *Finding 1, the deny list's exception*: `[agent] egress_deny_cidrs` (a43b641) exempts the sandbox's own subnet,
  and that exception was fixed when the warm VM was filled, on the sandbox network: a moved sandbox could reach the
  sandbox network's subnet and not its own. The agent's answer now carries the new port's subnet (`cidr`, from the
  handle), the API sends it in the claim, and the owner process replaces the running proxy's exception under the
  proxy's lock before the guest's claim, cutting open connections the new list denies.
- *Point 2, IPv6*: main's forward drop of all IPv6 (`table ip6 sandredu_v6`) was written by lines of its own in
  `_plug`; it is in `nft_rules` now, and in the tables the move replaces, so a moved namespace keeps it.
- *Finding 5, the sweep*: run before every `AttachRefused` (a port Neutron made and answered with an error can exist
  too), and a sweep Neutron cannot answer turns the refusal into `Conflict`, so that VM is deleted, not given back.
- *Finding 6, old flows*: the namespace's conntrack table is flushed at the switch (step 3). A port with port security
  off or with allowed address pairs was refused before the host was touched (step 1), because for it a flush that
  failed would have left nothing dropping an old flow's packets; since a failed flush fails the move (the review of
  5704c9e), that guard went on 22 Nov 2026 (the review of 16150ef advised it), and those creates are moved too.

**What the security review of the rebase changed** (of 5704c9e: no high or medium finding, main's isolation intact
after the merge, the first review's points fixed; four lows and one hardening point; **code**, each with tests that
fail when it is broken, section 8):

- *Low 1, infrastructure words in a caller's answer*: when the sweep could not be done, the `Conflict` carried what
  Neutron said (with no endpoint, its internal URL and port), and a create on the owner's own port was answered with
  it, past the API's sanitising of a dependency that does not answer. `_refused` now builds `AttachRefused` and that
  `Conflict` from a fixed reason, with what Neutron said, and the sweep's failure, in `details`, which the API logs
  and never answers with. The other errors such a create can be answered with were checked: the agent's own
  `Conflict`s name only the sandbox; a failed switch's `RuntimeError` is not sandredu's own and was answered without
  its text already; an owner process's internal error, from the move or from the claim after it, names a Python
  class and its message, which can name the host's paths, and is now answered as `MoveFailed` in fixed words, logged
  whole (`API._for_port_create`).
- *Low 2, the exception only at the claim*: the switch moved the namespace in the move, the proxy's exception changed
  in the claim; a VM the API never claimed (it stopped, or the claim failed and the delete did not reach the agent)
  waited on the owner's network with the sandbox network's exception until the reconciler. The agent now gives the
  owner process the new subnet right after the switch (`set_egress_own`, its status saying `net_at_move`); a failure
  fails the move.
- *Low 3, the deny list outside the proxy's lock*: a connection checked against the old exception outside the lock,
  and registered under it after `set_own_cidrs` had looked for connections to cut, connected. The decision checks
  the list again under the lock.
- *Low 4, a port of the owner's outliving the VM*: (i) a VM deleted because the sweep could not be done kept, until
  the agent's next start, a port Neutron had made for it or the owner's port bound to it (the cleanup frees only its
  handle's port, and the owner's port counted as in use); (ii) a port create whose answer never came, committed after
  the sweep found nothing, named a VM back in the warm set, which the garbage collection skips. Every failed or
  refused move is now noted, and its network swept by the VM's id at the VM's cleanup and from the report loop once
  Neutron can no longer commit what the agent gave up on (step 2).
- *Hardening, one owner, once*: the owner process takes a claim in state running too (a cold start's), so the agent
  now moves only a VM its owner process holds as warm and without an owner, not relying on the API's compare-and-set.
- *The flush*: a conntrack flush that fails fails the move (`MoveFailed`, the VM deleted, the create cold), as a
  failed switch does, so no flow from before the move outlives it whatever the port.

## 5a. The warm claim's time bound (21 Nov 2026)

Since 24633c6 a create waits `[api] warm_claim_timeout_s` (5 s by default) for the agent's claim of a warm VM, then
drops that VM (its delete runs beside the cold path) and takes the cold path (code: `API._create`; CHANGELOG
"A failed warm claim no longer adds 60 s or 120 s"). A healthy claim takes milliseconds. A claim that also makes the
owner's port takes Neutron's port create (342 ms median quiet, 1.27 s under the 2025.1 soak, about 2.9 s median under
2026.2 churn: section 2) and OVN's install (up to 30 s before a port is used with a warning): under churn a good share
of such claims would pass 5 s, lose their VM and then pay the cold path's own port create on top, slower than today.
So the build must not put the port in the bounded claim. Two calls instead:

1. `attach_network` (new agent call, its own bound, `[api] warm_network_attach_timeout_s`, default 35 s: the port
   create and the 30 s OVN wait): steps 1 to 4 of section 5. `AttachRefused` gives the VM back (`sandbox_unclaim`) and
   goes cold; no answer in time deletes the VM (its cleanup frees both ports) and goes cold.
2. The usual `claim`, under `warm_claim_timeout_s`, with the new MTU when it changed.

The create's `timings` then carry `network_attach_ms` beside the claim's, so a pool miss, a refused attach and a slow
Neutron can be told apart (as `cold_reason` and `warm_claim_failed` do now).

**Built as written** (22 Nov, **code**): `AgentAPI.attach_network` under `[api] warm_network_attach_timeout_s`
(`sandredu/agent/rpcapi.py:143`), then `claim` with `net` under `warm_claim_timeout_s` (`:128`); in `API._create`
(`sandredu/api/app.py:998-1080`) a refused move without disk growth gives the VM back, any other failure and no answer
in time delete it (`timings.network_attach_failed`, `cold_reason` `network_attach_refused` or
`network_attach_failed`), and a claim that fails after a move deletes it too (`warm_claim_failed`). Measured in the
test VM (section 8): the move 92.7 ms median less its port create, the claim after it 7.4 ms.

## 6. What does not change

- Creates on the sandbox network, the port pool, parking, the zone check, the gateway check (still only on the
  sandbox network, as on the cold path), floating IPs (the sandbox's `port_id` is the owner's port, as after a cold
  create), forks (the decision keeps the network request), suspend and resize (they use the namespace and `tap0`,
  which stay).
- Volumes at create and creates from snapshots still take the cold path.

## 7. Isolation

1. **A warm VM serves one owner, once.** It is taken by compare-and-set and destroyed when its sandbox ends; it never
   goes back to the warm set after its claim began on the host. The only way back is `AttachRefused`, which the agent
   answers only when the namespace and the VM were not touched (no switch, no owner process call): the VM is as the
   warm fill left it. The agent also moves only a VM its owner process holds as warm and without an owner.
2. **Before its claim it served nobody.** It belonged to no project, ran no tenant code (its env, rules and owner
   arrive with the claim), and sat on the sandbox network behind the egress-only group, which lets nothing in. Moving
   it to a network gives that network a VM in the same state a sandbox-network claim would get.
3. **The port is the owner's, made as the cold path makes it.** Owner's project, owner's requested groups (checked
   with the owner's token by the API) or the project's default group, or the owner's own port. Never a pool port and
   never a port of another project. It is deleted (or released, the owner's) when the sandbox goes, as today, and so
   is any port a failed move left on the owner's network for the VM (the sweeps by its id, section 5 step 2).
4. **The old port never carries anyone's traffic again before OVN flushed it.** It leaves the namespace down and
   without addresses, is parked unbound or removed, and joins the pool only once OVN released its conntrack zone (the
   zone check, docs/network.md step 5), as a port returned by a delete. It carried no tenant traffic anyway.
5. **No window with the old address or without the proxy.** The NAT, the proxy redirect, the egress filter and the
   IPv6 drop are replaced in one nft transaction. Then the namespace's conntrack table is flushed, so flows from
   before the claim (a running warm VM's) end there; a flush that fails fails the move, and the VM is deleted. That
   holds for a port without port security, or with allowed address pairs, as well: its port security would not drop
   what an old flow sent with the old address (docs/network.md N5), but no old flow outlives the flush, and the old
   address is gone from the namespace at the switch, so the kernel routes nothing from it (the second guard that
   sent such ports cold went on 22 Nov 2026). At worst one lookup of the guest's is lost and retried.
6. **A failure never hands over a half-moved VM.** Before the switch: rolled back, then `AttachRefused` once the
   owner's network holds nothing naming the VM (a sweep Neutron cannot answer deletes the VM instead). From the switch
   on, and with no answer in time: the API deletes the VM; the cleanup frees both ports (the handle names the old one,
   and the new interface and port are removed before an error leaves). What Neutron did for the VM without saying
   (a port made or bound after an answer that never came, a rollback's delete that failed) goes at the VM's cleanup
   and at the later sweep by its id, never with the agent's next start only.
7. **Concurrency.** The move is marked as a start: a destroy (a delete, the report loop's cleanup) waits for it and
   then runs, so it never reads a handle in the middle of a switch.
8. **The deny list's exception is the sandbox's own subnet from the move on.** Right after the switch the owner process
   replaces the egress proxy's exception (`[agent] egress_deny_cidrs`) with the new port's subnet under the proxy's
   lock, and cuts open connections the new list denies; a connection being decided meanwhile checks the list again
   under that lock; the claim sets it again before the guest's claim. An owner process that could not do it is not
   moved, and a push that fails fails the move.

Where each is held in the built code (**code**) and which tests cover it (`tests/unit/test_warm_networks_attach.py`
as A, `tests/unit/test_warm_networks_claim.py` as C, `tests/functional/test_warm_network_attach_netns.py` as F; their
runs: section 8):

| Property | Held by | Tests |
|---|---|---|
| 1. one owner, once | the claim's compare-and-set (unchanged); `_move` moves only a VM its owner process holds as warm and without an owner; the API gives a VM back only on `AttachRefused` with no disk growth (`app.py:1023`); `attach` raises it only in steps 1 and 2, after removing what they made and the sweep; `_as_start` turns it into another error when a destroy or a gone owner process came meanwhile | C `test_a_vm_its_owner_process_does_not_hold_as_warm_and_unowned_is_never_moved` (three states), `test_attach_refused_gives_the_vm_back_and_the_create_goes_cold`, `test_a_refused_move_whose_claim_grew_the_disk_deletes_the_vm`, `test_other_failures_delete_the_vm_and_the_create_goes_cold`, `test_a_destroy_during_a_refused_move_is_not_answered_as_refused`, `test_an_owner_process_gone_during_a_refused_move_is_not_answered_as_refused`, `test_a_warm_vm_without_a_handle_is_refused_not_given_back`; A `test_a_port_neutron_refuses_changes_nothing`, `test_a_failed_switch_removes_the_new_port_and_leaves_the_old_one_named` |
| 2. served nobody before | the warm fill, unchanged; a refused claim reaches no owner process | C `test_attach_refused_gives_the_vm_back_and_the_create_goes_cold` (still warm, the guest not claimed, no `sandbox.claim` record) |
| 3. the owner's port, made as the cold path makes it | step 1 makes `_prepare`'s calls with its arguments; the handle marks an owner's port, so every cleanup releases it; a failed or refused move is noted (`_note_move`) and its network swept by the VM's id at its cleanup (`cleanup`) and from the report loop (`moves_due`, `sweep_moves`, `AgentManager._sweep_moves`, the VM's port kept) | A `test_the_port_is_made_as_the_cold_path_makes_it` (default group, groups, no groups, the owner's port), `test_the_move_runs_its_commands_in_order`, `test_a_vm_deleted_after_a_sweep_that_failed_has_its_ports_swept_at_its_cleanup` (both kinds of port), `test_a_port_neutron_commits_after_the_sweep_goes_at_the_later_sweep` (both), `test_a_sweep_too_early_or_failing_keeps_the_record_and_one_too_old_is_given_up`, `test_a_move_that_fails_after_its_port_was_made_leaves_the_network_to_the_sweeps` (switch, flush); C `test_a_create_on_the_owners_network_takes_a_warm_vm_and_moves_it`, `test_the_owners_own_port` (deleted, or released, at the delete), `test_the_report_loop_sweeps_the_networks_of_failed_moves_held_as_a_start` |
| 4. the old port only through the zone check | `_let_go`: the interface removed or parked unbound first, then the pool with the port's attributes (the zone check without renames), else deleted | A `test_the_old_port_joins_the_pool_only_once_ovn_released_its_zone`, `test_with_parking_the_old_interface_is_parked_unbound`, `test_with_a_full_pool_or_no_recycling_the_old_port_is_deleted`; F park mode |
| 5. one nft transaction, then no old flows | one `nft -f`: `REPLACE_TABLES` (the four tables, the IPv6 drop's included) then `nft_rules`, the function `_plug` uses; then `conntrack_flush`, whose failure fails the move (`MoveFailed`), for every port (ports without port security or with address pairs included, since 22 Nov 2026) | A `test_the_move_runs_its_commands_in_order` (the flush after the nft transaction), `test_the_rules_are_those_plug_writes_for_the_new_port` (three configurations), `test_the_move_replaces_every_table_plug_writes`, `test_a_port_without_port_security_or_with_address_pairs_is_moved_onto_and_flushed` (four ports), `test_a_flush_that_fails_fails_the_move` (both kinds of port), `test_a_move_that_succeeds_says_its_flows_were_flushed`; F (the ruleset equals `_plug`'s; a flow made before the move is gone after it) |
| 6. no half-moved VM | steps 1 and 2 roll back, then the sweep (`_refused`), then `AttachRefused`, or `Conflict` when the sweep cannot be done, each with fixed words first and Neutron's in `details`; from step 3 the new interface and port go and the error is raised; the API deletes the VM, also when the move or the claim after it gives no answer in time, and answers a create on the owner's own port without an owner process's internal text (`_for_port_create`) | A `test_a_refusal_says_fixed_words_first_and_what_neutron_said_only_in_its_details` (refused, sweep failed), `test_an_interface_that_cannot_be_made_is_removed_with_its_port` (three failures), `test_an_owners_port_whose_interface_failed_is_released_at_once_never_deleted`, `test_a_failed_switch_removes_the_new_port_and_leaves_the_old_one_named` (both commands), `test_every_refused_move_sweeps_the_owners_network_first` (three refusals), `test_a_sweep_that_cannot_be_done_deletes_the_vm_instead_of_giving_it_back`; C `test_other_failures_delete_the_vm_and_the_create_goes_cold`, `test_a_failed_move_onto_the_owners_own_port_is_answered_not_retried_cold`, `test_a_move_with_no_answer_in_time_deletes_the_vm_and_goes_cold`, `test_a_claim_that_fails_after_the_move_deletes_the_vm` (two failures), `test_a_port_create_whose_move_failed_is_answered_without_infrastructure_words`, `test_a_port_create_whose_move_or_claim_failed_hides_an_owner_process_internal_error` (four) |
| 7. concurrency with destroy | `_as_start` adds the sandbox to `_starting`, as `_start` does | C `test_a_destroy_during_the_move_waits_for_it_then_runs`, `test_a_claim_after_a_destroy_is_refused_before_anything_moves` |
| 8. the deny list's exception | `_move` gives the owner process the handle's `cidr` right after the switch (`Shim.set_egress_own`, `EgressProxy.set_own_cidrs`), a failure failing the move; the proxy's decision checks the list again under its lock; the agent's answer carries the `cidr`, the API sends it in the claim's `net`, and `Shim._own_at_claim` sets it again before the guest's claim; `_move` refuses an owner process without `net_at_move` | C `test_the_deny_lists_exception_follows_the_port_at_the_move_itself`, `test_the_owner_process_takes_the_new_subnet_at_the_move_into_its_running_proxy` (a real proxy, a claimed sandbox refused), `test_a_move_whose_owner_process_does_not_take_the_new_subnet_fails`, `test_the_deny_lists_exception_follows_the_port_into_the_running_proxy` (a real proxy: its exception before the resume, a connection the new list denies cut), `test_the_move_has_its_own_bound_and_the_claim_carries_net_only_when_given`, `test_an_owner_process_from_before_moves_is_not_moved`; A `test_the_move_runs_its_commands_in_order` (the handle's subnet is the new one); `tests/unit/test_egress_deny.py` `test_a_connection_decided_while_the_exception_moves_is_checked_again_under_the_lock` |

## 8. Measured, inferred, and what would settle it

- Unit tests: the API path (the move as a call of its own before the claim, under its own bound; the row's network,
  port and address; `AttachRefused` giving the VM back; other failures, no answer in time and a claim failing after
  the move deleting the VM and going cold; the option off; hosts without the capability), the agent's move (the
  handle swapped, an owner process from before not moved, a destroy during the move deferred), `NetworkManager.attach`
  (the commands in order, the ports made as `_prepare` makes them, every rollback and the sweep before every refusal,
  ports that could carry old flows out refused, the conntrack flush, the old port to the pool or deleted), the owner
  process (the deny list's exception in a running proxy, the MTU), the demand count, the report's capability.
  **Measured** (RUNLOG 2026-11-22): `tests/unit/test_warm_networks_attach.py` 42 passed,
  `tests/unit/test_warm_networks_claim.py` 45 passed and `tests/unit/test_egress_deny.py` 14 passed; the whole unit
  suite in one process, 1057 passed, 0 failed (the last run; RUNLOG has each). Deliberate breaks of the new code,
  one at a time, each made a test fail: 33 of the first build's (properties 1 and 3 to 7 of section 7; property 2 has
  no code of its own: the warm fill is unchanged), 30 of the first review's and section 5a's (finding 1: 9, section
  5a: 9, finding 5: 4, finding 6: 6, point 2: 2), and 31 of the review of the rebase's (Low 1: 6, Low 2: 6, Low 3: 1,
  Low 4: 13, the hardening: 2, the flush: 3).
- A functional test runs `attach`'s real `ip` and `nft` commands, and its conntrack flush, in an unprivileged user and
  network namespace of its own (`unshare -rnm`), with dummy devices for the OVS interfaces, and checks the namespace
  afterwards. **Measured** (RUNLOG 2026-11-22, `tests/functional/test_warm_network_attach_netns.py`, on this PC:
  iproute2 6.1.0, nftables 1.0.9, no sudo): 2 passed, the old interface removed in one, parked in `sbpark` down and
  without addresses in the other (whose port went back to the pool through the zone check, OVS faked); in both the
  moved namespace's links (MAC, MTU, flags, state), IPv4 and IPv6 addresses, IPv4 and IPv6 routes, `ip_forward` and
  `nft list ruleset` equal those of the namespace `_plug` made for the same port, the interface's name aside, no
  device is left in the outer namespace, and a flow the warm namespace made before the move (a UDP datagram to the old
  subnet) is in its conntrack table before the move and gone after it (`conntrack_flushed` true).
- **Measured end to end in the test VM** on the rebased code (2026.2 with OVN, Firecracker, f1e2d13 in dev mode, the
  measurement tool at 54e0130; RUNLOG 2026-11-22 05:39 to 06:11, `docs/measurements/vm_warm_net_ab_f1e2d13_*` and
  `vm_warm_net_ab_gap5_f1e2d13_*`, `scripts/vm/warm-network-ab.sh`): creates on a network of the admin project,
  `[api] warm_network_attach` off, on, off, `tools/measure_first_command.py --network --wait-settled`, medians in ms
  (p90):

  | Run | off: create, to first command | on: create, to first command | off again | port create (off, on, off) |
  |---|---|---|---|---|
  | back to back, 20 per arm | 807.0, 922.1 (1325.4) | 1136.6, 1165.8 (1490.0) | 845.8, 958.8 (1444.7) | 465, 987, 504 |
  | 5 s quiet before each create, 15 per arm | 786.4, 941.9 (1006.1) | 558.2, 601.7 (713.7) | 705.7, 824.6 (1017.8) | 399, 391, 382 |

  Every create took the path its arm expects (all 140 ok, the comparisons on the sandbox network included: 53.8 and
  40.9 ms create to first command, medians). The move's own parts (back to back): the move less its port create
  92.7 ms (p90 113.1), of which `plug_ms` 27.3, `ovn_installed_ms` 9.5, `switch_ms` 24.0, `old_port_ms` 21.6; the
  claim after it 7.4 ms; OVN installed the new interface while the old port held the namespace, and the conntrack
  table was flushed, 20 of 20. A cold create's own part (its conductor less its port create) was 245.7 and 274.6 ms.
  The first build (2994c0c, 03:39 to 03:58, `vm_warm_net_ab_2994c0c_*` and `..._gap5_2994c0c_*`) measured the same
  pattern: back to back 1136.7 ms against 905.3 and 850.1, with the quiet 615.6 against 770.0 and 734.3. The fixes of
  the review of the rebase (16150ef) came after these runs: on a move that succeeds they add one call to the owner
  process (`set_egress_own`, the kind of call the status read before the move already is) and change nothing else on
  its path (**inferred**, not measured). So:
  - with quiet between creates the move took 148 and 228 ms off the create's median and 223 and 340 ms off create to
    first command's (a warm VM's first command: 28 ms against 121 and 115), and narrowed the p90 (713.7 against
    1006.1 and 1017.8). The port creates were alike (391 against 399 and 382): each waited 2 to 3 ms (medians), with
    no request served before it and no status up line while it was served. The gain is less than the "about 500 ms"
    section 3 inferred from the 2026.2 soak's cold creates (498.5 ms, section 2, under churn), because a cold create's
    own part on this quiet VM is smaller (about 250 to 300 ms);
  - back to back the moved creates were slower than cold ones (1136.6 against 807.0 and 845.8), because the move's
    port create (the same call as the cold path's) took 987 ms against 465 and 504. A create, run, delete loop on one
    network (the benchmark's pattern) is that case. Why is the next item;
  - the moved sandbox's port as Neutron had it: on the owner's network, in the caller's project, with the project's
    default group, `device_owner` `sandredu:sandbox`, `device_id` the sandbox, bound to the host; the agent and the
    API logged no warning or error in any arm.
- **Why moved creates are slower back to back** (**measured**, in the test VM). Neutron's request log gave each
  request's start to the millisecond for these runs (a uwsgi log format, restored after), and
  `tools/neutron_overlap.py` split each create's port create, as the agent timed it, into Neutron's own time for the
  request and the wait before it (`..._neutron-uwsgi.tsv`, `..._neutron-events.tsv` per arm). In the test VM Neutron's
  API is one uwsgi process with one thread (`openstack_service_workers: 1`, `scripts/vm/kolla-aio-setup.sh`; Kolla's
  default is the host's vCPUs up to 5), and Neutron's handling of OVN's port status events runs in that process too.
  Back to back, two things slowed the move's port create, each removed on its own, and a run with a second Neutron
  process shows which of them is Neutron's capacity:
  - *The wait behind the previous sandbox's port delete.* Its agent deletes the owner's port after the delete has
    answered, as on the cold path, and the next create came 144 to 222 ms (medians) after that delete. Every port create
    that waited more than 100 ms (16 of 20 moved, 8 and 9 of 20 cold) waited while Neutron served that
    `DELETE /v2.0/ports/<id>` (once also a pool port's create before it), and Neutron served them for as long as it
    waited, to within 2 ms. The move sends its port create 17.5 ms into the create, the
    cold path 126 to 136 ms in (after the conductor and Placement), so the move meets more of that delete: wait 205 ms
    median against 89 and 96.
  - *Neutron's own time for the request.* 800 ms median for the moved creates' port creates against 392 and 390 for the
    cold ones. While they were served, Neutron's own threads logged other ports going up (29 `OVN reports status up`
    lines, with their provisioning and revision bumps) and down (31), against status down only (19, 20) in the cold
    arms: the warm refill's pool port bound into its new namespace, and the moved VM's old port parked unbound. With
    the refill held back (`scripts/vm/warm-refill-held-ab.sh`, a private copy of the template keeping 9 warm VMs, 7
    moved creates per arm, `vm_warm_refill_held_f1e2d13_*`), Neutron's own time was 425 ms median, against 664 with
    the refill on in the arm after (482 in the arm before, whose first four creates had 0.5 to 1.7 s of quiet while
    the first refills ended), and no status up line came while a port create was served (8 and 2 with the refill);
    the wait behind the previous delete stayed (224 ms median, against 169 and 6).
  - *A second Neutron process* (the same back to back A-B-A, 20 per arm, with Neutron's uwsgi at 2 processes for the
    run, `vm_warm_net_ab_nw2_f1e2d13_*`): no port create waited behind another request (the wait 3, 4 and 3 ms,
    medians, none over 100 ms), and the moved creates came to 792.5 ms against 770.0 and 708.4 (create to first
    command 828.7 against 878.4 and 842.1). Neutron's own time for the moved creates' port creates was still higher
    than the cold ones' (614 against 397 and 376), with the refill's port status lines while they were served (27
    status up): a second process takes the wait away, and part of the refill's cost stays.

  So the slowdown is how the test VM's Neutron serves the work around a create, not a defect of the engine: the
  previous delete's port delete is the cold path's too, the refill is what keeps any warm pool full, and the port
  status changes come from the pool's design (a pool port is unbound while parked and bound again when reused, for
  the zone check of section 7, property 4). Holding the refill back or delaying it would leave the pool emptier for
  the next create, or move its port status work onto another create's port create (**inferred**), so no change
  behind the switch is a fix. How much of the refill's cost stays on a Neutron with more processes and controllers
  is not measured.
- **Not measured**: the gain on production (section 2 has no production figure for a cold create's own part, only
  the test VM's soak, and production's Neutron answers more slowly, section 9); how production's Neutron (three
  controllers; its worker count is not known here) serves a port create right after a port delete and a refill;
  creates at a concurrency above one. What would settle the first two: the same A-B-A on a production host before the
  option is turned on there.

## 9. Stage 2, built, off by default: ready ports per network

Built on 22 Nov 2026 on branch `engine/warm-ready-ports` from the engine's main 5286dc5 (stage 1), local, not pushed,
off by default (`[agent] ready_ports`, `sandredu/conf/__init__.py:165`), nothing on production. The decision of
item 1 below was taken that day: option (i), ready ports only
while a sandbox of that project runs on that network on that host. A security review of the first build (c836891)
found no high, one medium and four lows, all fixed in 3284f97, and its review of those fixes one more medium and one
more low, fixed in 32144b6 (the end of this section). Code references in this section are to that branch (**code**).

**What it does.** With `[agent] ready_ports` on, a host keeps at most one port ready per project and network of the
owner's, while a sandbox of that project has its port on that network there:

1. *Made*, after a create onto such a network was answered on the host (a move's claim, `AgentManager.claim`, or a
   cold build, `build_sandbox`; both call `_ready_after`, `sandredu/agent/manager.py:884`): `NetworkManager.ready_after`
   (`sandredu/agent/network.py:1761`) hands the sandbox's handle to `ReadyPorts.offer` (`:907`), which starts a make on
   a thread of its own unless that (project, network) has a ready port, one is being made, or a failed make's port is
   still looked for. Groups the create named get one only once the create before it on that network here named the
   same groups (none named: at once), and a port without port security never leads to one (`_ready_groups`, `:280`).
   `_make` (`:939`) makes it with `create_port`: in the project, on the network, bound to the host, with the engine's
   `device_owner`, the security groups Neutron reported on the create's port, `sandredu-ready` as its `device_id`
   (`ReadyPorts.READY`, `:854`) and the name `sandredu-ready-` and a uuid4. `_keep` (`:971`) keeps it only when Neutron
   reports those groups and port security on it and a sandbox of the project is still on the network here; otherwise
   it goes.
2. *Taken*: `NetworkManager.attach`'s step 1 (`:1669`) and `_prepare` on an owner's network (`:1482`, the cold path)
   ask `ReadyPorts.take` (`:1014`) first, for the project, the network and the groups the create asked for (sorted;
   none named means the project's default group, matched with a port made after a create that named none). The entry
   leaves the set under the lock before anything else (one taker), then the port is read once (`find_port`) and used
   only when `_changed` (`:1045`) finds nothing: not gone, still the mark with the engine's `device_owner` and this
   host, on that network, in that project, the same groups, bound, not administratively down, with port security, its
   allowed address pairs as made, an IPv4 address. Otherwise the create makes its port with `create_port` as before,
   with no error, and the port goes when it still carries the mark. The owner's own port (`port_id`) never takes or
   makes one. Everything after the port is unchanged (the interface, OVN's install, the switch, the nft transaction,
   the conntrack flush, letting the old port go; `_plug` on the cold path), with the address and MAC of Neutron's
   answer at the take.
3. *Deleted*, when the last sandbox of the project on the network on the host ends (a delete, an expiry, a failed
   create's cleanup, an owner process gone: `_run_cleanup` calls `_ready_released`, `manager.py:897`, then
   `ReadyPorts.release`, `network.py:1069`), and at the agent's start: the garbage collection marks the purge due
   (`purge_started`, `:1193`, called at `:2112`) and hands every port of this host with the mark to `purge_listed`
   (`:1201`, called at `:2122`), which deletes each that no interface here uses on its own; a pass Neutron or Open
   vSwitch did not answer, or with a delete that failed, is tried again from the report loop once a minute
   (`retry`, `:1144`, through `retry_failed_deletes`; `_purge_now`, `:1230`), never while a pass is queued or running
   (`:1171`), until one completes or for an hour (then the next agent start tries again); a pass that starts when the
   purge is no longer due does nothing (`:1238`). Only `ReadyPorts` deletes a port that waits, and every delete of one
   reads it just before and goes only while it carries the mark, the engine's `device_owner` and this host, at the
   revision that read saw (`owned`, `:901`; `_delete_checked`, `:1105`; `Neutron.delete_port_if`, `:472`): the port is
   in the owner's project, who may have taken it over meanwhile, and such a port is left alone. A refusal is followed by
   a new read: changed since, the delete waits; still at that revision (`:1134`), it goes plainly after that read. A
   read or delete that fails, or a port that changed in between, is tried again every minute for an hour (`discard`,
   `:1084`, and `retry`), then by the next agent start's purge.
4. *Timed*: with the option on, `timings.network.ready_port` (true or false) on moves and on cold creates onto an
   owner's network.

**The choices, and why.**

- *The mark is the `device_id`*, `sandredu-ready`; the name only says it to people. Every sweep and cleanup by a VM's
  id finds ports by `device_id` (`_sweep_owner_ports`, `cleanup` without a handle) or by an OVS interface that names
  the VM, so a port whose `device_id` is no sandbox's and which has no interface is found by none of them, and the
  garbage collection hands marked ports to the ready ports' code instead of applying its own rule. A name prefix
  alone would not keep them out: those sweeps do not read names.
- *Bound, not parked*: a ready port has no OVS interface while it waits. The port create is the large part (a bound
  create took 594 ms median on production, the table below; the interface and OVN's install 27.3 and 9.5 ms medians
  in the test VM, section 8). A parked one would keep a customer's port claimed by OVN on the host while it waits
  (its flows, a conntrack zone, and port status changes in Neutron, which section 8 measured slowing other creates'
  port creates), and add a third kind of interface for the start-up garbage collection, `prune_parked` and
  `ports_in_use` to tell apart. Unparked, a move's steps from the interface on are those of a port made for it.
- *A taken port is not renamed*: it keeps its ready name and `device_id` while its sandbox uses it, as a pool port
  keeps its own without renames (`[agent] rename_pool_ports` off, P24), since a rename is one more Neutron call per
  create, the cost this stage removes. Its handle names it for every cleanup, its OVS interface for a cleanup after an
  agent restart, and the start-up purge never deletes a port that an interface here uses. `openstack port list
  --device-id <sandbox>` does not find it.
- *One per (project, network), the first create's groups*: a ready port per (project, network, groups) would add one
  port to the owner's project with every create that asks for groups of its own while one of its sandboxes stays here,
  up to the project's port quota. A create asking for other groups makes its own port; after a take, the next
  answered create's groups get the next ready port.
- *Groups named wait for a second create* (the review's Low 4): with redu's own security group per sandbox, as redu
  makes them today, no create repeats its groups, and a port waiting with the first sandbox's group never served and
  held that group (redu's sweep of it found it in use and tried again) and a port of the quota. So groups a create
  names get a ready port only once the create before it on that network on this host named the same groups; the
  groups asked for are forgotten with the last sandbox of the project there. For redu, turn the option on only
  together with its shared closed group (one group per rule set, `SANDBOX_CLOSED_GROUP_SHARED` as the review names
  it; not in the redu code read here): with its group per create the option makes no ready port at all.
- *The groups the create asked for decide the take*, and the port carries the groups Neutron reported on that
  create's port: with groups named, the same set; with none named, the project's default group, which a later create
  naming none would get from `create_port` as well. No port is ever updated.
- *No ready port without port security* (the review's Low 3): on a network without port security a create that names
  no groups gets a port that filters nothing, and a ready port made like it would still filter nothing after the owner
  turned port security on for the network, where a port made then has port security and the default group. Of the
  review's two ways, the simplest was taken: none is made after a port without port security, none kept when Neutron
  made it without, and none handed out without it (`_ready_groups`, `_keep`, `_changed`). Comparing with the
  network's current setting at the take was the other: one more read on the path, or a cached one up to a minute
  old. What remains is one direction: a ready port made with port security, on a network whose owner turned it off
  since, filters more than a port made then would, never less.
- *Paused and suspended sandboxes count as running* (`AgentManager._runs_on`, `manager.py:875`: a sandbox with a
  network handle here, also one being started). Both keep their namespace, port and owner process (a suspend ends
  only the VM, section 6), so their own port keeps the network from being deleted anyway, and a ready port beside it
  adds no blocking; an idle pause also happens inside the owner process, which the agent does not hear of without
  asking each one.
- *The cold path takes too*: creates a warm VM does not serve (volumes, snapshots, no warm VM of the shape, `[api]
  warm_network_attach` off) save the same port create; it is the same call as the move's, tested on both paths.
- *A make that failed is looked for until a look succeeds* (the review's Low 2): Neutron may commit a create whose
  answer never came, or answer an error after its commit (stage 1's finding 5). Its port is looked for by its name
  (a uuid4: no other port has it) from the report loop once Neutron can no longer commit it (twice `[neutron]
  timeout`, 60 s at least), again a minute after a look that failed, for an hour, and deleted once found
  (`_look_for_lost`, `:997`); no make for that project and network starts meanwhile, so an intermittently slow
  Neutron does not leave one such port per create.
- *Deletes at the revision just read* (the review's Low 5): each delete of a ready port reads it first and is sent with
  `If-Match: revision_number=<what that read saw>`, so that a port its owner changed in between is not deleted with
  it (Neutron then answers 412, and the next read decides again). Production's Neutron honours the header on a port
  delete (**measured** by the coordinating session, 22 Nov 2026 12:57 UTC, a throwaway project removed after, its
  numbers relayed: a delete at revision 1 of a port an update had moved to revision 2 answered 412, at revision 2
  204). A Neutron that ignored the header would delete right after the read, a window of one request. One that
  refused every conditional delete would have kept such ports for ever, so a refusal is followed by a new read, and a
  port still at the revision the delete was sent at (nothing changed in between: revisions only grow) is deleted
  plainly after it, logged once; on production that never happens (its 412 means the revision moved).

**Isolation**, where each invariant is held and its tests (`tests/unit/test_warm_networks_ready.py`). Each test was
run with what it guards broken on purpose, one break at a time, and failed; the file was then put back from the commit
and the tree checked clean (**measured**, RUNLOG 2026-11-22; the counts are the first build's breaks, on c836891, and
the review's, on 3284f97 and 0e41185):

| Invariant | Held by | Tests | Breaks caught |
|---|---|---|---|
| never on the sandbox network | `ReadyPorts.wanted` (no project, or the sandbox network: nothing made or taken); `_prepare` asks only off the shared network; `attach` refuses that network before step 1 | `test_a_ready_port_is_never_made_or_taken_on_the_sandbox_network` | 1 of 1 |
| never handed to another project | the set's key is (project, network); `_changed` reads the port's project in Neutron | `test_a_ready_port_is_never_handed_to_another_project`, `test_a_ready_port_gone_or_changed_when_taken_is_not_used[project]` | 2 of 2 |
| never with other groups (the exact sorted set), never without port security | `take` matches the groups asked for exactly; `_changed` reads the port's groups and port security; `_keep` keeps no port Neutron made with other groups or without port security; `_ready_groups` makes none after a port without it | `test_a_ready_port_is_never_handed_out_with_other_groups` (other, more, an empty list, none), `test_the_groups_match_whatever_their_order`, `..._gone_or_changed_...[groups, port-security]`, `test_a_ready_port_neutron_made_with_other_groups_is_not_kept`, `test_no_ready_port_after_a_port_without_port_security`, `test_a_ready_port_neutron_made_without_port_security_is_not_kept` | 6 of 6 |
| never for a port_id create | `attach` and `_prepare` bind the owner's port without asking `take`; `ready_after` refuses an owner's port, whose handle carries no groups | `test_a_create_on_the_owners_own_port_never_takes_or_makes_a_ready_port` | 2 of 2 (the two refusals of a make broken together: either alone stops it) |
| deleted only by the ready ports' code, only with the mark, the `device_owner` and this host | `owned`, read from Neutron just before each delete and sent at that revision (`_delete_checked`, for `discard` and the purge); the mark is the `device_id`, so no sweep or cleanup by a VM's id finds it; the garbage collection hands marked ports to `purge_listed`, which keeps one an interface here uses and one this run made | `test_the_ready_ports_code_deletes_only_a_port_with_its_mark_owner_and_host`, `test_no_sweep_by_vm_id_or_cleanup_deletes_a_ready_port`, `test_the_agents_start_deletes_every_ready_port_of_its_host_and_none_a_sandbox_uses`, `..._gone_or_changed_...[host, taken-over, owner]`, `test_the_report_loops_purge_never_deletes_a_port_this_run_made_or_one_in_use`, `test_a_ready_ports_delete_is_refused_when_it_changed_after_its_read`, `test_the_purge_reads_each_port_again_before_its_delete`, `test_a_purge_pass_that_runs_after_the_purge_completed_deletes_nothing` | 13 of 13 |
| a moved VM on a ready port gets the same switch, rules and flush as on a new port | the take replaces only `create_port`; steps 2 to 4 unchanged | `test_a_move_takes_the_ready_port_and_moves_onto_it_as_onto_a_new_port` (every command equal to a move onto a new port, names aside; one flush, after the nft transaction) | 2 of 2 |
| a ready port's IP and MAC are what the namespace gets | `take` returns Neutron's answer at the take, never the port as it was made | `test_the_namespace_gets_the_ready_ports_address_and_mac_as_neutron_has_them_now` | 1 of 1 |

The behaviours, each with breaks caught too: made after an answered create with its groups, the mark (and a uuid4 in
its name), bound here, one per (project, network), groups named only once repeated, after the claim and only after a
claim that answered; taken by a move and by a cold create, by one taker; deleted with the last sandbox, a paused or
suspended one still counting, a port made while the last one ended deleted, none made with none left; a port gone or
changed, or one Neutron could not be asked about, not used, and its delete tried again, also when Neutron refuses
every conditional delete; the start-up purge retried until a pass completes, each port on its own, only once Open
vSwitch and Neutron answer, one pass at a time, given up after an hour (never under a pass) with the names it
protects; a failed make's port looked for until a look succeeds, an hour at most, with no make for its key meanwhile;
`ready_port` in the timings; the option off. The first build's 38 breaks were all caught on c836891; on 0e41185 and
on 32144b6, 32 of them still apply and are caught, and the other 6 target code the review replaced (their 4 adapted
breaks are caught, and the review's own cover the other 2); the review's fixes add 19 (on 32144b6, 17 apply as they
were and the other 2, adapted, are caught too), and the review of the fixes 8, all caught. Stage 1's tests pass
unchanged with the option off, and the functional `unshare -rnm` test of the move with it off.

**No new blocking.** A ready port is on a customer's network only while a sandbox of that project has its port on
that network on that host: made only then, deleted with the last one's cleanup, and deleted by a make that ends after
it. That sandbox's own port keeps the network from being deleted already: Neutron refuses, and so does redu's
`portKeepsNetwork`, which counts any `sandredu:` port. The ready port's delete is queued with the last sandbox's own
port delete (both off the delete's path), and a failed one is tried again as theirs is. Ports an earlier run left go
at the agent's start, or from the report loop once Neutron and Open vSwitch answer; one that cannot be deleted for an
hour (its owner made it a trunk's parent, say) is left to the next agent start, and so is the purge. One case adds
time: a make whose
answer never came, and whose port Neutron committed while the last sandbox ended, keeps the network until a look for
it succeeds (from twice `[neutron] timeout` after the failure, once a minute for an hour) or, when every look fails for
that hour, until the agent's next start.

**What it costs.** Each ready port counts against the project's Neutron port quota, holds one address of its subnet
and keeps the groups it carries in use while it waits: a project at its quota can find a create elsewhere refused
while one waits. With redu's own group per sandbox no ready port is made (the guard on named groups above), so none
holds such a group; with redu's shared closed group one ready port holds that shared group, which stays in use anyway
while any sandbox uses it. Neutron's work, per project, network and host: one port create after its first create
that names no groups, or after a create that names the same groups as the one before it, and one delete after its last
sandbox ends; per hit, the next ready port's create off the path in place of the create's own on it; per miss,
nothing.

**What it saves** (**inferred** from the code and the production figures below, not measured). A hit replaces the
bound port create on the path (594 ms median, 797 p90, on production in a quiet hour) with one port read, which does
no address allocation and no OVN northbound transaction and was not timed: about half a second per move or cold
create that hits. A miss costs nothing on the path (no read: no ready port, or other groups asked for). Hits start at
the second create of a project on a network on a host that names no groups, and at the third that names the same
groups (the second makes the port). The earlier estimate here (about 0.23 s) assumed a ready port updated with redu's
group at the claim; this build updates none, so redu's private-network sandboxes, whose group is new with every
create, get no hits at all, and the gain needs creates that repeat their groups (none named, or redu's group per rule
set, section 10). What would settle it: a port read timed on production as the calls below were, then the A-B-A on a
production host with the option on and creates that repeat their groups. How often a create follows another on the
same network while it runs (item 3) is not measured either.

**What the security review of 22 Nov changed** (of 5286dc5..c836891: no high, one medium, four lows; fixed in
3284f97, its tests made sharp again in 0e41185; each fix has regression tests that fail on c836891's code and pass
after it, and breaks of the fix that they catch, **measured**, RUNLOG 2026-11-22):

- *Medium 1, a ready port left by an earlier run never deleted*: the start-up garbage collection's Neutron part was
  one try, run once; any error there (neutron-server restarting, Open vSwitch not answering, one delete failing)
  skipped the rest, and nothing tried again, so a waiting port the last run left kept its network from being
  deleted, a port of the quota and an address until a later start completed. Now the purge is due from the start
  until one pass completes, tried again from the report loop once a minute, each port on its own, never one an
  interface uses or one this run made (by its name: no clocks compared). Tests:
  `test_ready_ports_an_earlier_run_left_go_from_the_report_loop_when_the_start_could_not`,
  `test_the_retried_purge_waits_for_open_vswitch_and_neutron`,
  `test_one_failed_delete_does_not_stop_the_rest_of_the_purge`,
  `test_the_report_loops_purge_never_deletes_a_port_this_run_made_or_one_in_use` (6 breaks caught).
- *Low 2, a failed make looked for once*: one look, right after the commit window, and a new make at the next answered
  create; with an intermittently slow Neutron each create could leave one more port. Now looked for until a look
  succeeds (an hour at most), no make for the key meanwhile. Tests:
  `test_a_failed_make_is_looked_for_until_a_look_succeeds_and_blocks_new_makes_meanwhile`,
  `test_a_failed_makes_look_is_given_up_after_an_hour` (4 breaks caught).
- *Low 3, port security*: the take compared port security with the port's own value when made, and a port made on a
  network without port security could be handed out after the network got it. Now no ready port without port
  security (above). Tests: `test_no_ready_port_after_a_port_without_port_security`,
  `test_a_ready_port_neutron_made_without_port_security_is_not_kept`, `..._gone_or_changed_...[port-security]` (3
  breaks caught).
- *Low 4, groups pinned*: with redu's group per create the ready port was never taken and held the first sandbox's
  group. Now groups named wait for a second create, the option's help text says to turn it on for redu only with its
  shared closed group, and so does this section. Test:
  `test_groups_named_get_a_ready_port_only_once_a_later_create_named_them_too` (2 breaks caught).
- *Low 5, delete races*: deletes read and then deleted with no revision check, the start-up purge trusted the
  listing for its whole loop, and a failed make's port was found by 8 random hex digits. Now every delete is sent at
  the revision read just before it, the purge reads each port again, and the name carries a whole uuid4. Tests:
  `test_a_ready_ports_delete_is_refused_when_it_changed_after_its_read`,
  `test_the_purge_reads_each_port_again_before_its_delete`, and the uuid4 check in
  `test_a_ready_port_is_made_after_a_create_in_the_owners_project_bound_here_with_its_groups` (4 breaks caught).

**What the review of the fixes changed** (of c836891..6d84f62: the five findings closed, one new medium and one new
low; fixed in 32144b6, each fix with regression tests that fail on 6d84f62's code and pass after it, and breaks of the
fix that they catch, **measured**, RUNLOG 2026-11-22):

- *New medium, a stale purge pass*: the report loop queued a pass every minute while the purge was due, with none
  of them checking whether one was queued or whether the purge was still due. A pass that waited behind other port
  work for more than a minute had another queued behind it; once the first completed, the purge was no longer due,
  the names of the ports this run made were forgotten and new ones not kept, and the second took this run's ports for
  an earlier run's: a waiting one, or one a create had taken and not plugged yet (no interface named it, its revision
  unchanged), which on the cold path left a sandbox without network after OVN's 30 s wait. Now a pass does nothing
  unless the purge is due, checked under the lock as it starts (passes run in order on one queue), and no pass is
  queued while one is queued or running. Tests: `test_no_second_purge_pass_is_queued_while_one_is_pending`,
  `test_a_purge_pass_that_runs_after_the_purge_completed_deletes_nothing` (3 breaks caught).
- *New low, no give-up*: a port that could never be deleted kept the purge due for the agent's life, a listing and its
  attempts every minute, and the protected names growing by one per make. Now the purge is given up after an hour
  (logged; the next agent start tries again), never while a pass is queued or running, and the protected names are
  forgotten with it (no pass runs once it is no longer due, so makes after that need none). Tests:
  `test_the_purge_is_given_up_after_an_hour_with_its_protected_names`,
  `test_the_purge_is_never_given_up_under_a_queued_pass` (3 breaks caught).
- *A Neutron that answers 412 to every conditional delete* (the review's question; production does not: measured
  above): before, nothing then looped for ever, but such ports were never deleted: each delete went back to its retry,
  given up after an hour, and the start-up purge stayed due for the agent's life. Now the plain delete after a new read
  at an unchanged revision (above) deletes them at the first try, and every retry is bounded. Test:
  `test_a_neutron_that_refuses_every_conditional_delete_still_gets_ready_ports_deleted` (2 breaks caught: no plain
  delete; a plain delete also of a port that changed, which
  `test_a_ready_ports_delete_is_refused_when_it_changed_after_its_read` catches).

**What it waited for** (the 20 Nov text, kept for its measurement):

1. **The decision on idle ports on customers' networks.** Either ready ports only while a sandbox of that project
   runs on that network on that host (no new blocking of network deletes, fewer hits), or for a while after the last
   one (a delete in that while answers "in use"), or redu learns to delete them before a network's delete
   (`portKeepsNetwork` would have to skip them and delete them first). Taken: the first (above).
2. **A measurement of Neutron's port update against its port create on production**, with a security group change,
   since redu gives every sandbox a new group. If the update costs most of what the create costs, ready ports gain
   little for redu, and the better change is on redu's side (see open items).

   **Measured** (the coordinating session's run, its numbers relayed in this run's brief; its raw output is not in
   this repository): 22 Nov 2026 02:51:59 to 02:52:58 UTC, from a production host to production's Neutron API, a
   temporary project deleted after, n=20 per row (rules n=40), a quiet hour:

   | Call | Median | p90 |
   |---|---|---|
   | port create | 410 ms | 557 ms |
   | port create bound to a host | 594 ms | 797 ms |
   | port update of its security groups | 361 ms | 569 ms |
   | port delete | 250 ms | |
   | security group create | 215 ms | |
   | security group rule create | 161 ms | |
   | security group delete | 210 ms | |

   So an update of a port's groups costs about 61 % of a bound create (361 of 594 ms, medians): ready ports that still
   needed their group set at the claim would take about 0.23 s off a create (594 less 361 ms), not the whole port
   create (**inferred** from the medians). Stage 2 sets no group at the claim instead: it takes a port only when its
   groups are those asked for, so its hits save the bound create less one read, and redu's group per sandbox gives
   none. The larger gain for redu needs the group to be known before the claim, which is redu's side: one group per
   distinct rule set instead of one per sandbox, as AWS Lambda shares one network interface (a Hyperplane ENI) among
   the functions of an account that use the same subnet and security group combination, makes it the first time that
   combination is used, and reclaims unused ones after a function was idle for 14 days (AWS's Lambda guide,
   "Understanding Hyperplane Elastic Network Interfaces", read 2026-11-22:
   https://docs.aws.amazon.com/lambda/latest/dg/foundation-networking.html). A ready port made for its rule set would
   then be taken with no update. That is a decision for the operator (section 10).
3. **Demand per network**: how often a create on a network follows another one on the same network while it runs.
   `creates_since` would need the project; the seam (decision D4) would decide the counts, not a second planner. Not
   measured; stage 2 makes one port per (project, network) and host whatever the demand.

## 10. Open items

- Merge the branch, and separately turn on `[api] warm_network_attach` (the operator times the rollout). Stage 1 is built on
  a7c070c and off by default; the order is agents, then APIs and conductors, then the option (section 5). In the test
  VM (section 8): a gain with quiet between creates (about 0.15 to 0.23 s off a create, 0.22 to 0.34 s off create to
  first command), and back to back moved creates slower than cold ones (1136.6 ms median against 807.0 and 845.8),
  the cause measured there as the test VM's single Neutron API process. Neither the gain nor the back to back case
  is measured on production; the same A-B-A on a production host (both patterns) would show them before the option
  goes on there.
- Stage 2 (section 9): merge `engine/warm-ready-ports` (on stage 1's 5286dc5, local, off by default, the security
  review's medium and four lows fixed), and separately whether to turn `[agent] ready_ports` on, per agent, in any
  order with stage 1's option (it takes effect for cold creates onto an owner's network too). Only worth it where
  creates repeat their security groups (none named, or redu's shared closed group, next item): a hit saves about half
  a second on production (**inferred**: a bound port create there, 594 ms median, less one port read, not timed), a
  miss costs nothing, and each ready port holds a port of the project's quota, an address of its subnet and the groups
  it carries. For redu, turn it on only together with its shared closed group: with its group per create no ready
  port is made at all (groups named wait for a second create that names them too). Before turning it on: a port read
  timed on production, then the A-B-A there with the option on.
- On redu's side, from section 9 item 2: whether redu makes one security group per distinct rule set (shared by the
  sandboxes that ask for it, as AWS Lambda shares an interface per subnet and group combination) instead of one per
  sandbox. Only then would stage 2's ready ports have hits for redu's private-network sandboxes, each saving the bound
  port create less one port read (about half a second, **inferred**, section 9); with a group per sandbox they have
  none.
- Idle cost of warm VMs on this design: none added. Option (b) would cost, per network, template and host, the
  template's booked vCPUs and memory (for example 1 vCPU and 512 MiB each) and a port on the customer's network,
  carried by redu.
- On redu's side (not sandredu's): a sandbox's own group is made right before its create; if redu made the port too
  (with that group) and passed `port_id`, the claim would only bind it. Whether that is worth a change in redu's
  create flow is the operator's call.

## 11. Warm VMs already on a project's network (option (b)), built 2 Dec 2026, off by default

Built on 2 Dec 2026 on branch `engine/warm-preplugged-1202` from main f5b056a, off by default (`[seam]
warm_on_networks`), nothing on production. Approved for that night's engine release,
with a detailed plan to hand the work over (the plan: redu-webservice
`internal/product/WARM_ON_CUSTOMER_NETWORKS_PLAN_2026-12-02.md`). The goal is a create on a project's network as fast
as one on the sandbox network: today such a create is a move (section 5) or a cold build, 1880 ms median against 115
on the sandbox network from inside a sandbox on a test network (**measured** by the speed session, 2 Dec 17:37 UTC,
N=10). Code references are to that branch (**code**).

**What it does.** With `[seam] warm_on_networks` on (conductors, APIs and the default seam read it):

1. *Planned* (`seam/base.py` `network_targets`, used by the default seam and after the remote seam's own targets;
   `ConductorManager._plan_network_warm`): for each project with a live sandbox (running, paused or suspended) on a
   network that is not the sandbox network, and creates there in the last `[seam] warm_window_s` that such a VM could
   serve (no owner's own port, no volumes, not from a snapshot: `db.network_demand`), the template, size and security
   groups it made there most often (the most recent among equals), counting only creates of the template's own size
   and only groups a live sandbox of the project there was made with; `[seam] warm_per_network` VMs in all (2), on
   hosts that are enabled, up, hold the template's engine and report `warm_on_networks`, at most `[seam]
   warm_network_max_per_host` (4) such VMs on a host and `[seam] warm_network_max_per_project` (4) for one project
   over all its networks. A set's VMs stay where they are; the rest go one per host, to the hosts with fewest of that
   set, then fewest in all. The conductor holds the same caps whatever the seam answers,
   never plans one on the sandbox network, and keeps these sets apart from the sandbox network's: their own key
   (`db.net_warm_key`: host, template, size, project, network, groups), counts (`db.warm_network_rows`; `warm_counts`
   leaves them out), pauses after failed builds (`_net_backoff`, per set whatever the host, never published as a host's
   `warm_backoff`; a build's outcome reaches the planning conductor through `net_warm_outcome`, a method conductors from
   before do not have) and demand (a create such a VM served does not grow the sandbox network's sets). The remote seam
   is not sent these sets.
2. *Built* as the sandbox network's warm VMs are, with a row that keeps the network in `network_id`, the project in
   `warm_project_id` and the groups as `db.groups_key` gives them in `warm_groups` (migration 0017), its owner null,
   and `decision.network` naming the groups as a cold create's does. The agent's `_start_vm` makes its port in that
   project (`warm_project_id`, as a cold create uses its owner's) with those groups through `NetworkManager.prepare`:
   a ready port of section 9 when one waits there, else `create_port`; the namespace, rules and OVN's install as for a
   cold create there; the owner process gets the port's subnet as the deny list's exception from its start, and the
   network's MTU. The VM waits running or paused as `[agent] keep_warm_running` says for its template. A mark beside
   it (`preplugged.json` in its work directory: the project and the network) outlives the agent's handle, which lives
   in memory only.
3. *Claimed* (`API._create`): a create on such a network, with no owner's port, volumes or snapshot, first asks
   `db.sandbox_claim_warm(..., preplugged={"network_id", "groups"})`, whose candidate SELECT takes only a row of the
   caller's project on that network with the groups' key (the same index read, `sandboxes_warm_net_idx`); every other
   claim asks `warm_project_id IS NULL`, so it never takes one. Found: the ordinary claim, with `preplugged` (the
   network and groups asked), and no move, no port: the row already has its network, port and address. Not found: the
   path of today (the move with `[api] warm_network_attach`, else cold). The decision says `"preplugged": true`, the
   timings `preplugged` (true or false: tried). Only hosts that report `warm_on_networks` are asked
   (`hoststate.preplug_hosts`).
4. *Handed over* only when the agent agrees (`AgentManager._hand_over`, before its owner process hears of the claim,
   from its network handle alone): a VM whose handle names a project goes only to a claim of that project that either
   asked for it as such, with that network and those groups, or moved it there (`net`); a claim that asked for one gets
   no other VM; a VM whose handle went with an agent restart and that has the mark goes to no claim at all. A move
   (`attach_network`) never takes a VM on a project's network. Refused with `Conflict`: the API deletes the VM and the
   create takes the cold path.
5. *Removed* by the planning pass once its set is not wanted: the project's last live sandbox on the network ended (a
   delete kicks the planning, so within `[conductor] warm_plan_min_gap_s` of that delete's end), no create there in
   the window, the option off (then by the pass that removes warm VMs nobody asked for), its host disabled or no longer
   reporting the capability, more VMs than the set's count, or built from other images or for another range (rebuilt).
   Only VMs no claim took are removed (`_delete_warm`): above a set's count the ready ones, a build at a later pass;
   a set not wanted at all also loses its builds in flight (`only_unclaimed`: its agent ends the build, then destroys
   it), so they do not hold the network until they end. A host that stopped
   reporting keeps its VMs and their rows, as for the sandbox network's sets, so that network stays held by them until
   it reports again or is disabled.

**The four objections of 20 Nov** (section 3, option (b)), and what holds now:

1. *redu's security group per create*: with redu's shared closed group (`SANDBOX_CLOSED_GROUP_SHARED`, redu's side)
   every create of a project names the same group, so the set's groups match. A create naming other groups never
   claims one (the key), and takes the move or the cold path as before.
2. *Idle VMs book capacity*: bounded per set, per host and per project (above), only while the project has a live
   sandbox on the network and creates there, only on hosts that report the capability, and only at the template's own
   size (a project that creates a larger sandbox there gets no set of that size, which would sit outside its quota).
   Each VM books its template's vCPUs, memory and disk in Placement as any warm VM does.
3. *Who pays*: redu, as for every warm VM (never billed until claimed; docs/redu.md section 3).
4. *Network deletion*: a set exists only while the project has a live sandbox on that network, whose own port keeps
   the network from being deleted already, and it is removed after the last one ends (item 5).

**Isolation**, where each property is held and its tests (`tests/unit/test_warm_networks_preplugged.py`). Each test
was run with what it guards broken on purpose, one break at a time, and failed; the file was then put back from the
commit and the tree checked clean (**measured**, RUNLOG 2026-12-02): 33 breaks (18 of the first build, 15 of the
review's fixes below), 33 caught.

| Property | Held by | Tests |
|---|---|---|
| never to another project, never to a create on the sandbox network | the claim's SELECT (`_sb_pick_stmt`: `warm_project_id` equal to the caller's project, or IS NULL for every other claim); the agent's `_hand_over` (the handle's project) | `test_the_sandbox_networks_claim_never_takes_a_vm_on_a_projects_network`, `test_a_preplugged_claim_takes_only_its_project_network_and_groups`, `test_creates_with_other_groups_no_groups_or_another_project_never_take_one`, `test_the_agent_hands_a_vm_on_a_projects_network_only_to_that_project_asking_for_it` |
| only on that network with those groups (the exact sorted set; none named is the default group, an empty list another key) | `db.groups_key`; the SELECT's network and groups; `_hand_over` (the handle's network and `groups_asked`) | as above, and `test_groups_key_tells_none_named_from_an_empty_list_and_ignores_order` |
| an API that did not ask (one from before) gets none, handle or not, and no move takes one | `_hand_over` refuses a claim with neither `preplugged` nor `net` for a VM on a project's network, and any claim of a VM with the mark and no handle; `_move` refuses a handle that names a project | `test_the_agent_hands_...` (the claim refused before its owner process is called), `test_a_claim_the_agent_refuses_deletes_the_vm_and_the_create_goes_cold`, `test_a_vm_built_on_a_projects_network_is_refused_after_its_agent_lost_the_handle`, `test_a_vm_on_a_projects_network_is_never_moved_onto_another` |
| its port is the project's, made as a cold create's | `_start_vm` passes `warm_project_id` to `prepare` with `decision.network` | `test_a_create_on_the_network_claims_a_vm_already_there_with_no_move` |
| never kept past the project's last live sandbox there (plus one planning pass) | `db.network_demand` (live sandboxes only); `_plan_network_warm` trims what is not wanted | `test_network_demand_needs_a_live_sandbox_and_skips_what_no_such_vm_could_serve`, `test_the_sets_go_when_the_projects_last_sandbox_there_ends`, `test_turning_the_option_off_removes_the_sets` |
| never on the sandbox network, never on a host without the capability, within the caps (set, host, project), only at the template's own size | `network_targets` and, whatever the seam answers, `_plan_network_warm`; `db.network_demand` counts only creates of the template's size | `test_network_targets_only_on_enabled_up_capable_hosts_holding_the_engine`, `test_network_targets_cap_per_set_and_per_host_and_keep_vms_where_they_are`, `test_network_targets_hold_a_per_project_cap_and_the_templates_own_size`, `test_the_conductor_holds_the_caps_whatever_the_seam_answers`, `test_the_planner_trims_a_set_above_its_count_and_never_builds_on_a_host_without_the_capability`, `test_network_demand_counts_template_sizes_only_and_groups_a_live_sandbox_there_uses` |
| a port never carries a group the project's live sandboxes there do not use | `db.network_demand` keeps only shapes whose groups a live sandbox there was made with | `test_network_demand_counts_template_sizes_only_and_groups_a_live_sandbox_there_uses` |
| a set nobody wants holds the network no longer than its removal | `_plan_network_warm` removes its builds in flight too (`only_unclaimed`) | `test_a_set_nobody_wants_loses_its_vms_still_being_built` |
| the sandbox network's sets unchanged | separate key, counts and targets (`targets_at_least` never sums the two kinds) | `test_the_counts_keep_the_two_kinds_apart`, `test_a_set_on_a_network_is_never_summed_with_the_sandbox_networks`; the suites of sections 5 and 9 pass unchanged |

**Measured** (RUNLOG 2026-12-02): MariaDB 11.4 (a throwaway container on this PC), migration 0016 to 0017 on a table
of 5000 rows in 0.66 s including the process's start, rows kept, the new index made before the old one went; then 10
concurrent claims on 10 VMs on a project's network took 10 distinct rows, 10 on the sandbox network 10, and 20 at once
(10 of each) 10 and 10, none of the other kind, three runs each, 18 to 55 ms per burst; EXPLAIN of both SELECTs: key
`sandboxes_warm_net_idx`, `Using where; Using index` (key length 885 with all seven parts, 479 with IS NULL). **Not
measured**: the whole path on a cloud. The test VM needs 12 GB free to start and this PC had 6;
the speed test's run from inside a sandbox on a test network after the release is the measurement (the plan,
section 7: every create's decision `preplugged`, the create's p50 within 10 ms of the sandbox network's, the network
deletable within a minute after its sandboxes are gone).

**The caller's checks on the create's path.** A create on a network of the caller's asks Neutron, with the caller's
token, for that network and for each security group named by id (`_check_network`, `_network_request`): about a round
trip each, also when a VM already on the network serves it. `[api] caller_check_cache_s` (0, off by default) keeps the
answers that found the network or group, per project, that long in each API process, never an admin's (Neutron shows
an admin every project's groups) (`_caller_check`; tests
`test_the_callers_network_and_group_checks_are_kept_only_with_the_option_and_only_when_found`,
`test_an_admins_answers_are_never_kept`). What it costs: a network or group the project could use, and that was
deleted, unshared or made unusable since, still passes those checks in that process for up to that long; for one that
is gone the port create on the agent then fails, but for one unshared from the project it succeeds (the agent makes
ports as the service user), as keystonemiddleware keeps a token valid for its cache time. Not timed on production: what one such Neutron read costs there (**inferred**
from section 2's port reads: milliseconds each, more than the 36 ms target allows for).

**A cold create's questions at once, and Neutron's endpoint read at a process's start** (redu's speed plan of 4 Dec
2026, S4). With the answers kept, a create whose kept answer cannot be used (none, or older than
`CALLER_CHECK_STALE_MAX_S`) asked Neutron for its group, then for its network, one after the other: **measured** on
production in run 26, the group 35 to 93 ms (`seam`) and the network 46 to 87 ms (inside `agent_claim_ms`, where
`_direct_wanted` reads it) on each API process's first create. Now `_caller_ask_early` starts every question the
create will read at the top of its checks, with the caller's token, on a small per-process pool (each group named by
id; the network for a member, whose `_check_network` reads it, or when the body asks for the direct endpoint), at most
one per key at a time. Each check still reads its answer where it read it before, in the same order, so the same
refusal comes first (the group's). A refusal or a failure is only the answer of the request that asked it (another
request of the same project asks for itself) and is never kept; a found answer is kept as before. A question still
waiting for a thread is taken back by the request that asked it, which asks at once, so the pool never makes a check
slower. A network not named by an id, the cloud's sandbox network, a caller's own port, and `caller_check_cache_s` 0
ask nothing early. Saved (**inferred** from those parts): the shorter of the two questions per cold create, about 35
to 75 ms (median about 44 to 53). And the process's warm-up (`API.warm_up`, where limits come from Keystone) makes the
checks' adapter and reads Neutron's endpoint from the catalog with the service user (`_caller_neutron_ready`; nothing
is asked of Neutron), so a new process's first check is the caller's GET alone: run 25, the first create in each
process 47 minutes after a release, spent 293 to 363 ms in `seam` against 35 to 93 ms in run 26 (**inferred**: about
200 to 330 ms saved on each process's first private-network create after a restart). Tests:
`tests/unit/test_caller_checks_early.py`.

**A project's kept checks asked again while it is active** (redu's speed plan of 4 Dec 2026, S5). An answer older
than `CALLER_CHECK_STALE_MAX_S` (1 hour) is never served, so a create after a quiet hour asked Neutron on its path
(85 to 180 ms in run 26) although the project's other requests (file writes, commands, pauses, lists) kept reaching
the same process. Now, once the answer of any request of a project is written (`_ThenClose`: the body's `close()`,
which the server calls after the last byte; only for a body held in memory, and the answer's Content-Length kept), the
kept answers of that project and admin flag that are older than `caller_check_cache_s` are asked again with that
request's own token (`_caller_refresh_ahead`, `_caller_renew`), at most once every `CALLER_AHEAD_EVERY_S` (60 s) per
project and admin flag in each process, and never one already being asked. A found answer renews the entry, a refusal
removes it (the next create asks and is refused), a failure leaves it as it was. What it does not change: nothing
older than today's hour is served; no refusal is kept; no token is kept (each question holds the request's context
only until it is answered: no timer and no stored context; analysis K5, which kept a token for a timer, was cut by the
review); a request without a token asks nothing (never the service user's view, security review finding 12); with
`caller_check_cache_s` 0 nothing changes. Its cost: at most one Neutron GET per kept answer per minute per process
while the project is active. Saved (**inferred**, analysis E3): up to the whole 85 to 180 ms on a create that follows
any request of its project in that process within the hour, nothing for an agent whose first call after a quiet hour
is the create itself. Tests: `tests/unit/test_caller_checks_ahead.py` (an answer older than an hour never served, a
refusal never kept, no token kept, its project and admin flag only, once a minute, after the answer is written).
oslo.context itself keeps the last request's context in each worker thread until that thread's next request (measured
in the unit tests); this change keeps nothing beyond that.

**Upgrade order**: agents first (they report `warm_on_networks` and check claims), then APIs and conductors, then the
option. An older API's claim does not leave such VMs out, but an agent of this release refuses it (handle or mark)
and refuses to move one; an older conductor counts them as the sandbox network's warm VMs. So: the option on only once
every process runs this release, and before rolling any of them back, the option off and one planning pass to remove
the sets.

**What it does not do**, and why:

- *No Neutron call at the claim.* The VM's port is in the owner's project, so the owner may change or delete it while
  it waits; the claim hands the VM over with its port as it is then. A port the owner deleted leaves that sandbox
  without network until the owner deletes it.
- *A VM filled before its agent's last start* has no handle (handles live in the agent's memory): its claim is refused
  (the mark) and it is deleted and rebuilt. Its handle is never made again from Neutron (that is only for sandbox
  network VMs, section 5): nothing on the host can show what it was built for.
- *One shape per project and network.* A project that creates two templates there in turn gets a set of the one it
  made most often; the other's creates take the move or the cold path.
- *Refill pace.* A claimed VM's replacement is built after the claim (the claim kicks the planning): about a port
  create, the plug and the restore, less with a ready port of section 9 (`[agent] ready_ports`). Creates that come
  faster than that use the set up and take the move until it is refilled; `[seam] warm_per_network` sets the depth.

**What the security review of 2 Dec 2026 changed** (of 4173e5b and c12d925, an independent read; no way found to break
the isolation properties with every process on this release; two mediums and six lows, all fixed with tests that fail
when the fix is broken, 15 breaks caught; **code**):

- *Finding 1, medium, capacity outside the quota*: the sets took their size from the creates, up to 64 vCPUs and
  256 GiB, and such VMs are never billed and never count against the project's quota; with no cap per project, one
  project with sandboxes on several networks could book Placement full. Now only creates of the template's own size
  count (`db.network_demand(..., sizes)`), the seam and the conductor plan only that size, and `[seam]
  warm_network_max_per_project` (4) caps one project over all its networks.
- *Finding 2, medium, an older API*: an agent that had restarted (no handle) let any claim through, and a move
  (`attach_network`) took a VM on a project's network onto another. Now the fill leaves a mark beside the VM and
  `_hand_over` refuses every claim of a marked VM without a handle, and `_move` refuses a handle that names a project.
- *Finding 3, low*: the cache kept an admin's answer about a group of any project under the admin's project. Never an
  admin's now.
- *Finding 4, low*: a set's port could carry a group unshared from the project since its last create there (the agent
  makes ports as the service user). Now only groups a live sandbox of the project there was made with; the docs say
  plainly that the cache lets an unshared network or group pass for its time.
- *Finding 5, low*: a set nobody wanted kept its builds in flight until they ended (and the network with them). Now
  they go with it (`only_unclaimed`). The groups a set's ports carry are held (Neutron refuses to delete a group in
  use) only while a live sandbox there uses them too, since finding 4's fix.
- *Finding 6, low*: pauses after failed builds were per host, and a set moves between hosts. Now per set.
- *Finding 7, low*: with the option on beside an older conductor, a build's outcome with a seven-part key would have
  broken its publication of pauses. Now such outcomes go through `net_warm_outcome`, which an older conductor does not
  have (it logs the unknown method).
- *Finding 8, low*: the remote seam was sent the projects' network and group ids. Not any more.


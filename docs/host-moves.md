# Moving a sandbox to another host (design note; built 19 Dec 2026)

Status: built on 19 and 20 Dec 2026 (decision D26), over TLS only (decision D28). **Not verified yet**: no move
between two real hosts with Neutron and OVN has run; it was checked on one machine only (unit tests, and
`tools/check_move.py` with real Firecracker between two agents, without a network). Not released. Where the build
differs from the design below:

- The booking: one Placement consumer, the sandbox's own, booked on both hosts while it moves, not a migration
  consumer: the conductor's heal deletes a booking without a row after 300 s (`ROWLESS_GRACE_S`), and leaves a live
  row's alone.
- The new host rewrites the copied owner process configuration's paths to its own, the carried suspend as its
  snapshot (the old host's template snapshot may be another build there, or none).
- A take whose answer did not reach the conductor is still rolled back: the new host keeps a record of the move until
  the conductor settles it, and a discard acts on it.
- A failure answers 409 saying whether it was rolled back; a move that cannot be rolled back stays `moving` for the
  conductor's reconcile (`_resolve_moves`), which finishes or rolls it back after two hours.
- The token: the new host makes it from its own data path key, and the conductor sends the old host only its hash
  (section 7 had it sent to both over RPC). Links are never moved. Both from the review of 19 Dec 2026.
- A second review (of the first one's fixes) found five more and a race: the old host keeps a `.moved-out` record
  for an hour after the release, the reconcile rolls back on `saved` only for the move's own unfinished copy, a take
  tries each key the new host holds (key rotations), and the heal leaves a row a change holds alone.
- A third review (of the second one's fixes) found three medium and two low: the reconcile checks the old host before
  any discard and never rolls back when the new host's row is gone, the new host's discard keeps the same record as
  the release, a discard never removes a copy the host saved itself, `host delete` refuses a moving sandbox's hosts,
  and the report loop finishes stale in-markers and discards cut short (20 Dec 2026).
- Not built: the host action `evacuate` (section 6). Not measured: a move between two hosts with OVN.

Measured with real Firecracker on a PC (`tools/check_move.py`, two agents, no network, 512 MiB, 1.85 GB moved,
three runs on 19 Dec 2026): held 24.0, 40.3 and 31.7 s; save 5.9 to 21.1 s (the PC short of memory), pull 13.3 to
14.6 s, restore 0.45 to 0.82 s; the guest's in-memory counter went on and the event log stayed one chain. Most of the
bytes are the template's root filesystem: linking the new host's own copy when it is the same file would cut them.
Operator steps: `docs/admin/operator-guide.md`, section 3, "Moving a sandbox to another host".

What follows is the design as written before the build.

## 1. Why

- Since D20 a sandbox may have no end. Save and restore (P36) keep it through a planned maintenance of its own host,
  but a sandbox never moves to another host. A host that has to leave for good (a disk or
  memory fault found early, a decommission, work that takes it away for days) ends every sandbox on it today.
- A resize that does not fit its host answers 409; moving it elsewhere is listed as not built
  (`docs/elastic.md:250`).
- Rebalancing: hosts fill unevenly over months of sandboxes without an end (**inferred**: nothing moves them today).

Not covered here: a host that died. Its sandboxes' files are on its own disk (`[DEFAULT] state_path`), so nothing
can be moved from it. That needs the files kept off the host (section 10).

## 2. What a move is made of (all of it exists)

- **Save** (`Shim.save`, `sandredu/shim/core.py:3632`): the VM written to `suspended/` in the sandbox's directory
  (Firecracker's full snapshot memory file and the scratch disk), and what the owner process holds in `saved.json`
  (mode 0600): owner, rules, settings, secrets with their CA's key, SSH host keys, background commands, usage and
  byte counts. Its owner process then ends. It refuses a sandbox with a volume attached. (**code**)
- **Restore** (`Shim.restore_saved`, `sandredu/shim/core.py:3810`; `AgentManager._restore_one`,
  `sandredu/agent/manager.py:1931`): a new owner process takes the sandbox over from those files: running ones run
  again, paused ones stay paused, suspended ones stay suspended, with the same id, port, address and secrets.
  (**code**)
- **The network made again on the same port** (`NetworkManager.replug`, `sandredu/agent/network.py:1772`): the
  namespace, TAP and OVS interface on the sandbox's Neutron port, so the same MAC and address, from the facts read
  at the save (`facts`, `sandredu/agent/network.py:1713`: port id, OVS interface, whether the port is the owner's).
  Today it requires the port to be bound to the same host. (**code**)
- **Bookings**: a suspend unbooks a sandbox's vCPUs and memory and keeps its disk and slot
  (`suspend_allocation`, `sandredu/conductor/manager.py:418`); a wake books them again first and answers 409 when
  the host has no room (`resume_allocation`, `sandredu/conductor/manager.py:645`). (**code**)
- **Which hosts can take a memory snapshot**: only hosts with the same CPU model and flags and engine version
  (`Engine.host_fingerprint`, `sandredu/engines/base.py:541`; checked for user snapshots,
  `sandredu/agent/manager.py:1644`). Each host carries a Placement trait per fingerprint (`fingerprint_trait`,
  `sandredu/placement/client.py:32`). (**code**)
- **The event log** is in the sandbox's own directory (`events.jsonl`, `sandredu/shim/core.py:791`), so it goes with
  the directory and its hash chain goes on unbroken. (**code**; the chain across a move is **inferred**, to be tested)

Only Firecracker suspends (`suspends = True`, `sandredu/engines/firecracker.py:154`; `False` by default,
`sandredu/engines/base.py:479`), so moves are Firecracker only, as save is. (**code**)

## 3. A move, step by step

The conductor runs it, under the sandbox row's take (one change of a sandbox at a time, as resizes and suspends
take it). A is the host the sandbox is on, B the host it goes to.

1. **Pick B**: enabled, not A, the sandbox's engine, the same fingerprint trait as A, room for the sandbox's vCPUs,
   memory and disk (Placement's allocation candidates with the trait required), and an agent that reports the
   `move` capability. An admin may name B; it is checked the same way.
2. **Book B first**: the sandbox's booking on A moves to a consumer named by the move's id, and the sandbox itself is
   booked on B, as Nova books a migration (**inferred** from Nova's migration allocations; to be checked against
   Placement's API). Nothing is double booked, and B's room is held before anything is copied.
3. **The template on B**: B fetches the template's files as for a cold create, if it lacks them. The sandbox's root
   filesystem must be the very file it started with (read-only, linked into `suspended/`): B links its own copy when
   the sha256 matches, else the file is copied with the rest.
4. **Save on A** (reason `move`): from here the sandbox is paused until B wakes it. Measured for a suspend of 1 GiB:
   1.6 to 11.7 s, the slow ones with the host short of memory (test VM, 18 Nov 2026).
5. **Copy A to B**: the sandbox's directory (`suspended/`, `saved.json`, `events.jsonl` and its index, the agent's
   save record), holes skipped, each file's sha256 checked on B. B pulls from A over the agents' data path with a
   one-time token (section 7).
6. **The port to B**: B's agent rebinds the sandbox's Neutron port to B (`binding:host_id`), then replugs it as after
   a reboot. Floating IP and security groups stay on the port. (**inferred**: OVN moves the port's binding when
   B's OVS interface claims it, as for any port bound to a new chassis; to be measured, with the gateway check.)
7. **Restore on B** (`restore_saved`): running runs, paused stays paused, suspended stays suspended. The conductor
   writes the row's host as B, deletes the move's consumer on A, and A removes its copy and its namespace (the port
   is not deleted: it is B's now).
8. **Failure before B's restore**: the port goes back to A, A restores the sandbox from its own files (as a restore
   with `force` does after a maintenance that did not happen), B's copy goes, the booking moves back. A deletes its
   files only after the row names B.

Recorded in the sandbox's event log: `sandbox.moving` and `sandbox.moved` (or `sandbox.move_failed`), with how long it
was paused and the bytes copied, and no host names (members read the log; P29 and P30 keep hosts to admins).

## 4. What a move keeps and what it ends

- **Keeps**: id, port, MAC, address, floating IP, security groups, the VM's memory (its processes and open files)
  and disk, rules, settings, secrets, SSH host keys, idle pause, the bandwidth cap, egress rules, usage counts and
  the event log.
- **Ends**, as a save ends them today (`Shim.save`'s docstring): terminals and SSH sessions; the collection of
  background commands' output (status `lost`; the commands go on in the guest); direct pause and resume leases (the
  front service asks again). Open TCP connections through the egress proxy end, since the proxy runs in the owner
  process on A (**inferred**; to be measured).
- **Refused** (409, nothing changed): a sandbox with a volume attached (save refuses it), one being resized or
  changing a volume, one on an engine that cannot suspend, and any sandbox when no host fits.

## 5. Downtime

The sandbox is paused for the save, the copy, the replug and the restore. Measured parts (test VM, 18 Nov
2026): a suspend of 1 GiB 1.6 to 11.7 s, a wake 0.31 to 0.37 s. The copy is the memory file plus the used
blocks of the scratch disk: about 1 s per GiB at 10 Gbit/s, 9 s at 1 Gbit/s (**inferred**). Not measured: a whole
move. Later, not in the first build: copying the scratch disk ahead while the sandbox runs, or Cloud Hypervisor's
live migration (it supports it; this engine configures none, `docs/engines.md:52`).

## 6. API

- `POST /v1/sandboxes/{id}/action` `{"action": "move"}` or `{"action": "move", "host": "node2"}`: admin only (policy
  `sandredu:sandbox:move`, default `role:admin` as for `sandredu:host:update`). 202, the sandbox with status
  `moving`; the end shows in its status and events. 409 for the refusals of section 4.
- `POST /v1/hosts/{name}/action` `{"action": "evacuate", "parallel": 2}`: every sandbox off a disabled host, at most
  `parallel` at a time (1 to 4), as save needs the host disabled first. 202; `GET /v1/hosts/{name}` shows what is
  left and why any sandbox was refused.
- While a sandbox moves, its calls answer 503 with code `moving` (try again), as a save answers `saved` today.
- CLI: `openstack sandbox move <id> [--host <name>]` and `openstack sandbox host evacuate <name>`.

## 7. Security

- **Who copies**: B pulls from A with a one-time token the conductor gives both over RPC, for this sandbox's files
  and this move only, valid until the move ends or 15 minutes. The per-host keys stay as they are: no agent can sign
  a request another agent accepts (`SECURITY.md`, issue #11).
- **Secrets on the wire and on B's disk**: the memory file holds whatever the sandbox holds, and `saved.json` holds
  its secrets and their CA's key. D21 allows those on the host's own disk during a maintenance. A move also puts them
  on the wire and on B's disk until B's restore removes `saved.json`; allowed over TLS only (decision D28).
- **Plain data path**: proposed: a move is refused unless the data path uses TLS (Kolla's backend TLS, or
  `[data_path] cert_file`): decided so (decision D28).
- **Integrity**: every file's sha256, sent by A, checked by B before the restore; a mismatch fails the move and A
  restores the sandbox.

## 8. Upgrades

The API, the conductors and both agents need the release, and a move needs the owner process on A to know `save`
(every one started since P36 does). The conductor starts a move only to and from agents that report `move`. Nothing
changes for sandboxes nobody moves.

## 9. Tests and measurements planned

- Unit: each step's failure leaves the sandbox running on A with one booking; the token's scope and expiry; the
  Placement swap; the API and the CLI.
- In the test VM (it needs 12 GB available on this PC): two agents (`scripts/vm/second-agent.sh`), a real move with
  Firecracker of a running, a paused and a suspended sandbox; the downtime for 512 MiB, 1 GiB and 2 GiB; the event
  log's chain checked whole across the move; open connections in and out.
- On a live cloud: one test sandbox moved between two of its hosts, at its operator's choice.

## 10. Not in this design

- A host that died: its files are on its own disk. Moving them needs them kept off the host (snapshots and
  suspended sandboxes in Ceph or Swift): item 7 of the list of 19 Dec 2026, not decided.
- Live migration without a pause, and volumes (save refuses them; a move would need Cinder's attachment moved).

## 11. Decided

- A move carries a sandbox's memory and secrets to its new host over the agents' data path with TLS only, and a
  move over a plain data path is refused (decision D28). The token is the new host's to make from its own key.
- Who may move a sandbox: admins only by default (policy `sandredu:sandbox:move`, `role:admin`).

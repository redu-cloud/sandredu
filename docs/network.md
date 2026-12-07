# Network: Neutron and OVN port flow for a sandbox

Refs pinned in `docs/upstream-refs.md`. Labels: **code**, **measured**, **inferred**.

## The constraint

Speed rule (P1, P5): the network must be ready before the claim. A claim resumes a paused, already-restored microVM; it
must not wait for Neutron, OVN or the guest to reconfigure anything. Clones of one snapshot all wake up with the same
guest MAC and IP (the snapshot froze them), so per-clone identity must live outside the guest.

## Facts from the code

N1. **Binding needs an OVN chassis on the bind host, nothing Nova-specific.** The OVN mechanism driver binds a port
when `binding:host_id` names a host with a live OVN controller agent; vif type is `ovs` for normal vNICs, and
`vif_details` carry the integration bridge name and datapath type. code:
`neutron@stable/2026.2:neutron/plugins/ml2/drivers/ovn/mech_driver/mech_driver.py:1226` (`bind_port`), `:1303` and
`:1308` (refuse without a live chassis for the host), `:1392` and `:1403` (`VIF_TYPE_OVS`, `set_binding`). Same
code at `neutron@unmaintained/2025.1:...:1139/1144/1212/1222` and `neutron@master:...:1333/1338/1406/1417`. The bind
host comes from `binding:host_id` for normal vNICs: `neutron@stable/2026.2:neutron/common/ovn/utils.py:1479`
(`determine_bind_host`).

N2. **OVN pins the logical port to that chassis** with the `requested-chassis` option, so only that host's
ovn-controller will claim it. code: `neutron@stable/2026.2:neutron/plugins/ml2/drivers/ovn/mech_driver/ovsdb/ovn_client.py:575`.

N3. **The local plug is one OVS row.** os-vif (what Nova uses) adds the device to `br-int` with
`external_ids: iface-id=<neutron port id>, iface-status=active, attached-mac=<mac>, vm-uuid=<instance uuid>`.
ovn-controller matches `iface-id` to the logical port and installs the flows. code:
`os-vif@stable/2026.2:vif_plug_ovs/ovsdb/ovsdb_lib.py:166` (`create_ovs_vif_port`), `:209-212` (external ids).
Nothing in this requires Nova: sandredu-agent writes the same row.

N4. **Port goes ACTIVE when OVN reports it up**: the driver completes the L2 provisioning block in
`set_port_status_up`. code: `.../mech_driver.py:1453`, `:1462-1466`. Nova's `network-vif-plugged` event is sent only
for `compute:*` device owners (`neutron@stable/2026.2:neutron/notifiers/nova.py:44`, `:106`), so a sandredu port
(`device_owner: sandredu:sandbox`) triggers no Nova traffic (code).

N5. **Port security follows the port's MAC and fixed IPs** (`Logical_Switch_Port.port_security`). code:
`.../ovn_client.py:423` (`_get_port_options`), `:498-506`. So the packets that leave the sandbox toward OVN must carry
the Neutron port's MAC and IP, not the snapshot's.

N6. **Firecracker 1.17 can rename a clone's TAP and vsock socket at restore**: `PUT /snapshot/load` takes
`network_overrides: [{iface_id, host_dev_name}]` and `vsock_override: {uds_path}`; `clock_realtime: true` advances
kvmclock by the wall time since the snapshot (x86_64). code:
`firecracker@v1.17.0:src/firecracker/swagger/firecracker.yaml:1697-1726` (overrides), `:1727-1790`
(`SnapshotLoadParams`). Firecracker's own clone guide still recommends a network namespace per clone plus NAT for
the "same guest IP" problem, and calls itself "just an example". code:
`firecracker@v1.17.0:docs/snapshotting/network-for-clones.md`.

## Design (proposal P8)

One network namespace per sandbox, prepared before the claim. Names use `<id11>`, the first 11 hex digits of the
sandbox id without dashes: netns `sbx-<id11>`, OVS internal port `sb<id11>` (an interface name has at most 15
characters; code: `sandredu/agent/network.py:518-520`).

```
 guest eth0 169.254.0.2/30 (same in every clone, set in the template)
   |  virtio-net
 TAP "tap0" in netns sbx-<id11>, 169.254.0.1/30  <- Firecracker opens it (jailer --netns, or setns before exec)
   |  netns sbx-<id11>: nftables DNAT/SNAT between 169.254.0.2 and the Neutron port IP;
   |  every guest TCP connection except DNS redirected to the shim's egress proxy (P2: stamped into the event log)
 OVS internal port "sb<id11>" moved into netns sbx-<id11>, MAC = Neutron port MAC, IP = port fixed IP,
   default route via the subnet gateway
   |  br-int, external_ids iface-id=<port id>, attached-mac=<mac>, vm-uuid=<sandbox id>, iface-status=active
 ovn-controller claims the logical port (requested-chassis = this host), installs flows
```

Why this shape:
- The guest never changes MAC or IP, so one template snapshot serves every network and every tenant, and the claim
  touches nothing on the network (P1).
- Port security (N5) sees the real port MAC and IP because they live on the OVS internal port, not in the guest.
- Every byte in and out passes the sandbox's netns, where the shim's proxy and rules sit (P2). This is the "one place
  that sees everything" for the network crossing.
- It is Firecracker's documented clone pattern (N6) with the host-side veth replaced by an OVS internal port bound to
  a Neutron port, so OVN does the routing, security groups and floating IPs as for any VM port.

Egress through the owner process (built, measured 2026-11-07 01:30): nft in the namespace redirects every guest TCP
connection except DNS to the owner process's proxy (`sandredu/shim/egress.py`), which reads the original destination
(SO_ORIGINAL_DST) and the TLS SNI or HTTP Host, stamps `net egress.connect` into the event log, runs the rules
(deny closes the connection, `kill` destroys the sandbox), connects upstream from inside the namespace and records
`egress.close` with byte counts. Since 2026-11-07 09:04 nothing else leaves (security review finding 3): a forward
filter with `policy drop` in each namespace lets out only DNS to the subnet's resolver and replies; guest UDP and ICMP
used to be routed out unlogged and past the rules. `[agent] egress_non_tcp = all` restores that routing. The name a
connection claims (SNI, Host) is checked with the same resolver: the proxy connects to an address the name has (the
requested one when it is among them, else the first, recording `dst_ip_requested`), and a name the resolver does not
know is kept as `host_claimed` with `host` empty, so a rule that allows a name cannot be passed with a forged one.
measured (RUNLOG 09:02 and 09:04): before, UDP to 1.1.1.1:53 was answered, ping worked, and SNI `pypi.org` sent to
1.1.1.1 was logged as host `pypi.org`; after, UDP and ping got nothing, HTTPS to pypi.org still answered 200, and the
forged connection went to pypi.org's own address 151.101.0.223.

Limits per sandbox (`sandredu/shim/egress.py`, security review finding 5; unit tests `tests/unit/test_egress_limits.py`):
at most 256 connections open at once and 50 new ones a second (a burst of ten seconds' worth); a connection with no
bytes either way for an hour is closed; connections to the proxy's own port, loopback, unspecified, multicast and
link-local addresses are refused (to its own port it would connect to itself again and again; link-local includes
the cloud's metadata service at 169.254.169.254, a usual target of request forgery, and the sandbox's own
169.254.0.x addresses), except DNS over TCP to the sandbox's resolver. Refused connections are closed at once and
counted in `net egress.refused` records, at most one a minute.

Port lifecycle (sandredu-agent, host side):

1. **Warm-up (off the critical path)**: the policy seam (P6) says how many warm sandboxes to hold per (template,
   network). For each, the agent creates the Neutron port (`POST /v2.0/ports`, `device_owner: sandredu:sandbox`,
   `binding:host_id: <this host>`, `device_id: <future sandbox id>`, project = sandredu's service project for the
   default sandbox network, or the tenant's project for tenant networks), builds the netns, plugs the OVS port (N3),
   waits for `ovn-installed` on the OVS interface (ovn-controller sets it once flows are in; measured in the VM,
   RUNLOG 2026-11-07 01:04), restores the snapshot with `network_overrides` pointing at the netns TAP, and pauses the
   VM. A pool port that Neutron no longer has (asked after 2 s without `ovn-installed`) is unplugged and replaced
   by a new port (RUNLOG 2026-11-07 13:26).
2. **Claim (critical path)**: resume. Nothing else on the network.
3. **Delete**: unplug, delete the netns, then for a port of the default sandbox network put it back into the
   host's port pool when the pool has room (`[agent] port_recycle`, on by default: renamed to a pool port with
   `PUT /v2.0/ports/<id>`), else `DELETE /v2.0/ports/<id>`. When the agent knows the port (it always does,
   except for sandboxes it started before a restart, whose port it looks up and deletes on the delete's path), both
   run off the delete's path, in order per port after any rename still queued for it (`OrderedWork`,
   `sandredu/agent/network.py`). Returned ports may take the pool to twice `[agent] port_pool_size`, and above its
   size the pool is not refilled, so the next warm fills reuse them.
   Under the 2025.1 soak a new port cost 1.27 s median when the pool was empty (RUNLOG 2026-11-07 12:10); with the
   pool held at its size, a returned port nearly always found it full, and the Neutron delete took 303 ms median of
   a 340 ms agent destroy (RUNLOG 2026-11-07 13:06). The next sandbox on the host may get the same address.
4. **Parked interfaces** (`[agent] park_pool_ports`, off by default, since 2026-11-07): the OVS internal port is
   made in the host's network namespace and moved into the sandbox's, and the host's namespace sees that move as a
   device removal. Nova's libvirt 10.0 (Kolla's Ubuntu Noble `nova_libvirt`) starts an `mdevctl` thread for every
   such removal; under sandbox churn they piled up to the container's process limit and libvirtd could no longer
   fork (measured: RUNLOG 2026-11-07 21:29 and 21:47, issue #19). With the option on, a port that goes back into
   the pool keeps its interface, named after the port (`sp` and 12 hex of the port id): down, its addresses
   flushed, moved into the namespace `sbpark`, and unbound from OVN while it waits (`iface-id` and `ovn-installed`
   removed, the port's id kept in `external_ids:sandredu-port`). The next sandbox that takes the port from the
   pool binds the interface again, labels first, and moves it from `sbpark` into its own new namespace; the
   interface keeps its ofport and forwards, and moves between two namespaces that are not the host's raise no
   device event in the host's namespace (measured on a bridge of its own: RUNLOG 2026-11-07 22:20). Unbound,
   because ovn-controller flushes a port's conntrack zone when it releases it and when it assigns one (code:
   ovn@v26.03.0 `controller/ct-zone.c:484-527`, `ct-zone.h:52`): a port that stayed bound kept its zone, and the
   next sandbox on that address could have got replies to the last one's connections through the security
   group. A rebound port waits for `ovn-installed` again, so a port deleted meanwhile shows as dead and is
   replaced. Sandboxes still start from a new namespace each (neighbour entries, conntrack, nftables and routes
   are per namespace); what the interface keeps is its MAC, which belongs to the same Neutron port. A port the pool deletes takes its parked interface along; at
   agent start parked interfaces whose port the pool does not hold go, and all of them when the option is off.
5. **Pool ports without renames** (`[agent] rename_pool_ports = false`, the default since proposal P24; `true` keeps
   the renames; since 2026-11-08): a pool port taken by a sandbox is renamed to it in Neutron (name, `device_owner`, `device_id`)
   and renamed back when it returns, two `PUT /v2.0/ports/<id>` per sandbox, and a returned port joins the pool
   only once Neutron answered the second. Under churn every port call waits behind the others: on 2026.2 the cold
   creates' port step (`port_create_ms`) was 2900.6 ms median in the soak, and only 140 of 679 of them found a pool
   port (measured: RUNLOG
   2026-11-07 23:10, issue #20). With the option off a recycled port costs Neutron no call: a cold create on an
   empty pool makes its port as a pool port, the sandbox keeps the pool's name and owner, and a returned port
   goes back into the pool as soon as OVN has released its conntrack zone. ovn-controller keeps a port's zone as
   the key `ct-zone-<port id>` in the integration bridge's `external_ids` (measured in the VM, OVN 26.03.0,
   2026-11-08) and deletes it only after Open vSwitch answered the barrier sent after the zone's flush (code:
   ovn@v26.03.0 `controller/ofctrl.c:743-751` and `2778-2781`, `controller/ct-zone.c:319-331`). OVN 25.03.1, in
   the 2025.1 images (measured), does every step the same way: the release queues the flush, the flush goes out
   with a barrier, the barrier's reply lets the key go, and a reconnect sends unanswered flushes again (code:
   ovn@v25.03.1 `controller/ct-zone.c:475-494`, `305-308` and `320-323`, `controller/ofctrl.c:2748-2756`,
   `2961-2966`, `751-760` and `816-823`; each of those functions is the same in 26.03.0, compared with `diff`; not
   checked live on 2025.1). The agent looks at those keys every 20 ms while ports wait, and deletes a port whose zone stays 10 s. With renames, the rename
   between a port's return and its next sandbox gave OVN that time; without them an unbind and a rebind could
   fall into one ovn-controller pass, which releases no zone and flushes nothing. The agent finds a sandbox's port
   through its OVS interface (`external_ids:iface-id`) when it has no handle, and its start-up garbage
   collection never deletes a port an interface uses. `openstack port list --device-id <sandbox>` finds nothing
   for such ports. Measured on 2026.2 (A-B-A, 15 minutes per arm at two clients, RUNLOG 2026-11-08 09:21): with
   renames 134 of 504 and 127 of 481 cold creates found a pool port, cold creates 3528.2 and 3510.4 ms median;
   without them 1349 of 1349, 490.2 ms, 3.1 times as many cycles, and in each arm the zone check found every
   port's entries gone once its zone key was (`tools/check_zone_flush.py`). From the review of the option (RUNLOG 2026-11-08): a cleanup without a handle reads the
   interfaces with a checked call before removing any, keeps the ports they named until those are deleted (a
   retry after a failure still knows them), and never deletes a port another interface on the host carries (a
   leftover row could name a port the pool had since given to the next sandbox; this held for the default
   too); at agent start a pool port whose zone OVN still has waits for its release like a returned one
   (ovn-controller restores a zone from its key, unflushed, if it was down across the restart); a start that
   fails after taking its port unplugs and deletes it; and without renames a port OVN never marked installed
   is deleted at the end, not recycled.
6. **Gateway check** (`[agent] gateway_check_s`, 2 s by default, since 2026-11-15): `ovn-installed` did not prove
   that a port carries traffic. On the coordinating session's Kolla 2026.1 cloud one recycled pool port gave every
   sandbox that got it no egress (2 of 10 sandboxes, the same port both times; 4 other pool ports worked every
   time) while Neutron showed it ACTIVE, OVN's northbound up and its southbound bound to the host; in the sandbox's
   namespace the gateway's neighbour entry was FAILED, although ovn-controller had the port bound to the sandbox's
   interface, the only one carrying its id, and marked it installed (measured there, reported 2026-11-15; the cause
   inside OVN is not traced, RUNLOG 2026-11-15 00:15). So once OVN marked a port on the default sandbox network
   installed, the agent sends an ARP request for the subnet's gateway from the port's interface inside the
   sandbox's namespace (a raw socket made by a thread that enters the namespace) and waits for the answer, asking
   again after 50, 100, 200 and then every 400 ms. OVN's flows on the host answer it, so it needs the port's
   binding to this interface, its flows and its port security to be right, and nothing beyond the host (**code**
   for the reasoning; not measured under OVN: the time it adds is recorded as `gateway_ms` in the create's network
   timings). The mechanism is measured against a Linux kernel that answers ARP over a veth pair, in namespaces of
   the test's own (`tests/functional/test_gateway_check_netns.py`, RUNLOG 2026-11-15): an answer in 14.7 to
   31.1 ms (thread, namespace entry, socket and the reply), no answer reported after 0.51 to 0.52 s for a 0.5 s
   timeout, and the calling thread's namespace unchanged.
   A pool port without an answer is unplugged and deleted, and the sandbox gets a new port, as for a pool port
   Neutron no longer has. A new port without an answer is used anyway with a warning and is not recycled. Once
   two ports in a row got no answer, the gateway or the host's OVN is taken to be silent: the port at hand is used
   (replacing it would only cost Neutron calls), not recycled, and the check rests on that network for a minute;
   an answer resets the count. One silent new port does not rest it, so recycled pool ports stay checked (review
   of the check, RUNLOG 2026-11-15). The check runs only where a Neutron port holds the gateway's address (a
   router interface; looked up once a minute, a gateway nobody holds logged once), so a network without a router,
   or whose gateway is outside Neutron, is not checked. The warnings name the OVS interfaces on the host that carry
   the port's id: with two, ovn-controller binds the port to the newest on an incremental pass and to the first in
   the bridge's order on a full recompute, and marks only that interface installed (code: ovn@v26.03.0
   `controller/binding.c:2190-2207`, `2489-2498` and `1018-1032`). So a pool port that OVN did not mark installed
   within 30 s while another interface here carries its id is replaced as well; alone, it is kept with the warning
   as before (a slow or stopped ovn-controller would only make a new port wait 30 s more).
   The likely cause of that dead port is in Neutron: bug 2162974 (https://bugs.launchpad.net/neutron/+bug/2162974,
   fix released upstream 2026-10-29). After an upgrade to 2026.1, Neutron's maintenance task can make a second
   northbound `Logical_Switch` named `neutron-<network id>` for a network made before Neutron used the network's id
   as its switch's row id; the twin has no router port and no metadata port, and new ports land on either switch,
   about half on each (the bug's text, read 2026-11-15). On the coordinating session's cloud (Neutron 28.0.3.dev50,
   quay.io's 2026.1 image) each of the 3 networks made on 2025.1 had such a twin, 4 of 8 new ports traced were on
   it, and a port there has no gateway to answer its ARP: the symptom above (measured there, reported 2026-11-15).
   Not proven for that port itself, which was deleted at 00:55 UTC before its switch was checked (**inferred**).
   Neutron 2026.2 (29.0.1.dev50 there) has the fix but keeps the twins it finds; once they were removed, 10 of 10
   sandboxes had egress and no port was left after the churn (measured there). On 2026.1 with twins the check is
   no fix: it replaces a pool port on a twin, but the new port lands on a twin about half the time, and per the bug
   a port delete that picks the wrong twin leaves the switch port behind. Remove the twins (the course repository's
   `kolla/KOLLA.md`, step 13, block 8) and run 2026.2's Neutron before sandboxes run there.

Every port on the default sandbox network belongs to the sandredu service project and carries `[neutron]
security_groups`, whichever path made it (warm fill, pool, cold create). Before 2026-11-07 a cold create made its
port in the owner's project, whose default security group lets that project's sandboxes reach each other (found
reading the code; `NetworkManager.prepare`; unit test `test_cold_creates_on_the_shared_network_use_sandredus_project`).

Networks:
- **Default sandbox network** (operator-created, shared, owned by the sandredu service project) with a router to the
  external network: internet egress through OVN SNAT, every flow also seen by the shim's proxy. Warm pools live here.
- **Tenant network attach** (optional, at create): the port is created in the tenant's project on the tenant's
  network. If the seam keeps warm sandboxes for that network, the claim stays a resume; if not, the create pays for
  port creation and OVN binding (measured: cold path, RUNLOG 2026-11-07 01:15; a port pool takes port creation off
  it, P15).
- Floating IPs and security groups are plain Neutron features on the port.

MTU: the sandbox network in the VM has MTU 1442 (measured: Neutron's `mtu` of the Geneve network). The agent reads
the network's `mtu` from Neutron, sets it on the TAP and the OVS port in the namespace, and the owner process writes
it into the guest (`/sys/class/net/eth0/mtu`, through the guest agent's `write_file`) at warm fill, so the template's
1500 never reaches the wire (measured: guests report 1442, RUNLOG 02:59; 12.8 to 15.0 ms at warm fill, off the
critical path). The MSS clamp in the namespace stays as a second guard for TCP.

## What is refused (2026-11-12)

The design above needs ML2/OVN. A cloud on ML2/OVS or Linux bridge used to deploy, then every port waited 30 s for
`ovn-installed` and security groups were not proven to apply (ML2/OVS), or every sandbox start failed (Linux bridge);
read in code, not run. Now:

- The Kolla precheck refuses a `neutron_plugin_agent` other than `ovn`. The agent refuses to start on a host whose
  Open vSwitch has no `external_ids:ovn-remote` (ovn-controller is not configured: not an OVN chassis), whose chassis
  name (`external_ids:hostname`) is not its `[DEFAULT] host`, or that has no `br-int` (code:
  `NetworkManager.host_problems`).
- A port gets an address on the network's first IPv4 subnet only (`fixed_ips` with that subnet), and the agent uses
  the port's IPv4 address: the namespace's NAT rules are IPv4. A network without an IPv4 subnet is refused when the
  agent starts and at every port (code: `Neutron.create_port`, `ipv4_fixed_ip`). On a dual-stack network the sandbox
  has no IPv6 address. The agent keeps the subnet it found for a minute, but not an answer without one: each port
  asks Neutron again (code: `Neutron.ipv4_subnet`). It used to keep that answer a minute too, and one such answer,
  4 s after Neutron's server restarted, refused every create on the host for that minute (RUNLOG 2026-11-13,
  21:29:26; the empty answer is inferred from the code path, as Neutron logs no requests).
- A port Neutron could not bind (`binding:vif_type` `binding_failed` or `unbound`) is deleted and refused at once
  with a message that names the host on its second line, which the logs and admins' `fault_details` carry and
  members do not read (P30). It used to be plugged, wait 30 s for `ovn-installed` and leave the sandbox without a
  network (code: `Neutron.create_port`).

**Measured** in the test VM on 2026-11-12 (RUNLOG; `docs/measurements/vm_unsupported_*`): the host check finds nothing
on the deployed OVN cloud and names a missing bridge and a chassis of another name; the agent refuses to start with
exit 2; a port bound to a host without a chassis is refused and deleted; a dual-stack network with its IPv6 subnet
first gives the port only its IPv4 address; an IPv6-only network is refused; the precheck refuses
`neutron_plugin_agent: openvswitch`.

## The platform's deny list (2026-11-21)

A sandbox's egress reaches whatever its network's router reaches, the cloud's internal ranges included (redu's
ROADMAP: sandboxes could reach internal addresses); the proxy refused only loopback, link-local (the metadata service)
and multicast. `[agent] egress_deny_cidrs` (Kolla: `sandredu_egress_deny_cidrs`, empty by default) lists IPv4 networks
every sandbox's egress proxy refuses (code: `EgressProxy._platform_denied`, `sandredu/shim/egress.py`):

- before the sandbox's own rules, so no rule of its owner lets a connection through to them, and again for the
  address a name the guest sent (TLS SNI, HTTP Host) resolves to, as for link-local addresses;
- never within the subnet of the sandbox's own port (its attached network: the cloud's sandbox network, or the owner's
  network it was created on), so a range that covers a customer's private network still lets the sandbox reach its
  neighbours there (their security groups decide what they accept);
- counted, not logged per connection: the event log's `egress.refused` (one note a minute) has `reason: platform`, the
  first address refused and `refused.platform`; the note's counts carry `platform` only when a list is set.

Built in, whatever the list holds (release review of 2026-11-21): the host itself is never a destination. Besides
loopback, 0.0.0.0, multicast and link-local addresses, the proxy refuses every address of the host, public ones
included: the LOCAL routes of the owner process's own network namespace, which is the host's (`/proc/self/net/fib_trie`,
read when the proxy starts and again at most every 30 s; `EgressProxy._on_host`), never within the exception for the
sandbox's own subnet, and also when a name the guest sent resolves to one. Counted as `reason: local`. Before this, an
address of the host outside the list (a public one, or any with an empty list) was connected (measured in the unit
tests: `tests/unit/test_egress_host.py`, which failed before the fix). Loopback was and is the sandbox namespace's own:
the proxy's upstream sockets are made by threads that entered that namespace (`EgressProxy._run`).

The agent refuses to start with an entry that is not an IPv4 network with its host bits zero (a typo would leave a range
open), or with a list and `egress_proxy` off (`hostcheck.config_problems`). IPv6 ranges (`fc00::/7`, `fe80::/10`) do not
belong in it: every sandbox namespace drops all forwarded IPv6 in either `egress_non_tcp` mode (`table ip6
sandredu_v6`, since the release review of 2026-11-21; before, with `all`, only the namespace's IPv6 forwarding setting
stood in the way, which a host with `net.core.devconf_inherit_init_net` 1 or 3 passes on), and the proxy is IPv4 only. Not covered: UDP and ICMP when
`egress_non_tcp = all` (with the default, `dns`, only DNS to the subnet's resolver leaves besides TCP), and a guest's
DNS queries themselves (they go to the subnet's resolver by NAT, not through the proxy). The list is read when an owner
process starts: warm VMs built before a change keep the list they were built with until they are claimed and end.
Which ranges a cloud lists is its operator's call (its control plane, storage and management networks, and floating
ranges whose addresses must not be reached from inside); the cloud's sandbox network is every warm VM's own subnet and
is never covered. Unit tests: `tests/unit/test_egress_deny.py`; not run on a cloud.

### The host's own address and port pairs a sandbox may reach all the same (2026-11-27)

A cloud may serve a public entry point on a host's own address: on redu's production, a reverse proxy on
one host's public address (ports 80 and 443) takes every `*.redu.cloud` name, the API's and customers' sites
among them. A sandbox placed on that host reached none of them: the proxy refused the address as the host's own
(measured there, 27 Nov 2026: `egress.refused` with `reason: local`, port 443; sandboxes on
the other hosts reached it). `[agent] egress_host_allow` (Kolla: `sandredu_agent_egress_host_allow`, empty by default)
lists `ADDRESS:PORT` pairs (IPv4) of the host's own addresses that sandboxes may reach all the same
(code: `EgressProxy._local`, `sandredu/shim/egress.py`):

- an exact address and port: the host's other ports on that address (SSH, the agent's data path, the API, an admin
  page) and its other addresses stay refused, counted as `reason: local`;
- an address the list names is the cloud's entry point on every host: its other ports are refused also where it is
  not the host's own (without this, a sandbox on another host reached every port of that address);
- in both checks, the address the guest connected to and the address a name it sent resolves to (by the port it
  connected to);
- loopback, link-local, multicast and unspecified addresses and the proxy's own port are refused whatever the list
  says; the platform's deny list and the sandbox's own rules still apply after the host check.

The agent refuses to start with an entry that is not an IPv4 `ADDRESS:PORT` (port 1 to 65535), one it could never let
through (loopback, link-local, multicast, unspecified, the proxy's own port), or a list with `egress_proxy` off
(`hostcheck.config_problems`). Like the deny list, it is read when an owner process starts: sandboxes and warm VMs
started before a change keep the list they started with (replace the warm VMs, or wait for them to be claimed, for
the change to reach new sandboxes at once), and a removed entry stays allowed for them, open connections included,
until they end; an owner process started by a `sandredu_vmm` from before this release does not read the key (fail
closed: the address stays refused).

What a sandbox gains by reaching the entry point that an internet client does not, is decided by what the entry point
sees and trusts (not checked here, from its review): the connection leaves the sandbox's namespace from its fixed
address and goes through the router's SNAT (or its floating IP) and the provider network; if the entry point receives
it from a private address and trusts those (`X-Real-IP` taken from private ranges, access lists by
address), a sandbox could pass for a trusted client. Check it on a cloud before relying on the list: from a sandbox,
`curl -H 'X-Real-IP: 203.0.113.99' https://<a name the entry point serves>/` and read the client address in the entry
point's access log. The other hosts' own public addresses are not covered by this list: from one host, a sandbox
reaches the others' public addresses on every port unless `egress_deny_cidrs` names them (as `/32`s). For an entry
point at 192.0.2.20: `["192.0.2.20:443", "192.0.2.20:80"]` on every host (on the hosts where it is not their own address,
its ports other than 80 and 443 become refused). Unit tests: `tests/unit/test_egress_host_allow.py`; not run on a
cloud.

## The two kinds of sandbox network (2026-11-12)

| | The cloud's sandbox network (the default) | A network of the owner's (`network_id` at create) |
|---|---|---|
| The port belongs to | sandredu's service project | the owner's project |
| Security groups | `[neutron] security_groups` (Kolla: `sandredu-sandboxes`, egress rules only): sandboxes cannot reach each other, not even within a project; required, the agent refuses to start without it | `security_groups` at create, else the project's default group (code: neutron@stable/2026.2 `neutron/db/securitygroups_db.py:1239-1250`): with Neutron's default rules the project's sandboxes and VMs in that group reach each other |
| The owner's own port (`port_id` at create) | no | yes: its fixed IP, MAC, groups and what else Neutron puts on a port (QoS, allowed address pairs, DNS name) |
| Floating IPs and port changes | no, the port is not the owner's | yes, through Neutron on the sandbox's `port_id`, or `POST /v1/sandboxes/{id}/floating_ip` (decision D14), which sandredu deletes with the sandbox, or, asked with `keep_on_delete`, detaches and leaves in the owner's project. A suspended sandbox keeps its port, its TAP device and its floating IP. Traffic that reaches it wakes it when idle pause had put it to sleep (its owner process holds the TAP while it is suspended and gives the guest the first packets after the wake, [wake-on-traffic.md](wake-on-traffic.md)); otherwise it is refused (ICMP host unreachable after about 3 s, measured) and an exec or a file call wakes it |
| Create | warm path (a booted VM is claimed), port pool | cold path: a boot and a new or bound port |

Code: `_network_request` and `_check_network` in `sandredu/api/app.py` check `network_id`, `security_groups` and
`port_id` as the caller (Neutron answers with the caller's token, so what the caller could not use looks missing);
the conductor keeps the request in the sandbox row's `decision`, and the agent reads it there
(`NetworkManager.prepare`).

**The owner's port** is used the way Nova uses a server's given port: bound to the agent's host with `device_owner`
`sandredu:user-port` and `device_id` the sandbox id, and released (unbound, `device_owner` and `device_id` cleared)
when the sandbox goes. It is never deleted: not when the sandbox is deleted, not when its start fails, not by a
cleanup after an agent restart (its OVS interface carries `external_ids:sandredu-user-port`), and the garbage
collection at agent start releases those of sandboxes that are gone (code: `Neutron.bind_user_port`,
`release_user_port`, `NetworkManager.cleanup`, `garbage_collect`).

**What passes between sandboxes where the groups let it** (code: `sandredu/agent/network.py`, `_plug`; the egress
proxy, `sandredu/shim/egress.py`): every TCP connection the guest opens goes through the owner process's egress proxy,
which logs it and applies the sandbox's rules; the proxy refuses only loopback, link-local (the metadata service),
multicast and broadcast addresses, so private addresses are reached. UDP and ICMP from the guest are dropped except
DNS to the subnet's resolver (`[agent] egress_non_tcp = dns`, the default; `all` lets them out unlogged). Traffic to
the guest, of any protocol, is passed to it; the security groups decide what arrives.

**Measured** in the test VM on 2026-11-12 (RUNLOG; `docs/measurements/vm_netint_*`,
`tools/check_network_integration.py`, Firecracker): on a network of the project's, two sandboxes with the project's
default group reached each other over TCP, two with an egress-only group chosen at create did not; a sandbox on the
project's own port had that port's fixed IP, a floating IP on the port reached the sandbox's server from outside, and
after the delete the port was still there, unbound, with its IP; the cloud's sandbox network still isolated sandboxes;
the agent and the Kolla precheck refused an empty sandbox security group.

## What sandredu touches in Neutron and OVN

| Item | Kind | Where |
|---|---|---|
| Port create, bind, delete through the Neutron API | API use, no upstream change | `sandredu/agent/network.py` |
| OVS row with `iface-id` on `br-int` | same contract as os-vif (N3) | `sandredu/agent/network.py` |
| `device_owner: sandredu:sandbox` | convention, no change | Neutron accepts any string; Nova is not notified (N4) |
| `device_owner: sandredu:pool` | convention, no change | pool ports, and with `[agent] rename_pool_ports = false` every port on the default sandbox network |
| `external_ids:ct-zone-<port>` of `br-int` | read only | `NetworkManager.zones_released` (OVN's conntrack zones) |
| Ports holding the gateway's address (`GET /v2.0/ports?fixed_ips=ip_address=<gateway>`) and an ARP request for it from each new sandbox's port | API read; one frame from the sandbox's namespace | `NetworkManager._gateway_check_due`, `gateway_answers` (`[agent] gateway_check_s`) |
| Policy for `create_port:binding:host_id` | the sandredu service user needs the `service` or `admin` role, as Nova does | `docs/keystone.md` |
| Neutron quota for ports | ports count against the owning project | default network ports count against sandredu's service project |

No Neutron or OVN code changes are required (code: N1 to N5). Upstream nice-to-have: none found yet.

## Differences 2025.1 vs 2026.2 vs master (network area)

- The binding and port-option code paths cited above exist in all three refs (line numbers differ; to be listed in
  `docs/build-map.md` once each is checked at 2025.1).
- Kolla 2026.2 images exist for `neutron-ovn-agent` and `neutron-metadata-agent` but not `neutron-ovn-metadata-agent`
  (measured on quay.io, `RUNLOG.md` 23:51); the role-level change is described in `docs/kolla.md`.

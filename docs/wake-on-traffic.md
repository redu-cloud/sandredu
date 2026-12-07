# Waking a suspended sandbox on inbound traffic (23 Nov 2026)

Asked for on 23 Nov 2026: last night's
lifecycle lane noted, from the docs, that once the engine suspends an auto-slept sandbox (`[agent] idle_suspend_s`),
traffic to its public address no longer wakes it. Inbound traffic to a public port should wake a suspended sandbox the
way it wakes an idle-paused one and, if possible, its first request should be held rather than refused.

## What happens today

**measured**, unit stack (RUNLOG 2026-11-23 13:57; the unit stack has no network, so the TAP's packet counter that
`Shim._tap_rx_from_host` reads was simulated):

- an idle-paused sandbox (`idle_pause_s` 1) ran again 0.201 s after one simulated packet (`vm.resumed`, reason
  `auto: inbound packet`);
- the same sandbox, then suspended by the idle suspend, saw 30 simulated packets over 3 s: the counter was not read
  once, nothing woke it; an exec woke it (0.016 s on the fake engine, reason `exec`).

**measured**, the real kernel (RUNLOG 2026-11-23 13:53; Linux 7.0.0-43 in a user and network namespace of the script's
own, no root on the host: tap0 at 169.254.0.1/30 with sandredu's `nft_rules`, and a second TAP standing in for the
port's OVS interface, which the script wrote a TCP SYN into):

- TAP held by a process (a running or paused VM: the VMM holds it): the namespace sent an ARP request for 169.254.0.2,
  then the SYN with its destination rewritten to 169.254.0.2:8080; tap0's transmit counter went from 0 to 5.
- TAP held by nobody (a suspended sandbox: its VM process, the TAP's only holder, ended): tap0 had no carrier
  (`NO-CARRIER`, state `DOWN`); its transmit counter did not move (dropped: +7), the neighbour entry for 169.254.0.2
  went `FAILED`, and 3.1 s after the SYN the namespace sent the client an ICMP "host unreachable" (type 3, code 1) from
  the port's address. A Linux client in `SYN_SENT` gives up on that at once: measured with a real client in
  `tests/functional/test_traffic_wake_netns.py` (RUNLOG 2026-11-23 14:08), its connect failed with `EHOSTUNREACH`
  after 3.08 s. So today a suspended sandbox refuses a new connection after about 3 s.

Why (code): the idle loop reads tap0's transmit counter every 0.2 s only while the sandbox is idle-paused
(`Shim._idle_loop`); a suspend ends the VM process and clears the idle-paused flag (`Shim._suspend_now`), and with
nobody holding the TAP nothing reaches it anyway.

## Design

1. **The owner process holds the TAP while suspended.** Only for a sandbox that idle pause put to sleep: paused by the
   idle loop, then suspended by the idle suspend (`ConductorManager.idle_suspend`, reason `idle`). A pause or a
   suspend its owner asked for (API, CLI), also its owner's suspend or pause of an idle-paused VM (the pause hardens
   it: `Shim.pause`, R0 of redu's speed plan of 4 Dec 2026), or a rule's pause stays
   until its owner resumes it or sends a command, as a pause does today (`Shim.pause`: "a pause someone asked for
   (API or rule) is not an idle pause"); and its owner turning idle pause off (the action `idle_pause` with 0) while
   it is suspended lets go of the TAP. After the suspend, a thread of the owner process enters the sandbox's
   namespace, opens `/dev/net/tun`, attaches tap0 (`IFF_TAP | IFF_NO_PI`) and turns the TAP's offloads off: the
   carrier is on again, and what the namespace's kernel sends to the guest comes to this thread, every frame finished
   (`sandredu/shim/traffic.py`, `TrafficWatch`). The VMM sets its offloads again when it attaches the TAP at the
   restore (code: Firecracker v1.17.0 `src/vmm/src/device_manager/persist.rs:444-449` activates a restored device,
   `src/vmm/src/devices/virtio/net/device.rs:1063-1066` sets them).
   - ARP requests for 169.254.0.2 are answered with the guest's MAC (`06:00:a9:fe:00:02`, the same in every clone),
     so the kernel sends the IPv4 packets.
   - IPv4 frames are held, at most 64 frames and 256 KiB. The first one asks for a wake.
   - IPv6 and other frames are ignored: the namespace's kernel sends IPv6 frames of its own when the link comes up
     (3 measured), which must not wake anything.
   - So is what the owner process's egress proxy sends on the guest's own connections (a server's late answer, the
     proxy closing an idle connection after 300 s or an hour): those connections are known when the TAP is taken
     (`EgressProxy.guest_flows`; a suspended guest opens no new ones), their frames are neither held nor a reason to
     wake, and the namespace's TCP sends them again once the guest runs. Replies to the guest's own UDP and ICMP
     (`[agent] egress_non_tcp = all`) still wake it.
   - Once the hold is full, or a wake was asked for and the hold no longer takes frames, the thread stops reading: the
     kernel queues what comes in the TAP's own queue and drops the rest, as it would without the thread.
2. **The wake request.** The owner process writes `<sandboxes dir>/.wake/<id>` and logs `vm.wake_requested` (protocol
   and destination port of the first packet). The agent looks in that directory every 0.25 s (it holds only the
   requests waiting, so the look costs nothing however many sandboxes and archived event logs the host has), asks the
   owner process whether it still waits (a request it no longer waits on is removed), and casts `traffic_wake` to the
   conductor, signed as its reports are with `kind: traffic_wake`, at most once every 10 s for a sandbox and at most
   2 a second for the host (bursts of 10; the rest wait for a later look).
3. **The conductor wakes it as the API's wake does** (`API._wake`): the owner process must say it is suspended and
   asked; then the row's take, its vCPUs and memory booked again on its host (no room: it stays suspended, logged), the
   owner process's resume with reason `inbound traffic` only while the traffic still waits there (checked under its
   lock: a command may have woken it since, or its owner suspended it again; then the booking is given back), and the
   status `running`. An answer that never came is settled by asking the owner process, as the API does.
4. **The first request is held, not refused.** The owner process's wake from disk lets go of the TAP right before the
   restore (the VMM attaches it again) and, once the VM runs, sends the held frames into the TAP through a packet
   socket in the namespace: the guest gets the first request as it came, without waiting for the client to send it
   again. What arrives between letting go and the restore waits in the namespace's neighbour queue (the kernel keeps it
   up to about 3 s) and goes out once the guest answers ARP.
5. **No answer.** A wake that has not come 20 s after it was asked for (no room on the host, the conductor down): the
   owner process lets go of the TAP (held frames dropped, the file removed, `vm.wake_unanswered`) and holds it again 60
   s later. Meanwhile new connections are refused as today. A restore that fails does the same. The 20 s timer starts
   before anything else the request does, so a full disk cannot leave the TAP held.
6. `[agent] wake_suspended_on_traffic` (default true), read by each owner process as it starts: off, new owner
   processes do not hold their TAP. The agent hands on requests whatever the option says, so owner processes started
   while it was on keep waking on traffic until they end.

## Measured

`tests/functional/test_traffic_wake_netns.py` (RUNLOG 2026-11-23 14:08): the owner process's own `TrafficWatch` and
`replay` on real namespaces (a user namespace of the test's own), with sandredu's `nft_rules`, a real TCP client
outside and a real guest TCP stack behind a process that plays the VMM (it holds tap0 and moves frames to the guest's
own TAP; it lets go of tap0 for the suspend and holds it again for the restore):

- running: the client connected and read the server's answer;
- suspended, nobody holding tap0 (today): `EHOSTUNREACH` after 3.08 s (14:08) and 4.11 s (14:37);
- suspended, tap0 held: the kernel's own IPv6 frames when the link came up (2 to 4 in the first second) asked for
  nothing; the client's SYN asked for a wake at once (one ARP answered, one IPv4 frame held). With a wake 0.3 s after
  the request (standing in for the agent's scan and the conductor), the client connected and read the answer after
  0.49 s (14:08) and, once the VMM's stand-in set Firecracker's offloads and vnet header, 0.416 s (14:37); without
  sending the held frame, after 1.04 and 1.05 s (its own second SYN, which Linux sends after 1 s);
- since the review (14:37): data the egress proxy's stand-in wrote on the guest's own redirected connection while the
  sandbox was suspended came to the hold as 4 frames (the segment and its resends), none held, no wake; and the
  first frame was handed on in the host's namespace.

Unit stack (`tests/unit/test_traffic_wake.py`, the hold faked): the agent's scan, the conductor's checks, booking and
status, the order (TAP let go, restore, held frames sent), no room, a failed restore, a delete, a command that wakes it
first, a pause or suspend its owner asked for, and the option off.

Not measured: a real Firecracker VM (its restore attaching the TAP the owner process let go of), a cloud's conductor
and Placement round trip, OVN and a floating IP in front.

## What it costs and what it is open to

- Two threads (one reads the TAP in the sandbox's namespace, one hands the first frame on in the host's, so that no
  timer or socket of the owner process is ever made in the sandbox's namespace) and one open TAP per suspended
  sandbox that idle pause put to sleep, in its owner process; the agent's look into `.wake` every 0.25 s.
- What the thread reads is traffic that the sandbox's security groups let in, already routed and translated by the
  namespace's kernel: frames the kernel builds, whose IPv4 payload comes from outside. The thread reads the Ethernet
  type, the ARP fields and the IPv4 header (protocol, header length, destination port) at fixed offsets after length
  checks, and keeps the frames as bytes. It writes only ARP answers into the TAP and, after a restore, the frames it
  held. It opens no socket on the host's network.
- Anyone who can reach a public port can wake a sandbox put to sleep this way, as they can wake an idle-paused one
  today: the owner pays for the time it runs, and the woken sandbox takes back the host's room its suspend had freed
  (other sandboxes' wakes and creates there can get 409 meanwhile). One wake at a time per sandbox, a request at most
  every 10 s, 60 s without a request after one that went unanswered, and at most 2 wakes a second handed on per
  host.

## Not covered

- Engines that cannot suspend (only Firecracker suspends).
- A sandbox whose host has no room for its vCPUs and memory when the traffic comes: its first packets are held 20 s,
  then refused as today; the next ones after 60 s ask again.
- A client that gives up before the wake (a wake from disk took 0.31 to 0.37 s for a command in the test VM,
  RUNLOG 2026-11-18; the conductor's round trip comes on top).
- An owner process from before this release (sandboxes created before the rollout) never holds its TAP.

## Security review (2026-11-23, of 0c97781)

An adversarial review (one subagent, told to refute the change's safety; its scratch tests in the session's
scratchpad, not committed) found no way from one tenant to another's sandbox, frames or files: the parsing reads fixed
offsets after length checks, a flood of 3000 datagrams was read up to the hold (64 frames) and then left to the
kernel's queue (0.022 s of CPU over 2.9 s, 14.1 MiB at most, measured), ARP answers carry nothing of the host's, the
replay socket receives nothing and sends only into the sandbox's own TAP, the TAP is let go before the restore, and
the conductor wakes only a sandbox of the asking host whose owner process asked. It found:

1. Medium: its owner's suspend of an idle-paused sandbox still woke on traffic (any scanner's packet woke it again
   and again), and turning idle pause off while suspended left it waking for good. Fixed: only the idle suspend
   (reason `idle`) of a VM idle pause paused holds the TAP; turning idle pause off lets go of it.
2. Low to medium: the namespace's own traffic woke it (the egress proxy's late data or idle close on the guest's own
   connections). Fixed: those connections are handed to the hold and their frames wake nothing (measured in the
   functional test: 4 such frames read, none held, no wake).
3. Low: held frames could carry checksums the kernel left to the guest (the TAP keeps the offloads its VMM set), and
   the replay sent them without saying so, so the guest dropped them. Fixed: the hold turns the TAP's offloads off.
   The functional test's VMM now sets Firecracker's offloads and vnet header; with the fix the first request was
   answered after 0.416 s, with that one line removed after 1.047 s (the client's own second SYN: the replayed one was
   dropped), which fails the test (RUNLOG 2026-11-23 14:38).
4. Low: a request could outlive its hold (written after a slow letting go), and a failing event log write left the TAP
   held with no fallback. Fixed: the request is written under the lock letting go takes, the 20 s timer starts first,
   and the agent removes a request whose owner process no longer waits.
5. Low: the conductor read the owner process's state before taking the row, so a stale request could wake a sandbox
   its owner had suspended again meanwhile. Fixed: the resume checks under the owner process's lock that the traffic
   still waits, and the conductor gives the booking back when it does not.
6. Low (cost): no limit per host on the wakes outsiders can cause. Fixed in part: at most 2 a second handed on per
   host (bursts of 10). Left: the capacity a wake takes back, and the control plane's work for a sandbox whose host
   has no room (about two tries every 80 s), as reported.
7. Hardening: timers were made in the sandbox's namespace (now the first frame is handed on by a thread in the host's
   namespace, measured); a request signed for a traffic wake was also a valid idle suspend and the reverse (now each
   names its kind); turning the option off left owner processes asking nobody (already changed in 044d545: the agent
   serves requests whatever the option says).

Each fix has a regression test that fails on the code before it (10 in `tests/unit/test_traffic_wake.py` against a
`git archive` of 56246b0: "10 failed, 12 passed"; the checksum one in the functional test, as above). Not reviewed a
second time: the fixes are small and each is pinned by a test that fails without it.

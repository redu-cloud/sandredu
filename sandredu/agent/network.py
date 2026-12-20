"""Per-sandbox network: a network namespace with the VM's TAP and an OVN-bound OVS port (docs/network.md, P8).

    guest 169.254.0.2 --tap0 (169.254.0.1, netns sbx-*)-- nft DNAT/SNAT -- OVS internal port (port MAC/IP) -- br-int

Everything here runs as root on the host (the sandredu-agent container in Kolla is privileged). Prepared during
warm-up, so the claim does nothing on the network.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import os
import platform
import queue
import re
import socket
import struct
import subprocess
import threading
import time
import uuid
import zlib
from typing import Any, Callable, Optional

from keystoneauth1 import loading as ks_loading
from oslo_log import log as logging

from sandredu.common import exception
from sandredu.conf import CONF

LOG = logging.getLogger(__name__)
GUEST_IP = "169.254.0.2"
TAP_IP = "169.254.0.1"
TAP = "tap0"
# tap0's MAC, the same in every namespace (each sandbox has its own, so they never meet), as the guest's own is the same
# in every clone (engines/firecracker.py GUEST_NET). A guest restored from a user snapshot or forked keeps its neighbour
# entry for 169.254.0.1 from the sandbox it was taken of: with a random MAC per namespace that entry pointed nowhere,
# and the new sandbox's DNS and egress were lost until it went stale (measured 2026-11-18 in the test VM: the first
# two lookups timed out at 20 s each in every sandbox made from a snapshot, then answered in milliseconds)
TAP_MAC = "06:00:a9:fe:00:01"
# with [agent] park_pool_ports: where pool ports' OVS interfaces wait between sandboxes (down, no addresses). Not a
# "sbx-" name, which the start-up garbage collection removes when no live sandbox has it
PARK_NS = "sbpark"
PARKED = "parked"          # external_ids:vm-uuid of a parked interface
# with [agent] rename_pool_ports off: how long a returned port may wait for OVN to release its conntrack zone before
# it is deleted instead of reused, and how often the zones are looked at meanwhile
ZONE_WAIT_S = 10.0
ZONE_POLL_S = 0.02
# [agent] gateway_check_s: the ARP request for the gateway goes out again after these gaps (doubling), and once two
# ports in a row got no answer, the check rests this long on that network (the gateway, not a port, is silent then)
ETH_P_ARP = 0x0806
NETNS_DIR = "/run/netns"     # where `ip netns add` keeps a namespace's handle
ARP_FIRST_GAP_S = 0.05
ARP_MAX_GAP_S = 0.4
GATEWAY_SILENT_S = 60.0


def tap_owner_args() -> list[str]:
    """A VMM that opens the TAP after dropping root (Firecracker under the jailer, Cloud Hypervisor unprivileged)
    needs the TAP to belong to its uid/gid; a root VMM can open it either way."""
    c = CONF.firecracker
    if c.use_jailer or CONF.cloud_hypervisor.unprivileged or CONF.qemu.unprivileged:
        return ["user", str(c.jailer_uid), "group", str(c.jailer_gid)]
    return []


def sh(*cmd: str, check: bool = True, input: Optional[str] = None) -> str:
    r = subprocess.run(list(cmd), capture_output=True, text=True, input=input)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {r.returncode} {r.stderr.strip()[:400]}")
    return r.stdout.strip()


def _ip_batch(netns: str, commands: list[str]) -> None:
    """Run several `ip` commands in one process inside `netns` (iproute2's -batch; the first failure stops it and
    fails the call, as single commands did). Checked in the VM with iproute2 6.1.0, 2026-11-07."""
    sh("ip", "-n", netns, "-batch", "-", input="\n".join(commands) + "\n")


def garp_frame(ip: str, mac: str) -> bytes:
    """A gratuitous ARP for `ip` at `mac`: an ARP request for that address from it, to the broadcast address, padded to
    Ethernet's 60 bytes."""
    import socket
    import struct

    m = bytes.fromhex(mac.replace(":", ""))
    a = socket.inet_aton(ip)
    if len(m) != 6:
        raise ValueError(f"not a MAC address: {mac!r}")
    frame = b"\xff" * 6 + m + struct.pack("!H", 0x0806) + struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1) + m + a + b"\x00" * 6 + a
    return frame + b"\x00" * (60 - len(frame))


def announce(netns: str, dev: str, ip: str, mac: str, count: int = 2, gap_s: float = 0.05) -> "threading.Thread":
    """Says on the network that `ip` is now at `mac` (gratuitous ARP from `dev` inside the namespace `netns`), from a
    thread of its own that enters the namespace, so the caller never waits. Peers that still hold another MAC for that
    address (a sandbox deleted moments before had it) update their entry at once, instead of sending to the old MAC
    until Linux gives up on it: measured on a live cloud, 3 Dec 2026 09:46 UTC, 3 of 38 new sandboxes could not be
    reached from a peer for seconds, each on an address another sandbox had left 1 to 22 s before. A failure is
    logged by its type only; nothing else depends on it."""
    import socket

    def run() -> None:
        try:
            fd = os.open(f"/run/netns/{netns}", os.O_RDONLY)
            try:
                os.setns(fd, os.CLONE_NEWNET)
            finally:
                os.close(fd)
            frame = garp_frame(ip, mac)
            s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
            try:
                s.bind((dev, 0))
                for i in range(count):
                    s.send(frame)
                    if i + 1 < count:
                        time.sleep(gap_s)
            finally:
                s.close()
        except Exception as e:  # noqa: BLE001 - a lost announcement leaves peers as they were before it existed
            LOG.debug("announcing %s on %s in %s failed: %s", ip, dev, netns, type(e).__name__)

    t = threading.Thread(target=run, daemon=True, name=f"announce-{netns}")
    t.start()
    return t


def nft_rules(ovs_port: str, ip: str, dns: Optional[str], direct_port: int = 0, own_cidr: Optional[str] = None) -> list[str]:
    """The namespace's nft tables for a sandbox whose port's interface is `ovs_port` with address `ip`, and whose
    subnet's resolver is `dns`: NAT between the guest and that address, DNS to the resolver, the egress proxy's
    redirect, the egress filter and the MSS clamp. The one place they are made: `_plug` writes them into a new
    namespace, and `attach` replaces a warm VM's tables with them in one transaction (docs/warm-networks.md).

    `direct_port` ([agent] direct_port, docs/direct.md): TCP to that port of the port's address is not passed to the
    guest but delivered in the namespace, where the owner process's direct command endpoint listens (from the claim
    on, for a sandbox on a network of its owner's); before a claim nothing listens there and the connection is
    refused. 0: every connection to the address goes to the guest, as before.

    With `direct_port` and `own_cidr` (the port's subnet): the guest's TCP to that port of another address of its own
    subnet (another sandbox's direct endpoint on the owner's network) is forwarded by the kernel, not redirected to the
    egress proxy: a new connection through the proxy cost 5 to 9 ms and every command through it a relay each way
    (measured on a live cloud, 3 Dec 2026 01:0x UTC). Only that port, only that subnet; the endpoint still demands its
    token, and the guest's TCP to its own address on that port is dropped (it reached its own endpoint only through the
    proxy, which refuses it). Such connections are not in the egress log, nor under the sandbox's egress rules; the
    endpoint logs every command with the client's address (docs/direct.md)."""
    rules = [
        "table ip sandredu {",
        " chain pre { type nat hook prerouting priority -100;",
    ]
    if direct_port:
        rules.append(f"  iifname \"{ovs_port}\" ip daddr {ip} tcp dport {int(direct_port)} accept")
    rules.append(f"  iifname \"{ovs_port}\" ip daddr {ip} dnat to {GUEST_IP}")
    if dns:
        rules.append(f"  iifname \"{TAP}\" ip daddr {TAP_IP} udp dport 53 dnat to {dns}")
        rules.append(f"  iifname \"{TAP}\" ip daddr {TAP_IP} tcp dport 53 dnat to {dns}")
    peer_direct = bool(direct_port and own_cidr and CONF.agent.egress_proxy)
    if peer_direct:
        # another sandbox's direct endpoint on this subnet: forwarded, not proxied (docstring)
        rules.append(f"  iifname \"{TAP}\" ip daddr {own_cidr} tcp dport {int(direct_port)} accept")
    if CONF.agent.egress_proxy:
        # every other TCP connection from the guest goes through the owner process's proxy (event log, rules)
        rules.append(f"  iifname \"{TAP}\" meta l4proto tcp redirect to :{CONF.agent.egress_port}")
    rules += [" }",
              " chain post { type nat hook postrouting priority 100;",
              f"  oifname \"{ovs_port}\" ip saddr {GUEST_IP} snat to {ip}",
              # the owner process's own DNS queries leave from TAP_IP (the address they were sent to is local);
              # without this their answers could not come back (measured 2026-11-07 09:04 UTC)
              f"  oifname \"{ovs_port}\" ip saddr {TAP_IP} snat to {ip}",
              " }"]
    if dns:
        # the owner process's proxy checks the names the guest claims (TLS SNI, HTTP Host) with the same resolver
        rules += [" chain out { type nat hook output priority -100;",
                  f"  ip daddr {TAP_IP} udp dport 53 dnat to {dns}",
                  f"  ip daddr {TAP_IP} tcp dport 53 dnat to {dns}",
                  " }"]
    rules += ["}"]
    if CONF.agent.egress_proxy and CONF.agent.egress_non_tcp == "dns":
        # Guest TCP goes to the proxy (local, not forwarded). Of the rest only DNS to the subnet's resolver and
        # replies leave: UDP and ICMP were routed out unlogged and past the rules (security review, finding 3).
        # Traffic to the guest is forwarded; Neutron security groups decide what may arrive.
        rules += ["table inet sandredu_filter {",
                  " chain forward { type filter hook forward priority filter; policy drop;",
                  "  ct state established,related accept",
                  f"  iifname \"{ovs_port}\" oifname \"{TAP}\" accept"]
        if dns:
            rules += [f"  iifname \"{TAP}\" ip daddr {dns} udp dport 53 accept",
                      f"  iifname \"{TAP}\" ip daddr {dns} tcp dport 53 accept"]
        if peer_direct:
            rules.append(f"  iifname \"{TAP}\" oifname \"{ovs_port}\" ip daddr {own_cidr} tcp dport {int(direct_port)} accept")
        rules += [" }"]
        if peer_direct:
            # the guest never reaches its own endpoint (it did only through the proxy, which refuses it)
            rules += [" chain input { type filter hook input priority filter;",
                      f"  iifname \"{TAP}\" tcp dport {int(direct_port)} drop",
                      " }"]
        rules += ["}"]
    # Clamp TCP MSS to the route MTU: the guest keeps the template's MTU 1500 while Geneve networks are
    # ~1442, and without the clamp large TLS records are dropped (measured: HTTPS hung until this rule).
    rules += ["table inet sandredu_mss {",
              " chain forward { type filter hook forward priority mangle;",
              "  tcp flags syn tcp option maxseg size set rt mtu",
              " }", "}"]
    # Sandboxes have IPv4 only: the egress proxy, its rules, the platform's deny list and the NAT above are IPv4.
    # No IPv6 is forwarded between the guest and the network, in either egress_non_tcp mode: with `all` nothing
    # else stood in its way but the namespace's IPv6 forwarding setting, which a host whose new namespaces inherit
    # its own (net.core.devconf_inherit_init_net) turns on (release review of 2026-11-21)
    rules += ["table ip6 sandredu_v6 {",
              " chain forward { type filter hook forward priority filter; policy drop;",
              " }", "}"]
    return rules


# Before nft_rules in the one `nft -f` of a move (NetworkManager.attach): each table declared (which is no error when
# it exists) and deleted, so the file replaces all four in one transaction, the filter table too when this
# configuration writes none ([agent] egress_non_tcp = all), and the IPv6 drop with the rest
REPLACE_TABLES = ["table ip sandredu", "delete table ip sandredu",
                  "table inet sandredu_filter", "delete table inet sandredu_filter",
                  "table inet sandredu_mss", "delete table inet sandredu_mss",
                  "table ip6 sandredu_v6", "delete table ip6 sandredu_v6"]


# ctnetlink (linux/netfilter/nfnetlink.h, nfnetlink_conntrack.h): a conntrack delete with no tuple flushes the table
NETLINK_NETFILTER = 12
NFNL_SUBSYS_CTNETLINK = 1
IPCTNL_MSG_CT_DELETE = 2
NLM_F_REQUEST, NLM_F_ACK = 0x1, 0x4
NLMSG_ERROR = 2


def conntrack_flush(netns: str) -> None:
    """Delete every conntrack entry of network namespace `netns` (all families), as `conntrack -F` run there does,
    over ctnetlink from a socket made in the namespace (no conntrack binary; nf_conntrack_netlink must be loaded,
    which netfilter's NAT does not do by itself). Raises OSError when the kernel refuses or does not answer."""
    s = _socket_in_netns(netns, socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_NETFILTER)
    try:
        s.settimeout(5)
        s.bind((0, 0))
        body = struct.pack("BBH", socket.AF_UNSPEC, 0, 0)          # nfgenmsg: family, version, res_id
        s.send(struct.pack("=LHHLL", 16 + len(body), (NFNL_SUBSYS_CTNETLINK << 8) | IPCTNL_MSG_CT_DELETE,
                           NLM_F_REQUEST | NLM_F_ACK, 1, 0) + body)
        while True:
            buf = s.recv(65536)
            off = 0
            while off + 16 <= len(buf):
                length, kind = struct.unpack_from("=LH", buf, off)
                if kind == NLMSG_ERROR:
                    err = struct.unpack_from("=i", buf, off + 16)[0]
                    if err:
                        raise OSError(-err, f"conntrack flush in {netns}: {os.strerror(-err)}")
                    return
                off += max(16, (length + 3) & ~3)
    finally:
        s.close()


def _arp_request(mac: str, ip: str, target: str) -> bytes:
    """An Ethernet frame asking who has `target`, from `mac`/`ip`, padded to Ethernet's 60-byte minimum."""
    src = bytes.fromhex(mac.replace(":", ""))
    frame = (b"\xff" * 6 + src + ETH_P_ARP.to_bytes(2, "big")
             + b"\x00\x01\x08\x00\x06\x04\x00\x01"           # Ethernet, IPv4, 6- and 4-byte addresses, request
             + src + ipaddress.IPv4Address(ip).packed + b"\x00" * 6 + ipaddress.IPv4Address(target).packed)
    return frame.ljust(60, b"\x00")


def _is_arp_reply(frame: bytes, target: str, ip: str) -> bool:
    """`frame` (as an AF_PACKET raw socket gives it, Ethernet header first) answers `ip`'s question for `target`."""
    return (len(frame) >= 42 and frame[12:14] == ETH_P_ARP.to_bytes(2, "big") and frame[20:22] == b"\x00\x02"
            and frame[28:32] == ipaddress.IPv4Address(target).packed
            and frame[38:42] == ipaddress.IPv4Address(ip).packed)


def _iface_text(rows: list[tuple[str, str]]) -> str:
    """OVS interfaces as `NetworkManager._iface_rows` gives them, for a log line."""
    return ", ".join(f"{name} (ofport {ofport})" for name, ofport in rows) or "none"


def _socket_in_netns(netns: str, family: int, kind: int, proto: int = 0) -> socket.socket:
    """A socket in network namespace `netns`. Made by a thread of its own that enters the namespace: setns moves only
    the calling thread and a socket stays in the namespace it was made in, so no thread the agent reuses ever runs in
    a sandbox's namespace (the egress proxy enters it the same way, sandredu/shim/egress.py). Real threads: sandredu
    runs no eventlet (sandredu/common/rpc.py), under which setns would move the whole process."""
    out: dict[str, Any] = {}

    def run() -> None:
        try:
            fd = os.open(os.path.join(NETNS_DIR, netns), os.O_RDONLY)
            try:
                os.setns(fd, os.CLONE_NEWNET)
            finally:
                os.close(fd)
            out["sock"] = socket.socket(family, kind, proto)
        except BaseException as e:  # noqa: BLE001 - raised in the caller's thread below
            out["error"] = e

    t = threading.Thread(target=run, name=f"netns-{netns}", daemon=True)
    t.start()
    t.join()
    if "error" in out:
        raise out["error"]
    return out["sock"]


@dataclasses.dataclass
class NetHandle:
    netns: str
    tap: str
    ovs_port: Optional[str] = None
    port_id: Optional[str] = None
    mac: Optional[str] = None
    ip: Optional[str] = None
    network_id: Optional[str] = None
    mtu: Optional[int] = None
    recyclable: bool = False          # a port of sandredu's own project on the shared sandbox network
    timings: dict[str, float] = dataclasses.field(default_factory=dict)
    # what the pool needs to hand the port out again without asking Neutron ([agent] rename_pool_ports off)
    port: Optional[dict[str, Any]] = None
    # the sandbox owner's own port (port_id at create): released when the sandbox goes, never deleted
    user_port: bool = False
    # the subnet of its port (its attached network): [agent] egress_deny_cidrs never covers it
    cidr: Optional[str] = None
    # On a network of the owner's ([agent] ready_ports, docs/warm-networks.md section 9): the owner's project (None on
    # the sandbox network), the port's security groups as Neutron reported them, sorted (None when it did not say, or
    # when the port has no port security: _ready_groups), and those the create asked for, sorted (None: it named none,
    # so the project's default group). A ready port made after this sandbox's create carries `groups`; a later create
    # that asks for `groups_asked` takes it.
    project_id: Optional[str] = None
    groups: Optional[tuple[str, ...]] = None
    groups_asked: Optional[tuple[str, ...]] = None
    # [agent] direct_port as the namespace's rules were written with it (nft_rules; docs/direct.md): a claim offers the
    # direct endpoint only on this port, so never on a namespace made before the setting
    direct_port: int = 0

    def close(self) -> None:   # used for template-build namespaces
        sh("ip", "netns", "del", self.netns, check=False)


_UUID = re.compile(r"^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$", re.I)


# the binding:vif_type of a port no mechanism driver bound (neutron-lib portbindings VIF_TYPE_BINDING_FAILED,
# VIF_TYPE_UNBOUND)
UNBOUND_VIF_TYPES = ("binding_failed", "unbound")
# A port the sandbox's owner made and gave at create (Nova's `--port`): while a sandbox uses it, its device_owner is
# this, not [neutron] device_owner, so the garbage collection and every cleanup release it instead of deleting it;
# its OVS interface carries USER_PORT_MARK for cleanups that only find the interface (after an agent restart).
USER_PORT_OWNER = "sandredu:user-port"
USER_PORT_MARK = "sandredu-user-port"
IPV4_SUBNET_CACHE_S = 60.0


def sorted_groups(groups: Optional[list[str]]) -> Optional[tuple[str, ...]]:
    """Security group ids in one order, so that two lists of the same groups compare equal; None stays None (no groups
    named: the project's default group)."""
    return None if groups is None else tuple(sorted(groups))


def _ready_groups(port: dict[str, Any]) -> Optional[tuple[str, ...]]:
    """The groups of a sandbox's port on a network of the owner's that a ready port made after its create carries
    ([agent] ready_ports), sorted; None when Neutron did not report them, or when the port has no port security (its
    groups then filter nothing, and a port made after it without port security would filter nothing either, also once
    its network has port security again): then no ready port is made after it."""
    return sorted_groups(port.get("security_groups")) if port.get("port_security_enabled") is True else None


def ipv4_fixed_ip(port: dict[str, Any]) -> dict[str, Any]:
    """The port's IPv4 fixed IP: the namespace's NAT rules are IPv4 (`table ip sandredu`), so a port whose first
    address is IPv6 (a dual-stack network) used to break the sandbox's network setup."""
    for f in port.get("fixed_ips") or []:
        if ipaddress.ip_address(f["ip_address"]).version == 4:
            return f
    raise exception.HostMisconfigured(reason=f"port {port.get('id')} has no IPv4 address: a sandbox's traffic leaves "
                                             "through its port's IPv4 address (docs/network.md)")


class Neutron:
    def __init__(self, adapter=None):
        self._adapter = adapter
        self._sg_ids: Optional[tuple[float, list[str]]] = None
        self._v4: dict[str, tuple[float, str]] = {}     # network id -> (when, its first IPv4 subnet)

    def ipv4_subnet(self, network_id: str) -> Optional[str]:
        """The network's first IPv4 subnet in Neutron's order, or None when it has none. A subnet found is cached for
        a minute; None is not, so every refusal asks Neutron again: 4 s after Neutron's server restarted, one lookup
        got no subnets, and the None kept for a minute refused every create and pool fill on the host for that minute
        (RUNLOG 2026-11-13, 21:29:26)."""
        hit = self._v4.get(network_id)
        if hit and time.monotonic() - hit[0] < IPV4_SUBNET_CACHE_S:
            return hit[1]
        r = self.adapter.get(f"/v2.0/subnets?network_id={network_id}&ip_version=4&fields=id", raise_exc=False)
        if r.status_code != 200:
            raise RuntimeError(f"list subnets of {network_id}: {r.status_code} {r.text[:200]}")
        subnets = r.json().get("subnets") or []
        if not subnets:
            return None
        sid = subnets[0]["id"]
        self._v4[network_id] = (time.monotonic(), sid)
        return sid

    def security_group_ids(self) -> list[str]:
        """[neutron] security_groups as IDs (names looked up in the service project), cached for 5 minutes."""
        wanted = [g for g in CONF.neutron.security_groups if g]
        if not wanted:
            return []
        if self._sg_ids and time.monotonic() - self._sg_ids[0] < 300:
            return self._sg_ids[1]
        project = self.adapter.session.get_project_id(auth=self.adapter.auth)
        ids = []
        for g in wanted:
            if _UUID.match(g):
                ids.append(g)
                continue
            r = self.adapter.get("/v2.0/security-groups", params={"name": g, "project_id": project},
                                 raise_exc=False)
            if r.status_code != 200:
                raise RuntimeError(f"[neutron] security_groups: looking up {g!r} answered {r.status_code}")
            found = r.json().get("security_groups", [])
            if len(found) != 1:
                raise RuntimeError(f"[neutron] security_groups: {len(found)} groups named {g!r} in project "
                                   f"{project}; need exactly one")
            ids.append(found[0]["id"])
        self._sg_ids = (time.monotonic(), ids)
        return ids

    @property
    def adapter(self):
        if self._adapter is None:
            auth = ks_loading.load_auth_from_conf_options(CONF, "neutron")
            sess = ks_loading.load_session_from_conf_options(CONF, "neutron", auth=auth)
            self._adapter = ks_loading.load_adapter_from_conf_options(CONF, "neutron", session=sess, auth=auth,
                                                                      service_type="network")
        return self._adapter

    def create_port(self, network_id: str, project_id: Optional[str], sandbox_id: str, host: str,
                    device_owner: Optional[str] = None,
                    security_groups: Optional[list[str]] = None, name: Optional[str] = None) -> dict[str, Any]:
        """`sandbox_id` becomes the port's device_id (a ready port's is ReadyPorts.READY), and its name is
        `sandredu-` and the id's first 8 characters unless `name` is given."""
        subnet = self.ipv4_subnet(network_id)
        if subnet is None:
            raise exception.HostMisconfigured(
                reason=f"network {network_id} has no IPv4 subnet: a sandbox's traffic leaves through its port's IPv4 "
                       "address, so the sandbox network needs one (docs/network.md)")
        # only an IPv4 address: on a dual-stack network the port's first address could be IPv6, and the sandbox
        # would use none of its IPv6 addresses
        body = {"port": {"network_id": network_id, "name": name or f"sandredu-{sandbox_id[:8]}",
                         "device_owner": device_owner or CONF.neutron.device_owner, "device_id": sandbox_id,
                         "binding:host_id": host, "binding:vnic_type": "normal",
                         "fixed_ips": [{"subnet_id": subnet}]}}
        if project_id:
            body["port"]["project_id"] = project_id
            if security_groups is not None:
                # chosen at create (security_groups, checked as the caller by the API); otherwise Neutron gives the
                # port its project's default group
                body["port"]["security_groups"] = list(security_groups)
        elif CONF.neutron.security_groups:
            # a port of sandredu's own project on the shared sandbox network: the configured groups, so sandboxes
            # of different projects cannot reach each other through the default group (issue #5)
            body["port"]["security_groups"] = self.security_group_ids()
        r = self.adapter.post("/v2.0/ports", json=body, raise_exc=False)
        if r.status_code != 201:
            raise RuntimeError(f"create port: {r.status_code} {r.text[:400]}")
        port = r.json()["port"]
        vif = port.get("binding:vif_type")
        if vif in UNBOUND_VIF_TYPES:
            # no mechanism driver bound it to this host (ML2/OVN binds only to a chassis of that name): it would be
            # plugged, wait 30 s for ovn-installed and give the sandbox no network
            try:
                self.delete_port(port["id"])
            except Exception:  # noqa: BLE001 - the error below matters more; the port is sandredu's to clean up
                LOG.exception("deleting the unbound port %s failed", port["id"])
            # the host's name on a later line: a cold build's fault and answer carry the first line, to members too
            # (P30)
            raise exception.HostMisconfigured(
                reason=f"Neutron could not bind port {port['id']} to the sandbox's host (binding:vif_type {vif})",
                details=f"host {host}: it must be an OVN chassis of that name, with Neutron on ML2/OVN "
                        "(docs/network.md N1)")
        return port

    def bind_user_port(self, port_id: str, sandbox_id: str, host: str) -> dict[str, Any]:
        """The owner's own port (port_id at create, checked by the API) bound to this host and marked as the
        sandbox's, as Nova does with a server's port. A binding Neutron refuses gives the port back and raises."""
        port = self.update_port(port_id, {"binding:host_id": host, "device_owner": USER_PORT_OWNER,
                                          "device_id": sandbox_id})
        vif = port.get("binding:vif_type")
        if vif in UNBOUND_VIF_TYPES:
            self.release_user_port(port_id)
            raise exception.HostMisconfigured(
                reason=f"Neutron could not bind port {port_id} to the sandbox's host (binding:vif_type {vif})",
                details=f"host {host}: it must be an OVN chassis of that name, with Neutron on ML2/OVN "
                        "(docs/network.md N1)")
        return port

    def release_user_port(self, port_id: str) -> None:
        """The owner's port as it came: unbound, no device (what Nova does when a server with a given port goes).
        A port its owner deleted meanwhile is no error."""
        r = self.adapter.put(f"/v2.0/ports/{port_id}", json={"port": {"binding:host_id": None, "device_owner": "",
                                                                      "device_id": ""}}, raise_exc=False)
        if r.status_code not in (200, 404):
            raise RuntimeError(f"release port {port_id}: {r.status_code} {r.text[:200]}")

    def update_port(self, port_id: str, values: dict[str, Any]) -> dict[str, Any]:
        r = self.adapter.put(f"/v2.0/ports/{port_id}", json={"port": values}, raise_exc=False)
        if r.status_code != 200:
            raise RuntimeError(f"update port {port_id}: {r.status_code} {r.text[:200]}")
        return r.json()["port"]

    def list_ports(self, **filters: str) -> list[dict[str, Any]]:
        q = "&".join(f"{k}={v}" for k, v in filters.items())
        return self.adapter.get(f"/v2.0/ports?{q}").json().get("ports", [])

    def get_port(self, port_id: str) -> dict[str, Any]:
        return self.adapter.get(f"/v2.0/ports/{port_id}").json()["port"]

    def own_project_id(self) -> Optional[str]:
        """sandredu's own project: its service user's token's, which every port it makes without a project is made in
        (create_port), as on the shared sandbox network."""
        return self.adapter.session.get_project_id(auth=self.adapter.auth)

    def find_port(self, port_id: str) -> Optional[dict[str, Any]]:
        """The port, or None when Neutron says 404; any other answer raises (nothing to go by)."""
        r = self.adapter.get(f"/v2.0/ports/{port_id}", raise_exc=False)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise RuntimeError(f"get port {port_id}: {r.status_code} {r.text[:200]}")
        return r.json()["port"]

    def port_exists(self, port_id: str) -> bool:
        """False only when Neutron says 404; any other answer counts as existing (nothing to go by)."""
        try:
            return self.adapter.get(f"/v2.0/ports/{port_id}", raise_exc=False).status_code != 404
        except Exception:  # noqa: BLE001
            return True

    def has_port_with_ip(self, network_id: str, ip: str) -> bool:
        """Whether a port on the network holds `ip` (a router's interface, for a subnet's gateway)."""
        r = self.adapter.get("/v2.0/ports", params={"network_id": network_id, "fixed_ips": f"ip_address={ip}",
                                                    "fields": "id"}, raise_exc=False)
        if r.status_code != 200:
            raise RuntimeError(f"list ports with {ip} on {network_id}: {r.status_code} {r.text[:200]}")
        return bool(r.json().get("ports"))

    def subnet(self, subnet_id: str) -> dict[str, Any]:
        return self.adapter.get(f"/v2.0/subnets/{subnet_id}").json()["subnet"]

    def network(self, network_id: str) -> dict[str, Any]:
        return self.adapter.get(f"/v2.0/networks/{network_id}").json()["network"]

    def delete_port(self, port_id: str) -> None:
        r = self.adapter.delete(f"/v2.0/ports/{port_id}", raise_exc=False)
        if r.status_code not in (204, 404):
            raise RuntimeError(f"delete port {port_id}: {r.status_code}")

    def delete_port_if(self, port_id: str, revision: Optional[int]) -> bool:
        """Delete the port only while its revision is still `revision`, the one a read just before saw: Neutron's
        conditional delete (`If-Match: revision_number=<n>`, its revision-if-match extension) answers 412 for a port
        changed since. True when the port is gone (deleted now, or already), False on 412. Without a revision (a
        Neutron without revision numbers) the delete is plain, right after that read. Other answers raise."""
        kw = {"headers": {"If-Match": f"revision_number={revision}"}} if revision is not None else {}
        r = self.adapter.delete(f"/v2.0/ports/{port_id}", raise_exc=False, **kw)
        if r.status_code in (204, 404):
            return True
        if r.status_code == 412:
            return False
        raise RuntimeError(f"delete port {port_id}: {r.status_code}")

    def disassociate_floatingip(self, fip_id: str) -> None:
        """Detach a floating IP sandredu made and was asked to keep (keep_on_delete), as the service: it stays in its
        owner's project, reaching nothing. One its owner deleted meanwhile is no error."""
        r = self.adapter.put(f"/v2.0/floatingips/{fip_id}", json={"floatingip": {"port_id": None}}, raise_exc=False)
        if r.status_code not in (200, 404):
            raise RuntimeError(f"detach floating IP {fip_id}: {r.status_code} {r.text[:200]}")

    def delete_floatingip(self, fip_id: str) -> None:
        """A floating IP sandredu made for a sandbox (decision D14), as the service: the sandbox's delete may come from
        the reconciler, without the owner's token. One its owner deleted meanwhile is no error."""
        r = self.adapter.delete(f"/v2.0/floatingips/{fip_id}", raise_exc=False)
        if r.status_code not in (204, 404):
            raise RuntimeError(f"delete floating IP {fip_id}: {r.status_code} {r.text[:200]}")


class _DeadPort(Exception):
    """A pool port that Neutron no longer has: the sandbox is unplugged and gets a new port."""

    def __init__(self, port_id: str):
        super().__init__(port_id)
        self.port_id = port_id


class _BrokenPort(Exception):
    """A pool port that Neutron has but that carries no traffic here: its gateway gave no ARP answer through it
    ([agent] gateway_check_s), or OVN never marked it installed while another OVS interface on the host carries its
    id. Its sandbox would have no network: it is unplugged and deleted, and the sandbox gets a new port."""

    def __init__(self, port_id: str, reason: str):
        super().__init__(port_id, reason)
        self.port_id = port_id
        self.reason = reason


class OrderedWork:
    """Neutron calls off the sandbox's path, in order per key, on a few threads started when first needed.

    A port taken from the pool is renamed to its sandbox in the background; when that sandbox is deleted at once,
    its return to the pool (another rename) or its delete raced that rename: 22 renames ended in PortNotFound in the
    2025.1 runs, and a port could end up in the pool still named for a deleted sandbox (RUNLOG 2026-11-07 13:06).
    Work for one port always goes to the same thread, so it happens in the order it was asked for."""

    def __init__(self, workers: int = 4):
        self._queues: list[queue.Queue] = [queue.Queue() for _ in range(workers)]
        self._started = False
        self._lock = threading.Lock()

    def submit(self, key: str, fn: Callable[[], None]) -> None:
        with self._lock:
            if not self._started:
                for i, q in enumerate(self._queues):
                    threading.Thread(target=self._run, args=(q,), name=f"port-work-{i}", daemon=True).start()
                self._started = True
        self._queues[zlib.crc32(key.encode()) % len(self._queues)].put(fn)

    def pending(self) -> int:
        return sum(q.unfinished_tasks for q in self._queues)

    @staticmethod
    def _run(q: queue.Queue) -> None:
        while True:
            fn = q.get()
            try:
                fn()
            except Exception:  # noqa: BLE001 - each task logs what it was; this keeps the thread alive
                LOG.exception("background port work failed")
            finally:
                q.task_done()


class PortPool:
    """Ports created ahead of time on this host, for cold creates on the shared sandbox network.

    Neutron's port create is the largest part of a cold create (350 to 390 ms measured, RUNLOG 04:27); warm VMs get
    their port at fill time, and this pool does the same for cold creates. Pool ports belong to the service project
    (like warm VMs' ports), carry `device_owner = sandredu:pool` until taken, and are renamed to their sandbox off
    the critical path. At agent start existing pool ports of this host are adopted (extras deleted), except any
    port an interface on the host already uses.
    """

    OWNER = "sandredu:pool"

    def __init__(self, neutron: "Neutron", host: str, size: int, work: Optional[OrderedWork] = None,
                 renames: bool = True):
        self.neutron = neutron
        self.host = host
        self.size = size
        self.work = work or OrderedWork()
        # [agent] rename_pool_ports: False hands returned ports out again without a Neutron call, once their
        # conntrack zone is released (_check_zones)
        self.renames = renames
        # returned ports waiting for that, per network, with the time after which they are deleted instead
        self._quarantine: dict[str, list[tuple[dict[str, Any], float]]] = {}
        self._checking = False
        # answers which of the given port ids have no conntrack zone on this host any more
        # (NetworkManager.zones_released); None: all of them (no OVN, as in tests)
        self.released: Optional[Callable[[set[str]], set[str]]] = None
        self.zone_wait_s = ZONE_WAIT_S
        self._ports: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._filling: set[str] = set()
        self._returning: dict[str, int] = {}     # network -> ports on their way back from deleted sandboxes
        # ids of the ports in the pool or on their way back: a cleanup that looks a sandbox's port up by device_id
        # must not find one of them while its rename is still queued (a deleted pool port gave 11 soak sandboxes a
        # dead port: 30 s creates without network, RUNLOG 2026-11-07 13:26)
        self._held: set[str] = set()
        # called with the id of a returned port the pool deleted instead (its rename failed): the network manager
        # removes the port's parked OVS interface ([agent] park_pool_ports)
        self.on_drop: Optional[Callable[[str], None]] = None

    def take(self, network_id: str) -> Optional[dict[str, Any]]:
        """The next port for a sandbox's start. It stays held until the start calls settle(): until its interface
        is plugged, nothing on the host shows that a sandbox has it, and a cleanup without a handle whose leftover
        row named the same port would delete it (second look at the review of rename_pool_ports)."""
        with self._lock:
            ports = self._ports.get(network_id) or []
            return ports.pop(0) if ports else None

    def settle(self, port_id: str) -> None:
        """The start that took `port_id` has plugged it, or has failed and deletes it: no longer the pool's."""
        with self._lock:
            self._held.discard(port_id)

    def holds(self, port_id: str) -> bool:
        with self._lock:
            return port_id in self._held

    def count(self, network_id: str) -> int:
        with self._lock:
            return len(self._ports.get(network_id) or [])

    def fill(self, network_id: str) -> int:
        """Create ports until the pool for network_id is full; one filler per network at a time."""
        self._kick_checker()
        with self._lock:
            if network_id in self._filling:
                return 0
            self._filling.add(network_id)
        made = 0
        try:
            while self.count(network_id) + self._returning.get(network_id, 0) < self.size:
                p = self.neutron.create_port(network_id, None, "pool-" + uuid.uuid4().hex[:8], self.host,
                                             device_owner=self.OWNER)
                with self._lock:
                    self._ports.setdefault(network_id, []).append(p)
                    self._held.add(p["id"])
                made += 1
        finally:
            with self._lock:
                self._filling.discard(network_id)
        return made

    def give_back(self, network_id: str, port_id: str, port: Optional[dict[str, Any]] = None) -> bool:
        """A deleted sandbox's port, already unplugged, goes back into the pool when there is room, instead of a
        Neutron delete now and a Neutron create for the next cold create (1.27 s median under the 2025.1 soak,
        RUNLOG 2026-11-07 12:10). It is renamed to a pool port first, off the caller's path, and joins the pool only
        once Neutron has the new name. False when the pool is full: the caller deletes the port.

        Without renames ([agent] rename_pool_ports off) and with the port's attributes (`port`, as the sandbox got
        it), there is no Neutron call: the port joins the pool once OVN has released its conntrack zone.

        Returned ports may take the pool to twice its size. Every warm fill takes a pool port and refills the pool
        at once, so at its size the pool was nearly always full when a port came back: the port was deleted on the
        delete's path (303 ms median of a 340 ms destroy in the 2025.1 soak) and a new one created for the refill
        (RUNLOG 2026-11-07 13:06). Above its size the pool is not refilled, so the next fills use returned ports."""
        quiet = not self.renames and port is not None
        with self._lock:
            if len(self._ports.get(network_id) or []) + self._returning.get(network_id, 0) >= 2 * self.size:
                return False
            if quiet:
                start = self._quarantine_locked(network_id, port)
            else:
                self._returning[network_id] = self._returning.get(network_id, 0) + 1
                self._held.add(port_id)
        if quiet:
            if start and not self._start_checker():
                with self._lock:                     # no checker: the caller deletes the port instead
                    q = self._quarantine.get(network_id) or []
                    q[:] = [(p, d) for p, d in q if p["id"] != port_id]
                    self._returning[network_id] -= 1
                    self._held.discard(port_id)
                return False
            return True

        def run() -> None:
            try:
                p = self.neutron.update_port(port_id, {"device_owner": self.OWNER, "device_id": "",
                                                       "name": "pool-" + uuid.uuid4().hex[:8]})
                with self._lock:
                    self._ports.setdefault(network_id, []).append(p)
            except Exception:  # noqa: BLE001
                LOG.warning("returning port %s to the pool failed; deleting it", port_id, exc_info=True)
                with self._lock:
                    self._held.discard(port_id)
                self._drop(port_id)
            finally:
                with self._lock:
                    self._returning[network_id] -= 1
        self.work.submit(port_id, run)
        return True

    def _drop(self, port_id: str) -> None:
        """A returned port the pool does not keep after all: deleted in Neutron, its parked interface removed."""
        try:
            self.neutron.delete_port(port_id)
        except Exception:  # noqa: BLE001 - the agent's port GC (or adoption) finds it at the next start
            LOG.warning("delete port %s failed", port_id, exc_info=True)
        if self.on_drop is not None:
            try:
                self.on_drop(port_id)
            except Exception:  # noqa: BLE001 - the next agent start prunes it (NetworkManager.prune_parked)
                LOG.warning("removing the parked interface of port %s failed", port_id, exc_info=True)

    def _check_zones(self) -> None:
        """Moves returned ports into the pool once OVN has released their conntrack zone. OVN deletes the
        integration bridge's `ct-zone-<port>` key only after Open vSwitch confirmed the zone's flush (code:
        ovn@v26.03.0 controller/ofctrl.c:743-751 moves a flush to the database step on its barrier reply,
        controller/ct-zone.c:319-331 deletes the key in that step), so the next sandbox on the address cannot get
        replies to the last one's connections through the security group. With renames, the rename between a
        port's return and its next sandbox gave OVN that time; without them the two could fall into one
        ovn-controller pass, which releases no zone and flushes nothing (second look at park_pool_ports). A port
        whose zone stays for `zone_wait_s` is deleted instead."""
        try:
            while self._check_zones_once():
                time.sleep(ZONE_POLL_S)
        except BaseException:
            # only an interpreter on its way out gets here (each pass catches its own errors); the next port that
            # waits starts a new checker
            with self._lock:
                self._checking = False
            raise

    def _check_zones_once(self) -> bool:
        """One pass of _check_zones; False when no port waits any more (and the checker ends)."""
        with self._lock:
            waiting = {p["id"] for q in self._quarantine.values() for p, _d in q}
            if not waiting:
                self._checking = False
                return False
        try:
            released = waiting if self.released is None else self.released(waiting)
        except Exception as e:  # noqa: BLE001 - OVS did not answer: nothing counts as released
            LOG.warning("conntrack zones of returned ports not readable: %s", e)
            released = set()
        now = time.monotonic()
        expired: list[str] = []
        with self._lock:
            for net, q in self._quarantine.items():
                keep = []
                for p, deadline in q:
                    if p["id"] in released:
                        self._ports.setdefault(net, []).append(p)
                    elif now >= deadline:
                        expired.append(p["id"])
                        self._held.discard(p["id"])
                    else:
                        keep.append((p, deadline))
                        continue
                    self._returning[net] -= 1
                q[:] = keep
        for pid in expired:
            LOG.warning("port %s: OVN did not release its conntrack zone within %.0f s; deleting the port "
                        "instead of reusing it", pid, self.zone_wait_s)
            self.work.submit(pid, lambda pid=pid: self._drop(pid))
        return True

    def _quarantine_locked(self, network_id: str, port: dict[str, Any]) -> bool:
        """Under the lock: `port` waits for OVN to release its zone before it joins the pool. True when the caller
        must start the checker (_start_checker)."""
        self._returning[network_id] = self._returning.get(network_id, 0) + 1
        self._held.add(port["id"])
        self._quarantine.setdefault(network_id, []).append((port, time.monotonic() + self.zone_wait_s))
        start, self._checking = not self._checking, True
        return start

    def _kick_checker(self) -> None:
        """Starts the zone checker when ports wait and none runs: with renames no returned port starts one, so
        ports adopted at agent start would wait until the next restart if their checker could not start (second
        look at the review of rename_pool_ports)."""
        with self._lock:
            start = any(self._quarantine.values()) and not self._checking
            if start:
                self._checking = True
        if start:
            self._start_checker()

    def _start_checker(self) -> bool:
        try:
            threading.Thread(target=self._check_zones, name="port-zones", daemon=True).start()
            return True
        except Exception:  # noqa: BLE001 - no thread to be had: nothing would ever move these ports
            LOG.exception("could not start the conntrack zone checker")
            with self._lock:
                self._checking = False
            return False

    def fill_async(self, network_id: str) -> None:
        def run() -> None:
            try:
                self.fill(network_id)
            except Exception:  # noqa: BLE001
                LOG.exception("port pool fill for %s failed", network_id)
        threading.Thread(target=run, name="port-pool", daemon=True).start()

    def adopt(self, in_use: set[str]) -> dict[str, int]:
        """At agent start: this host's free pool ports join the pool up to its size, the rest are deleted. A port
        OVN still has a conntrack zone for waits for its release first, as a returned one does: across an agent
        restart while ovn-controller was down, the next sandbox would get the zone back unflushed (ovn-controller
        restores a zone from its key and keeps it while the port is bound; review of rename_pool_ports)."""
        out = {"adopted": 0, "deleted": 0, "waiting": 0}
        free = [p for p in self.neutron.list_ports(device_owner=self.OWNER, **{"binding:host_id": self.host})
                if p["id"] not in in_use]        # in use: taken but not renamed before a restart, a sandbox's now
        try:
            released = ({p["id"] for p in free} if self.released is None
                        else self.released({p["id"] for p in free}))
        except Exception as e:  # noqa: BLE001 - OVS did not answer: every port waits (and goes after zone_wait_s)
            LOG.warning("conntrack zones of pool ports not readable at start: %s", e)
            released = set()
        start = False
        for p in free:
            net = p["network_id"]
            with self._lock:
                room = len(self._ports.get(net) or []) + self._returning.get(net, 0) < self.size
            if room:
                want = self.neutron.security_group_ids()
                if want and sorted(p.get("security_groups") or []) != sorted(want):
                    # made before [neutron] security_groups was set: give it the configured groups
                    p = self.neutron.update_port(p["id"], {"security_groups": want})
                with self._lock:
                    if p["id"] in released:
                        self._ports.setdefault(net, []).append(p)
                        self._held.add(p["id"])
                    else:
                        start = self._quarantine_locked(net, p) or start
                        out["waiting"] += 1
                out["adopted"] += 1
            else:
                self.neutron.delete_port(p["id"])
                out["deleted"] += 1
        if start:
            self._start_checker()              # without one, the next returned port starts it
        return out


class ReadyPorts:
    """Ports kept ready on this host for creates on networks of their owners ([agent] ready_ports; stage 2 of
    docs/warm-networks.md, section 9): at most one per (project, network), and only while a sandbox of that project
    has its port on that network here.

    After a create onto such a network was answered here (`offer`), one port is made in the background: in the project,
    on the network, bound to this host, with the engine's device_owner and the security groups Neutron reported on
    that create's port, and READY as its device_id (the mark; its name is READY and a uuid4). Groups the create named
    get one only once a later create on that network here named the same groups (redu's group per create never does,
    so none of its groups is held by a port that waits); a port without port security never is one. The next move or
    cold create onto that network for that project that asks for the same groups gets it (`take`): removed from the set
    under the lock (one taker), read in Neutron once, and used only while it is as it was made; else the create makes
    its port as before. A taken port is its sandbox's from then on, as a port made for it would be: it keeps its ready
    name and device_id (as a pool port keeps its own without renames), and its handle and its OVS interface name it. A
    port that waits goes when the last sandbox of its project on its network here ends (`release`) and at the agent's
    start (`purge_listed`, from the garbage collection's list, tried again from the report loop until one pass
    completes). Only this class deletes one, and only once a read of it just before says that it still carries READY,
    the engine's device_owner and this host (`owned`), at the revision that read saw (`_delete_checked`): it is in
    the owner's project, who may have taken it over meanwhile.

    Not parked: a ready port has no OVS interface while it waits, so a move's steps from the interface on are those of
    a port made for it. Parking would save the interface and OVN's install (27.3 and 9.5 ms medians in the test VM,
    docs/warm-networks.md section 8) and keep a customer's port bound in OVN on the host while it waits, with its flows,
    a conntrack zone and port status changes in Neutron, which slowed other creates' port creates there."""

    READY = "sandredu-ready"
    RETRY_S = 60.0
    RETRY_FOR_S = 3600.0
    _UNSEEN = object()
    _refusal_logged = False          # a 412 at a revision that was still current, logged once per process

    def __init__(self, neutron: "Neutron", host: str, work: OrderedWork):
        self.neutron = neutron
        self.host = host
        self.work = work
        self._lock = threading.Lock()
        # (project id, network id) -> {"port": the port as Neutron made it, "asked": the groups the create it was made
        # after asked for (sorted_groups), "groups": the groups it carries, sorted}
        self._ports: dict[tuple[str, str], dict[str, Any]] = {}
        self._making: set[tuple[str, str]] = set()
        # ports to delete whose read or delete failed: id -> (first failure, last failure), monotonic (retry)
        self._failed: dict[str, tuple[float, float]] = {}
        # (project id, network id) -> the groups the last create answered there asked for, until no sandbox of the
        # project is left on that network here (offer, release)
        self._asked: dict[tuple[str, str], Optional[tuple[str, ...]]] = {}
        # failed makes whose port Neutron may hold all the same: name -> {"key", "first", "last"} (monotonic); no make
        # for that key until its look found it gone or deleted it, or an hour went by (retry, _look_for_lost)
        self._lost: dict[str, dict[str, Any]] = {}
        # the start-up purge of ports an earlier run of the agent left (purge_started, purge_listed): due until one pass
        # completed or it was given up after RETRY_FOR_S, when it became due and when a pass was last queued
        # (monotonic), whether one is queued or running (no second one meanwhile), and the names of the ports this run
        # made while it was due, which it never deletes (cleared when it completes or is given up: no pass runs then)
        self._purging = False
        self._purge_first = 0.0
        self._purge_last = 0.0
        self._purge_queued = False
        self._mine: set[str] = set()
        # the ports OVS interfaces here use (NetworkManager.ports_in_use): a purge deletes none of them
        self.in_use: Optional[Callable[[], set[str]]] = None

    @staticmethod
    def spawn(fn: Callable[[], None]) -> None:
        """Where a make runs: a thread of its own (a Neutron create can take seconds, and the port work threads carry
        other ports' deletes in order)."""
        threading.Thread(target=fn, name="ready-port", daemon=True).start()

    @staticmethod
    def wanted(project_id: Optional[str], network_id: Optional[str]) -> bool:
        """The option on, an owner's project, and a network that is not the cloud's sandbox network."""
        return bool(CONF.agent.ready_ports and project_id and network_id
                    and network_id != (CONF.neutron.sandbox_network_id or None))

    def owned(self, port: dict[str, Any]) -> bool:
        """Whether this class may delete `port` as Neutron describes it: READY as its device_id, the engine's
        device_owner, and bound to this host."""
        return (port.get("device_id") == self.READY and port.get("device_owner") == CONF.neutron.device_owner
                and port.get("binding:host_id") == self.host)

    def offer(self, project_id: Optional[str], network_id: Optional[str], asked: Optional[tuple[str, ...]],
              groups: Optional[tuple[str, ...]], alive: Callable[[str, str], bool]) -> bool:
        """A create onto `network_id` for `project_id` was answered here, its port carrying `groups` (as Neutron
        reported them, sorted; None: it did not say, or the port has no port security), the create having asked for
        `asked`: a ready port is made in the background, unless (project, network) has one, one is being made, or a
        failed make's port is still looked for. One per (project, network), not one per groups: with redu's own
        security group per sandbox every create asks for other groups, and a port per groups would add one to the
        owner's project with every create while one of its sandboxes stays here. Groups named (`asked` not None) get
        one only once the create before it there asked for the same groups: redu's group per create never repeats,
        and a port waiting with it would hold that group (redu's sweep of the group then finds it in use) and a port
        of the project's quota for nothing. `alive(project, network)`: whether a sandbox of that project has its port on
        that network here. True when a make was started."""
        if not self.wanted(project_id, network_id) or groups is None:
            return False
        key = (str(project_id), str(network_id))
        with self._lock:
            before = self._asked.get(key, self._UNSEEN)
            self._asked[key] = asked
            if asked is not None and before != asked:
                return False
            if key in self._ports or key in self._making or any(r["key"] == key for r in self._lost.values()):
                return False
            self._making.add(key)
        try:
            self.spawn(lambda: self._make(key, asked, groups, alive))
        except Exception:  # noqa: BLE001 - no thread to be had: no ready port, the creates make their own
            LOG.exception("could not start making a ready port for project %s on network %s", *key)
            with self._lock:
                self._making.discard(key)
            return False
        return True

    def _make(self, key: tuple[str, str], asked: Optional[tuple[str, ...]], groups: tuple[str, ...],
              alive: Callable[[str, str], bool]) -> None:
        project_id, network_id = key
        name = f"{self.READY}-{uuid.uuid4()}"         # no other port has it: a failed make is found by it
        made: Optional[dict[str, Any]] = None
        lost = False
        try:
            if alive(project_id, network_id):
                with self._lock:
                    if self._purging:
                        self._mine.add(name)          # this run's: a purge due meanwhile never deletes it
                try:
                    made = self.neutron.create_port(network_id, project_id, self.READY, self.host,
                                                    security_groups=list(groups), name=name)
                except Exception as e:  # noqa: BLE001 - Neutron may have made it all the same (_look_for_lost)
                    lost = True
                    LOG.warning("making a ready port for project %s on network %s failed: %s", project_id,
                                network_id, e)
                if made is not None:
                    made = self._keep(key, made, asked, groups, alive)
        except Exception as e:  # noqa: BLE001 - what was made goes below
            LOG.warning("keeping the ready port for project %s on network %s failed: %s", project_id, network_id, e)
        finally:
            with self._lock:
                self._making.discard(key)
                if lost:
                    # looked for from the report loop once Neutron can no longer commit it, and no make for the key
                    # until then (retry)
                    self._lost[name] = {"key": key, "first": time.monotonic(), "last": 0.0}
        if made is not None:
            self.discard(made["id"])

    def _keep(self, key: tuple[str, str], made: dict[str, Any], asked: Optional[tuple[str, ...]],
              groups: tuple[str, ...], alive: Callable[[str, str], bool]) -> Optional[dict[str, Any]]:
        """`made` joins the set; None once it did, else `made` (the caller deletes it): it carries groups other than
        those asked for, it has no port security (its network has none now: it would filter nothing, also once the
        network has port security again), or the last sandbox of the project on the network here ended while it was
        made."""
        if sorted_groups(made.get("security_groups")) != groups:
            LOG.warning("the ready port %s for project %s on network %s carries the security groups %s, not %s; "
                        "deleting it", made["id"], key[0], key[1], made.get("security_groups"), list(groups))
            return made
        if made.get("port_security_enabled") is not True:
            LOG.info("the ready port %s for project %s on network %s has no port security; deleting it", made["id"],
                     key[0], key[1])
            return made
        ipv4_fixed_ip(made)
        with self._lock:
            if alive(*key) and key not in self._ports:
                self._ports[key] = {"port": made, "asked": asked, "groups": groups}
                return None
        return made

    def _lost_after(self) -> float:
        """How long after a failed create Neutron may still commit it: twice the client's timeout ([neutron]
        timeout), 60 s at least (as NetworkManager._sweep_after)."""
        return max(60.0, 2 * float(getattr(CONF.neutron, "timeout", None) or 0))

    def _look_for_lost(self, name: str) -> None:
        """One look for the port of a make that failed (an error answer after Neutron's commit, no answer, or
        create_port's own delete of an unbound port failing), by its name, which no other port has, each one found
        deleted (_delete_checked). Its record goes once a look found none or deleted all; a look that fails waits for
        the next due one (retry)."""
        try:
            found = [p for p in self.neutron.list_ports(name=name, device_id=self.READY,
                                                        **{"binding:host_id": self.host}) if p.get("name") == name]
            done = all([self._delete_checked(p["id"]) for p in found])
        except Exception as e:  # noqa: BLE001 - the next due look tries again
            LOG.warning("looking for the ready port %s whose create failed failed (%s); trying again in a minute", name,
                        e)
            return
        if done:
            with self._lock:
                self._lost.pop(name, None)

    def take(self, project_id: Optional[str], network_id: Optional[str],
             asked: Optional[tuple[str, ...]]) -> Optional[dict[str, Any]]:
        """The ready port of (project, network) for a create that asks for the groups `asked` (sorted_groups; None:
        none named), as Neutron has it now, or None: the create then makes its port as before, with no error. Removed
        from the set under the lock first, so that one create takes it. Then one look in Neutron (find_port): a port
        gone (deleted out of band, or its network with it) or changed is not used (_changed), and goes when it still
        carries the mark. Its address and MAC are Neutron's now, never what was kept when it was made."""
        if not self.wanted(project_id, network_id):
            return None
        key = (str(project_id), str(network_id))
        with self._lock:
            r = self._ports.get(key)
            if r is None or r["asked"] != asked:
                return None
            del self._ports[key]
        pid = r["port"]["id"]
        try:
            port = self.neutron.find_port(pid)
        except Exception as e:  # noqa: BLE001 - not looked at, so not used; deleted once Neutron answers (discard)
            LOG.warning("the ready port %s could not be looked at in Neutron (%s); making a new port instead", pid, e)
            self.discard(pid)
            return None
        why = self._changed(port, r, key)
        if why is None:
            return port
        LOG.warning("the ready port %s for project %s on network %s %s; making a new port instead", pid, key[0],
                    key[1], why)
        if port is not None and self.owned(port):
            self.discard(pid)
        return None

    def _changed(self, port: Optional[dict[str, Any]], r: dict[str, Any], key: tuple[str, str]) -> Optional[str]:
        """Why the ready port as Neutron has it now (`port`; None: gone) is not to be used, or None. Never one without
        port security, whatever it had when made: a port made for the create now would have it on a network that has
        it, and the groups it was asked for."""
        if port is None:
            return "is gone"
        made = r["port"]
        for ok, why in ((self.owned(port), "is no longer a ready port of this host (device_id, device_owner or host)"),
                        (port.get("network_id") == key[1], "is on another network"),
                        ((port.get("project_id") or port.get("tenant_id")) == key[0], "is in another project"),
                        (sorted_groups(port.get("security_groups")) == r["groups"], "has other security groups"),
                        (port.get("binding:vif_type") not in UNBOUND_VIF_TYPES, "is not bound"),
                        (port.get("admin_state_up") is not False, "is administratively down"),
                        (port.get("port_security_enabled") is True, "has no port security"),
                        ((port.get("allowed_address_pairs") or []) == (made.get("allowed_address_pairs") or []),
                         "has other allowed address pairs")):
            if not ok:
                return why
        try:
            ipv4_fixed_ip(port)
        except exception.HostMisconfigured:
            return "has no IPv4 address"
        return None

    def release(self, project_id: Optional[str], network_id: Optional[str], alive: Callable[[str, str], bool]) -> bool:
        """A sandbox of `project_id` whose port was on `network_id` here ended: when none is left there (`alive`), the
        ready port of (project, network) goes (discard), and the groups its creates asked for are forgotten. True when a
        ready port went."""
        key = (str(project_id), str(network_id))
        with self._lock:
            if (key not in self._ports and key not in self._asked) or alive(*key):
                return False
            self._asked.pop(key, None)
            r = self._ports.pop(key, None)
        if r is None:
            return False
        self.discard(r["port"]["id"])
        return True

    def discard(self, port_id: str) -> None:
        """A ready port this host does not keep, deleted off the caller's path (_delete_checked: read again first, and
        deleted at that revision only while it carries READY, the engine's device_owner and this host); one its owner
        took over meanwhile (a server's port now, say) is left alone. A read or delete that fails, or that Neutron
        refuses because the port changed in between, is tried again by retry()."""
        self.work.submit(port_id, lambda: self._discard_now(port_id))

    def _discard_now(self, port_id: str) -> None:
        try:
            done = self._delete_checked(port_id)
        except Exception as e:  # noqa: BLE001 - tried again by retry()
            LOG.warning("deleting the ready port %s failed (%s); trying again in a minute", port_id, e)
            done = False
        now = time.monotonic()
        with self._lock:
            if done:
                self._failed.pop(port_id, None)
            else:
                first = self._failed.get(port_id, (now, now))[0]
                self._failed[port_id] = (first, now)

    def _delete_checked(self, port_id: str, in_use: Optional[set[str]] = None) -> bool:
        """Delete `port_id` once a read of it just before says that this class may: it carries READY, the engine's
        device_owner and this host (owned), and no interface here uses it (`in_use`, for a purge); and only at the
        revision that read saw (Neutron.delete_port_if: Neutron refuses the delete of a port changed in between, and a
        Neutron without revision numbers deletes it right after the read). After a refusal it is read again: changed
        meanwhile, False; still at that revision, and still this class's, deleted plainly after that read (the refusal
        was no change, and a Neutron that refuses every conditional delete would otherwise keep it). True when nothing
        is left to do (deleted, gone, or not this class's to delete: left alone); False when it changed after the read,
        so that the caller reads it again later. Raises when Neutron does not answer."""
        port = self.neutron.find_port(port_id)
        if port is None or (in_use is not None and port_id in in_use):
            return True
        if not self.owned(port):
            LOG.warning("port %s waited here as a ready port but no longer carries the mark, the engine's device_owner "
                        "and this host (device_id %r, device_owner %r, host %r): left alone", port_id,
                        port.get("device_id"), port.get("device_owner"), port.get("binding:host_id"))
            return True
        revision = port.get("revision_number")
        if self.neutron.delete_port_if(port_id, revision):
            return True
        # Neutron refused it at that revision: read again. Changed since (a higher revision; revisions only grow): the
        # caller reads it again later. Still at that revision, so nothing changed between the two reads: the refusal
        # was no change, and a Neutron that refuses every conditional delete would keep the port for ever; it is
        # deleted plainly, right after this read, if it is still this class's
        again = self.neutron.find_port(port_id)
        if again is None or (in_use is not None and port_id in in_use):
            return True
        if not self.owned(again):
            return True
        if again.get("revision_number") != revision:
            return False
        if not ReadyPorts._refusal_logged:
            ReadyPorts._refusal_logged = True
            LOG.warning("Neutron refused the delete of ready port %s at revision %s, which is still its revision: it "
                        "does not take If-Match on port deletes as documented; such ports are deleted right after a "
                        "read instead (logged once)", port_id, revision)
        self.neutron.delete_port(port_id)
        return True

    def retry(self) -> int:
        """From the report loop (NetworkManager.retry_failed_deletes), each queued on the port work threads and none
        waited for: ready ports whose read or delete failed, again once a minute for an hour after the first failure;
        the looks for failed makes' ports, from twice [neutron] timeout after the failure and then once a minute, for
        an hour; and, while the start-up purge has not completed, a purge of the ports an earlier run of the agent left
        (_purge_now), once a minute and never while a pass is queued or running, for an hour. What is given up goes at
        the next agent start. Returns how many were queued."""
        now = time.monotonic()
        with self._lock:
            for pid in [p for p, (first, _last) in self._failed.items() if now - first > self.RETRY_FOR_S]:
                LOG.warning("giving up on deleting the ready port %s; the next agent start deletes it", pid)
                del self._failed[pid]
            due = [p for p, (_first, last) in self._failed.items() if now - last >= self.RETRY_S]
            for pid in due:                                  # not queued again while this attempt waits
                self._failed[pid] = (self._failed[pid][0], now)
            for name in [n for n, r in self._lost.items() if now - r["first"] > self.RETRY_FOR_S]:
                LOG.warning("giving up looking for the ready port %s whose create failed; if Neutron made it, the next "
                            "agent start deletes it", name)
                del self._lost[name]
            looks = [n for n, r in self._lost.items()
                     if now - r["first"] >= self._lost_after() and now - r["last"] >= self.RETRY_S]
            for name in looks:
                self._lost[name]["last"] = now
            # the purge: never a second pass while one is queued or running (a pass that waited behind other port work
            # would otherwise find the purge completed by the one before it), and given up after RETRY_FOR_S, never
            # while a pass runs, its protected names with it (no pass runs once it is no longer due)
            purge = False
            if self._purging and not self._purge_queued:
                if now - self._purge_first > self.RETRY_FOR_S:
                    LOG.warning("giving up the purge of ready ports an earlier run of this agent left (its passes for "
                                "%.0f s did not complete); the next agent start tries again", self.RETRY_FOR_S)
                    self._purging = False
                    self._mine.clear()
                elif now - self._purge_last >= self.RETRY_S:
                    self._purge_last = now
                    self._purge_queued = purge = True
        for pid in due:
            self.discard(pid)
        for name in looks:
            self.work.submit(f"ready-lost:{name}", lambda name=name: self._look_for_lost(name))
        if purge:
            try:
                self.work.submit("ready-purge", self._purge_now)
            except Exception:  # noqa: BLE001 - no pass queued: the next report queues one
                LOG.exception("could not queue a purge of ready ports an earlier run of this agent left")
                with self._lock:
                    self._purge_queued = purge = False
        return len(due) + len(looks) + int(purge)

    def purge_started(self) -> None:
        """The garbage collection at the agent's start begins its Neutron part: the purge of ports an earlier run left
        is due until one pass completes (purge_listed), so that one Neutron or OVS did not answer is tried again from
        the report loop (retry), not only at the next start; for RETRY_FOR_S at most."""
        with self._lock:
            self._purging = True
            self._purge_first = time.monotonic()

    def purge_listed(self, ports: list[dict[str, Any]], in_use: set[str]) -> int:
        """The purge of the ready ports an earlier run of the agent left on this host (no set is held across a start:
        it lives in memory), from the garbage collection's list at the start, then from the report loop until one pass
        completes. A port listed with READY, the engine's device_owner and this host goes unless an interface here uses
        it (taken by a sandbox that lives: a taken port keeps its ready name and device_id) or this run made it (its
        name, kept while the purge is due: none of those is this purge's), each on its own (_delete_checked, so read
        again just before), so that one failure never stops the rest. The pass completes when none failed. Returns how
        many went."""
        gone, complete = 0, True
        for p in ports:
            with self._lock:
                mine = p.get("name") in self._mine
            if mine or not self.owned(p) or p.get("id") in in_use:
                continue
            try:
                if self._delete_checked(p["id"], in_use):
                    gone += 1
                else:
                    complete = False
            except Exception as e:  # noqa: BLE001 - this one at the next pass; the rest go on
                complete = False
                LOG.warning("deleting the ready port %s left by an earlier run failed (%s); trying again in a minute",
                            p.get("id"), e)
        if complete:
            with self._lock:
                self._purging = False
                self._mine.clear()
        return gone

    def _purge_now(self) -> None:
        """A purge pass from the report loop (retry): this host's ports with the mark, as Neutron lists them, and the
        ports interfaces here use, then purge_listed. Nothing when the purge is no longer due (completed by a pass
        before it, or given up): the ports this run made are told apart from an earlier run's only while it is due.
        Nothing is deleted when Neutron's list or the interfaces cannot be read. Passes run one at a time, on one queue
        of the port work, and the next is queued only once this one ended."""
        try:
            with self._lock:
                if not self._purging:
                    return
            try:
                if self.in_use is None:
                    raise RuntimeError("no way to read the ports interfaces here use")
                ports = self.neutron.list_ports(device_id=self.READY, device_owner=CONF.neutron.device_owner,
                                                **{"binding:host_id": self.host})
                in_use = self.in_use()
            except Exception as e:  # noqa: BLE001 - the next due pass tries again
                LOG.warning("the purge of ready ports an earlier run of this agent left could not read Neutron or Open "
                            "vSwitch (%s); trying again in a minute", e)
                return
            n = self.purge_listed(ports, in_use)
            if n:
                LOG.info("deleted %d ready ports an earlier run of this agent left", n)
        finally:
            with self._lock:
                self._purge_queued = False

    def held(self) -> dict[tuple[str, str], str]:
        """(project id, network id) -> the id of its ready port here (tests, status)."""
        with self._lock:
            return {k: r["port"]["id"] for k, r in self._ports.items()}


class NetworkManager:
    def __init__(self, host: str, neutron: Optional[Neutron] = None, pool_size: Optional[int] = None):
        self.host = host
        self.neutron = neutron or Neutron()
        size = CONF.agent.port_pool_size if pool_size is None else pool_size
        self.work = OrderedWork()
        self.pool = (PortPool(self.neutron, host, size, work=self.work, renames=CONF.agent.rename_pool_ports)
                     if size > 0 else None)
        if self.pool is not None:
            self.pool.on_drop = lambda port_id: sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port",
                                                   CONF.agent.ovs_bridge, self.park_name(port_id), check=False)
            self.pool.released = self.zones_released
        # [agent] ready_ports: ports kept ready on networks of owners (docs/warm-networks.md section 9)
        self.ready = ReadyPorts(self.neutron, host, self.work)
        self.ready.in_use = self.ports_in_use
        self._failed_deletes: dict[str, tuple[float, float]] = {}    # port id -> (first, last failure), monotonic
        # sandbox id -> (ports its interfaces named, when read): a cleanup without a handle that failed after removing
        # them runs again with these (kept an hour at most)
        self._cleanup_ports: dict[str, tuple[set[str], float]] = {}
        # sandbox id -> {(network id, the owner's port id or None): [first failure, last sweep]}, monotonic: networks a
        # move of the VM failed or was refused on, where Neutron may hold, or still commit, a port that names it. Swept
        # again at the VM's cleanup and from the report loop (sweep_moves, moves_due; security review of 5704c9e, Low 4)
        self._moves: dict[str, dict[tuple[str, Optional[str]], list[float]]] = {}
        self._failed_lock = threading.Lock()
        self._net_cache: dict[str, tuple[float, Any]] = {}
        # [agent] gateway_check_s, per network id: ports in a row without an answer, the monotonic time until which
        # the check rests there, and the gateways no Neutron port holds that were logged
        self._gw_lock = threading.Lock()
        self._gw_fails: dict[str, int] = {}
        self._gw_silent_until: dict[str, float] = {}
        self._gw_unheld_logged: set[tuple[str, str]] = set()
        self._gw_cannot_check_logged = False

    def host_problems(self) -> list[str]:
        """What this host lacks for networked sandboxes, each a sentence an operator can act on. It must run Python
        3.12 or newer (os.setns) and be an OVN chassis (Neutron with ML2/OVN): Open vSwitch with the integration bridge and ovn-controller's configuration
        (external_ids:ovn-remote, which Kolla's ovn-controller role sets and ML2/OVS hosts lack), whose chassis name is
        the agent's host. The sandbox network needs an IPv4 subnet. Read in code, not run: on ML2/OVS every port
        waited 30 s for ovn-installed and security groups were not proven to apply; on Linux bridge every start
        failed."""
        vs = CONF.agent.ovs_vsctl
        # the egress proxy (sandredu/shim/egress.py) and the gateway check enter each sandbox's network namespace
        # with os.setns, new in Python 3.12; without it every networked sandbox failed at its start
        py = [] if hasattr(os, "setns") else [
            f"this is Python {platform.python_version()}, and networked sandboxes need Python 3.12 or newer: the "
            "egress proxy and the gateway check enter each sandbox's network namespace with os.setns"]

        def external_id(key: str) -> str:
            return sh(vs, "--timeout=5", "--if-exists", "get", "Open_vSwitch", ".", f"external_ids:{key}").strip('"')

        try:
            remote, chassis = external_id("ovn-remote"), external_id("hostname")
        except Exception as e:  # noqa: BLE001 - no Open vSwitch at all (Linux bridge), or its database is down
            return py + [f"ovs-vsctl cannot read Open vSwitch here ({e}): networked sandboxes need Open vSwitch "
                         "with ovn-controller, as a Nova compute node with ML2/OVN has ([agent] network_enabled)"]
        out = py
        if not remote:
            out.append("Open vSwitch here has no external_ids:ovn-remote, so this host is not an OVN chassis: sandredu "
                       "needs Neutron with ML2/OVN (ML2/OVS and Linux bridge are not supported, docs/network.md)")
        if chassis and chassis != self.host:
            out.append(f"the OVN chassis here is named {chassis} (Open vSwitch external_ids:hostname) but the agent "
                       f"binds ports to {self.host} ([DEFAULT] host): Neutron binds a port only to a chassis of that "
                       "name, so give both the same name")
        if subprocess.run([vs, "--timeout=5", "br-exists", CONF.agent.ovs_bridge], capture_output=True).returncode:
            out.append(f"the integration bridge {CONF.agent.ovs_bridge} does not exist ([agent] ovs_bridge)")
        net = CONF.neutron.sandbox_network_id
        if net and not [g for g in CONF.neutron.security_groups if g]:
            out.append("[neutron] security_groups is empty, so the shared sandbox network's ports get the service "
                       "project's default group, which lets sandboxes of different projects reach each other "
                       "(measured 2026-11-07): set an egress-only group (the Kolla role makes sandredu-sandboxes; "
                       "docs/install/manual.md)")
        elif net:
            try:
                self.neutron.security_group_ids()
            except RuntimeError as e:
                if "need exactly one" in str(e):        # Neutron answered: the group is not there, or not one
                    out.append(str(e))
                else:
                    LOG.warning("could not check [neutron] security_groups (%s); every port checks again", e)
            except Exception as e:  # noqa: BLE001 - Neutron not answering yet is no reason to refuse
                LOG.warning("could not check [neutron] security_groups (%s); every port checks again", e)
        if net:
            try:
                if self.neutron.ipv4_subnet(net) is None:
                    out.append(f"the sandbox network {net} ([neutron] sandbox_network_id) has no IPv4 subnet: a "
                               "sandbox's traffic leaves through its port's IPv4 address")
            except Exception as e:  # noqa: BLE001 - Neutron not answering yet is no reason to refuse; ports re-check
                LOG.warning("could not check the sandbox network %s for an IPv4 subnet (%s); every port checks again",
                            net, e)
        return out

    def _cached(self, key: str, load) -> Any:
        """Network and subnet attributes change rarely; a 60 s cache saves two Neutron GETs per create."""
        hit = self._net_cache.get(key)
        now = time.monotonic()
        if hit is not None and now - hit[0] < 60:
            return hit[1]
        value = load()
        self._net_cache[key] = (now, value)
        return value

    @staticmethod
    def names(sandbox_id: str) -> tuple[str, str]:
        short = sandbox_id.replace("-", "")[:11]
        return f"sbx-{short}", f"sb{short}"   # netns, OVS port (<= 15 chars)

    @staticmethod
    def park_name(port_id: str) -> str:
        """The OVS interface of a Neutron port with [agent] park_pool_ports: named after the port, which outlives its
        sandboxes, not after a sandbox (<= 15 chars)."""
        return "sp" + port_id.replace("-", "")[:12]

    def _unpark(self, dev: str, ns: str, sandbox_id: str, port_id: str) -> bool:
        """Bind a parked interface to its port again and move it into a sandbox's namespace. False when it is not
        parked (a pool port that never had a sandbox, or one whose parking failed): the caller makes the interface.

        The labels first, checked: an interface moved into a sandbox but still labelled parked was taken for a
        parked one at the next agent start and removed under the running sandbox (review of park_pool_ports)."""
        try:
            sh(CONF.agent.ovs_vsctl, "set", "Interface", dev, f"external_ids:vm-uuid={sandbox_id}",
               f"external_ids:iface-id={port_id}")
            sh("ip", "-n", PARK_NS, "link", "set", dev, "netns", ns)
        except RuntimeError:
            return False
        return True

    def _park(self, dev: str, ns: str, port_id: str) -> bool:
        """Take a sandbox's interface down, drop its addresses, move it into PARK_NS before its namespace goes, and
        unbind it from OVN while it waits. Moves between two namespaces that are not the host's own raise no device
        event there (issue #19).

        Unbound, because a parked interface that kept its port claimed kept the port's conntrack zone too, never
        flushed, so the next sandbox on that address could get replies to the last one's connections through the
        security group; and its `ovn-installed` stayed, so a port deleted meanwhile would not show as dead (review
        of park_pool_ports). The port's id waits in external_ids:sandredu-port."""
        sh("ip", "netns", "add", PARK_NS, check=False)           # "File exists" after the first time
        try:
            _ip_batch(ns, [f"link set {dev} down", f"addr flush dev {dev}", f"link set {dev} netns {PARK_NS}"])
        except RuntimeError as e:
            LOG.warning("parking interface %s failed; deleting it: %s", dev, e)
            return False
        try:
            sh(CONF.agent.ovs_vsctl, "remove", "Interface", dev, "external_ids", "iface-id", "ovn-installed",
               "--", "set", "Interface", dev, f"external_ids:vm-uuid={PARKED}", f"external_ids:sandredu-port={port_id}")
        except RuntimeError as e:
            LOG.warning("unbinding parked interface %s failed; deleting it: %s", dev, e)
            return False
        return True

    def template_netns(self, key: str) -> NetHandle:
        """A throwaway namespace with only tap0, for booting a template that will be snapshotted with a NIC."""
        ns = "sbt-" + key.replace("-", "")[:10]
        sh("ip", "netns", "del", ns, check=False)
        sh("ip", "netns", "add", ns)
        _ip_batch(ns, [" ".join(["tuntap add dev", TAP, "mode tap", *tap_owner_args()]),
                       f"link set {TAP} address {TAP_MAC}",
                       f"addr add {TAP_IP}/30 dev {TAP}",
                       f"link set {TAP} up"])
        return NetHandle(netns=ns, tap=TAP)

    def prepare(self, sandbox_id: str, network_id: str, project_id: Optional[str],
                request: Optional[dict[str, Any]] = None) -> NetHandle:
        """`request`: what the create asked for on a network of the owner's (the API checked it as the owner):
        `security_groups` for a port sandredu makes, or `port`, the owner's own port to use."""
        try:
            return self._prepare(sandbox_id, network_id, project_id, use_pool=True, request=request)
        except _DeadPort as e:
            LOG.error("sandbox %s: pool port %s no longer exists in Neutron; unplugged it, plugging a new port",
                      sandbox_id, e.port_id)
            return self._prepare(sandbox_id, network_id, project_id, use_pool=False, request=request)
        except _BrokenPort as e:
            LOG.error("sandbox %s: pool port %s %s; unplugged and deleted it, plugging a new port", sandbox_id,
                      e.port_id, e.reason)
            return self._prepare(sandbox_id, network_id, project_id, use_pool=False, request=request)

    def _prepare(self, sandbox_id: str, network_id: str, project_id: Optional[str], use_pool: bool,
                 request: Optional[dict[str, Any]] = None) -> NetHandle:
        t0 = time.perf_counter()
        ns, ovs_port = self.names(sandbox_id)
        port = None
        from_pool = False
        request = request or {}
        user_port = (request.get("port") or {}).get("id")
        if user_port:
            # the owner's own port: never pooled, renamed or deleted; released if anything below fails. Never a ready
            # port either ([agent] ready_ports)
            port = self.neutron.bind_user_port(user_port, sandbox_id, self.host)
            try:
                h = self._plug(sandbox_id, network_id, ns, ovs_port, port, False, False, False, t0, user_port=True)
            except Exception:
                sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, ovs_port, check=False)
                sh("ip", "netns", "del", ns, check=False)
                self.work.submit(user_port, lambda: self._release_user_port(user_port))
                raise
            h.project_id = project_id
            if CONF.agent.ready_ports:
                h.timings["ready_port"] = False
            return h
        shared = network_id == (CONF.neutron.sandbox_network_id or None)
        if shared:
            # every port on the shared sandbox network is sandredu's, with [neutron] security_groups, as warm VMs'
            # and pool ports are. A cold create used to make it in the owner's project, whose default group lets
            # that project's sandboxes reach each other (found reading the code, 2026-11-07).
            project_id = None
        if self.pool is not None and shared and use_pool:
            port = self.pool.take(network_id)
            from_pool = port is not None
            self.pool.fill_async(network_id)
        quiet = shared and self.pool is not None and not self.pool.renames
        groups = request.get("security_groups")
        ready = False
        if port is None and quiet:
            # made as a pool port, as without renames it stays one: it goes back to the pool as it is
            port = self.neutron.create_port(network_id, None, "pool-" + uuid.uuid4().hex[:8], self.host,
                                            device_owner=PortPool.OWNER)
        elif port is None:
            if not shared:
                # on a network of the owner's, a port kept ready for this project and these groups ([agent]
                # ready_ports), checked in Neutron, else one made as before
                port = self.ready.take(project_id, network_id, sorted_groups(groups))
                ready = port is not None
            if port is None:
                port = self.neutron.create_port(network_id, project_id, sandbox_id, self.host,
                                                **({"security_groups": groups} if groups is not None else {}))
        elif not quiet:
            pid = port["id"]
            self.work.submit(pid, lambda: self._rename_pool_port(pid, sandbox_id))
        try:
            h = self._plug(sandbox_id, network_id, ns, ovs_port, port, from_pool, shared, quiet, t0)
        except _DeadPort:
            raise
        except Exception:
            # a start that fails here has no handle, and its cleanup finds a port only through an interface or by
            # device_id, which a port without renames never carries: what this call made goes now (review of
            # rename_pool_ports: such ports stayed until the next agent start)
            dev = self.park_name(port["id"]) if CONF.agent.park_pool_ports else ovs_port
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev, check=False)
            sh("ip", "netns", "del", ns, check=False)
            pid = port["id"]
            self.work.submit(pid, lambda: self._delete_port(pid))
            raise
        finally:
            if from_pool:
                self.pool.settle(port["id"])     # plugged (its interface names its sandbox now), or deleted above
        if not shared:
            # what a ready port made after this create carries, and which creates take it ([agent] ready_ports): none
            # after a port without port security, whose groups filter nothing
            h.project_id, h.groups_asked = project_id, sorted_groups(groups)
            h.groups = _ready_groups(port)
            if CONF.agent.ready_ports:
                h.timings["ready_port"] = ready
        return h

    def _plug(self, sandbox_id: str, network_id: str, ns: str, ovs_port: str, port: dict[str, Any], from_pool: bool,
              shared: bool, quiet: bool, t0: float, user_port: bool = False, keep_name: bool = False) -> NetHandle:
        """The rest of _prepare once the sandbox has its port: namespace, interface, addresses, rules, OVN.
        `keep_name`: the OVS interface keeps the name it was given (replug: the one it had before the reboot)."""
        t_port = time.perf_counter()
        parking = bool(CONF.agent.park_pool_ports) and not user_port
        if parking and not keep_name:
            ovs_port = self.park_name(port["id"])
        fixed = ipv4_fixed_ip(port)
        subnet = self._cached("subnet:" + fixed["subnet_id"], lambda: self.neutron.subnet(fixed["subnet_id"]))
        net = self._cached("network:" + network_id, lambda: self.neutron.network(network_id))
        prefix = ipaddress.ip_network(subnet["cidr"]).prefixlen
        mtu = int(net.get("mtu") or 1442)
        ip, mac, gw = fixed["ip_address"], port["mac_address"], subnet.get("gateway_ip")
        # One `ip -batch` per namespace instead of one process per command: 7 processes instead of 13 for the
        # network of each sandbox (each costs a few ms; plug_ms was about 80 ms of a cold create, RUNLOG 12:10)
        sh("ip", "netns", "add", ns)
        _ip_batch(ns, ["link set lo up",
                       " ".join(["tuntap add dev", TAP, "mode tap", *tap_owner_args()]),
                       f"link set {TAP} address {TAP_MAC}",
                       f"addr add {TAP_IP}/30 dev {TAP}",
                       f"link set {TAP} mtu {mtu} up"])
        reused = parking and from_pool and self._unpark(ovs_port, ns, sandbox_id, port["id"])
        if not reused:
            # parking: a row left by an interface that could not be moved would make --may-exist keep it and the
            # move below fail, so a new interface every time
            fresh = ["--", "--if-exists", "del-port", CONF.agent.ovs_bridge, ovs_port] if parking else []
            sh(CONF.agent.ovs_vsctl, *fresh, "--", "--may-exist", "add-port", CONF.agent.ovs_bridge, ovs_port,
               "--", "set", "Interface", ovs_port, "type=internal",
               f"external_ids:iface-id={port['id']}", f"external_ids:attached-mac={mac}",
               "external_ids:iface-status=active", f"external_ids:vm-uuid={sandbox_id}", "external_ids:sandredu=1",
               *([f"external_ids:{USER_PORT_MARK}=1"] if user_port else []))
            sh("ip", "link", "set", ovs_port, "netns", ns)
        _ip_batch(ns, [f"link set {ovs_port} address {mac}",
                       f"link set {ovs_port} mtu {mtu} up",
                       f"addr add {ip}/{prefix} dev {ovs_port}"]
                  + ([f"route add default via {gw}"] if gw else []))
        sh("ip", "netns", "exec", ns, "sysctl", "-qw", "net.ipv4.ip_forward=1")
        dns = (subnet.get("dns_nameservers") or [None])[0]
        dport = CONF.agent.direct_port if network_id != (CONF.neutron.sandbox_network_id or None) else 0
        sh("ip", "netns", "exec", ns, "nft", "-f", "-",
           input="\n".join(nft_rules(ovs_port, ip, dns, direct_port=dport,
                                     own_cidr=str(ipaddress.ip_network(subnet["cidr"])))) + "\n")
        t_plug = time.perf_counter()
        pid = port["id"]
        # a pool port could have been deleted while it waited (RUNLOG 2026-11-07 13:26): OVN then never installs it.
        # After 2 s without ovn-installed, Neutron is asked once whether the port still exists.
        installed = self.wait_ovn_installed(ovs_port, timeout=30,
                                            gone=(lambda: not self.neutron.port_exists(pid)) if from_pool else None)
        t_up = time.perf_counter()
        if installed and not shared:
            # on a network of the owner's, its address may be one a sandbox left moments ago: peers learn the new MAC now
            announce(ns, ovs_port, ip, mac)
        if not installed:
            if from_pool and not self.neutron.port_exists(pid):
                sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, ovs_port, check=False)
                sh("ip", "netns", "del", ns, check=False)
                raise _DeadPort(pid)
            ifaces = self._iface_rows(pid)
            if from_pool and len(ifaces) > 1:
                # ovn-controller binds a port to one interface and marks only that one installed (code: ovn@v26.03.0
                # controller/binding.c:1018-1032, 2190-2207): another interface here has it (review of the check)
                LOG.warning("sandbox %s: OVN did not mark port %s installed within 30 s, and %d OVS interfaces here "
                            "carry its id (%s); deleting it and plugging a new port", sandbox_id, pid, len(ifaces),
                            _iface_text(ifaces))
                raise _BrokenPort(pid, "was never installed by OVN while another OVS interface here carries its id")
            LOG.warning("sandbox %s: OVN did not mark port %s installed within 30 s; its network may not work yet (OVS "
                        "interfaces with its id here: %s)", sandbox_id, pid, _iface_text(ifaces))
        # OVN marking the port installed did not prove it carries traffic: a recycled pool port gave every sandbox
        # that got it no egress while Neutron, OVN's northbound and its southbound (bound here) all looked right
        # (a Kolla 2026.1 cloud, reported 2026-11-15). ARP for the gateway from the port's own namespace is answered
        # by OVN's flows on this host, and needs the port's binding, flows and port security to be right.
        answered: Optional[bool] = None
        gateway_ms = None
        if installed and shared and gw and self._gateway_check_due(network_id, gw):
            t_gw = time.perf_counter()
            answered = self.gateway_answers(ns, ovs_port, mac, ip, gw, CONF.agent.gateway_check_s)
            gateway_ms = round((time.perf_counter() - t_gw) * 1000, 1)
            fails = self._gateway_answer_seen(network_id, answered)
            if answered is False:
                what = (f"sandbox {sandbox_id}: port {pid} ({ip}) got no ARP answer from its gateway {gw} within "
                        f"{CONF.agent.gateway_check_s:g} s although OVN marked it installed (OVS interfaces with its "
                        f"id here: {_iface_text(self._iface_rows(pid))})")
                if fails >= 2:
                    # two ports in a row: the gateway or this host's OVN is silent, not this port, so it is not
                    # replaced (that would only cost Neutron calls) and the check rests (review of the check)
                    LOG.warning("%s; %d ports in a row got none, so the gateway or this host's OVN is silent: using "
                                "it, not recycling it, and no gateway check on network %s for %.0f s", what, fails,
                                network_id, GATEWAY_SILENT_S)
                elif from_pool:
                    LOG.warning("%s; deleting it and plugging a new port", what)
                    raise _BrokenPort(pid, "got no ARP answer from its gateway")  # _prepare unplugs, deletes it
                else:
                    LOG.warning("%s; using it anyway and not recycling it", what)
        h = NetHandle(netns=ns, tap=TAP, ovs_port=ovs_port, port_id=port["id"], mac=mac, ip=ip, network_id=network_id,
                      user_port=user_port, cidr=str(ipaddress.ip_network(subnet["cidr"])), direct_port=dport,
                      # without renames, only a port OVN installed goes back to the pool: the zone check reads its
                      # key, which an install that never came may not have written yet (review of rename_pool_ports);
                      # and never a port whose gateway did not answer through it
                      mtu=mtu, recyclable=shared and (installed or not quiet) and answered is not False,
                      port={"id": port["id"], "mac_address": mac, "fixed_ips": port["fixed_ips"],
                            "network_id": network_id, "device_owner": PortPool.OWNER} if quiet else None)
        h.timings = {"port_create_ms": round((t_port - t0) * 1000, 1), "plug_ms": round((t_plug - t_port) * 1000, 1),
                     "ovn_installed_ms": round((t_up - t_plug) * 1000, 1), "ovn_installed": installed,
                     "port_from_pool": from_pool, "iface_reused": bool(reused),
                     "gateway_ms": gateway_ms, "gateway_answered": answered}
        return h

    # -- a saved sandbox's network across a reboot (decision D20, "Save and restore") ---------------------------------
    def netns_exists(self, sandbox_id: str) -> bool:
        """Its namespace is there: a vmm restart leaves it (and its TAP and OVS interface), a reboot does not."""
        ns, _ = self.names(sandbox_id)
        return os.path.exists(f"/run/netns/{ns}")

    def facts(self, sandbox_id: str, h: Optional[NetHandle] = None) -> Optional[dict[str, Any]]:
        """What a replug after a reboot needs, read at the save: the sandbox's Neutron port, its OVS interface's name
        and whether the port is its owner's. From its handle, else from the OVS interface carrying its id (an agent
        restarted since the sandbox started). None when neither says (none, or several: a move that failed)."""
        if h is not None and h.port_id:
            return {"port_id": h.port_id, "ovs_port": h.ovs_port, "user_port": bool(h.user_port),
                    "network_id": h.network_id, "ip": h.ip, "mac": h.mac}
        rows = [(n, e) for n, e in self._sandredu_ifaces(check=True, match=f"external_ids:vm-uuid={sandbox_id}")
                if e.get("iface-id")]
        if len(rows) != 1:
            return None
        name, ext = rows[0]
        return {"port_id": ext["iface-id"], "ovs_port": name, "user_port": bool(ext.get(USER_PORT_MARK)),
                "mac": ext.get("attached-mac")}

    def handle_again(self, sandbox_id: str) -> Optional[NetHandle]:
        """The network handle of a warm VM on the cloud's sandbox network, made again from what this host and Neutron
        say: one filled before the agent's last start, whose handle lived in the agent's memory only (redu's speed
        plan of 4 Dec 2026, S6; run 26's slowest create went cold for it). Only when its one OVS interface names a port
        and is not an owner's, its namespace is there, and Neutron says that port is on [neutron] sandbox_network_id,
        in sandredu's own project, made by sandredu for a sandbox or its pool (device_owner), bound to this host and
        with the MAC the interface carries. Never recycled (recyclable False: after a move its port is deleted, never
        handed to another sandbox) and of no project. None otherwise: the caller refuses the VM as before."""
        net_id = CONF.neutron.sandbox_network_id or None
        if net_id is None:
            return None
        f = self.facts(sandbox_id)              # None for no interface, or several (a move that failed)
        if not f or f.get("user_port") or not f.get("ovs_port") or not f.get("mac"):
            return None
        if not self.netns_exists(sandbox_id):
            return None
        port = self.neutron.find_port(f["port_id"])
        if port is None:
            return None
        why = None
        own = self.neutron.own_project_id()
        if port.get("network_id") != net_id:
            why = "it is not on the sandbox network"
        elif not own or (port.get("project_id") or port.get("tenant_id")) != own:
            why = "it is not in sandredu's own project"
        elif port.get("device_owner") not in (CONF.neutron.device_owner, PortPool.OWNER):
            why = f"its device_owner is {port.get('device_owner')!r}"
        elif port.get("binding:host_id") != self.host:
            why = "it is not bound to this host"
        elif str(port.get("mac_address") or "").lower() != str(f["mac"]).lower():
            why = "its MAC is not the one its interface carries"
        if why:
            LOG.warning("sandbox %s: its network handle is not made again from port %s: %s", sandbox_id,
                        f["port_id"], why)
            return None
        fixed = ipv4_fixed_ip(port)
        subnet = self._cached("subnet:" + fixed["subnet_id"], lambda: self.neutron.subnet(fixed["subnet_id"]))
        net = self._cached("network:" + net_id, lambda: self.neutron.network(net_id))
        ns, _ = self.names(sandbox_id)
        return NetHandle(netns=ns, tap=TAP, ovs_port=f["ovs_port"], port_id=port["id"], mac=port["mac_address"],
                         ip=fixed["ip_address"], network_id=net_id, mtu=int(net.get("mtu") or 1442), recyclable=False,
                         cidr=str(ipaddress.ip_network(subnet["cidr"])), direct_port=0,
                         timings={"handle_again": True})

    def bind_here(self, sandbox_id: str, port_id: str) -> dict[str, Any]:
        """A moving sandbox's Neutron port bound to this host (decision D26): on its new host before the replug, or on
        its old one again when the move is rolled back. Only `binding:host_id` changes (owner, device and groups stay);
        a binding Neutron refuses raises."""
        port = self.neutron.update_port(port_id, {"binding:host_id": self.host})
        if port.get("binding:vif_type") in UNBOUND_VIF_TYPES:
            raise exception.HostMisconfigured(
                reason=f"Neutron could not bind port {port_id} to the sandbox's host (binding:vif_type "
                       f"{port.get('binding:vif_type')})",
                details=f"host {self.host}, sandbox {sandbox_id}: it must be an OVN chassis of that name "
                        "(docs/network.md N1)")
        return port

    def unbind_if_here(self, port_id: str) -> None:
        """A moving sandbox's port, bound to this host by a take that was rolled back, unbound again (decision D26): only
        while it is still bound here, so a binding the old host made since stays. Nothing else of the port changes."""
        port = self.neutron.get_port(port_id)
        if port.get("binding:host_id") == self.host:
            self.neutron.update_port(port_id, {"binding:host_id": ""})

    def unplug_local(self, sandbox_id: str, ovs_port: Optional[str] = None) -> None:
        """A moving sandbox's network on this host removed without a word to Neutron (decision D26): its OVS interfaces
        and its namespace, never its port, which the other host of the move holds."""
        ns, legacy = self.names(sandbox_id)
        names = {ovs_port or legacy}
        try:
            names |= {name for name, _ext in self._sandredu_ifaces(match=f"external_ids:vm-uuid={sandbox_id}")}
        except Exception:  # noqa: BLE001 - the name from its handle (or the legacy one) still goes
            LOG.warning("sandbox %s: its OVS interfaces could not be listed; removing %s only", sandbox_id, names)
        for name in sorted(names - {""}):
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, name, check=False)
        sh("ip", "netns", "del", ns, check=False)

    def replug(self, sandbox_id: str, net: dict[str, Any]) -> NetHandle:
        """A saved sandbox's network made again after its host rebooted (decision D20): its namespace, TAP and OVS
        interface on the same Neutron port, so the same MAC and address, as _plug made them at its start. The port is
        read from Neutron (it must still be there, bound to this host); nothing is created or deleted in Neutron. A
        failure removes the namespace it made, and raises."""
        t0 = time.perf_counter()
        ns, legacy = self.names(sandbox_id)
        port = self.neutron.get_port(net["port_id"])
        network_id = port["network_id"]
        shared = network_id == (CONF.neutron.sandbox_network_id or None)
        quiet = shared and self.pool is not None and not self.pool.renames
        try:
            return self._plug(sandbox_id, network_id, ns, net.get("ovs_port") or legacy, port, False, shared, quiet,
                              t0, user_port=bool(net.get("user_port")), keep_name=True)
        except Exception:
            sh("ip", "netns", "del", ns, check=False)
            raise

    def attach(self, sandbox_id: str, old: NetHandle, network_id: str, project_id: Optional[str],
               request: Optional[dict[str, Any]] = None) -> NetHandle:
        """Move a warm VM's namespace from its port on the sandbox network onto a port of its owner's network
        `network_id`, before its claim ([api] warm_network_attach, docs/warm-networks.md sections 5 and 5a; the
        agent's attach_network). In this order:

        1. The port, as `_prepare` makes it on the cold path: the owner's own port bound to this host
           (`request["port"]`), else a new port in the owner's project with the groups the create named
           (`request["security_groups"]`, checked by the API as the owner) or the project's default group, or, with
           [agent] ready_ports, the port kept ready here for that project, network and request, as Neutron has it
           now (ReadyPorts.take; one gone or changed is not used, and the port is made instead). A port
           without port security or with allowed address pairs is moved onto as any other: step 3's flush, which
           every move needs, ends the flows from before the move, and the old address is gone from the namespace
           (22 Nov 2026: the guard that sent such ports cold went, as the review of 16150ef advised).
        2. Its OVS interface, named after the port as a parked one is (the old one keeps its name meanwhile), moved
           into the namespace and left down; then the wait for OVN to install it while the old port still holds the
           namespace.
        3. The switch: one `ip -batch` (the old interface down and without addresses, which takes its routes, then
           the new one's MAC, MTU, address and default route, and tap0's MTU when it changes) and one `nft -f` that
           replaces the namespace's four tables, in one transaction, with what `_plug` writes for the new port
           (`nft_rules`); then the namespace's conntrack table flushed, so that nothing tracked before the move is
           NATed or let through by the new rules as an established flow.
        4. The old port lets go as at a sandbox's delete, the namespace kept (`_let_go`).

        AttachRefused when step 1 or 2 failed or the port may not carry a moved VM: what they made is removed (the
        port deleted, or the owner's released), Neutron is swept for any port of the owner's still naming the VM
        (_refused), the namespace and the VM were not touched, and the VM may go back to the warm set. When that
        sweep cannot be done, Conflict instead, so that the VM is deleted rather than given back. A failed switch is
        raised as it is, a failed flush as MoveFailed, each after the new interface and port were removed: `old` still
        names the old port, and the caller destroys the VM. Each failure leaves the network to sweeps by the VM's id
        (_note_move): at its cleanup and from the report loop, for what Neutron did, or may still do, without saying.
        Step 4's failures are logged: the old interface is down and without addresses. The first line of AttachRefused,
        Conflict and MoveFailed is fixed text, and what Neutron or the kernel said goes in their `details`, which the
        API logs and never answers with; a failed switch's RuntimeError is answered without its text (it is not
        sandredu's own error: sandredu/api/app.py, _error_parts)."""
        t0 = time.perf_counter()
        ns = old.netns
        request = request or {}
        user_port = (request.get("port") or {}).get("id")
        if not old.ovs_port or not old.port_id or old.network_id == network_id:
            raise exception.AttachRefused(reason=f"sandbox {sandbox_id} has no port to move from, or is on network "
                                                 f"{network_id} already")
        if network_id == (CONF.neutron.sandbox_network_id or None):
            raise exception.AttachRefused(reason="the cloud's sandbox network is not a network to move onto")
        # 1. the port: the same calls with the same arguments as _prepare's on a network of the owner's, a port kept
        # ready for this project and these groups first ([agent] ready_ports; never for the owner's own port)
        groups = request.get("security_groups")
        ready = False
        try:
            if user_port:
                port = self.neutron.bind_user_port(user_port, sandbox_id, self.host)
            else:
                port = self.ready.take(project_id, network_id, sorted_groups(groups))
                ready = port is not None
                if port is None:
                    port = self.neutron.create_port(network_id, project_id, sandbox_id, self.host,
                                                    **({"security_groups": groups} if groups is not None else {}))
        except Exception as e:  # noqa: BLE001 - raised as AttachRefused (or Conflict) below
            # Neutron may have made or bound it all the same: after an error answer (a failure past its commit),
            # without an answer, or when create_port's own delete of an unbound port failed
            raise self._refused(sandbox_id, network_id, user_port, f"no port on network {network_id}",
                                f"{type(e).__name__}: {e}") from e
        t_port = time.perf_counter()
        pid = port["id"]
        dev = self.park_name(pid)
        # 2. its interface, and OVN's install
        try:
            fixed = ipv4_fixed_ip(port)
            subnet = self._cached("subnet:" + fixed["subnet_id"], lambda: self.neutron.subnet(fixed["subnet_id"]))
            net = self._cached("network:" + network_id, lambda: self.neutron.network(network_id))
            cidr = str(ipaddress.ip_network(subnet["cidr"]))
            prefix = ipaddress.ip_network(subnet["cidr"]).prefixlen
            mtu = int(net.get("mtu") or 1442)
            ip, mac, gw = fixed["ip_address"], port["mac_address"], subnet.get("gateway_ip")
            dns = (subnet.get("dns_nameservers") or [None])[0]
            # a row left by an interface that could not be moved would make --may-exist keep it and the move fail
            sh(CONF.agent.ovs_vsctl, "--", "--if-exists", "del-port", CONF.agent.ovs_bridge, dev,
               "--", "--may-exist", "add-port", CONF.agent.ovs_bridge, dev, "--", "set", "Interface", dev,
               "type=internal", f"external_ids:iface-id={pid}", f"external_ids:attached-mac={mac}",
               "external_ids:iface-status=active", f"external_ids:vm-uuid={sandbox_id}", "external_ids:sandredu=1",
               *([f"external_ids:{USER_PORT_MARK}=1"] if user_port else []))
            sh("ip", "link", "set", dev, "netns", ns)
            t_plug = time.perf_counter()
            # 30 s as _plug; a port OVN did not install by then is used with a warning, as a cold create's new port
            # is (the cold path would only wait again)
            installed = self.wait_ovn_installed(dev, timeout=30)
        except Exception as e:  # noqa: BLE001 - raised as AttachRefused (or Conflict) below
            self._drop_new(ns, dev, pid, bool(user_port))
            raise self._refused(sandbox_id, network_id, user_port, f"no interface for port {pid}",
                                f"{type(e).__name__}: {e}") from e
        t_up = time.perf_counter()
        if not installed:
            LOG.warning("sandbox %s: OVN did not mark port %s installed within 30 s; its network may not work yet (OVS "
                        "interfaces with its id here: %s)", sandbox_id, pid, _iface_text(self._iface_rows(pid)))
        # a move is always onto a network of the owner's: its namespace gets the direct port's rule (docs/direct.md)
        dport = CONF.agent.direct_port
        # 3. the switch
        cmds = [f"link set {old.ovs_port} down", f"addr flush dev {old.ovs_port}",
                f"link set {dev} address {mac}", f"link set {dev} mtu {mtu} up", f"addr add {ip}/{prefix} dev {dev}"]
        if gw:
            cmds.append(f"route replace default via {gw} dev {dev}")
        if mtu != old.mtu:
            cmds.append(f"link set {TAP} mtu {mtu}")
        try:
            _ip_batch(ns, cmds)
            sh("ip", "netns", "exec", ns, "nft", "-f", "-",
               input="\n".join(REPLACE_TABLES + nft_rules(dev, ip, dns, direct_port=dport, own_cidr=cidr)) + "\n")
        except Exception:
            self._drop_new(ns, dev, pid, bool(user_port))
            self._note_move(sandbox_id, network_id, user_port)      # a drop that failed leaves the port to a sweep
            raise
        # Flows the namespace tracked before the move (a running warm VM's, NATed to the old address) would be let
        # through by the new filter as established; flushed, every packet from here on is a new flow under the new
        # rules (security review of 5e125f5..5c7f3c8, finding 6). A flush that fails fails the move, as a failed
        # switch does: no flow from before the move outlives it, whatever the port (review of 5704c9e)
        try:
            conntrack_flush(ns)
        except Exception as e:  # noqa: BLE001 - raised as MoveFailed, after the new interface and port went
            self._drop_new(ns, dev, pid, bool(user_port))
            self._note_move(sandbox_id, network_id, user_port)
            raise exception.MoveFailed(
                reason="its connections from before the move could not be cleared",
                details=f"sandbox {sandbox_id}: the conntrack flush in namespace {ns} after the move onto network "
                        f"{network_id} failed: {type(e).__name__}: {e}") from e
        t_switch = time.perf_counter()
        # its new address may be one a sandbox left moments ago: peers learn the new MAC now (announce)
        announce(ns, dev, ip, mac)
        # 4. the old port
        try:
            self._let_go(ns, old)
        except Exception:  # noqa: BLE001 - the claim goes on: the old interface is down and without addresses
            LOG.warning("sandbox %s: letting go of its old port %s after its move to network %s failed; the agent's "
                        "next start finds what is left", sandbox_id, old.port_id, network_id, exc_info=True)
        t_old = time.perf_counter()
        h = NetHandle(netns=ns, tap=TAP, ovs_port=dev, port_id=pid, mac=mac, ip=ip, network_id=network_id, mtu=mtu,
                      recyclable=False, user_port=bool(user_port), cidr=cidr, project_id=project_id, direct_port=dport,
                      groups=None if user_port else _ready_groups(port),
                      groups_asked=None if user_port else sorted_groups(groups))
        h.timings = {"attach": True, "port_create_ms": round((t_port - t0) * 1000, 1),
                     "plug_ms": round((t_plug - t_port) * 1000, 1),
                     "ovn_installed_ms": round((t_up - t_plug) * 1000, 1), "ovn_installed": installed,
                     "switch_ms": round((t_switch - t_up) * 1000, 1),
                     "old_port_ms": round((t_old - t_switch) * 1000, 1),
                     "mtu_changed": mtu != old.mtu, "conntrack_flushed": True,
                     # the port step took a port kept ready ([agent] ready_ports) rather than making one
                     **({"ready_port": ready} if CONF.agent.ready_ports else {})}
        return h

    def ready_after(self, h: NetHandle, alive: Callable[[str, str], bool]) -> bool:
        """The agent answered a create onto `h`'s network: a port kept ready for the next one there, made in the
        background ([agent] ready_ports, ReadyPorts.offer). Never for the owner's own port, the sandbox network, or a
        port whose groups Neutron did not report. `alive(project, network)`: whether a sandbox of that project has its
        port on that network here."""
        if h.user_port:
            return False
        return self.ready.offer(h.project_id, h.network_id, h.groups_asked, h.groups, alive)

    def ready_released(self, h: NetHandle, alive: Callable[[str, str], bool]) -> bool:
        """A sandbox whose port was `h`'s ended here: the ready port of its project and network goes when no sandbox
        of that project is left on that network here (ReadyPorts.release)."""
        if not h.project_id or not h.network_id:
            return False
        return self.ready.release(h.project_id, h.network_id, alive)

    def _refused(self, sandbox_id: str, network_id: str, user_port: Optional[str], reason: str,
                 details: Optional[str] = None) -> exception.SandreduException:
        """The error a move ends with when nothing on the host was changed: AttachRefused once Neutron was swept for a
        port of the owner's that still names the VM (_sweep_owner_ports: made despite an error answer or without
        one, or left by a delete or a release that failed), so that the VM can go back to the warm set with nothing of
        the owner's (security review of 5e125f5..5c7f3c8, finding 5). Conflict when the sweep could not be done
        (Neutron did not answer): the API then deletes the VM instead of giving it back. Either way the network is
        swept again by the VM's id later (_note_move): a port that Neutron commits after this sweep, or that names a
        VM deleted without one, goes then (security review of 5704c9e, Low 4).

        `reason` is fixed text, the first line of either error and all a caller may read; what Neutron said, and the
        sweep's failure, go in `details`, which the API logs and never answers with (security review of 5704c9e,
        Low 1: a create on the owner's own port was answered with Neutron's internal URL)."""
        self._note_move(sandbox_id, network_id, user_port)
        try:
            self._sweep_owner_ports(sandbox_id, network_id, user_port)
        except Exception as e:  # noqa: BLE001
            LOG.warning("sandbox %s: after its refused move onto network %s, Neutron could not be asked whether a port "
                        "of the owner's still names it (%s); deleting the VM instead of giving it back", sandbox_id,
                        network_id, e)
            more = f"sandbox {sandbox_id}: the sweep of network {network_id} failed: {type(e).__name__}: {e}"
            return exception.Conflict(
                reason=f"{reason}, and whether a port on that network still names the warm VM could not be checked: "
                       "the VM is deleted; try again",
                details=f"{details}; {more}" if details else more)
        return exception.AttachRefused(reason=reason, **({"details": details} if details else {}))

    def _sweep_owner_ports(self, sandbox_id: str, network_id: str, user_port: Optional[str],
                           keep: Optional[str] = None) -> None:
        """Before a refused move gives its VM back, and again later (sweep_moves): the owner's own port released when
        it is still bound to the VM, and every port sandredu made on the owner's network that names the VM deleted
        (found by the VM's id on that network only: with rename_pool_ports the VM's own pool port carries the same id,
        on the sandbox network). Never `keep`, the port the VM has now (a later move onto the same network). Raises
        when Neutron does not answer or a release or delete fails."""
        if user_port:
            if user_port == keep:
                return
            p = self.neutron.find_port(user_port)
            if p is not None and p.get("device_id") == sandbox_id and p.get("device_owner") == USER_PORT_OWNER:
                self.neutron.release_user_port(user_port)
            return
        for p in self.neutron.list_ports(device_id=sandbox_id, network_id=network_id,
                                         device_owner=CONF.neutron.device_owner):
            if p["id"] != keep:
                self.neutron.delete_port(p["id"])

    MOVE_SWEEP_AFTER_S = 60.0        # at least, after a failed move: twice [neutron] timeout's default
    MOVE_SWEEP_RETRY_S = 60.0
    MOVE_SWEEP_FOR_S = 3600.0

    def _sweep_after(self) -> float:
        """How long after a failed move Neutron may still commit a port create or bind the agent gave up on: twice
        the client's timeout ([neutron] timeout), MOVE_SWEEP_AFTER_S at least."""
        return max(self.MOVE_SWEEP_AFTER_S, 2 * float(getattr(CONF.neutron, "timeout", None) or 0))

    def _has_moves(self, sandbox_id: str) -> bool:
        with self._failed_lock:
            return bool(self._moves.get(sandbox_id))

    def _note_move(self, sandbox_id: str, network_id: str, user_port: Optional[str]) -> None:
        """A move of the VM onto `network_id` failed or was refused: what Neutron did there for it without saying (a
        port made or bound after an answer that never came, a rollback's delete that failed) is swept by the VM's id
        at its cleanup and from the report loop (sweep_moves, moves_due)."""
        now = time.monotonic()
        with self._failed_lock:
            self._moves.setdefault(sandbox_id, {})[(network_id, user_port)] = [now, 0.0]

    def sweep_moves(self, sandbox_id: str, keep: Optional[str] = None) -> int:
        """The networks a move of the VM failed or was refused on (_note_move), swept by its id again
        (_sweep_owner_ports), never `keep`, the port the VM has now. A network's record goes once a sweep succeeded
        _sweep_after() after the failure, when nothing Neutron was still doing for the VM can come later; until then,
        and after a failed sweep, it stays for the report loop (moves_due). Returns how many networks were swept;
        raises the first failure."""
        now = time.monotonic()
        with self._failed_lock:
            recs = {k: list(v) for k, v in (self._moves.get(sandbox_id) or {}).items()}
        for key, (first, _last) in recs.items():
            with self._failed_lock:
                rec = (self._moves.get(sandbox_id) or {}).get(key)
                if rec is not None:
                    rec[1] = now                    # a failed sweep waits MOVE_SWEEP_RETRY_S too
            self._sweep_owner_ports(sandbox_id, key[0], key[1], keep=keep)
            if now - first >= self._sweep_after():
                with self._failed_lock:
                    nets = self._moves.get(sandbox_id) or {}
                    if nets.get(key, [None])[0] == first:            # not failed again meanwhile
                        nets.pop(key, None)
                    if not nets:
                        self._moves.pop(sandbox_id, None)
        return len(recs)

    def moves_due(self) -> list[str]:
        """The VMs a sweep of the networks their moves failed on is due for (for the report loop): _sweep_after()
        after the failure and MOVE_SWEEP_RETRY_S after the last sweep. Records older than MOVE_SWEEP_FOR_S are given
        up with a warning (the next agent start's garbage collection deletes what names a VM that is gone)."""
        now = time.monotonic()
        due = []
        with self._failed_lock:
            for sid in list(self._moves):
                nets = self._moves[sid]
                for key in [k for k, (first, _last) in nets.items() if now - first > self.MOVE_SWEEP_FOR_S]:
                    LOG.warning("sandbox %s: giving up sweeping network %s after its failed move; the next agent "
                                "start's garbage collection finds what is left", sid, key[0])
                    del nets[key]
                if not nets:
                    del self._moves[sid]
                elif any(now - first >= self._sweep_after() and now - last >= self.MOVE_SWEEP_RETRY_S
                         for first, last in nets.values()):
                    due.append(sid)
        return due

    def _drop_port(self, port_id: str, user_port: bool) -> None:
        """A port a move made or bound, given back at once (not queued: a create that takes the cold path next binds
        the same owner's port again): deleted, or released for the owner's own port. Failures are logged; the sweep
        that follows (_refused) tries again."""
        if user_port:
            self._release_user_port(port_id)
        else:
            self._delete_port(port_id)

    def _drop_new(self, ns: str, dev: str, port_id: str, user_port: bool) -> None:
        """What a move made, removed before its error is raised: the new interface (from OVS, and from the namespace in
        case OVS left the device there) and the new port (_drop_port)."""
        sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev, check=False)
        sh("ip", "-n", ns, "link", "del", dev, check=False)
        self._drop_port(port_id, user_port)

    def _let_go(self, ns: str, old: NetHandle) -> None:
        """The old port after a move, as cleanup() lets a deleted sandbox's port go, with the namespace kept: its
        interface parked (with [agent] park_pool_ports, unbound from OVN) or removed, then the port back to the pool,
        which without renames takes it only once OVN released its conntrack zone (PortPool._check_zones), or
        deleted."""
        port_id, dev = old.port_id, old.ovs_port
        recycle = bool(port_id and old.recyclable and old.network_id and self.pool is not None
                       and CONF.agent.port_recycle and not old.user_port)
        parked = bool(recycle and CONF.agent.park_pool_ports and dev == self.park_name(port_id)
                      and self._park(dev, ns, port_id))
        if not parked:
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev, check=False)
            sh("ip", "-n", ns, "link", "del", dev, check=False)
        if recycle and self.pool.give_back(old.network_id, port_id, port=old.port):
            return
        if parked:
            # the pool had no room after all: the interface goes with the port
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev, check=False)
        if old.user_port:
            self.work.submit(port_id, lambda: self._release_user_port(port_id))
        else:
            self.work.submit(port_id, lambda: self._delete_port(port_id))

    def _gateway_answer_seen(self, network_id: str, answered: Optional[bool]) -> int:
        """Counts ports in a row on `network_id` that got no answer (an answer resets it) and rests the check there
        for GATEWAY_SILENT_S from the second on; returns the count."""
        with self._gw_lock:
            if answered is True:
                self._gw_fails.pop(network_id, None)
                return 0
            if answered is None:
                return self._gw_fails.get(network_id, 0)
            fails = self._gw_fails[network_id] = self._gw_fails.get(network_id, 0) + 1
            if fails >= 2:
                self._gw_silent_until[network_id] = time.monotonic() + GATEWAY_SILENT_S
            return fails

    def _gateway_check_due(self, network_id: str, gw: str) -> bool:
        """Whether a port on `network_id` is to be checked at its gateway: [agent] gateway_check_s on, the check not
        resting on that network, and a Neutron port holding the gateway's address (a network without a router, or
        whose gateway is outside Neutron, would fail every port). An unknown answer (Neutron did not answer) skips
        the check rather than risk deleting good ports."""
        if CONF.agent.gateway_check_s <= 0 or time.monotonic() < self._gw_silent_until.get(network_id, 0.0):
            return False
        try:
            held = bool(self._cached(f"gateway:{network_id}:{gw}",
                                     lambda: self.neutron.has_port_with_ip(network_id, gw)))
        except Exception as e:  # noqa: BLE001 - not cached: the next port asks again
            LOG.debug("whether a port holds the gateway %s of network %s is unknown (%s); not checking", gw,
                      network_id, e)
            return False
        if not held and (network_id, gw) not in self._gw_unheld_logged:
            self._gw_unheld_logged.add((network_id, gw))
            LOG.info("no Neutron port holds the gateway %s of network %s (no router there?): its ports are not "
                     "checked at their gateway ([agent] gateway_check_s)", gw, network_id)
        return held

    def gateway_answers(self, ns: str, dev: str, mac: str, ip: str, gw: str, timeout: float) -> Optional[bool]:
        """True once `gw` answers an ARP request sent from `dev` (`mac`, `ip`) in namespace `ns`; False when nothing
        answered within `timeout` seconds; None when the request could not be sent at all (the port is then used as
        before the check existed). The request goes out again after 50, 100, 200 and then every 400 ms."""
        try:
            s = _socket_in_netns(ns, socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP))
        except Exception as e:  # noqa: BLE001
            self._cannot_check(e)
            return None
        try:
            s.bind((dev, 0))                    # protocol 0 keeps the socket's own (ARP)
            request = _arp_request(mac, ip, gw)
            now = time.monotonic()
            deadline, send_at, gap = now + timeout, now, ARP_FIRST_GAP_S
            while True:
                now = time.monotonic()
                if now >= deadline:
                    return False
                if now >= send_at:
                    s.send(request)
                    send_at, gap = now + gap, min(gap * 2, ARP_MAX_GAP_S)
                s.settimeout(max(0.001, min(send_at, deadline) - now))
                try:
                    frame = s.recv(2048)
                except socket.timeout:
                    continue
                if _is_arp_reply(frame, gw, ip):
                    return True
        except (OSError, ValueError) as e:     # ValueError: an address the frame cannot carry
            self._cannot_check(e)
            return None
        finally:
            s.close()

    def _cannot_check(self, e: BaseException) -> None:
        if not self._gw_cannot_check_logged:
            self._gw_cannot_check_logged = True
            LOG.warning("ports cannot be checked at their gateway ([agent] gateway_check_s): %s; they are used "
                        "unchecked (logged once)", e)
        else:
            LOG.debug("gateway check not possible: %s", e)

    def _iface_rows(self, port_id: str) -> list[tuple[str, str]]:
        """(name, ofport) of the OVS interfaces here whose iface-id is `port_id`; none when OVS does not answer. With
        two, OVN binds the port to the first in the bridge's order on a full recompute and to the newest on an
        incremental one (code: ovn@v26.03.0 controller/binding.c:2190-2207 and 2489-2498)."""
        out = sh(CONF.agent.ovs_vsctl, "--timeout=5", "--format=csv", "--no-headings", "--columns=name,ofport", "find",
                 "Interface", f"external_ids:iface-id={port_id}", check=False)
        rows = [line.replace('"', "").split(",") for line in out.splitlines() if line.strip()]
        return [(r[0], r[1] if len(r) > 1 else "?") for r in rows]


    def _rename_pool_port(self, port_id: str, sandbox_id: str) -> None:
        try:
            self.neutron.update_port(port_id, {"device_owner": CONF.neutron.device_owner, "device_id": sandbox_id,
                                               "name": f"sandredu-{sandbox_id[:8]}"})
        except Exception:  # noqa: BLE001 - the port works either way; GC and adoption check interfaces in use
            LOG.warning("renaming pool port %s to sandbox %s failed", port_id, sandbox_id, exc_info=True)

    def _sandredu_ifaces(self, check: bool = False, match: str = "external_ids:sandredu=1",
                         ) -> list[tuple[str, dict[str, str]]]:
        """(name, external_ids) of every OVS interface sandredu made on this host (or every one `match` finds).
        `check`: raise when OVS does not answer, instead of answering none (a prune or an adoption that saw no
        interfaces did the wrong thing)."""
        import csv

        out = sh(CONF.agent.ovs_vsctl, "--format=csv", "--no-headings", "--columns=name,external_ids", "find",
                 "Interface", match, check=check) or ""
        rows = []
        for rec in csv.reader(out.splitlines()):
            if len(rec) < 2:
                continue
            ext = {k: v.strip('"') for k, v in re.findall(r'([\w-]+)=("[^"]*"|[^,}]*)', rec[1])}
            rows.append((rec[0].strip('"'), ext))
        return rows

    def ports_in_use(self) -> set[str]:
        """Neutron port ids plugged into OVS on this host for a sandbox (iface-id of sandredu's interfaces). A parked
        interface is not in use: its port is a pool port to adopt ([agent] park_pool_ports)."""
        return {ext["iface-id"] for _name, ext in self._sandredu_ifaces(check=True)
                if ext.get("iface-id") and ext.get("vm-uuid") != PARKED}

    def zones_released(self, port_ids: set[str]) -> set[str]:
        """Those of `port_ids` that have no conntrack zone on this host: ovn-controller keeps one as the key
        `ct-zone-<port id>` in the integration bridge's external_ids (seen in the VM with OVN 26.03.0, 2026-11-08)
        and deletes it once the zone's flush is confirmed (PortPool._check_zones). Raises when OVS does not
        answer."""
        out = sh(CONF.agent.ovs_vsctl, "get", "Bridge", CONF.agent.ovs_bridge, "external_ids")
        zoned = set(re.findall(r'ct-zone-([^"=,\s{}]+)', out))
        return {p for p in port_ids if p not in zoned}

    def prune_parked(self) -> int:
        """At agent start, after the pool adopted its ports: parked interfaces go unless parking is on and the pool
        holds their port (adoption deletes extra pool ports; with parking off, a parked interface would claim the
        same port as the interface made for its next sandbox)."""
        n = 0
        for name, ext in self._sandredu_ifaces(check=True):
            if ext.get("vm-uuid") != PARKED:
                continue
            port_id = ext.get("sandredu-port") or ext.get("iface-id", "")
            if CONF.agent.park_pool_ports and self.pool is not None and self.pool.holds(port_id):
                continue
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, name, check=False)
            n += 1
        return n

    def wait_ovn_installed(self, ovs_port: str, timeout: float,
                           gone: Optional[Callable[[], bool]] = None, probe_after: float = 2.0) -> bool:
        """True once ovn-controller marked the OVS interface installed. `gone`, asked once after `probe_after`
        seconds, ends the wait early when the port no longer exists."""
        start = time.monotonic()
        deadline = start + timeout
        probed = gone is None
        while time.monotonic() < deadline:
            out = sh(CONF.agent.ovs_vsctl, "--if-exists", "get", "Interface", ovs_port,
                     "external_ids:ovn-installed", check=False)
            if out.strip('"') == "true":
                return True
            if not probed and time.monotonic() - start >= probe_after:
                probed = True
                if gone():
                    return False
            time.sleep(0.02)
        return False

    def garbage_collect(self, live: set[str]) -> dict[str, int]:
        """Remove sandbox namespaces, OVS ports and Neutron ports on this host that belong to no live sandbox.

        Run at agent start (no fill can be in flight then): a crash or a container restart leaves them behind.
        """
        out = {"netns": 0, "ovs": 0, "ports": 0, "released": 0}
        live_short = {sid.replace("-", "")[:11] for sid in live}
        for line in sh("ip", "netns", "list", check=False).splitlines():
            name = line.split()[0] if line.strip() else ""
            if (name.startswith("sbx-") and name[4:] not in live_short) or name.startswith("sbt-"):
                sh("ip", "netns", "del", name, check=False)
                out["netns"] += 1
        for name, ext in self._sandredu_ifaces():
            if name.startswith("sb"):
                stale = name[2:] not in live_short
            elif name.startswith("sp"):
                # named after its port ([agent] park_pool_ports): a live sandbox's, or parked (prune_parked decides
                # once the pool has adopted its ports)
                stale = ext.get("vm-uuid") not in live and ext.get("vm-uuid") != PARKED
            else:
                stale = False
            if stale:
                sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, name, check=False)
                out["ovs"] += 1
        # ready ports an earlier run left ([agent] ready_ports): due from here until one pass of their purge completes,
        # and tried again from the report loop when this one does not (ReadyPorts.retry)
        self.ready.purge_started()
        try:
            # never a port an interface here uses: what Neutron says (device_id) can lag behind what the host does,
            # for instance while a rename is queued or after one failed
            in_use = self.ports_in_use()
            r = self.neutron.adapter.get(f"/v2.0/ports?device_owner={CONF.neutron.device_owner}"
                                         f"&binding:host_id={self.host}").json()
            ports = r.get("ports", [])
            # a port kept ready, or one a sandbox took: only the ready ports' code deletes it, every one of this host's
            # that no interface here uses, each on its own (one failure stops none of the others)
            gone = self.ready.purge_listed([p for p in ports if p.get("device_id") == ReadyPorts.READY], in_use)
            if gone:
                out["ready"] = gone
            for p in ports:
                if p.get("device_id") == ReadyPorts.READY:
                    continue
                if p.get("device_id") not in live and p["id"] not in in_use:
                    self.neutron.delete_port(p["id"])
                    out["ports"] += 1
            # owners' own ports of sandboxes that are gone: released, never deleted
            r = self.neutron.adapter.get(f"/v2.0/ports?device_owner={USER_PORT_OWNER}"
                                         f"&binding:host_id={self.host}").json()
            for p in r.get("ports", []):
                if p.get("device_id") not in live and p["id"] not in in_use:
                    self.neutron.release_user_port(p["id"])
                    out["released"] += 1
        except Exception as e:  # noqa: BLE001
            LOG.warning("neutron port GC skipped: %s", e)
        return out

    def cleanup(self, sandbox_id: str, port_id: Optional[str], recycle_network: Optional[str] = None,
                ovs_port: Optional[str] = None, port: Optional[dict[str, Any]] = None,
                user_port: bool = False) -> None:
        """Unplug the sandbox and delete its port, or, for a port of the shared sandbox network
        (`recycle_network`), hand it back to the pool when there is room ([agent] port_recycle); with [agent]
        park_pool_ports its OVS interface goes along, parked. `ovs_port`: the interface's name from the sandbox's
        NetHandle (named after the port when parking); `port`: the handle's port attributes, which let the pool take
        it back without a Neutron call ([agent] rename_pool_ports off). `user_port`: `port_id` is the owner's own
        port, released (unbound) instead of deleted.

        A VM a move of which failed or was refused (_note_move) has the networks of those moves swept by its id first:
        a port Neutron made or bound for it there without saying goes with it, not at the next agent start, and the
        owner's own port is free again at once (security review of 5704c9e, Low 4). Never the port of its handle,
        which goes below; a sweep that fails is logged and tried again from the report loop (moves_due)."""
        if self._has_moves(sandbox_id):
            try:
                self.sweep_moves(sandbox_id, keep=port_id)
            except Exception as e:  # noqa: BLE001 - the records stay; the cleanup goes on
                LOG.warning("sandbox %s: sweeping the networks its failed moves were onto failed (%s); the report loop "
                            "tries again", sandbox_id, e)
        ns, legacy = self.names(sandbox_id)
        dev = ovs_port or legacy
        recycle = bool(port_id and recycle_network and self.pool is not None and CONF.agent.port_recycle
                       and not user_port)
        iface_ports: set[str] = set()
        user_ports: set[str] = set()
        if ovs_port is None:
            # no handle (a sandbox from before an agent restart, a start that failed after plugging): the interfaces
            # that carry its id, read before any is removed. One may be named after its port: removed before its
            # namespace takes the device along, or its OVS row stays (review of park_pool_ports). And without renames
            # ([agent] rename_pool_ports) only an interface says which port was the sandbox's: read with a checked
            # call, and kept until the port is deleted, so that a try that fails later can be run again (review of
            # rename_pool_ports)
            found = self._sandredu_ifaces(check=True, match=f"external_ids:vm-uuid={sandbox_id}")
            # an owner's own port is released, never deleted: kept out of the ports deleted here and of those a retry
            # deletes (_cleanup_ports)
            user_ports = {ext["iface-id"] for _name, ext in found if ext.get(USER_PORT_MARK) and ext.get("iface-id")}
            iface_ports = {ext["iface-id"] for _name, ext in found if ext.get("iface-id")} - user_ports
            with self._failed_lock:
                now = time.monotonic()
                for sid in [k for k, (_ids, t) in self._cleanup_ports.items() if now - t > 3600]:
                    del self._cleanup_ports[sid]
                iface_ports |= self._cleanup_ports.get(sandbox_id, (set(), now))[0]
                if iface_ports:
                    self._cleanup_ports[sandbox_id] = (set(iface_ports), now)
            for name in {name for name, _ext in found} - {"", dev}:
                sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, name, check=False)
        # parked before the port goes back: from then on the pool may hand it to the next sandbox
        parked = bool(recycle and CONF.agent.park_pool_ports and dev == self.park_name(port_id)
                      and self._park(dev, ns, port_id))
        if not parked:
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev, check=False)
        sh("ip", "netns", "del", ns, check=False)
        if user_port and port_id:
            self.work.submit(port_id, lambda: self._release_user_port(port_id))
            return
        if recycle and self.pool.give_back(recycle_network, port_id, port=port):
            return
        if parked:
            # the pool had no room after all: the interface goes with the port
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, dev, check=False)
        if port_id:
            # off the delete's path, after any rename still queued for this port (an agent that stops first
            # leaves the port to its garbage collection at the next start)
            self.work.submit(port_id, lambda: self._delete_port(port_id))
            return
        # the agent restarted since this sandbox was built, so it no longer knows the port: find it in Neutron by
        # the sandbox id it carries as device_id (issue #3: the port leaked until the next agent start), and through
        # its interface (a port without renames carries no sandbox id). A failure here raises: the agent records the
        # cleanup as failed and runs it again (eighth review: it was taken for "no port", and the port stayed until
        # the next agent start); a port only its interface named, now removed, is then adopted or deleted at the
        # next agent start
        user_ports |= {p["id"] for p in self.neutron.list_ports(device_id=sandbox_id, device_owner=USER_PORT_OWNER)}
        for pid in sorted(user_ports):
            self._release_user_port(pid)
        found_ids = {p["id"] for p in self.neutron.list_ports(device_id=sandbox_id,
                                                              device_owner=CONF.neutron.device_owner)} - user_ports
        # never a port another interface here carries: a leftover row of this sandbox (its unplug failed unseen)
        # still names a port the pool has since given to the next sandbox, and that one's interface, named after
        # the port with park_pool_ports, would go too (review of rename_pool_ports)
        others = {ext.get("iface-id") or ext.get("sandredu-port") for _name, ext in self._sandredu_ifaces(check=True)
                  if ext.get("vm-uuid") != sandbox_id}
        ids = [pid for pid in sorted(found_ids | iface_ports)
               if pid not in others and pid not in user_ports and not (self.pool is not None and self.pool.holds(pid))]
        for pid in ids:
            # with park_pool_ports the interface was named after the port: its OVS row outlives the namespace
            sh(CONF.agent.ovs_vsctl, "--if-exists", "del-port", CONF.agent.ovs_bridge, self.park_name(pid),
               check=False)
            self.neutron.delete_port(pid)
        with self._failed_lock:
            self._cleanup_ports.pop(sandbox_id, None)

    def _release_user_port(self, port_id: str) -> None:
        """An owner's port given back off the delete's path. A failure is logged: the next agent start's garbage
        collection releases it (it still names this host and a sandbox that is gone)."""
        try:
            self.neutron.release_user_port(port_id)
        except Exception as e:  # noqa: BLE001
            LOG.warning("releasing port %s failed (%s); the next agent start releases it", port_id, e)

    def _delete_port(self, port_id: str) -> None:
        """A port delete off the delete's path: a failure is tried again by retry_failed_deletes."""
        try:
            self.neutron.delete_port(port_id)
        except Exception as e:  # noqa: BLE001
            LOG.warning("delete port %s: %s; trying again in a minute", port_id, e)
            now = time.monotonic()
            with self._failed_lock:
                first = self._failed_deletes.get(port_id, (now, now))[0]
                self._failed_deletes[port_id] = (first, now)
            return
        with self._failed_lock:
            self._failed_deletes.pop(port_id, None)

    DELETE_RETRY_S = 60.0
    DELETE_RETRY_FOR_S = 3600.0

    def retry_failed_deletes(self) -> int:
        """Port deletes that failed (Neutron did not answer), again once a minute for an hour after the first failure;
        after that the next agent start's garbage collection finds them (eighth review: a failed background delete
        was only logged). Called from the agent's report loop; returns how many were queued."""
        now = time.monotonic()
        with self._failed_lock:
            for pid in [p for p, (first, _last) in self._failed_deletes.items() if now - first > self.DELETE_RETRY_FOR_S]:
                LOG.warning("giving up on deleting port %s; the next agent start's garbage collection finds it", pid)
                del self._failed_deletes[pid]
            due = [p for p, (_first, last) in self._failed_deletes.items() if now - last >= self.DELETE_RETRY_S]
            for pid in due:                                  # not queued again while this attempt waits
                self._failed_deletes[pid] = (self._failed_deletes[pid][0], now)
        for pid in due:
            self.work.submit(pid, lambda pid=pid: self._delete_port(pid))
        # and the ready ports' own ([agent] ready_ports), each looked at before its delete
        return len(due) + self.ready.retry()

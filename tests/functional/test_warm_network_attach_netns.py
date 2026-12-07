"""NetworkManager.attach with its real `ip` and `nft` commands (docs/warm-networks.md, section 8). In a user, network
and mount namespace of the test's own (`unshare -rnm`, with a tmpfs on /run so that `ip netns add` works there), the
agent's own `prepare` makes a warm VM's namespace for a port on the sandbox network, and `attach` moves it onto a
port of an owner's network. Then `_plug` makes a second namespace for that new port, as a cold create would. The two
namespaces must then have the same links, addresses, routes, forwarding and nft ruleset (the name of the port's
interface aside), and the old interface must be gone from the moved one (removed, or parked in sbpark down and
without addresses). Open vSwitch is played by a script that makes a dummy device for each port it adds and removes
it again wherever it is. Nothing on the host changes. Skipped where unprivileged user namespaces, dummy devices or
nft are not available."""

import json
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PYTHONPATH": str(ROOT), "LANG": "C.UTF-8"}
# /run of the test's own mount namespace becomes a tmpfs (where `ip netns add` keeps namespaces), then the command runs
IN_NS = ["unshare", "-rnm", "sh", "-c", 'mount -t tmpfs sandredu-test /run && exec "$0" "$@"']


def _possible() -> bool:
    if not all(shutil.which(c) for c in ("unshare", "ip", "nft", "mount")):
        return False
    r = subprocess.run(IN_NS + ["sh", "-c", "ip netns add t && ip -n t link add d0 type dummy && "
                                            "ip netns exec t nft list ruleset"],
                       capture_output=True, timeout=30, env=ENV)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not _possible(), reason="needs unshare -rnm, a tmpfs mount there, ip netns, dummy "
                                                        "devices and nft (unprivileged user namespaces)")

# ovs-vsctl for the test: add-port makes a dummy device of that name in this namespace (an OVS internal port is born in
# the host's root namespace), del-port removes the device wherever it is, as OVS removes a port's device; ovn-installed
# reads true; set, remove and find change nothing here
FAKE_OVS = r'''
import os, subprocess, sys
a = sys.argv[1:]
ip = lambda *x: subprocess.run(["ip", *x], capture_output=True, text=True)

def delete(name):
    if ip("link", "del", name).returncode != 0:
        for ns in os.listdir("/run/netns"):
            ip("-n", ns, "link", "del", name)

if "add-port" in a:
    i = a.index("add-port")
    if "del-port" in a[:i]:
        delete(a[a.index("del-port") + 2])
    r = ip("link", "add", a[i + 2], "type", "dummy")
    sys.exit(r.returncode)
if "del-port" in a:
    delete(a[a.index("del-port") + 2])
elif "get" in a and any("ovn-installed" in x for x in a):
    print('"true"')
'''

# runs inside IN_NS: argv[1] the fake ovs-vsctl, argv[2] "park" for [agent] park_pool_ports with a port pool
SCRIPT = r'''
import json, os, socket, struct, subprocess, sys, threading, time
from sandredu.conf import CONF
CONF([], project="sandredu", default_config_files=[])
import sandredu.agent.network as netmod

park = sys.argv[2] == "park"
CONF.set_override("ovs_vsctl", sys.argv[1], group="agent")
CONF.set_override("sandbox_network_id", "sbx-net", group="neutron")
CONF.set_override("gateway_check_s", 0, group="agent")
CONF.set_override("park_pool_ports", park, group="agent")
SUBNETS = {"sub-sbx": {"cidr": "198.51.100.0/24", "gateway_ip": "198.51.100.1", "dns_nameservers": ["198.51.100.2"]},
           "sub-own": {"cidr": "203.0.113.0/24", "gateway_ip": "203.0.113.1", "dns_nameservers": ["203.0.113.2"]}}


class Neutron:
    def __init__(self):
        self.n, self.lock, self.ports, self.deleted = 0, threading.Lock(), {}, []

    def create_port(self, network_id, project_id, sandbox_id, host, device_owner=None, security_groups=None):
        with self.lock:
            self.n += 1
            n = self.n
        own = network_id != "sbx-net"
        p = {"id": f"{n:08x}-1111-4222-8333-{n:012x}", "mac_address": f"fa:16:3e:00:00:{n:02x}",
             "network_id": network_id, "fixed_ips": [{"subnet_id": "sub-own" if own else "sub-sbx",
                                                      "ip_address": ("203.0.113." if own else "198.51.100.") + str(10 + n)}]}
        self.ports[p["id"]] = p
        return p

    def subnet(self, sid):
        return SUBNETS[sid]

    def network(self, nid):
        return {"mtu": 1442 if nid == "sbx-net" else 1450}

    def delete_port(self, port_id):
        self.deleted.append(port_id)

    def port_exists(self, port_id):
        return True

    def update_port(self, port_id, values):
        return {**self.ports[port_id], **values}

    def security_group_ids(self):
        return []


def run(*a):
    return subprocess.run(a, check=True, capture_output=True, text=True).stdout


def ct_count(ns):
    """The conntrack entries of namespace `ns`, counted from a ctnetlink dump (no conntrack binary here)."""
    s = netmod._socket_in_netns(ns, socket.AF_NETLINK, socket.SOCK_RAW, netmod.NETLINK_NETFILTER)
    s.bind((0, 0))
    body = struct.pack("BBH", socket.AF_UNSPEC, 0, 0)
    s.send(struct.pack("=LHHLL", 16 + len(body), (netmod.NFNL_SUBSYS_CTNETLINK << 8) | 1, 0x300 | 1, 1, 0) + body)
    n = 0
    try:
        while True:
            buf = s.recv(65536)
            off = 0
            while off + 16 <= len(buf):
                length, kind = struct.unpack_from("=LH", buf, off)
                if kind in (2, 3):                       # error or done
                    return n
                n += 1
                off += (length + 3) & ~3
    finally:
        s.close()


def state(ns, dev):
    """What a sandbox's traffic depends on in `ns`, the port's interface `dev` named PORT."""
    j = lambda *a: json.loads(run("ip", "-n", ns, "-j", *a) or "[]")
    name = lambda s: s.replace(dev, "PORT") if isinstance(s, str) else s
    links = sorted([name(l["ifname"]), l.get("address"), l.get("mtu"), sorted(l.get("flags") or []),
                    l.get("operstate")] for l in j("link"))
    addrs = sorted([name(a["ifname"]), i["family"], i["local"], i["prefixlen"]]
                   for a in j("addr") for i in a.get("addr_info") or [])
    routes = sorted(json.dumps({k: name(v) for k, v in r.items()}, sort_keys=True)
                    for fam in ("-4", "-6") for r in json.loads(run("ip", "-n", ns, "-j", fam, "route") or "[]"))
    return {"links": links, "addrs": addrs, "routes": routes,
            "nft": run("ip", "netns", "exec", ns, "nft", "list", "ruleset").replace(dev, "PORT"),
            "forward": run("ip", "netns", "exec", ns, "sysctl", "-n", "net.ipv4.ip_forward").strip()}


n = Neutron()
mgr = netmod.NetworkManager("h1", neutron=n, pool_size=1 if park else 0)
out = {}
SID, REF = "5a1d0c3e-9f2b-4c7d-8e6a-1b2c3d4e5f60", "6b2e1d4f-0a3c-4d8e-9f7b-2c3d4e5f6a71"
old = mgr.prepare(SID, "sbx-net", None)                  # the warm fill's namespace, on the sandbox network
out["before"] = state(old.netns, old.ovs_port)
# a flow the namespace tracks from before the move (a running warm VM's): gone after it (finding 6)
u = netmod._socket_in_netns(old.netns, socket.AF_INET, socket.SOCK_DGRAM)
u.sendto(b"x", ("198.51.100.200", 9999))
u.close()
out["ct_before"] = ct_count(old.netns)
t0 = time.perf_counter()
new = mgr.attach(SID, old, "own-net", "p1", {"security_groups": ["sg-1"]})
out["attach_ms"] = round((time.perf_counter() - t0) * 1000, 1)
out["ct_after"] = ct_count(old.netns)
out["timings"] = new.timings
# the same port in a namespace of its own, as a cold create's _plug makes it (another id, so that its interface's name,
# which parking takes from the port, is not the moved one's)
port = dict(n.ports[new.port_id], id="ffffffff-1111-4222-8333-ffffffffffff")
ref_ns, ref_dev = mgr.names(REF)
ref = mgr._plug(REF, "own-net", ref_ns, ref_dev, port, False, False, False, time.perf_counter())
out["moved"], out["plugged"] = state(old.netns, new.ovs_port), state(ref_ns, ref.ovs_port)
out["moved_links"] = [l["ifname"] for l in json.loads(run("ip", "-n", old.netns, "-j", "link"))]
out["root_links"] = [l["ifname"] for l in json.loads(run("ip", "-j", "link"))]
out["old"] = {"dev": old.ovs_port, "port": old.port_id, "new_dev": new.ovs_port}
if park:
    out["parked"] = json.loads(run("ip", "-n", netmod.PARK_NS, "-j", "addr"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not mgr.pool.holds(old.port_id):
        time.sleep(0.02)
    while time.monotonic() < deadline and old.port_id not in [p["id"] for p in mgr.pool._ports.get("sbx-net", [])]:
        time.sleep(0.02)
    out["pooled"] = [p["id"] for p in mgr.pool._ports.get("sbx-net", [])]
time.sleep(0.1)
out["deleted"] = n.deleted
print(json.dumps(out))
'''


@pytest.mark.parametrize("mode", ["remove", "park"])
def test_the_moved_namespace_is_what_plug_makes_for_the_new_port(tmp_path, mode):
    ovs = tmp_path / "ovs-vsctl"
    ovs.write_text(f"#!{sys.executable}\n" + FAKE_OVS)
    ovs.chmod(0o755)
    r = subprocess.run(IN_NS + [sys.executable, "-c", SCRIPT, str(ovs), mode], capture_output=True, text=True,
                       timeout=120, env=ENV)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    moved, plugged, before = out["moved"], out["plugged"], out["before"]
    for k in ("links", "addrs", "routes", "nft", "forward"):
        assert moved[k] == plugged[k], (k, moved[k], plugged[k])
    # and it really changed: the old port's address and rules are gone, the new network's MTU is on tap0 and the port
    assert before["addrs"] != moved["addrs"] and "198.51.100" not in moved["nft"] and "203.0.113.2" in moved["nft"]
    assert ["PORT", "inet", out["moved"]["addrs"][[a[0] for a in moved["addrs"]].index("PORT")][2], 24] in \
        moved["addrs"]
    assert [l for l in moved["links"] if l[0] == "tap0"][0][2] == 1450
    assert any('"gateway": "203.0.113.1"' in r and '"dst": "default"' in r for r in moved["routes"])
    # the old interface left the namespace, and no device was left behind in the host's namespace
    assert out["old"]["dev"] not in out["moved_links"] and sorted(out["moved_links"]) == sorted(
        ["lo", "tap0", out["old"]["new_dev"]])
    assert out["root_links"] == ["lo"]
    if mode == "park":
        parked = {a["ifname"]: a for a in out["parked"]}
        assert out["old"]["dev"] in parked and parked[out["old"]["dev"]]["operstate"] == "DOWN"
        assert parked[out["old"]["dev"]].get("addr_info") in ([], None)
        assert out["old"]["port"] in out["pooled"] and out["old"]["port"] not in out["deleted"]
    else:
        assert out["old"]["port"] in out["deleted"]
    assert out["timings"]["ovn_installed"] is True and out["timings"]["mtu_changed"] is True
    # the conntrack table flushed at the switch, for real, over ctnetlink (finding 6)
    assert out["ct_before"] >= 1 and out["ct_after"] == 0 and out["timings"]["conntrack_flushed"] is True

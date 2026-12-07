"""Inbound traffic to a suspended sandbox on real network namespaces (docs/wake-on-traffic.md): the owner process's own
`traffic.TrafficWatch` and `traffic.replay` against Linux's routing, NAT (sandredu's `nft_rules`), ARP and TCP, with a
real TCP client and a real guest TCP stack.

Everything runs in a user and network namespace of the test's own (`unshare -rn`), so nothing on the host changes:
- this namespace is the outside: the client (203.0.113.7) and the router (10.20.0.1) on one end of a veth pair;
- a child namespace is the sandbox's, as the agent builds it: the port's interface (the veth's other end, 10.20.0.5),
  tap0 (169.254.0.1/30) and sandredu's nft rules;
- a second child namespace is the guest (169.254.0.2 on a TAP of its own, a server on port 8080), and its process
  plays the VMM: it holds tap0 and moves frames between tap0 and the guest's TAP, with vnet headers and the offloads
  Firecracker sets on tap0 (checksums left to the guest, TSO); it lets go of tap0 for a suspend (the guest's state
  stays, as a suspended VM's memory does) and holds it again, setting the offloads again, for the restore;
- in the sandbox's namespace a listener on the egress proxy's port stands in for the proxy: the guest's connection out
  is redirected to it, and what it sends back while the sandbox is suspended is the guest's own traffic.

Skipped where unprivileged user namespaces, veth or TAP devices are not available."""

import json
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _netns_possible() -> bool:
    if not all(shutil.which(c) for c in ("unshare", "nsenter", "ip", "nft", "sysctl")):
        return False
    if not pathlib.Path("/dev/net/tun").exists():
        return False
    probe = "ip link add v0 type veth peer name v1 && ip tuntap add dev t0 mode tap"
    r = subprocess.run(["unshare", "-rn", "sh", "-c", probe], capture_output=True, timeout=20, check=False)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not _netns_possible(),
                                reason="needs unshare -rn, nsenter, ip, nft, veth and TAP devices (unprivileged user "
                                       "namespaces)")

# the guest and its VMM, in a namespace of their own (`unshare -n`); argv[1] is the sandbox namespace's process
GUEST = r"""
import fcntl, os, select, socket, struct, subprocess, sys, threading
TUNSETIFF, TUNSETOFFLOAD, IFF_TAP, IFF_NO_PI, IFF_VNET_HDR = 0x400454CA, 0x400454D0, 0x0002, 0x1000, 0x4000
TUN_F_CSUM, TUN_F_TSO4, TUN_F_TSO6 = 0x01, 0x02, 0x04
SANDBOX = sys.argv[1]

def tap(name, offload=0):
    # as Firecracker opens its TAP: a vnet header on every frame, and offloads for what its guest can take
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK)
    fcntl.ioctl(fd, TUNSETIFF, struct.pack("16sH22x", name.encode(), IFF_TAP | IFF_NO_PI | IFF_VNET_HDR))
    fcntl.ioctl(fd, TUNSETOFFLOAD, offload)
    return fd

run = lambda *a: subprocess.run(a, check=True, capture_output=True)
run("ip", "link", "set", "lo", "up")
run("ip", "tuntap", "add", "dev", "eth0", "mode", "tap")
run("ip", "link", "set", "eth0", "address", "06:00:a9:fe:00:02", "up")
run("ip", "addr", "add", "169.254.0.2/30", "dev", "eth0")
run("ip", "route", "add", "default", "via", "169.254.0.1")
eth0 = tap("eth0")
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("169.254.0.2", 8080))
srv.listen(16)

def serve():
    while True:
        c, _ = srv.accept()
        c.sendall(b"hello\n")
        c.close()

threading.Thread(target=serve, daemon=True).start()
lock = threading.Lock()
vmm = {"fd": None}

def attach():
    out = {}
    def t():
        nsfd = os.open(f"/proc/{SANDBOX}/ns/net", os.O_RDONLY)
        os.setns(nsfd, os.CLONE_NEWNET)
        os.close(nsfd)
        out["fd"] = tap("tap0", TUN_F_CSUM | TUN_F_TSO4 | TUN_F_TSO6)
    th = threading.Thread(target=t)
    th.start()
    th.join()
    return out["fd"]

def pump():
    while True:
        with lock:
            fd = vmm["fd"]
        r, _, _ = select.select([eth0] + ([fd] if fd is not None else []), [], [], 0.02)
        for x in r:
            try:
                frame = os.read(x, 65536)
            except OSError:
                continue
            with lock:
                fd = vmm["fd"]
                try:
                    if x == eth0 and fd is not None:
                        os.write(fd, frame)
                    elif x != eth0:
                        os.write(eth0, frame)
                except OSError:
                    pass

threading.Thread(target=pump, daemon=True).start()
out_conns = []
print("ready", flush=True)
for line in sys.stdin:
    c = line.strip()
    if c.startswith("dial "):
        # a connection out of the guest, as an agent's to an API (the namespace redirects it to the proxy's port)
        _, ip, port = c.split()
        d = socket.create_connection((ip, int(port)), timeout=5)
        out_conns.append(d)
        print(f"dialed {d.getsockname()[1]}", flush=True)
        continue
    with lock:
        if c == "attach":
            vmm["fd"] = attach()
        elif c == "detach":
            os.close(vmm["fd"])
            vmm["fd"] = None
        else:
            break
    print(c + "ed", flush=True)
"""

# run inside `unshare -rn`: this namespace is the outside (client and router)
SCRIPT = r"""
import errno, json, os, socket, subprocess, sys, threading, time
from sandredu.agent import network as netmod
from sandredu.conf import CONF
from sandredu.shim import traffic

CONF([], project="sandredu", default_config_files=[])
PORT_IP, GW, CLIENT = "10.20.0.5", "10.20.0.1", "203.0.113.7"
GUEST = sys.argv[1]
out = {}
run = lambda *a, **kw: subprocess.run(a, check=True, capture_output=True, text=True, **kw)
sandbox = subprocess.Popen(["unshare", "-n", "sleep", "300"])
guest = None
try:
    time.sleep(0.3)
    sb = ["nsenter", "-t", str(sandbox.pid), "-n"]
    run("ip", "link", "set", "lo", "up")
    run("ip", "link", "add", "sbport", "type", "veth", "peer", "name", "cl0")
    run("ip", "link", "set", "sbport", "netns", str(sandbox.pid))
    run("ip", "addr", "add", GW + "/24", "dev", "cl0")
    run("ip", "addr", "add", CLIENT + "/32", "dev", "cl0")
    run("ip", "link", "set", "cl0", "up")
    run(*sb, "ip", "link", "set", "lo", "up")
    run(*sb, "ip", "tuntap", "add", "dev", "tap0", "mode", "tap")
    run(*sb, "ip", "addr", "add", "169.254.0.1/30", "dev", "tap0")
    run(*sb, "ip", "link", "set", "tap0", "address", netmod.TAP_MAC, "up")
    run(*sb, "ip", "addr", "add", PORT_IP + "/24", "dev", "sbport")
    run(*sb, "ip", "link", "set", "sbport", "up")
    run(*sb, "ip", "route", "add", "default", "via", GW)
    run(*sb, "sysctl", "-qw", "net.ipv4.ip_forward=1")
    run(*sb, "nft", "-f", "-", input="\n".join(netmod.nft_rules("sbport", PORT_IP, None)) + "\n")
    guest = subprocess.Popen(["unshare", "-n", sys.executable, "-c", GUEST, str(sandbox.pid)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
    assert guest.stdout.readline().strip() == "ready"
    NS = f"/proc/{sandbox.pid}/ns/net"

    def vmm(c):
        guest.stdin.write(c + "\n")
        guest.stdin.flush()
        answer = guest.stdout.readline().strip()
        assert answer == c + "ed" or (c.startswith("dial ") and answer.startswith("dialed ")), answer
        return answer

    # the egress proxy's stand-in: a listener on its port in the sandbox's namespace, made by a thread that entered it
    proxy = {}

    def listen():
        nsfd = os.open(NS, os.O_RDONLY)
        os.setns(nsfd, os.CLONE_NEWNET)
        os.close(nsfd)
        ls = socket.socket()
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ls.bind(("0.0.0.0", CONF.agent.egress_port))
        ls.listen(4)
        proxy["listener"] = ls

    th = threading.Thread(target=listen)
    th.start()
    th.join()
    here = os.readlink("/proc/thread-self/ns/net")

    def connect(timeout=10.0):
        s = socket.socket()
        s.settimeout(timeout)
        s.bind((CLIENT, 0))
        t0 = time.monotonic()
        try:
            s.connect((PORT_IP, 8080))
            return {"ok": s.recv(16).decode().strip(), "s": round(time.monotonic() - t0, 3)}
        except OSError as e:
            return {"error": errno.errorcode.get(e.errno, str(e)), "s": round(time.monotonic() - t0, 3)}
        finally:
            s.close()

    def wake(replay, own=None):
        # the owner process holds the TAP; a client connects; the wake comes 0.3 s after the request (the
        # conductor's round trip, roughly): the TAP let go, the VMM holds it again, and (or not) the held frames sent
        asked, ev, res, where = [], threading.Event(), {}, []

        def on_traffic(info):
            where.append(os.readlink("/proc/thread-self/ns/net"))
            asked.append((time.monotonic(), info))
            ev.set()

        w = traffic.TrafficWatch(NS, "tap0", on_traffic, own_flows=own["flows"] if own else None)
        w.start()
        if own:
            own["conn"].sendall(b"late data from the server")    # the proxy writes to the suspended guest
        time.sleep(1.0)
        quiet = {"asked": len(asked), "counts": dict(w.counts)}
        th = threading.Thread(target=lambda: res.update(connect()))
        t0 = time.monotonic()
        th.start()
        ev.wait(5)
        time.sleep(0.3)
        held = w.release()
        vmm("attach")
        sent = traffic.replay(NS, "tap0", held) if replay else 0
        th.join(15)
        return {"quiet_after_hold": quiet, "asked_after_s": round(asked[0][0] - t0, 3) if asked else None,
                "first": asked[0][1] if asked else None, "held": len(held), "replayed": sent,
                "counts": dict(w.counts), "client": res, "callback_in_host_namespace": where == [here]}

    vmm("attach")
    time.sleep(0.3)
    out["running"] = connect()
    # the guest's own connection out, through the namespace's redirect to the proxy's stand-in
    gport = int(vmm("dial 198.51.100.9 443").split()[1])
    pconn, peer = proxy["listener"].accept()
    out["proxied_peer"] = list(peer)
    own = {"conn": pconn, "flows": {(socket.inet_aton("198.51.100.9"), 443, gport)}}
    vmm("detach")
    time.sleep(0.5)
    out["suspended_today"] = connect()
    out["with_replay"] = wake(True, own)
    vmm("detach")
    time.sleep(0.5)
    out["without_replay"] = wake(False)
finally:
    if guest is not None:
        guest.kill()
    sandbox.kill()
print(json.dumps(out))
"""


def test_a_held_tap_turns_a_refused_connection_into_one_that_waits_for_the_wake(capsys):
    r = subprocess.run(["unshare", "-rn", sys.executable, "-c", SCRIPT, GUEST], capture_output=True, text=True,
                       timeout=120, cwd=ROOT, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PYTHONPATH": str(ROOT)},
                       check=False)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    with capsys.disabled():
        print("\n" + json.dumps(out, indent=1))
    assert out["running"]["ok"] == "hello"
    # today: nobody holds the TAP of a suspended sandbox, and the namespace refuses the connection (ICMP host
    # unreachable after its ARP for the guest failed)
    assert out["suspended_today"]["error"] == "EHOSTUNREACH" and 2.0 < out["suspended_today"]["s"] < 8.0
    assert out["proxied_peer"][0] == "169.254.0.2"
    # what the proxy sent on the guest's own connection while the TAP was held: read, not held, and no wake
    assert out["with_replay"]["quiet_after_hold"]["counts"]["own"] >= 1, out["with_replay"]
    for case in ("with_replay", "without_replay"):
        c = out[case]
        assert c["quiet_after_hold"]["asked"] == 0, c        # the kernel's own frames at link up ask for nothing
        assert c["callback_in_host_namespace"], c
        assert c["first"] == {"proto": "tcp", "port": 8080} and c["asked_after_s"] < 1.0, c
        assert c["held"] >= 1 and c["counts"]["arp"] >= 1, c
        assert c["client"]["ok"] == "hello", c
    # the held SYN reaches the guest right after the wake, before the client sends it again (Linux: 1 s); without the
    # replay the client's own second SYN gets through
    assert out["with_replay"]["replayed"] == out["with_replay"]["held"]
    assert out["with_replay"]["client"]["s"] < 0.9
    assert out["without_replay"]["client"]["s"] >= 0.9

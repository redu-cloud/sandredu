"""[agent] gateway_check_s on real network namespaces: the agent's own `NetworkManager.gateway_answers` (its ARP
frame, its raw socket made by a thread that enters the sandbox's namespace, its resends) against a Linux kernel that
answers ARP for the gateway's address on the other end of a veth pair. Everything runs in a user and network
namespace of the test's own (`unshare -rn`), with a second network namespace inside it for the sandbox, so nothing
on the host changes. Skipped where unprivileged user namespaces or veth devices are not available."""

import json
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _netns_possible() -> bool:
    if not all(shutil.which(c) for c in ("unshare", "nsenter", "ip")):
        return False
    r = subprocess.run(["unshare", "-rn", "ip", "link", "add", "v0", "type", "veth", "peer", "name", "v1"],
                       capture_output=True, timeout=20)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not _netns_possible(),
                                reason="needs unshare -rn, nsenter, ip and veth devices (unprivileged user namespaces)")

# run inside `unshare -rn`: this namespace plays the host side (the gateway's address on v1), a child `unshare -n`
# the sandbox's namespace (the port's interface v0)
SCRIPT = r"""
import json, os, subprocess, sys, time
import sandredu.agent.network as netmod

MAC, IP, GW = "fa:16:3e:00:00:0b", "10.250.0.11", "10.250.0.1"
out = {}
child = subprocess.Popen(["unshare", "-n", "sleep", "60"])
try:
    time.sleep(0.3)
    run = lambda *a: subprocess.run(a, check=True, capture_output=True)
    sandbox = ["nsenter", "-t", str(child.pid), "-n"]
    run("ip", "link", "add", "v0", "type", "veth", "peer", "name", "v1")
    run("ip", "link", "set", "v0", "netns", str(child.pid))
    run(*sandbox, "ip", "link", "set", "v0", "address", MAC, "up")
    run(*sandbox, "ip", "addr", "add", IP + "/24", "dev", "v0")
    run("ip", "addr", "add", GW + "/24", "dev", "v1")
    run("ip", "link", "set", "v1", "up")
    time.sleep(0.5)
    netmod.NETNS_DIR = f"/proc/{child.pid}/ns"          # the sandbox's namespace, as "net"
    mgr = netmod.NetworkManager("h1", neutron=object(), pool_size=0)
    before = os.readlink("/proc/thread-self/ns/net")
    t0 = time.monotonic()
    out["answered"] = mgr.gateway_answers("net", "v0", MAC, IP, GW, 2.0)
    out["answered_ms"] = round((time.monotonic() - t0) * 1000, 1)
    run("ip", "addr", "del", GW + "/24", "dev", "v1")    # nobody holds the gateway's address any more
    t0 = time.monotonic()
    out["silent"] = mgr.gateway_answers("net", "v0", MAC, IP, GW, 0.5)
    out["silent_s"] = round(time.monotonic() - t0, 3)
    out["missing_device"] = mgr.gateway_answers("net", "nosuchdev", MAC, IP, GW, 0.5)
    out["thread_namespace_unchanged"] = os.readlink("/proc/thread-self/ns/net") == before
finally:
    child.kill()
    child.wait()
print(json.dumps(out))
"""


def test_the_check_against_a_kernel_that_answers_arp():
    r = subprocess.run(["unshare", "-rn", sys.executable, "-c", SCRIPT], capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PYTHONPATH": str(ROOT), "LANG": "C.UTF-8"})
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["answered"] is True and out["answered_ms"] < 1000, out
    assert out["silent"] is False and 0.5 <= out["silent_s"] < 1.5, out
    assert out["missing_device"] is None, out
    assert out["thread_namespace_unchanged"] is True, out

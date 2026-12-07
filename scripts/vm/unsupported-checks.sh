#!/usr/bin/env bash
# Runs INSIDE the VM once the checks for unsupported setups are deployed (scripts/vm-deploy.sh --restart, then
# sandredu-deploy.sh role): each refusal on the real cloud, and that the supported setup passes and still works.
#   1. the restarted agent: no CRITICAL from its host check
#   2. the agent's host check here, as deployed (nothing to find) and with what would be wrong: a missing bridge, a
#      chassis of another name, a missing QEMU binary (real ovs-vsctl, real Neutron)
#   3. the agent's entry point with a missing bridge: refuses to start, exit 2, CRITICAL lines
#   4. ports on the real Neutron: the sandbox network (one IPv4 address, bound); a host with no chassis (refused,
#      deleted); a dual-stack network with its IPv6 subnet first (IPv4 only); an IPv6-only network (refused)
#   5. template create with a qcow2 root filesystem: 400
#   6. the Kolla precheck: passes as deployed; refuses ML2/OVS, and cgroup v1 (the stat result forced to absent)
#   7. Kolla renders the image guards: an rpm base and an aarch64 build stop with their messages (--template-only)
#   8. end to end on Firecracker (tools/check_engine_e2e.py), and the ports the restarted agent made
# Usage: unsupported-checks.sh [output directory]
set -u
OUT="${1:-/home/sandredu/m-unsupported}"; mkdir -p "$OUT"
KVENV=/opt/kolla-venv; SHARE=$KVENV/share/kolla-ansible; INV=/etc/kolla/all-in-one
O=/opt/sandredu/bin/openstack; PY=/opt/sandredu/bin/python3
AGENT_PY=(sudo podman exec -i sandredu_agent /var/lib/kolla/venv/bin/python3 -)
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts && source "$KVENV/bin/activate" && export OS_CLOUD=kolla-admin
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)

step 1. the restarted agent
since=$(sudo podman inspect sandredu_agent --format '{{.State.StartedAt}}' | cut -c1-19)
{
  echo "agent started $since; $(sudo podman ps --format '{{.Names}} {{.Status}}' | grep sandredu_agent)"
  echo "host-check CRITICAL lines since then: $(sudo awk -v s="$since" 'substr($0, 1, 19) >= s' \
    /var/log/kolla/sandredu/sandredu-agent.log | grep -c 'cannot run sandredu-agent')"
} | tee "$OUT/agent-start.txt"

step 2. the host check, as deployed and with what would be wrong
"${AGENT_PY[@]}" <<'PYCHECK_END' | tee "$OUT/hostcheck.json"
import json
from sandredu.conf import CONF
CONF(["--config-file", "/etc/sandredu/sandredu.conf"], project="sandredu")
from sandredu.agent import hostcheck
from sandredu.agent.manager import engine_options
from sandredu.agent.network import NetworkManager
from sandredu.engines import load_engine


def engines(names):
    return {n: load_engine(n, **engine_options(n)) for n in names}


out = {"host": CONF.host, "engines": list(CONF.agent.engines)}
out["as_deployed"] = hostcheck.problems(engines(CONF.agent.engines), NetworkManager(CONF.host))
CONF.set_override("ovs_bridge", "br-sandredu-missing", group="agent")
out["missing_bridge"] = hostcheck.problems({}, NetworkManager(CONF.host))
CONF.clear_override("ovs_bridge", group="agent")
out["chassis_of_another_name"] = hostcheck.problems({}, NetworkManager("not-" + CONF.host))
CONF.set_override("qemu_bin", "/nonexistent/qemu-system-x86_64", group="qemu")
out["qemu_without_its_binary"] = hostcheck.problems(engines(["qemu"]), None)
print(json.dumps(out, indent=1))
PYCHECK_END

step 3. the agent entry point on a host without its bridge
printf '[agent]\novs_bridge = br-sandredu-missing\n' | sudo podman exec -i sandredu_agent sh -c 'cat > /tmp/refuse.conf'
sudo podman exec sandredu_agent timeout 120 /var/lib/kolla/venv/bin/sandredu-agent \
  --config-file /etc/sandredu/sandredu.conf --config-file /tmp/refuse.conf --log-file /tmp/refuse.log
echo "exit $?" | tee "$OUT/refuse.txt"
sudo podman exec sandredu_agent sh -c 'grep CRITICAL /tmp/refuse.log; rm -f /tmp/refuse.conf /tmp/refuse.log' \
  | cut -c1-400 | tee -a "$OUT/refuse.txt"

step 4. ports on the real Neutron
NET=$($O network show sandredu-sandboxes -f value -c id)
openstack network create --share sandredu-check-dual -f value -c id > /dev/null
openstack subnet create --network sandredu-check-dual --ip-version 6 --subnet-range fd00:5a::/64 \
  sandredu-check-dual-v6 -f value -c id > /dev/null
openstack subnet create --network sandredu-check-dual --subnet-range 10.251.0.0/24 sandredu-check-dual-v4 \
  -f value -c id > /dev/null
openstack network create --share sandredu-check-v6 -f value -c id > /dev/null
openstack subnet create --network sandredu-check-v6 --ip-version 6 --subnet-range fd00:5b::/64 \
  sandredu-check-v6-sub -f value -c id > /dev/null
DUAL=$(openstack network show sandredu-check-dual -f value -c id); V6=$(openstack network show sandredu-check-v6 -f value -c id)
"${AGENT_PY[@]}" "$NET" "$DUAL" "$V6" <<'PYPORTS_END' | tee "$OUT/ports.json"
import json
import sys
from sandredu.conf import CONF
CONF(["--config-file", "/etc/sandredu/sandredu.conf"], project="sandredu")
from sandredu.agent.network import Neutron
from sandredu.common import exception

net, dual, v6 = sys.argv[1:4]
n = Neutron()


def made(network_id, host):
    try:
        p = n.create_port(network_id, None, "unsupported-check", host, device_owner="sandredu:check")
    except exception.HostMisconfigured as e:
        return {"refused": str(e)}
    n.delete_port(p["id"])
    return {"fixed_ips": [f["ip_address"] for f in p["fixed_ips"]], "vif_type": p.get("binding:vif_type")}


out = {"sandbox_network": made(net, CONF.host), "host_without_chassis": made(net, "no-such-chassis"),
       "dual_stack_ipv6_subnet_first": made(dual, CONF.host), "ipv6_only": made(v6, CONF.host)}
out["check_ports_left"] = [p["id"] for p in n.list_ports(device_owner="sandredu:check")]
print(json.dumps(out, indent=1))
PYPORTS_END
openstack network delete sandredu-check-dual sandredu-check-v6
echo "check networks left: $(openstack network list -f value -c Name | grep -c sandredu-check)" | tee -a "$OUT/ports.json"

step 5. a template with a qcow2 root filesystem
K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
# a queued image record (no data): `openstack image create` without --file read this script's stdin as the image
# data (Glance answered 415, first run)
Q=$($PY -c 'import openstack; c = openstack.connect(cloud="kolla-admin"); print(c.image.post("/images", json={
    "name": "sandredu-check-qcow2", "disk_format": "qcow2", "container_format": "bare", "visibility": "private"}).json()["id"])')
echo "image $Q: $(openstack image show "$Q" -f value -c disk_format -c status | tr '\n' ' ')" | tee "$OUT/template-qcow2.txt"
$O sandbox template create sandredu-check-qcow2 --rootfs "$Q" --kernel "$K" 2>&1 | tail -2 | tee -a "$OUT/template-qcow2.txt"
echo "template made: $($O sandbox template show sandredu-check-qcow2 -f value -c id 2>/dev/null || echo no)" \
  | tee -a "$OUT/template-qcow2.txt"
openstack image delete "$Q" && echo "image deleted" | tee -a "$OUT/template-qcow2.txt"

step 6. the Kolla precheck
KA=("$KVENV/bin/kolla-ansible" prechecks -i "$INV" --playbook "$SHARE/ansible/sandredu.yml")
"${KA[@]}" > "$OUT/precheck-as-deployed.log" 2>&1; echo "as deployed: exit $?" | tee "$OUT/precheck.txt"
"${KA[@]}" -e neutron_plugin_agent=openvswitch > "$OUT/precheck-ml2-ovs.log" 2>&1
echo "neutron_plugin_agent openvswitch: exit $?; $(grep -o 'sandredu needs Neutron with ML2/OVN[^"]*' \
  "$OUT/precheck-ml2-ovs.log" | head -1)" | tee -a "$OUT/precheck.txt"
"${KA[@]}" -e '{"sandredu_cgroup2": {"stat": {"exists": false}}}' > "$OUT/precheck-cgroup-v1.log" 2>&1
echo "cgroup v2 absent: exit $?; $(grep -o 'has no cgroup v2 hierarchy[^"]*' "$OUT/precheck-cgroup-v1.log" | head -1)" \
  | tee -a "$OUT/precheck.txt"

step 7. Kolla renders the image guards
for b in "rocky sandredu-base" "ubuntu-aarch64 sandredu-agent"; do
  set -- $b
  W=/var/tmp/kb-guard-$1; sudo rm -rf "$W"
  base=${1%-aarch64}; arch=x86_64; [ "$1" != "$base" ] && arch=aarch64
  sudo timeout 300 /opt/kolla-build-venv/bin/kolla-build --config-file /var/log/sandredu-kolla/kolla-build.conf \
    --docker-dir ~/sandredu-src/kolla/docker --work-dir "$W" --template-only --base "$base" --base-arch "$arch" \
    '^sandredu-' > "$OUT/kolla-build-$1.log" 2>&1
  echo "$1 (exit $?): $(sudo grep -h -o 'sandredu[a-z-]* .*&& false' "$W"/docker/sandredu/$2/Dockerfile 2>&1 | head -1)" \
    | tee -a "$OUT/image-guards.txt"
  sudo rm -rf "$W"
done

step 8. end to end on Firecracker, and the ports the restarted agent made
timeout 900 $PY check_engine_e2e.py --template ubuntu-node-v2 | tee "$OUT/fc_e2e.json"
"${AGENT_PY[@]}" "$since" <<'PYNEW_END' | tee "$OUT/new-ports.json"
import collections
import json
import sys
from sandredu.conf import CONF
CONF(["--config-file", "/etc/sandredu/sandredu.conf"], project="sandredu")
from sandredu.agent.network import Neutron

since = sys.argv[1].replace(" ", "T")
n = Neutron()
ports = [p for o in ("sandredu:pool", "sandredu:sandbox") for p in n.list_ports(device_owner=o)
         if p.get("created_at", "") >= since]
print(json.dumps({"made_since_restart": len(ports),
                  "addresses_per_port": dict(collections.Counter(len(p["fixed_ips"]) for p in ports)),
                  "vif_types": dict(collections.Counter(p.get("binding:vif_type") for p in ports))}))
PYNEW_END
step done

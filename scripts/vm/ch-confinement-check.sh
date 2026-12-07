#!/usr/bin/env bash
# Runs INSIDE the VM. Claims a Cloud Hypervisor sandbox through the API and checks how its VMM process is confined:
# uid/gid, capabilities, no_new_privs, cgroup and its cpu.max/memory.max, Landlock (a disk hot-add from outside the
# sandbox directory must be refused although the file is world-readable), and that the sandbox works.
# Usage: ch-confinement-check.sh [template]   (default ubuntu-node-ch)
set -euo pipefail
T="${1:-ubuntu-node-ch}"
source /opt/kolla-venv/bin/activate
export OS_CLOUD=kolla-admin
SID=$(python3 - "$T" <<'EOF'
import sys; sys.path.insert(0, "/home/sandredu/sandredu-scripts"); from sbx import Client
s = Client().req("POST", "/v1/sandboxes", {"template": sys.argv[1]})["sandbox"]
print(s["id"])
EOF
)
echo "sandbox $SID"
WD=/var/lib/sandredu/sandboxes/$SID
PID=$(sudo pgrep -f "cloud-hypervisor --api-socket path=$WD/ch.sock" | head -1)
echo "vmm pid $PID"
sudo ps -o pid,uid,gid,supgid,cmd -p "$PID" | cut -c1-160
sudo grep -E '^(CapPrm|CapEff|CapBnd|NoNewPrivs|Seccomp):' /proc/$PID/status
CG=$(sudo cat /proc/$PID/cgroup)
echo "cgroup (container view) $CG"
# the vmm container's cgroup namespace root is the container's cgroup; find the VM's cgroup by its name on the host
HOSTCG=$(sudo find /sys/fs/cgroup -maxdepth 8 -type d -name "$SID" 2>/dev/null | head -1)
echo "cgroup (host) $HOSTCG"
[ -n "$HOSTCG" ] && echo "cpu.max $(sudo cat $HOSTCG/cpu.max) memory.max $(sudo cat $HOSTCG/memory.max) memory.current $(sudo cat $HOSTCG/memory.current) procs $(sudo cat $HOSTCG/cgroup.procs | tr '\n' ' ')"
# the file must exist in the VMM's own mount namespace (the vmm container), world-readable, so only Landlock
# can refuse it
sudo podman exec sandredu_vmm sh -c "truncate -s 16M /var/tmp/sr-outside.img && chmod 0666 /var/tmp/sr-outside.img"
echo "landlock_enable in vm.info: $(sudo curl -s --unix-socket $WD/ch.sock http://localhost/api/v1/vm.info | python3 -c 'import json,sys; print(json.load(sys.stdin)["config"].get("landlock_enable"))')"
echo "hot-add of a world-readable file outside the sandbox directory:"
sudo curl -s -o /dev/stdout -w " (HTTP %{http_code})\n" --unix-socket $WD/ch.sock -X PUT -H 'Content-Type: application/json' \
  -d '{"path": "/var/tmp/sr-outside.img", "image_type": "Raw", "id": "outside"}' http://localhost/api/v1/vm.add-disk | cut -c1-300
python3 - "$SID" <<'EOF'
import sys; sys.path.insert(0, "/home/sandredu/sandredu-scripts"); from sbx import Client
c = Client(); sid = sys.argv[1]
r = c.req("POST", f"/v1/sandboxes/{sid}/exec", {"command": "node -v; cat /sys/class/net/eth0/mtu; curl -s -o /dev/null -w %{http_code} https://pypi.org/simple/", "timeout_ms": 20000})
print("exec:", r.get("exit_code"), r.get("stdout", "").split())
c.delete(sid)
EOF
sudo podman exec sandredu_vmm rm -f /var/tmp/sr-outside.img
sleep 2
echo "cgroup after delete: $(sudo test -d "$HOSTCG" && echo present || echo removed)"

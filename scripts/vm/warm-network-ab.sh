#!/usr/bin/env bash
# Runs INSIDE the VM on code with [api] warm_network_attach (docs/warm-networks.md, section 8, "what would settle
# it"): creates on a network of the project's (admin's: the only credentials here are the ones Kolla made), with the
# option off, on, off (A-B-A), the API and conductor restarted between arms. Each arm runs
# tools/measure_first_command.py with --network and --wait-settled; the arm with the option on also runs it on the
# cloud's sandbox network (a plain warm claim, for comparison) and shows one moved sandbox's port as Neutron has it
# (project, groups, owner, host), and every arm keeps the agent's and the API's warnings from its own minutes. The
# rendered configurations are restored at the end (from copies kept outside the output directory: they hold
# credentials, and vm-fetch-measurements.sh copies every file in it), and the network is deleted.
# GAP: seconds of quiet before each create (measure_first_command.py --gap-s), so that the background work of the
# previous create and delete (port deletes, the pool's refills, Neutron's port status updates) has ended.
# When Neutron's uwsgi log gives each request's start in milliseconds (a log-format with %(tmsecs), set by hand for
# the run), each arm also keeps its window of Neutron's logs (scripts/vm/neutron-window.py), for
# tools/neutron_overlap.py.
# Usage: warm-network-ab.sh [iterations per arm] [template] [output directory] [gap seconds]
set -u
N="${1:-20}"; T="${2:-ubuntu-node-v2}"; OUT="${3:-/home/sandredu/m-warm-net-ab}"; GAP="${4:-0}"
mkdir -p "$OUT"
V=/opt/kolla-venv
A_CF=/etc/kolla/sandredu-api/sandredu.conf
C_CF=/etc/kolla/sandredu-conductor/sandredu.conf
L=/var/log/kolla/sandredu
step() { echo "== $* $(date -u +%T)"; }
restart() {   # the API and the conductor, then until both are healthy (5 minutes at most)
  sudo systemctl restart kolla-sandredu_api-container kolla-sandredu_conductor-container
  for _ in $(seq 60); do
    [ "$(sudo podman ps --format '{{.Names}} {{.Status}}' | grep -cE 'sandredu_(api|conductor) .*healthy')" = 2 ] && return 0
    sleep 5
  done
  echo "the API or the conductor is not healthy after 5 minutes"
}
set_option() {   # [api] warm_network_attach = $1 in the API's and the conductor's file
  for f in "$A_CF" "$C_CF"; do
    sudo sed -i '/^warm_network_attach/d' "$f"
    if sudo grep -q '^\[api\]$' "$f"; then
      sudo sed -i "s/^\[api\]\$/[api]\nwarm_network_attach = $1/" "$f"
    else
      printf '\n[api]\nwarm_network_attach = %s\n' "$1" | sudo tee -a "$f" > /dev/null
    fi
  done
}
warnings() {   # $1: since (UTC, as the logs write it), $2: file
  for s in agent api conductor; do
    sudo awk -v t="$1" 'substr($0, 1, 19) >= t' "$L/sandredu-$s.log" 2>/dev/null | grep -E ' (WARNING|ERROR) ' \
      | cut -c1-300 | sed "s/^/$s: /"
  done > "$2"
  echo "warnings and errors since $1: $(wc -l < "$2")"
}

step deployed: "$(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)"
sudo install -m 0600 "$A_CF" /home/sandredu/warm-net-ab-api.conf.before
sudo install -m 0600 "$C_CF" /home/sandredu/warm-net-ab-conductor.conf.before
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
NET=$(openstack network create -f value -c id wn-ab-owner-net)
SUB=$(openstack subnet create -f value -c id --network "$NET" --subnet-range 192.168.77.0/24 wn-ab-owner-subnet)
echo "network $NET subnet $SUB template $T iterations $N gap $GAP s" | tee "$OUT/setup.txt"
n=0
for val in false true false; do
  n=$((n + 1)); A="arm$n-attach-$val"
  step "arm $n: warm_network_attach = $val"
  set_option "$val"
  sudo grep -H '^warm_network_attach' "$A_CF" "$C_CF" | sed 's|^/etc/kolla/||' | tee "$OUT/$A-settings.txt"
  restart
  sleep 20                                                   # the API's host rows and the warm set settle
  START=$(date -u "+%Y-%m-%d %H:%M:%S"); S0=$(date +%s.%N)
  timeout 1800 python3 measure_first_command.py --template "$T" --iterations "$N" --wait-settled --gap-s "$GAP" --network "$NET" \
    --out "$OUT/$A.json" > "$OUT/$A.log" 2>&1
  echo "exit $?" >> "$OUT/$A.log"
  grep -E '"name"|"n"|"ok"|"median_ms"|"median_create_ms"|^exit' "$OUT/$A.log" | tr -d ' ' | paste -sd' '
  if [ "$val" = true ]; then
    timeout 1800 python3 measure_first_command.py --template "$T" --iterations "$N" --wait-settled --gap-s "$GAP" \
      --out "$OUT/$A-sandbox-net.json" > "$OUT/$A-sandbox-net.log" 2>&1
    echo "exit $?" >> "$OUT/$A-sandbox-net.log"
    grep -E '"name"|"n"|"ok"|"median_ms"|"median_create_ms"|^exit' "$OUT/$A-sandbox-net.log" | tr -d ' ' | paste -sd' '
    python3 - "$NET" "$T" <<'PY' | tee "$OUT/$A-port.json"
import json, sys
import openstack
conn = openstack.connect(cloud="kolla-admin")
s, h = conn.session, {"OpenStack-API-Version": "sandbox 1.0"}
ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
sb = s.post(ep + "/v1/sandboxes", json={"template": sys.argv[2], "network_id": sys.argv[1]}, headers=h).json()["sandbox"]
try:
    p = conn.network.get_port(sb["port_id"])
    proj = conn.current_project_id
    print(json.dumps({"path": sb["timings"]["path"], "sandbox_network": sb["network_id"], "port_network": p.network_id,
                      "port_project_is_callers": p.project_id == proj,
                      "port_groups_are_projects_default": sorted(p.security_group_ids or []) == sorted(
                          g.id for g in conn.network.security_groups(project_id=proj, name="default")),
                      "device_owner": p.device_owner, "device_id_is_sandbox": p.device_id == sb["id"],
                      "binding_host": p.binding_host_id, "timings_network": sb["timings"].get("network")}))
finally:
    s.delete(ep + f"/v1/sandboxes/{sb['id']}", headers=h)
PY
  fi
  warnings "$START" "$OUT/$A-warnings.txt"
  if sudo tail -50 /var/log/kolla/neutron/neutron-server-uwsgi.log | grep -q '^tmsecs='; then
    sudo python3 neutron-window.py "$S0" "$(date +%s.%N)" "$OUT/$A-"
  fi
done
step restore
sudo install -m 0660 /home/sandredu/warm-net-ab-api.conf.before "$A_CF"            # as Kolla renders them
sudo install -m 0660 /home/sandredu/warm-net-ab-conductor.conf.before "$C_CF"
sudo rm -f /home/sandredu/warm-net-ab-api.conf.before /home/sandredu/warm-net-ab-conductor.conf.before
restart
sudo grep -c '^warm_network_attach' "$A_CF" "$C_CF" | tee "$OUT/restored.txt"
openstack subnet delete "$SUB" && openstack network delete "$NET" && echo "network deleted" | tee -a "$OUT/restored.txt"
step done

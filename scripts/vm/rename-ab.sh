#!/usr/bin/env bash
# Runs INSIDE the VM on code with [agent] rename_pool_ports (a791f96 or later), with the release soak's settings
# (park_pool_ports on, a pool of 6): an A-B-A of the option (renames on, off, on), the agent restarted between arms.
# Each arm: tools/check_zone_flush.py on the quiet host (a recycled port's conntrack entries gone once OVN deleted its
# zone's key), then a soak of MIN minutes at concurrency 2, and what it changes: cycles and failures, the cold
# creates' port times and pool hits (create_timings.py), CPU seconds of neutron-server, MariaDB and OVN's databases
# over the soak, warnings, and ports whose zone did not go within 10 s (the agent deletes them).
# The agent's rendered configuration is restored at the end (from a copy kept outside the output directory: it holds
# credentials, and vm-fetch-measurements.sh copies every file in the output directory).
# Usage: rename-ab.sh [minutes per arm] [venv] [output directory]
set -u
MIN="${1:-15}"; V="${2:-/opt/kolla-venv}"; OUT="${3:-/home/sandredu/m-rename-ab}"
mkdir -p "$OUT"
CF=/etc/kolla/sandredu-agent/sandredu.conf
L=/var/log/kolla/sandredu
BACKUP=/home/sandredu/rename-ab-agent.conf.before
step() { echo "== $* $(date -u +%T)"; }
agent_restart() {
  sudo systemctl restart kolla-sandredu_agent-container
  for i in $(seq 60); do sudo podman ps --format "{{.Names}} {{.Status}}" | grep -q "sandredu_agent .*healthy" && break; sleep 5; done
}
ticks() {   # utime + stime of every process whose command line matches $1, in clock ticks
  local t=0 p
  for p in $(pgrep -f "$1"); do t=$((t + $(awk '{print $14 + $15}' /proc/$p/stat 2>/dev/null || echo 0))); done
  echo $t
}
HZ=$(getconf CLK_TCK)

step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
sudo install -m 0600 "$CF" "$BACKUP"
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
n=0
for val in true false true; do
  n=$((n + 1)); A="$OUT/arm$n-renames-$val"; mkdir -p "$A"
  step arm $n: rename_pool_ports = $val
  sudo sed -i '/^rename_pool_ports/d' "$CF"
  sudo sed -i "s/^\[agent\]\$/[agent]\nrename_pool_ports = $val/" "$CF"
  sudo grep -E '^(rename_pool_ports|park_pool_ports|port_pool_size) ' "$CF" | tee "$A/settings.txt"
  agent_restart
  sleep 30                                                   # the pool fills, warm VMs settle
  # it imports sandredu.client: the manual install's virtualenv has it, Kolla-Ansible's does not (its first run
  # stopped on that, RUNLOG 2026-11-08 08:30)
  timeout 600 /opt/sandredu/bin/python3 check_zone_flush.py --template ubuntu-node-v2 --rounds 3 > "$A/zone_flush.log" 2>&1
  echo "zone check exit $?" >> "$A/zone_flush.log"; tail -2 "$A/zone_flush.log"
  START=$(date -u "+%Y-%m-%d %H:%M:%S")
  n0=$(ticks neutron-server); m0=$(ticks mariadbd); o0=$(ticks 'ovsdb-server|ovn-northd')
  python3 soak.py --template ubuntu-node-v2 --hours "$(python3 -c "print($MIN / 60)")" --concurrency 2 \
    --report-every 250 --out "$A/soak.json" > "$A/soak.log" 2>&1
  n1=$(ticks neutron-server); m1=$(ticks mariadbd); o1=$(ticks 'ovsdb-server|ovn-northd')
  python3 - "$A/soak.json" "$HZ" "$n0" "$n1" "$m0" "$m1" "$o0" "$o1" <<'PY' | tee "$A/summary.txt"
import json, sys
s = json.load(open(sys.argv[1]))["summary"]
hz = int(sys.argv[2])
n0, n1, m0, m1, o0, o1 = (int(x) for x in sys.argv[3:9])
print(f"cycles {s.get('cycles')} failed {s.get('failed')}; CPU seconds over the soak: neutron-server "
      f"{(n1 - n0) / hz:.1f}, mariadbd {(m1 - m0) / hz:.1f}, ovsdb-server and ovn-northd {(o1 - o0) / hz:.1f}")
PY
  PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
  sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
    "select timings from sandboxes where created_at >= '$START' and project_id is not null and timings is not null" \
    2>/dev/null > "$A/create_timings_rows.jsonl"
  python3 create_timings.py "$A/create_timings_rows.jsonl" > "$A/create_timings.json"
  python3 - "$A/create_timings.json" <<'PY' | tee -a "$A/summary.txt"
import json, sys
d = json.load(open(sys.argv[1]))
p = d["cold_parts"]["port_create_ms"]
t = d["cold_conductor_total_ms"]
print(f"creates {d['rows']}: warm {d['warm']}, cold {d['cold']}, cold with a pool port {d['cold_port_from_pool']}; "
      f"cold port_create_ms median {p.get('median')} p90 {p.get('p90')}; cold total median {t.get('median')} "
      f"p90 {t.get('p90')}")
PY
  sudo python3 log_warnings.py --since "$START" $L/sandredu-agent.log $L/sandredu-conductor.log $L/sandredu-api.log \
    > "$A/log_warnings.json"
  echo "ports whose zone did not go: $(sudo awk -v s="$START" '$0 >= s' $L/sandredu-agent.log | grep -c 'did not release its conntrack zone')" \
    | tee -a "$A/summary.txt"
done
step restore the agent configuration
sudo install -m 0600 "$BACKUP" "$CF" && sudo rm -f "$BACKUP"
sudo grep -E '^(rename_pool_ports|park_pool_ports|port_pool_size) ' "$CF" || echo "rename_pool_ports not set: default"
agent_restart
step all done

#!/usr/bin/env bash
# Runs INSIDE the VM on code with [seam] warm_max_per_template (proposal P21, opt-in): two soaks of MIN minutes at
# concurrency 2 with the default seam sizing warm sets from demand (cap 8), first with port renames (the default),
# then with [agent] rename_pool_ports = false as well; the conductor and the agent restarted for each. Per arm:
# cycles and failures, the share of cold creates and their timings (create_timings.py), the warm count of the soak's
# template every 30 s, warnings. Compare with rename-ab.sh's arms (the fixed warm set of 2). Both rendered
# configurations are restored at the end, from copies kept outside the output directory (they hold credentials).
# Usage: warm-demand-run.sh [minutes per arm] [venv] [output directory]
set -u
MIN="${1:-15}"; V="${2:-/opt/kolla-venv}"; OUT="${3:-/home/sandredu/m-warm-demand}"
mkdir -p "$OUT"
CC=/etc/kolla/sandredu-conductor/sandredu.conf
CA=/etc/kolla/sandredu-agent/sandredu.conf
BC=/home/sandredu/warm-demand-conductor.conf.before
BA=/home/sandredu/warm-demand-agent.conf.before
L=/var/log/kolla/sandredu
step() { echo "== $* $(date -u +%T)"; }
restart() {   # $1: conductor or agent
  sudo systemctl restart "kolla-sandredu_$1-container"
  for i in $(seq 60); do sudo podman ps --format "{{.Names}} {{.Status}}" | grep -q "sandredu_$1 .*healthy" && break; sleep 5; done
}
set_opt() {   # file section key value: the key set once in that section (the section added when missing)
  sudo sed -i "/^$3 *=/d" "$1"
  if sudo grep -q "^\[$2\]\$" "$1"; then
    sudo sed -i "s/^\[$2\]\$/[$2]\n$3 = $4/" "$1"
  else
    printf '\n[%s]\n%s = %s\n' "$2" "$3" "$4" | sudo tee -a "$1" > /dev/null
  fi
}

step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
sudo install -m 0600 "$CC" "$BC"
sudo install -m 0600 "$CA" "$BA"
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
n=0
for renames in true false; do
  n=$((n + 1)); A="$OUT/arm$n-cap8-renames-$renames"; mkdir -p "$A"
  step arm $n: warm_max_per_template = 8, rename_pool_ports = $renames
  set_opt "$CC" seam warm_max_per_template 8
  set_opt "$CA" agent rename_pool_ports "$renames"
  sudo grep -hE '^(warm_max_per_template|rename_pool_ports|park_pool_ports|port_pool_size) ' "$CC" "$CA" | tee "$A/settings.txt"
  restart conductor; restart agent
  sleep 30
  START=$(date -u "+%Y-%m-%d %H:%M:%S")
  ( while true; do
      echo "$(date -u +%T) $(/opt/sandredu/bin/openstack sandbox host list -f json 2>/dev/null | python3 -c "
import json, sys
print(' '.join(f\"{h['name']}={h.get('warm')}\" for h in json.load(sys.stdin)))" 2>/dev/null)"
      sleep 30
    done ) > "$A/warm.txt" 2>&1 &
  WS=$!
  python3 soak.py --template ubuntu-node-v2 --hours "$(python3 -c "print($MIN / 60)")" --concurrency 2 \
    --report-every 250 --out "$A/soak.json" > "$A/soak.log" 2>&1
  kill $WS 2>/dev/null
  PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
  sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
    "select timings from sandboxes where created_at >= '$START' and project_id is not null and timings is not null" \
    2>/dev/null > "$A/create_timings_rows.jsonl"
  python3 create_timings.py "$A/create_timings_rows.jsonl" > "$A/create_timings.json"
  python3 - "$A/soak.json" "$A/create_timings.json" <<'PY' | tee "$A/summary.txt"
import json, sys
s = json.load(open(sys.argv[1]))["summary"]
d = json.load(open(sys.argv[2]))
p = d["cold_parts"]["port_create_ms"]
t = d["cold_conductor_total_ms"]
print(f"cycles {s.get('cycles')} failed {s.get('failed')}; creates {d['rows']}: warm {d['warm']}, cold {d['cold']} "
      f"({100 * d['cold'] / max(1, d['rows']):.1f} %), cold with a pool port {d['cold_port_from_pool']}; cold "
      f"port_create_ms median {p.get('median')}; cold total median {t.get('median')}")
PY
  tail -3 "$A/warm.txt" | tee -a "$A/summary.txt"
  sudo python3 log_warnings.py --since "$START" $L/sandredu-agent.log $L/sandredu-conductor.log $L/sandredu-api.log \
    > "$A/log_warnings.json"
done
step restore both configurations
sudo install -m 0600 "$BC" "$CC" && sudo install -m 0600 "$BA" "$CA" && sudo rm -f "$BC" "$BA"
restart conductor; restart agent
step all done

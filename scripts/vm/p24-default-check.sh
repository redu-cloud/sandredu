#!/usr/bin/env bash
# Runs INSIDE the VM on code with P24 (8c345e2 or later): the shipped defaults' port settings under churn. Every live
# run without port renames before it had [agent] park_pool_ports on (this VM sets it for issue #19); the defaults are
# park_pool_ports = false and rename_pool_ports = false. Two arms, the agent restarted for each, the lines taken out of
# the agent's configuration so that the code's defaults apply:
#   arm-park-on:   park_pool_ports = True (the VM's setting), rename_pool_ports unset (default false);
#   arm-defaults:  both unset (both false); at that agent start prune_parked removes the parked interfaces.
# Each arm: tools/check_zone_flush.py (3 rounds), MIN minutes of churn at concurrency 2, the creates' pool hits and
# port times (create_timings.py), warnings since the arm began, ports whose zone did not go, the OVS interfaces and
# parked interfaces, and Nova's libvirtd threads and mdevctl threads every 30 s (without parking each sandbox's
# device leaves the host's namespace, and libvirt 10.0 starts an mdevctl thread for it, issue #19). At the end the
# agent's configuration is restored (from a copy kept outside the output directory: it holds credentials) and
# nova_libvirt is restarted, which clears piled-up mdevctl threads (RUNLOG 2026-11-07 21:47).
# Usage: p24-default-check.sh [minutes per arm] [venv] [output directory]
set -u
MIN="${1:-5}"; V="${2:-/opt/kolla-venv}"; OUT="${3:-/home/sandredu/m-p24-defaults}"
mkdir -p "$OUT"
CF=/etc/kolla/sandredu-agent/sandredu.conf
L=/var/log/kolla/sandredu
BACKUP=/home/sandredu/p24-check-agent.conf.before
step() { echo "== $* $(date -u +%T)"; }
agent_restart() {
  sudo systemctl restart kolla-sandredu_agent-container
  for i in $(seq 60); do sudo podman ps --format "{{.Names}} {{.Status}}" | grep -q "sandredu_agent .*healthy" && break; sleep 5; done
}
restart_libvirt() {
  sudo systemctl restart kolla-nova_libvirt-container
  for i in $(seq 60); do sudo podman ps --format '{{.Names}} {{.Status}}' | grep -q '^nova_libvirt .*healthy' && break; sleep 5; done
  sudo podman ps --format '{{.Names}} {{.Status}}' | grep '^nova_libvirt'
}
libvirt_sample() {   # $1: file; libvirtd's threads and the mdevctl threads among them
  local p; p=$(pgrep -f '^/usr/sbin/libvirtd' | head -1)
  if [ -z "$p" ]; then echo "$(date -u +%T) no libvirtd" >> "$1"; return; fi
  echo "$(date -u +%T) threads $(ls /proc/$p/task | wc -l) mdevctl-threads $(sudo sh -c "cat /proc/$p/task/*/comm 2>/dev/null" | grep -c '^mdevctl-thread$')" >> "$1"
}
ovs_state() {
  echo "OVN conntrack zone keys on br-int: $(sudo podman exec openvswitch_vswitchd ovs-vsctl get Bridge br-int external_ids | tr ',' '\n' | grep -c 'ct-zone-[0-9a-f]\{8\}-')"
  echo "OVS interfaces of sandredu: $(sudo podman exec openvswitch_vswitchd ovs-vsctl --format=csv --no-headings --columns=name find Interface external_ids:sandredu=1 | wc -l)"
  echo "parked interfaces: $(sudo ip -n sbpark -o link show 2>/dev/null | grep -c ' sp')"
}

step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
sudo install -m 0600 "$CF" "$BACKUP"
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
for arm in park-on defaults; do
  A="$OUT/arm-$arm"; mkdir -p "$A"
  step arm $arm
  sudo sed -i '/^rename_pool_ports/d' "$CF"
  [ "$arm" = defaults ] && sudo sed -i '/^park_pool_ports/d' "$CF"
  { sudo grep -E '^(rename_pool_ports|park_pool_ports|port_pool_size) ' "$CF"
    echo "(lines not shown are unset: the code's default)"; } | tee "$A/settings.txt"
  ovs_state > "$A/ovs_before_restart.txt"
  agent_restart
  sleep 30                                                   # the pool fills, warm VMs settle
  ovs_state | tee "$A/ovs_after_restart.txt"
  libvirt_sample "$A/libvirt.txt"
  timeout 600 /opt/sandredu/bin/python3 check_zone_flush.py --template ubuntu-node-v2 --rounds 3 > "$A/zone_flush.log" 2>&1
  echo "zone check exit $?" >> "$A/zone_flush.log"; tail -2 "$A/zone_flush.log"
  START=$(date -u "+%Y-%m-%d %H:%M:%S")
  python3 soak.py --template ubuntu-node-v2 --hours "$(python3 -c "print($MIN / 60)")" --concurrency 2 \
    --report-every 250 --out "$A/soak.json" > "$A/soak.log" 2>&1 &
  S=$!
  while kill -0 $S 2>/dev/null; do libvirt_sample "$A/libvirt.txt"; sleep 30; done
  wait $S; echo "soak exit $?" | tee -a "$A/summary.txt"
  libvirt_sample "$A/libvirt.txt"; tail -1 "$A/libvirt.txt" | tee -a "$A/summary.txt"
  python3 - "$A/soak.json" <<'PY' | tee -a "$A/summary.txt"
import json, sys
s = json.load(open(sys.argv[1]))["summary"]
print(f"cycles {s.get('cycles')} failed {s.get('failed')} paths {s.get('paths')} errors {s.get('errors')}")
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
print(f"creates {d['rows']}: warm {d['warm']}, cold {d['cold']}, cold with a pool port {d['cold_port_from_pool']}, "
      f"cold waiting for OVN {d.get('cold_ovn_not_installed')}; cold port_create_ms median {p.get('median')} "
      f"p90 {p.get('p90')}; cold total median {t.get('median')} p90 {t.get('p90')}")
PY
  sudo python3 log_warnings.py --since "$START" $L/sandredu-agent.log $L/sandredu-conductor.log $L/sandredu-api.log \
    > "$A/log_warnings.json"
  python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print('warnings', {k.rsplit('/',1)[-1]: v['total'] for k, v in d.items()})" \
    "$A/log_warnings.json" | tee -a "$A/summary.txt"
  echo "ports whose zone did not go: $(sudo awk -v s="$START" '$0 >= s' $L/sandredu-agent.log | grep -c 'did not release its conntrack zone')" \
    | tee -a "$A/summary.txt"
  ovs_state | tee "$A/ovs_end.txt"
done
step restore the agent configuration
sudo install -m 0600 "$BACKUP" "$CF" && sudo rm -f "$BACKUP"
sudo grep -E '^(rename_pool_ports|park_pool_ports|port_pool_size) ' "$CF"
agent_restart
sleep 30
ovs_state | tee "$OUT/ovs_restored.txt"
step restart nova_libvirt, which clears mdevctl threads
libvirt_sample "$OUT/libvirt_restart.txt"
restart_libvirt
sleep 20
libvirt_sample "$OUT/libvirt_restart.txt"; cat "$OUT/libvirt_restart.txt"
/opt/sandredu/bin/openstack compute service list -f value -c Binary -c State -c Status | tee "$OUT/compute_services.txt"
step all done

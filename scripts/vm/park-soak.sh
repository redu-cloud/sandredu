#!/usr/bin/env bash
# Runs INSIDE the VM after scripts/vm/park-check.sh: [agent] park_pool_ports on (and a larger port pool, so that
# fewer sandboxes need a new port), a short soak, and what it changes: network device events in the host's
# namespace per sandbox (udevadm), Nova's libvirtd (threads, `mdevctl` threads, CPU), the share of sandboxes that
# reused a parked interface and their cold-create timings (create_timings.py), deletes, warnings, and the end state
# (parked interfaces, OVS interfaces, sandbox directories). The agent's configuration is restored at the end unless
# --keep is given (then parking stays on, for the final soak).
# Usage: park-soak.sh [minutes] [venv] [output directory] [--keep]
set -u
MIN="${1:-10}"; V="${2:-/opt/kolla-venv}"; OUT="${3:-/home/sandredu/m-park}"; KEEP="${4:-}"
mkdir -p "$OUT"
CF=/etc/kolla/sandredu-agent/sandredu.conf
L=/var/log/kolla/sandredu
step() { echo "== $* $(date -u +%T)"; }
agent_restart() {
  sudo systemctl restart kolla-sandredu_agent-container
  for i in $(seq 60); do sudo podman ps --format "{{.Names}} {{.Status}}" | grep -q "sandredu_agent .*healthy" && break; sleep 5; done
}
libvirt_sample() {
  local p; p=$(pgrep -f '^/usr/sbin/libvirtd' | head -1)
  [ -n "$p" ] || { echo "$(date -u +%T) no libvirtd"; return; }
  echo "$(date -u +%T) libvirtd threads $(ls /proc/$p/task | wc -l) mdevctl-threads $(sudo sh -c "cat /proc/$p/task/*/comm 2>/dev/null" | grep -c '^mdevctl-thread$') cpu_ticks(own,children) $(awk '{print $14+$15, $16+$17}' /proc/$p/stat)"
}

step settings
# outside $OUT: the agent configuration holds credentials, and vm-fetch-measurements.sh copies every file in $OUT
# off the VM (the first run kept it there; only its root-only mode stopped the copy)
BACKUP=/home/sandredu/park-soak-agent.conf.before
sudo install -m 0600 "$CF" "$BACKUP"
sudo sed -i '/^park_pool_ports/d; /^port_pool_size/d' "$CF"
sudo sed -i 's/^\[agent\]$/[agent]\npark_pool_ports = true\nport_pool_size = 6/' "$CF"
sudo grep -A3 '^\[agent\]' "$CF" | head -4
agent_restart
sleep 30                                                     # the pool fills, warm VMs settle
step soak $MIN minutes with parking
START=$(date -u "+%Y-%m-%d %H:%M:%S")
sudo timeout $((MIN * 60 + 30)) udevadm monitor --kernel --subsystem-match=net > "$OUT/udev-net.txt" 2>&1 &
UDEV=$!
( while true; do libvirt_sample; sleep 60; done ) > "$OUT/libvirt.txt" 2>&1 &
LS=$!
( cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin &&
  python3 soak.py --template ubuntu-node-v2 --hours "$(python3 -c "print($MIN / 60)")" --concurrency 2 \
    --report-every 250 --out "$OUT/soak.json" > "$OUT/soak.log" 2>&1 )
kill $LS 2>/dev/null; libvirt_sample >> "$OUT/libvirt.txt"
wait $UDEV 2>/dev/null
CYCLES=$(python3 -c "import json; print(json.load(open('$OUT/soak.json'))['summary']['cycles'])")
echo "cycles $CYCLES, kernel net events in the host namespace $(grep -c '^KERNEL\[' "$OUT/udev-net.txt")" | tee "$OUT/summary.txt"
cat "$OUT/libvirt.txt" | tee -a "$OUT/summary.txt"
step timings and warnings
cd ~/sandredu-scripts
sudo python3 delete_timings.py --conductor-log $L/sandredu-conductor.log --agent-log $L/sandredu-agent.log \
  --since "$START" > "$OUT/delete_timings.json"
PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
  "select timings from sandboxes where created_at >= '$START' and project_id is not null and timings is not null" \
  2>/dev/null > "$OUT/create_timings_rows.jsonl"
python3 create_timings.py "$OUT/create_timings_rows.jsonl" > "$OUT/create_timings.json"
python3 - "$OUT/create_timings_rows.jsonl" <<'PY' | tee -a "$OUT/summary.txt"
import json, statistics, sys
rows = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
nets = [((r.get("agent") or {}).get("network") or {}) for r in rows]
cold = [n for n in nets if n]
reused = [n for n in cold if n.get("iface_reused")]
print(f"cold creates with a network: {len(cold)}, interface reused: {len(reused)}, "
      f"port from the pool: {sum(1 for n in cold if n.get('port_from_pool'))}")
for name, group in (("reused", reused), ("made", [n for n in cold if not n.get("iface_reused")])):
    for k in ("plug_ms", "ovn_installed_ms"):
        v = sorted(n[k] for n in group if k in n)
        if v:
            print(f"  {name}: {k} median {statistics.median(v):.1f}, p90 {v[int(len(v) * 0.9)]:.1f} (n {len(v)})")
PY
sudo python3 log_warnings.py --since "$START" $L/sandredu-agent.log $L/sandredu-conductor.log $L/sandredu-api.log \
  > "$OUT/log_warnings.json"
step end state
{
  echo "parked interfaces: $(sudo ip -n sbpark -o link show 2>/dev/null | grep -c ' sp')"
  echo "OVS interfaces of sandredu: $(sudo podman exec openvswitch_vswitchd ovs-vsctl --format=csv --no-headings --columns=name find Interface external_ids:sandredu=1 | wc -l)"
  echo "sandbox directories: $(sudo sh -c 'ls -d /var/lib/sandredu/sandboxes/*/ 2>/dev/null' | grep -vc archive)"
  echo "sandbox namespaces: $(ip netns list | grep -c '^sbx-')"
} | tee -a "$OUT/summary.txt"
step parked interfaces are unbound from OVN: no iface-id, no ovn-installed, no ct zone of their port on br-int
OVS="sudo podman exec openvswitch_vswitchd ovs-vsctl"
ROWS=$($OVS --format=csv --no-headings --columns=name,external_ids find Interface external_ids:vm-uuid=parked)
echo "$ROWS" | head -3 | cut -c1-220 | tee -a "$OUT/summary.txt"
echo "parked rows with iface-id: $(echo "$ROWS" | grep -c 'iface-id='), with ovn-installed: $(echo "$ROWS" | grep -c 'ovn-installed')" \
  | tee -a "$OUT/summary.txt"
BRX=$($OVS get Bridge br-int external_ids)
for P in $(echo "$ROWS" | grep -o 'sandredu-port=""[0-9a-f-]*' | sed 's/.*""//'); do
  echo "$BRX" | grep -q "ct-zone-$P" && echo "zone still held for parked port $P" | tee -a "$OUT/summary.txt"
done
step a parked pool port deleted in Neutron is replaced, not handed out dead
DEAD=$(echo "$ROWS" | grep -o 'sandredu-port=""[0-9a-f-]*' | sed 's/.*""//' | head -1)
if [ -n "$DEAD" ]; then
  ( source "$V/bin/activate" && export OS_CLOUD=kolla-admin && openstack port delete "$DEAD" ) && echo "deleted port $DEAD"
  T2=$(date -u "+%Y-%m-%d %H:%M:%S")
  ( cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin &&
    python3 soak.py --template ubuntu-node-v2 --cycles 24 --concurrency 1 --report-every 24 --out "$OUT/dead-port.json" \
      > "$OUT/dead-port.log" 2>&1 )
  tail -n 1 "$OUT/dead-port.log" | cut -c1-200 | tee -a "$OUT/summary.txt"
  echo "agent: dead pool port lines since $T2: $(sudo awk -v s="$T2" 'substr($0,1,19) >= s' $L/sandredu-agent.log | grep -c 'no longer exists in Neutron')" \
    | tee -a "$OUT/summary.txt"
fi
if [ "$KEEP" != "--keep" ]; then
  step restore the agent configuration
  sudo cp "$BACKUP" "$CF" && sudo rm -f "$BACKUP"
  agent_restart
  sleep 15
  echo "parked interfaces after the restart without parking: $(sudo ip -n sbpark -o link show 2>/dev/null | grep -c ' sp')" \
    | tee -a "$OUT/summary.txt"
fi
step all done

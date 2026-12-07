#!/usr/bin/env bash
# Runs INSIDE the VM on the deployed code: the soak proposal P24 waits for, [agent] rename_pool_ports = false for HOURS
# hours (scripts/vm/final-soak.sh: memory reports, libvirtd samples, delete and create timings, warnings, the
# consistency check), with tools/check_zone_flush.py before and after it. The agent's rendered configuration is
# restored at the end, from a copy kept outside the output directory (it holds credentials).
# Usage: soak-renames-off.sh [hours] [venv] [output directory]
set -u
H="${1:-4}"; V="${2:-/opt/kolla-venv}"; OUT="${3:-/home/sandredu/m2026.2-renames-off}"
mkdir -p "$OUT"
CF=/etc/kolla/sandredu-agent/sandredu.conf
BACKUP=/home/sandredu/soak-renames-off-agent.conf.before
step() { echo "== $* $(date -u +%T)"; }
agent_restart() {
  sudo systemctl restart kolla-sandredu_agent-container
  for i in $(seq 60); do sudo podman ps --format "{{.Names}} {{.Status}}" | grep -q "sandredu_agent .*healthy" && break; sleep 5; done
}
zone_check() {   # $1: file
  ( cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin &&
    timeout 600 /opt/sandredu/bin/python3 check_zone_flush.py --template ubuntu-node-v2 --rounds 3 > "$1" 2>&1
    echo "zone check exit $?" >> "$1" )
  tail -2 "$1"
}
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
sudo install -m 0600 "$CF" "$BACKUP"
sudo sed -i '/^rename_pool_ports/d' "$CF"
sudo sed -i 's/^\[agent\]$/[agent]\nrename_pool_ports = false/' "$CF"
sudo grep -E '^(rename_pool_ports|park_pool_ports|port_pool_size) ' "$CF" | tee "$OUT/settings.txt"
agent_restart
sleep 30
step zone check before; zone_check "$OUT/zone_flush_before.log"
step soak $H h; bash ~/sandredu-scripts/final-soak.sh "$H" "$V" "$OUT"
step zone check after; zone_check "$OUT/zone_flush_after.log"
step end state
{
  echo "OVN conntrack zone keys on br-int: $(sudo podman exec openvswitch_vswitchd ovs-vsctl get Bridge br-int external_ids | tr ',' '\n' | grep -c 'ct-zone-[0-9a-f]\{8\}-')"
  echo "OVS interfaces of sandredu: $(sudo podman exec openvswitch_vswitchd ovs-vsctl --format=csv --no-headings --columns=name find Interface external_ids:sandredu=1 | wc -l)"
  echo "parked interfaces: $(sudo ip -n sbpark -o link show 2>/dev/null | grep -c ' sp')"
  echo "warnings about zones: $(sudo grep -c 'did not release its conntrack zone' /var/log/kolla/sandredu/sandredu-agent.log)"
} | tee "$OUT/end_state.txt"
step restore the agent configuration
sudo install -m 0600 "$BACKUP" "$CF" && sudo rm -f "$BACKUP"
sudo grep -E '^(rename_pool_ports|park_pool_ports|port_pool_size) ' "$CF" || true
agent_restart
step all done

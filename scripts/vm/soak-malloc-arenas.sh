#!/usr/bin/env bash
# Runs INSIDE the VM on code with [DEFAULT] malloc_arena_max (the branch malloc-arenas, deployed with
# `scripts/vm-deploy.sh --restart COMMIT`): the soak issue #17's experiment waits for. The soak without renames
# (soak-renames-off.sh, 2026-11-08 10:09 to 14:09) is the baseline: the same port settings (no renames, parking on, a
# pool of 6) and the same final-soak.sh (memory reports, libvirtd samples, delete and create timings, warnings, the
# consistency check), with malloc_arena_max = ARENAS in the API's, conductor's and agent's configuration. Each of
# the three must log "malloc arenas capped at ARENAS" after its restart, or the soak does not run. The three
# configurations are restored at the end, from copies kept outside the output directory (they hold credentials).
# Usage: soak-malloc-arenas.sh [hours] [arenas] [venv] [output directory]
set -u
H="${1:-4}"; N="${2:-2}"; V="${3:-/opt/kolla-venv}"; OUT="${4:-/home/sandredu/m2026.2-malloc-arenas}"
mkdir -p "$OUT"
L=/var/log/kolla/sandredu
step() { echo "== $* $(date -u +%T)"; }
restart_services() {
  sudo systemctl restart kolla-sandredu_api-container kolla-sandredu_conductor-container kolla-sandredu_agent-container
  for c in sandredu_api sandredu_conductor sandredu_agent; do
    for i in $(seq 60); do sudo podman ps --format "{{.Names}} {{.Status}}" | grep -q "^$c .*healthy" && break; sleep 5; done
  done
  sudo podman ps --format "{{.Names}} {{.Status}}" | grep '^sandredu_'
}
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
SINCE=$(date -u "+%Y-%m-%d %H:%M:%S")
for s in api conductor agent; do
  CF=/etc/kolla/sandredu-$s/sandredu.conf
  sudo install -m 0600 "$CF" "/home/sandredu/malloc-soak-$s.conf.before"
  sudo sed -i '/^malloc_arena_max/d' "$CF"
  sudo sed -i "s/^\[DEFAULT\]\$/[DEFAULT]\nmalloc_arena_max = $N/" "$CF"
  echo "$s: $(sudo grep -E '^malloc_arena_max ' "$CF")" | tee -a "$OUT/settings.txt"
done
{ sudo grep -E '^(rename_pool_ports|park_pool_ports|port_pool_size) ' /etc/kolla/sandredu-agent/sandredu.conf
  echo "(rename_pool_ports not shown: the code's default, false since P24)"; } | tee -a "$OUT/settings.txt"
restart_services
sleep 30
ok=1
for s in api conductor agent; do
  n=$(sudo awk -v t="$SINCE" '$0 >= t' "$L/sandredu-$s.log" | grep -c "malloc arenas capped at $N")
  echo "$s: lines 'malloc arenas capped at $N' since $SINCE: $n" | tee -a "$OUT/settings.txt"
  [ "$n" -ge 1 ] || ok=0
done
if [ "$ok" = 1 ]; then
  step soak $H h; bash ~/sandredu-scripts/final-soak.sh "$H" "$V" "$OUT"
else
  step FAILED: a service did not log the cap, no soak
fi
step restore the configurations
for s in api conductor agent; do
  B="/home/sandredu/malloc-soak-$s.conf.before"
  sudo install -m 0600 "$B" "/etc/kolla/sandredu-$s/sandredu.conf" && sudo rm -f "$B"
done
sudo grep -c '^malloc_arena_max' /etc/kolla/sandredu-{api,conductor,agent}/sandredu.conf
restart_services
step all done

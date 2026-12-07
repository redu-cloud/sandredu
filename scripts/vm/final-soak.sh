#!/usr/bin/env bash
# Runs INSIDE the VM: the release's soak on the deployed code, as the second 2025.1 soak was run (scripts/vm/soak-run.sh,
# template ubuntu-node-v2, concurrency 2), plus what that one lacked: memory reports of the agent and the conductor
# (kill -USR1, bfd3e28) at the start, after 15 minutes and then every 2 hours, so growth after the first hour (when
# the agent's one-hour cleanup record stops growing) shows apart from growth before it; the conductor's fanout
# stream before and after; delete and create timings and warnings over the soak's window; the consistency check of
# soak-run.sh (it counts sandbox directories left behind since d91cfae); Nova's libvirtd every 10 minutes.
# Usage: final-soak.sh <hours> [venv] [output directory]
set -u
H="${1:?hours}"; V="${2:-/opt/kolla-venv}"; OUT="${3:-/home/sandredu/m-final-soak}"; mkdir -p "$OUT"
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts
L=/var/log/kolla/sandredu
PY=/var/lib/kolla/venv/bin/python3
memreport() {
  # only when the running code has the handler: a process without it ends on USR1 (its default action)
  if sudo podman exec sandredu_agent $PY -c "from sandredu.common.debug import enable_memory_reports" 2>/dev/null; then
    sudo podman kill --signal USR1 sandredu_agent sandredu_conductor > /dev/null && echo "memory reports asked $(date -u +%T)"
  else
    echo "the running code has no memory reports; not signalled"
  fi
}
fanout() { echo "$(date -u +%T) $(sudo podman exec rabbitmq rabbitmqctl list_queues -q name messages 2>/dev/null \
  | grep '^sandredu-conductor_fanout' | awk '{print $2}')"; }
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
START=$(date -u "+%Y-%m-%d %H:%M:%S")
fanout | tee "$OUT/fanout.txt"
memreport
SECONDS_TOTAL=$(python3 -c "print(int(float('$H') * 3600))")
# Nova's libvirtd every 10 minutes: its threads, mdevctl threads and CPU (issue #19)
( while true; do
    P=$(pgrep -f '^/usr/sbin/libvirtd' | head -1)
    [ -n "$P" ] && echo "$(date -u +%T) threads $(ls /proc/$P/task | wc -l) mdevctl-threads $(sudo sh -c "cat /proc/$P/task/*/comm 2>/dev/null" | grep -c '^mdevctl-thread$') cpu_ticks(own,children) $(awk '{print $14+$15, $16+$17}' /proc/$P/stat)"
    sleep 600
  done ) > "$OUT/libvirt.txt" 2>&1 &
LIBVIRT=$!
( sleep 900; memreport; t=900
  while [ $((t + 7200)) -lt "$SECONDS_TOTAL" ]; do sleep 7200; t=$((t + 7200)); memreport; done ) &
REPORTER=$!
step soak $H h from $START; bash soak-run.sh "$H" "$V" 2 | tee "$OUT/soak-run.txt"
kill $REPORTER $LIBVIRT 2>/dev/null
memreport
SOAKDIR=$(ls -dt /home/sandredu/soak-* | head -1)
for f in "$SOAKDIR"/*; do cp "$f" "$OUT/soak_$(basename "$f")"; done && echo "copied $SOAKDIR"
fanout | tee -a "$OUT/fanout.txt"
sleep 5
sudo grep -h "memory report:" $L/sandredu-agent.log $L/sandredu-conductor.log \
  | awk -v s="$START" 'substr($0, 1, 19) >= s' > "$OUT/memory_reports.txt"
echo "$(wc -l < "$OUT/memory_reports.txt") memory report lines"
step delete timings
sudo python3 delete_timings.py --conductor-log $L/sandredu-conductor.log --agent-log $L/sandredu-agent.log \
  --since "$START" | tee "$OUT/delete_timings.json"
step create timings
PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
  "select timings from sandboxes where created_at >= '$START' and project_id is not null and timings is not null" \
  2>/dev/null > "$OUT/create_timings_rows.jsonl"
python3 create_timings.py "$OUT/create_timings_rows.jsonl" | tee "$OUT/create_timings.json"
step log warnings
sudo python3 log_warnings.py --since "$START" $L/sandredu-agent.log $L/sandredu-conductor.log $L/sandredu-api.log \
  | tee "$OUT/log_warnings.json"
step all done

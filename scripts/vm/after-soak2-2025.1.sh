#!/usr/bin/env bash
# Runs INSIDE the VM on 2025.1 after the second soak, once the code of eca403c and later is synced and running
# (scripts/vm-sync-src.sh and scripts/vm-sync-devmode.sh on the host): deletes measured again with a 20 minute soak
# at concurrency 2 (tools/delete_timings.py and tools/create_timings.py over its window, to compare with the
# second soak: double cleanups, false orphans and dead ports should be gone, pool misses fewer), then the silent-agent
# check (tools/check_host_down.py) on the release redu runs. The agent and the conductor write memory reports
# (kill -USR1, bfd3e28) at the soak's start, 5 minutes in and at its end: what grew in the agent between the last two
# (+10.9 MB/h in the second soak). Never the vmm or owner processes: a process without the handler ends on USR1 (its
# default action), and only the agent's code is checked here.
# Usage: [SKIP_HOST_DOWN=1] after-soak2-2025.1.sh [output directory]
set -u
step() { echo "== $* $(date -u +%T)"; }
memreport() {
  if sudo podman exec sandredu_agent /var/lib/kolla/venv/bin/python3 -c \
      "from sandredu.common.debug import enable_memory_reports" 2>/dev/null; then
    sudo podman kill --signal USR1 sandredu_agent sandredu_conductor > /dev/null && echo "memory reports asked $(date -u +%T)"
  else
    echo "the running code has no memory reports; not signalled"
  fi
}
cd ~/sandredu-scripts
OUT=${1:-/home/sandredu/m2025.1-deletes}; mkdir -p $OUT
# dev mode installs the synced source when a container starts, after systemctl has returned: a db sync before that
# ends runs the old code and stops at its head
step wait for the new code in the conductor
for i in $(seq 60); do
  sudo podman exec sandredu_conductor sh -c 'ls /var/lib/kolla/venv/lib/python3*/site-packages/sandredu/db/migration/versions/' \
    2>/dev/null | grep -q '^0006_' && break
  sleep 5
done
# until the schema is the code's: a db sync while pip still installs can fail (sandredu-manage not there yet), and the
# new code on the old schema fails every sandbox query
step schema
V=""
for i in $(seq 30); do
  sudo podman exec sandredu_conductor /var/lib/kolla/venv/bin/sandredu-manage db sync 2>&1 | tail -2
  V=$(sudo podman exec sandredu_conductor /var/lib/kolla/venv/bin/sandredu-manage db version 2>&1 | tail -1)
  echo "$V" | grep -q '0006_sandbox_post_claim_at' && break
  sleep 10
done
echo "schema: $V"
echo "$V" | grep -q '0006_sandbox_post_claim_at' || { step FAILED: the schema is not 0006; exit 1; }
for c in api conductor agent vmm; do
  sudo podman exec sandredu_$c sh -c 'grep -q set_standby /var/lib/kolla/venv/lib/python3*/site-packages/sandredu/vmm/server.py' \
    && echo "sandredu_$c: the new code" || { step FAILED: sandredu_$c runs older code; exit 1; }
done
# the deploy restarted the vmm, which ended the warm VMs: the agent's start cleans up after them, the conductor calls
# them gone after two reports (20 s) and the planner refills (every 2 s here), before anything is measured
step settle; sleep 120
step the deployed code: owner processes in standby \(c0429a1, [agent] vmm_standby 2\), the vmm and agent logs
echo "owner processes waiting in standby: $(sudo sh -c 'for p in $(pgrep -f "sandredu.cmd.shim --standby"); do readlink /proc/$p/fd/1; done' | grep -c standby.log)"
sudo podman logs --tail 3 sandredu_vmm 2>&1
echo "agent warnings about the vmm's standby: $(sudo grep -c 'vmm standby:' /var/log/kolla/sandredu/sandredu-agent.log)"
START=$(date -u "+%Y-%m-%d %H:%M:%S")
fanout() { echo "$(date -u +%T) $(sudo podman exec rabbitmq rabbitmqctl list_queues -q name messages 2>/dev/null \
  | grep '^sandredu-conductor_fanout' | awk '{print $2}')"; }
fanout | tee $OUT/fanout.txt
memreport
(sleep 300; memreport) &
step short soak from $START; bash soak-run.sh 0.34 /opt/kolla-venv-2025.1 2 | tee $OUT/soak-run.txt
memreport
# its own files (windows, resource samples, consistency) next to the summaries, at the top level that
# vm-fetch-measurements.sh copies
SOAKDIR=$(ls -dt /home/sandredu/soak-* | head -1)
for f in "$SOAKDIR"/*; do cp "$f" "$OUT/soak_$(basename "$f")"; done && echo "copied $SOAKDIR"
fanout | tee -a $OUT/fanout.txt          # messages in the stream before and after (d22e7ad: about 0 added expected)
sleep 5
sudo grep -h "memory report:" /var/log/kolla/sandredu/sandredu-agent.log /var/log/kolla/sandredu/sandredu-conductor.log \
  | awk -v s="$START" 'substr($0, 1, 19) >= s' > $OUT/memory_reports.txt
echo "$(wc -l < $OUT/memory_reports.txt) memory report lines"
step delete timings
sudo python3 delete_timings.py --conductor-log /var/log/kolla/sandredu/sandredu-conductor.log \
  --agent-log /var/log/kolla/sandredu/sandredu-agent.log --since "$START" | tee $OUT/delete_timings.json
step create timings
PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
  "select timings from sandboxes where created_at >= '$START' and project_id is not null and timings is not null" \
  2>/dev/null > $OUT/create_timings_rows.jsonl
python3 create_timings.py $OUT/create_timings_rows.jsonl | tee $OUT/create_timings.json
step log warnings
sudo python3 log_warnings.py --since "$START" /var/log/kolla/sandredu/sandredu-agent.log \
  /var/log/kolla/sandredu/sandredu-conductor.log /var/log/kolla/sandredu/sandredu-api.log | tee $OUT/log_warnings.json
if [ -z "${SKIP_HOST_DOWN:-}" ]; then                 # SKIP_HOST_DOWN=1: a second run after a fix
  step host down
  source /opt/kolla-venv-2025.1/bin/activate && export OS_CLOUD=kolla-admin
  timeout 900 /opt/sandredu/bin/python3 check_host_down.py --template ubuntu-node-v2 | tee $OUT/host_down.json
fi
step all done

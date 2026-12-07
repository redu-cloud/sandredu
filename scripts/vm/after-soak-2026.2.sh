#!/usr/bin/env bash
# Runs INSIDE the VM after the 2025.1 soak: back to 2026.2 with every fix of 2026-11-07, then the checks and
# measurements that 2025.1 had (bare RPC, long exec, measurement set, quiet-host runs, idle resume, ranged reads).
# Sync the code first (scripts/vm-sync-src.sh and scripts/vm-sync-devmode.sh on the host).
# Usage: [SKIP_SWITCH=1] [OUT=<directory>] after-soak-2026.2.sh
set -u
step() { echo "== $* $(date -u +%T)"; }
if [ -z "${SKIP_SWITCH:-}" ]; then          # SKIP_SWITCH=1: 2026.2 runs already (a second run)
  step switch back; bash ~/sandredu-scripts/switch-back-2026.2.sh || { step FAILED switch; exit 1; }
fi
cd ~/sandredu-scripts && source /opt/kolla-venv/bin/activate && export OS_CLOUD=kolla-admin
O=/opt/sandredu/bin/openstack
PY=/var/lib/kolla/venv/bin/python3
OUT=${OUT:-/home/sandredu/m2026.2-fixed}; mkdir -p $OUT
step versions; sudo podman exec sandredu_api $PY -c "import importlib.metadata as m; print({p: m.version(p) for p in ('oslo.messaging', 'oslo.db', 'oslo.limit')})"
# the switch made a new database: the templates the checks below use come first (measure-set.sh makes them too,
# after the long exec check, which then found no template)
step templates
R=$($O image show sandredu-ubuntu-node-rootfs-v2 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
$O sandbox template show ubuntu-node-v2 >/dev/null 2>&1 || $O sandbox template create ubuntu-node-v2 --rootfs $R --kernel $K --warmup "node -v" --warm 2 --public -f value -c id
$O sandbox template show ubuntu-node-ch >/dev/null 2>&1 || $O sandbox template create ubuntu-node-ch --engine cloud-hypervisor --rootfs $R --kernel $K --warmup "node -v" --warm 2 --public -f value -c id
# as the service user: run as root, its lock directory came out root's, and the API's own RPC calls failed
step rpc; sudo podman exec -i --user sandredu sandredu_api $PY - --iterations 30 < measure_rpc.py | tee $OUT/rpc.json
step long exec; timeout 400 python3 check_long_exec.py --seconds 75
step measure set; bash measure-set.sh /opt/kolla-venv $OUT
step settled
timeout 1800 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 100 --wait-settled --out $OUT/fc_100_settled.json | tail -14
timeout 1800 python3 measure_first_command.py --template ubuntu-node-ch --iterations 100 --wait-settled --out $OUT/ch_100_settled.json | tail -14
step idle resume
python3 measure_idle_resume.py --template ubuntu-node-v2 --iterations 10 --out $OUT/idle_resume_fc.json | tail -1
python3 measure_idle_resume.py --template ubuntu-node-ch --iterations 10 --out $OUT/idle_resume_ch.json | tail -1
step ranges
R4=$($O image show sandredu-ubuntu-node-rootfs-v4 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
$O sandbox template show ubuntu-node-v4 >/dev/null 2>&1 || $O sandbox template create ubuntu-node-v4 --rootfs $R4 --kernel $K --warmup "node -v" --warm 1 --public -f value -c id
timeout 600 /opt/sandredu/bin/python3 check_file_ranges.py --template ubuntu-node-v4 --mib 20
$O sandbox template delete ubuntu-node-v4
step link-local refused; timeout 300 /opt/sandredu/bin/python3 check_egress_local.py --template ubuntu-node-v2
step cold warm-up A/B, issue 15
CF=/etc/kolla/sandredu-agent/sandredu.conf
agent_restart() {
  sudo systemctl restart kolla-sandredu_agent-container
  for i in $(seq 60); do sudo podman ps --format "{{.Names}} {{.Status}}" | grep -q "sandredu_agent .*healthy" && break; sleep 5; done
}
R=$($O image show sandredu-ubuntu-node-rootfs-v2 -f value -c id)
$O sandbox template create cold-ab --rootfs $R --kernel $K --warmup "node -v" --warm 0 --public -f value -c id
timeout 900 python3 measure_first_command.py --template cold-ab --iterations 11 --out $OUT/cold_prefault_on.json | tail -14
sudo sed -i '/^prefault_cold/d' $CF; sudo sed -i 's/^\[agent\]$/[agent]\nprefault_cold = false/' $CF; agent_restart
sudo grep -A1 "^\[agent\]" $CF | head -2
timeout 900 python3 measure_first_command.py --template cold-ab --iterations 11 --out $OUT/cold_prefault_off.json | tail -14
sudo sed -i '/^prefault_cold/d' $CF; agent_restart
timeout 900 python3 measure_first_command.py --template cold-ab --iterations 11 --out $OUT/cold_prefault_on_again.json | tail -14
step cold owner start A/B, issue 16: owner processes in standby \(c0429a1\), on, off, on
# [agent] vmm_standby, which the agent sends the vmm at every report (the vmm keeps running)
timeout 900 python3 measure_first_command.py --template cold-ab --iterations 11 --out $OUT/cold_standby_on.json | tail -14
sudo sed -i 's/^vmm_standby = .*/vmm_standby = 0/' $CF; agent_restart; sleep 20
sudo grep "^vmm_standby" $CF
timeout 900 python3 measure_first_command.py --template cold-ab --iterations 11 --out $OUT/cold_standby_off.json | tail -14
sudo sed -i 's/^vmm_standby = .*/vmm_standby = 2/' $CF; agent_restart; sleep 20
sudo grep "^vmm_standby" $CF
timeout 900 python3 measure_first_command.py --template cold-ab --iterations 11 --out $OUT/cold_standby_on_again.json | tail -14
$O sandbox template delete cold-ab
step short soak with timings and memory reports, as on 2025.1 \(after-soak2-2025.1.sh\)
START=$(date -u "+%Y-%m-%d %H:%M:%S")
L=/var/log/kolla/sandredu
# kill -USR1 (bfd3e28) to the agent and the conductor only, and only when the running code has the handler: a
# process without it ends on USR1
memreport() {
  if sudo podman exec sandredu_agent $PY -c "from sandredu.common.debug import enable_memory_reports" 2>/dev/null; then
    sudo podman kill --signal USR1 sandredu_agent sandredu_conductor > /dev/null && echo "memory reports asked $(date -u +%T)"
  else
    echo "the running code has no memory reports; not signalled"
  fi
}
memreport
(sleep 300; memreport) &
bash soak-run.sh 0.34 /opt/kolla-venv 2 | tee $OUT/soak-run.txt
memreport
SOAKDIR=$(ls -dt /home/sandredu/soak-* | head -1)
for f in "$SOAKDIR"/*; do cp "$f" "$OUT/soak_$(basename "$f")"; done && echo "copied $SOAKDIR"
sleep 5
sudo grep -h "memory report:" $L/sandredu-agent.log $L/sandredu-conductor.log \
  | awk -v s="$START" 'substr($0, 1, 19) >= s' > $OUT/memory_reports.txt
echo "$(wc -l < $OUT/memory_reports.txt) memory report lines"
sudo python3 delete_timings.py --conductor-log $L/sandredu-conductor.log --agent-log $L/sandredu-agent.log \
  --since "$START" | tee $OUT/delete_timings.json
PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
  "select timings from sandboxes where created_at >= '$START' and project_id is not null and timings is not null" \
  2>/dev/null > $OUT/create_timings_rows.jsonl
python3 create_timings.py $OUT/create_timings_rows.jsonl | tee $OUT/create_timings.json
sudo python3 log_warnings.py --since "$START" $L/sandredu-agent.log $L/sandredu-conductor.log $L/sandredu-api.log \
  | tee $OUT/log_warnings.json
step host down: nothing waits for a silent agent \(2ef7594\)
timeout 900 /opt/sandredu/bin/python3 check_host_down.py --template ubuntu-node-v2 | tee $OUT/host_down.json
step all done

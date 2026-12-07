#!/usr/bin/env bash
# Runs INSIDE the VM on the deployed release code, with nothing else running: the numbers for the README. Quiet-host
# warm runs on both engines first (each create waits until the last claim's warm VM is back), then the measurement
# set (warm with the refill in flight, exec, cold, 10 at once, isolation) and the first exec after an idle pause.
# Before it, the state of Nova's libvirtd and the busiest processes, since the 4 vCPUs are shared with all of
# OpenStack (RUNLOG 2026-11-07 22:49: quiet-host runs came out slower than runs with a refill in flight).
# Usage: release-measure.sh [venv] [output directory]
set -u
V="${1:-/opt/kolla-venv}"; OUT="${2:-/home/sandredu/m-release}"; mkdir -p "$OUT"
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
P=$(pgrep -f '^/usr/sbin/libvirtd' | head -1)
echo "libvirtd threads $(ls /proc/$P/task 2>/dev/null | wc -l)" | tee "$OUT/host.txt"
top -bn1 | head -15 | tail -9 | tee -a "$OUT/host.txt"
step quiet host, Firecracker
timeout 1800 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 100 --wait-settled \
  --out "$OUT/fc_100_settled.json" | tail -3
step quiet host, Cloud Hypervisor
timeout 1800 python3 measure_first_command.py --template ubuntu-node-ch --iterations 100 --wait-settled \
  --out "$OUT/ch_100_settled.json" | tail -3
# each quiet-host run's warm VM, by age (claimed_at minus created_at, when its fill began): whether claims that take
# a just-filled VM are the slower ones (RUNLOG 2026-11-08 01:36, guess (a)). Ids and times only
step warm ages of the quiet-host runs
PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
for f in fc_100_settled ch_100_settled; do
  IDS=$(python3 -c "import json; print(','.join(\"'%s'\" % r['id'] for r in json.load(open('$OUT/$f.json'))['records'] if r.get('id')))" 2>/dev/null)
  [ -n "$IDS" ] && sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
    "select id, created_at, claimed_at from sandboxes where id in ($IDS)" 2>/dev/null > "$OUT/${f}_ages.tsv"
  echo "$f: $(wc -l < "$OUT/${f}_ages.tsv" 2>/dev/null || echo 0) rows"
done
step measurement set
bash measure-set.sh "$V" "$OUT"
step idle resume
python3 measure_idle_resume.py --template ubuntu-node-v2 --iterations 10 --out "$OUT/idle_resume_fc.json" | tail -1
python3 measure_idle_resume.py --template ubuntu-node-ch --iterations 10 --out "$OUT/idle_resume_ch.json" | tail -1
top -bn1 | head -15 | tail -9 >> "$OUT/host.txt"
step all done

#!/usr/bin/env bash
# Runs INSIDE the VM on the deployed main, with nothing else running: the two measurements of docs/next-tasks.md T6.
#  1. Where a cold create's owner start goes on a quiet host: N cold creates one after another on Firecracker and on
#     Cloud Hypervisor (templates with --warm 0, so every create is cold; each template's first create builds its
#     snapshot and is left out), then the creates' timings rows through create_timings.py (restore, the guest
#     agent's connect and first ping, MTU, what is left over). The soak without renames measured the connect at
#     88.1 ms median on a host about 93 % busy (RUNLOG 2026-11-08 14:45). Neither prefault option can change it:
#     both run guest commands after the connect (sandredu/shim/core.py:238-241, 253-256).
#  2. Issue #20, what Neutron still does per sandbox with the default settings (no renames): MIN minutes of churn at
#     concurrency 2 (soak.py), neutron-server's CPU seconds over it, and its log lines about port status in that time.
# Usage: t6-checks.sh [creates per engine] [minutes of churn] [venv] [output directory]
set -u
N="${1:-20}"; MIN="${2:-5}"; V="${3:-/opt/kolla-venv}"; OUT="${4:-/home/sandredu/m-t6}"
mkdir -p "$OUT"
NL=/var/log/kolla/neutron/neutron-server.log
step() { echo "== $* $(date -u +%T)"; }
ticks() {   # utime + stime of every process whose command line matches $1, in clock ticks
  local t=0 p
  for p in $(pgrep -f "$1"); do t=$((t + $(awk '{print $14 + $15}' /proc/$p/stat 2>/dev/null || echo 0))); done
  echo $t
}
rows_since() {   # $1: start time; $2: output file; the timings column of sandboxes created since then
  local PW
  PW=$(sudo grep "^database_password:" /etc/kolla/passwords.yml | awk '{print $2}')
  sudo podman exec mariadb mariadb -uroot -p"$PW" sandredu -N --raw -e \
    "select timings from sandboxes where created_at >= '$1' and project_id is not null and timings is not null" \
    2>/dev/null > "$2"
}
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
O=/opt/sandredu/bin/openstack
R=$($O image show sandredu-ubuntu-node-rootfs-v2 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)

for engine in firecracker cloud-hypervisor; do
  T=t6-cold-$engine
  step cold creates on $engine: template $T
  $O sandbox template create "$T" --engine "$engine" --rootfs "$R" --kernel "$K" --warmup "node -v" --warm 0 \
    --public -f value -c id
  timeout 600 python3 measure_first_command.py --template "$T" --iterations 1 --out "$OUT/$engine-first.json" \
    | tail -2                                                    # builds the snapshot; left out
  START=$(date -u "+%Y-%m-%d %H:%M:%S")
  timeout 1800 python3 measure_first_command.py --template "$T" --iterations "$N" --out "$OUT/$engine-cold.json" \
    | tail -4
  rows_since "$START" "$OUT/$engine-rows.jsonl"
  python3 create_timings.py "$OUT/$engine-rows.jsonl" > "$OUT/$engine-create-timings.json"
  python3 - "$OUT/$engine-create-timings.json" <<'PY' | tee -a "$OUT/summary.txt"
import json, sys
d = json.load(open(sys.argv[1]))
c = d["cold_parts"]
m = lambda k: c.get(k, {}).get("median")
print(f"{sys.argv[1].rsplit('/', 1)[-1]}: cold {d['cold']}, shim start {d['cold_agent_shim_start_ms'].get('median')}, "
      f"restore {m('restore_ms')}, guest connect {m('guest_connect_ms')}, mtu {m('guest_mtu_ms')}, "
      f"own start {m('start_total_ms')}, own start left over "
      f"{d.get('cold_owner_own_start_unaccounted_ms', {}).get('median')}, plug {m('plug_ms')} (medians, ms)")
PY
  $O sandbox template delete "$T"
done

step churn $MIN minutes at concurrency 2, Neutron per cycle
START=$(date -u "+%Y-%m-%d %H:%M:%S")
n0=$(ticks neutron-server)
python3 soak.py --template ubuntu-node-v2 --hours "$(python3 -c "print($MIN / 60)")" --concurrency 2 \
  --report-every 250 --out "$OUT/churn.json" > "$OUT/churn.log" 2>&1
n1=$(ticks neutron-server)
HZ=$(getconf CLK_TCK)
sudo awk -v s="$START" 'substr($0, 1, 19) >= s' "$NL" > "$OUT/.neutron-window.log"
python3 - "$OUT/churn.json" "$HZ" "$n0" "$n1" "$OUT/.neutron-window.log" <<'PY' | tee -a "$OUT/summary.txt"
import json, re, sys
s = json.load(open(sys.argv[1]))["summary"]
hz, n0, n1 = int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
lines = open(sys.argv[5], errors="replace").read().splitlines()
count = lambda pat: sum(1 for x in lines if re.search(pat, x))
cpu = (n1 - n0) / hz
cycles = s.get("cycles") or 0
print(f"churn: cycles {cycles}, failed {s.get('failed')}, paths {s.get('paths')}; neutron-server CPU {cpu:.1f} s, "
      f"{cpu / cycles if cycles else float('nan'):.3f} s per cycle; log lines in the window {len(lines)}: "
      f"'OVN reports status down' {count('OVN reports status down')}, 'OVN reports status up' "
      f"{count('OVN reports status up')}, 'host information not updated' {count('host information not updated')}, "
      f"'No more DHCP agents' {count('No more DHCP agents')}, PUT ports {count('PUT /v2.0/ports')}, "
      f"POST ports {count('POST /v2.0/ports')}, DELETE ports {count('DELETE /v2.0/ports')}")
PY
rm -f "$OUT/.neutron-window.log"
step all done

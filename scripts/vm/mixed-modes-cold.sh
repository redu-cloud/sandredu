#!/usr/bin/env bash
# Runs INSIDE the VM (the login user, sudo for the second agent), with nothing else running: issue #21's remaining live
# check. With a second host in dedicated mode beside Kolla's shared one, cold creates (a size other than the template's,
# so no warm VM fits) make the conductor ask Placement once per mode with the other modes' traits forbidden, after it
# created the three mode traits (the partition one appears only through that path). Then the second host is drained,
# deleted and torn down as two-hosts-run.sh does.
# Usage: mixed-modes-cold.sh [venv] [output directory] [creates]
set -u
V="${1:-/opt/kolla-venv}"; OUT="${2:-/home/sandredu/m-mixed-modes}"; N="${3:-4}"; mkdir -p "$OUT"
step() { echo "== $* $(date -u +%T)"; }
S=~/sandredu-scripts/second-agent.sh
source "$V/bin/activate" && export OS_CLOUD=kolla-admin
O=/opt/sandredu/bin/openstack
P="$O --os-placement-api-version 1.39"
step traits before; $P trait list -f value | grep SANDREDU_MODE | tee "$OUT/traits-before.txt"
step setup, second host dedicated
sudo MODE2=dedicated bash $S setup > "$OUT/setup.log" 2>&1 || { tail -5 "$OUT/setup.log"; step FAILED setup; exit 1; }
sudo bash $S start 2>&1 | tail -2
for i in $(seq 60); do
  $O sandbox host list -f value -c name | grep -q '^sandredu-aio-2$' && break; sleep 5
done
sleep 20                                             # its first report and warm fills
$O sandbox host list -f value -c name | tee "$OUT/hosts.txt"
step $N cold creates with 2 vCPUs
: > "$OUT/creates.txt"
for i in $(seq "$N"); do
  out=$($O sandbox create --template ubuntu-node-v2 --vcpus 2 -f json 2>&1)
  python3 - "$out" <<'PY' | tee -a "$OUT/creates.txt"
import json, sys
try:
    d = json.loads(sys.argv[1])
    print(d.get("id"), d.get("host"), d.get("status"), "vcpus", d.get("vcpus"))
except ValueError:
    print("create failed:", " ".join(sys.argv[1].split())[:300])
PY
done
step traits after; $P trait list -f value | grep SANDREDU_MODE | tee "$OUT/traits-after.txt"
step delete the creates
for id in $(awk '{print $1}' "$OUT/creates.txt" | grep -v '^create'); do $O sandbox delete "$id" 2>&1 | tail -1; done
step drain, delete and tear down the second host
$O sandbox host set --disable sandredu-aio-2 -f value -c disabled
for i in $(seq 40); do
  w=$($O sandbox host list -f json | python3 -c "
import json, sys
h = [x for x in json.load(sys.stdin) if x['name'] == 'sandredu-aio-2']
w = h[0].get('warm') if h else None
w = json.loads(w) if isinstance(w, str) else (w or {})
print(sum(w.values()) if h else 0)")
  [ "$w" = 0 ] && break; sleep 5
done
sudo bash $S delete 2>&1 | tail -2
sudo bash $S teardown 2>&1 | tail -2
$O resource provider list -f value -c name | tee "$OUT/providers-after.txt"
step all done

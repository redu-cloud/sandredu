#!/usr/bin/env bash
# Runs INSIDE the VM (the login user, sudo for the second agent): issue #14's check with two sandbox hosts.
# scripts/vm/second-agent.sh setup and start (a second agent and vmm, host sandredu-aio-2, no network), then
# tools/check_two_hosts.py, then the second host deleted and torn down whatever the check did.
# Usage: [MODE2=dedicated] two-hosts-run.sh [venv] [output directory]
set -u
V="${1:-/opt/kolla-venv}"; OUT="${2:-/home/sandredu/m-two-hosts}"; mkdir -p "$OUT"
step() { echo "== $* $(date -u +%T)"; }
S=~/sandredu-scripts/second-agent.sh
for i in $(seq 60); do
  n=$(sudo podman ps --format "{{.Names}} {{.Status}}" | grep -c "sandredu_\(api\|conductor\|agent\) .*healthy")
  [ "$n" = 3 ] && break; sleep 5
done
# MODE2=dedicated: the second host in dedicated mode (issue #21); sudo does not pass the environment on
step setup, second host ${MODE2:-shared}
sudo MODE2="${MODE2:-shared}" bash $S setup > "$OUT/setup.log" 2>&1 || { tail -5 "$OUT/setup.log"; step FAILED setup; exit 1; }
tail -3 "$OUT/setup.log"
step start; sudo bash $S start 2>&1 | tail -3
sleep 20
sudo journalctl -u sandredu-agent2 --no-pager -n 15 2>&1 | cut -c1-200 | tee "$OUT/agent2-start.log"
step check
( cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin &&
  timeout 1800 /opt/sandredu/bin/python3 check_two_hosts.py --template ubuntu-node-v2 ) 2>&1 | tee "$OUT/check.log"
sudo journalctl -u sandredu-agent2 --no-pager --since "-40 min" 2>/dev/null | grep -E "WARNING|ERROR" | cut -c1-220 \
  | tail -40 > "$OUT/agent2-warnings.log"
echo "second agent warnings or errors: $(wc -l < "$OUT/agent2-warnings.log")"
# drained while its agent still runs, so its warm VMs and their allocations go; a delete before that was refused
# (`sandboxes still on`), and the teardown then left the host registered (RUNLOG 2026-11-08 00:05)
step drain the second host
( source "$V/bin/activate" && export OS_CLOUD=kolla-admin && O=/opt/sandredu/bin/openstack &&
  $O sandbox host set --disable sandredu-aio-2 -f value -c disabled &&
  for i in $(seq 40); do
    w=$($O sandbox host list -f json | python3 -c "
import json, sys
h = [x for x in json.load(sys.stdin) if x['name'] == 'sandredu-aio-2']
w = h[0].get('warm') if h else None
w = json.loads(w) if isinstance(w, str) else (w or {})
print(sum(w.values()) if h else 0)")
    [ "$w" = 0 ] && break; sleep 5
  done; echo "warm VMs left on sandredu-aio-2: $w" )
step delete; sudo bash $S delete 2>&1 | tail -3
step teardown; sudo bash $S teardown 2>&1 | tail -3
step all done

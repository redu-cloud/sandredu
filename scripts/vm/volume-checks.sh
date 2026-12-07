#!/usr/bin/env bash
# Runs INSIDE the VM on the deployed code, after scripts/vm/cinder-lvm-setup.sh: Cinder volumes on Firecracker
# sandboxes live (tools/check_volumes.py: a blank volume formatted and mounted, a file still there in the next
# sandbox, the volume available after each delete, create times), attach and detach on running sandboxes
# (tools/check_volumes_running.py), what is left after (volumes, records, iSCSI sessions), then the warm path with
# the volume slots every Firecracker snapshot now carries (measure_first_command.py, 20 on a quiet host), which must
# stay as before (60.8 ms median, RUNLOG 2026-11-12 D2).
# Usage: volume-checks.sh [output directory]
set -u
OUT="${1:-/home/sandredu/m-volumes}"; mkdir -p "$OUT"
KVENV=/opt/kolla-venv; PY=/opt/sandredu/bin/python3
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts && source "$KVENV/bin/activate" && export OS_CLOUD=kolla-admin
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
step 0. the agent: volume slots and the host check
sudo podman exec sandredu_agent grep '^volume_slots' /etc/sandredu/sandredu.conf | tee "$OUT/agent.txt"
sudo podman exec sandredu_agent ls -l /etc/iscsi/initiatorname.iscsi 2>&1 | tee -a "$OUT/agent.txt"
step 1. volumes on sandboxes
PYTHONPATH=~/sandredu-src timeout 900 $PY check_volumes.py --template ubuntu-node-v2 | tee "$OUT/volumes.json"
step 1b. volumes attached to and detached from running sandboxes
PYTHONPATH=~/sandredu-src timeout 900 $PY check_volumes_running.py --template ubuntu-node-v2 \
  | tee "$OUT/volumes_running.json"
step 1c. left after: volumes, the agent's records, the host's iSCSI sessions
{ echo "volumes: $(openstack volume list -f value -c ID | wc -l)"
  echo "records: $(sudo podman exec sandredu_agent sh -c 'ls /var/lib/sandredu/volumes 2>/dev/null | wc -l')"
  echo "sessions: $(sudo podman exec iscsid iscsiadm -m session 2>&1)"; } | tee "$OUT/left.txt"
step 2. the warm path with the volume slots, 20 on a quiet host
timeout 1200 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 20 --wait-settled \
  --out "$OUT/fc_20_settled_slots.json" | tail -3
step done

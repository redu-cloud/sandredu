#!/usr/bin/env bash
# Runs INSIDE the VM on the deployed code (scripts/vm-deploy.sh --restart): background commands (issue #13) live with
# tools/check_background_exec.py (streamed output, TERM and group kills, output past the 1 MiB kept, the idle-pause
# guard, the list and the event log), and the waiting exec's latency beside it (measure_exec.py, 100 runs), which
# must be as before (9.3 ms median on Firecracker, RUNLOG 2026-11-12 D2).
# Usage: background-exec-checks.sh [output directory]
set -u
OUT="${1:-/home/sandredu/m-bgexec}"; mkdir -p "$OUT"
KVENV=/opt/kolla-venv; PY=/opt/sandredu/bin/python3
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts && source "$KVENV/bin/activate" && export OS_CLOUD=kolla-admin
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)

step 1. background commands
# the client of the synced source (/opt/sandredu is the manual install test's virtualenv, at its own version)
PYTHONPATH=~/sandredu-src timeout 600 $PY check_background_exec.py --template ubuntu-node-v2 \
  | tee "$OUT/background-exec.json"

step 2. the waiting exec, 100 runs
timeout 600 python3 measure_exec.py --template ubuntu-node-v2 --iterations 100 --command true \
  --out "$OUT/exec_fc.json" | tail -2
step done

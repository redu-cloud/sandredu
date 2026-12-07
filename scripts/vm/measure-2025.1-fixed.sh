#!/usr/bin/env bash
# Runs INSIDE the VM on the 2025.1 deployment, after the fixes of 2026-11-07 11:00 to 11:10 UTC (data path and egress
# TCP_NODELAY, deadlock retries, RPC error mapping, planner kick): bare conductor RPC calls, the measurement set,
# idle resume on both engines, RPC calls again. Usage: measure-2025.1-fixed.sh [outdir]
set -u
cd ~/sandredu-scripts && source /opt/kolla-venv-2025.1/bin/activate && export OS_CLOUD=kolla-admin
OUT="${1:-/home/sandredu/m2025.1-fixed}"; mkdir -p "$OUT"
PY=/var/lib/kolla/venv/bin/python3
echo "== rpc $(date -u +%T)"; sudo podman exec -i --user sandredu sandredu_api $PY - --iterations 30 < measure_rpc.py | tee "$OUT/rpc.json"
bash measure-set.sh /opt/kolla-venv-2025.1 "$OUT"
echo "== idle resume $(date -u +%T)"
python3 measure_idle_resume.py --template ubuntu-node-v2 --iterations 10 --out "$OUT/idle_resume_fc.json" | tail -1
python3 measure_idle_resume.py --template ubuntu-node-ch --iterations 10 --out "$OUT/idle_resume_ch.json" | tail -1
echo "== rpc again $(date -u +%T)"; sudo podman exec -i --user sandredu sandredu_api $PY - --iterations 30 < measure_rpc.py | tee "$OUT/rpc_after.json"
echo "== all done $(date -u +%T)"

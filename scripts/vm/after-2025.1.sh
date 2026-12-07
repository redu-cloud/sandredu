#!/usr/bin/env bash
# Runs INSIDE the VM after the 2025.1 measurements: back to 2026.2, the measurement set again, idle resume, then the soak.
set -u
step() { echo "$(date -u +%T) $*"; }
step switch back; bash ~/sandredu-scripts/switch-back-2026.2.sh || { step FAILED switch; exit 1; }
step measure; bash ~/sandredu-scripts/measure-set.sh /opt/kolla-venv /home/sandredu/m2026.2b || { step FAILED measure; exit 1; }
step idle resume
cd ~/sandredu-scripts && source /opt/kolla-venv/bin/activate && export OS_CLOUD=kolla-admin
python3 measure_idle_resume.py --template ubuntu-node-v2 --iterations 10 --out /home/sandredu/m2026.2b/idle_resume_fc.json | tail -1
python3 measure_idle_resume.py --template ubuntu-node-ch --iterations 10 --out /home/sandredu/m2026.2b/idle_resume_ch.json | tail -1
step soak; bash ~/sandredu-scripts/soak-run.sh 8 /opt/kolla-venv 2
step all done

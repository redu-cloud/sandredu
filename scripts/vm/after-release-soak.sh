#!/usr/bin/env bash
# Runs INSIDE the VM after the release soak, on HEAD deployed by scripts/vm-deploy.sh (--restart is enough: no
# owner-process code changed since the soak's 306dece): issue #21's live check with a dedicated second host
# (MODE2=dedicated two-hosts-run.sh), the [agent] rename_pool_ports A-B-A with its conntrack zone checks
# (rename-ab.sh), warm sets sized from demand (warm-demand-run.sh, proposal P21), then the measurements for the
# release on the final code (release-measure.sh). Each step writes its
# log in the home directory and its files in its own directory.
# Usage: [RESUME=1] after-release-soak.sh [minutes per A-B-A arm]   (RESUME=1: from the A-B runs on, the schema and
# the two-host check done)
set -u
MIN="${1:-15}"
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)
if [ -z "${RESUME:-}" ]; then
# dev mode installs the synced source when a container starts, after systemctl has returned; the code then needs
# migration 0007 (an index; the services work without it, but sandredu-status would report the schema behind)
step wait for the new code in the conductor
for i in $(seq 60); do
  sudo podman exec sandredu_conductor sh -c 'ls /var/lib/kolla/venv/lib/python3*/site-packages/sandredu/db/migration/versions/' \
    2>/dev/null | grep -q '^0007_' && break
  sleep 5
done
step schema
V=""
for i in $(seq 30); do
  sudo podman exec sandredu_conductor /var/lib/kolla/venv/bin/sandredu-manage db sync 2>&1 | tail -2
  V=$(sudo podman exec sandredu_conductor /var/lib/kolla/venv/bin/sandredu-manage db version 2>&1 | tail -1)
  echo "$V" | grep -q '0007_sandbox_claimed_idx' && break
  sleep 10
done
echo "schema: $V"
echo "$V" | grep -q '0007_sandbox_claimed_idx' || { step FAILED: the schema is not 0007; exit 1; }
step two hosts, the second one dedicated
MODE2=dedicated bash two-hosts-run.sh /opt/kolla-venv /home/sandredu/m-two-hosts-dedicated \
  > /home/sandredu/two-hosts-dedicated.log 2>&1
tail -6 /home/sandredu/two-hosts-dedicated.log
fi
step rename_pool_ports A-B-A, $MIN minutes per arm
bash rename-ab.sh "$MIN" /opt/kolla-venv /home/sandredu/m-rename-ab > /home/sandredu/rename-ab.log 2>&1
grep -E '^== |^cycles|^creates|^ports whose|zone check exit|summary' /home/sandredu/rename-ab.log | cut -c1-240
step warm sets from demand, $MIN minutes per arm
bash warm-demand-run.sh "$MIN" /opt/kolla-venv /home/sandredu/m-warm-demand > /home/sandredu/warm-demand.log 2>&1
grep -E '^== |^cycles' /home/sandredu/warm-demand.log | cut -c1-240
step release measurements on the final code
bash release-measure.sh /opt/kolla-venv /home/sandredu/m2026.2-release2 > /home/sandredu/release-measure2.log 2>&1
tail -6 /home/sandredu/release-measure2.log
step all done

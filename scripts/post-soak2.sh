#!/usr/bin/env bash
# On the HOST, after the second 2025.1 soak (started 12:42:33 UTC on 2026-11-07, 8 h): copy its files into
# docs/measurements as vm_2025.1_soak2_*, summarise deletes, creates and warnings over its window in the VM, then
# deploy the working tree to the VM (Kolla dev mode: the vmm, API, conductor and agent restart; only warm VMs end)
# and start scripts/vm/after-soak2-2025.1.sh there in the background (log: ~/after-soak2.log in the VM).
# Usage: scripts/post-soak2.sh [--no-deploy]
set -euo pipefail
cd "$(dirname "$0")/.."
# the sync sends the working tree, not HEAD: only a tree whose deployed paths match a commit, so the RUNLOG can name
# what ran (deploy-risk review of 2026-11-07)
if [ "${1:-}" != "--no-deploy" ]; then
  P="sandredu kolla scripts tools setup.cfg requirements.txt"
  if ! git diff --quiet HEAD -- $P || [ -n "$(git ls-files --others --exclude-standard -- $P)" ]; then
    echo "uncommitted or untracked changes in $P: commit them first (or --no-deploy)" >&2; exit 1
  fi
  DEPLOYED=$(git rev-parse HEAD)
fi
D=/home/sandredu/soak-20261107T1242
SINCE="2026-11-07 12:42:33"
M=docs/measurements
P=vm_2025.1_soak2
L=/var/log/kolla/sandredu
scripts/vm-ssh.sh "test -s $D/consistency.txt" || { echo "the soak has not finished: no $D/consistency.txt" >&2; exit 1; }
for f in soak.log samples.jsonl consistency.txt soak.json; do
  scripts/vm-ssh.sh "cat $D/$f" > "$M/${P}_$f"
done
scripts/vm-scp.sh tools/delete_timings.py tools/create_timings.py tools/log_warnings.py sandredu-scripts/
scripts/vm-ssh.sh "sudo python3 ~/sandredu-scripts/delete_timings.py --conductor-log $L/sandredu-conductor.log \
  --agent-log $L/sandredu-agent.log --since '$SINCE'" > "$M/${P}_delete_timings.json"
scripts/vm-ssh.sh "PW=\$(sudo grep '^database_password:' /etc/kolla/passwords.yml | awk '{print \$2}'); \
  sudo podman exec mariadb mariadb -uroot -p\"\$PW\" sandredu -N --raw -e \"select timings from sandboxes where \
  created_at >= '$SINCE' and project_id is not null and timings is not null\" 2>/dev/null > /tmp/soak2-rows.jsonl; \
  python3 ~/sandredu-scripts/create_timings.py /tmp/soak2-rows.jsonl" > "$M/${P}_create_timings.json"
scripts/vm-ssh.sh "sudo python3 ~/sandredu-scripts/log_warnings.py --since '$SINCE' $L/sandredu-agent.log \
  $L/sandredu-conductor.log $L/sandredu-api.log" > "$M/${P}_log_warnings.json"
R=$(mktemp -d)
for f in soak.log samples.jsonl consistency.txt soak.json; do cp "$M/${P}_$f" "$R/$f"; done
python3 tools/soak_report.py "$R" > "$M/${P}_report.txt" || echo "soak_report failed; see $R" >&2
rm -rf "$R"
ls -l "$M/${P}"_*
if [ "${1:-}" != "--no-deploy" ]; then
  scripts/vm-sync-src.sh
  # the vmm too: owner-process code changed since 71fcffc (stevedore, memory reports), and after the soak only warm
  # VMs run there, which the planner refills
  scripts/vm-sync-devmode.sh --restart-all
  scripts/vm-ssh.sh "echo $DEPLOYED | sudo tee /opt/stack/sandredu/DEPLOYED_COMMIT > /dev/null"
  echo "deployed $DEPLOYED"
  scripts/vm-ssh.sh 'nohup bash ~/sandredu-scripts/after-soak2-2025.1.sh > ~/after-soak2.log 2>&1 < /dev/null & echo started'
fi

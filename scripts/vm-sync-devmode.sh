#!/usr/bin/env bash
# Kolla dev mode: copy the working tree to /opt/stack/sandredu in the VM and restart sandredu's containers, which
# pip-install it at start (kolla_install_projects). PKG-INFO gives pbr the version without a .git directory.
# Usage: vm-sync-devmode.sh [--restart | --restart-all]   (--restart: API, conductor, agent; --restart-all: the vmm too)
# With SANDREDU_REF set (vm-deploy.sh COMMIT), that commit's files instead of the working tree's.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -n "${SANDREDU_REF:-}" ]; then
  git archive --format=tar.gz -o .cache/sandredu-src.tar.gz "$SANDREDU_REF"
else
  git ls-files -z --cached --others --exclude-standard | tar --null -czf .cache/sandredu-src.tar.gz -T -
fi
scripts/vm-scp.sh .cache/sandredu-src.tar.gz sandredu-scripts/
scripts/vm-ssh.sh 'sudo rm -rf /opt/stack/sandredu && sudo mkdir -p /opt/stack/sandredu && sudo tar -xzf ~/sandredu-scripts/sandredu-src.tar.gz -C /opt/stack/sandredu && printf "Metadata-Version: 1.1\nName: sandredu\nVersion: 0.1.0\n" | sudo tee /opt/stack/sandredu/PKG-INFO >/dev/null'
if [ "${1:-}" = "--restart-all" ]; then
  # the vmm too, first, so owner processes run the new code: this ends every sandbox on the host (they are the vmm's
  # children), so only where none matters (the test VM after a soak); the agent's start then cleans up after them
  scripts/vm-ssh.sh 'sudo systemctl restart kolla-sandredu_vmm-container && echo vmm restarted'
fi
if [ "${1:-}" = "--restart" ] || [ "${1:-}" = "--restart-all" ]; then
  # Kolla runs podman containers under systemd units; a bare 'podman restart' makes systemd restart them again
  scripts/vm-ssh.sh 'sudo systemctl restart kolla-sandredu_api-container kolla-sandredu_conductor-container kolla-sandredu_agent-container && echo restarted'
fi

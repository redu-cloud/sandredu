#!/usr/bin/env bash
# Deploy HEAD to the test VM in Kolla dev mode: refuses a tree whose deployed paths differ from HEAD (the sync sends
# the working tree, not HEAD, and the RUNLOG names what ran), syncs the source and the VM scripts, restarts the
# services and records the commit in /opt/stack/sandredu/DEPLOYED_COMMIT in the VM. --restart (the default) restarts
# the API, conductor and agent; --restart-all the vmm first, which ends every sandbox on the host (they are its
# children): only where none matters, and only when owner-process code changed. --sync-only restarts nothing (before a
# switch of releases, which deploys anew). COMMIT deploys that commit's files (git archive) instead of the working
# tree, for a branch measured before it merges, without switching this checkout's branch; the VM scripts and
# ~/sandredu-src still come from the working tree.
# Usage: scripts/vm-deploy.sh [--restart | --restart-all | --sync-only] [COMMIT]
set -euo pipefail
cd "$(dirname "$0")/.."
MODE="${1:---restart}"; REF="${2:-}"
case "$MODE" in --restart|--restart-all|--sync-only) ;; *) echo "usage: $0 [--restart | --restart-all | --sync-only] [COMMIT]" >&2; exit 2 ;; esac
P="sandredu kolla scripts tools setup.cfg requirements.txt"
if [ -n "$REF" ]; then
  DEPLOYED=$(git rev-parse --verify "$REF^{commit}")
else
  if ! git diff --quiet HEAD -- $P || [ -n "$(git ls-files --others --exclude-standard -- $P)" ]; then
    echo "uncommitted or untracked changes in $P: commit them first" >&2; exit 1
  fi
  DEPLOYED=$(git rev-parse HEAD)
fi
scripts/vm-sync-src.sh
export SANDREDU_REF="${REF:+$DEPLOYED}"
if [ "$MODE" = --sync-only ]; then scripts/vm-sync-devmode.sh; else scripts/vm-sync-devmode.sh "$MODE"; fi
scripts/vm-ssh.sh "echo $DEPLOYED | sudo tee /opt/stack/sandredu/DEPLOYED_COMMIT > /dev/null"
echo "deployed $DEPLOYED ($MODE)"

#!/usr/bin/env bash
# On the HOST: waits for the release soak to end ('== all done' in ~/final-soak.log in the VM, after its summaries),
# then fetches its result files (scripts/post-release-soak.sh), deploys HEAD to the VM (scripts/vm-deploy.sh, which
# refuses a tree whose deployed paths differ from HEAD) and starts scripts/vm/after-release-soak.sh there in the
# background (log ~/after-release.log in the VM). Each step stops the script when it fails. Writes its own log to
# .vm/after-soak-auto.log.
# Usage: scripts/after-soak-auto.sh [minutes per A-B arm]
set -euo pipefail
cd "$(dirname "$0")/.."
MIN="${1:-15}"
LOG=.vm/after-soak-auto.log
mkdir -p .vm
say() { echo "== $(date -u +%T) $*" | tee -a "$LOG"; }
say "waiting for the release soak to end"
until scripts/vm-ssh.sh "grep -q '^== all done' ~/final-soak.log" 2>/dev/null; do sleep 60; done
say "the soak ended: fetching its files"
scripts/post-release-soak.sh >> "$LOG" 2>&1
say "deploying HEAD $(git rev-parse --short HEAD)"
scripts/vm-deploy.sh --restart >> "$LOG" 2>&1
say "starting the post-soak chain"
scripts/vm-ssh.sh "nohup bash ~/sandredu-scripts/after-release-soak.sh $MIN > ~/after-release.log 2>&1 < /dev/null & echo started" >> "$LOG" 2>&1
say "done; the chain runs in the VM (~/after-release.log)"

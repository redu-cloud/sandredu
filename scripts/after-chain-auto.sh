#!/usr/bin/env bash
# On the HOST: waits for scripts/vm/after-release-soak.sh to end (the last line of ~/after-release.log in the VM is
# '== all done'), fetches its results (scripts/post-after-release.sh), copies the VM scripts over (scripts/vm-sync-src.sh,
# no restart) and starts, in the VM in the background, scripts/vm/mixed-modes-cold.sh and then
# scripts/vm/soak-renames-off.sh HOURS (log ~/after-chain.log there). Each step stops the script when it fails. Its own
# log: .vm/after-chain-auto.log.
# Usage: scripts/after-chain-auto.sh [hours of the renames-off soak]
set -euo pipefail
cd "$(dirname "$0")/.."
H="${1:-4}"
LOG=.vm/after-chain-auto.log
mkdir -p .vm
say() { echo "== $(date -u +%T) $*" | tee -a "$LOG"; }
say "waiting for the post-soak chain to end"
until scripts/vm-ssh.sh "tail -1 ~/after-release.log | grep -q '^== all done'" 2>/dev/null; do sleep 60; done
say "the chain ended: fetching its files"
scripts/post-after-release.sh >> "$LOG" 2>&1
say "copying the VM scripts"
scripts/vm-sync-src.sh >> "$LOG" 2>&1
say "starting the mixed-mode check and the ${H}-hour soak without renames"
scripts/vm-ssh.sh "nohup bash -c 'bash ~/sandredu-scripts/mixed-modes-cold.sh; bash ~/sandredu-scripts/soak-renames-off.sh $H; echo \"== all done \$(date -u +%T)\"' > ~/after-chain.log 2>&1 < /dev/null & echo started" >> "$LOG" 2>&1
say "done; ~/after-chain.log in the VM"

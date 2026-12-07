#!/usr/bin/env bash
# On the HOST, after the release soak (scripts/vm/final-soak.sh 8, started 00:22:37 UTC on 2026-11-08 on 306dece):
# copy its result files, by name, into docs/measurements as vm_2026.2_release_soak_* and write the soak report. Only
# files the soak made from its own output; nothing from /etc or a configuration (lesson of 2026-11-07: a script that
# copied a whole directory reached a configuration backup). Deploys nothing.
# Usage: scripts/post-release-soak.sh [VM output directory] [file prefix] [VM log of the run]
#   (defaults: the release soak; the soak without renames: /home/sandredu/m2026.2-renames-off
#   vm_2026.2_renames_off_soak '~/after-chain.log', which also has zone checks, settings and the end state)
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${1:-/home/sandredu/m2026.2-final8h}"
M=docs/measurements
P="${2:-vm_2026.2_release_soak}"
RUN_LOG="${3:-~/final-soak.log}"
scripts/vm-ssh.sh "test -s $OUT/log_warnings.json" || { echo "the soak has not finished (no $OUT/log_warnings.json)" >&2; exit 1; }
scripts/vm-ssh.sh "ls $OUT"
for f in fanout.txt libvirt.txt soak-run.txt memory_reports.txt delete_timings.json create_timings.json \
         log_warnings.json soak_soak.log soak_samples.jsonl soak_consistency.txt soak_soak.json \
         settings.txt zone_flush_before.log zone_flush_after.log end_state.txt; do
  scripts/vm-ssh.sh "test -f $OUT/$f" || continue           # the last four only in the soak without renames
  scripts/vm-ssh.sh "cat $OUT/$f" > "$M/${P}_$f" || echo "missing: $f" >&2
done
scripts/vm-ssh.sh "cat $RUN_LOG" > "$M/${P}_run.log"
R=$(mktemp -d -p .cache)
for f in soak.log samples.jsonl consistency.txt soak.json; do cp "$M/${P}_soak_$f" "$R/$f"; done
python3 tools/soak_report.py "$R" > "$M/${P}_report.txt" || echo "soak_report failed; see $R" >&2
rm -rf "$R"
ls -l "$M/${P}"_*

#!/usr/bin/env bash
# On the HOST, after scripts/vm/after-release-soak.sh: copy its result files, by name, into docs/measurements
# (vm_2026.2_two_hosts_dedicated_*, vm_2026.2_rename_ab_*, vm_2026.2_warm_demand_*, vm_2026.2_release2_*) and print
# the A-B table (tools/ab_table.py). Only files the runs made from their own output: settings.txt holds the grep'ed
# option lines alone; no configuration, no rows of the database. Deploys nothing.
# Usage: scripts/post-after-release.sh
set -euo pipefail
cd "$(dirname "$0")/.."
M=docs/measurements
# the last line only: the chain prints the tail of the two-host check's log, which has an '== all done' of its own
scripts/vm-ssh.sh "tail -1 ~/after-release.log | grep -q '^== all done'" || { echo "the chain has not finished (its log's last line is not '== all done')" >&2; exit 1; }
get() {   # remote path, local name
  scripts/vm-ssh.sh "cat $1" > "$M/$2" 2>/dev/null || { echo "missing: $1" >&2; rm -f "$M/$2"; }
}
get "~/after-release.log" vm_2026.2_after_release.log
D=/home/sandredu/m-two-hosts-dedicated
for f in check.log agent2-start.log agent2-warnings.log; do get "$D/$f" "vm_2026.2_two_hosts_dedicated_$f"; done
get "~/two-hosts-dedicated.log" vm_2026.2_two_hosts_dedicated_run.log
for run in rename-ab warm-demand; do
  base=/home/sandredu/m-$run
  p=vm_2026.2_${run//-/_}
  for arm in $(scripts/vm-ssh.sh "ls $base" | grep '^arm'); do
    for f in settings.txt summary.txt soak.log soak.json create_timings.json log_warnings.json zone_flush.log warm.txt; do
      scripts/vm-ssh.sh "test -f $base/$arm/$f" && get "$base/$arm/$f" "${p}_${arm}_$f"
    done
  done
  get "~/$run.log" "${p}.log"
done
R=/home/sandredu/m2026.2-release2
for f in $(scripts/vm-ssh.sh "ls $R" | grep -E '\.(json|txt|tsv)$'); do get "$R/$f" "vm_2026.2_release2_$f"; done
get "~/release-measure2.log" vm_2026.2_release2_run.log
ls "$M" | grep -cE 'vm_2026.2_(two_hosts_dedicated|rename_ab|warm_demand|release2|after_release)' | sed 's/^/files: /'
python3 tools/ab_table.py "$M"

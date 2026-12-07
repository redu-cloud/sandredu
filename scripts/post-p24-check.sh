#!/usr/bin/env bash
# On the HOST, after scripts/vm/p24-default-check.sh: copy its result files, by name, into docs/measurements as
# vm_2026.2_p24_defaults_* (per arm: settings, OVS state, libvirtd samples, zone check, soak, summary, create timings,
# warnings; then the restored state, libvirtd around its restart, Nova's compute services, and the run's log). Only
# files the check made from its own output: settings.txt holds the grep'ed option lines alone; no configuration, no
# rows of the database. Deploys nothing.
# Usage: scripts/post-p24-check.sh
set -euo pipefail
cd "$(dirname "$0")/.."
M=docs/measurements
P=vm_2026.2_p24_defaults
D=/home/sandredu/m-p24-defaults
scripts/vm-ssh.sh "tail -1 ~/p24-check.log | grep -q '^== all done'" || { echo "the check has not finished (its log's last line is not '== all done')" >&2; exit 1; }
get() {   # remote path, local name
  scripts/vm-ssh.sh "cat $1" > "$M/$2" 2>/dev/null || { echo "missing: $1" >&2; rm -f "$M/$2"; }
}
for arm in arm-park-on arm-defaults; do
  for f in settings.txt ovs_before_restart.txt ovs_after_restart.txt libvirt.txt zone_flush.log soak.log soak.json \
           summary.txt create_timings.json log_warnings.json ovs_end.txt; do
    get "$D/$arm/$f" "${P}_${arm#arm-}_$f"
  done
done
for f in ovs_restored.txt libvirt_restart.txt compute_services.txt; do get "$D/$f" "${P}_$f"; done
get "~/p24-check.log" "${P}_run.log"
ls "$M" | grep -c "^$P" | sed 's/^/files: /'
for arm in park-on defaults; do echo "== $arm"; cat "$M/${P}_${arm}_summary.txt"; done

#!/usr/bin/env bash
# Copy every regular file of a directory in the VM into docs/measurements, each named <prefix>_<file name>, and list
# them. For result directories of the VM scripts (for example /home/sandredu/m2025.1-deletes); they hold timings,
# counts and logs of the measurement tools, no credentials.
# Usage: scripts/vm-fetch-measurements.sh <directory in the VM> <prefix>
set -euo pipefail
cd "$(dirname "$0")/.."
D="$1"; P="$2"
files=$(scripts/vm-ssh.sh "find '$D' -maxdepth 1 -type f -printf '%f\n'")
[ -n "$files" ] || { echo "no files in $D" >&2; exit 1; }
for f in $files; do
  scripts/vm-ssh.sh "cat '$D/$f'" > "docs/measurements/${P}_$f"
done
ls -l docs/measurements/"${P}"_*

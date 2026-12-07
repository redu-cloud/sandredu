#!/usr/bin/env bash
# Shallow-fetch upstream repos at the refs the build map pins, into bare repos under .cache/upstream/.
# Read code with: git -C .cache/upstream/<repo>.git show <ref>:<path>  or  git -C ... grep -n <pattern> <ref> -- <path>
# Writes .cache/upstream/refs.tsv: repo, ref, commit SHA, commit date. docs/upstream-refs.md is generated from it.
set -uo pipefail
cd "$(dirname "$0")/.."
U=.cache/upstream
mkdir -p "$U"
OUT="$U/refs.tsv"
: > "$OUT.new"

OS_REFS="master stable/2026.2 stable/2026.1 unmaintained/2025.1"
# repo|url|refs
REPOS=(
  "nova|https://opendev.org/openstack/nova|$OS_REFS"
  "placement|https://opendev.org/openstack/placement|$OS_REFS"
  "neutron|https://opendev.org/openstack/neutron|$OS_REFS"
  "neutron-lib|https://opendev.org/openstack/neutron-lib|master stable/2026.2 unmaintained/2025.1"
  "keystone|https://opendev.org/openstack/keystone|master stable/2026.2 unmaintained/2025.1"
  "glance|https://opendev.org/openstack/glance|master stable/2026.2 unmaintained/2025.1"
  "kolla|https://opendev.org/openstack/kolla|$OS_REFS"
  "kolla-ansible|https://opendev.org/openstack/kolla-ansible|$OS_REFS"
  "zun|https://opendev.org/openstack/zun|master stable/2026.2 unmaintained/2025.1"
  "cyborg|https://opendev.org/openstack/cyborg|master stable/2026.2 unmaintained/2025.1"
  "os-vif|https://opendev.org/openstack/os-vif|master stable/2026.2 unmaintained/2025.1"
  "ovsdbapp|https://opendev.org/openstack/ovsdbapp|master stable/2026.2"
  "oslo.limit|https://opendev.org/openstack/oslo.limit|master stable/2026.2 unmaintained/2025.1"
  "os-traits|https://opendev.org/openstack/os-traits|master stable/2026.2"
  "requirements|https://opendev.org/openstack/requirements|master stable/2026.2 unmaintained/2025.1"
  "service-types-authority|https://opendev.org/openstack/service-types-authority|master"
  "releases|https://opendev.org/openstack/releases|master"
  "firecracker|https://github.com/firecracker-microvm/firecracker|v1.17.0 main"
  "cloud-hypervisor|https://github.com/cloud-hypervisor/cloud-hypervisor|main"
  "hyperlight|https://github.com/hyperlight-dev/hyperlight|main"
)

for entry in "${REPOS[@]}"; do
  IFS='|' read -r name url refs <<< "$entry"
  repo="$U/$name.git"
  [ -d "$repo" ] || git init -q --bare "$repo"
  for ref in $refs; do
    if git -C "$repo" fetch -q --depth 1 "$url" "$ref" 2>/dev/null; then
      sha=$(git -C "$repo" rev-parse FETCH_HEAD)
      # keep a local name for the ref: branches as refs/heads/<ref>, tags as refs/tags/<ref>
      if [[ "$ref" == v[0-9]* ]]; then
        git -C "$repo" update-ref "refs/tags/$ref" "$sha"
      else
        git -C "$repo" update-ref "refs/heads/$ref" "$sha"
      fi
      date=$(git -C "$repo" log -1 --format=%cI "$sha")
      printf '%s\t%s\t%s\t%s\n' "$name" "$ref" "$sha" "$date" | tee -a "$OUT.new"
    else
      printf '%s\t%s\tMISSING\t-\n' "$name" "$ref" | tee -a "$OUT.new"
    fi
  done
done
mv -f "$OUT.new" "$OUT"
echo "done $(date -u +%Y-%m-%dT%H:%M:%SZ)"

#!/usr/bin/env bash
# Print citations `repo@ref:path:line: text` for a regex in an upstream repo at the pinned refs.
# Usage: scripts/cite.sh <repo> <regex> [path] [refs...]
# Default refs: stable/2026.2 master unmaintained/2025.1 (those present in the bare repo).
set -uo pipefail
cd "$(dirname "$0")/.."
repo="$1"; pattern="$2"; path="${3:-.}"; shift 3 2>/dev/null || shift $#
refs=("$@")
[ ${#refs[@]} -gt 0 ] || refs=(stable/2026.2 master unmaintained/2025.1)
g=".cache/upstream/$repo.git"
for ref in "${refs[@]}"; do
  git -C "$g" rev-parse -q --verify "$ref" >/dev/null || { echo "$repo@$ref: (ref not fetched)"; continue; }
  git -C "$g" grep -n -E "$pattern" "$ref" -- "$path" | sed "s|^$ref:|$repo@$ref:|" | cut -c1-220
done

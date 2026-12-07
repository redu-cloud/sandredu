#!/usr/bin/env bash
# Record the sha256 of every PyPI file a venv was installed from (rule 7: the sha256 of every download).
# pip does not keep the hashes of index installs, so this fetches the same pinned versions again (pip's HTTP cache
# serves most of them) into .cache/downloads/pypi-<name>/ and writes "<sha256>  <file>" lines to
# docs/downloads/<name>.sha256. Usage: scripts/record-pypi-hashes.sh <venv dir> <name>
set -euo pipefail
cd "$(dirname "$0")/.."
VENV="$1"; NAME="$2"
OUT_DIR=".cache/downloads/pypi-$NAME"
mkdir -p "$OUT_DIR" docs/downloads
"$VENV/bin/pip" freeze --exclude-editable | grep -v '^-e ' | grep '==' > "$OUT_DIR/freeze.txt"
"$VENV/bin/pip" download -q --no-deps -r "$OUT_DIR/freeze.txt" -d "$OUT_DIR" > "$OUT_DIR/download.log" 2>&1 || {
  echo "pip download failed for some packages, see $OUT_DIR/download.log" >&2; }
( cd "$OUT_DIR" && shopt -s nullglob && sha256sum -- *.whl *.tar.gz *.zip | sort -k2 ) > "docs/downloads/$NAME.sha256"
echo "$NAME: $(wc -l < "$OUT_DIR/freeze.txt") pinned packages, $(wc -l < "docs/downloads/$NAME.sha256") files hashed"

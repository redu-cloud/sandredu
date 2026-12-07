#!/usr/bin/env bash
# The repository's checks, run on this machine before each push (there is no GitHub CI since 2026-11-19,
# docs/questions.md Q16): ruff, the configuration and policy samples against their generators, no em or en dashes, links between the
# Markdown files, the configuration and CLI references, YAML, the wheel's contents, and the test suite on this .venv's Python (unit and, with /dev/kvm,
# functional). Not covered: other Python versions and constraint sets, and the Rust guest build
# (cd guest && cargo build --release -j 4 --target x86_64-unknown-linux-musl).
# Usage: scripts/ci-local.sh [--no-tests]
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
T=$(mktemp -d -p "${TMPDIR:-/tmp}" sandredu-ci.XXXXXX)
trap 'rm -rf "$T"' EXIT
step() { echo "== $*"; }

step ruff
.venv/bin/ruff check --select E9,F63,F7,F82,F401 --exclude .cache sandredu tests tools

step samples
sed "s|output_file *=.*|output_file = $T/sandredu.conf.sample|" etc/sandredu/sandredu-config-generator.conf > "$T/c.conf"
.venv/bin/oslo-config-generator --config-file "$T/c.conf" 2>/dev/null
# the "[503]" lines differ with this machine's oslo.middleware from the version CI pins
if diff etc/sandredu/sandredu.conf.sample "$T/sandredu.conf.sample" | grep '^[<>]' | grep -v '\[503\]' >/dev/null; then
  echo "the configuration sample is out of date: regenerate it" >&2; exit 1
fi
sed "s|output_file *=.*|output_file = $T/policy.yaml.sample|" etc/sandredu/sandredu-policy-generator.conf > "$T/p.conf"
.venv/bin/oslopolicy-sample-generator --config-file "$T/p.conf" 2>/dev/null
diff -q etc/sandredu/policy.yaml.sample "$T/policy.yaml.sample"

step no em or en dashes
if git grep -nP '\x{2014}|\x{2013}' -- . ':!*.json'; then
  echo "house style: use a colon, a comma, parentheses or a new sentence instead" >&2; exit 1
fi

step docs links
$PY tools/check_docs.py .

step configuration and CLI references
$PY tools/gen_config_ref.py --check
$PY tools/gen_cli_ref.py --check

step yaml
$PY - <<'PYEOF'
import pathlib, sys, yaml
bad = []
for p in pathlib.Path(".").rglob("*.yml"):
    if {".cache", ".venv", ".vm"} & set(p.parts):
        continue
    try:
        list(yaml.safe_load_all(p.read_text()))
    except Exception as e:  # noqa: BLE001
        bad.append(f"{p}: {e}")
print("\n".join(bad) or "all parse")
sys.exit(1 if bad else 0)
PYEOF

step wheel
.venv/bin/pip wheel -q --no-deps -w "$T/dist" . > /dev/null 2>&1
$PY - "$T/dist" <<'PYEOF'
import glob, sys, zipfile
w = glob.glob(sys.argv[1] + "/sandredu-*.whl")[0]
names = zipfile.ZipFile(w).namelist()
need = ["sandredu/db/migration/env.py", "sandredu/db/migration/versions/0001_initial.py",
        "etc/sandredu/sandredu.conf.sample", "share/sandredu/systemd/sandredu-vmm.service"]
missing = [n for n in need if not any(x.endswith(n) for x in names)]
ep = next(x for x in names if x.endswith("entry_points.txt"))
scripts = zipfile.ZipFile(w).read(ep).decode()
missing += [s for s in ("sandredu-api", "sandredu-manage", "sandredu-status", "sandredu-vmm") if s not in scripts]
print(len(names), "files; missing:", missing or "none")
sys.exit(1 if missing else 0)
PYEOF

if [ "${1:-}" != "--no-tests" ]; then
  step tests
  $PY -m pytest -q -p no:cacheprovider tests
fi
step all passed

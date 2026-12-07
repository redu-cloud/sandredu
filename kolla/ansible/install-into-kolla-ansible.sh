#!/usr/bin/env bash
# Drop sandredu's role and playbook into an installed Kolla-Ansible, add inventory groups and password keys.
# Usage: install-into-kolla-ansible.sh <kolla-ansible share dir> <inventory file> [passwords.yml]
#   share dir example: /opt/kolla-venv/share/kolla-ansible
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SHARE="$1"; INV="$2"; PW="${3:-/etc/kolla/passwords.yml}"
A="$SHARE/ansible"
[ -f "$A/site.yml" ] || { echo "no site.yml under $A"; exit 1; }
rm -rf "$A/roles/sandredu"
cp -r "$HERE/roles/sandredu" "$A/roles/sandredu"
cp "$HERE/sandredu.yml" "$A/sandredu.yml"
if [ -d "$A/group_vars/all" ]; then
  cp "$HERE/group_vars/sandredu.yml" "$A/group_vars/all/sandredu.yml"   # 2026.1+
else
  echo "group_vars/all is a single file here (2025.1 layout); relying on role defaults"
  # the defaults the 2026.x group_vars file provides, added to the role so 2025.1 resolves them too
  grep -q '^sandredu_api_port' "$A/roles/sandredu/defaults/main.yml" || \
    sed -n '/^sandredu_internal_fqdn/,$p' "$HERE/group_vars/sandredu.yml" >> "$A/roles/sandredu/defaults/main.yml"
fi
grep -q '^\[sandredu-agent' "$INV" || cat "$HERE/inventory-snippet.ini" >> "$INV"
if [ -f "$PW" ]; then
  while IFS= read -r line; do
    key="${line%%:*}"
    grep -q "^$key:" "$PW" || echo "$line" >> "$PW"
  done < "$HERE/passwords-snippet.yml"
fi
echo "installed sandredu role into $A; run kolla-genpwd to fill new passwords, then:"
echo "  kolla-ansible deploy -i $INV --playbook $A/sandredu.yml"

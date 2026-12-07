#!/usr/bin/env bash
# Runs on node 1 of the three-PC test: writes the three-PC inventory to stdout. It takes the installed
# Kolla-Ansible's own multinode inventory, so the service groups match that release, replaces its host groups (the
# lines before [baremetal:children]) with hosts.ini, and runs Glance on node 1 only: without Ceph its file backend
# keeps images on that node's disk, and Glance API processes on the other nodes would not find them.
# Usage: make-inventory.sh <kolla-ansible share dir> <hosts.ini> <node 1's name> > multinode
set -euo pipefail
SHARE="${1:?kolla-ansible share dir, for example ~/kolla-venv/share/kolla-ansible}"
HOSTS="${2:?the filled-in hosts.ini}"
N1="${3:?the name of node 1, as in hosts.ini}"
UP="$SHARE/ansible/inventory/multinode"
[ -f "$UP" ] || { echo "no $UP" >&2; exit 2; }
[ -f "$HOSTS" ] || { echo "no $HOSTS" >&2; exit 2; }
grep -q "^$N1 " "$HOSTS" || { echo "$N1 is not a host line in $HOSTS" >&2; exit 2; }
grep -q '^NODE[123]\b' "$HOSTS" && { echo "$HOSTS still has NODE1..3 placeholders" >&2; exit 2; }
grep -qx '\[baremetal:children\]' "$UP" || { echo "no [baremetal:children] in $UP: another layout, look at it" >&2; exit 1; }
grep -qx '\[glance:children\]' "$UP" || { echo "no [glance:children] in $UP: another layout, look at it" >&2; exit 1; }
cat "$HOSTS"
echo
sed -n '/^\[baremetal:children\]$/,$p' "$UP" | awk -v n1="$N1" '
  /^\[glance:children\]$/ {
    print "[glance]"
    if ((getline line) <= 0 || line != "control") { print "after [glance:children] expected control, got: " line > "/dev/stderr"; exit 1 }
    print n1
    next
  }
  { print }'

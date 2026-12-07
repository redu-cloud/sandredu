#!/usr/bin/env bash
# For the three-PC test (issue #19), on node 1: every INTERVAL seconds, for each node, Nova's libvirtd
# threads, the mdevctl threads among them, the nova_libvirt container's process count, and nova-compute's errors
# in its log so far; one line per node and sample, until COUNT samples. Reads only (over SSH as the test user, sudo
# to read /proc and the logs).
# Usage: libvirt-sample.sh INTERVAL COUNT NODE...    (for example: libvirt-sample.sh 30 40 pc1 pc2 pc3)
set -u
INT="${1:?interval s}"; N="${2:?count}"; shift 2
[ $# -gt 0 ] || { echo "nodes?" >&2; exit 2; }
probe='p=$(pgrep -f "^/usr/sbin/libvirtd" | head -1); if [ -z "$p" ]; then echo "no libvirtd"; exit 0; fi
t=$(ls /proc/$p/task | wc -l)
m=$(cat /proc/$p/task/*/comm 2>/dev/null | grep -c "^mdevctl-thread$")
c=$(cat /sys/fs/cgroup$(cut -d: -f3 /proc/$p/cgroup | head -1)/pids.current 2>/dev/null || echo "?")
e=$(grep -c " ERROR " /var/log/kolla/nova/nova-compute.log 2>/dev/null || echo "?")
echo "threads $t mdevctl-threads $m pids.current $c nova-compute-errors $e"'
for i in $(seq "$N"); do
  for n in "$@"; do
    echo "$(date -u +%T) $n $(ssh -o BatchMode=yes -o ConnectTimeout=5 "$n" "sudo bash -c '$probe'" 2>&1 | tail -1)"
  done
  [ "$i" -lt "$N" ] && sleep "$INT"
done

#!/usr/bin/env bash
# Runs INSIDE the VM. Nova's libvirtd (Kolla's nova_libvirt, libvirt 10.0.0 on Ubuntu Noble) starts an
# `mdevctl-thread` for each network device that leaves the root namespace, as each sandbox's OVS port does; the
# threads piled up to the container's 2048-process limit during the soaks (RUNLOG 2026-11-07 21:29). This checks:
#   1. with no sandbox churn, whether the threads and the failed thread starts go on (leaked timers) or stop;
#   2. after a restart of nova_libvirt, the thread count, libvirtd's CPU and the failed starts during a short soak;
#   3. the same with mdevctl taken out of the container (renamed), which makes each update return at once
#      (libvirt@v10.0.0 src/node_device/node_device_driver.c:1727-1730); mdevctl is put back at the end.
# Writes one line per sample to $OUT/libvirt.txt and the soaks' files beside it.
# Usage: libvirt-mdevctl-check.sh [venv] [minutes per soak] [output directory]
set -u
V="${1:-/opt/kolla-venv-2025.1}"; MIN="${2:-5}"; OUT="${3:-/home/sandredu/m-libvirt}"; mkdir -p "$OUT"
LOG=/var/log/kolla/libvirt/libvirtd.log
step() { echo "== $* $(date -u +%T)" | tee -a "$OUT/libvirt.txt"; }
lpid() { sudo podman inspect nova_libvirt --format '{{.State.Pid}}' 2>/dev/null; }
libvirtd_pid() { pgrep -f '^/usr/sbin/libvirtd' | head -1; }
sample() {
  # threads of libvirtd, mdevctl threads among them, the container's pids.current, libvirtd's CPU (own and waited
  # children, ticks), failed mdevctl thread starts in its log so far
  local p; p=$(libvirtd_pid)
  [ -n "$p" ] || { echo "$(date -u +%T) no libvirtd" | tee -a "$OUT/libvirt.txt"; return; }
  local threads mdev cg cur cpu fails
  threads=$(ls /proc/$p/task 2>/dev/null | wc -l)
  mdev=$(sudo sh -c "cat /proc/$p/task/*/comm 2>/dev/null" | grep -c '^mdevctl-thread$')
  cg=$(sudo cat /proc/"$(lpid)"/cgroup 2>/dev/null | head -1 | cut -d: -f3)
  cur=$(sudo cat "/sys/fs/cgroup$cg/pids.current" 2>/dev/null)
  cpu=$(awk '{print $14+$15, $16+$17}' /proc/$p/stat 2>/dev/null)
  fails=$(sudo grep -c 'failed to create mdevctl thread' $LOG 2>/dev/null)
  echo "$(date -u +%T) libvirtd $p threads $threads mdevctl-threads $mdev pids.current $cur cpu_ticks(own,children) $cpu failed_starts_total $fails" \
    | tee -a "$OUT/libvirt.txt"
}
restart_libvirt() {
  sudo systemctl restart kolla-nova_libvirt-container
  for i in $(seq 60); do sudo podman ps --format '{{.Names}} {{.Status}}' | grep -q '^nova_libvirt .*healthy' && break; sleep 5; done
  sudo podman ps --format '{{.Names}} {{.Status}}' | grep '^nova_libvirt'
}
soak() {   # $1: label; samples every 30 s beside a short soak
  local d="$OUT/soak-$1"; mkdir -p "$d"
  ( cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin &&
    python3 soak.py --template ubuntu-node-v2 --hours "$(python3 -c "print($MIN / 60)")" --concurrency 2 \
      --report-every 250 --out "$d/soak.json" > "$d/soak.log" 2>&1 ) &
  local s=$!
  while kill -0 $s 2>/dev/null; do sample; sleep 30; done
  sample
  tail -n 1 "$d/soak.log" | cut -c1-200 | tee -a "$OUT/libvirt.txt"
}

step 1. no sandbox churn: two minutes
sample; sleep 60; sample; sleep 60; sample
step 2. nova_libvirt restarted, then a $MIN-minute soak
restart_libvirt; sample
soak with-mdevctl
step 3. mdevctl renamed in the container, nova_libvirt restarted, the same soak
# through the container's root as the VM sees it: `podman exec` cannot fork in a container at its process limit
R="/proc/$(lpid)/root/usr/bin"; sudo mv "$R/mdevctl" "$R/mdevctl.off" && echo "mdevctl renamed" | tee -a "$OUT/libvirt.txt"
restart_libvirt; sample
soak without-mdevctl
step put mdevctl back and restart nova_libvirt
R="/proc/$(lpid)/root/usr/bin"; sudo mv "$R/mdevctl.off" "$R/mdevctl" && echo "mdevctl back" | tee -a "$OUT/libvirt.txt"
restart_libvirt; sample
step nova-compute errors in the last $((2 * MIN + 10)) minutes
sudo awk -v s="$(date -u -d "-$((2 * MIN + 10)) min" '+%Y-%m-%d %H:%M:%S')" 'substr($0, 1, 19) >= s' \
  /var/log/kolla/nova/nova-compute.log | grep -c ' ERROR ' | sed 's/^/nova-compute ERROR lines: /' | tee -a "$OUT/libvirt.txt"
step all done

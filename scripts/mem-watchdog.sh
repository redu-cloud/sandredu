#!/usr/bin/env bash
# Host memory watchdog for the local run. This PC froze 4 times from memory exhaustion, so the VM must give way first.
# - Every 5 s: read MemAvailable. Under 3 GiB while the VM runs: `virsh shutdown` (graceful).
# - If, after a shutdown request, MemAvailable stays under 1.5 GiB for 30 s: `virsh destroy` (hard power off), the
#   last resort that protects the host.
# - Every 60 s: free disk on the filesystems of the repo and of the VM image. Under 30 GiB (the run's floor) while the
#   VM runs: `virsh shutdown`, so the thin VM disk stops growing.
# - Every 5 minutes: one log line with MemAvailable, free disk and the VM state, for the run log.
# Run: nohup scripts/mem-watchdog.sh >> .vm/watchdog.log 2>&1 &
set -u
VM="${VM:-sandredu-aio}"
LIMIT_KB=$((3 * 1024 * 1024))
HARD_KB=$((1536 * 1024))
DISK_FLOOR_KB=$((30 * 1024 * 1024))
DISK_PATHS="${DISK_PATHS:-/home /var/lib/libvirt/images}"
CONN="qemu:///system"
low_since=""
last_report=0
last_disk=0
disk_kb=0
disk_free_kb() {   # smallest free space among the paths that exist (readable or not, df reports the filesystem)
  local min="" a p
  for p in $DISK_PATHS; do
    a=$(df --output=avail -k "$p" 2>/dev/null | tail -1 | tr -d ' ')
    [ -n "$a" ] || continue
    if [ -z "$min" ] || [ "$a" -lt "$min" ]; then min=$a; fi
  done
  echo "${min:-0}"
}
ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
echo "$(ts) watchdog start pid $$ vm $VM limit ${LIMIT_KB}kB hard ${HARD_KB}kB disk floor ${DISK_FLOOR_KB}kB"
while true; do
  avail=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  state=$(virsh -c "$CONN" domstate "$VM" 2>/dev/null | head -1)
  now=$(date +%s)
  if [ $((now - last_disk)) -ge 60 ]; then
    disk_kb=$(disk_free_kb)
    last_disk=$now
    if [ "$state" = "running" ] && [ "$disk_kb" -gt 0 ] && [ "$disk_kb" -lt "$DISK_FLOOR_KB" ]; then
      echo "$(ts) LOW DISK free_kB=$disk_kb: virsh shutdown $VM"
      virsh -c "$CONN" shutdown "$VM" || true
    fi
  fi
  if [ $((now - last_report)) -ge 300 ]; then
    echo "$(ts) avail_kB=$avail disk_free_kB=$disk_kb vm_state=${state:-absent}"
    last_report=$now
  fi
  if [ "$state" = "running" ] && [ "$avail" -lt "$LIMIT_KB" ]; then
    echo "$(ts) LOW MEMORY avail_kB=$avail: virsh shutdown $VM"
    virsh -c "$CONN" shutdown "$VM" || true
    if [ "$avail" -lt "$HARD_KB" ]; then
      [ -z "$low_since" ] && low_since=$now
      if [ $((now - low_since)) -ge 30 ]; then
        echo "$(ts) CRITICAL avail_kB=$avail for 30 s: virsh destroy $VM"
        virsh -c "$CONN" destroy "$VM" || true
        low_since=""
      fi
    else
      low_since=""
    fi
  else
    low_since=""
  fi
  sleep 5
done

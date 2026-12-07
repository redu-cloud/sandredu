#!/usr/bin/env bash
# Remove the local test cloud when it is no longer needed: the libvirt VM `sandredu-aio`, its volumes in the pool
# `sandredu-images` (VM disk, seed ISO, base image) and the pool itself. Touches only libvirt objects named
# sandredu-*. Nothing in the repo is deleted (keys, logs and caches under .vm/ and .cache/ stay).
# The VM disk is thin but grows with use (44.7 GiB at 2026-11-07 04:20 UTC); this gives that space back to the host.
# Usage: scripts/vm-destroy.sh --yes
set -euo pipefail
CONN="qemu:///system"
VM="sandredu-aio"
POOL="sandredu-images"
if [ "${1:-}" != "--yes" ]; then
  echo "This deletes the VM $VM and every volume in the libvirt pool $POOL:" >&2
  virsh -c "$CONN" vol-list --pool "$POOL" >&2 || true
  echo "Run again with --yes to do it." >&2
  exit 1
fi
if virsh -c "$CONN" dominfo "$VM" >/dev/null 2>&1; then
  if [ "$(virsh -c "$CONN" domstate "$VM")" = "running" ]; then
    virsh -c "$CONN" shutdown "$VM" || true
    for _ in $(seq 1 60); do
      [ "$(virsh -c "$CONN" domstate "$VM")" = "shut off" ] && break
      sleep 2
    done
    [ "$(virsh -c "$CONN" domstate "$VM")" = "shut off" ] || virsh -c "$CONN" destroy "$VM"
  fi
  virsh -c "$CONN" undefine "$VM"
fi
if virsh -c "$CONN" pool-info "$POOL" >/dev/null 2>&1; then
  for vol in $(virsh -c "$CONN" vol-list --pool "$POOL" | awk 'NR > 2 && $1 ~ /^sandredu-/ {print $1}'); do
    virsh -c "$CONN" vol-delete --pool "$POOL" "$vol"
  done
  virsh -c "$CONN" pool-destroy "$POOL" || true
  virsh -c "$CONN" pool-undefine "$POOL"
fi
echo "removed $VM and the pool $POOL"

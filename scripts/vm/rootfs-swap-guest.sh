#!/usr/bin/env bash
# Runs INSIDE the VM: a new rootfs version from an existing one with a new guest agent swapped in over a loop mount
# (how rootfs v3 was made, RUNLOG 2026-11-07 08:07), then uploaded to Glance as sandredu-ubuntu-node-rootfs-<version>.
# Usage: rootfs-swap-guest.sh <source rootfs.ext4> <version> <guest binary> <glance venv>
set -euo pipefail
SRC="$1"; VER="$2"; BIN="$3"; VENV="$4"
T=/home/sandredu/template
DST="$T/rootfs-$VER.ext4"
MNT=$(mktemp -d /tmp/sandredu-rootfs-XXXX)
[ -f "$SRC" ] && [ -x "$BIN" ] || { echo "need $SRC and an executable $BIN" >&2; exit 2; }
cp --sparse=always "$SRC" "$DST"
sudo mount -o loop "$DST" "$MNT"
trap 'sudo umount "$MNT" 2>/dev/null; rmdir "$MNT"' EXIT
echo "old guest $(sudo sha256sum "$MNT/sbin/sandredu-guest" | cut -c1-16)"
sudo install -m 0755 -o root -g root "$BIN" "$MNT/sbin/sandredu-guest"
echo "new guest $(sudo sha256sum "$MNT/sbin/sandredu-guest" | cut -c1-16)"
sudo umount "$MNT"; trap - EXIT; rmdir "$MNT"
sha256sum "$DST"
source "$VENV/bin/activate"; export OS_CLOUD=kolla-admin
openstack image show "sandredu-ubuntu-node-rootfs-$VER" >/dev/null 2>&1 || openstack image create \
  --disk-format raw --container-format bare --file "$DST" --public \
  --property sandredu_role=rootfs "sandredu-ubuntu-node-rootfs-$VER" -f value -c id

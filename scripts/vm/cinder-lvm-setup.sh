#!/usr/bin/env bash
# Runs INSIDE the VM: Cinder with its LVM driver over iSCSI for the test cloud (docs/volumes.md), as Kolla's
# all-in-one sets it up: a sparse file on a loop device as the volume group cinder-volumes (a systemd unit attaches it
# again at boot, before Kolla's containers), the host's own iscsid stopped (Kolla runs iscsid in a container), the
# Kolla variables, Kolla's iscsi and cinder roles, then sandredu's role again ([cinder] and the volume slots).
# Logs in /var/log/sandredu-kolla/cinder-*.log.
# Usage: cinder-lvm-setup.sh [size of the volume group in GB, default 8]
set -euo pipefail
SIZE="${1:-8}"
IMG=/var/lib/sandredu-cinder-volumes.img
KVENV=/opt/kolla-venv; INV=/etc/kolla/all-in-one; LOG=/var/log/sandredu-kolla
export PATH="$KVENV/bin:$PATH"          # kolla-ansible runs ansible-playbook from its venv (first run: not found)
step() { echo "== $* $(date -u +%T)"; }

step the volume group cinder-volumes on a loop device
if ! sudo vgs cinder-volumes >/dev/null 2>&1; then
  [ -f "$IMG" ] || sudo truncate -s "${SIZE}G" "$IMG"
  LOOP=$(sudo losetup -j "$IMG" | cut -d: -f1)
  [ -n "$LOOP" ] || LOOP=$(sudo losetup --find --show "$IMG")
  sudo pvcreate -q "$LOOP"
  sudo vgcreate -q cinder-volumes "$LOOP"
fi
sudo tee /etc/systemd/system/sandredu-cinder-loop.service > /dev/null <<UNIT_END
[Unit]
Description=sandredu test cloud: the loop device under the volume group cinder-volumes (scripts/vm/cinder-lvm-setup.sh)
DefaultDependencies=no
After=local-fs.target
Before=multi-user.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'losetup -j $IMG | grep -q . || losetup --find $IMG; vgchange -ay cinder-volumes'

[Install]
WantedBy=multi-user.target
UNIT_END
sudo systemctl daemon-reload
sudo systemctl enable -q sandredu-cinder-loop.service
sudo vgs cinder-volumes

step the host\'s own iscsid off: Kolla runs it in a container
sudo systemctl disable --now -q iscsid.socket iscsid.service 2>/dev/null || true

step Kolla variables
cat > /etc/kolla/globals.d/cinder.yml <<'VARS_END'
---
# Cinder with LVM over iSCSI for sandbox volumes (scripts/vm/cinder-lvm-setup.sh, docs/volumes.md)
enable_cinder: "yes"
enable_cinder_backend_lvm: "yes"
cinder_volume_group: "cinder-volumes"
enable_cinder_backup: "no"
VARS_END
cat /etc/kolla/globals.d/cinder.yml

step Kolla: iscsi and cinder
"$KVENV/bin/kolla-ansible" deploy -i "$INV" --tags iscsi,cinder > "$LOG/cinder-deploy.log" 2>&1
tail -3 "$LOG/cinder-deploy.log"
sudo podman ps --format '{{.Names}} {{.Status}}' | grep -E 'cinder|iscsid|tgtd'

step sandredu again: its [cinder] section and the volume slots
cd ~/sandredu-scripts && bash sandredu-deploy.sh role deploy
sudo podman exec sandredu_agent grep -A3 '^\[cinder\]' /etc/sandredu/sandredu.conf | grep -v password
sudo podman exec sandredu_agent grep '^volume_slots' /etc/sandredu/sandredu.conf
step done

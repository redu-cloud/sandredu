#!/usr/bin/env bash
# Create and start the single-node VM `sandredu-aio` on qemu:///system (no host sudo needed: the user is in `libvirt`).
# Limits from the run rules: start only if host MemAvailable >= 12 GiB; at most 8 GiB RAM and 4 vCPUs; thin qcow2 of
# at most 60 GB; keep >= 30 GB free on the host. All libvirt objects are named sandredu-*.
set -euo pipefail
cd "$(dirname "$0")/.."
CONN="qemu:///system"
VM="sandredu-aio"
POOL="sandredu-images"
POOL_DIR="/var/lib/libvirt/images/sandredu"
BASE_IMG=".cache/downloads/ubuntu-noble/ubuntu-24.04-server-cloudimg-amd64.img"
BASE_VOL="sandredu-noble-base.qcow2"
DISK_VOL="sandredu-aio.qcow2"
SEED_VOL="sandredu-aio-seed.iso"
RAM_MB="${RAM_MB:-8192}"
VCPUS="${VCPUS:-4}"
DISK_GB="${DISK_GB:-60}"

[ "$RAM_MB" -le 8192 ] || { echo "RAM_MB over the 8 GiB cap"; exit 1; }
[ "$VCPUS" -le 4 ] || { echo "VCPUS over the cap of 4"; exit 1; }
[ "$DISK_GB" -le 60 ] || { echo "DISK_GB over the 60 GB cap"; exit 1; }

avail_kb=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
echo "host MemAvailable: $((avail_kb / 1024)) MiB"
free -g
if [ "$avail_kb" -lt $((12 * 1024 * 1024)) ]; then
  echo "REFUSED: less than 12 GiB available"; exit 2
fi
free_gb=$(df -BG --output=avail /home | tail -1 | tr -dc 0-9)
echo "host disk free: ${free_gb} GB"
if virsh -c "$CONN" dominfo "$VM" >/dev/null 2>&1; then
  # an existing VM: the run's floor is 30 GB free (mem-watchdog.sh shuts the VM down under it); trim the guest
  # after start (`sudo fstrim -av`, the disk has discard=unmap) to give freed space back
  if [ "$free_gb" -lt 31 ]; then
    echo "REFUSED: under 31 GB free on the host (floor 30 GB)"; exit 2
  fi
  echo "domain $VM exists; starting it if needed"
  [ "$(virsh -c "$CONN" domstate "$VM")" = "running" ] || virsh -c "$CONN" start "$VM"
  exit 0
fi
# a new VM: 30 GB floor plus room for the image to grow
if [ "$free_gb" -lt 40 ]; then
  echo "REFUSED: under 40 GB free on the host (need 30 GB margin plus image growth)"; exit 2
fi

mkdir -p .vm
[ -f .vm/id_ed25519 ] || ssh-keygen -q -t ed25519 -N '' -C "sandredu-run@$(hostname)" -f .vm/id_ed25519
PUBKEY=$(cat .vm/id_ed25519.pub)

# cloud-init NoCloud seed (volume label cidata)
SEED_DIR=.vm/seed
rm -rf "$SEED_DIR"; mkdir -p "$SEED_DIR"
cat > "$SEED_DIR/meta-data" <<EOF
instance-id: $VM-1
local-hostname: $VM
EOF
cat > "$SEED_DIR/user-data" <<EOF
#cloud-config
hostname: $VM
fqdn: $VM.local
# Kolla maps the host name to the API address in /etc/hosts; cloud-init must not rewrite it at boot (RUNLOG 04:47, 06:16)
manage_etc_hosts: false
users:
  - name: sandredu
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
      - $PUBKEY
ssh_pwauth: false
disable_root: true
growpart:
  mode: auto
  devices: ['/']
resize_rootfs: true
swap:
  filename: /swapfile
  size: 4294967296
runcmd:
  - [ sh, -c, 'date -u +%Y-%m-%dT%H:%M:%SZ > /var/lib/cloud/sandredu-ready' ]
EOF
cat > "$SEED_DIR/network-config" <<EOF
version: 2
ethernets:
  primary:
    match:
      name: "en*"
    dhcp4: true
EOF
xorriso -as mkisofs -quiet -output .vm/seed.iso -volid cidata -joliet -rock \
  "$SEED_DIR/user-data" "$SEED_DIR/meta-data" "$SEED_DIR/network-config"

# storage pool (libvirtd creates the directory as root; nothing here runs as root on the host)
if ! virsh -c "$CONN" pool-info "$POOL" >/dev/null 2>&1; then
  virsh -c "$CONN" pool-define-as "$POOL" dir --target "$POOL_DIR"
  virsh -c "$CONN" pool-build "$POOL"
fi
[ "$(virsh -c "$CONN" pool-info "$POOL" | awk '/^State:/ {print $2}')" = "running" ] || virsh -c "$CONN" pool-start "$POOL"
virsh -c "$CONN" pool-refresh "$POOL" >/dev/null

if ! virsh -c "$CONN" vol-info --pool "$POOL" "$BASE_VOL" >/dev/null 2>&1; then
  size=$(stat -c %s "$BASE_IMG")
  virsh -c "$CONN" vol-create-as "$POOL" "$BASE_VOL" "$size" --format qcow2
  virsh -c "$CONN" vol-upload --pool "$POOL" "$BASE_VOL" "$BASE_IMG"
fi
if ! virsh -c "$CONN" vol-info --pool "$POOL" "$DISK_VOL" >/dev/null 2>&1; then
  virsh -c "$CONN" vol-create-as "$POOL" "$DISK_VOL" "${DISK_GB}G" --format qcow2 \
    --backing-vol "$BASE_VOL" --backing-vol-format qcow2
fi
virsh -c "$CONN" vol-delete --pool "$POOL" "$SEED_VOL" >/dev/null 2>&1 || true
virsh -c "$CONN" vol-create-as "$POOL" "$SEED_VOL" "$(stat -c %s .vm/seed.iso)" --format raw
virsh -c "$CONN" vol-upload --pool "$POOL" "$SEED_VOL" .vm/seed.iso

virt-install --connect "$CONN" \
  --name "$VM" \
  --memory "$RAM_MB" --vcpus "$VCPUS" \
  --cpu host-passthrough \
  --osinfo ubuntu24.04 \
  --import \
  --disk "vol=$POOL/$DISK_VOL,bus=virtio,cache=none,discard=unmap" \
  --disk "vol=$POOL/$SEED_VOL,device=cdrom" \
  --network network=default,model=virtio \
  --graphics none --console pty,target_type=serial \
  --noautoconsole
virsh -c "$CONN" dominfo "$VM"

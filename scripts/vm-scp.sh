#!/usr/bin/env bash
# Copy files to the VM. Usage: scripts/vm-scp.sh <local>... <remote-dir-or-path>   (remote path is on the VM)
set -euo pipefail
cd "$(dirname "$0")/.."
VM="${VM:-sandredu-aio}"
# a VM with a static address (Kolla binds to it) records it in .vm/vm-ip; otherwise the DHCP lease
if [ -s .vm/vm-ip ]; then ip=$(cat .vm/vm-ip); else
  ip=$(virsh -c qemu:///system domifaddr "$VM" --source lease 2>/dev/null </dev/null | awk '/ipv4/ {split($4,a,"/"); print a[1]; exit}')
fi
[ -n "$ip" ] || { echo "no IP for $VM yet" >&2; exit 1; }
args=("$@")
dest="${args[-1]}"; unset 'args[-1]'
exec scp -q -i .vm/id_ed25519 -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=accept-new \
  -o UserKnownHostsFile=.vm/known_hosts -r "${args[@]}" "sandredu@$ip:$dest"

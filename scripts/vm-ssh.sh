#!/usr/bin/env bash
# SSH into the VM as the cloud-init user. Usage: scripts/vm-ssh.sh [command...]
set -euo pipefail
cd "$(dirname "$0")/.."
VM="${VM:-sandredu-aio}"
# a VM with a static address (Kolla binds to it) records it in .vm/vm-ip; otherwise the DHCP lease
if [ -s .vm/vm-ip ]; then ip=$(cat .vm/vm-ip); else
  ip=$(virsh -c qemu:///system domifaddr "$VM" --source lease 2>/dev/null </dev/null | awk '/ipv4/ {split($4,a,"/"); print a[1]; exit}')
fi
[ -n "$ip" ] || { echo "no IP for $VM yet" >&2; exit 1; }
exec ssh -i .vm/id_ed25519 -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=.vm/known_hosts \
  -o ConnectTimeout=10 -o ServerAliveInterval=30 "sandredu@$ip" "$@"

#!/usr/bin/env bash
# Gracefully shut down the VM. The disk and the definition stay; scripts/vm-create.sh starts it again.
set -euo pipefail
VM="${VM:-sandredu-aio}"
virsh -c qemu:///system shutdown "$VM"

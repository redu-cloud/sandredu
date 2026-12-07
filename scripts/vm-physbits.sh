#!/usr/bin/env bash
# Give the VM `sandredu-aio` a smaller CPU physical address width than this PC's (libvirt <maxphysaddr
# mode='passthrough' limit=N>, QEMU host-phys-bits-limit), to reproduce a host whose CPU reaches less memory. One production host's Xeon E-2176G has
# 39 bits, so nothing at 512 GiB or above is reachable there, and Firecracker 1.17 places its virtio-mem region at
# 512 GiB (21 Nov 2026: live resize failed on that host only). The VM's own KVM then works with 39 bits and gives
# them to its guests, as that host's KVM does. Changes only this domain's <cpu>; the domain must be shut off; its
# XML before the change is kept in .vm/.
# Usage: vm-physbits.sh BITS | host | status
set -euo pipefail
self=$(realpath "$0")
cd "$(dirname "$self")/.."
CONN="qemu:///system"
VM="sandredu-aio"
xml() { virsh -c "$CONN" dumpxml --inactive "$VM"; }
case "${1:-status}" in
  status)
    if xml | grep -q "<maxphysaddr"; then xml | grep -o "<maxphysaddr[^>]*>"; else echo "host width (no maxphysaddr)"; fi ;;
  host|[0-9]*)
    [ "$1" = host ] || [ "$1" -ge 32 -a "$1" -le 52 ] || { echo "BITS must be 32 to 52"; exit 2; }
    [ "$(virsh -c "$CONN" domstate "$VM")" = "shut off" ] || { echo "shut the VM down first (scripts/vm-stop.sh)"; exit 1; }
    mkdir -p .vm
    keep=".vm/$VM.domain.$(date -u +%Y%m%dT%H%M%SZ).xml"
    xml > "$keep"
    python3 - "$1" "$keep" > .vm/$VM.domain.new.xml <<'PY'
import re, sys
want, path = sys.argv[1:3]
x = open(path).read()
x = re.sub(r"\n\s*<maxphysaddr[^>]*/>", "", x)                            # drop any width set before
x = re.sub(r"<cpu ([^>]*?)>\s*</cpu>", r"<cpu \1/>", x)                    # an empty <cpu> back to self-closing
if want != "host":
    # passthrough capped by limit (QEMU host-phys-bits-limit): with -cpu host, QEMU's host-phys-bits wins over a plain
    # phys-bits, so mode='emulate' left the guest at this PC's 48 bits (QEMU 8.2, libvirt 10.0, 21 Nov 2026)
    elem = f"<maxphysaddr mode='passthrough' limit='{want}'/>"
    m = re.search(r"<cpu ([^>]*?)/>", x)
    if m:
        x = x.replace(m.group(0), f"<cpu {m.group(1)}>\n    {elem}\n  </cpu>")
    else:
        x = re.sub(r"(<cpu [^>]*>)", r"\1\n    " + elem, x, count=1)
sys.stdout.write(x)
PY
    virsh -c "$CONN" define .vm/$VM.domain.new.xml >/dev/null
    rm -f .vm/$VM.domain.new.xml
    echo "before: $keep"
    xml | grep -A3 '<cpu'
    "$self" status ;;
  *) echo "usage: $0 BITS | host | status"; exit 2 ;;
esac

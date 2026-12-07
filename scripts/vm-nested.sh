#!/usr/bin/env bash
# Turn nested virtualization off or on for the VM `sandredu-aio`, so the VM has no KVM of its own: the honest test
# of the qemu engine, as on a VirtualBox VM without nested VT-x/AMD-V. Changes only this libvirt domain's <cpu>: with
# host-passthrough, `<feature policy='disable' name='svm'/>` (AMD) or `vmx` (Intel) hides the virtualization
# extension from the guest CPU, so the guest's kvm_amd/kvm_intel cannot load and there is no /dev/kvm.
# The domain must be shut off; its XML before the change is kept in .vm/.
# Usage: vm-nested.sh off | on | status
set -euo pipefail
cd "$(dirname "$0")/.."
CONN="qemu:///system"
VM="sandredu-aio"
FLAG="${NESTED_FLAG:-$(grep -m1 -o -w 'svm\|vmx' /proc/cpuinfo || true)}"
[ -n "$FLAG" ] || { echo "this host's CPU shows neither svm nor vmx"; exit 1; }
xml() { virsh -c "$CONN" dumpxml --inactive "$VM"; }
case "${1:-status}" in
  status)
    if xml | grep -q "<feature policy='disable' name='$FLAG'/>"; then echo "nested off ($FLAG disabled)"
    else echo "nested on ($FLAG passed through)"; fi ;;
  off|on)
    [ "$(virsh -c "$CONN" domstate "$VM")" = "shut off" ] || { echo "shut the VM down first (scripts/vm-stop.sh)"; exit 1; }
    mkdir -p .vm
    keep=".vm/$VM.domain.$(date -u +%Y%m%dT%H%M%SZ).xml"
    xml > "$keep"
    python3 - "$1" "$FLAG" "$keep" > .vm/$VM.domain.new.xml <<'PY'
import re, sys
want, flag, path = sys.argv[1:4]
x = open(path).read()
feat = f"<feature policy='disable' name='{flag}'/>"
x = x.replace(f"\n    {feat}", "").replace(feat, "")                       # drop it, then add it back for off
x = re.sub(r"<cpu ([^>]*?)>\s*</cpu>", r"<cpu \1/>", x)                    # an empty <cpu> back to self-closing
if want == "off":
    m = re.search(r"<cpu ([^>]*?)/>", x)
    if m:
        x = x.replace(m.group(0), f"<cpu {m.group(1)}>\n    {feat}\n  </cpu>")
    else:
        x = x.replace("</cpu>", f"  {feat}\n  </cpu>", 1)
sys.stdout.write(x)
PY
    virsh -c "$CONN" define .vm/$VM.domain.new.xml >/dev/null
    rm -f .vm/$VM.domain.new.xml
    echo "before: $keep"
    xml | grep -A2 '<cpu'
    "$0" status ;;
  *) echo "usage: $0 off | on | status"; exit 2 ;;
esac

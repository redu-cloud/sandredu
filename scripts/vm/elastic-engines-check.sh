#!/usr/bin/env bash
# Runs INSIDE the VM. Elastic sandboxes on the three engines (docs/elastic.md), through the API:
#   qemu-on   the qemu engine added to this host's agent for the check: its rendered sandredu.conf kept as it is
#             then (in $BACKUP, taken again whenever its engines have no qemu, so a later deploy's file is the one
#             kept; it holds the services' passwords, so never in $OUT, whose files scripts/vm-fetch-measurements.sh
#             copies into the repository) and its engines line given qemu, the agent restarted, until the API's host
#             shows qemu. The role's [qemu] section is rendered whatever the engines (accel tcg here, as on a course
#             cloud without KVM)
#   check     tools/check_elastic.py on Firecracker (ubuntu-node-v2), Cloud Hypervisor (ubuntu-node-ch) and QEMU
#             (ubuntu-node-v2's images, --engine qemu); then tools/check_engine_e2e.py on a plain Cloud Hypervisor
#             template and a plain QEMU one (made here from ubuntu-node-v2's images, deleted after)
#   qemu-off  the agent's sandredu.conf as it was before qemu-on, the agent restarted, the copy removed
#   ch        tools/check_elastic.py on Cloud Hypervisor alone (after a change to its resize), to elastic-ch-<commit>.json
#   qemu-el-e2e  tools/check_engine_e2e.py on an elastic QEMU template (made here from ubuntu-node-v2's images with
#             extra.elastic, deleted after): its VMs boot with swiotlb=noforce, and this runs their network (DNS, an
#             allowed and a refused HTTPS site), which check_elastic.py does not; needs qemu-on
# Usage: elastic-engines-check.sh <phase>...   output in $OUT (default /home/sandredu/m-elastic-engines)
set -u
OUT="${OUT:-/home/sandredu/m-elastic-engines}"; mkdir -p "$OUT"
CONF=/etc/kolla/sandredu-agent/sandredu.conf
BACKUP=/home/sandredu/elastic-check-agent.conf.before
O=/opt/sandredu/bin/openstack
PY=/opt/sandredu/bin/python3
export OS_CLOUD=kolla-admin
step() { echo "== $* $(date -u +%T)"; }
host_engines() {
  PYTHONPATH=~/sandredu-src $PY -c 'import openstack; from sandredu.client import Client
c = Client(openstack.connect(cloud="kolla-admin").session)
print(" ".join(sorted({e for h in c.request("GET", "/v1/hosts")["hosts"] for e in (h.get("engines") or [])})))'
}
do_qemu_on() {
  step qemu on
  # a copy left in $OUT by the first version of this script (review of c1c15a8) goes back out of it
  sudo test -f "$OUT/agent-sandredu.conf.before" && sudo mv "$OUT/agent-sandredu.conf.before" "$BACKUP"
  sudo grep -q '^engines = .*qemu' "$CONF" || sudo cp -p "$CONF" "$BACKUP"     # second review: never a stale copy
  sudo grep '^engines' "$CONF"
  if ! sudo grep -q '^engines = .*qemu' "$CONF"; then
    sudo sed -i 's/^engines = \(.*\)$/engines = \1,qemu/' "$CONF"
  fi
  sudo grep '^engines' "$CONF"
  sudo systemctl restart kolla-sandredu_agent-container
  for _ in $(seq 1 60); do
    case " $(host_engines 2>/dev/null) " in *" qemu "*) echo "the API's host offers: $(host_engines)"; return 0 ;; esac
    sleep 5
  done
  echo "qemu did not show on the host"; return 1
}
do_check() {
  cd ~/sandredu-src || return 1
  step elastic firecracker
  PYTHONPATH=. timeout 1200 $PY tools/check_elastic.py --template ubuntu-node-v2 | tee "$OUT/elastic-firecracker.json"
  step elastic cloud-hypervisor
  PYTHONPATH=. timeout 1200 $PY tools/check_elastic.py --template ubuntu-node-ch | tee "$OUT/elastic-cloud-hypervisor.json"
  step elastic qemu
  PYTHONPATH=. timeout 1800 $PY tools/check_elastic.py --template ubuntu-node-v2 --engine qemu \
    | tee "$OUT/elastic-qemu.json"
  step plain cloud-hypervisor end to end
  PYTHONPATH=. timeout 900 $PY tools/check_engine_e2e.py --template ubuntu-node-ch | tee "$OUT/e2e-cloud-hypervisor.json"
  step plain qemu end to end
  local R K
  R=$($O image show sandredu-ubuntu-node-rootfs-v2 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
  $O sandbox template show ubuntu-node-qemu >/dev/null 2>&1 || $O sandbox template create ubuntu-node-qemu \
    --engine qemu --rootfs "$R" --kernel "$K" --warmup "node -v" --public -f value -c id
  PYTHONPATH=. timeout 900 $PY tools/check_engine_e2e.py --template ubuntu-node-qemu | tee "$OUT/e2e-qemu.json"
  $O sandbox template delete ubuntu-node-qemu && echo "template ubuntu-node-qemu deleted"
}
do_ch() {
  cd ~/sandredu-src || return 1
  local C; C=$(cat /opt/stack/sandredu/DEPLOYED_COMMIT | cut -c1-7)
  step elastic cloud-hypervisor at "$C"
  PYTHONPATH=. timeout 1200 $PY tools/check_elastic.py --template ubuntu-node-ch | tee "$OUT/elastic-ch-$C.json"
}
do_qemu_el_e2e() {
  cd ~/sandredu-src || return 1
  step elastic qemu end to end
  local T
  T=$(PYTHONPATH=. $PY -c 'import openstack; from sandredu.client import Client
c = Client(openstack.connect(cloud="kolla-admin").session)
b = next(t for t in c.template_list() if t["name"] == "ubuntu-node-v2")
body = {k: b.get(k) for k in ("rootfs_image_id", "kernel_image_id", "boot_args", "warmup", "vcpus", "memory_mb",
                              "disk_gb") if b.get(k) is not None}
body.update(name="ubuntu-node-qemu-elastic", engine="qemu", visibility="public",
            extra={"elastic": {"max_vcpus": 4, "min_memory_mb": 512, "max_memory_mb": 2048}})
print(c.request("POST", "/v1/templates", json=body)["template"]["id"])') || return 1
  PYTHONPATH=. timeout 900 $PY tools/check_engine_e2e.py --template ubuntu-node-qemu-elastic \
    | tee "$OUT/e2e-qemu-elastic.json"
  $O sandbox template delete "$T" && echo "template ubuntu-node-qemu-elastic deleted"
}
do_qemu_off() {
  step qemu off
  sudo test -f "$OUT/agent-sandredu.conf.before" && sudo mv "$OUT/agent-sandredu.conf.before" "$BACKUP"
  sudo test -f "$BACKUP" || { echo "no saved configuration"; return 1; }
  sudo cp -p "$BACKUP" "$CONF" && sudo rm -f "$BACKUP"
  sudo grep '^engines' "$CONF"
  sudo systemctl restart kolla-sandredu_agent-container
  sleep 20
  echo "the API's host offers: $(host_engines)"
}
for phase in "$@"; do
  case "$phase" in
    qemu-on) do_qemu_on ;;
    check) do_check ;;
    qemu-off) do_qemu_off ;;
    ch) do_ch ;;
    qemu-el-e2e) do_qemu_el_e2e ;;
    *) echo "unknown phase $phase"; exit 2 ;;
  esac
done

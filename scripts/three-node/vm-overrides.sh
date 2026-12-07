#!/usr/bin/env bash
# The three-node test in three VMs on one PC (scripts/three-node/vms.sh), on node 1 after fill-config.sh: what the
# VMs change in ~/3n/config. Run once; it refuses a configuration it changed already.
#
# - No KVM in the VMs (as on VirtualBox): sandboxes on the qemu engine (TCG), Nova's virt type qemu (the runbook's
#   "Without KVM").
# - Memory: the VMs share about 10 GiB, so the control plane runs on node 1 only, with HAProxy and keepalived there
#   (the runbook's fallback for RAM under 8 GB: only node 1 in [control] and [network]); every node is a compute
#   host. sandredu's conductor runs on all three, so the lease checks (issue #14, check c) still have three; its API
#   runs on node 1 only. One worker per service, no fluentd, no noVNC proxy; one warm VM per template and host, and
#   few sandboxes per host.
# Usage: vm-overrides.sh [config dir, default ~/3n/config]
set -euo pipefail
C="${1:-$HOME/3n/config}"
[ -f "$C/hosts.ini" ] && [ -f "$C/globals.yml" ] && [ -f "$C/globals.d/sandredu.yml" ] || { echo "no filled config in $C"; exit 2; }
grep -q '^# three VMs' "$C/hosts.ini" && { echo "$C has the VM overrides already"; exit 1; }
n1=$(awk '/^\[control\]/ {getline; print $1; exit}' "$C/hosts.ini")
ip1=$(awk '/^\[control\]/ {getline; sub("ansible_host=", "", $2); print $2; exit}' "$C/hosts.ini")
hosts=$(awk '/^\[control\]/ {f=1; next} /^\[/ {f=0} f && NF {print $1 " " $2}' "$C/hosts.ini")
[ "$(echo "$hosts" | wc -l)" = 3 ] || { echo "expected three hosts under [control] in $C/hosts.ini"; exit 2; }
names=$(echo "$hosts" | awk '{print $1}')
{
  echo "# three VMs on one PC (scripts/three-node/vm-overrides.sh): the control plane on $n1 only, compute on all"
  echo "[control]"; echo "$hosts" | head -1; echo
  echo "[network]"; echo "$n1"; echo
  echo "[compute]"; echo "$hosts" | tail -2; echo "$n1"; echo
  echo "[monitoring]"; echo "$n1"; echo
  echo "[storage]"; echo "$n1"; echo
  echo "[deployment]"; echo "localhost       ansible_connection=local"; echo
  echo "# sandredu (kolla/ansible/inventory-snippet.ini, which install-into-kolla-ansible.sh then leaves out): the API"
  echo "# on node 1 behind its HAProxy, a conductor on every node, the agent on every compute host"
  echo "[sandredu-api]"; echo "$n1"; echo
  echo "[sandredu-conductor]"; echo "$names"; echo
  echo "[sandredu-agent:children]"; echo "compute"; echo
  echo "[sandredu:children]"; echo "sandredu-api"; echo "sandredu-conductor"
} > "$C/hosts.ini.new"
mv "$C/hosts.ini.new" "$C/hosts.ini"
G="$C/globals.yml"
sed -i 's/^nova_compute_virt_type: .*/nova_compute_virt_type: "qemu"/; s/^openstack_service_workers: .*/openstack_service_workers: "1"/' "$G"
sed -i 's/^nova_console: .*/nova_console: "none"/' "$G"
cat >> "$G" <<'GEOF'

# three VMs on one PC (scripts/three-node/vm-overrides.sh): memory
enable_fluentd: "no"
GEOF
S="$C/globals.d/sandredu.yml"
sed -i 's/^sandredu_engines: .*/sandredu_engines: ["qemu"]/; s/^sandredu_warm_per_template: .*/sandredu_warm_per_template: 1/' "$S"
sed -i 's/^sandredu_agent_max_sandboxes: .*/sandredu_agent_max_sandboxes: 4/; s/^sandredu_api_workers: .*/sandredu_api_workers: 1/' "$S"
sed -i 's/^sandredu_agent_disk_gb: .*/sandredu_agent_disk_gb: 20/' "$S"
echo "VM overrides written to $C (control on $n1 $ip1):"
grep -h -E '^(nova_compute_virt_type|openstack_service_workers|enable_fluentd|nova_console|sandredu_engines|sandredu_warm_per_template|sandredu_agent_max_sandboxes|sandredu_api_workers|sandredu_agent_disk_gb):' "$G" "$S"

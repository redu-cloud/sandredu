#!/usr/bin/env bash
# Runs INSIDE the VM on the deployed code (scripts/vm-deploy.sh --restart, then sandredu-deploy.sh role): sandboxes in
# OpenStack networking, live.
#   1. tools/check_network_integration.py: a network of the project's (admin's: the only credentials here are the ones
#      Kolla made) with a router to `public`; the project's default group lets two sandboxes reach each other; a group
#      chosen at create does not; the project's own port with a fixed IP, a floating IP on it reached from this VM
#      (10.99.0.1 is the public network's gateway here), the port released and kept after the delete; list filters
#   2. the cloud's sandbox network still isolates sandboxes (check_sandbox_isolation.py)
#   3. the agent's entry point with [neutron] security_groups empty: refuses to start
#   4. the Kolla precheck with sandredu_sandbox_security_group empty: refuses
# Usage: network-integration-checks.sh [output directory]
set -u
OUT="${1:-/home/sandredu/m-netint}"; mkdir -p "$OUT"
KVENV=/opt/kolla-venv; SHARE=$KVENV/share/kolla-ansible; INV=/etc/kolla/all-in-one; PY=/opt/sandredu/bin/python3
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts && source "$KVENV/bin/activate" && export OS_CLOUD=kolla-admin
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)

step 1. a network of the project\'s: groups, its own port, a floating IP, lists
# the client of the synced source: /opt/sandredu is the manual install test's virtualenv, at its own version (its
# client had no list filters yet: the first run stopped there)
PYTHONPATH=~/sandredu-src timeout 1200 $PY check_network_integration.py --template ubuntu-node-v2 \
  | tee "$OUT/network-integration.json"

step 2. the cloud\'s sandbox network still isolates
timeout 300 python3 check_sandbox_isolation.py --template ubuntu-node-v2 | tail -1 | tee "$OUT/shared-isolation.json"

step 3. the agent refuses an empty [neutron] security_groups
printf '[neutron]\nsecurity_groups =\n' | sudo podman exec -i sandredu_agent sh -c 'cat > /tmp/refuse-sg.conf'
sudo podman exec sandredu_agent timeout 120 /var/lib/kolla/venv/bin/sandredu-agent \
  --config-file /etc/sandredu/sandredu.conf --config-file /tmp/refuse-sg.conf --log-file /tmp/refuse-sg.log
echo "exit $?" | tee "$OUT/refuse-empty-group.txt"
sudo podman exec sandredu_agent sh -c 'grep CRITICAL /tmp/refuse-sg.log; rm -f /tmp/refuse-sg.conf /tmp/refuse-sg.log' \
  | cut -c1-400 | tee -a "$OUT/refuse-empty-group.txt"

step 4. the Kolla precheck refuses an empty sandredu_sandbox_security_group
"$KVENV/bin/kolla-ansible" prechecks -i "$INV" --playbook "$SHARE/ansible/sandredu.yml" \
  -e sandredu_sandbox_security_group= > "$OUT/precheck-empty-group.log" 2>&1
echo "exit $?; $(grep -o 'sandredu_sandbox_security_group is empty[^"]*' "$OUT/precheck-empty-group.log" | head -1)" \
  | tee "$OUT/precheck-empty-group.txt"
echo "check resources left: $(openstack network list -f value -c Name | grep -c sandredu-check)" \
  "networks, $(openstack security group list -f value -c Name | grep -c sandredu-check) groups," \
  "$(openstack port list -f value -c Name | grep -c sandredu-check) ports" | tee -a "$OUT/precheck-empty-group.txt"
step done

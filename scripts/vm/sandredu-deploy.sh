#!/usr/bin/env bash
# Runs INSIDE the VM sandredu-aio, after kolla-aio-setup.sh. Deploys sandredu the way an operator would:
# Kolla images built with kolla-build (out of tree, --docker-dir), the role installed into Kolla-Ansible and run with
# `kolla-ansible deploy --playbook`, a sandbox network in Neutron/OVN, a template whose rootfs and kernel live in Glance.
# Usage: sandredu-deploy.sh <phase>...   phases: buildenv images role network deploy template
# Logs: /var/log/sandredu-kolla/sd-<phase>.log, markers <phase>.done/.failed (same scheme as kolla-aio-setup.sh).
set -uo pipefail
SRC=/home/sandredu/sandredu-src
# RELEASE as in kolla-aio-setup.sh: 2026.2 (default) or 2025.1; each has its own venvs, images tag and logs
RELEASE="${RELEASE:-2026.2}"
case "$RELEASE" in
  2026.2) KVENV=/opt/kolla-venv; BVENV=/opt/kolla-build-venv; LOGDIR=/var/log/sandredu-kolla; TAG=dev
          # kolla 23.0.0 from PyPI renders the Ubuntu Cloud Archive suite as noble-updates/hibiscus, which returns
          # 404 (measured 2026-11-07); stable/2026.2 at the pinned commit uses noble-updates/gazpacho
          KOLLA_PIP="git+https://opendev.org/openstack/kolla@f1061fdfd9ebb33f3546eb07820cdd41d96e4828" ;;
  2025.1) KVENV=/opt/kolla-venv-2025.1; BVENV=/opt/kolla-build-venv-2025.1; LOGDIR=/var/log/sandredu-kolla/2025.1
          TAG=dev-2025.1; KOLLA_PIP="kolla==20.6.0" ;;
  *) echo "unknown RELEASE $RELEASE (2026.2 or 2025.1)" >&2; exit 2 ;;
esac
mkdir -p "$LOGDIR" 2>/dev/null || { sudo mkdir -p "$LOGDIR" && sudo chown "$(id -u):$(id -g)" "$LOGDIR"; }
INV=/etc/kolla/all-in-one
SHARE=$KVENV/share/kolla-ansible
export PATH="$KVENV/bin:$PATH"
export OS_CLOUD=kolla-admin

phase() {
  local name="$1"; shift
  echo "$(date -u +%FT%TZ) start sd-$name" | tee -a "$LOGDIR/phases.log"
  # errexit inside a subshell that is not an if-condition, so any failing command fails the phase
  ( set -e; "$@" ) > "$LOGDIR/sd-$name.log" 2>&1
  if [ $? -eq 0 ]; then
    date -u +%FT%TZ > "$LOGDIR/sd-$name.done"; rm -f "$LOGDIR/sd-$name.failed"
    echo "$(date -u +%FT%TZ) done sd-$name" | tee -a "$LOGDIR/phases.log"
  else
    date -u +%FT%TZ > "$LOGDIR/sd-$name.failed"
    echo "$(date -u +%FT%TZ) FAILED sd-$name" | tee -a "$LOGDIR/phases.log"
    return 1
  fi
}

do_buildenv() {
  sudo mkdir -p "$BVENV" && sudo chown "$(id -u):$(id -g)" "$BVENV"
  python3 -m venv "$BVENV"
  "$BVENV/bin/pip" install -U pip
  if [ "$RELEASE" = 2026.2 ]; then
    "$BVENV/bin/pip" install --force-reinstall --no-deps "$KOLLA_PIP"
  else
    "$BVENV/bin/pip" install "$KOLLA_PIP"
  fi
  "$BVENV/bin/pip" install podman
  sudo systemctl enable --now podman.socket
}

do_images() {
  # kolla-build talks to the podman API socket as root
  # --skip-parents also skips any matched image that has children (sandredu-base), so instead: pull the published
  # parents and let --skip-existing skip them; only the four sandredu images are built.
  sudo mkdir -p "$LOGDIR/kolla-build-logs"
  sudo podman pull -q "quay.io/openstack.kolla/base:$RELEASE-ubuntu-noble"
  sudo podman pull -q "quay.io/openstack.kolla/openstack-base:$RELEASE-ubuntu-noble"
  if [ "$RELEASE" = 2025.1 ]; then
    # The published 2025.1 openstack-base lists Docker and OCI layer media types in one OCI manifest; podman 4.9 runs
    # such images but cannot build on them ("unsupported MIME type for compression"; skopeo 1.13 cannot convert it
    # either; measured 2026-11-07 09:55). Build on a one-layer copy with the same config instead.
    local ob="quay.io/openstack.kolla/openstack-base:$RELEASE-ubuntu-noble"
    bash "$SRC/scripts/vm/flatten-image.sh" "$ob" "localhost/kolla/openstack-base:$RELEASE-flat"
    sudo podman untag "$ob"
    sudo podman tag "localhost/kolla/openstack-base:$RELEASE-flat" "$ob"
  fi
  sed "s/^tag = .*/tag = $RELEASE-ubuntu-noble/" "$SRC/kolla/kolla-build.conf" > "$LOGDIR/kolla-build.conf"
  sudo "$BVENV/bin/kolla-build" --config-file "$LOGDIR/kolla-build.conf" --docker-dir "$SRC/kolla/docker" \
    --work-dir "/var/tmp/kolla-build-sandredu-$RELEASE" --logs-dir "$LOGDIR/kolla-build-logs" --skip-existing \
    --nopull '^sandredu-'
  for img in sandredu-base sandredu-api sandredu-conductor sandredu-agent; do
    sudo podman tag "quay.io/openstack.kolla/$img:$RELEASE-ubuntu-noble" "localhost/sandredu/$img:$TAG"
  done
  sudo podman images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | grep -E 'sandredu'
}

do_role() {
  bash "$SRC/kolla/ansible/install-into-kolla-ansible.sh" "$SHARE" "$INV" /etc/kolla/passwords.yml
  "$KVENV/bin/kolla-genpwd"
  grep -E '^sandredu_(database_password|keystone_password|data_path_secret): .+' /etc/kolla/passwords.yml | sed 's/: .*/: (set)/'
}

do_network() {
  openstack network show public >/dev/null 2>&1 || openstack network create --external --share \
    --provider-network-type flat --provider-physical-network physnet1 public
  openstack subnet show public-subnet >/dev/null 2>&1 || openstack subnet create --network public \
    --subnet-range 10.99.0.0/24 --gateway 10.99.0.1 --allocation-pool start=10.99.0.100,end=10.99.0.200 \
    --no-dhcp public-subnet
  openstack network show sandredu-sandboxes >/dev/null 2>&1 || openstack network create sandredu-sandboxes
  openstack subnet show sandredu-sandboxes-subnet >/dev/null 2>&1 || openstack subnet create \
    --network sandredu-sandboxes --subnet-range 10.250.0.0/22 --dns-nameserver 192.168.122.1 \
    sandredu-sandboxes-subnet
  openstack router show sandredu-router >/dev/null 2>&1 || {
    openstack router create sandredu-router
    openstack router set --external-gateway public sandredu-router
    openstack router add subnet sandredu-router sandredu-sandboxes-subnet
  }
  NET=$(openstack network show sandredu-sandboxes -f value -c id)
  mkdir -p /etc/kolla/globals.d
  cat > /etc/kolla/globals.d/sandredu.yml <<EOF
---
enable_sandredu: "yes"
sandredu_image_url: "localhost/sandredu/"
sandredu_tag: "$TAG"
sandredu_sandbox_network_id: "$NET"
sandredu_network_enabled: true
sandredu_warm_per_template: 2
sandredu_agent_disk_gb: 60
sandredu_agent_max_sandboxes: 20
# the test cloud's settings since 2026-11-07 02:xx: source from /opt/stack/sandredu at container start, both engines,
# the jailer, 4 API processes
sandredu_dev_mode: true
sandredu_use_jailer: true
sandredu_api_workers: 4
sandredu_engines: ["firecracker", "cloud-hypervisor"]
EOF
  cat /etc/kolla/globals.d/sandredu.yml
  # the test cloud's service overrides since 2026-11-07 01:08: warm VMs planned every 2 s (refills keep up with
  # one-at-a-time measurements), stuck builds given up after 120 s
  sudo mkdir -p /etc/kolla/config
  printf '[conductor]\nbuild_timeout = 120\nwarm_plan_interval = 2\n' | sudo tee /etc/kolla/config/sandredu.conf >/dev/null
}

do_deploy() {
  "$KVENV/bin/kolla-ansible" deploy -i "$INV" --playbook "$SHARE/ansible/sandredu.yml"
  sudo podman ps --format '{{.Names}} {{.Status}}' | grep sandredu
}

do_template() {
  local T=/home/sandredu/template
  openstack image show sandredu-ubuntu-node-rootfs >/dev/null 2>&1 || openstack image create \
    --disk-format raw --container-format bare --file "$T/rootfs.ext4" --public \
    --property sandredu_role=rootfs --property sandredu_engine=firecracker sandredu-ubuntu-node-rootfs
  openstack image show sandredu-vmlinux-6.18 >/dev/null 2>&1 || openstack image create \
    --disk-format aki --container-format aki --file "$T/vmlinux" --public \
    --property sandredu_role=kernel sandredu-vmlinux-6.18
  # later rootfs versions when they are here (v2: guest process events; v3: online disk growth; v4: ranged reads)
  for v in v2 v3 v4; do
    [ -f "$T/rootfs-$v.ext4" ] || continue
    openstack image show "sandredu-ubuntu-node-rootfs-$v" >/dev/null 2>&1 || openstack image create \
      --disk-format raw --container-format bare --file "$T/rootfs-$v.ext4" --public \
      --property sandredu_role=rootfs "sandredu-ubuntu-node-rootfs-$v"
  done
  openstack image list --long -c Name -c "Disk Format" -c Size -c Status | grep sandredu
}

# Not `phase ... || exit 1`: bash ignores set -e inside a function called from a || list, even in a subshell with its
# own set -e, so a phase was judged by its last command only (measured: a failed image build was marked done,
# RUNLOG 2026-11-07 09:52).
for p in "$@"; do
  phase "$p" "do_$p"
  rc=$?
  [ "$rc" -eq 0 ] || exit 1
done

#!/usr/bin/env bash
# Runs INSIDE the VM sandredu-aio (as the cloud-init user, with sudo). Installs Kolla-Ansible and deploys a minimal
# all-in-one OpenStack with podman and OVN: keystone, glance, placement, nova, neutron (OVN), mariadb, rabbitmq,
# memcached. RELEASE picks the OpenStack release: 2026.2 (Kolla-Ansible 23.0.0, the default) or 2025.1 (20.6.0, what
# redu runs in production). Each release has its own venv and its own phase markers. Each phase logs to
# <logdir>/<phase>.log and writes a marker file <logdir>/<phase>.done or <phase>.failed, so the host can follow.
# Usage: [RELEASE=2025.1] kolla-aio-setup.sh [phase...]   (default: all phases in order)
#        RELEASE=<the deployed one> kolla-aio-setup.sh destroy   removes that deployment (config kept in
#        /etc/kolla-<release>), so another release can be deployed in the same VM; images stay cached.
set -uo pipefail
RELEASE="${RELEASE:-2026.2}"
case "$RELEASE" in
  2026.2) KOLLA_ANSIBLE_VERSION="${KOLLA_ANSIBLE_VERSION:-23.0.0}"; VENV=/opt/kolla-venv
          LOGDIR=/var/log/sandredu-kolla
          PRECHECK_FLAGS=(--use-test-images) ;;   # 2026.1+: prechecks refuse quay.io images unless told they are test images
  2025.1) KOLLA_ANSIBLE_VERSION="${KOLLA_ANSIBLE_VERSION:-20.6.0}"; VENV=/opt/kolla-venv-2025.1
          LOGDIR=/var/log/sandredu-kolla/2025.1
          PRECHECK_FLAGS=() ;;
  *) echo "unknown RELEASE $RELEASE (2026.2 or 2025.1)" >&2; exit 2 ;;
esac
export PATH="$VENV/bin:$PATH"   # kolla-ansible calls ansible-galaxy and ansible-playbook from PATH
INV=/etc/kolla/all-in-one
EXT_IF=sdext0       # neutron_external_interface: one end of a veth pair inside this VM
EXT_PEER=sdext1     # the other end, NATed out of enp1s0, gateway of the "public" network 10.99.0.0/24
sudo mkdir -p "$LOGDIR" && sudo chown "$(id -u):$(id -g)" "$LOGDIR"

phase() {
  local name="$1"; shift
  if [ -f "$LOGDIR/$name.done" ]; then echo "skip $name (done)"; return 0; fi
  rm -f "$LOGDIR/$name.failed"
  echo "$(date -u +%FT%TZ) start $name" | tee -a "$LOGDIR/phases.log"
  # set -e in a subshell, and this function not called from a condition or a || list: there bash ignores set -e,
  # and a phase was judged by its last command only (RUNLOG 2026-11-07 09:52)
  ( set -e; "$@" ) > "$LOGDIR/$name.log" 2>&1
  if [ $? -eq 0 ]; then
    date -u +%FT%TZ > "$LOGDIR/$name.done"
    echo "$(date -u +%FT%TZ) done $name" | tee -a "$LOGDIR/phases.log"
  else
    date -u +%FT%TZ > "$LOGDIR/$name.failed"
    echo "$(date -u +%FT%TZ) FAILED $name" | tee -a "$LOGDIR/phases.log"
    return 1
  fi
}

do_packages() {
  sudo apt-get update
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y git python3-dev python3-venv libffi-dev gcc libssl-dev \
    libdbus-glib-1-dev libdbus-1-dev pkg-config iptables jq
}

do_extnet() {
  # A veth pair stands in for the second NIC Kolla wants as neutron_external_interface. The peer end is the
  # gateway of a small external network and is NATed out of the VM's real NIC.
  sudo tee /etc/systemd/system/sandredu-extnet.service > /dev/null <<EOF
[Unit]
Description=sandredu: veth pair for neutron_external_interface
Before=network-online.target
After=systemd-networkd.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'ip link show $EXT_IF >/dev/null 2>&1 || ip link add $EXT_IF type veth peer name $EXT_PEER'
ExecStart=/bin/sh -c 'ip link set $EXT_IF up && ip link set $EXT_PEER up'
ExecStart=/bin/sh -c 'ip addr show dev $EXT_PEER | grep -q 10.99.0.1/24 || ip addr add 10.99.0.1/24 dev $EXT_PEER'
ExecStart=/bin/sh -c 'sysctl -w net.ipv4.ip_forward=1'
ExecStart=/bin/sh -c 'iptables -t nat -C POSTROUTING -s 10.99.0.0/24 -o enp1s0 -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -s 10.99.0.0/24 -o enp1s0 -j MASQUERADE'

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now sandredu-extnet.service
  ip -br link show "$EXT_IF"
}

do_venv() {
  sudo mkdir -p "$VENV" && sudo chown "$(id -u):$(id -g)" "$VENV"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -U pip
  "$VENV/bin/pip" install "kolla-ansible==$KOLLA_ANSIBLE_VERSION" podman dbus-python
  "$VENV/bin/pip" freeze > "$LOGDIR/venv-freeze.txt"
}

do_config() {
  sudo mkdir -p /etc/kolla && sudo chown "$(id -u):$(id -g)" /etc/kolla
  cp -r "$VENV"/share/kolla-ansible/etc_examples/kolla/* /etc/kolla/
  cp "$VENV"/share/kolla-ansible/ansible/inventory/all-in-one "$INV"
  "$VENV/bin/kolla-genpwd"
  local ip
  ip=$(ip -4 -o addr show dev enp1s0 | awk '{split($4,a,"/"); print a[1]; exit}')
  # Kolla binds every service to this address and Ansible takes it from the interface's first address: keep it the
  # only one. A DHCP lease change once moved the VM from .211 to .212 (RUNLOG 06:45), and a second DHCP address made
  # a later deploy bind sandredu to it (RUNLOG 08:00). Static address, gateway and DNS of libvirt's default network,
  # overriding cloud-init's netdef by its own id.
  printf 'network:\n  version: 2\n  ethernets:\n    primary:\n      match:\n        name: "en*"\n      dhcp4: false\n      addresses: [%s/24]\n      routes:\n        - to: default\n          via: 192.168.122.1\n      nameservers:\n        addresses: [192.168.122.1]\n' "$ip" \
    | sudo tee /etc/netplan/60-sandredu-static.yaml >/dev/null
  sudo chmod 600 /etc/netplan/60-sandredu-static.yaml
  cat > /etc/kolla/globals.yml <<EOF
---
# sandredu single-node VM. Production (redu, 2025.1) differs: haproxy + keepalived on, Ceph backends, multinode.
kolla_base_distro: "ubuntu"
openstack_release: "$RELEASE"
kolla_container_engine: "podman"
network_interface: "enp1s0"
neutron_external_interface: "$EXT_IF"
kolla_internal_vip_address: "$ip"
enable_haproxy: "no"
enable_keepalived: "no"
enable_proxysql: "no"
neutron_plugin_agent: "ovn"
enable_heat: "no"
enable_horizon: "no"
enable_fluentd: "no"
nova_compute_virt_type: "kvm"
openstack_service_workers: "1"
openstack_service_rpc_workers: "1"
EOF
  cat /etc/kolla/globals.yml
}

ka() { "$VENV/bin/kolla-ansible" "$@"; }
do_deps() {
  if [ "$RELEASE" = 2025.1 ]; then
    # Kolla-Ansible 20.6.0 pins ansible-collection-kolla to stable/2025.1, which opendev no longer has: 2025.1 went
    # unmaintained (refs: unmaintained/2025.1 and the tag 2025.1-eom; measured 2026-11-07 10:04). Pin the tag that
    # ends that branch.
    sed -i 's#^\(\s*version:\) stable/2025.1$#\1 2025.1-eom#' "$VENV/share/kolla-ansible/requirements.yml"
    grep -q "version: 2025.1-eom" "$VENV/share/kolla-ansible/requirements.yml"
  fi
  ka install-deps
}
do_bootstrap() { ka bootstrap-servers -i "$INV"; }
do_prechecks() { ka prechecks -i "$INV" "${PRECHECK_FLAGS[@]}"; }
do_pull() { ka pull -i "$INV"; }
do_deploy() { ka deploy -i "$INV"; }
do_postdeploy() {
  ka post-deploy -i "$INV"
  "$VENV/bin/pip" install python-openstackclient \
    -c "https://releases.openstack.org/constraints/upper/$RELEASE"
  mkdir -p ~/.config/openstack && cp /etc/kolla/clouds.yaml ~/.config/openstack/clouds.yaml
}
do_destroy() {
  # Keep this release's configuration, remove sandredu's containers (the Kolla destroy does not know them), then
  # Kolla's own. Images are kept, so deploying this release again pulls nothing.
  sudo rm -rf "/etc/kolla-$RELEASE" && sudo cp -a /etc/kolla "/etc/kolla-$RELEASE"
  for c in api conductor agent vmm; do
    sudo systemctl disable --now "kolla-sandredu_$c-container.service" 2>/dev/null || true
    sudo rm -f "/etc/systemd/system/kolla-sandredu_$c-container.service"
    sudo podman rm -f "sandredu_$c" 2>/dev/null || true
  done
  sudo systemctl daemon-reload
  ka destroy -i "$INV" --yes-i-really-really-mean-it
  # the next release starts from its own example configuration; to come back to this one, copy /etc/kolla-<release>
  # back to /etc/kolla and run its deploy phases again (their markers are removed here)
  sudo rm -rf /etc/kolla
  rm -f "$LOGDIR"/{config,deps,bootstrap,prechecks,pull,deploy,postdeploy}.done
  sudo podman ps -a --format '{{.Names}}' | sort
}

sudo mkdir -p "$LOGDIR" && sudo chown "$(id -u):$(id -g)" "$LOGDIR"
PHASES=("$@")
[ ${#PHASES[@]} -gt 0 ] || PHASES=(packages extnet venv config deps bootstrap prechecks pull deploy postdeploy)
for p in "${PHASES[@]}"; do
  phase "$p" "do_$p"
  rc=$?
  [ "$rc" -eq 0 ] || exit 1
done
echo "$(date -u +%FT%TZ) all requested phases done" | tee -a "$LOGDIR/phases.log"

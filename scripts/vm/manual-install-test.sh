#!/usr/bin/env bash
# Runs INSIDE the VM as root (sudo). Installs sandredu by hand next to the Kolla cloud, step by step as
# docs/install/manual.md says, and checks that it works. For the test, Kolla's sandredu containers are stopped;
# `--restore` stops the manual services and starts Kolla's again.
# Differences from the guide, because this is one node that Kolla already set up:
# - the Keystone service and endpoints for type `sandbox` and the registered limits exist (Kolla created them with
#   the same calls), so they are not created again; the database, the database user and the Keystone user are new
#   (sandredu_manual, sandredu-manual);
# - the login user of this VM is called `sandredu`, so the API and conductor run as that user;
# - Kolla's RabbitMQ already has sandredu's queues as quorum queues, so the config uses Kolla's queue settings;
# - the state directory is /var/lib/sandredu-manual, not Kolla's /var/lib/sandredu: two deployments with separate
#   databases must not share one, or each one's garbage collection deletes the other's template files (measured on
#   2026-11-07: the manual agent removed Kolla's template snapshots).
set -euo pipefail
SRC=/home/sandredu/sandredu-src
VIP=192.168.122.211
PW=/etc/kolla/passwords.yml
VENV=/opt/sandredu
STATE=/var/lib/sandredu-manual
CLOUD_USER=sandredu
log() { echo "== $(date -u +%TZ) $*"; }
as_user() { sudo -u "$CLOUD_USER" -H env OS_CLOUD=kolla-admin "$@"; }

if [ "${1:-}" = "--restore" ]; then
  systemctl stop sandredu-api sandredu-conductor sandredu-agent sandredu-vmm 2>/dev/null || true
  systemctl disable sandredu-api sandredu-conductor sandredu-agent sandredu-vmm 2>/dev/null || true
  systemctl start kolla-sandredu_vmm-container kolla-sandredu_agent-container \
    kolla-sandredu_conductor-container kolla-sandredu_api-container
  log "manual services stopped, Kolla's sandredu containers started"
  exit 0
fi

log "stop Kolla's sandredu containers for the test"
systemctl stop kolla-sandredu_api-container kolla-sandredu_conductor-container kolla-sandredu_agent-container \
  kolla-sandredu_vmm-container

log "packages (guide: Requirements)"
DEBIAN_FRONTEND=noninteractive apt-get install -y -q nftables iproute2 e2fsprogs util-linux \
  python3-venv > /var/log/sandredu-manual-apt.log 2>&1
dpkg-query -W -f '${Package} ${Version}\n' nftables iproute2 e2fsprogs util-linux python3-venv

log "ovs-vsctl (test environment: Kolla runs Open vSwitch in a container, a manual host runs it natively)"
if ! command -v ovs-vsctl >/dev/null || [ "$(command -v ovs-vsctl)" = /usr/local/bin/ovs-vsctl ]; then
  printf '#!/bin/sh\nexec podman exec openvswitch_vswitchd ovs-vsctl "$@"\n' > /usr/local/bin/ovs-vsctl
  chmod 0755 /usr/local/bin/ovs-vsctl
fi
ovs-vsctl --version | head -1

log "VMM binaries (guide: Install the VMMs; same release files as the Kolla agent image)"
for b in firecracker jailer cloud-hypervisor; do
  podman cp "sandredu_agent:/usr/local/bin/$b" "/usr/local/bin/$b"
  chmod 0755 "/usr/local/bin/$b"
done
sha256sum /usr/local/bin/firecracker /usr/local/bin/jailer /usr/local/bin/cloud-hypervisor

log "install (guide: Install)"
id sandredu >/dev/null 2>&1 || useradd --system --home-dir /var/lib/sandredu --shell /usr/sbin/nologin sandredu
python3 -m venv "$VENV"
# the VM has a copy of the tree without .git: pbr then needs the version given (guide: Install)
# build from a throwaway copy: an in-tree build would leave root-owned build/ and egg-info/ in $SRC
BUILD=$(mktemp -d)
cp -a "$SRC/." "$BUILD/"
PBR_VERSION=0.2.0 "$VENV/bin/pip" install -q "$BUILD" pyuwsgi python-openstackclient osc-placement
rm -rf "$BUILD"
"$VENV/bin/pip" freeze | grep -iE "^(sandredu|pyuwsgi|python-openstackclient|oslo\.messaging|python-memcached)==" || true
mkdir -p /etc/sandredu /var/log/sandredu "$STATE"
chown sandredu:sandredu /var/log/sandredu

log "database (guide: Prerequisites 1)"
DBROOT=$(awk '/^database_password:/ {print $2}' "$PW")
SDBP=$(openssl rand -hex 16)
podman exec -e MYSQL_PWD="$DBROOT" mariadb mariadb -uroot -e "
  CREATE DATABASE IF NOT EXISTS sandredu_manual;
  CREATE USER IF NOT EXISTS 'sandredu_manual'@'%' IDENTIFIED BY '$SDBP';
  ALTER USER 'sandredu_manual'@'%' IDENTIFIED BY '$SDBP';
  GRANT ALL PRIVILEGES ON sandredu_manual.* TO 'sandredu_manual'@'%';"
unset DBROOT

log "Keystone user (guide: Prerequisites 2; service and endpoints exist from Kolla)"
SKP=$(openssl rand -hex 16)
if as_user "$VENV/bin/openstack" user show sandredu-manual >/dev/null 2>&1; then
  as_user "$VENV/bin/openstack" user set --password "$SKP" sandredu-manual
else
  as_user "$VENV/bin/openstack" user create --domain default --password "$SKP" sandredu-manual -f value -c id
fi
as_user "$VENV/bin/openstack" role add --project service --user sandredu-manual admin
as_user "$VENV/bin/openstack" endpoint list --service sandbox -f value -c Interface -c URL

log "configuration (guide: Configure)"
RP=$(awk '/^rabbitmq_password:/ {print $2}' "$PW")
NET=$(as_user "$VENV/bin/openstack" network show sandredu-sandboxes -f value -c id)
SECRET=$(openssl rand -hex 32)
cred() {
  cat <<EOF
auth_type = password
auth_url = http://$VIP:5000
project_domain_name = Default
user_domain_name = Default
project_name = service
username = sandredu-manual
password = $SKP
region_name = RegionOne
valid_interfaces = internal
EOF
}
umask 027
cat > /etc/sandredu/sandredu.conf <<EOF
[DEFAULT]
transport_url = rabbit://openstack:$RP@$VIP:5672//
log_dir = /var/log/sandredu
host = sandredu-aio
state_path = $STATE

[api]
bind_port = 9070
data_path = direct

[data_path]
secret = $SECRET

[database]
connection = mysql+pymysql://sandredu_manual:$SDBP@$VIP/sandredu_manual

[keystone_authtoken]
www_authenticate_uri = http://$VIP:5000
memcached_servers = $VIP:11211
service_type = sandbox
$(cred)

[placement]
$(cred)
capacity_mode = shared
compute_node_name = sandredu-aio

[neutron]
$(cred)
sandbox_network_id = $NET
security_groups = sandredu-sandboxes

[glance]
$(cred)

[agent]
engines = firecracker,cloud-hypervisor
data_path_bind = $VIP
data_path_port = 9071
network_enabled = true
disk_gb = 60
max_sandboxes = 20

[firecracker]
use_jailer = true

[cloud_hypervisor]
landlock = true
cgroup_limits = true
unprivileged = true

[quota]
driver = unified_limits

[oslo_limit]
$(cred)
endpoint_service_type = sandbox
endpoint_region_name = RegionOne
endpoint_interface = internal

[oslo_messaging_rabbit]
# match the cloud's RabbitMQ (Kolla 2026.2 declares quorum queues; copy nova.conf's section)
use_queue_manager = true
rabbit_quorum_queue = true
rabbit_transient_quorum_queue = true

[oslo_concurrency]
lock_path = /run/sandredu
EOF
umask 022
chown root:sandredu /etc/sandredu/sandredu.conf
chmod 0640 /etc/sandredu/sandredu.conf
unset RP SDBP SKP SECRET

log "database schema (guide: sandredu-manage db sync)"
su -s /bin/sh -c "$VENV/bin/sandredu-manage db sync" sandredu
su -s /bin/sh -c "$VENV/bin/sandredu-manage db version" sandredu

log "services (guide: Finalize, both nodes)"
cp "$SRC/etc/sandredu/sandredu-api-uwsgi.ini" /etc/sandredu/
cp "$SRC"/etc/systemd/sandredu-*.service /etc/systemd/system/
mkdir -p /etc/systemd/system/sandredu-vmm.service.d
printf '[Service]\nExecStart=\nExecStart=%s/bin/sandredu-vmm --socket %s/vmm.sock --log-dir %s/sandboxes\n' \
  "$VENV" "$STATE" "$STATE" > /etc/systemd/system/sandredu-vmm.service.d/test-state-path.conf
systemctl daemon-reload
# the guide says `systemctl enable --now`; restart instead, so a re-run of this script also loads new code and config
systemctl enable sandredu-vmm sandredu-agent sandredu-conductor sandredu-api
systemctl restart sandredu-vmm sandredu-agent sandredu-conductor sandredu-api
sleep 15
systemctl --no-pager --plain is-active sandredu-vmm sandredu-agent sandredu-conductor sandredu-api

log "verify (guide: Verify operation)"
as_user "$VENV/bin/openstack" sandbox host list
as_user "$VENV/bin/openstack" resource provider list -f value -c name | grep sandredu
R=$(as_user "$VENV/bin/openstack" image show sandredu-ubuntu-node-rootfs-v2 -f value -c id)
K=$(as_user "$VENV/bin/openstack" image show sandredu-vmlinux-6.18 -f value -c id)
as_user "$VENV/bin/openstack" sandbox template show ubuntu-node-manual >/dev/null 2>&1 || \
  as_user "$VENV/bin/openstack" sandbox template create ubuntu-node-manual --rootfs "$R" --kernel "$K" \
    --warmup "node -v" --public -f value -c id
for i in $(seq 1 60); do
  w=$(as_user "$VENV/bin/openstack" sandbox host list -f json | python3 -c '
import json, sys
print(sum(sum(json.loads(h["warm"] or "{}").values()) for h in json.load(sys.stdin)))')
  [ "${w:-0}" -ge 2 ] && break
  sleep 5
done
as_user "$VENV/bin/openstack" sandbox host list
SID=$(as_user "$VENV/bin/openstack" sandbox create --template ubuntu-node-manual -f value -c id)
echo "sandbox $SID"
as_user "$VENV/bin/openstack" sandbox exec "$SID" -- node -v
as_user "$VENV/bin/openstack" sandbox exec "$SID" -- sh -c 'cat /sys/class/net/eth0/mtu; curl -s -o /dev/null -w "%{http_code}\n" https://pypi.org/simple/'
as_user "$VENV/bin/openstack" sandbox event list "$SID" -f value -c seq -c source -c kind | head -12
log "per-VM cgroups under the delegated unit (sandredu/common/cgroups.py)"
find /sys/fs/cgroup/system.slice/sandredu-vmm.service -maxdepth 2 -type d | head -8
as_user "$VENV/bin/openstack" sandbox delete "$SID"
log "manual install verified"

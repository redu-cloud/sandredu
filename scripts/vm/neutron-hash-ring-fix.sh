#!/usr/bin/env bash
# Runs INSIDE the VM as root. After a VM reboot, neutron_server can stay unhealthy because its OVN hash ring insert
# hits a row left from before the reboot ("Duplicate entry ... ovn_hash_ring"; RUNLOG 2026-11-07 04:47 and 06:16).
# With the Neutron servers stopped, this host's ring rows are stale; Neutron registers new ones when it starts.
set -euo pipefail
HOST=$(hostname)
systemctl stop kolla-neutron_server-container kolla-neutron_rpc_server-container
DBROOT=$(awk '/^database_password:/ {print $2}' /etc/kolla/passwords.yml)
podman exec -e MYSQL_PWD="$DBROOT" mariadb mariadb -uroot neutron -N \
  -e "SELECT COUNT(*) FROM ovn_hash_ring WHERE hostname='$HOST'; DELETE FROM ovn_hash_ring WHERE hostname='$HOST';"
unset DBROOT
systemctl start kolla-neutron_server-container kolla-neutron_rpc_server-container
echo "stale ovn_hash_ring rows of $HOST removed (count above); Neutron servers started"

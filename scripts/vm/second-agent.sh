#!/usr/bin/env bash
# Runs INSIDE the VM as root (sudo). A second sandbox host in the same VM, for issue #14: another agent and vmm under
# the host name sandredu-aio-2, from the /opt/sandredu virtualenv of the manual install test (updated from
# ~/sandredu-src), with its own state_path, vmm socket, data path port and Firecracker jail directory; no network
# (sandboxes there get no NIC: Neutron cannot bind a port to a host name OVN does not know), and
# [placement] capacity_mode = shared under the first host's Nova compute node (its child provider beside the first
# host's), or with MODE2=dedicated a root provider of its own (2 vCPUs, 2048 MiB: dedicated was never offered
# before issue #21's fix). The other settings (RabbitMQ, database, Keystone, Placement and Glance credentials)
# are copied from Kolla's agent config without printing them.
# Phases: setup, start, stop (the agent only), start-agent (after stop), delete (sandredu-manage host delete),
# teardown.
# Not run yet (written 2026-11-07 while the VM was busy); expect to adjust it on the first run.
# Usage: second-agent.sh setup|start|stop|start-agent|delete|teardown
set -euo pipefail
H2=sandredu-aio-2
STATE=/var/lib/sandredu-2
ETC=/etc/sandredu-2
VENV=/opt/sandredu
KOLLA_CONF=/etc/kolla/sandredu-agent/sandredu.conf
log() { echo "== $(date -u +%TZ) $*"; }

case "${1:-}" in
setup)
  log "install the current source into $VENV"
  # PBR_VERSION: ~/sandredu-src has neither .git nor PKG-INFO, and pbr could not tell the version (its first run
  # failed there, RUNLOG 2026-11-07 23:58)
  # from a copy: pip run as root wrote a root-owned sandredu.egg-info into ~/sandredu-src, which the next sync
  # (as the login user) could not remove
  B=$(mktemp -d); cp -a /home/sandredu/sandredu-src/. "$B/"
  PBR_VERSION=0.1.0 "$VENV/bin/pip" install -q --no-deps --force-reinstall "$B" > /dev/null
  rm -rf "$B"
  mkdir -p "$ETC" "$STATE/sandboxes" "$STATE/jail"
  KEY=$(podman exec --user sandredu sandredu_conductor /var/lib/kolla/venv/bin/sandredu-manage data-path host-key "$H2" 2>/dev/null \
        | tail -1)
  python3 - "$KOLLA_CONF" "$ETC/sandredu.conf" "$H2" "$STATE" "$KEY" "${MODE2:-shared}" <<'PY'
import configparser, sys
src, dst, host, state, key, mode = sys.argv[1:]
c = configparser.RawConfigParser(strict=False)
c.optionxform = str
c.read(src)
for sec in ("agent", "firecracker", "placement", "data_path"):
    if not c.has_section(sec):
        c.add_section(sec)
c.set("DEFAULT", "host", host)
c.set("DEFAULT", "state_path", state)
for k, v in {"engines": "firecracker", "vmm_socket": f"{state}/vmm.sock", "data_path_port": "9072",
             "network_enabled": "False", "disk_gb": "20", "max_sandboxes": "10"}.items():
    c.set("agent", k, v)
c.set("firecracker", "chroot_base", f"{state}/jail")
# shared: under the first host's Nova compute node. dedicated: a root provider of its own; before issue #21's fix
# the conductor asked Placement in its own mode only, and such a host was never offered (RUNLOG 2026-11-08 00:05)
for k in ("partition_vcpus", "partition_memory_mb", "compute_node_name"):
    if c.has_option("placement", k):
        c.remove_option("placement", k)
if mode == "dedicated":
    for k, v in {"capacity_mode": "dedicated", "partition_vcpus": "2", "partition_memory_mb": "2048"}.items():
        c.set("placement", k, v)
else:
    for k, v in {"capacity_mode": "shared", "compute_node_name": "sandredu-aio"}.items():
        c.set("placement", k, v)
if c.has_option("data_path", "secret"):
    c.remove_option("data_path", "secret")
c.set("data_path", "host_key", key)
with open(dst, "w") as f:
    c.write(f)
PY
  chmod 600 "$ETC/sandredu.conf"
  log "config written to $ETC/sandredu.conf (not shown: it holds credentials)"
  ;;
start)
  systemd-run --unit sandredu-vmm2 -p Delegate=yes "$VENV/bin/sandredu-vmm" --socket "$STATE/vmm.sock" \
    --log-dir "$STATE/sandboxes"
  sleep 2
  systemd-run --unit sandredu-agent2 "$VENV/bin/sandredu-agent" --config-file "$ETC/sandredu.conf"
  log "started; journalctl -u sandredu-agent2 for its log"
  ;;
stop)
  systemctl stop sandredu-agent2
  log "agent stopped (the vmm keeps its sandboxes)"
  ;;
start-agent)
  # the agent alone, after `stop`: the vmm runs on, and a transient unit is gone once stopped
  systemd-run --unit sandredu-agent2 "$VENV/bin/sandredu-agent" --config-file "$ETC/sandredu.conf"
  log "agent started again"
  ;;
delete)
  podman exec --user sandredu sandredu_conductor /var/lib/kolla/venv/bin/sandredu-manage host delete "$H2"
  ;;
teardown)
  systemctl stop sandredu-agent2 sandredu-vmm2 2>/dev/null || true
  rm -rf "$STATE" "$ETC"
  log "stopped and removed $STATE and $ETC"
  ;;
*) echo "usage: $0 setup|start|stop|start-agent|delete|teardown" >&2; exit 2 ;;
esac

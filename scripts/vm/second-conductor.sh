#!/usr/bin/env bash
# Runs INSIDE the VM as root (sudo), for issue #14: a second sandredu conductor beside Kolla's, and a failover of the
# warm-planning lease between them. The second one runs from the /opt/sandredu virtualenv of the manual install test
# (updated from ~/sandredu-src) as host sandredu-aio-c2, with Kolla's conductor configuration copied without printing
# it (database, RabbitMQ, Keystone and Placement settings), its log in /var/log/sandredu-c2.
# Phases:
#   setup     install the source, write /etc/sandredu-c2/sandredu.conf
#   start     run it as the transient unit sandredu-conductor2
#   failover  with both running: stop whichever holds plan_warm (Kolla's: systemctl stop, a graceful stop; the
#             second: SIGKILL, a crash) and time until the other holds it; a create that takes a warm VM, then the
#             warm set refilled by the new holder; Kolla's conductor started again; the lease must not move back
#             while its holder lives. Prints one line per event with seconds since the stop.
#   stop      stop the second conductor
#   teardown  stop it and remove /etc/sandredu-c2 and /var/log/sandredu-c2
# Usage: second-conductor.sh setup|start|failover|stop|teardown
set -euo pipefail
H2=sandredu-aio-c2
ETC=/etc/sandredu-c2
LOGD=/var/log/sandredu-c2
VENV=/opt/sandredu
KOLLA_CONF=/etc/kolla/sandredu-conductor/sandredu.conf
UNIT=sandredu-conductor2
log() { echo "== $(date -u +%T.%3N) $*"; }
db() {      # one SQL statement against sandredu's database, as root through the mariadb container
  local pw
  pw=$(grep '^database_password:' /etc/kolla/passwords.yml | awk '{print $2}')
  podman exec mariadb mariadb -uroot -p"$pw" sandredu -N --raw -e "$1" 2>/dev/null
}
osc() { sudo -u sandredu -H env OS_CLOUD=kolla-admin /opt/sandredu/bin/openstack "$@"; }   # the login user's cloud config
holder() { db "select holder from leases where name = 'plan_warm' and expires_at > utc_timestamp()" | head -1; }
warm_of() {  # warm VMs the sandredu-aio host reports, all templates
  osc sandbox host list -f json 2>/dev/null | python3 -c "
import json, sys
h = [x for x in json.load(sys.stdin) if x['name'] == 'sandredu-aio']
w = h[0].get('warm') if h else None
w = json.loads(w) if isinstance(w, str) else (w or {})
print(sum(w.values()))"
}
wait_holder() {   # $1: a regex the holder must match; $2: deadline in seconds; $3: start time (date +%s.%N)
  local t
  for _ in $(seq $(( $2 * 5 ))); do
    if holder | grep -qE "$1"; then
      t=$(python3 -c "import time; print(round(time.time() - $3, 1))"); echo "$t"; return 0
    fi
    sleep 0.2
  done
  echo "none"; return 1
}
case "${1:-}" in
setup)
  log "install the current source into $VENV"
  B=$(mktemp -d); cp -a /home/sandredu/sandredu-src/. "$B/"
  PBR_VERSION=0.1.0 "$VENV/bin/pip" install -q --no-deps --force-reinstall "$B" > /dev/null
  rm -rf "$B"
  mkdir -p "$ETC" "$LOGD"
  python3 - "$KOLLA_CONF" "$ETC/sandredu.conf" "$H2" "$LOGD" <<'PY'
import configparser, sys
src, dst, host, logd = sys.argv[1:]
c = configparser.RawConfigParser(strict=False)
c.optionxform = str
c.read(src)
c.set("DEFAULT", "host", host)
c.set("DEFAULT", "log_dir", logd)
for k in ("log_file",):
    if c.has_option("DEFAULT", k):
        c.remove_option("DEFAULT", k)
with open(dst, "w") as f:
    c.write(f)
PY
  chmod 600 "$ETC/sandredu.conf"
  log "wrote $ETC/sandredu.conf (host $H2; not printed: it holds credentials)"
  ;;
start)
  systemd-run --unit "$UNIT" --collect "$VENV/bin/sandredu-conductor" --config-file "$ETC/sandredu.conf" \
    --log-file "$LOGD/sandredu-conductor.log"
  sleep 5
  systemctl is-active "$UNIT"
  tail -n 3 "$LOGD/sandredu-conductor.log" | cut -c1-200
  ;;
failover)
  systemctl is-active "$UNIT" >/dev/null || { log "start the second conductor first"; exit 1; }
  podman ps --format '{{.Names}}' | grep -qx sandredu_conductor || { log "Kolla's conductor is not running"; exit 1; }
  h=$(holder); log "plan_warm held by: ${h:-nobody}"
  [ -n "$h" ] || { sleep 15; h=$(holder); log "plan_warm held by: ${h:-nobody}"; }
  if [[ "$h" == "$H2:"* ]]; then
    log "the second conductor holds it: SIGKILL to it (a crash: no graceful release)"
    # the main process only: systemctl kill -s KILL also signals a transient unit's auxiliary processes and failed
    # there with "Invalid argument" (2026-11-12 15:34)
    t0=$(date +%s.%N); kill -9 "$(systemctl show -p MainPID --value "$UNIT")"
    log "Kolla's conductor took plan_warm after $(wait_holder '^sandredu-aio:' 90 "$t0") s"
    first=kolla
  else
    log "Kolla's conductor holds it: systemctl stop (a graceful stop)"
    t0=$(date +%s.%N); systemctl stop kolla-sandredu_conductor-container
    log "the second conductor took plan_warm after $(wait_holder "^$H2:" 90 "$t0") s"
    first=second
  fi
  w0=$(warm_of); log "warm VMs on sandredu-aio: $w0"
  id=$(osc sandbox create --template ubuntu-node-v2 -f value -c id)
  log "created $id (takes a warm VM); warm now $(warm_of)"
  for i in $(seq 60); do [ "$(warm_of)" -ge "$w0" ] && break; sleep 1; done
  log "warm set back to $(warm_of) after about $i s, planned by the new holder: $(holder)"
  osc sandbox delete "$id"
  if [ "$first" = second ]; then
    log "start Kolla's conductor again"; systemctl start kolla-sandredu_conductor-container
  else
    log "start the second conductor again"; bash "$0" start >/dev/null
  fi
  sleep 30
  log "30 s later plan_warm is held by: $(holder) (it must not have moved back while its holder lives)"
  ;;
stop)
  systemctl stop "$UNIT" 2>/dev/null || true
  systemctl is-active "$UNIT" || true
  ;;
teardown)
  systemctl stop "$UNIT" 2>/dev/null || true
  rm -rf "$ETC" "$LOGD"
  log "removed $ETC and $LOGD"
  ;;
*)
  echo "usage: $0 setup|start|failover|stop|teardown" >&2; exit 2 ;;
esac

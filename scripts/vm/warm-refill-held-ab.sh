#!/usr/bin/env bash
# Runs INSIDE the VM on code with [api] warm_network_attach (docs/warm-networks.md section 8, the back to back port
# create): does the warm refill after each claim slow the move's port create when creates run back to back? Every arm
# creates on a network of the admin project with the option on, from a private copy of TEMPLATE that keeps WARM warm
# VMs on the host, so that N creates (N < WARM) each find a warm VM without a refill. Arm 1: the conductor's warm
# planning as configured (each claim's refill starts at once); arm 2: held back ([conductor] warm_plan_interval and
# warm_plan_min_gap_s 3600: the conductor's pass at its start finds the set full, the first claim's kick ends its wait,
# and the next pass is an hour after); arm 3: as arm 1. Each arm runs measure_first_command.py --network
# --wait-settled with no gap and keeps its window of Neutron's logs (scripts/vm/neutron-window.py) when Neutron's uwsgi
# log gives each request's start in milliseconds. At the end the rendered configurations are restored (the conductor's
# pass at its restart then removes the copy's warm VMs), the copy deleted and the network deleted.
# WARM and N must fit the host's Placement inventory beside the warm VMs it keeps anyway, with room for one refill
# while a claimed sandbox runs: in the test VM (7429 MiB usable, 4 warm VMs of 512 MiB kept) 9 and 7.
# Usage: warm-refill-held-ab.sh [iterations per arm] [template] [output directory] [warm VMs of the copy]
set -u
N="${1:-7}"; T="${2:-ubuntu-node-v2}"; OUT="${3:-/home/sandredu/m-warm-refill-held}"; W="${4:-9}"
mkdir -p "$OUT"
V=/opt/kolla-venv
A_CF=/etc/kolla/sandredu-api/sandredu.conf
C_CF=/etc/kolla/sandredu-conductor/sandredu.conf
L=/var/log/kolla/sandredu
KEEP=/home/sandredu/warm-refill-held
step() { echo "== $* $(date -u +%T)"; }
healthy() {   # the API and the conductor, until both are healthy (5 minutes at most)
  for _ in $(seq 60); do
    up=$(sudo podman ps --format '{{.Names}} {{.Status}}' | grep -cE 'sandredu_(api|conductor) .*healthy')
    [ "$up" = 2 ] && return 0
    sleep 5
  done
  echo "the API or the conductor is not healthy after 5 minutes"
}
restart() { sudo systemctl restart "$@"; healthy; }
option_on() {   # [api] warm_network_attach = true in the API's and the conductor's file
  for f in "$A_CF" "$C_CF"; do
    sudo sed -i '/^warm_network_attach/d' "$f"
    if sudo grep -q '^\[api\]$' "$f"; then
      sudo sed -i 's/^\[api\]$/[api]\nwarm_network_attach = true/' "$f"
    else
      printf '\n[api]\nwarm_network_attach = true\n' | sudo tee -a "$f" > /dev/null
    fi
  done
}
hold_refill() {   # [conductor] warm_plan_interval and warm_plan_min_gap_s 3600 in the conductor's file
  sudo sed -i '/^warm_plan_interval/d; /^warm_plan_min_gap_s/d' "$C_CF"
  sudo sed -i 's/^\[conductor\]$/[conductor]\nwarm_plan_interval = 3600\nwarm_plan_min_gap_s = 3600/' "$C_CF"
}
wait_full() {   # until the copy has $1 ready warm VMs and no warm VM is being built (10 minutes at most)
  python3 - "$TID" "$1" <<'PY'
import sys, time
import openstack
conn = openstack.connect(cloud="kolla-admin")
s, h = conn.session, {"OpenStack-API-Version": "sandbox 1.0"}
ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
tid, want, t0 = sys.argv[1], int(sys.argv[2]), time.monotonic()
while True:
    hosts = s.get(ep + "/v1/hosts", headers=h).json()["hosts"]
    ready = sum(n for x in hosts for k, n in (x.get("warm") or {}).items() if k.startswith(tid + ":"))
    building = sum(n for x in hosts for n in (x.get("warm_building") or {}).values())
    if ready >= want and building == 0:
        print(f"warm VMs of the copy: {ready}, none building, after {time.monotonic() - t0:.0f} s")
        break
    if time.monotonic() - t0 > 600:
        print(f"after 600 s: {ready} warm VMs of the copy, {building} building")
        break
    time.sleep(2)
PY
}
warnings() {   # $1: since (UTC, as the logs write it), $2: file
  for s in agent api conductor; do
    sudo awk -v t="$1" 'substr($0, 1, 19) >= t' "$L/sandredu-$s.log" 2>/dev/null | grep -E ' (WARNING|ERROR) ' \
      | cut -c1-300 | sed "s/^/$s: /"
  done > "$2"
  echo "warnings and errors since $1: $(wc -l < "$2")"
}

step deployed: "$(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)"
sudo install -m 0600 "$A_CF" "$KEEP-api.conf.before"
sudo install -m 0600 "$C_CF" "$KEEP-conductor.conf.before"
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
NET=$(openstack network create -f value -c id wn-refill-owner-net)
SUB=$(openstack subnet create -f value -c id --network "$NET" --subnet-range 192.168.79.0/24 wn-refill-owner-subnet)
TID=$(python3 - "$T" "$W" <<'PY'
import sys
import openstack
conn = openstack.connect(cloud="kolla-admin")
s, h = conn.session, {"OpenStack-API-Version": "sandbox 1.0"}
ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
t = next(x for x in s.get(ep + "/v1/templates", headers=h).json()["templates"] if sys.argv[1] in (x["name"], x["id"]))
body = {k: t[k] for k in ("engine", "rootfs_image_id", "kernel_image_id", "boot_args", "warmup", "vcpus", "memory_mb",
                          "disk_gb") if t.get(k) is not None}
body.update({"name": "wn-refill-" + t["name"], "visibility": "private", "extra": {"warm": int(sys.argv[2])}})
r = s.post(ep + "/v1/templates", json=body, headers=h, raise_exc=False)
if r.status_code != 201:
    sys.exit(f"template copy refused: {r.status_code} {r.text[:300]}")
print(r.json()["template"]["id"])
PY
)
echo "network $NET subnet $SUB template $T copy $TID (warm $W) iterations $N" | tee "$OUT/setup.txt"
if [ -n "$TID" ]; then
  option_on
  restart kolla-sandredu_api-container kolla-sandredu_conductor-container
  sudo install -m 0600 "$C_CF" "$KEEP-conductor.conf.on"
  n=0
  for mode in refill held refill; do
    n=$((n + 1)); A="arm$n-$mode"
    step "arm $n: $mode"
    # a conductor restart must not come while warm VMs are being built: the set first (full, or as the held arm
    # left it), then the restart with this arm's settings, then the set full
    wait_full "$(( n == 3 ? W - N : W ))" | sed 's/^/before the restart: /'
    if [ "$mode" = held ]; then hold_refill; else sudo install -m 0660 "$KEEP-conductor.conf.on" "$C_CF"; fi
    sudo grep -H -E '^(warm_network_attach|warm_plan_interval|warm_plan_min_gap_s)' "$A_CF" "$C_CF" \
      | sed 's|^/etc/kolla/||' | tee "$OUT/$A-settings.txt"
    restart kolla-sandredu_conductor-container
    wait_full "$W" | tee -a "$OUT/$A-settings.txt"
    sleep 10
    START=$(date -u "+%Y-%m-%d %H:%M:%S"); S0=$(date +%s.%N)
    timeout 1800 python3 measure_first_command.py --template "$TID" --iterations "$N" --wait-settled --network "$NET" \
      --out "$OUT/$A.json" > "$OUT/$A.log" 2>&1
    echo "exit $?" >> "$OUT/$A.log"
    grep -E '"name"|"n"|"ok"|"median_ms"|"median_create_ms"|^exit' "$OUT/$A.log" | tr -d ' ' | paste -sd' '
    warnings "$START" "$OUT/$A-warnings.txt"
    if sudo tail -50 /var/log/kolla/neutron/neutron-server-uwsgi.log | grep -q '^tmsecs='; then
      sudo python3 neutron-window.py "$S0" "$(date +%s.%N)" "$OUT/$A-"
    fi
  done
fi
step restore
[ -n "$TID" ] && wait_full "$W" | sed 's/^/before the restart: /'
sudo install -m 0660 "$KEEP-api.conf.before" "$A_CF"                 # as Kolla renders them
sudo install -m 0660 "$KEEP-conductor.conf.before" "$C_CF"
sudo rm -f "$KEEP-api.conf.before" "$KEEP-conductor.conf.before" "$KEEP-conductor.conf.on"
if [ -n "$TID" ]; then
  python3 - "$TID" <<'PY'
import sys
import openstack
conn = openstack.connect(cloud="kolla-admin")
s, h = conn.session, {"OpenStack-API-Version": "sandbox 1.0"}
ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
print("template copy deleted:", s.delete(ep + f"/v1/templates/{sys.argv[1]}", headers=h, raise_exc=False).status_code)
PY
fi
restart kolla-sandredu_api-container kolla-sandredu_conductor-container
sudo grep -c -E '^(warm_network_attach|warm_plan_min_gap_s)' "$A_CF" "$C_CF" | tee "$OUT/restored.txt"
sudo grep -H '^warm_plan_interval' "$C_CF" | tee -a "$OUT/restored.txt"
openstack subnet delete "$SUB" && openstack network delete "$NET" && echo "network deleted" | tee -a "$OUT/restored.txt"
step done

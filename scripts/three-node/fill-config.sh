#!/usr/bin/env bash
# For the three-PC test, on node 1: copy kolla/three-node/ to ~/3n/config/ with every placeholder
# replaced from one file of values, and refuse if any placeholder is left or a value is missing. The values file has
# one NAME=value per line (the names below; values from step 1 and from the operator), for example:
#   NODE1=pc1                       short hostnames: NODE1, NODE2, NODE3
#   NODE1_IP=10.20.0.11             addresses on the test LAN: NODE1_IP, NODE2_IP, NODE3_IP
#   VIP_ADDRESS=10.20.0.10          a free address on the LAN for keepalived
#   MGMT_NIC=enp1s0                 the NIC on the LAN
#   EXT_NIC=enp2s0                  the second NIC (one NIC: veth-ext, see the runbook)
#   SANDBOX_NETWORK_ID=PENDING      the sandbox network's id after the network step
# Usage: fill-config.sh <values file> [source dir, default ~/sandredu-src]
set -euo pipefail
VALS="${1:?values file}"
SRC="${2:-$HOME/sandredu-src}"
IN="$SRC/kolla/three-node"
OUT="$HOME/3n/config"
[ -d "$IN" ] || { echo "no $IN" >&2; exit 2; }
declare -A V
while IFS='=' read -r k v; do
  k="${k//[[:space:]]/}"; [ -z "$k" ] || [ "${k:0:1}" = "#" ] && continue
  [[ "$k" =~ ^[A-Z0-9_]+$ ]] || { echo "bad name: $k" >&2; exit 2; }
  [[ "$v" =~ ^[A-Za-z0-9._:-]+$ ]] || { echo "bad value for $k: $v" >&2; exit 2; }
  V[$k]="$v"
done < "$VALS"
for k in NODE1 NODE2 NODE3 NODE1_IP NODE2_IP NODE3_IP VIP_ADDRESS MGMT_NIC EXT_NIC SANDBOX_NETWORK_ID; do
  [ -n "${V[$k]:-}" ] || { echo "missing $k in $VALS" >&2; exit 2; }
done
mkdir -p "$OUT"
cp -r "$IN/." "$OUT/"
find "$OUT" -type f | while read -r f; do
  sed -i -e "s/192\.0\.2\.11/${V[NODE1_IP]}/g; s/192\.0\.2\.12/${V[NODE2_IP]}/g; s/192\.0\.2\.13/${V[NODE3_IP]}/g" \
         -e "s/NODE1_IP/${V[NODE1_IP]}/g; s/NODE2_IP/${V[NODE2_IP]}/g; s/NODE3_IP/${V[NODE3_IP]}/g" \
         -e "s/NODE1/${V[NODE1]}/g; s/NODE2/${V[NODE2]}/g; s/NODE3/${V[NODE3]}/g" \
         -e "s/VIP_ADDRESS/${V[VIP_ADDRESS]}/g; s/MGMT_NIC/${V[MGMT_NIC]}/g; s/EXT_NIC/${V[EXT_NIC]}/g" \
         -e "s/SANDBOX_NETWORK_ID/${V[SANDBOX_NETWORK_ID]}/g" "$f"
done
mv "$OUT/hosts.ini.example" "$OUT/hosts.ini"
left=$(grep -rnE 'NODE[123](_IP)?\b|VIP_ADDRESS|MGMT_NIC|EXT_NIC|SANDBOX_NETWORK_ID|192\.0\.2\.' "$OUT" --exclude=README.md || true)
[ -z "$left" ] || { echo "placeholders left:"; echo "$left"; exit 1; }
grep -q 'PENDING' "$OUT/globals.d/sandredu.yml" && echo "note: SANDBOX_NETWORK_ID is PENDING (fill it after the network step)"
echo "wrote $OUT: $(find "$OUT" -type f | wc -l) files, no placeholder left"

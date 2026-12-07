#!/usr/bin/env bash
# Runs INSIDE the VM (the login user, sudo for /etc/kolla). The data path between the API and the agents over TLS,
# as the Kolla role sets it up with sandredu_enable_tls_backend (built and unit-tested; never deployed before):
# a test CA and an agent certificate for this host made here (Kolla's other services keep their settings), the
# sandredu playbook run again, then checks: the agent serves HTTPS, a sandbox runs commands, exec latency against
# the plain data path. `--revert` turns it off and runs the playbook again.
# Not run yet (written 2026-11-07 while the VM was busy with a soak); expect to adjust it on the first run.
# Usage: RELEASE=2026.2 tls-data-path-check.sh [--checks-only | --revert]
set -euo pipefail
RELEASE="${RELEASE:-2026.2}"
case "$RELEASE" in
  2026.2) KVENV=/opt/kolla-venv ;;
  2025.1) KVENV=/opt/kolla-venv-2025.1 ;;
  *) echo "unknown RELEASE $RELEASE" >&2; exit 2 ;;
esac
INV=/etc/kolla/all-in-one
SHARE=$KVENV/share/kolla-ansible
# kolla-ansible runs ansible-playbook from PATH: the --revert branch exits before the venv is activated below,
# and its first run failed on that (RUNLOG 2026-11-07 23:56)
export PATH="$KVENV/bin:$PATH"
HOST=$(hostname)
# Kolla's service-cert-copy role looks for <certificates>/<inventory_hostname>/sandredu-cert.pem (then
# <inventory_hostname>-cert.pem, sandredu-cert.pem, backend-cert.pem), and the all-in-one inventory names this host
# localhost, not $(hostname) (code: kolla-ansible ansible/roles/service-cert-copy/tasks/main.yml,
# ansible/inventory/all-in-one); it copies them only for hosts in the tls-backend group, which control and network are
INVHOST=$(sudo cat "$INV" | awk '/^\[control\]/ {getline; print $1; exit}')
[ -n "$INVHOST" ] || { echo "no host under [control] in $INV" >&2; exit 1; }
IP=$(sudo grep -h '^data_path_bind' /etc/kolla/sandredu-agent/sandredu.conf | awk '{print $3}')
CERTS=/etc/kolla/certificates
WORK=/home/sandredu/tls-check; mkdir -p "$WORK"
OVERRIDE=/etc/kolla/globals.d/sandredu-tls.yml
step() { echo "== $* $(date -u +%T)"; }
deploy() { "$KVENV/bin/kolla-ansible" deploy -i "$INV" --playbook "$SHARE/ansible/sandredu.yml" > "$WORK/deploy-$1.log" 2>&1 \
  && tail -3 "$WORK/deploy-$1.log"; }

if [ "${1:-}" = "--revert" ]; then
  step revert; sudo rm -f "$OVERRIDE" "$CERTS/$INVHOST/sandredu-cert.pem" "$CERTS/$INVHOST/sandredu-key.pem" \
    "$CERTS/ca/sandredu-test-ca.crt"
  deploy revert
  sudo sh -c "grep -E '^(cert_file|key_file|ca_file)' /etc/kolla/sandredu-*/sandredu.conf" || echo "no TLS options left"
  exit 0
fi

cd ~/sandredu-scripts && source "$KVENV/bin/activate" && export OS_CLOUD=kolla-admin
if [ "${1:-}" != "--checks-only" ]; then        # --checks-only: TLS deployed already, run the checks below
step plain data path first
python3 measure_exec.py --template ubuntu-node-v2 --iterations 200 --out "$WORK/exec_plain.json" | tail -2

step test CA and an agent certificate for $HOST and $IP, placed for inventory host $INVHOST
cd "$WORK"
openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj "/CN=sandredu test CA" -keyout ca.key -out ca.crt 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=$HOST" -keyout agent.key -out agent.csr 2>/dev/null
printf 'subjectAltName=IP:%s,DNS:%s\nextendedKeyUsage=serverAuth\n' "$IP" "$HOST" > agent.ext
openssl x509 -req -in agent.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 7 -extfile agent.ext \
  -out agent.crt 2>/dev/null
openssl verify -CAfile ca.crt agent.crt
# owned by the login user, as `kolla-ansible certificates` makes them: the copy task reads its src on the controller
# without become, so a root-owned 0600 key could not be read
ME=$(id -un)
sudo install -d -o "$ME" -m 0755 "$CERTS/$INVHOST" "$CERTS/ca"
sudo install -o "$ME" -m 0644 agent.crt "$CERTS/$INVHOST/sandredu-cert.pem"
sudo install -o "$ME" -m 0600 agent.key "$CERTS/$INVHOST/sandredu-key.pem"
sudo install -o "$ME" -m 0644 ca.crt "$CERTS/ca/sandredu-test-ca.crt"
printf -- '---\nsandredu_enable_tls_backend: true\nkolla_copy_ca_into_containers: true\nopenstack_cacert: /etc/ssl/certs/ca-certificates.crt\n' \
  | sudo tee "$OVERRIDE" >/dev/null

step deploy with TLS; deploy tls
fi
# the glob as root: the login user cannot list /etc/kolla/sandredu-* (the first run stopped here, set -e)
sudo sh -c "grep -hE '^(cert_file|key_file|ca_file)' /etc/kolla/sandredu-*/sandredu.conf"
step the agent serves HTTPS
L=/var/log/kolla/sandredu
for i in $(seq 30); do sudo tail -n 200 $L/sandredu-agent.log | grep -q "data path listening.*TLS" && break; sleep 2; done
sudo grep "data path listening" $L/sandredu-agent.log | tail -1
curl -s --cacert "$WORK/ca.crt" "https://$IP:9071/healthcheck"; echo
curl -s -o /dev/null -w '%{http_code}\n' "http://$IP:9071/healthcheck" || true     # plain HTTP should fail now
step a sandbox over the TLS data path
cd ~/sandredu-scripts
python3 measure_exec.py --template ubuntu-node-v2 --iterations 200 --out "$WORK/exec_tls.json" | tail -2
sudo tail -n 2000 $L/sandredu-api.log | grep -c "data path of .* unreachable" || true   # 0: no RPC fallback
step done; echo "revert with: RELEASE=$RELEASE $0 --revert"

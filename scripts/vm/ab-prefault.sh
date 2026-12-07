#!/usr/bin/env bash
# Runs INSIDE the VM after measure-2025.1.sh: [agent] prefault_memory_mb = 64 against the baseline (fc_100.json).
set -u
cd ~/sandredu-scripts && source /opt/kolla-venv-2025.1/bin/activate && export OS_CLOUD=kolla-admin
OUT=/home/sandredu/m2025.1
vmm_rss() { ps -eo rss,args | awk '/[f]irecracker --id/ {s+=$1; n++} END {printf "%d firecracker processes, %.1f MiB RSS, %.1f MiB each\n", n, s/1024, (n ? s/n/1024 : 0)}'; }
wait_warm() { python3 - <<PY
import time, openstack
c = openstack.connect(cloud="kolla-admin"); s = c.session; ep = c.endpoint_for("sandbox", interface="public").rstrip("/")
t0 = time.time()
while time.time() - t0 < 300:
    w = sum(n for h in s.get(ep + "/v1/hosts").json()["hosts"] for k, n in (h.get("warm") or {}).items())
    if w >= 4: break
    time.sleep(2)
print("warm", w, "after", round(time.time() - t0), "s")
PY
}
echo "== baseline VMM memory $(date -u +%T)"; vmm_rss
echo "== prefault_memory_mb = 64 $(date -u +%T)"
sudo sed -i '/^prefault_memory_mb/d' /etc/kolla/sandredu-agent/sandredu.conf
sudo sed -i 's/^\[agent\]$/[agent]\nprefault_memory_mb = 64/' /etc/kolla/sandredu-agent/sandredu.conf
grep -A1 "^\[agent\]" /etc/kolla/sandredu-agent/sandredu.conf | head -2
sudo systemctl restart kolla-sandredu_vmm-container kolla-sandredu_agent-container   # every warm VM filled anew
sleep 20; wait_warm; sleep 30; wait_warm
echo "== touched VMM memory $(date -u +%T)"; vmm_rss
timeout 1500 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 100 --wait-warm --out $OUT/fc_100_prefault64.json | tail -14
echo "== back to 0 $(date -u +%T)"
sudo sed -i '/^prefault_memory_mb/d' /etc/kolla/sandredu-agent/sandredu.conf
sudo systemctl restart kolla-sandredu_vmm-container kolla-sandredu_agent-container
sleep 20; wait_warm; sleep 30; wait_warm
echo "== baseline again (A-B-A) $(date -u +%T)"; vmm_rss
timeout 1500 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 100 --wait-warm --out $OUT/fc_100_prefault0_again.json | tail -14
echo "== done $(date -u +%T)"

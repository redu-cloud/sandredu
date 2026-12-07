#!/usr/bin/env bash
# Runs INSIDE the VM as the cloud-init user, on deployed code with decision D14's items 2 and 3 (extend, usage).
# For the length of the check the agent's notifications go to its log (oslo.messaging's `log` driver) and
# `[agent] usage_interval_s` is 20: the rendered sandredu.conf is copied aside first and put back at the end, and the
# agent restarted both times (its owner processes live in sandredu_vmm, so running sandboxes are not touched).
# Checks: an extend keeps a sandbox past the lifetime it was created with (a reconciler pass after that lifetime
# leaves it running), and the agent's sandbox.usage notifications for it carry CPU seconds that grow with a busy
# command, the seconds it was paused, and a final one on delete.
# Usage: d14-extend-usage-checks.sh [output directory]
set -u
OUT="${1:-/home/sandredu/m-d14}"; mkdir -p "$OUT"
KVENV=/opt/kolla-venv; PY=/opt/sandredu/bin/python3
CONF=/etc/kolla/sandredu-agent/sandredu.conf
step() { echo "== $* $(date -u +%T)"; }
healthy() {
  for _ in $(seq 1 60); do
    sudo podman ps --format '{{.Names}} {{.Status}}' | grep -q '^sandredu_agent .*(healthy)' && return 0
    sleep 2
  done
  return 1
}
cd ~/sandredu-scripts && source "$KVENV/bin/activate" && export OS_CLOUD=kolla-admin
step deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)

step 1. the agent: notifications to its log, usage every 20 s
sudo cp -p "$CONF" "$CONF.d14-saved"
sudo python3 - "$CONF" <<'EOF'
import sys, re
p = sys.argv[1]
s = open(p).read()
s = re.sub(r"(\[oslo_messaging_notifications\][^\[]*?\ndriver = )noop", r"\1log", s, count=1)
s = s.replace("\n[agent]\n", "\n[agent]\nusage_interval_s = 20\n", 1)
open(p, "w").write(s)
EOF
sudo grep -n -E '^driver = log|^usage_interval_s = 20' "$CONF"
sudo podman restart sandredu_agent >/dev/null && healthy && echo "agent healthy"
MARK=$(date -u "+%Y-%m-%d %H:%M:%S")      # the agent log's own format (a space, not T)

step 2. extend and usage through the API
PYTHONPATH=~/sandredu-src timeout 600 $PY - "$OUT" <<'EOF' | tee "$OUT/extend-usage.json"
import json, sys, time
import openstack
from sandredu.client import Client
c = Client(openstack.connect(cloud="kolla-admin").session)
out = {}
t0 = time.time()
sb = c.sandbox_create("ubuntu-node-v2", timeout_s=60, name="d14-extend-usage")
sid = sb["id"]
out["sandbox"] = sid
out["created_expires_at"] = sb["expires_at"]
r = c.request("POST", f"/v1/sandboxes/{sid}/action", json={"action": "extend", "timeout_s": 600})
out["extend"] = r["result"]
r2 = c.request("POST", f"/v1/sandboxes/{sid}/action", json={"action": "extend", "timeout_s": 30})
out["shorter_ask_kept"] = r2["result"]["expires_at"] == r["result"]["expires_at"]
b = time.time()
x = c.sandbox_exec(sid, ["sh", "-c", "i=0; while [ $i -lt 3000000 ]; do i=$((i+1)); done; echo done"],
                   timeout_ms=120000)
out["busy_command_s"] = round(time.time() - b, 2)
out["busy_exit"] = x.get("exit_code")
c.sandbox_action(sid, "pause")
time.sleep(5)
c.sandbox_action(sid, "resume")
while time.time() - t0 < 135:        # past the 60 s it was created with, and past a 60 s reconciler pass
    time.sleep(5)
out["alive_after_s"] = round(time.time() - t0, 1)
out["status_then"] = c.sandbox_get(sid)["status"]
c.sandbox_delete(sid)
out["ok"] = out["status_then"] == "running" and out["shorter_ask_kept"] is True
print(json.dumps(out))
EOF
sleep 5

step 3. the agent log since the restart: sandbox.usage for that sandbox
SID=$(python3 -c "import json,sys; print(json.load(open('$OUT/extend-usage.json'))['sandbox'])" 2>/dev/null)
sudo podman exec sandredu_agent sh -c "cat /var/log/kolla/sandredu/sandredu-agent.log" \
  | awk -v m="$MARK" '$0 >= m' | grep -F '"event_type": "sandbox.usage"' | grep -F "$SID" > "$OUT/usage-lines.txt"
python3 - "$OUT/usage-lines.txt" <<'EOF' | tee "$OUT/usage.json"
import json, sys
rows = []
for line in open(sys.argv[1]):
    i = line.find("{")
    if i < 0:
        continue
    try:
        m = json.loads(line[i:])
    except ValueError:
        continue
    p = m.get("payload") or {}
    rows.append({k: p.get(k) for k in ("final", "cpu_seconds", "paused_seconds", "wall_seconds", "state")} |
                {"period_cpu_seconds": (p.get("period") or {}).get("cpu_seconds")})
print(json.dumps({"usage_notifications": rows, "periodic": sum(1 for r in rows if not r["final"]),
                  "final": sum(1 for r in rows if r["final"])}))
EOF

step 4. the agent as it was
sudo cp -p "$CONF.d14-saved" "$CONF" && sudo rm -f "$CONF.d14-saved"
sudo grep -c -E '^driver = log|^usage_interval_s = 20' "$CONF" | sed 's/^/test settings left: /'
sudo podman restart sandredu_agent >/dev/null && healthy && echo "agent healthy, settings restored"
step done

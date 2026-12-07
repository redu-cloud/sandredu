#!/usr/bin/env bash
# Runs INSIDE the VM. Shows that sandbox allocations reduce what Nova can schedule on the shared compute node:
# free = (total - reserved) * allocation_ratio - used, from Placement's inventory and usages of the compute node
# provider (sandboxes included), then GET /allocation_candidates (the query Nova's scheduler makes) for exactly
# `free` MEMORY_MB and for free + 1. Prints the sandbox consumers holding memory there.
set -euo pipefail
source /opt/kolla-venv/bin/activate
export OS_CLOUD=kolla-admin
export OS_PLACEMENT_API_VERSION=1.39
HOST="${1:-$(hostname)}"
RP=$(openstack resource provider list --name "$HOST" -f value -c uuid)
echo "compute node provider $HOST $RP"
python3 - "$RP" <<'EOF'
import json, subprocess, sys
rp = sys.argv[1]
def osc(*a):
    return json.loads(subprocess.run(["openstack", *a, "-f", "json"], check=True, capture_output=True, text=True).stdout)
inv = {i["resource_class"]: i for i in osc("resource", "provider", "inventory", "list", rp)}
use = {u["resource_class"]: u["usage"] for u in osc("resource", "provider", "usage", "show", rp)}
m = inv["MEMORY_MB"]
free = int((m["total"] - m["reserved"]) * m["allocation_ratio"]) - use.get("MEMORY_MB", 0)
print(f"MEMORY_MB total {m['total']} reserved {m['reserved']} ratio {m['allocation_ratio']} used {use.get('MEMORY_MB', 0)} -> free {free}")
allocs = osc("resource", "provider", "show", rp, "--allocations")["allocations"]
sbx = {c: a["resources"] for c, a in allocs.items() if a["resources"].get("MEMORY_MB")}
print(f"consumers holding MEMORY_MB on the compute node: {len(sbx)}, total {sum(r['MEMORY_MB'] for r in sbx.values())} MB")
def candidates(mem):
    out = subprocess.run(["openstack", "allocation", "candidate", "list", "--resource", f"MEMORY_MB={mem}",
                          "-f", "json"], capture_output=True, text=True)
    rows = json.loads(out.stdout or "[]")
    return [r for r in rows if rp in json.dumps(r)]
print(f"allocation candidates for MEMORY_MB={free}: {len(candidates(free))} (expect 1)")
print(f"allocation candidates for MEMORY_MB={free + 1}: {len(candidates(free + 1))} (expect 0)")
EOF

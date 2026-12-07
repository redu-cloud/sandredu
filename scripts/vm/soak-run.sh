#!/usr/bin/env bash
# Runs INSIDE the VM: a soak run with the resource sampler beside it, then a consistency check.
# Usage: soak-run.sh <hours> <venv> [concurrency]
set -u
H="$1"; V="$2"; C="${3:-2}"
OUT=/home/sandredu/soak-$(date -u +%Y%m%dT%H%M); mkdir -p $OUT
cd ~/sandredu-scripts && source "$V/bin/activate" && export OS_CLOUD=kolla-admin
sudo python3 ~/sandredu-scripts/soak-sample.py --interval 300 --out $OUT/samples.jsonl > /dev/null 2>&1 &
SAMPLER=$!
echo "soak $H h, concurrency $C, out $OUT, sampler pid $SAMPLER, start $(date -u +%T)"
python3 soak.py --template ubuntu-node-v2 --hours "$H" --concurrency "$C" --report-every 500 --out $OUT/soak.json > $OUT/soak.log 2>&1
echo "soak exit $? at $(date -u +%T)"
sleep 90                                     # let deletes and warm refills settle before the last sample
sudo kill $SAMPLER; sudo python3 ~/sandredu-scripts/soak-sample.py --interval 1 --count 1 --out $OUT/samples.jsonl > /dev/null
python3 - <<PY > $OUT/consistency.txt
import openstack
c = openstack.connect(cloud="kolla-admin"); s = c.session; ep = c.endpoint_for("sandbox", interface="public").rstrip("/")
pl = c.endpoint_for("placement", interface="public").rstrip("/")
m = s.get(ep + "/v1/metrics").text
print("\n".join(l for l in m.splitlines() if l.startswith("sandredu_sandboxes") or l.startswith("sandredu_warm_vms")))
rows = [r for r in s.get(ep + "/v1/sandboxes?all_projects=1").json()["sandboxes"]]
print("sandboxes listed:", len(rows), {r["status"] for r in rows})
for h in s.get(ep + "/v1/hosts").json()["hosts"]:
    child = h.get("sandredu_rp_uuid")
    a = s.get(pl + f"/resource_providers/{child}/allocations", headers={"OpenStack-API-Version": "placement 1.38"}).json()
    print("host", h["name"], "warm", sum((h.get("warm") or {}).values()), "allocations on sandredu's provider:", len(a.get("allocations", {})))
nt = c.endpoint_for("network", interface="public").rstrip("/")
for owner in ("sandredu:sandbox", "sandredu:pool"):
    ports = s.get(nt + "/v2.0/ports", params={"device_owner": owner}).json().get("ports", [])
    print("neutron ports", owner, len(ports))
PY
# one directory per sandbox on the host, with an owner process listening on its socket: a directory without one is
# left behind (with the jailer, every deleted sandbox's until 038ba87; RUNLOG 2026-11-07 20:51)
sudo python3 - <<'PY' >> $OUT/consistency.txt
import pathlib, socket
d = pathlib.Path("/var/lib/sandredu/sandboxes")
dirs = [p for p in d.iterdir() if p.is_dir() and p.name != "archive"]
alive = 0
for p in dirs:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(1.0)
    try:
        s.connect(str(p / "shim.sock")); alive += 1
    except (ConnectionRefusedError, FileNotFoundError):
        pass                                 # nobody listens, or no socket
    except OSError:
        alive += 1                           # busy, as the agent counts it (ShimSupervisor.live)
    finally:
        s.close()
print("sandbox directories on the host:", len(dirs), "with an owner process answering:", alive)
PY
cat $OUT/consistency.txt
# owner processes in standby (c0429a1) run `sandredu-shim --standby` with no VM yet: counted apart
echo "firecracker processes: $(ps -eo args | grep -c '[f]irecracker --id'), owner processes: $(ps -eo args | grep '[s]andredu.cmd.shim' | grep -vc -- '--standby'), with --standby (some of them handed a sandbox): $(ps -eo args | grep '[s]andredu.cmd.shim' | grep -c -- '--standby')"
echo "done $(date -u +%T)"

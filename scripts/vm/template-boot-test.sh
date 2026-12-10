#!/usr/bin/env bash
# Runs INSIDE the test VM (docs/template-boot-test.md): the docker and desktop-browser templates booted as microVMs,
# through the API, on the code deployed there. Each run makes one template from the root filesystem built on the PC,
# with ubuntu-node's kernel and the scratch disk the agent makes for Glance templates (local_path, so no Glance copy
# and no second copy on the agent: the VM's disk is small), runs tools/check_template_boot.py on a sandbox of it
# (docker with its egress closed) and deletes the template:
#   docker            2 vCPUs, 2048 MiB, 10 GiB, warm-up docker-start, no warm VMs: a cold create (the template's
#                     boot, its warm-up and snapshot, then a sandbox restored from that snapshot)
#   docker-boothook   1 vCPU, 1024 MiB, 10 GiB, NO warm-up, no warm VMs: only the boot hook can start Docker
#   docker-warm       as docker, with 1 warm VM per host (as a cloud runs it): the create claims a warm VM, in which
#                     the agent ran the warm-up again before the claim ([agent] prefault)
#   desktop, desktop-boothook, desktop-warm: the same for desktop-browser (4 GiB)
# The snapshots the agent built stay until its reconcile prunes those of deleted templates (operator guide, 4).
#
# Each run's snapshot (as large as its memory) stays on the VM's disk for 10 minutes after its template is deleted:
# the default runs fit the test VM's disk (the cold ones, "docker" and "desktop", are there to be named).
# Usage: [TAG=e] [RUNS="docker-boothook desktop-boothook docker-warm desktop-warm"] \
#        template-boot-test.sh <input dir> [output dir]
#   <input dir>: docker.rootfs.ext4 and desktop-browser.rootfs.ext4 (moved under $BT the first time),
#   tools/check_template_boot.py and templates/desktop-browser/tools/rfb_probe.py (as in the repository)
#   TAG: the templates' names end in it (a rerun takes another: deleted templates keep their names)
set -u
IN="${1:?usage: template-boot-test.sh <input dir> [output dir]}"
OUT="${2:-/home/sandredu/m-template-boot}"
TAG="${TAG:-e}"
RUNS="${RUNS:-docker-boothook desktop-boothook docker-warm desktop-warm}"
KVENV=/opt/kolla-venv; PY=/opt/sandredu/bin/python3
BT=/var/lib/sandredu/boot-test-e
KERNEL_IMAGE=ca83a393-c44c-46e8-8cfd-454f1796f0e2          # ubuntu-node-v2's kernel_image_id in this VM
step() { echo "== $* $(date -u +%T)"; }
mkdir -p "$OUT"
source "$KVENV/bin/activate" && export OS_CLOUD=kolla-admin
export PYTHONPATH=~/sandredu-src

step deployed: "$(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)"
step "0. sandboxes left by an earlier run of the checks (their names), deleted"
"$PY" - <<'EOF'
import openstack
from sandredu.client import Client
c = Client(openstack.connect(cloud="kolla-admin").session)
for s in c.sandbox_list(all_projects=True):
    if (s.get("name") or "").startswith("template-boot-check-"):
        c.sandbox_delete(s["id"])
        print("deleted", s["id"], s.get("name"), s.get("status"))
EOF

step "1. the template files under $BT"
for name in docker desktop-browser; do
    d="$BT/$name"
    sudo install -d -m 0755 "$d"
    if [ -f "$IN/$name.rootfs.ext4" ]; then
        sudo mv -f "$IN/$name.rootfs.ext4" "$d/rootfs.ext4"
    fi
    sudo chown root:root "$d/rootfs.ext4"; sudo chmod 0644 "$d/rootfs.ext4"
    # readable by the jailer's user: the agent's own copy of a Glance image is 0640 with the jailer's group, so a
    # plain cp of it (mode kept, group root) is refused to Firecracker ("kernel file cannot be opened", 1st run)
    sudo install -m 0644 -o root -g root "/var/lib/sandredu/images/$KERNEL_IMAGE/vmlinux" "$d/vmlinux"
    [ -f "$d/scratch.ext4" ] || sudo mkfs.ext4 -q -F -L sandredu-scratch "$d/scratch.ext4" 4096M
    sudo sha256sum "$d/rootfs.ext4" "$d/vmlinux"
done
df -h / | tail -1

# template <run>: make the run's template; prints its name
template() {
    "$PY" - "$BT" "$TAG" "$1" <<'EOF'
import sys, time
import openstack
from sandredu.client import Client
bt, tag, run = sys.argv[1:4]
c = Client(openstack.connect(cloud="kolla-admin").session)
kind = run.split("-")[0]
files = "docker" if kind == "docker" else "desktop-browser"
warmup = None if run.endswith("-boothook") else [[f"/usr/local/bin/{kind}-start"]]
vcpus, mem = (1, 1024) if run.endswith("-boothook") else (2, 2048)
disk = 10 if kind == "docker" else 4
warm = 1 if run.endswith("-warm") else 0
name = f"{run.replace(kind, kind + '-' + tag, 1)}"
t = c.template_create(name=name, local_path=f"{bt}/{files}", vcpus=vcpus, memory_mb=mem, disk_gb=disk, warmup=warmup,
                      extra={"warm": warm})
print(f"template {name} {t['id']} {vcpus} vCPUs {mem} MiB {disk} GiB warm-up {warmup} warm {warm}", file=sys.stderr)
if warm:
    # a warm VM of it on the host: built (the template's boot, warm-up, snapshot), restored, the warm-up run again in
    # it, paused; then the create claims it
    key, t0 = f"{t['id']}:{vcpus}c{mem}m", time.monotonic()
    while time.monotonic() - t0 < 600:
        hosts = c.host_list()
        if any((h.get("warm") or {}).get(key, 0) >= 1 for h in hosts):
            print(f"warm VM ready after {time.monotonic() - t0:.1f} s", file=sys.stderr)
            break
        time.sleep(2)
    else:
        print("no warm VM within 600 s", file=sys.stderr)
print(name)
EOF
}

delete_template() {
    "$PY" - "$1" <<'EOF'
import sys
import openstack
from sandredu.client import Client
c = Client(openstack.connect(cloud="kolla-admin").session)
for t in c.template_list():
    if t["name"] == sys.argv[1]:
        c.template_delete(t["id"])
        print("deleted template", t["name"], t["id"])
EOF
}

step "2. runs: $RUNS"
cd "$IN/tools" || exit 1
for run in $RUNS; do
    step "run $run"
    name=$(template "$run") || { echo "no template for $run"; continue; }
    kind=${run%%-*}
    args=(--kind "$kind" --template "$name")
    case $run in
        *-boothook) args+=(--vcpus 1 --memory-mb 1024 --boot-hook-only) ;;
        *) args+=(--vcpus 2 --memory-mb 2048) ;;
    esac
    read -r -a extra <<<"${EXTRA_ARGS:-}"                   # e.g. EXTRA_ARGS=--page-cache-ab for the desktop
    timeout 1200 "$PY" check_template_boot.py --out "$OUT" "${args[@]}" "${extra[@]}" >"$OUT/$name.json"
    echo "exit $?"
    "$PY" -c "import json,sys; d=json.load(open(sys.argv[1])); print('ok', d['ok'], 'path', d['info']['path'], \
d['times']); [print('  FAIL', k, v) for k, v in d['checks'].items() if not v.get('ok')]" "$OUT/$name.json"
    delete_template "$name"
done

step "3. what is left"
"$PY" - <<'EOF'
import openstack
from sandredu.client import Client
c = Client(openstack.connect(cloud="kolla-admin").session)
left = [s for s in c.sandbox_list(all_projects=True) if (s.get("name") or "").startswith("template-boot-check-")]
print(len(left), "check sandboxes left;", [t["name"] for t in c.template_list()], "templates")
EOF
df -h / | tail -1
step "done"

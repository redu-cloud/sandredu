#!/usr/bin/env bash
# Runs INSIDE the VM after measure-2025.1-fixed.sh, on 2025.1: warm 100 runs on a quiet host (--wait-settled), a
# rootfs v4 with the guest agent that reads files in parts and its live check (issue #12), then the soak.
# Usage: after-fixed-2025.1.sh [soak hours]
set -u
H="${1:-8}"
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts && source /opt/kolla-venv-2025.1/bin/activate && export OS_CLOUD=kolla-admin
O=/opt/sandredu/bin/openstack
OUT=/home/sandredu/m2025.1-fixed; mkdir -p $OUT
step fc 100 settled
timeout 1800 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 100 --wait-settled --out $OUT/fc_100_settled.json | tail -14
step ch 100 settled
timeout 1800 python3 measure_first_command.py --template ubuntu-node-ch --iterations 100 --wait-settled --out $OUT/ch_100_settled.json | tail -14
step rootfs v4
bash rootfs-swap-guest.sh /home/sandredu/template/rootfs-v3.ext4 v4 ~/sandredu-scripts/sandredu-guest-v4 /opt/kolla-venv-2025.1
step client with ranged reads
# from a copy: building as root in ~/sandredu-src leaves root-owned files that break the next sync
SRCCOPY=$(mktemp -d /tmp/sandredu-src-XXXX); cp -a ~/sandredu-src/. "$SRCCOPY/"
sudo env PBR_VERSION=0.1.0 /opt/sandredu/bin/pip install -q --no-deps --force-reinstall "$SRCCOPY" && echo installed
sudo rm -rf "$SRCCOPY"
step template v4
R4=$($O image show sandredu-ubuntu-node-rootfs-v4 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
$O sandbox template show ubuntu-node-v4 >/dev/null 2>&1 || $O sandbox template create ubuntu-node-v4 --rootfs $R4 --kernel $K --warmup "node -v" --warm 1 --public -f value -c id
step ranges
timeout 600 /opt/sandredu/bin/python3 check_file_ranges.py --template ubuntu-node-v4 --mib 20
$O sandbox template delete ubuntu-node-v4
step soak $H h
bash soak-run.sh "$H" /opt/kolla-venv-2025.1 2
step all done

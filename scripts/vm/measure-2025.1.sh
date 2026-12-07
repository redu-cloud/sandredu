#!/usr/bin/env bash
# Runs INSIDE the VM on the 2025.1 deployment: the same measurement set as the 2026.2 final set (RUNLOG 08:10 to 08:38).
set -u
cd ~/sandredu-scripts && source /opt/kolla-venv-2025.1/bin/activate && export OS_CLOUD=kolla-admin
O=/opt/sandredu/bin/openstack
OUT=/home/sandredu/m2025.1; mkdir -p $OUT
R=$($O image show sandredu-ubuntu-node-rootfs-v2 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
echo "== templates $(date -u +%T)"
$O sandbox template show ubuntu-node-v2 >/dev/null 2>&1 || $O sandbox template create ubuntu-node-v2 --rootfs $R --kernel $K --warmup "node -v" --warm 2 --public -f value -c id
$O sandbox template show ubuntu-node-ch >/dev/null 2>&1 || $O sandbox template create ubuntu-node-ch --engine cloud-hypervisor --rootfs $R --kernel $K --warmup "node -v" --warm 2 --public -f value -c id
echo "== fc 100 $(date -u +%T)"; timeout 1500 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 100 --wait-warm --out $OUT/fc_100.json | tail -14
echo "== ch 100 $(date -u +%T)"; timeout 1500 python3 measure_first_command.py --template ubuntu-node-ch --iterations 100 --wait-warm --out $OUT/ch_100.json | tail -14
echo "== exec $(date -u +%T)"
timeout 600 python3 measure_exec.py --template ubuntu-node-v2 --iterations 200 --command true --out $OUT/exec_fc.json | tail -2
timeout 600 python3 measure_exec.py --template ubuntu-node-ch --iterations 200 --command true --out $OUT/exec_ch.json | tail -2
echo "== cold 10 $(date -u +%T)"
$O sandbox template create cold-2025 --rootfs $R --kernel $K --warmup "node -v" --warm 0 --public -f value -c id
timeout 900 python3 measure_first_command.py --template cold-2025 --iterations 10 --out $OUT/cold_10.json | tail -14
$O sandbox template delete cold-2025
echo "== burst 10x5 $(date -u +%T)"
$O sandbox template create burst-2025 --rootfs $R --kernel $K --warmup "node -v" --warm 10 --public -f value -c id
timeout 1500 python3 measure_first_command.py --template burst-2025 --iterations 5 --burst 10 --out $OUT/burst_10x5.json | tail -14
$O sandbox template delete burst-2025
echo "== isolation $(date -u +%T)"; timeout 300 python3 check_sandbox_isolation.py --template ubuntu-node-v2 | tail -1
echo "== done $(date -u +%T)"

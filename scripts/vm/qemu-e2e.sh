#!/usr/bin/env bash
# Runs INSIDE the VM with nested virtualization off (scripts/vm-nested.sh off on the host, before the VM starts): the
# qemu engine end to end where there is no KVM, as on VirtualBox VMs (2026-11-12).
#   no-kvm   what shows this VM has no KVM: the CPU's svm/vmx flag, /dev/kvm, kvm_amd or kvm_intel refusing to load,
#            the kernel's messages. Fails when KVM is there.
#   switch   the engines set to ["qemu"] in /etc/kolla/globals.d/sandredu.yml (the file before is kept), the agent's
#            image built again (QEMU from Ubuntu's packages; the new packages, versions, sha256 and archive recorded),
#            the role installed again, deploy
#   packages the new packages of the agent's image with version, sha256 and archive (part of switch; alone, again)
#   run      in the containers: no /dev/kvm, QEMU's -accel kvm refused, vhost_vsock loaded; then a template on the
#            qemu engine (the same rootfs and kernel as ubuntu-node-v2), check_engine_e2e.py,
#            check_egress_local.py, isolation, create to first command (warm and cold) and exec latency
#   restore  the qemu template deleted, /etc/kolla/globals.d/sandredu.yml as it was before switch; deploy it after
#            nested virtualization is back on (host: vm-stop.sh, vm-nested.sh on, vm-create.sh; here: sandredu-deploy.sh
#            deploy)
#   compare  then Firecracker the same way on the same code, rootfs and kernel: warm, exec, cold, end to end
# Usage: qemu-e2e.sh <phase>...   output in $OUT (default /home/sandredu/m-qemu)
set -u
OUT="${OUT:-/home/sandredu/m-qemu}"; mkdir -p "$OUT"
V=/opt/kolla-venv
G=/etc/kolla/globals.d/sandredu.yml
IMG=quay.io/openstack.kolla/sandredu-agent:2026.2-ubuntu-noble
NEW=localhost/sandredu/sandredu-agent:dev
O=/opt/sandredu/bin/openstack
PY=/opt/sandredu/bin/python3
step() { echo "== $* $(date -u +%T)"; }
cd ~/sandredu-scripts

do_no_kvm() {
  local mod=kvm_intel
  grep -q AuthenticAMD /proc/cpuinfo && mod=kvm_amd
  {
    echo "time: $(date -u +%FT%TZ)"
    echo "vendor:$(grep -m1 vendor_id /proc/cpuinfo | cut -d: -f2-); virt (this VM on its host): $(systemd-detect-virt --vm)"
    echo "cpus with svm or vmx: $(grep -c -w 'svm\|vmx' /proc/cpuinfo) of $(grep -c ^processor /proc/cpuinfo)"
    echo "modprobe $mod: $(sudo modprobe $mod 2>&1 && echo loaded)"
    echo "kvm modules: $(lsmod | awk '$1 ~ /^kvm/ {print $1}' | xargs echo)"
    echo "/dev/kvm: $(ls -l /dev/kvm 2>&1)"
    echo "kernel: $(sudo dmesg | grep -i -E 'kvm|svm|vmx' | tail -3 | tr '\n' ' ')"
  } | tee "$OUT/no-kvm.txt"
  [ ! -e /dev/kvm ] && ! grep -q -w 'svm\|vmx' /proc/cpuinfo
}

do_packages() {
  # each new package's sha256 and archive, from apt's signed indexes in a throwaway container of the new image;
  # apt-cache reads stdin, so it gets /dev/null (without, every other package was skipped)
  cat > "$OUT/.pkg-sha.sh" <<'PKG_SHA_END'
apt-get update -qq >/dev/null 2>&1 || echo "apt-get update failed" >&2
while read -r p v; do
  sha=$(apt-cache show "$p=$v" </dev/null 2>/dev/null | awk '/^SHA256:/ {print $2; exit}')
  src=$(apt-cache madison "$p" </dev/null 2>/dev/null | awk -F'|' -v v="$v" '{gsub(/ /, "", $2)} $2 == v {gsub(/^ +| +$/, "", $3); print $3; exit}')
  echo "$p $v ${sha:-?} ${src:-?}"
done < /out/agent-packages-new.txt
PKG_SHA_END
  sudo podman run --rm --user root --entrypoint bash -v "$OUT:/out" "$NEW" /out/.pkg-sha.sh \
    > "$OUT/agent-packages-new-sha256.txt"
  echo "new packages: $(wc -l < "$OUT/agent-packages-new.txt"), with sha256: $(grep -c -v ' ? ' "$OUT/agent-packages-new-sha256.txt");" \
    "$(grep '^qemu-system-x86 ' "$OUT/agent-packages-new-sha256.txt")"
}

do_switch() {
  step engines to qemu
  [ -f "$G.before-qemu" ] || cp "$G" "$G.before-qemu"
  sed -i 's/^sandredu_engines: .*/sandredu_engines: ["qemu"]/' "$G"
  grep '^sandredu_engines' "$G"
  sudo podman exec sandredu_agent dpkg-query -W -f '${Package} ${Version}\n' | sort > "$OUT/agent-packages-before.txt"
  step the agent image with QEMU
  sudo podman untag "$IMG" 2>/dev/null || true             # --skip-existing would keep the old one
  bash sandredu-deploy.sh images role || return 1
  sudo podman run --rm --entrypoint dpkg-query "$NEW" -W -f '${Package} ${Version}\n' | sort \
    > "$OUT/agent-packages-after.txt"
  comm -13 "$OUT/agent-packages-before.txt" "$OUT/agent-packages-after.txt" > "$OUT/agent-packages-new.txt"
  do_packages
  sudo podman images --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' | grep sandredu-agent
  step deploy
  bash sandredu-deploy.sh deploy || return 1
}

do_run() {
  [ ! -e /dev/kvm ] || { echo "REFUSED: /dev/kvm exists in this VM"; return 1; }
  source "$V/bin/activate"; export OS_CLOUD=kolla-admin
  step in the containers
  {
    echo "deployed: $(cat /opt/stack/sandredu/DEPLOYED_COMMIT 2>/dev/null || echo unknown)"
    for c in sandredu_agent sandredu_vmm; do
      echo "$c /dev/kvm: $(sudo podman exec $c ls -l /dev/kvm 2>&1)"
      echo "$c /dev/vhost-vsock: $(sudo podman exec $c ls -l /dev/vhost-vsock 2>&1)"
      echo "$c qemu: $(sudo podman exec $c qemu-system-x86_64 --version 2>&1 | head -1)"
    done
    # without KVM this fails at once; with it, QEMU would wait and timeout would end it (exit 124)
    kvm_out=$(sudo podman exec sandredu_vmm timeout 10 qemu-system-x86_64 -machine none -accel kvm -nographic \
      -nodefaults 2>&1); kvm_rc=$?
    echo "qemu -accel kvm in sandredu_vmm: exit $kvm_rc: $(echo "$kvm_out" | head -2 | tr '\n' ' ')"
    echo "vhost_vsock: $(lsmod | awk '$1 == "vhost_vsock" {print "loaded"}'), persisted: $(cat /etc/modules-load.d/vhost_vsock.conf 2>&1)"
    echo "agent configuration: $(sudo podman exec sandredu_agent grep '^engines' /etc/sandredu/sandredu.conf);" \
      "$(sudo podman exec sandredu_agent sed -n '/^\[qemu\]/,/^$/p' /etc/sandredu/sandredu.conf | tr '\n' ' ')"
  } | tee "$OUT/no-kvm-containers.txt"
  local R K
  R=$($O image show sandredu-ubuntu-node-rootfs-v2 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
  step template ubuntu-node-qemu
  $O sandbox template show ubuntu-node-qemu >/dev/null 2>&1 || $O sandbox template create ubuntu-node-qemu \
    --engine qemu --rootfs "$R" --kernel "$K" --warmup "node -v" --warm 2 --public -f value -c id
  timeout 600 python3 measure_first_command.py --template ubuntu-node-qemu --iterations 1 --wait-warm \
    --out "$OUT/qemu_first.json" | tail -2                       # waits for the template's build; left out
  step end to end
  timeout 900 $PY check_engine_e2e.py --template ubuntu-node-qemu | tee "$OUT/e2e.json"
  step link-local refused
  timeout 300 $PY check_egress_local.py --template ubuntu-node-qemu | tee "$OUT/egress-local.json"
  step isolation
  timeout 300 python3 check_sandbox_isolation.py --template ubuntu-node-qemu | tail -1 | tee "$OUT/isolation.txt"
  step warm create to first command, 20, quiet host
  timeout 1800 python3 measure_first_command.py --template ubuntu-node-qemu --iterations 20 --wait-settled \
    --out "$OUT/qemu_20_settled.json" | tail -3
  step exec, 100
  timeout 900 python3 measure_exec.py --template ubuntu-node-qemu --iterations 100 --command true \
    --out "$OUT/exec_qemu.json" | tail -2
  step cold, 1 then 5
  $O sandbox template create qemu-cold --engine qemu --rootfs "$R" --kernel "$K" --warmup "node -v" --warm 0 \
    --public -f value -c id
  timeout 600 python3 measure_first_command.py --template qemu-cold --iterations 1 --out "$OUT/cold_first.json" \
    | tail -2                                                    # builds the template; left out
  timeout 900 python3 measure_first_command.py --template qemu-cold --iterations 5 --out "$OUT/cold_5.json" | tail -3
  $O sandbox template delete qemu-cold
  { top -bn1 | head -15 | tail -9; free -m; } > "$OUT/host.txt"
  step run done
}

do_compare() {
  # Firecracker the same way, on the same code, rootfs and kernel, once KVM is back (after restore and deploy)
  [ -e /dev/kvm ] || { echo "REFUSED: no /dev/kvm here (turn nested virtualization back on first)"; return 1; }
  source "$V/bin/activate"; export OS_CLOUD=kolla-admin
  local R K
  R=$($O image show sandredu-ubuntu-node-rootfs-v2 -f value -c id); K=$($O image show sandredu-vmlinux-6.18 -f value -c id)
  step firecracker: warm create to first command, 20, quiet host
  timeout 1800 python3 measure_first_command.py --template ubuntu-node-v2 --iterations 20 --wait-settled \
    --out "$OUT/fc_20_settled.json" | tail -3
  step firecracker: exec, 100
  timeout 900 python3 measure_exec.py --template ubuntu-node-v2 --iterations 100 --command true \
    --out "$OUT/exec_fc.json" | tail -2
  step firecracker: cold, 1 then 5
  $O sandbox template create fc-cold --rootfs "$R" --kernel "$K" --warmup "node -v" --warm 0 --public -f value -c id
  timeout 600 python3 measure_first_command.py --template fc-cold --iterations 1 --out "$OUT/fc_cold_first.json" \
    | tail -2
  timeout 900 python3 measure_first_command.py --template fc-cold --iterations 5 --out "$OUT/fc_cold_5.json" | tail -3
  $O sandbox template delete fc-cold
  step firecracker: end to end, link-local refused
  timeout 900 $PY check_engine_e2e.py --template ubuntu-node-v2 | tee "$OUT/fc_e2e.json"
  timeout 300 $PY check_egress_local.py --template ubuntu-node-v2 | tee "$OUT/fc_egress-local.json"
  step compare done
}

do_restore() {
  [ -f "$G.before-qemu" ] || { echo "no $G.before-qemu"; return 1; }
  # no template left that only the qemu engine serves: its warm VMs would fail to place, again and again
  source "$V/bin/activate"; export OS_CLOUD=kolla-admin
  $O sandbox template show ubuntu-node-qemu >/dev/null 2>&1 && $O sandbox template delete ubuntu-node-qemu
  cp "$G.before-qemu" "$G" && rm "$G.before-qemu"
  grep '^sandredu_engines' "$G"
}

for p in "$@"; do
  case "$p" in
    no-kvm) do_no_kvm || { echo "KVM is here: stop"; exit 1; } ;;
    switch) do_switch || exit 1 ;;
    packages) do_packages || exit 1 ;;
    run) do_run || exit 1 ;;
    compare) do_compare || exit 1 ;;
    restore) do_restore || exit 1 ;;
    *) echo "unknown phase $p (no-kvm switch packages run restore compare)"; exit 2 ;;
  esac
done

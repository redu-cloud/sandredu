#!/usr/bin/env bash
# Three libvirt VMs on this PC for the three-node test with KVM hidden from all
# three (the CPU's svm/vmx disabled, as scripts/vm-nested.sh does for sandredu-aio), so sandboxes run on the qemu
# engine and Nova uses virt type qemu, as on VirtualBox VMs without nested virtualization.
#
# Names: sandredu-3n-1 to -3 (domains), sandredu-3n-<i>.qcow2 (thin, on the Ubuntu 24.04 base sandredu-aio uses)
# and sandredu-3n-<i>-seed.iso in the pool sandredu-images. Network: libvirt's `default` (its settings unchanged),
# fixed addresses set by cloud-init, recorded in .vm/3n-<i>-ip. The SSH key is .vm/id_ed25519 (sandredu-aio's).
#
# Memory the guests free goes back to the host (virtio-balloon free page reporting), and each guest has a 2 GiB swap
# file of its own for peaks (an image build, a deploy).
# Limits it enforces (the run's rules and the task of 2026-11-13): before a VM starts, MemAvailable minus its RAM
# stays at or above 4 GiB (mem-watchdog.sh acts at 3 GiB); at most 8 GiB and 4 vCPUs per VM and 8 vCPUs over the
# running sandredu-3n VMs; at least 40 GB free disk; a watchdog for that VM already running (`watchdog <i>`).
#
# Usage: vms.sh watchdog <i>                 start mem-watchdog.sh for sandredu-3n-<i> (log .vm/watchdog-3n-<i>.log)
#        vms.sh create <i> <ram_mb> <vcpus> <ip>   define and start the VM (refuses when a limit would break)
#        vms.sh start <i> | stop <i> | status | disk | ssh <i> [command...] | ip <i>
set -euo pipefail
cd "$(dirname "$0")/../.."
CONN="qemu:///system"
POOL="sandredu-images"
BASE_VOL="sandredu-noble-base.qcow2"
DISK_GB="${DISK_GB:-60}"
GW="192.168.122.1"                      # libvirt's default network
MIN_LEFT_KB=$((4 * 1024 * 1024))

name() { echo "sandredu-3n-$1"; }
avail_kb() { awk '/^MemAvailable:/ {print $2}' /proc/meminfo; }
flag() { grep -m1 -o -w 'svm\|vmx' /proc/cpuinfo; }
watchdog_pid() { pgrep -f "mem-watchdog.sh $(name "$1")\$" | head -1 || true; }
running_vcpus() {
  local n=0 d
  for d in $(virsh -c "$CONN" list --name | grep '^sandredu-3n-' || true); do
    n=$((n + $(virsh -c "$CONN" dominfo "$d" | awk '/^CPU\(s\):/ {print $2}')))
  done
  echo $n
}
check_start() {   # $1 index, $2 RAM in MiB of the VM about to start
  local a want
  a=$(avail_kb); want=$(( $2 * 1024 ))
  echo "host MemAvailable $((a / 1024)) MiB; this VM $2 MiB; left $(((a - want) / 1024)) MiB (floor 4096)"
  [ $((a - want)) -ge $MIN_LEFT_KB ] || { echo "REFUSED: MemAvailable minus the VM's RAM would be under 4 GiB"; exit 2; }
  [ -n "$(watchdog_pid "$1")" ] || { echo "REFUSED: no watchdog for $(name "$1") (vms.sh watchdog $1)"; exit 2; }
  local free_gb; free_gb=$(df -BG --output=avail /home | tail -1 | tr -dc 0-9)
  [ "$free_gb" -ge 40 ] || { echo "REFUSED: under 40 GB free on the host"; exit 2; }
}

case "${1:-status}" in
  watchdog)
    i=$2; [ -z "$(watchdog_pid "$i")" ] || { echo "watchdog for $(name "$i") runs: $(watchdog_pid "$i")"; exit 0; }
    mkdir -p .vm
    # the extra argument only names the instance in the process list (the script reads VM from the environment)
    VM="$(name "$i")" nohup bash scripts/mem-watchdog.sh "$(name "$i")" >> ".vm/watchdog-3n-$i.log" 2>&1 < /dev/null &
    sleep 1; echo "watchdog for $(name "$i"): pid $(watchdog_pid "$i")"; tail -1 ".vm/watchdog-3n-$i.log" ;;
  create)
    i=$2; ram=$3; vcpus=$4; ip=$5; vm=$(name "$i")
    [ "$ram" -le 8192 ] || { echo "RAM over the 8 GiB cap"; exit 1; }
    [ "$vcpus" -le 4 ] || { echo "vCPUs over the cap of 4"; exit 1; }
    [ $(( $(running_vcpus) + vcpus )) -le 8 ] || { echo "REFUSED: over 8 vCPUs for the running sandredu-3n VMs"; exit 2; }
    ! virsh -c "$CONN" dominfo "$vm" >/dev/null 2>&1 || { echo "$vm exists: vms.sh start $i"; exit 1; }
    check_start "$i" "$ram"
    [ -f .vm/id_ed25519 ] || { echo "no .vm/id_ed25519"; exit 1; }
    host="3n-$i"
    seed=".vm/seed-3n-$i"; rm -rf "$seed"; mkdir -p "$seed"
    printf 'instance-id: %s-1\nlocal-hostname: %s\n' "$vm" "$host" > "$seed/meta-data"
    # hostname, FQDN and node name the same short name: Kolla names the OVN chassis after the FQDN and Nova's
    # hypervisor after the node name, and sandredu must match both (the runbook's step 2)
    cat > "$seed/user-data" <<UDEOF
#cloud-config
hostname: $host
fqdn: $host
prefer_fqdn_over_hostname: false
manage_etc_hosts: false
users:
  - name: sandredu
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
      - $(cat .vm/id_ed25519.pub)
ssh_pwauth: false
disable_root: true
growpart:
  mode: auto
  devices: ['/']
resize_rootfs: true
swap:
  filename: /swapfile
  size: 2147483648
runcmd:
  - [ sh, -c, 'echo "$ip $host" >> /etc/hosts; date -u +%Y-%m-%dT%H:%M:%SZ > /var/lib/cloud/sandredu-ready' ]
UDEOF
    cat > "$seed/network-config" <<NCEOF
version: 2
ethernets:
  primary:
    match:
      name: "en*"
    dhcp4: false
    addresses: [$ip/24]
    routes:
      - to: default
        via: $GW
    nameservers:
      addresses: [$GW]
NCEOF
    xorriso -as mkisofs -quiet -output "$seed.iso" -volid cidata -joliet -rock \
      "$seed/user-data" "$seed/meta-data" "$seed/network-config"
    virsh -c "$CONN" pool-refresh "$POOL" >/dev/null
    virsh -c "$CONN" vol-info --pool "$POOL" "$BASE_VOL" >/dev/null
    virsh -c "$CONN" vol-create-as "$POOL" "$vm.qcow2" "${DISK_GB}G" --format qcow2 \
      --backing-vol "$BASE_VOL" --backing-vol-format qcow2
    virsh -c "$CONN" vol-create-as "$POOL" "$vm-seed.iso" "$(stat -c %s "$seed.iso")" --format raw
    virsh -c "$CONN" vol-upload --pool "$POOL" "$vm-seed.iso" "$seed.iso"
    echo "$ip" > ".vm/3n-$i-ip"
    # defined with the virtualization extension disabled, started only after: the guest never sees it
    virt-install --connect "$CONN" --name "$vm" --memory "$ram" --vcpus "$vcpus" \
      --cpu "host-passthrough,disable=$(flag)" --osinfo ubuntu24.04 --import \
      --disk "vol=$POOL/$vm.qcow2,bus=virtio,cache=none,discard=unmap" \
      --disk "vol=$POOL/$vm-seed.iso,device=cdrom" \
      --network network=default,model=virtio \
      --memballoon model=virtio,freePageReporting=on \
      --graphics none --console pty,target_type=serial --noautoconsole --noreboot --print-xml > ".vm/$vm.xml"
    grep -q "<feature policy=\"disable\" name=\"$(flag)\"/>\|<feature policy='disable' name='$(flag)'/>" ".vm/$vm.xml" \
      || { echo "the domain XML does not disable $(flag)"; exit 1; }
    virsh -c "$CONN" define ".vm/$vm.xml" >/dev/null
    virsh -c "$CONN" start "$vm"
    virsh -c "$CONN" dominfo "$vm" | grep -E "^(Name|State|CPU\(s\)|Max memory)" ;;
  start)
    i=$2; vm=$(name "$i")
    ram=$(( $(virsh -c "$CONN" dominfo "$vm" | awk '/^Max memory:/ {print $3}') / 1024 ))
    vc=$(virsh -c "$CONN" dominfo "$vm" | awk '/^CPU\(s\):/ {print $2}')
    [ $(( $(running_vcpus) + vc )) -le 8 ] || { echo "REFUSED: over 8 vCPUs for the running sandredu-3n VMs"; exit 2; }
    check_start "$i" "$ram"
    virsh -c "$CONN" start "$vm" ;;
  stop)
    virsh -c "$CONN" shutdown "$(name "$2")" ;;
  status)
    virsh -c "$CONN" list --all | grep -E 'sandredu-3n|Name' || true
    for i in 1 2 3; do echo "$(name $i): watchdog $(watchdog_pid $i)"; done
    echo "host MemAvailable $(( $(avail_kb) / 1024 )) MiB; running sandredu-3n vCPUs $(running_vcpus)" ;;
  disk)
    for i in 1 2 3; do
      f=$(virsh -c "$CONN" vol-path --pool "$POOL" "$(name $i).qcow2" 2>/dev/null) || continue
      echo "$(name $i).qcow2: $(virsh -c "$CONN" vol-info --pool "$POOL" "$(name $i).qcow2" | awk '/^Allocation:/ {print $2, $3}') allocated"
    done ;;
  ip)
    cat ".vm/3n-$2-ip" ;;
  ssh)
    i=$2; shift 2
    exec ssh -i .vm/id_ed25519 -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=accept-new \
      -o UserKnownHostsFile=.vm/known_hosts_3n -o ConnectTimeout=10 -o ServerAliveInterval=30 \
      "sandredu@$(cat ".vm/3n-$i-ip")" "$@" ;;
  *)
    sed -n '2,17p' "$0"; exit 1 ;;
esac

#!/usr/bin/env bash
# Runs INSIDE the VM (sudo). Checks what [agent] park_pool_ports relies on, on a bridge of its own (br-sbtest, not
# br-int, no OVN): an OVS internal port moved from one network namespace to another, neither of them the host's,
# raises no network device event in the host's namespace (what Nova's libvirt reacts to, issue #19), keeps its
# datapath port and still forwards. Prints the device events seen in the host's namespace, the port's ofport before
# and after, and pings. Removes everything it made.
# Usage: park-check.sh
set -u
OVS="sudo podman exec openvswitch_vswitchd ovs-vsctl"
step() { echo "== $* $(date -u +%T)"; }
cleanup() {
  $OVS --if-exists del-br br-sbtest > /dev/null 2>&1
  for n in sbtest-a sbtest-b sbtest-c sbtest-park; do sudo ip netns del $n 2> /dev/null; done
}
cleanup
step make: bridge, two internal ports, namespaces a, b and park
$OVS add-br br-sbtest -- add-port br-sbtest pt1 -- set Interface pt1 type=internal \
  -- add-port br-sbtest pt2 -- set Interface pt2 type=internal
for n in sbtest-a sbtest-b sbtest-c sbtest-park; do sudo ip netns add $n; done
sudo ip link set pt1 netns sbtest-a
sudo ip link set pt2 netns sbtest-b
sudo ip -n sbtest-a addr add 10.199.0.1/24 dev pt1; sudo ip -n sbtest-a link set pt1 up
sudo ip -n sbtest-b addr add 10.199.0.2/24 dev pt2; sudo ip -n sbtest-b link set pt2 up
echo "pt1 ofport $($OVS get Interface pt1 ofport)"
sudo ip netns exec sbtest-a ping -c 2 -W 1 10.199.0.2 | tail -2
step watch the host namespace while pt1 goes a, park, c
sudo timeout 8 udevadm monitor --kernel --subsystem-match=net > /tmp/park-check-udev.txt 2>&1 &
sleep 1
# what _park does: down, flush, move to the parking namespace
sudo ip -n sbtest-a link set pt1 down; sudo ip -n sbtest-a addr flush dev pt1
sudo ip -n sbtest-a link set pt1 netns sbtest-park
sudo ip netns del sbtest-a
# what _unpark does: from the parking namespace into a new sandbox namespace, then configured again
sudo ip -n sbtest-park link set pt1 netns sbtest-c
sudo ip -n sbtest-c addr add 10.199.0.1/24 dev pt1; sudo ip -n sbtest-c link set pt1 up
sleep 6
echo "device events in the host namespace during the moves: $(grep -c '^KERNEL\[' /tmp/park-check-udev.txt)"
grep '^KERNEL\[' /tmp/park-check-udev.txt | head -5
echo "pt1 ofport $($OVS get Interface pt1 ofport), error: $($OVS get Interface pt1 error 2>&1)"
sudo ip netns exec sbtest-c ping -c 2 -W 1 10.199.0.2 | tail -2
step the CSV the agent parses \(NetworkManager._sandredu_ifaces\), from an interface with the external ids the agent sets
$OVS set Interface pt1 external_ids:sandredu=1 external_ids:iface-id=0b6f6a42-5d3e-4a5b-9c1d-2e3f4a5b6c7d \
  external_ids:attached-mac=fa:16:3e:00:00:01 external_ids:iface-status=active external_ids:vm-uuid=parked
$OVS --format=csv --no-headings --columns=name,external_ids find Interface external_ids:sandredu=1 | grep '^pt1,'
step a new port for comparison: made in the host namespace, then moved
sudo timeout 6 udevadm monitor --kernel --subsystem-match=net > /tmp/park-check-udev2.txt 2>&1 &
sleep 1
$OVS add-port br-sbtest pt3 -- set Interface pt3 type=internal
sudo ip netns add sbtest-d; sudo ip link set pt3 netns sbtest-d
sleep 4
echo "device events in the host namespace for a new port: $(grep -c '^KERNEL\[' /tmp/park-check-udev2.txt)"
sudo ip netns del sbtest-d
rm -f /tmp/park-check-udev.txt /tmp/park-check-udev2.txt
cleanup
step done

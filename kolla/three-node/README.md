# Three-PC test configuration

Files for the three-PC test (its runbook is kept privately): OpenStack 2025.1 with
Kolla-Ansible on three small PCs, all three in control, network and compute, then sandredu through its Kolla role.
They reach node 1 inside the sandredu source; the runbook fills in the placeholders there with `sed`.

| File | Goes to | Placeholders |
|---|---|---|
| `hosts.ini.example` | the inventory's host groups, through `make-inventory.sh` | NODE1 to NODE3, 192.0.2.11 to .13 |
| `make-inventory.sh` | run on node 1: the installed Kolla-Ansible's `multinode` with these hosts, Glance on node 1 only | |
| `globals.yml` | `/etc/kolla/globals.yml` on node 1 | VIP_ADDRESS, MGMT_NIC, EXT_NIC |
| `globals.d/sandredu.yml` | `/etc/kolla/globals.d/sandredu.yml` | NODE1_IP, SANDBOX_NETWORK_ID |
| `globals.d/nova-libvirt-nomdevctl.yml.off` | `/etc/kolla/globals.d/nova-libvirt-nomdevctl.yml`, only for issue #19's second churn run | NODE1_IP |
| `template-overrides.j2` | `kolla-build --template-override` on node 1: the nova-libvirt image without `mdevctl` (issue #19) | |
| `registries.conf.d/50-sandredu-test.conf` | `/etc/containers/registries.conf.d/` on all three PCs: node 1's registry without TLS | NODE1_IP |

Placeholder addresses are from 192.0.2.0/24, the range RFC 5737 keeps for documentation, so a file not filled in
fails instead of reaching a real host.

## What differs from redu's 2025.1 globals

Same: Ubuntu, podman, OVN (no distributed floating IPs), HAProxy with keepalived and a VIP, MariaDB, memcached,
RabbitMQ, provider networks, `config_strategy: COPY_ALWAYS`, KVM. Left out because three small PCs cannot carry it,
or it needs disks they do not have: Ceph and every backend on it (Glance, Cinder, Cinder backup, Nova, Gnocchi), so
Glance keeps images on node 1's disk and Nova instance disks stay on each node; Cinder, Octavia, Heat, Horizon,
Ceilometer, Gnocchi, Aodh and Redis. Fewer worker processes (2 per service, 1 RPC worker). No region name, internal
addresses or interface names of redu's are copied: they are placeholders.

## For 2026.2

`openstack_release: "2026.2"` and Kolla-Ansible 23.x; `kolla-ansible prechecks` then asks for `--use-test-images`
when the images come from quay.io (RUNLOG 2026-11-08 00:07); the group_vars layout differs (handled by
`kolla/ansible/install-into-kolla-ansible.sh`); nova-libvirt's `mdevctl` line is at kolla@f1061fd
`docker/nova/nova-libvirt/Dockerfile.j2:52`; the 2025.1 `openstack-base` image needs the one-layer copy before a
podman 4.9 build (`scripts/vm/flatten-image.sh`), 2026.2's does not.

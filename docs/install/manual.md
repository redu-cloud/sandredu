# Install sandredu by hand

This guide installs sandredu on an existing OpenStack cloud without Kolla, the way the OpenStack Installation Guide
installs a service: prerequisites in the database and Keystone, packages, configuration, services, then a check that
it works. It was run end to end on the single-node test cloud of this repository (RUNLOG has the date and the
output); the Kolla path is in [kolla.md](kolla.md).

Placeholders used below: `controller` (the host that runs the API and conductor, and where Keystone, MariaDB and
RabbitMQ are reachable), `SANDREDU_DBPASS`, `SANDREDU_PASS` (the Keystone user), `RABBIT_PASS`, `DATA_PATH_SECRET`.

## What runs where

| Service | Where | Runs as | What it does |
|---|---|---|---|
| `sandredu-api` (uWSGI) | controller | `sandredu` | REST API, Keystone auth, policy, quotas, warm claims |
| `sandredu-conductor` | controller | `sandredu` | warm-set planning through the decision seam, cold builds, Placement allocations, reconciliation |
| `sandredu-agent` | every sandbox host | root | Placement provider, Neutron ports and namespaces, templates and snapshots, the data path |
| `sandredu-vmm` | every sandbox host | root | parent of every owner process and VMM on the host (survives agent restarts) |

A sandbox host is usually a Nova compute node: sandredu shares its Placement inventory (no double booking) and its
OVN chassis.

## Requirements

- OpenStack 2026.2 (also checked against 2025.1, see the end of this page) with Keystone, Placement, Neutron with
  ML2/OVN, Glance, RabbitMQ and MariaDB. Nova on the sandbox hosts in the default `shared` capacity mode; a host
  without nova-compute needs `[placement] capacity_mode = dedicated` (not yet run on a host).
- Python 3.10 or newer, and 3.12 or newer on sandbox hosts: the egress proxy and the gateway check enter each
  sandbox's network namespace with `os.setns`, new in Python 3.12 (code: `sandredu/shim/egress.py:239`); the agent
  refuses to start on an older one when sandboxes have networks. These steps use a virtual environment in
  `/opt/sandredu`.
- Sandbox hosts: x86_64; KVM (`/dev/kvm`) for Firecracker and Cloud Hypervisor (the qemu engine runs without it and
  needs the `vhost_vsock` module); cgroup v2 while per-VM cgroup limits are on; Open vSwitch on the host with
  `ovn-controller` (the host is an OVN chassis, as a Nova compute node with ML2/OVN is, named like the agent's
  `[DEFAULT] host`; the agent calls `ovs-vsctl`); and the packages `iproute2`, `nftables`, `e2fsprogs`, `util-linux`.
- A sandbox network with an IPv4 subnet (a sandbox's traffic leaves through its port's IPv4 address).
- The agent checks these when it starts, for the engines and network it is configured with, and refuses to start
  while any is missing: it logs each problem as CRITICAL and exits (code: `sandredu/agent/hostcheck.py`).

## Controller node

### Prerequisites

1. Create the database:

   ```
   mysql -u root -p
   CREATE DATABASE sandredu;
   CREATE USER 'sandredu'@'localhost' IDENTIFIED BY 'SANDREDU_DBPASS';
   CREATE USER 'sandredu'@'%' IDENTIFIED BY 'SANDREDU_DBPASS';
   GRANT ALL PRIVILEGES ON sandredu.* TO 'sandredu'@'localhost';
   GRANT ALL PRIVILEGES ON sandredu.* TO 'sandredu'@'%';
   ```

2. With admin credentials loaded (`. admin-openrc`), create the service user, the service and its endpoints. The
   service type is `sandbox`, the port 9070:

   ```
   openstack user create --domain default --password-prompt sandredu
   openstack role add --project service --user sandredu admin
   openstack service create --name sandredu --description "Agent sandboxes" sandbox
   openstack endpoint create --region RegionOne sandbox public http://controller:9070
   openstack endpoint create --region RegionOne sandbox internal http://controller:9070
   openstack endpoint create --region RegionOne sandbox admin http://controller:9070
   ```

   The `admin` role lets the service user write allocations in Placement and bind ports in Neutron, as Nova's and
   Cyborg's service users do.

3. Quotas use Keystone unified limits. Register the defaults (sandredu refuses creates for a resource that has no
   registered limit, `docs/keystone.md`):

   ```
   openstack registered limit create --service sandredu --region RegionOne --default-limit 20 sandboxes
   openstack registered limit create --service sandredu --region RegionOne --default-limit 40 sandbox_vcpus
   openstack registered limit create --service sandredu --region RegionOne --default-limit 40960 sandbox_memory_mb
   openstack registered limit create --service sandredu --region RegionOne --default-limit 400 sandbox_disk_gb
   ```

   Per-project limits: `openstack limit create --service sandredu --region RegionOne --project <project>
   --resource-limit <n> sandboxes`. Every limit needs the region; a limit without one is invisible to sandredu.

### Install

```
useradd --system --home-dir /var/lib/sandredu --shell /usr/sbin/nologin sandredu
python3 -m venv /opt/sandredu
/opt/sandredu/bin/pip install /path/to/sandredu pyuwsgi
mkdir -p /etc/sandredu /var/log/sandredu
chown sandredu:sandredu /var/log/sandredu
```

`/path/to/sandredu` is a git checkout of this repository (sandredu is not on PyPI); pbr takes the version from git.
From a copy without `.git` (an exported tarball), give the version: `PBR_VERSION=0.2.0 pip install ...`.
`pyuwsgi` provides the `uwsgi` command as a binary wheel; a distribution uWSGI with its Python 3 plugin works too.

### Configure

Start from `etc/sandredu/sandredu.conf.sample` (every option with its help text) or from this minimal
`/etc/sandredu/sandredu.conf`:

```
[DEFAULT]
transport_url = rabbit://openstack:RABBIT_PASS@controller:5672//
log_dir = /var/log/sandredu

[api]
bind_port = 9070
data_path = direct

[data_path]
# the master secret, on the controller only (openssl rand -hex 32); each sandbox host gets its own key derived
# from it with `sandredu-manage data-path host-key <host>` (section "Sandbox host" below)
secret = DATA_PATH_SECRET

[database]
connection = mysql+pymysql://sandredu:SANDREDU_DBPASS@controller/sandredu

[keystone_authtoken]
www_authenticate_uri = http://controller:5000
auth_url = http://controller:5000
memcached_servers = controller:11211
auth_type = password
project_domain_name = Default
user_domain_name = Default
project_name = service
username = sandredu
password = SANDREDU_PASS
service_type = sandbox

[placement]
auth_type = password
auth_url = http://controller:5000
project_domain_name = Default
user_domain_name = Default
project_name = service
username = sandredu
password = SANDREDU_PASS
region_name = RegionOne
valid_interfaces = internal

# [neutron] and [glance]: the same seven credential lines as [placement]
[neutron]
# the sandbox network (made under Sandbox host below), the same as on every sandbox host: the API and the conductor
# give it to every sandbox created without a network_id and to the warm VMs; without it those have no network
# (measured on a manual install, 2026-11-14: only lo in the guest, every pool port DOWN)
sandbox_network_id = <ID of the sandbox network>

[quota]
driver = unified_limits

[oslo_limit]
auth_type = password
auth_url = http://controller:5000
project_domain_name = Default
user_domain_name = Default
project_name = service
username = sandredu
password = SANDREDU_PASS
endpoint_service_type = sandbox
endpoint_region_name = RegionOne
endpoint_interface = internal

[oslo_concurrency]
# created by the systemd units (RuntimeDirectory=sandredu); oslo.messaging needs it when
# [oslo_messaging_rabbit] use_queue_manager = true
lock_path = /run/sandredu

# [oslo_messaging_rabbit]: use the same settings as the cloud's other services (copy the section from nova.conf).
# A cloud deployed by Kolla 2026.2 uses quorum queues: use_queue_manager, rabbit_quorum_queue and
# rabbit_transient_quorum_queue set to true.
```

Then fill the database:

```
su -s /bin/sh -c "/opt/sandredu/bin/sandredu-manage db sync" sandredu
```

Policy defaults are in the code (secure RBAC personas: `reader`, `member`, `admin`); to change one, put it in
`/etc/sandredu/policy.yaml` (`etc/sandredu/policy.yaml.sample` lists every rule).

### Finalize

```
cp etc/sandredu/sandredu-api-uwsgi.ini /etc/sandredu/
cp etc/systemd/sandredu-api.service etc/systemd/sandredu-conductor.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sandredu-api sandredu-conductor
```

An exec answers when its command ends, which may take up to `[api] max_exec_timeout_ms` (an hour by default). A
load balancer in front of the API must let a request run that long: with HAProxy's usual `timeout client 1m` and
`timeout server 1m`, a longer exec ends in a timeout at the load balancer (inferred from HAProxy's timeouts; Kolla
sets these defaults). Set both to the longest exec plus a minute for sandredu's frontend and backend (for example
`timeout client 3660s` and `timeout server 3660s`), as Kolla does for Glance uploads. The uWSGI file above serves
HTTP from the workers (`http-socket`), not through uWSGI's HTTP router, whose `http-timeout` (60 s by default)
ended a 75 s exec after 60.3 s in the Kolla deployment (measured on 2025.1, RUNLOG 2026-11-07 11:21); the Kolla role
sets it to the longest exec plus a minute.

## Sandbox host

### Install the VMMs

Firecracker and its jailer (required, unless the host runs only the qemu engine below), from the GitHub release,
checked against the published checksum:

```
VER=v1.17.0
curl -fsSLO https://github.com/firecracker-microvm/firecracker/releases/download/$VER/firecracker-$VER-x86_64.tgz
curl -fsSLO https://github.com/firecracker-microvm/firecracker/releases/download/$VER/firecracker-$VER-x86_64.tgz.sha256.txt
sha256sum -c firecracker-$VER-x86_64.tgz.sha256.txt
tar -xzf firecracker-$VER-x86_64.tgz
install -m 0755 release-$VER-x86_64/firecracker-$VER-x86_64 /usr/local/bin/firecracker
install -m 0755 release-$VER-x86_64/jailer-$VER-x86_64 /usr/local/bin/jailer
```

Cloud Hypervisor (optional): `cloud-hypervisor-static` from its v54.0 GitHub release; the release API publishes its
sha256 (`scripts/fetch-downloads.sh cloud-hypervisor` shows the check).

QEMU (optional; the only engine for a host without `/dev/kvm`, such as a VM without nested virtualization): Ubuntu's
package, and the kernel's vhost-vsock for the guest channel, loaded now and at boot:

```
apt-get install -y qemu-system-x86
modprobe vhost_vsock && echo vhost_vsock > /etc/modules-load.d/sandredu-vhost-vsock.conf
ls -l /dev/vhost-vsock
```

Then `[agent] engines = qemu` (or add it to the list) and, below, a `[qemu]` section; templates for it say `--engine
qemu`. Under software emulation (`accel = tcg`, the default) every VM boots instead of being restored from a memory
snapshot, so cold creates take seconds and commands run slower than on Firecracker (`docs/engines.md`).

### Install sandredu

The same as on the controller (`/opt/sandredu`, the `sandredu` user), then:

```
mkdir -p /var/lib/sandredu
cp etc/systemd/sandredu-vmm.service etc/systemd/sandredu-agent.service /etc/systemd/system/
```

### Configure

The controller's `/etc/sandredu/sandredu.conf` (the agent needs `[DEFAULT] transport_url`, `[placement]`,
`[neutron]`, `[glance]`), but in `[data_path]` not the shared secret: each sandbox host gets only its own key, so a
compromised host cannot sign requests other agents accept or report as another host. On the controller, print it
for this host's name:

```
sandredu-manage data-path host-key <this host's name>
```

Then:

```
[DEFAULT]
host = <this host's name, as Nova's compute service knows it>
state_path = /var/lib/sandredu

[data_path]
host_key = <the key printed above>

[agent]
engines = firecracker
# engines = firecracker,cloud-hypervisor
data_path_bind = <this host's address on the management network>
data_path_port = 9071
network_enabled = true
disk_gb = 100
max_sandboxes = 200
# where Nova's libvirtd 10.0 runs on this host with mdevctl installed (below)
# park_pool_ports = true

[firecracker]
use_jailer = true

[cloud_hypervisor]
landlock = true
cgroup_limits = true
unprivileged = true

[qemu]
# tcg: software emulation, no KVM needed; kvm or auto where /dev/kvm is there
accel = tcg
cgroup_limits = true
unprivileged = true

[placement]
# the Nova compute node provider sandredu shares; defaults to [DEFAULT] host
compute_node_name = <compute node name in Placement>
capacity_mode = shared
# a host without nova-compute: capacity_mode = dedicated, which takes the host's memory minus
# reserved_host_memory_mb (4096) unless partition_vcpus and partition_memory_mb are set; on a host with less than that
# set them, or the agent makes no Placement provider and the host gets no sandboxes (sandredu-status warns)

[neutron]
sandbox_network_id = <ID of the sandbox network below>
# egress-only group for the ports sandredu creates there (below); without it sandboxes can reach each other
security_groups = sandredu-sandboxes
```

The sandbox network (once per cloud), with a router to an external network for egress:

```
openstack network create sandredu-sandboxes
openstack subnet create --network sandredu-sandboxes --subnet-range 10.250.0.0/22 \
    --dns-nameserver <resolver> sandredu-sandboxes-subnet      # sandboxes get DNS only from the subnet
openstack router create sandredu-router
openstack router set --external-gateway <external network> sandredu-router
openstack router add subnet sandredu-router sandredu-sandboxes-subnet
openstack security group create --project service sandredu-sandboxes \
    --description "sandredu sandboxes: egress only, no traffic between sandboxes"
```

The ports sandredu creates on this network (warm VMs, the port pool, cold creates) belong to sandredu's service
project. In that project's default security group every member may reach every other member, so without
`[neutron] security_groups` a sandbox can connect to another project's sandbox (measured: RUNLOG 2026-11-07, entry
06:4x, `tools/check_sandbox_isolation.py`). A new group has egress rules and no ingress rules, which isolates them.
With `sandbox_network_id` set, the agent refuses to start while `[neutron] security_groups` is empty or names a group
that is not there (`NetworkManager.host_problems`). Sandboxes that should reach each other go on a network of their
project's (`network_id` at create, with that project's groups): [../network.md](../network.md).

Hosts where Nova runs too: libvirt 10.0.0 (measured in Kolla's Ubuntu Noble `nova_libvirt`, which installs
`mdevctl`; Ubuntu 24.04's own packages are likely the same version, inferred) starts a thread running `mdevctl` for
every network device that leaves the host's namespace, as each sandbox's does. Under sandbox churn those threads piled up to the libvirt container's process limit in the test
cloud, after which nova-compute failed (measured: RUNLOG 2026-11-07 21:29, issue #19). Where `which mdevctl` finds it
next to libvirtd, set `[agent] park_pool_ports = true` (a sandbox whose port comes from the pool then moves no device
out of the host's namespace), or remove `mdevctl` if the host uses no mediated devices such as vGPUs; the operator
guide's production checklist has both.

### Finalize

```
systemctl daemon-reload
systemctl enable --now sandredu-vmm sandredu-agent
```

`sandredu-vmm` is the parent of every owner process and VMM on the host: restarting `sandredu-agent` leaves
sandboxes running, stopping `sandredu-vmm` ends them (drain the host first, below). It keeps two owner processes
started ahead of need (about 10 MB each), so a cold create or a warm fill does not wait for Python to start; the
number is the agent's `[agent] vmm_standby` (2), which the agent sends the vmm, so changing it means restarting
`sandredu-agent`, not `sandredu-vmm`; `0` turns it off.

On a host that also runs Nova's VMs, sandboxes should give way to them when both want the CPU: put `Slice=sandredu.slice` in
`sandredu-vmm.service` and `CPUWeight=10` in a `sandredu.slice` of your own, or cap all sandboxes of the host together with
`[agent] sandboxes_cpu_share`. Do not use `--vms-cgroup` here, it is for a container
([placement.md](../placement.md#novas-vms-first)).

## Verify operation

1. The host registered and Placement has its provider:

   ```
   pip install python-openstackclient osc-placement   # and this repository: pip install /path/to/sandredu
   openstack sandbox host list
   openstack resource provider list | grep sandredu
   ```

2. A template: a root filesystem and a guest kernel in Glance (`scripts/build-template.sh` builds an Ubuntu + Node.js
   one), then:

   ```
   openstack image create --disk-format raw --container-format bare --file rootfs.ext4 sandredu-ubuntu-node-rootfs
   openstack image create --disk-format aki --container-format aki --file vmlinux sandredu-vmlinux-6.18
   openstack sandbox template create ubuntu-node --rootfs <rootfs image ID> --kernel <kernel image ID> \
       --warmup "node -v" --public
   openstack sandbox host list        # after a few seconds: warm VMs of the template
   ```

3. A sandbox:

   ```
   openstack sandbox create --template ubuntu-node
   openstack sandbox exec <id> -- node -v
   openstack sandbox event list <id>
   openstack sandbox delete <id>
   ```

4. The installation as a whole: `/opt/sandredu/bin/sandredu-status upgrade check` (0: passed, 1: warnings, 2: a
   failure).

## Operations in short

- Drain a host before maintenance: `openstack sandbox host set <host> --disable` (or
  `sandredu-manage host disable <host>`), wait until `openstack sandbox host list` shows 0 sandboxes on it.
- Logs: `/var/log/sandredu/` and `journalctl -u 'sandredu-*'`.
- More in the [operator guide](../admin/operator-guide.md).

## Differences between OpenStack releases

| Item | 2025.1 | 2026.2 |
|---|---|---|
| Placement | consumer types (1.38) and `in:` traits (1.39) available (code: `placement@unmaintained/2025.1:placement/microversion.py:92,102`) | same |
| oslo.limit endpoint discovery by service type (`endpoint_service_type`) | the option exists (code: `oslo.limit@unmaintained/2025.1:oslo_limit/opts.py:32-41`), but with 2025.1's openstacksdk 4.4.1 the lookup fails (`len()` of a generator in oslo.limit 2.6.1, measured 2026-11-07); sandredu then finds the endpoint id in the catalog itself, or set `[oslo_limit] endpoint_id` | available (`@stable/2026.2:oslo_limit/opts.py:29-43`) |
| Kolla uWSGI threads | `service-uwsgi-config` has no threads option | threads supported |

The full comparison, cited at pinned refs, is in [build-map.md](../build-map.md) section 5 and [kolla.md](../kolla.md).

# Install sandredu with Kolla-Ansible

This guide adds sandredu to a cloud that Kolla-Ansible already deploys. sandredu is not part of Kolla or
Kolla-Ansible yet, so its images are built out of tree with `kolla-build --docker-dir`, and its role is dropped into
the installed Kolla-Ansible and run with `kolla-ansible deploy --playbook`. Both are standard Kolla features, nothing
is patched (code: `kolla@stable/2026.2:kolla/common/config.py:229`,
`kolla-ansible@stable/2026.2:kolla_ansible/cli/commands.py:30-36`).

Every step below ran on the single-node test cloud of this repository (Kolla-Ansible 2026.2 all-in-one with podman
in a libvirt VM): `scripts/vm/sandredu-deploy.sh` is the same sequence as a script, and RUNLOG.md (2026-11-07,
00:43 to 00:50 and 03:04 to 03:07) has the output (measured). The design notes behind the role are in
[../kolla.md](../kolla.md); a deployment without Kolla is in [manual.md](manual.md).

## What gets deployed

| Container | Inventory group | Image | What it does |
|---|---|---|---|
| `sandredu_api` | `sandredu-api` (controllers) | `sandredu-api` | REST API under uWSGI, behind HAProxy on port 9070 |
| `sandredu_conductor` | `sandredu-conductor` (controllers) | `sandredu-conductor` | warm sets, cold builds, Placement allocations, reconciliation |
| `sandredu_agent` | `sandredu-agent` (compute hosts) | `sandredu-agent` | Placement provider, Neutron ports, templates, the data path on port 9071 |
| `sandredu_vmm` | `sandredu-agent` (compute hosts) | `sandredu-agent` | parent of every owner process and VMM on the host |

The role creates the database, the Keystone service `sandredu` (type `sandbox`) with its endpoints and user, and
the Keystone registered limits for `sandboxes`, `sandbox_vcpus`, `sandbox_memory_mb` and `sandbox_disk_gb`
(code: `kolla/ansible/roles/sandredu/tasks/deploy.yml:1-20`, `tasks/register_limits.yml:1-40`).

`sandredu_agent` and `sandredu_vmm` are privileged containers (KVM, TAP devices, network namespaces, OVS ports,
nftables), as `nova_libvirt` and the Neutron agents are (code: `kolla/ansible/roles/sandredu/defaults/main.yml:40-65`).
`sandredu_vmm` never mounts `sandredu.conf`, so a reconfigure does not restart it and running sandboxes survive it
(code: same file, lines 52-55; docs/decisions.md P9).

## Requirements

- Kolla-Ansible 2026.2 with Keystone, Placement, Neutron with ML2/OVN, Glance, MariaDB, RabbitMQ and memcached.
  With Nova (the default `shared` capacity mode, the one measured), sandboxes share the compute nodes' capacity in
  Placement without double booking; hosts without nova-compute need `[placement] capacity_mode = dedicated`
  (unit-tested; a dedicated second host is checked live after the release soak; [../placement.md](../placement.md)). 2025.1 differences are in the table at
  the end.
- Compute hosts that run sandboxes: x86_64; `/dev/kvm` for Firecracker and Cloud Hypervisor (the qemu engine runs
  without it); cgroup v2 while per-VM cgroup limits are on (the default). The precheck refuses a cloud whose
  `neutron_plugin_agent` is not `ovn`, agent hosts that are not x86_64, and agent hosts without `/dev/kvm` or cgroup v2
  where an enabled engine needs them, and an empty `sandredu_sandbox_security_group` while sandbox networks are on
  (code: `tasks/precheck.yml`). The images refuse to build on an rpm-based Kolla
  base or for another architecture (their Dockerfiles), and the agent checks the same again when it starts.
- A machine to build images with podman (or docker) and the `kolla` build tool, and a registry your hosts pull from.
  This guide never pushes anywhere; pushing to your own registry is your step.

## 1. Build the images

sandredu has four image templates in `kolla/docker/sandredu/`: `sandredu-base` (the source and the Python
environment), `sandredu-api`, `sandredu-conductor` and `sandredu-agent` (adds Firecracker, its jailer, Cloud
Hypervisor, Open vSwitch tools, nftables, iproute2 and e2fsprogs).

1. Install the `kolla` build tool from `stable/2026.2`. The 23.0.0 release on PyPI renders the Ubuntu Cloud Archive
   suite as `noble-updates/hibiscus`, which returns 404, so any 2026.2 Ubuntu image that installs packages fails to
   build with it; the branch at the commit pinned here uses `noble-updates/gazpacho` (measured, RUNLOG 2026-11-07
   00:43 to 00:48):

   ```
   python3 -m venv /opt/kolla-build-venv
   /opt/kolla-build-venv/bin/pip install podman \
       "git+https://opendev.org/openstack/kolla@f1061fdfd9ebb33f3546eb07820cdd41d96e4828"
   ```

2. Point `kolla/kolla-build.conf` at your checkout of this repository: `[sandredu-base] location = /path/to/sandredu`
   (the file in the repository has the test VM's path). The other settings select the published 2026.2 Ubuntu base
   images on quay.io and the podman engine.

3. Pull the two published parents and build only sandredu's images. `--skip-parents` cannot be used: kolla-build
   then also skips a matched image that has children, so `sandredu-base` never builds; pulling the parents and
   passing `--skip-existing` builds exactly the four sandredu images (measured, RUNLOG 2026-11-07 00:43 to 00:47):

   ```
   podman pull quay.io/openstack.kolla/base:2026.2-ubuntu-noble
   podman pull quay.io/openstack.kolla/openstack-base:2026.2-ubuntu-noble
   kolla-build --config-file kolla/kolla-build.conf --docker-dir kolla/docker \
       --skip-existing --nopull '^sandredu-'
   ```

   kolla-build talks to the podman API socket (`systemctl enable --now podman.socket`) and needs root for that.
   The images come out as `quay.io/openstack.kolla/sandredu-*:2026.2-ubuntu-noble`.

4. Tag and push them to your registry, under the name prefix you will set as `sandredu_image_url`. For example,
   with `sandredu_image_url: "registry.example.com/sandredu/"` and `sandredu_tag: "0.1.0"`:

   ```
   for img in sandredu-base sandredu-api sandredu-conductor sandredu-agent; do
     podman tag quay.io/openstack.kolla/$img:2026.2-ubuntu-noble registry.example.com/sandredu/$img:0.1.0
     podman push registry.example.com/sandredu/$img:0.1.0
   done
   ```

   On a single node you can skip the registry: tag them `localhost/sandredu/<image>:dev` and set
   `sandredu_image_url: "localhost/sandredu/"`, `sandredu_tag: "dev"` (what the test cloud does).

## 2. Add the role to Kolla-Ansible

`kolla/ansible/install-into-kolla-ansible.sh` copies the role and its playbook next to Kolla-Ansible's `site.yml`
(so `group_vars`, plugins and roles resolve the same way they do for Kolla's own roles), adds the inventory groups
and the password keys, and handles both the 2026.x and the 2025.1 `group_vars` layouts:

```
bash kolla/ansible/install-into-kolla-ansible.sh /path/to/kolla-venv/share/kolla-ansible \
    /etc/kolla/multinode /etc/kolla/passwords.yml
kolla-genpwd
```

- Inventory: `[sandredu:children] control` (API and conductor) and `[sandredu-agent:children] compute`
  (`kolla/ansible/inventory-snippet.ini`). Change the groups if sandboxes should run on a subset of hosts.
- Passwords: `sandredu_database_password`, `sandredu_keystone_password` and `sandredu_data_path_secret`, filled by
  `kolla-genpwd` (`kolla/ansible/passwords-snippet.yml`). The API and conductor get the data path secret; each agent
  gets only its own key, derived from it for the agent's host name on the deploy host (`tasks/config.yml`, "Deriving
  this host's data path key"; issue #11), which signs the API's calls to it and its reports.

Run the script again after updating this repository: it replaces the role.

## 3. The sandbox network

Once per cloud, a tenant-style network for sandboxes with a router to an external network for egress:

```
openstack network create sandredu-sandboxes
openstack subnet create --network sandredu-sandboxes --subnet-range 10.250.0.0/22 sandredu-sandboxes-subnet
openstack router create sandredu-router
openstack router set --external-gateway <external network> sandredu-router
openstack router add subnet sandredu-router sandredu-sandboxes-subnet
openstack network show sandredu-sandboxes -f value -c id
```

## 4. Configure

Put sandredu's settings in `/etc/kolla/globals.d/sandredu.yml` (or `globals.yml`):

```
enable_sandredu: "yes"
sandredu_image_url: "registry.example.com/sandredu/"
sandredu_tag: "0.1.0"
sandredu_sandbox_network_id: "<ID of sandredu-sandboxes>"
sandredu_engines: ["firecracker"]           # or ["firecracker", "cloud-hypervisor"], or ["qemu"] without KVM
sandredu_use_jailer: true
sandredu_warm_per_template: 2
sandredu_agent_disk_gb: 100
sandredu_agent_max_sandboxes: 200
```

The variables an operator usually sets (all in `kolla/ansible/roles/sandredu/defaults/main.yml` and
`kolla/ansible/group_vars/sandredu.yml`, with comments):

| Variable | Default | Meaning |
|---|---|---|
| `enable_sandredu` | `false` | turns the role on |
| `sandredu_image_url`, `sandredu_tag` | Kolla's `docker_image_url`, `openstack_tag` | where the images come from |
| `sandredu_sandbox_network_id` | empty | the Neutron network sandboxes get ports on (`[neutron] sandbox_network_id`) |
| `sandredu_sandbox_security_group` | `sandredu-sandboxes` | egress-only security group the role creates in the service project for sandbox ports, so sandboxes cannot reach each other (`[neutron] security_groups`); empty turns it off |
| `sandredu_engines` | `["firecracker"]` | engines enabled on agent hosts |
| `sandredu_use_jailer` | `true` | each Firecracker VM in its own jailer chroot as uid 42500 |
| `sandredu_ch_landlock`, `sandredu_ch_cgroup_limits`, `sandredu_ch_unprivileged` | `true`, `true`, follows the jailer | Cloud Hypervisor confinement ([../engines.md](../engines.md)) |
| `sandredu_qemu_accel`, `sandredu_qemu_cgroup_limits`, `sandredu_qemu_unprivileged` | `tcg`, `true`, follows the jailer | the qemu engine: software emulation by default (no KVM needed: the precheck then asks for `/dev/kvm` only for the other engines), the same confinement as Cloud Hypervisor; the role loads `vhost_vsock` on agent hosts and the agent image carries Ubuntu's `qemu-system-x86` |
| `sandredu_warm_per_template` | `2` | warm VMs per template and host that the default decision seam keeps |
| `sandredu_warm_max_per_template` | `0` | above the fixed count, warm sets grow with demand up to this many per template and host, for at most 5 % cold creates (`[seam] warm_max_per_template`, proposal P21) |
| `sandredu_vms_cgroup` | `sandredu` | the cgroup of the sandboxes' VMs at the top of each agent host's tree, beside Nova's: `sandredu_vmm` then runs with the host's cgroup namespace and `/sys/fs/cgroup`, as `nova_libvirt` does. Empty: in the container's own cgroup, without the weight below. A change recreates `sandredu_vmm`, which ends the host's sandboxes ([../placement.md](../placement.md#novas-vms-first)) |
| `sandredu_cpu_weight`, `sandredu_cpu_share` | `10`, `0` | what all of a host's sandboxes together get of a CPU that others want too, against the 100 each of Nova's VMs, the containers and the host's services; and a cap on them as a share of the host's CPU threads (`0`: none), for hosts without the group. A change restarts the agent only |
| `sandredu_vmm_standby` | `2` | owner processes `sandredu_vmm` keeps started ahead of need (about 10 MB each), so cold creates and warm fills skip the interpreter's start (`0`: off); written as the agent's `[agent] vmm_standby`, so a change restarts the agent and never the vmm |
| `sandredu_agent_disk_gb`, `sandredu_agent_max_sandboxes` | `100`, `200` | the agent's disk and slot inventory in Placement |
| `sandredu_agent_usage_interval_s` | `300` | `[agent] usage_interval_s`: seconds between usage ticks, each a `sandbox.usage` notification per claimed sandbox and its totals to the database for `GET /v1/usage`, so how fresh those totals are ([operator guide](../admin/operator-guide.md), "Usage for billing by busy time"); sandredu's own default is 3600 |
| `sandredu_capacity_mode` | `shared` | Placement capacity model ([../placement.md](../placement.md)); set it per host in the inventory (`sandredu-host-2 sandredu_capacity_mode=dedicated`) for hosts in different modes, once every agent and the conductor run 0.1.0 |
| `sandredu_host` | the node name (`ansible_facts.nodename`) | `[DEFAULT] host`, `[placement] compute_node_name` and the data path key; it must equal Nova's hypervisor name and the OVN chassis hostname (the FQDN by default), which the precheck checks |
| `sandredu_park_pool_ports`, `sandredu_rename_pool_ports` | `false`, `false` | `[agent] park_pool_ports` (where Nova's libvirt 10.0 runs beside sandredu, issue #19) and `[agent] rename_pool_ports` (`false`, the default since P24, takes Neutron's port renames off recycled ports, issue #20); [operator guide](../admin/operator-guide.md) section 2 |
| `sandredu_data_path` | `direct` | API to agent calls over signed HTTP on port `sandredu_agent_data_path_port` (9071); `rpc` turns it off |
| `sandredu_enable_tls_backend` | Kolla's `kolla_enable_tls_backend` | TLS on the data path with Kolla's backend certificates |
| `sandredu_registered_limits` | 20 sandboxes, 40 vCPUs, 40960 MiB, 400 GB disk | Keystone registered (default) limits: created when missing and updated when changed, at every deploy or reconfigure |
| `sandredu_api_workers`, `sandredu_api_threads` | Kolla's `openstack_service_workers`, `8` | uWSGI processes and threads per process (every release: the role writes its own uWSGI file) |
| `sandredu_api_request_timeout` | `3660` | seconds a request may take: uWSGI's `http-timeout` and HAProxy's `timeout client` and `timeout server` for sandredu's frontends (`haproxy_sandredu_api_client_timeout`, `haproxy_sandredu_api_server_timeout`). Keep it above `[api] max_exec_timeout_ms` |
| `sandredu_api_wait_retries`, `sandredu_api_wait_delay` | `30`, `2` | at the end of a deploy, reconfigure or upgrade, how many times and how many seconds apart the role asks the API's internal endpoint for an answer before it fails (`tasks/wait_api.yml`) |

Anything else goes into `sandredu.conf` through Kolla's usual overrides, merged in this order: `global.conf`,
`sandredu.conf` (every sandredu service), `sandredu/<service>.conf` (for example `sandredu/sandredu-agent.conf`)
and `sandredu/<host>/sandredu.conf`, all under `/etc/kolla/config/` (code:
`kolla/ansible/roles/sandredu/tasks/config.yml:87-94`). Option names are in
[etc/sandredu/sandredu.conf.sample](../../etc/sandredu/sandredu.conf.sample). `sandredu_vmm` gets no
`sandredu.conf` at all, so no override restarts it.

## 5. Deploy

```
kolla-ansible prechecks -i /etc/kolla/multinode --playbook /path/to/kolla-venv/share/kolla-ansible/ansible/sandredu.yml
kolla-ansible deploy -i /etc/kolla/multinode --playbook /path/to/kolla-venv/share/kolla-ansible/ansible/sandredu.yml
```

The prechecks check the API port, the data path port and `/dev/kvm` (code: `tasks/precheck.yml`). The deploy
registers the service in Keystone, creates the registered limits, writes the configuration, starts the containers,
and its bootstrap container runs `sandredu-manage db sync` (the database migrations). On the test cloud the deploy
took 36 s with `failed=0` (measured, RUNLOG 2026-11-07 00:48 to 00:50). A deploy, reconfigure or upgrade ends once
the API answers at its internal endpoint (`tasks/wait_api.yml`, added 2026-11-14), so a command straight after it
finds the API there.

## 6. Verify

```
pip install python-openstackclient osc-placement /path/to/sandredu    # the OSC plugin ships with sandredu
openstack sandbox host list
openstack resource provider list | grep sandredu
```

Every agent host appears in `host list` with its engines, and Placement has a child provider `<host>:sandredu`
under the host's compute node provider. Then register a template (a root filesystem and a guest kernel in Glance;
`scripts/build-template.sh` builds an Ubuntu and Node.js one) and create a sandbox:

```
openstack image create --disk-format raw --container-format bare --file rootfs.ext4 sandredu-ubuntu-node-rootfs
openstack image create --disk-format aki --container-format aki --file vmlinux sandredu-vmlinux-6.18
openstack sandbox template create ubuntu-node --rootfs <rootfs image ID> --kernel <kernel image ID> \
    --warmup "node -v" --public
openstack sandbox host list                      # after a few seconds: warm VMs of the template
openstack sandbox create --template ubuntu-node
openstack sandbox exec <id> -- node -v
openstack sandbox delete <id>
```

## Day two

- **Reconfigure** after changing `globals.d/sandredu.yml` or `/etc/kolla/config/sandredu*`:
  `kolla-ansible reconfigure -i <inventory> --playbook <share>/ansible/sandredu.yml`. API, conductor and agent
  restart; `sandredu_vmm` and the running sandboxes do not.
- **Upgrade** (new images): `kolla-ansible upgrade -i <inventory> --playbook <share>/ansible/sandredu.yml` runs the
  database migrations and recreates containers whose image changed. Recreating `sandredu_vmm` ends every sandbox on
  that host, so drain each agent host first: `openstack sandbox host set <host> --disable`, wait until
  `openstack sandbox host list` shows 0 sandboxes there, upgrade that host (`--limit <host>`), then
  `openstack sandbox host set <host> --enable`. The reasons and what was measured are in
  [../kolla.md](../kolla.md) ("Upgrades and the owner processes").
- **Stop**: `kolla-ansible stop -i <inventory> --playbook <share>/ansible/sandredu.yml` (ends all sandboxes).
- **Development**: with `kolla_dev_mode: true` (or `sandredu_dev_mode: true`) the containers install the source
  from `{{ kolla_dev_repos_directory }}/sandredu` at start; new owner-process code reaches a host only when
  `sandredu_vmm` restarts.
- Logs: `/var/log/kolla/sandredu/` on each host. Day-to-day operation: [../admin/operator-guide.md](../admin/operator-guide.md).

## Release differences

| Item | 2025.1 | 2026.1 | 2026.2 and master |
|---|---|---|---|
| Kolla image templates | `docker/<project>/` | `docker/` | `kolla/docker/` (this repository's layout) |
| Kolla-Ansible `group_vars` | one `group_vars/all.yml` file (the installer appends the role's variables to its defaults) | `group_vars/all/*.yml` | same as 2026.1 |
| uWSGI threads (`sandredu_api_threads`) | no `threads` option in `service-uwsgi-config`; the role's own uWSGI template sets them | supported | supported |
| RPC call latency | oslo.messaging 16.1.x waits for replies in 0.5 s steps (bug 2147539); sandredu replaces that wait at start (`sandredu/common/rpc.py:fix_reply_wait`) | same (oslo.messaging before 18.2.0) | fixed upstream (18.2.0 and later) |
| Prechecks and quay.io test images | no registry check | `--use-test-images` needed for quay.io test images | same as 2026.1 |
| Kolla image macros | no `kolla_enable_base_repos` or `kolla_cleanup_repos` (sandredu's templates call them only when defined) | present | present |
| `kolla-ansible install-deps` | Kolla-Ansible 20.6.0 asks for `ansible-collection-kolla` at `stable/2025.1`, which opendev no longer has (2025.1 is unmaintained): set `version: 2025.1-eom` in `share/kolla-ansible/requirements.yml` first (measured 2026-11-07) | works | works |
| Building on the published base images | `openstack-base:2025.1-ubuntu-noble` mixes Docker and OCI layer media types; podman 4.9 cannot build on it: build on a one-layer copy (`scripts/vm/flatten-image.sh`) or on a locally built base (measured 2026-11-07) | works | works |
| Admin credentials for the CLI in the toolbox | no `openstack_auth_cloud` or `openstack_auth_cloud_system`: the role builds the arguments from `openstack_auth` (project scope; system scope for registered limits) | clouds.yaml entries | same as 2026.1 |
| `kolla_toolbox` module | takes only a dict and writes each value as `key='value'` text, so argument lists do not survive: the role runs the CLI with `<engine> exec kolla_toolbox` instead | passes lists on (JSON playbook) | same as 2026.1 |
| oslo.limit endpoint lookup | oslo.limit 2.6.1 with openstacksdk 4.4.1 fails to find the endpoint by service type (`len()` of a generator): sandredu then reads the endpoint id from the catalog and sets `[oslo_limit] endpoint_id` itself (or set it in the configuration) | works | works |
| Modes in the containers' `config.json` | `kolla_set_configs` has no `directories` step (the role's log directory entries are left alone) | creates them and reads a 4-character mode as its first character, `o`, then the rest, so `"2775"` stopped the bootstrap container (`ValueError: ... '2o775'`, measured on Kolla-Ansible 22.2.0): the role writes `"0o2775"` | 3 or 4 octal digits, or the same after `0o` |

Sources and the full table, cited at pinned refs: [../kolla.md](../kolla.md). Deployed end to end: 2026.2, and 2025.1
(Kolla-Ansible 20.6.0) on 2026-11-07 in the same test VM, where the last six 2025.1 rows were found and fixed
(RUNLOG 09:47 to 10:32). The 2026.1 column is read in code (inferred).

# sandredu for Nova operators

sandredu is built the way OpenStack services are, so most of what an operator knows from Nova carries over. This page
maps the familiar pieces to sandredu's; the [operator guide](operator-guide.md) has the details behind each line.
The sandredu side was checked against the code at `0ce816a` (the command lists of `setup.cfg` and `sandredu-manage
--help`), the Nova side against `nova@stable/2026.2` ([upstream-refs.md](../upstream-refs.md)).

## Services

| Nova | sandredu | Notes |
|---|---|---|
| `nova-api` (uWSGI) | `sandredu-api` (uWSGI, `sandredu.wsgi.api`) | service type `sandbox` in the Keystone catalog, port 9070 |
| `nova-conductor` | `sandredu-conductor` | owns the database writes for creates and deletes, and the periodic tasks (warm planning, reconcile); several may run, one at a time runs each periodic task |
| `nova-scheduler` | inside `sandredu-conductor` | asks Placement for allocation candidates, like Nova does |
| `nova-compute` | `sandredu-agent` | one per sandbox host, reports to the conductor every 10 s |
| `libvirtd` | `sandredu-vmm` | keeps the owner processes (one per sandbox) and their VMMs running across agent restarts |

Both run beside each other on the same compute hosts: sandredu draws on the same Placement inventory as Nova
through a child resource provider, so neither books the other's CPU or memory ([placement.md](../placement.md)).

## Commands

| Task | Nova | sandredu |
|---|---|---|
| Schema upgrade | `nova-manage db sync` | `sandredu-manage db sync` |
| Schema version | `nova-manage db version` | `sandredu-manage db version` |
| Remove old deleted rows | `nova-manage db purge --before <date>` | `sandredu-manage db purge --before-days 30` |
| Upgrade readiness | `nova-status upgrade check` | `sandredu-status upgrade check` |
| List hosts | `openstack compute service list`, `openstack hypervisor list` | `openstack sandbox host list` (or `sandredu-manage host list`, straight from the database) |
| Take a host out of scheduling | `openstack compute service set --disable <host> nova-compute` | `openstack sandbox host set <host> --disable` |
| Remove a host for good | `openstack compute service delete <id>` | `sandredu-manage host delete <host>` (stop its agent first) |
| Everything, all projects | `openstack server list --all-projects` | `openstack sandbox list --all-projects` |
| Create, show, delete | `openstack server create / show / delete` | `openstack sandbox create / show / delete` |
| Pause, unpause | `openstack server pause / unpause` | `openstack sandbox pause / resume` |
| Run a command | (none) | `openstack sandbox exec <id> -- <argv>` |
| Copy files | (none) | `openstack sandbox file put / get` |
| What happened to it | `openstack server event list`, the console log | `openstack sandbox event list`, `openstack sandbox event export` (a hash-chained log of every crossing) |
| Image plus size | an image and a flavor | a template: two Glance images (root filesystem and kernel) and a default size; `openstack sandbox template create` |

## Configuration

One oslo.config file, `/etc/sandredu/sandredu.conf`, with the sections Nova operators know:

| Section | Same as in `nova.conf` |
|---|---|
| `[DEFAULT] transport_url`, `[oslo_messaging_rabbit]` | yes: copy them from `nova.conf`, including quorum queue settings |
| `[database] connection` | yes, a `sandredu` database of its own |
| `[keystone_authtoken]` | yes, for the `sandredu` service user |
| `[placement]`, `[neutron]`, `[glance]` | yes: keystoneauth sections for the service user |
| `[oslo_concurrency] lock_path` | yes |
| `[oslo_messaging_notifications]` | yes: `sandbox.create.end` and `sandbox.delete.end` for billing |
| `[oslo_limit]` | yes, as Nova's unified limits use it, with `endpoint_service_type = sandbox` |
| `[healthcheck]` | yes: `GET /healthcheck` without a token, `disable_by_file` |
| `[api]`, `[conductor]`, `[agent]`, `[data_path]`, `[firecracker]`, `[cloud_hypervisor]`, `[seam]`, `[quota]` | sandredu's own |

Every option is in [sandredu.conf.sample](../../etc/sandredu/sandredu.conf.sample), generated with
`oslo-config-generator` like Nova's. The services handle SIGTERM and SIGINT, not SIGHUP: restart a service after a
change. On Kolla, overrides go where they go for Nova: `/etc/kolla/config/sandredu.conf`,
`/etc/kolla/config/sandredu/<service>.conf` and `/etc/kolla/config/sandredu/<host>/sandredu.conf`, then
`kolla-ansible reconfigure` with sandredu's playbook ([install/kolla.md](../install/kolla.md)).

## Policy and quotas

- Policy is oslo.policy with secure-RBAC defaults (project `member` and `reader`, `admin`), overridable in
  `/etc/sandredu/policy.yaml`; the sample is generated with `oslopolicy-sample-generator`. Admin is the
  `context_is_admin` rule, as in Nova. Another project's sandbox answers 404, as Nova does for servers.
- Quotas are Keystone unified limits only (no legacy quota tables): `openstack registered limit create --service
  sandredu ...` for the defaults and `openstack limit create --project <p> ...` per project, for `sandboxes`,
  `sandbox_vcpus`, `sandbox_memory_mb` and `sandbox_disk_gb`. Kolla creates the registered limits and keeps them in
  step with `sandredu_registered_limits`.

## Logs and health

- Logs are oslo.log: `/var/log/kolla/sandredu/sandredu-<service>.log` on Kolla, the journal for a manual install.
  Request ids (`req-...`) follow a request from the API through the conductor to the agent, as in Nova.
- A host is down when its agent has not reported within `[conductor] host_down_after_s` (60 s), the way Nova uses
  `service_down_time` (60 s, `nova@stable/2026.2:nova/conf/service.py:40-41`): it gets no new sandboxes, calls to its
  sandboxes answer 503 once a 5 s status call to its agent fails too, and `GET /v1/metrics` (Prometheus text,
  admin) shows `sandredu_host_up 0`.

## What is different

- Sandboxes are mostly short-lived: each has a lifetime (`timeout_s`, one hour by default, at most
  `[api] max_lifetime_days`, 365 days by default, extends included) and the conductor deletes it when it expires.
  There is no resize, rebuild, shelve or migration.
- Creates are fast because a few VMs of each template are restored from a snapshot ahead of time (warm sets, owned by
  the service project, outside every quota); a create takes one in tens of milliseconds. A size or network other
  than the template's takes the cold path (about half a second).
- A sandbox host also needs the vmm service (`sandredu-vmm`, or the `sandredu_vmm` container): restarting it ends
  the host's sandboxes, so drain the host first, as you would before restarting libvirt without live migration.
- Your libvirtd sees sandredu's churn. Each sandbox's network device leaves the host's namespace, and libvirt 10.0.0
  (Kolla's Ubuntu Noble `nova_libvirt`) starts a thread running `mdevctl` for each such device; in the test cloud
  they piled up to the container's 2048-process limit 41 minutes into a soak, and then nova-compute's resource
  updates failed (measured: RUNLOG 2026-11-07 21:29, issue #19). On such hosts set `[agent] park_pool_ports = true`,
  or take `mdevctl` out of the image where no mediated devices are used, and watch libvirtd's thread count
  ([operator guide](operator-guide.md#13-production-checklist), production checklist).

# Keystone: registration, policy and quotas

Refs pinned in `docs/upstream-refs.md`. Labels: **code**, **measured**, **inferred**.

## Service registration

- Service type **`sandbox`**, service name `sandredu`, endpoints `internal` and `public` on port 9070 (free in
  Kolla's port list, measured by listing every `*_port` in `kolla-ansible@stable/2026.2:ansible/group_vars/`).
  `sandbox` is not registered in the official registry (code: `service-types-authority@master:service-types.yaml`
  has `accelerator` for cyborg, no `sandbox`). Proposal: register `sandbox` there (one YAML entry, `project: sandredu`).
- Kolla registers service, endpoints and the `sandredu` service user (role `admin` in project `service`, like cyborg)
  through the shared `service-ks-register` role (`kolla/ansible/roles/sandredu/tasks/register.yml`, same call as
  `kolla-ansible@stable/2026.2:ansible/roles/cyborg/tasks/register.yml`).
- The service user is what sandredu uses towards Placement (allocations, providers), Neutron (ports with
  `binding:host_id`, which needs admin or the service role) and Glance (image download).

## Tokens

keystonemiddleware `auth_token` validates tokens in front of the API (`sandredu/api/app.py: build_app`), with the
memcached token cache Kolla configures (`[keystone_authtoken] memcached_servers`, as cyborg). On the hot path a
cached token costs a memcached round trip, not a Keystone call (inferred from keystonemiddleware's design; measured
cost goes in RUNLOG with the end-to-end runs).

## Policy (oslo.policy, secure RBAC)

Keystone bootstraps the roles `reader`, `member`, `manager`, `service` (and `admin`) in both 2025.1 and 2026.2
(code: `keystone@stable/2026.2:keystone/cmd/bootstrap.py:39-51,179-192`, same lines at `unmaintained/2025.1`).
sandredu's defaults (`sandredu/common/policies.py`) use the project personas:

| Rule | Default |
|---|---|
| `sandredu:sandbox:create`, `delete`, `exec`, `files`, `action` | admin, or `member` of the sandbox's project |
| `sandredu:sandbox:get`, `list`, `events` | admin, or `reader` of the project |
| `sandredu:sandbox:list:all_projects`, `sandredu:sandbox:create:host`, `sandredu:host:list` | admin |
| `sandredu:template:create`/`delete` | admin or member (private templates); `publicize` and `local_path` admin only |

Another project's sandbox answers 404, not 403 (no existence leak), as Nova does for servers. Tested:
`tests/unit/test_api_flow.py` (other project gets 404, a reader cannot exec, hosts are admin only).

## Quotas (Keystone unified limits through oslo.limit)

- `oslo.limit` `Enforcer(usage_callback)` asks Keystone for the enforcement model and limits of the configured
  endpoint, calls the usage callback, and raises `ProjectOverLimit` (code: `oslo.limit@stable/2026.2:oslo_limit/limit.py:109-175`,
  endpoint lookup `:359-366`, exception `oslo_limit/exception.py:16`).
- "If there are no registered limits for a given resource type, we fail the enforce" (code: same file, the
  `enforce` docstring). So registered limits for `sandboxes`, `sandbox_vcpus`, `sandbox_memory_mb` and `sandbox_disk_gb` must exist in
  Keystone before `[quota] driver = unified_limits` is turned on.
- sandredu counts usage from its own database (`sandredu/db/api.py: project_usage`), not from Placement, so Nova's
  allocations never count against sandbox limits.
- Kolla-Ansible has no task anywhere that creates registered limits or writes `[oslo_limit]` (code: no match for
  `oslo_limit|registered_limit|endpoint_id` under `ansible/roles` at `stable/2026.2` or `unmaintained/2025.1`), and
  the openstack.cloud collection has no registered-limit module. sandredu's role therefore runs the kolla_toolbox's
  `openstack` CLI with Kolla's system-scoped admin cloud (`openstack_auth_cloud_system`) to create missing
  registered limits (`tasks/register_limits.yml`), and writes `[oslo_limit]` with endpoint discovery by service
  type (`endpoint_service_type = sandbox`, supported by oslo.limit 2026.2: `oslo_limit/opts.py:29-43`), so no
  endpoint id is needed. Built and measured (RUNLOG 02:15 to 02:22): over-quota creates get 413. On 2025.1 that
  lookup fails (oslo.limit 2.6.1 with openstacksdk 4.4.1: `len()` of a generator, measured 2026-11-07); sandredu then
  reads the endpoint id from the catalog and sets `[oslo_limit] endpoint_id` itself (`sandredu/common/quota.py`,
  `_new_enforcer`).
- Every limit needs the region: oslo.limit filters by `endpoint_region_name`, so a region-less limit is invisible
  and the resource counts as limit 0 (measured).
- Cost on the create path. A new `Enforcer` per create cost 86.8 ms median in the VM (Keystone calls for the model,
  the endpoint and every limit); one reused `Enforcer` still cost 40 ms, because oslo.limit caches only limits that
  exist (code: `oslo.limit@stable/2026.2:oslo_limit/limit.py:591-618`), so with registered limits only it asks
  Keystone once per resource on every call. sandredu therefore keeps one `Enforcer` per process (built at worker
  start) and caches each project's effective limits for `[quota] limits_cache_s` (60 s), refreshing them in a
  background thread after that; usage is always counted live from the database. Measured: checks 3.2 ms median,
  and the 413 check still passes (RUNLOG 02:37 to 02:48). Trade-off: a changed limit takes effect within about a
  minute on each API process; `limits_cache_s = 0` asks Keystone on every create. The strict-two-level model is
  left to oslo.limit uncached.
- Interaction with Nova quotas: see `docs/placement.md` I4 (Nova's unified-limits counting reads Placement usages of
  the project, which include sandbox allocations when `[placement] allocation_project = owner`).

## Differences 2025.1 vs 2026.2

None found in the pieces above: same bootstrap roles (cited), same oslo.limit API shape (2025.1 has the same
`Enforcer`, `enforce(project_id, deltas)`), same `service-ks-register` role. The Kolla-Ansible role on 2025.1 is
the same except for the group_vars layout (`docs/kolla.md`).

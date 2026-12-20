# sandredu API reference (v1)

The REST API of `sandredu-api`, written from the code at commit `d21d5d1`: `sandredu/api/app.py` and the files
named in each section. The endpoint sections were brought in line with the fixes listed in section 8 on 2026-11-07
at 10:55 UTC. Line numbers in citations of sandredu's own files refer to `d21d5d1`; the function names stay valid.

Labels (`CONTRIBUTING.md`): every statement here is **code** unless it says **measured** or **inferred**. Measured
statements were checked on 2026-11-07 between 04:47 and 04:49 UTC in the unit-test stack. The method is in section 9,
and the observed responses are quoted in this file. Response examples have the exact shape the code returns
(measured, except the 401 example and the keys that section 4 marks in the cold path example, which are code). Ids,
names, times and numbers in the examples are made up unless a section says otherwise.

Contents:

1. Overview: base URL, authentication, authorization, requests and responses, headers, versions, errors
2. Resources: sandbox, template, host, usage
3. Endpoints
4. `timings`
5. `metadata.rules`
6. `metadata.idle_pause_s`
7. Event log records
8. Unclear or inconsistent in the code
9. How the measured claims were checked

## 1. Overview

### Base URL

sandredu is in the Keystone catalog as service type `sandbox`, service name `sandredu` (`docs/keystone.md`). Kolla
registers an `internal` and a `public` endpoint at the root of port 9070, with no path
(`kolla/ansible/roles/sandredu/defaults/main.yml:170-171,186-187`, `kolla/ansible/group_vars/sandredu.yml:8`). Every
path in this file is appended to that URL. The development server `sandredu-api` (`sandredu/cmd/api.py`) listens on
`[api] bind_host` and `[api] bind_port`, default `0.0.0.0` and `9070` (`sandredu/conf/__init__.py:28-29`).

The examples use two shell variables:

```sh
export SANDREDU=$(openstack endpoint list --service sandbox --interface public -f value -c URL)
export TOKEN=$(openstack token issue -f value -c id)
```

### Authentication

Send a project-scoped Keystone token in `X-Auth-Token`. keystonemiddleware's `auth_token` checks it before the request
reaches the API (`build_app`, `sandredu/api/app.py`). Three requests need no token: `GET /` and `GET /v1` (version
discovery, also Kolla's health check) and `GET /healthcheck` (oslo.middleware's healthcheck with its `[healthcheck]`
options, as other OpenStack APIs answer it; since 27784e8).

Without a valid token, keystonemiddleware answers with its own body, not sandredu's error format:

```
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Keystone uri="https://keystone.example:5000"
Content-Type: application/json

{"error": {"code": 401, "title": "Unauthorized", "message": "The request you have made requires authentication."}}
```

(code: keystonemiddleware 13.0.2 as installed in `.venv`, `keystonemiddleware/auth_token/__init__.py:684-696,715-730`.)
When it cannot reach Keystone, keystonemiddleware answers 503 (same file, line 769).

`[api] auth_strategy = noauth` is for tests only. The API then reads the caller from the `X-Project-Id`, `X-User-Id`
and `X-Roles` headers, with the defaults `noauth-project`, `noauth-user` and `admin,member,reader` (`API._context`,
`sandredu/api/app.py:341-348`).

### Authorization

Each operation checks one oslo.policy rule (`sandredu/common/policies.py`). Operators override them in `policy.yaml`.
The defaults use three personas (`sandredu/common/policies.py:8-12`):

| Persona | Check string |
|---|---|
| admin | `role:admin` |
| project member | `role:member and project_id:%(project_id)s` |
| project reader | `role:reader and project_id:%(project_id)s` |

`project_id` in the check is the sandbox's or the template's project for an operation on one existing object, and
the caller's project otherwise (`authorize`, `sandredu/common/policy.py:31-35`). A failed check answers 403 with the
detail `Forbidden: policy <rule name>` (measured).

All rules have `scope_types=["project"]`. With the installed oslo.policy 6.0.1, a system-scoped or domain-scoped token
fails the scope check, and `authorize` turns that into a 403 (code: `oslo_policy/policy.py:1121-1147`, which returns
false when `do_raise` is false; inferred for sandredu, not run).

A sandbox of another project answers 404, not 403, to every caller without the `admin` role, before the policy check
(`API._sandbox`, `API._where_is`, `sandredu/api/app.py:362-382`). This hides whether the id exists, as Nova does for
servers (measured: `GET` and exec from another project both answered 404).

Two fields of a sandbox go only to callers that pass the `context_is_admin` rule (default `role:admin`, overridable in
`policy.yaml`; `policy.is_admin`, `sandredu/common/policy.py:26-28`): `host` (P29) and `fault_details` (P28). Section 2
has both.

| Rule | Default | Endpoint |
|---|---|---|
| `sandredu:sandbox:create` | admin or member | `POST /v1/sandboxes` |
| `sandredu:sandbox:list` | admin or reader | `GET /v1/sandboxes` |
| `sandredu:sandbox:list:all_projects` | admin | `GET /v1/sandboxes?all_projects=1` |
| `sandredu:sandbox:get` | admin or reader | `GET /v1/sandboxes/{id}` |
| `sandredu:sandbox:delete` | admin or member | `DELETE /v1/sandboxes/{id}` |
| `sandredu:sandbox:exec` | admin or member | `POST /v1/sandboxes/{id}/exec` |
| `sandredu:sandbox:files` | admin or member | `GET` and `PUT /v1/sandboxes/{id}/files` |
| `sandredu:sandbox:action` | admin or member | `POST /v1/sandboxes/{id}/action` |
| `sandredu:sandbox:resize` | admin or member | `POST /v1/sandboxes/{id}/action` with `"action": "resize"` |
| `sandredu:sandbox:suspend` | admin or member | `POST /v1/sandboxes/{id}/action` with `"action": "suspend"`, as well as `sandredu:sandbox:action`; `"!"` turns suspend off (during an upgrade from before it) |
| `sandredu:sandbox:egress_rules` | admin or member | `POST /v1/sandboxes/{id}/action` with `"action": "egress_rules"`, as well as `sandredu:sandbox:action` |
| `sandredu:sandbox:volumes` | admin or member | `POST /v1/sandboxes/{id}/volumes`, `DELETE /v1/sandboxes/{id}/volumes/{volume_id}` |
| `sandredu:sandbox:events` | admin or reader | `GET /v1/sandboxes/{id}/events` |
| `sandredu:usage:get` | admin or reader | `GET /v1/sandboxes/{id}/usage`, `GET /v1/usage` |
| `sandredu:usage:list:project_id` | admin | `GET /v1/usage?project_id=` naming another project than the token's |
| `sandredu:template:create` | admin or member | `POST /v1/templates` |
| `sandredu:template:publicize` | admin | `POST /v1/templates` with `visibility: public` or with `local_path` |
| `sandredu:template:get` | admin or reader | `GET /v1/templates`, `GET /v1/templates/{id}` |
| `sandredu:template:delete` | admin or member | `DELETE /v1/templates/{id}` |
| `sandredu:host:list` | admin | `GET /v1/hosts` |
| `sandredu:host:update` | admin | `PATCH /v1/hosts/{name}` |

"member" and "reader" mean a member or reader of the project in the check. Readers can read the event log but not
files: `files` is a member rule.

### Requests and responses

- Request bodies are JSON objects. The API does not look at `Content-Type`: it parses any non-empty body as JSON and
  treats an empty body as `{}` (`API._body`, `sandredu/api/app.py:350-360`). A body that is not JSON, or JSON that is
  not an object, answers 400 (measured). `PUT .../files` is the exception: its body is the raw file.
- Fields the API does not know are ignored, with two exceptions: `PATCH /v1/hosts/{name}` refuses them, and
  `POST .../action` without `action` takes the first key as the action.
- Responses are JSON with `Content-Type: application/json` (measured), except 204 responses (no body) and
  `GET .../files` (raw bytes).
- Lists have no pagination, sorting or filter parameters. Sandboxes and templates come oldest first, hosts by name.
- Timestamps are UTC without a zone, written by Python's `str(datetime)` because `_json` serializes with
  `default=str` (`sandredu/api/app.py:50-57`): for example `2026-11-07 04:47:51.635307` (measured). There is no `T`
  and no `Z`, and Python leaves the fraction out when it is zero.
- Only the methods listed for a path exist. Another method on a known path answers 405 with an `Allow` header (since
  commit e99a4ff; unit test `test_input_validation_answers_400_and_keeps_warm_vms`); a trailing slash answers 404
  (measured: `GET /v1/`).

### Headers

| Header | Direction | Meaning |
|---|---|---|
| `X-Auth-Token` | request | Keystone token |
| `OpenStack-API-Version: sandbox 1.0` | JSON responses | set by `_json` |
| `Vary: OpenStack-API-Version` | JSON responses | set by `_json` |
| `x-openstack-request-id` | every response | the request id, from oslo.middleware's `RequestId`, the outermost middleware in `build_app` |
| `Server-Timing` | every response but the health check | where this API's time went (`sandredu/common/reqtimer.py`): `total`, `pre`, `app`, `db`, `agent`, `conductor`, `slot`, `wake`, `cpu`, `other` as `name;dur=ms`; then the parts inside them that have names of their own, when the request had them: the database's `commit`, `rollback` and `ping` (inside `other`: not cursor statements), and a pause's or resume's `owner`, `pause` or `unpause`, `clock` and `hostagent` (inside `agent`); and `db;desc="N queries, M connects, C commits, R rollbacks (U not sent), P pings (S skipped)"`. A request of 30 ms or more is logged with the same, its last words `; database: ...` and `; parts: ...` (redu's speed plan of 4 Dec 2026, its timers) |

The two version headers are missing from 204 responses and from the file download, which do not go through `_json`
(measured).

The request id is also in the event log, in the `request_id` field of `sandbox.claim` and `exec.request` records:
`RequestId` puts it in the WSGI environment as `openstack.request_id`, and oslo.context reads it from there into the
request context the API passes on (code: oslo.middleware 8.2.0 `oslo_middleware/request_id.py:67-76`, oslo.context
6.5.0 `oslo_context/context.py:60`).

### Versions

One version, `v1`, with `min_version` and `max_version` both `1.0` (`API_VERSION_MIN`, `API_VERSION_MAX`,
`sandredu/api/app.py:41-42`). There are no microversions: the API ignores an `OpenStack-API-Version` request header.

### Errors

Errors use one body, built by `_error` (`sandredu/api/app.py:60-64`):

```json
{
  "errors": [
    {
      "status": 404,
      "title": "SandboxNotFound",
      "detail": "Sandbox 43fb43a4-afff-4677-b25d-040e6a115e34 could not be found"
    }
  ]
}
```

| Field | Type | Meaning |
|---|---|---|
| `status` | integer | the HTTP status again |
| `title` | string | the class name for sandredu exceptions (`Invalid`, `Forbidden`, `NotFound`, `SandboxNotFound`, `TemplateNotFound`, `Conflict`, `QuotaExceeded`, `NoValidHost`); `Sandbox error` for errors from the sandbox's owner process; otherwise `Not Found`, `Gateway Timeout` or `Internal Server Error` |
| `detail` | string | the first line of the message, for example `Invalid request: 'template' (name or id) is required`. The same line for every caller, admins included; where a sandredu error says more (the name of a host, for one), the API logs it under the request id ("Host names in errors" below) |
| `code` | string, owner-process errors only | `denied`, `invalid_state`, `suspended`, `saved`, `gone`, `guest`, `internal` or `start_failed` |

The list always has one element. The body has no request id; use the `x-openstack-request-id` header.

An owner-process error, here a rule that refused an exec (measured):

```json
{"errors": [{"status": 403, "title": "Sandbox error", "detail": "not here", "code": "denied"}]}
```

Status codes (`API.__call__`, `_remote_error`, `sandredu/common/exception.py`):

| Status | When |
|---|---|
| 200 | success, except the next two rows |
| 201 | `POST /v1/sandboxes`, `POST /v1/templates` |
| 204 | `DELETE /v1/sandboxes/{id}`, `DELETE /v1/templates/{id}` |
| 400 | `Invalid`: the body is not a JSON object, a required field or query parameter is missing, a number is not one or out of range (the detail names the bounds, for example `limit must be at least 1`), `metadata.idle_pause_s` or `metadata.rules` is malformed, `env`, `stdin` or `cwd` has the wrong type, `argv` is not a non-empty list, a file `mode` is not octal, the action is unknown, the `PATCH` body is not `{"disabled": true}` or `{"disabled": false}` |
| 401 | keystonemiddleware: no token or a bad token |
| 403 | `Forbidden`: a policy check failed. Code `denied`: a sandbox rule refused the call |
| 404 | `Not Found`: no route. `SandboxNotFound`, `TemplateNotFound`, `NotFound` (host). Code `gone`: no owner process for the sandbox on its host |
| 409 | `Conflict`: the sandbox is not `running`, `paused` or `suspended` (exec, files, action), the template is not `active`, a template name is already used in the project, or a compare-and-set update lost. Code `invalid_state`: the owner process is in the wrong state, for example exec on a paused sandbox. Code `suspended`: the sandbox is suspended and the call does not wake it (a pause); resume it first. A snapshot or a fork of a suspended sandbox is refused by the API itself, without a code |
| 413 | `QuotaExceeded` (`sandredu/common/quota.py:enforce`); a request body over `[oslo_middleware] max_request_body_size` (16 MiB) or a file over 12 MiB less 64 KiB |
| 429 | `TooManyRequests`: the project has `[api] max_execs_per_project` execs running in this API process and none ended within `[api] exec_slot_wait_ms` (2 s), or the sandbox has `[agent] max_execs_per_sandbox` |
| 500 | everything else, including the 500 cases in section 8. The detail names the error's class only (as Nova does), not its message; the API log has the message under the request id |
| 502 | code `guest`: the agent inside the VM returned an error, for example for a missing file |
| 503 | code `saved`: the sandbox is saved for its host's maintenance (decision D20) and comes back when it is restored, usually within minutes: try again later |
| 503 | `NoValidHost`: no host can take a cold create (the detail names no host; the API log has the hosts). `AgentUnavailable`: the sandbox's host has not reported within `[conductor] host_down_after_s` (60 s), so the call is refused at once instead of waiting for the RPC timeout; the detail says for how long, not which host (`AgentAPI._check_up`; the API log names it). `HostMisconfigured`: the host lacks something sandredu needs, for example a port Neutron could not bind there. `Service Unavailable`: Placement, Neutron, Glance, Keystone or the database did not answer (the detail names no address; the API log has it). keystonemiddleware also answers 503 when Keystone is down |
| 504 | `Gateway Timeout`: a call to the agent or the conductor timed out (`oslo_messaging.MessagingTimeout`) |

Owner-process codes map to statuses in `_remote_error` (`sandredu/api/app.py`): `denied` 403, `invalid_state` 409,
`suspended` 409 (an exec or a file call answers it only when another suspend lands between the wake it caused and its
second try: the API wakes the sandbox and asks again once), `gone` 404, `guest` 502, any other code 500. `Denied` (403) is defined in `sandredu/common/exception.py` but nothing
raises it.

**Errors that crossed oslo.messaging RPC.** Over RPC with the AMQP driver (RabbitMQ), oslo.messaging rebuilds an
error as a subclass named `<Class>_Remote` and appends the remote traceback to its message (code: oslo.messaging
18.3.1, `oslo_messaging/_drivers/common.py:201-250`). `_remote_error` (`sandredu/api/app.py`) maps such an error by
its original class name and returns only the first line of its message, so the table above holds for RPC, the
direct data path and errors raised in the API alike (unit tests `test_remote_exceptions_as_oslo_messaging_rebuilds_them`
and `test_remote_sandredu_exceptions_through_the_api`). Before commit e99a4ff, a rule denial over RPC answered 500
with `ShimError_Remote` and the remote traceback in `detail` (measured by this document's first version). Until
commit 76351d3, `API.__call__` still sent sandredu exceptions (subclasses of `SandreduException`, which the rebuilt
`<Class>_Remote` classes are) past `_remote_error`: a cold create's `NoValidHost` from the conductor answered 503
titled `NoValidHost_Remote` with the conductor's traceback (measured on both releases on 2026-11-07: in the
2026.2 burst of 08:34, `docs/measurements/vm_burst_10x5_claim_regression.json`, and on 2025.1 at 10:55).

**A sandbox's `fault`** (proposal P28 in ../decisions.md; `sandbox_view`,
`sandredu/common/faults.py`). A failed cold build marks the sandbox `error` with a fault. Until 2026-11-14 that was
the RPC error's whole text, which through the AMQP driver carries the agent's traceback (its file paths and code
lines), and every reader of the sandbox got it (seen in the test VM as admin; **measured**: the unit tests in
`tests/unit/test_faults.py`, which pass the error through oslo.messaging's own serializer pair, fail on the code
before). Now `fault` is one line of at most 255 characters for everyone who can see the sandbox:

| The error | `fault` |
|---|---|
| sandredu's own, in its words: `SandreduException` and its subclasses, `ShimError`, `EngineError`, `GuestError` | its class and the first line of its message, for example `EngineError: qemu did not start: ...` |
| a dependency that did not answer (the 503 row above) | its class and the 503's detail, without the address |
| an RPC timeout (`MessagingTimeout`) | its class and the 504's detail |
| anything else: Python's errors, other libraries' (their messages can name paths, URLs, SQL or command lines) | its class and `unexpected error`, as Nova shows the class alone |

Admins (the `context_is_admin` rule) also get `fault_details` when the error says more than that line: its whole text
with the remote traceback (absent otherwise, as Nova shows a fault's `details`). A sandbox that failed before keeps its
old text: members get its first line, which never holds the traceback, and admins the rest. A volume's `fault` says
what the answer to its attach or detach said, its first line, so it carries no traceback (unit test
`test_a_volume_fault_carries_no_remote_traceback`, which also passes on the code before).

**Host names in errors** (proposal P30 in ../decisions.md; `SandreduException` in
`sandredu/common/exception.py`, `_error_parts`). Until 2026-11-14 the first line of some errors named a sandredu
host, so members read it as an answer's `detail` and, after a failed cold build, in the sandbox's `fault`
(**measured**: the unit tests in `tests/unit/test_error_hosts.py` fail on the code before, each at a member's answer,
fault or first line that named the host). Now these errors say "its host" or "the host this sandbox was placed on" on
their first line and name the host on a later line:

| Error | The first line now | On the later line |
|---|---|---|
| `AgentUnavailable` (503) | `The sandbox's host agent did not answer: its host has not reported for <n> s and its agent does not answer` | the host, `[conductor] host_down_after_s`, and the data path's refusal with the agent's address |
| `NoValidHost` (503), Placement offered only hosts the create cannot use | `No host can run this sandbox: Placement offered for <size> only hosts this create cannot use (fewer than <n> volume slot(s) for <engine>)` | the hosts Placement offered |
| `NoValidHost`, the decision seam took none | `No host can run this sandbox: the decision seam chose none of the hosts Placement offered` | the hosts, and the seam's choice and reason |
| `NoValidHost`, Placement refused every allocation | `No host can run this sandbox: Placement refused the allocation on each of the <n> host(s) it offered` | each host and Placement's answer |
| `NoValidHost`, the host does not run the engine | `No host can run this sandbox: engine <engine> is not enabled on the host this sandbox was placed on` | the host and the engines it runs |
| `Conflict` (409) of a resize | `Conflict: <n> vCPUs and <m> MiB do not fit on the host sandbox <id> runs on` | the host and Placement's answer |
| `HostMisconfigured` (503) | `The sandbox host is not set up for sandredu: Neutron could not bind port <id> to the sandbox's host (binding:vif_type <type>)` | the host, and that it must be an OVN chassis of that name |
| `Invalid` (400) of a volume attach | `Invalid request: sandboxes of engine <engine> cannot have volumes on the host this sandbox runs on: volumes are off there, or the engine cannot attach volumes yet` | the host and its `[<engine>] volume_slots` |

The answer carries the first line to every caller, admins included, as before. The API logs the whole message on
one line, `answered <status> <class>: <first line> | <later lines>`, at WARNING for a 5xx and INFO for a 4xx, under
the request id the answer's `x-openstack-request-id` header carries (oslo.log puts the request id before a record's
first line only, hence one line; code: oslo.log 8.3.2 `oslo_log/formatters.py:529-565`). A failed cold build keeps
the whole message in its row: members read its class and first line in `fault`, admins the later lines in
`fault_details`. Admins also read the sandbox's `host` (P29). The conductor's and the agent's logs keep errors their
RPC methods raised, whole (code: oslo.messaging 18.3.1 `oslo_messaging/rpc/server.py:190-192`).

## 2. Resources

### Sandbox

`sandbox_view` (`sandredu/api/app.py:70-93`) returns these fields:

| Field | Type | Meaning |
|---|---|---|
| `id` | string | UUID |
| `name` | string or null | from the create request; not unique |
| `status` | string | see the next table |
| `project_id` | string | owner project |
| `user_id` | string | user who created it |
| `template_id` | string | template it came from |
| `engine` | string | engine it runs on, for example `firecracker` or `cloud-hypervisor` (the default seam uses the template's) |
| `host` | string | admins only (the `context_is_admin` rule); absent for everyone else: the internal name of the sandredu host it runs on (see below) |
| `vcpus` | integer | size chosen by the decision seam |
| `memory_mb` | integer | same |
| `disk_gb` | integer | same |
| `network_id` | string or null | Neutron network of its port |
| `port_id` | string or null | Neutron port |
| `ip_address` | string or null | the port's address |
| `timeout_s` | integer | lifetime in seconds; 0: no end (decision D20) |
| `expires_at` | timestamp or null | when the conductor deletes it; null: no end, it lives until it is deleted |
| `created_at` | timestamp | when the row was made. For a claimed warm VM, when the warm VM was made, before the create request (measured) |
| `claimed_at` | timestamp | when a create request took it |
| `metadata` | object | as given at create |
| `fault` | string or null | why the sandbox is in `error`, for example a failed build or a lost owner process: one line of at most 255 characters, never a traceback (section 1, "A sandbox's `fault`"); null otherwise |
| `fault_details` | string | admins only (the `context_is_admin` rule), and only when the error says more than `fault`; absent otherwise: the error's whole text, with the remote traceback, up to 2000 characters (its start and its end) |
| `volumes` | list of objects | its Cinder volumes, attached at create or since: `volume_id`, `mount_path`, `guest_device` (`vdc` for the first slot), `formatted`, `status` (`attaching`, `attached`, `detaching`, or `error` with a `fault`); [../volumes.md](../volumes.md) |
| `net_rate_mbit` | integer or null | its bandwidth cap in Mbit/s each way, as its owner process set it; null: none ([../net-rate.md](../net-rate.md)) |
| `traffic` | object or null | `GET /v1/sandboxes/{id}` only: `sent_bytes` and `received_bytes`, the bytes through its NIC from the guest's side (frames, Ethernet headers included), read live from its tap0's counters, counted since its start (a warm VM: its claim) and only ever growing. Null in lists and other answers, for a sandbox not running, paused or suspended, and when its host does not answer within 3 s ([../net-rate.md](../net-rate.md), "A live byte count") |
| `resize` | object or null | the sizes a resize may ask: `min_vcpus`, `max_vcpus`, `min_memory_mb`, `max_memory_mb`, `memory_step_mb` (memory in steps of it above `min_memory_mb`), the range its VM was built with, from the size it was created at (a fork's: its parent's); null when it cannot be resized or was created before 21 Nov 2026 ([../elastic.md](../elastic.md), "The range") |
| `timings` | object | only in the `POST /v1/sandboxes` response (section 4) |

The database also keeps `decision`, `deleted_at` and the stored timings (`sandredu/db/models.py`). The API does not
return them.

**A sandbox's `host`** (proposal P29 in ../decisions.md). The name of the sandredu host a sandbox
runs on goes to admins only, in every answer that carries the sandbox (create, list, show and resize), as Nova shows
a server's host only under its admin-default extended attributes policy (code:
`nova@stable/2026.2:nova/policies/extended_server_attributes.py:27`). Until 2026-11-14 every reader of the sandbox got
it, project readers and members included (**measured**: the unit tests in `tests/unit/test_sandbox_host.py` fail on
the code before). Nova also gives every reader `hostId`, a hash of the host's name and the project's id (code:
`nova@stable/2026.2:nova/api/openstack/compute/views/servers.py:302,604-607`); sandredu gives members nothing in its
place, since nothing it offers them needs to tell two sandboxes' hosts apart (no affinity rules or server groups).

Statuses the API returns (`sandredu/db/models.py`, `LIVE_STATUSES` in `sandredu/db/api.py`):

| Status | Meaning |
|---|---|
| `building` | a cold create is building it |
| `claiming` | a warm claim is in progress |
| `running` | claimed. A sandbox that idle pause paused also shows `running` (section 6) |
| `paused` | paused with `POST .../action` |
| `suspended` | suspended to disk with `POST .../action` (decision D14, item 4) or by the host after an idle pause (`[agent] idle_suspend_s`): its memory and disks are on its host's disk and its VM is gone, so it holds no memory and its vCPUs and memory are not booked; it wakes on a resume or on its next exec or file call, and, when idle pause had put it to sleep, on inbound traffic (`vm.resumed` reason `inbound traffic`; docs/wake-on-traffic.md) |
| `deleting` | a delete is in progress |
| `error` | a build failed, or its owner process disappeared (`ConductorManager.report_host`) |

The API never returns `deleted` rows, and never returns warm VMs, ready (`warm`) or still being built (`building`
rows that belong to no project) (`sandbox_list`, `sandredu/db/api.py:302-315`; `API.sandbox_list`).

### Template

`template_view` (`sandredu/api/app.py:115-118`) returns these fields:

| Field | Type | Meaning |
|---|---|---|
| `id` | string | UUID |
| `name` | string | unique within its project (`uniq_templates0project_id0name`, `sandredu/db/models.py:40`) |
| `project_id` | string | owner project |
| `visibility` | string | `private` or `public` |
| `engine` | string | engine that runs it |
| `rootfs_image_id` | string or null | Glance image of the root file system |
| `kernel_image_id` | string or null | Glance image of the kernel |
| `boot_args` | string | kernel command line |
| `warmup` | list or null | commands run before the snapshot, as a list of argv lists |
| `vcpus` | integer | default size of its sandboxes |
| `memory_mb` | integer | same |
| `disk_gb` | integer | same |
| `status` | string | `active`, or `deleted` after a delete |
| `created_at` | timestamp | |
| `elastic` | object or null | its limits for live resizes (`docs/elastic.md`): `max_vcpus`, `min_memory_mb`, `max_memory_mb`, as the API checks them; a create may ask any size inside them, and each sandbox's own range is its `resize`; null when it has none (21 Nov 2026) |

`local_path` and `extra` are stored (`sandredu/db/models.py:30,37`) but not returned (`extra.elastic` is, as `elastic`).

### Host

The host row as its agent last reported it (`sandredu/db/models.py:43-59`):

| Field | Type | Meaning |
|---|---|---|
| `name` | string | the agent's `[DEFAULT] host` |
| `engines` | list | engines the agent runs |
| `fingerprints` | object | engine name to the engine's host fingerprint (`Engine.host_fingerprint`) |
| `compute_rp_uuid` | string or null | Nova's compute node resource provider |
| `sandredu_rp_uuid` | string or null | sandredu's child resource provider |
| `capacity` | object | `disk_gb` and `slots`, from `[agent] disk_gb` and `[agent] max_sandboxes`, and what else the agent reports; among it `sandboxes_cpu_max`, the cap on all of the host's sandboxes together in effect (`[agent] sandboxes_cpu_share`, the VMs' parent cgroup's `cpu.max`: `"600000 100000"` is 6 CPUs, `"max 100000"` none), null while its agent does not know it (no sandredu-vmm, or one from before it); absent from an agent from before it |
| `snapshots` | object | the agent's local template snapshots, directory name to `true` (`TemplateStore.list_snapshots`) |
| `data_url` | string or null | the agent's direct data path URL |
| `disabled` | boolean | true while the host is drained |
| `saved_sandboxes` | integer or null | in `GET /v1/hosts`: sandboxes saved for the host's maintenance and not restored yet (decision D20); null from an agent before it |
| `maintenance` | boolean or null | in `GET /v1/hosts`: its agent refuses new sandboxes while a save runs or saved ones wait for their restore |
| `last_seen` | timestamp | last agent report |
| `created_at` | timestamp | first agent report |

`GET /v1/hosts` adds three fields; see that endpoint.

### Usage

What a sandbox used since its claim, for billing by busy time (decision D14, item 3; `usage_view`,
`sandredu/api/app.py`; the row is `SandboxUsage`, `sandredu/db/models.py`, migrations 0014 and 0015). Its owner process counts the totals; the agent
sends them to the conductor at every usage tick (`[agent] usage_interval_s`) and once more at the destroy, and the
conductor writes them to the database. So they outlive the VM, an agent restart, the sandbox's delete and the purge of
its row (until `[conductor] purge_usage_after_days`, 90 by default, after they became final).

| Field | Type | Meaning |
|---|---|---|
| `sandbox_id` | string | the sandbox |
| `project_id`, `user_id` | string | its owner at the claim |
| `since` | timestamp | the claim (ISO 8601 UTC with milliseconds and `Z`) |
| `at` | timestamp | when its owner process read these totals: how fresh they are (for a deleted sandbox, never after its delete plus 2 x `[data_path] max_skew_s`) |
| `final` | boolean | true once the sandbox is destroyed and its totals frozen |
| `vcpus`, `memory_mb` | integer | its size now (a resize changes it); after its row's purge, its size at the last reading |
| `cpu_seconds` | number | its VM's CPU time (busy time) over every VM process it had (a wake from a suspend starts a new one), the VMM's own small overhead included |
| `paused_seconds` | number | seconds its vCPUs were stopped: paused (by the API, a rule, an idle pause) or suspended |
| `suspended_seconds` | number | the part of `paused_seconds` it was suspended to disk, holding no memory |
| `wall_seconds` | number | seconds since the claim |

Totals are cumulative and never go down: the conductor keeps the larger of each total and the later `at` whatever
order readings come in (`db.usage_record`), so a reader that misses a read loses nothing (the next read has it) and
bills the difference between two reads. Before its first tick a sandbox answers zeros with `at` equal to `since`,
both its row's `claimed_at`; from the first tick `since` is its owner process's own time of the claim, a few
milliseconds later.
No usage counts past a sandbox's delete: a reading its VM sent after the delete (its host was cut off and kept it
running) is cut back to the delete plus 2 x `[data_path] max_skew_s` (120 s by default) before it is written: that
time as `at`, wall time from the claim to it, CPU time no more than every vCPU busy until it (`db.usage_record`).
`final` rows change no more, with one exception: when no final reading came within an hour of the delete (its host was
down), the conductor freezes the row with the last reading (`ConductorManager.reconcile`), and a final reading that
still comes later is taken, cut back the same way; it can only raise the totals, and its write puts the row in the
next `GET /v1/usage?since=`. The freeze keeps `at`, since the totals were read then: `final` turns true at the same
`at` it had, so a reader that keeps the last `at` it saw takes `final` at an equal `at` too.

## 3. Endpoints

### GET /healthcheck

No token. 200 while the process serves; 503 when a `[healthcheck]` backend says so, for example
`backends = disable_by_file` with the file at `disable_by_file_path` present (to take an API process out of a load
balancer). oslo.middleware's Healthcheck, mounted at this path (`build_app`, `sandredu/api/app.py`).

### GET /

Version discovery. No token, no policy check.

```sh
curl -s "$SANDREDU/"
```

Response 200:

```json
{
  "versions": [
    {
      "id": "v1",
      "status": "CURRENT",
      "min_version": "1.0",
      "max_version": "1.0",
      "links": [{"rel": "self", "href": "https://sandbox.example:9070/v1"}]
    }
  ]
}
```

`href` is the scheme and host the API sees (`req.host_url` in `API._v1`, `sandredu/api/app.py:437-440`) plus `/v1`,
with no path prefix. Behind a proxy that ends TLS it says `http`, unless `[oslo_middleware]
enable_proxy_headers_parsing = True` lets `HTTPProxyToWSGI` apply `X-Forwarded-Proto` (inferred from oslo.middleware
8.2.0 `oslo_middleware/http_proxy_to_wsgi.py:72`, not run).

Errors: none of its own.

### GET /v1

The same for one version. No token, no policy check.

```sh
curl -s "$SANDREDU/v1"
```

Response 200:

```json
{
  "version": {
    "id": "v1",
    "status": "CURRENT",
    "min_version": "1.0",
    "max_version": "1.0",
    "links": [{"rel": "self", "href": "https://sandbox.example:9070/v1"}]
  }
}
```

`GET /v1/` answers 404 (measured).

### POST /v1/sandboxes

Create a sandbox. The call returns when the sandbox runs.

Policy: `sandredu:sandbox:create`, default admin or project member.

Request body:

| Field | Type | Required | Meaning |
|---|---|---|---|
| `template` | string | this or `snapshot` | template name or id: one of your project's templates or a public one |
| `snapshot` | string | this or `template` | a snapshot of your project's (decision D14): the sandbox has its template, engine and size (other `vcpus`, `memory_mb`, `disk_gb` or `template`: 400), starts on its host from its memory and disks (the cold path), and gets no volumes at create (400) |
| `name` | string | no | free-form name |
| `vcpus` | integer | no | requested vCPUs. The decision seam chooses the final size. The default seam takes the request, else the template, else `[seam] default_vcpus` (`DefaultSeam.size`, `sandredu/seam/default.py`) |
| `memory_mb` | integer | no | requested memory, same rule (`[seam] default_memory_mb`) |
| `disk_gb` | integer | no | requested scratch disk, same rule (`[seam] default_disk_gb`). More than the template's scratch disk (4 GiB) is grown at the claim: the VMM grows the device and the guest agent grows the filesystem online (`Shim._grow_scratch`; event `disk.grown`, timing `grow_scratch_ms`). A template whose guest agent cannot grow it keeps 4 GiB and logs `disk.not_grown`. On the warm path the larger disk is booked in Placement first (`grow_disk_allocation`, timing `disk_allocation_ms`); if it does not fit on that host the warm VM goes back to the warm set and the create takes the cold path. It counts against the `sandbox_disk_gb` quota |
| `network_id` | string | no | Neutron network. Default `[neutron] sandbox_network_id`. Another network must be the caller's own or shared (admins: any); otherwise 404, as in Neutron (`_check_network`, `sandredu/api/app.py`) |
| `security_groups` | list of strings | no | security groups of the caller's (or shared with it), names or IDs, for a sandbox on a network of the caller's: needs `network_id`, 400 on the cloud's sandbox network (whose ports all get its egress-only group). Without it a port on the caller's network gets the project's default group. Unknown or hidden groups answer 404, a name two groups share 409; checked with the caller's token (`_network_request`, `sandredu/api/app.py`) |
| `volumes` | list of objects | no | Cinder volumes of the caller's to attach and mount: `{"id", "mount_path", "format"}`, checked as the caller in Cinder (404, 409 when not `available`, 400 when encrypted or multiattach; each volume once, its id taken as Cinder spells it), at most as many as a host of the template's engine has slots for (400); the sandbox goes only to a host with that many slots (503 when none has room). A create with volumes takes the cold path. [../volumes.md](../volumes.md) |
| `port_id` | string | no | a Neutron port of the caller's to use, as Nova's `--port`: its network, fixed IP, MAC, security groups and anything else Neutron puts on a port. It must be free (no `device_id` or `device_owner`: 409), have an IPv4 address, and not be on the cloud's sandbox network (400); `network_id`, if given, must be its network; not together with `security_groups` (set them on the port). The agent binds it to its host (`device_owner` `sandredu:user-port`) and releases it, unbound, when the sandbox goes: it is never deleted |
| `timeout_s` | integer | no | lifetime in seconds from the create, at most `[api] max_lifetime_days` (365 days, 31536000 s, by default; 30 days until 30 Nov 2026). Default `[conductor] default_timeout_s` (3600), cut to that cap. The sandbox is deleted when it ends; `extend` keeps it longer, within the same cap. Where `[api] max_lifetime_days` is 0 (no cap, decision D20): 1 to 2147483647, or 0 for no end (its `expires_at` null: the reconciler never deletes it). With a cap, and on an API from before D20, 0 answers 400 |
| `net_rate_mbit` | integer or null | no | bandwidth cap: whole Mbit/s (10^6 bits) from 1 to 10000, the same each way on the sandbox's NIC, set before its VM runs on every path it starts by (Firecracker's rate limiters). Null or absent: none, as before. 400 for another value or an engine that cannot cap (all but `firecracker`). A sandbox from a snapshot has only the cap it names; a fork keeps its parent's ([../net-rate.md](../net-rate.md)) |
| `env` | object | no | environment variables, string to string, for every command run in the sandbox. Names are non-empty and hold no `=` or NUL, values are strings without NUL, 64 KiB at most in all; anything else is 400 before a warm VM is claimed (`_env`, `sandredu/api/app.py`) |
| `metadata` | object | no | stored and returned as given. Two keys mean something: `rules` (section 5) and `idle_pause_s` (section 6) |
| `signals` | object | no | free-form hints for the decision seam (`SandboxRequest.signals`, `sandredu/seam/base.py:28`). The default seam ignores them. Not stored |

The API checks every field before it claims anything, and answers 400 for a bad one: `vcpus` (1 to 64),
`memory_mb` (128 to 262144), `disk_gb` (1 to 2048), `timeout_s` (1 s to `[api] max_lifetime_days`, 365 days by
default), `env` (above), `metadata.rules`
(section 5) and `metadata.idle_pause_s` (section 6). A `network_id` must be the default sandbox network, one of the
caller's project, or a shared one (admins: any); any other answers 404 (`_check_network`; since b5ef99a).
`security_groups` and `port_id` are checked as the caller in Neutron (above). A create on a network other than the
cloud's sandbox network, which both imply, takes the cold path: warm VMs and the port pool exist only there. With
`[api] warm_network_attach` on (off by default), such a create without volumes and not from a snapshot takes a warm VM
too, and the VM's agent moves it onto a port of that network at the claim, the port made as the cold path makes it
([../warm-networks.md](../warm-networks.md), section 5).

What happens (`API.sandbox_create`, `sandredu/api/app.py:443-564`):

1. Checks: the policy; the template lookup, cached per API process for `[api] template_cache_s` (10 s); the template
   must be `active`; the fields above and the network; the size from the decision seam; the quota when `[quota]
   driver = unified_limits` (one sandbox, its vCPUs, its memory and its disk against Keystone unified limits,
   `sandredu/common/quota.py:enforce`).
2. Warm path, tried when `network_id` is absent or equals `[neutron] sandbox_network_id`
   (`sandredu/api/app.py:479-481`): the API takes a warm VM with the same template, `vcpus` and `memory_mb` through a
   compare-and-set update (`sandbox_claim_warm`, `sandredu/db/api.py:376-446`), then asks the agent on its host to
   claim it: resume it and hand it `env`, `metadata.rules` and `metadata.idle_pause_s`. A size that differs from the
   warm VMs' shape always takes the cold path. With `[api] warm_network_attach` on, also for another network, on
   hosts whose agent reports `network_attach` in its capacity: the agent first moves the VM's namespace onto a port of
   that network, in a call of its own under `[api] warm_network_attach_timeout_s` (35 s), then claims it under
   `[api] warm_claim_timeout_s`; if the move is refused with nothing on the host changed (`AttachRefused`), the VM
   goes back to the warm set and the create takes the cold path; on any other failure the VM is deleted, and the
   create takes the cold path, except on the caller's own port (`port_id`), where it answers the error in fixed words
   (what the cloud's services said is in the API's log, never in the answer)
   ([../warm-networks.md](../warm-networks.md), sections 5 and 5a). A move whose conntrack flush fails is a failed
   move, whatever the port (one with port security off or with allowed address pairs included).
3. Cold path, when no warm VM fits or the warm claim failed: the conductor places, builds and claims a new VM
   (`ConductorManager.create_sandbox`, `sandredu/conductor/manager.py:122-188`). The API waits up to
   `[api] create_timeout` (60 s). If a warm claim failed, the API first marks that warm VM `error`, then deletes it
   before the cold path, or after the answer when its agent is unavailable or timed out (`sandredu/api/app.py:509-527`).

`env` is written in the guest to `/run/sandredu-env` at claim time and added to the environment of every later exec
(`guest/src/main.rs:338-341,459-470`), except the guest's volume scripts: they get none of it, only the guest agent's
own `PATH`, `TMPDIR=/tmp` and `LC_ALL=C` (`env -i`; `VOLUME_SCRIPT_ENV` and `volume_script`, `sandredu/shim/core.py`).
The loader of `/usr/bin/env` reads it before `env -i` clears it: the scripts close the descriptors 3 to 9 first, and a
script that did not run (`LD_TRACE_LOADED_OBJECTS`) makes the attach or detach fail (502) instead of passing for done.
It is not stored in the database and not written to the event log.

After the create, a project that was near a limit at the check (fewer than `[quota] recheck_headroom`, 10, creates
of that size left) is checked again; if concurrent creates overran the limit, the API deletes this sandbox and
answers 413 (`recheck`, `sandredu/common/quota.py`; since 532b429).

`timeout_s` sets `expires_at` (null for `timeout_s` 0, no end). The conductor's reconciler runs every
`[conductor] reconcile_interval` (60 s) and deletes `running`, `paused`, `suspended` and `error` sandboxes past
`expires_at`, never one whose `expires_at` is null (`ConductorManager.reconcile`; unit test
`test_the_reconcile_never_ends_a_sandbox_with_no_end`;
`error` since 71fcffc). The action `extend` moves it later (`POST /v1/sandboxes/{id}/action`).

Example:

```sh
curl -s -X POST "$SANDREDU/v1/sandboxes" \
  -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"template": "node", "name": "demo", "timeout_s": 900,
       "env": {"GREETING": "hi"}, "metadata": {"idle_pause_s": 300}}'
```

Response 201 (warm path):

```json
{
  "sandbox": {
    "id": "43fb43a4-afff-4677-b25d-040e6a115e34",
    "name": "demo",
    "status": "running",
    "project_id": "6c1f0b7e9a2d4c58b1e3f5a7c9d2e4f6",
    "user_id": "a3e5c7d9f1b24680ace13579bdf02468",
    "template_id": "fc2c322a-a228-4af3-a000-d6ec215d4516",
    "engine": "firecracker",
    "vcpus": 1,
    "memory_mb": 512,
    "disk_gb": 4,
    "network_id": "5e0c2a1b-7d3f-4c9e-8a6b-2f1d0e9c8b7a",
    "port_id": "9b8a7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d",
    "ip_address": "10.0.20.15",
    "timeout_s": 900,
    "expires_at": "2026-11-07 05:02:51.673880",
    "created_at": "2026-11-07 04:31:10.204517",
    "claimed_at": "2026-11-07 04:47:51.673898",
    "metadata": {"idle_pause_s": 300},
    "fault": null,
    "timings": {
      "checks_ms": 3.3,
      "checks_detail_ms": {"policy": 0.4, "template": 0.1, "seam": 0.1, "quota": 2.7},
      "warm_db_claim_ms": 3.8,
      "agent_claim_ms": 7.6,
      "shim": {"resume_ms": 1.2, "guest_claim_ms": 3.9, "claim_total_ms": 5.9},
      "path": "warm",
      "api_total_ms": 21.4
    }
  }
}
```

An admin's answer also has `host`, after `engine` (section 2).

Errors:

| Status | When |
|---|---|
| 400 | the body is not a JSON object; no `template` (measured); `metadata.idle_pause_s` is not an integer from 0 to 86400 (measured); malformed `metadata.rules`, a non-numeric or out-of-range size, `env` that is not an object of strings (all checked before a warm VM is claimed; unit tests) |
| 403 | policy |
| 404 | `TemplateNotFound`: no visible template with that name or id (measured) |
| 409 | the template is not `active`, for example `Conflict: template node is deleted` (measured); `SandboxDestroyed`: the sandbox was deleted (by another request, or a cleanup) while its VM was built on the cold path (unit test) |
| 413 | quota, for example `Quota exceeded: Project p1 is over a limit for [Resource sandboxes is over limit of 0 due to current usage 0 and delta 1]` (measured with a fake Keystone enforcer) |
| 500 | other failures of the cold build |
| 503 | `NoValidHost` (a warm VM on a host that stopped reporting is dropped at once and the create goes cold) |
| 504 | the conductor did not answer within `[api] create_timeout` |

### GET /v1/sandboxes

List sandboxes.

Policy: `sandredu:sandbox:list`, default admin or project reader. With `?all_projects=1` (also `true` or `True`):
`sandredu:sandbox:list:all_projects`, default admin. Any other value of `all_projects` lists your project only
(`API.sandbox_list`, `sandredu/api/app.py`).

Filters, all optional and combined (`API._list_filters`):

| Parameter | Meaning |
|---|---|
| `status` | only these statuses; repeat it or separate with commas (`status=running,paused`) |
| `name` | only sandboxes of this name |
| `template` | only sandboxes of this template, name or ID (an unknown one lists nothing) |
| `metadata` | `KEY=VALUE` (the value compared as text) or `KEY` (present); repeat it, all must hold |
| `limit` | at most this many (1 to 1000); a full page adds `sandboxes_links` with `rel` `next` |
| `marker` | start after this sandbox (the last ID of the previous page); one not in the list answers 400 |

```sh
curl -s "$SANDREDU/v1/sandboxes" -H "X-Auth-Token: $TOKEN"
curl -s "$SANDREDU/v1/sandboxes?all_projects=1" -H "X-Auth-Token: $TOKEN"
curl -s "$SANDREDU/v1/sandboxes?status=running&metadata=agent=build-42&limit=50" -H "X-Auth-Token: $TOKEN"
```

Response 200: the sandboxes in every status except `warm` and `deleted`, oldest first, without `timings` (and
`host` and `fault_details` only for admins, the latter when there are details):

```json
{
  "sandboxes": [
    {
      "id": "43fb43a4-afff-4677-b25d-040e6a115e34",
      "name": "demo",
      "status": "running",
      "project_id": "6c1f0b7e9a2d4c58b1e3f5a7c9d2e4f6",
      "user_id": "a3e5c7d9f1b24680ace13579bdf02468",
      "template_id": "fc2c322a-a228-4af3-a000-d6ec215d4516",
      "engine": "firecracker",
      "vcpus": 1,
      "memory_mb": 512,
      "disk_gb": 4,
      "network_id": "5e0c2a1b-7d3f-4c9e-8a6b-2f1d0e9c8b7a",
      "port_id": "9b8a7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d",
      "ip_address": "10.0.20.15",
      "timeout_s": 900,
      "expires_at": "2026-11-07 05:02:51.673880",
      "created_at": "2026-11-07 04:31:10.204517",
      "claimed_at": "2026-11-07 04:47:51.673898",
      "metadata": {"idle_pause_s": 300},
      "fault": null
    }
  ]
}
```

Errors: 403 (measured for a member with `all_projects=1`).

### GET /v1/sandboxes/{id}

Show one sandbox.

Policy: `sandredu:sandbox:get`, default admin or project reader.

```sh
curl -s "$SANDREDU/v1/sandboxes/$ID" -H "X-Auth-Token: $TOKEN"
```

Response 200: `{"sandbox": {...}}` with the fields of section 2, without `timings`; `host` only for admins, and
`fault_details` only for admins when there are details.

Errors: 403; 404 for an unknown or deleted id, or another project's sandbox (measured for another project's
sandbox).

### DELETE /v1/sandboxes/{id}

Delete a sandbox. The call waits until it is gone. One exception: when the sandbox's host has stopped reporting
and its agent does not answer, the delete finishes without it (the 204 comes after one status probe of at most
5 s, its Placement room is freed)
and the host destroys the VM when its next report reaches a conductor.

Policy: `sandredu:sandbox:delete`, default admin or project member.

```sh
curl -s -X DELETE "$SANDREDU/v1/sandboxes/$ID" -H "X-Auth-Token: $TOKEN"
```

The API calls the conductor over RPC and waits up to 120 s (`ConductorAPI.delete_sandbox`,
`sandredu/conductor/rpcapi.py:27-28`). The conductor sets `deleting`, asks the agent to destroy the VM, removes the
Placement allocation and sets `deleted` (`ConductorManager.delete_sandbox`, `sandredu/conductor/manager.py:307-344`).
If the agent fails to destroy the VM, the conductor logs it and still marks the row `deleted`.

Response 204, no body.

Errors: 403; 404 for an unknown id, including a second delete (measured); 409 when a delete is already in progress
(the conductor's compare-and-set accepts only `running`, `paused`, `suspended`, `error`, `warm`, `building` and
`claiming`); 504. A suspended sandbox's files on its host go with it.

### POST /v1/sandboxes/{id}/exec

Run one command in the sandbox and wait for it to end.

Policy: `sandredu:sandbox:exec`, default admin or project member.

Request body (`API.sandbox_exec`, `sandredu/api/app.py:645-677`):

| Field | Type | Required | Meaning |
|---|---|---|---|
| `argv` | list of strings | `argv` or `command` | program and arguments, run without a shell. Each item goes through `str()`. Wins over `command` |
| `command` | string | `argv` or `command` | run as `/bin/sh -c <command>` |
| `env` | object | no | extra environment variables, string to string, for this command (same checks as at create) |
| `cwd` | string | no | working directory. Default `/root` if it exists, else `/`. Not a string: 400 |
| `stdin` | string | no | sent to standard input, UTF-8 encoded. Not a string: 400. Without it, standard input is `/dev/null` |
| `timeout_ms` | integer | no | kill deadline. Default `[api] default_exec_timeout_ms` (60000), at most `[api] max_exec_timeout_ms` (3600000). At the deadline the guest kills the process group with SIGKILL. A project may have `[api] max_execs_per_project` (4) execs running per API process (one more waits up to `[api] exec_slot_wait_ms`, 2 s, for a slot) and a sandbox `[agent] max_execs_per_sandbox` (16); more get 429 `TooManyRequests`. With `wait` false there is no default: without it the command runs until it ends, is killed or the sandbox goes |
| `wait` | boolean | no | default true: the answer comes when the command ends. False: a background command (below), answered 202 at once |

The command's environment (`exec`, `guest/src/main.rs:378-485`): the guest clears it, sets
`PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`, `HOME=/root`, `LANG=C.UTF-8` and `TERM=xterm`,
adds the create request's `env`, then this request's `env`. The process runs in a new session.

```sh
curl -s -X POST "$SANDREDU/v1/sandboxes/$ID/exec" \
  -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"argv": ["node", "-v"]}'
```

Response 200:

```json
{
  "exit_code": 0,
  "signal": null,
  "stdout": "v26.13.0\n",
  "stderr": "",
  "stdout_truncated": false,
  "stderr_truncated": false,
  "duration_ms": 10.2,
  "timings": {"api_total_ms": 17.9, "shim_round_trip_ms": 12.4}
}
```

| Field | Type | Meaning |
|---|---|---|
| `exit_code` | integer or null | exit status. Null when a signal ended the process |
| `signal` | integer or null | the signal that ended the process (9 after a `timeout_ms` kill), else null |
| `stdout` | string | standard output, decoded as UTF-8 with invalid bytes replaced, cut at `[api] max_output_bytes` (1 MiB) |
| `stderr` | string | standard error, the same way |
| `stdout_truncated` | boolean | true when `stdout` was cut at `[api] max_output_bytes` |
| `stderr_truncated` | boolean | the same for `stderr` |
| `duration_ms` | number | time in the guest from receiving the request to the exit |
| `timings` | object | `api_total_ms`: the API handler. `shim_round_trip_ms`: the owner process, from taking a guest connection to the result |

A program that cannot start is not an error: `exit_code` is 127 and `stderr` holds
`sandredu-guest: <program>: <reason>` (`guest/src/main.rs:421-432`).

Exec on a sandbox that idle pause paused resumes it first (`Shim._wake`). Exec on a sandbox paused with
`POST .../action` answers 409 (measured). Exec on a suspended sandbox wakes it first, as the action `resume` does
(its vCPUs and memory booked again on its host, its VM restored from its files), then runs: 409 when its host has no
room for it right now, and it stays suspended (`API._waking`; unit tests in `tests/unit/test_suspend.py`). File calls
do the same.

Each exec writes an `exec.request` and an `exec.result` record, and `metadata.rules` run on `exec.request` before the
command starts.

Errors:

| Status | When |
|---|---|
| 400 | neither `argv` nor `command` (measured); `argv` that is not a non-empty list; `timeout_ms` not a number or over `[api] max_exec_timeout_ms`; `env`, `stdin` or `cwd` of the wrong type |
| 403 | policy (measured for a reader); a rule refused it, code `denied` (measured) |
| 404 | unknown or deleted id, or another project's sandbox (measured); code `gone` |
| 409 | the sandbox is not `running`, `paused` or `suspended` in the database: `Conflict: sandbox <id> is <status>`. Code `invalid_state`, for example `exec in state paused` (measured). A suspended sandbox whose host has no room for it now |
| 429 | `TooManyRequests`: too many execs running for the project (per API process) or in the sandbox |
| 502 | code `guest` |
| 503 | `AgentUnavailable`: the sandbox's host stopped reporting (unit test `test_calls_to_a_silent_host_answer_503_at_once`) |
| 504 | no answer within `timeout_ms / 1000 + 30` seconds (`AgentAPI.exec`, `sandredu/agent/rpcapi.py`) |

### Background commands: exec with `wait` false

Issue #13, proposal P17 (built 2026-11-12, decision D10). `POST /v1/sandboxes/{id}/exec` with `"wait": false` answers
202 at once with the command's state; the owner process runs it on a guest connection of its own and keeps its exit
status and the last 1 MiB of each output stream (`Shim.exec_start`, `sandredu/shim/core.py`). It writes
`exec.request` (with `background` and `exec_id`) and, when the command ends, `exec.result`, as an exec that waits does;
rules run the same way. At most `[agent] max_execs_per_sandbox` (16) run at once per sandbox: one more gets 429
(code `busy`). A running background command keeps the sandbox from idle pause.

```sh
curl -s -X POST "$SANDREDU/v1/sandboxes/$ID/exec" -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"argv": ["npm", "run", "build"], "wait": false}'
```

Response 202 (and the shape of every answer below):

```json
{"exec": {"id": "6d0f2c1e-...", "status": "running", "cmdline": "npm run build", "pid": null, "exit_code": null,
          "signal": null, "error": null, "started_at": "2026-11-12T21:30:00Z", "ended_at": null,
          "duration_ms": null, "kill_sent": null, "stdout_bytes": 0, "stderr_bytes": 0}}
```

`status` is `running`, `exited` (`exit_code`, or `signal` when a signal ended it) or `lost` (its guest connection
ended without an exit, for example as the sandbox went: `error` says how). `pid` is the command's pid in the guest
once its first line came (the command runs as `sh -c 'echo "sandredu-exec-pid $$" >&2; exec "$@"'`, so a guest needs
`/bin/sh`; that line is not part of `stderr`).

**`GET /v1/sandboxes/{id}/execs`**: `{"execs": [...]}`, the running commands and the last 32 that ended, oldest first.

**`GET /v1/sandboxes/{id}/execs/{exec_id}`**: the command and its output. Parameters:

| Parameter | Meaning |
|---|---|
| `stdout_offset`, `stderr_offset` | bytes of that stream already read (default 0): the answer holds what follows. Give the last answer's `stdout_next` and `stderr_next` |
| `wait_ms` | 0 to 20000: wait until there is output past the offsets or the command ends. A client streams the output this way (`sandredu.client.Client.exec_follow`, `openstack sandbox exec output --follow`); the wait counts as a running exec of the project |

Besides the fields above: `stdout` and `stderr` (text from the offset), `stdout_offset`, `stdout_next` (the offset to
ask from next), `stdout_lost` (bytes dropped before the offset asked for: only the last 1 MiB is kept),
`stdout_more` (more waits past `stdout_next`: at most `[api] max_output_bytes` per answer), and the same for
`stderr`. A UTF-8 character is never cut between two answers.

**`DELETE /v1/sandboxes/{id}/execs/{exec_id}`**: 202, sends `signal` (query parameter: `KILL` by default, or `TERM`,
`INT`, `HUP`, `QUIT`, `USR1`, `USR2`, with or without `SIG`) to the command's process group, so what it started
goes too (measured on a real guest: tests/functional/test_qemu_engine.py). `kill_sent` records it and `exec.kill` is
logged; the command's end shows in `status` and `signal`. A command that has ended is answered as it is.

**Measured** in the test VM on Firecracker (2026-11-12, `docs/measurements/vm_bgexec_*`): the 202 in 9.1 ms; a
command writing a line a second, followed with `wait_ms` 10000, gave its lines at 0.18, 1.2, 2.2, 3.2 and 4.2 s; a
`TERM` ended a `sleep` 25.4 ms after the request; a kill took the command's own background `sleep` with it; of 4 MB of
output the last 1 MiB was kept and 3004056 bytes were counted lost; a quiet background command kept a sandbox with
`idle_pause_s` 3 awake for 7 s, and idle pause came once it had ended.

Errors: 400 (`wait` not a boolean, an offset or `wait_ms` out of range, an unknown signal); 404 code `not_found` (no
such command here, or one forgotten after the last 32); 409 (`has not reported its process id yet`: a kill in the
first moments; try again); 429 code `busy` (the cap above); the rest as for exec.

### GET /v1/sandboxes/{id}/files

Read a file, or a part of it.

Policy: `sandredu:sandbox:files`, default admin or project member.

| Query parameter | Required | Meaning |
|---|---|---|
| `path` | yes | path in the guest; URL-encode it |

| Request header | Meaning |
|---|---|
| `Range` | `bytes=start-end` or `bytes=start-` (one range, offsets from 0): only that part |

```sh
curl -s "$SANDREDU/v1/sandboxes/$ID/files?path=/root/a.txt" -H "X-Auth-Token: $TOKEN" -o a.txt
curl -s "$SANDREDU/v1/sandboxes/$ID/files?path=/root/big.bin" -H "X-Auth-Token: $TOKEN" -H "Range: bytes=0-8388607"
```

One answer carries at most 8 MiB (`FILE_READ_BYTES`, `sandredu/api/app.py`; the guest agent reads at most
`MAX_FRAME / 2` per request, `guest/src/main.rs`, `Op::ReadFile`). Every answer has `Accept-Ranges: bytes` and
`Content-Type: application/octet-stream`.

| Status | When |
|---|---|
| 200 | no `Range`, and the whole file fits in one answer: the file's bytes |
| 206 | with `Range`: the part, at most 8 MiB, with `Content-Range: bytes <first>-<last>/<size>`. The size is `*` while more may follow and the guest's size is unknown or too small (a file in `/proc` stats as 0 bytes), and for a full part from a guest agent that does not say whether more follows (a template from before 2026-11-07: the next part then answers 501). A range longer than 8 MiB is answered with its first 8 MiB: read `Content-Range` to see what came |
| 413 | no `Range`, and the file is longer than one answer: the detail gives its size. Read it in parts. Before 2026-11-07 (issue #12) the answer was 200 with the first 8 MiB, cut without notice |
| 416 | the range starts at or after the end of the file, with `Content-Range: bytes */<size>` |
| 501 | a `Range` from a later offset than 0, and the sandbox's template or host predates ranged reads (its guest agent would answer from the start, or its agent does not take an offset) |

`sandredu.client.Client.file_get` and `openstack sandbox file get` read a file of any size in parts.

Each read writes a `file.read` record (with `offset` when the part starts after 0) and runs the rules.

Errors: 400 for no `path`, or a `Range` of another form (several ranges, `bytes=-500`); 403; 404; 409 as for exec;
502 with code `guest` when the guest fails, with its I/O error text, for example `No such file or directory (os error
2)` for a missing file (measured with the unit-test fake guest). Unit tests: `tests/unit/test_file_ranges.py`.

### PUT /v1/sandboxes/{id}/files

Write a file. An existing file is replaced.

Policy: `sandredu:sandbox:files`, default admin or project member.

| Query parameter | Required | Meaning |
|---|---|---|
| `path` | yes | path in the guest; URL-encode it |
| `mode` | no | permission bits in octal, for example `0644` or `755` (parsed with `int(mode, 8)`, `sandredu/api/app.py:736-740`) |

Body: the raw file content, with any `Content-Type`. Missing parent directories are created (`GuestClient.write_file`
sends `mkdirs: true`, `sandredu/guest_client.py:210`).

```sh
curl -s -X PUT "$SANDREDU/v1/sandboxes/$ID/files?path=/root/a.txt&mode=0644" \
  -H "X-Auth-Token: $TOKEN" --data-binary @a.txt
```

Response 200 (`bytes` is the number of bytes the guest wrote):

```json
{"path": "/root/a.txt", "bytes": 5}
```

The content travels base64-encoded in one guest protocol frame of at most 16 MiB (`MAX_FRAME`,
`sandredu/guest_client.py:27`), so a file can be at most 12 MiB less 64 KiB (`MAX_FILE_BYTES`, 12517376 bytes); a
larger one gets 413 before anything is sent (`file_put`, `sandredu/api/app.py`; unit test
`test_files_and_bodies_have_size_limits`). Request bodies of any call are limited by
`[oslo_middleware] max_request_body_size`, which sandredu sets to 16 MiB (oslo.middleware's `sizelimit`).

Each write writes a `file.write` record, with the content's SHA-256, and runs the rules.

Errors: 400 for no `path` (measured) or a `mode` that is not octal (unit test
`test_input_validation_answers_400_and_keeps_warm_vms`; a 500 before commit e99a4ff); 403; 404; 409 as for exec;
413 for a file over the limit; 502 with code `guest`.

A file longer than one request goes in parts: the first with this PUT, the others with PATCH (next section).

### PATCH /v1/sandboxes/{id}/files

Write a part of a larger file at an offset, in place (decision D27, 19 Dec 2026). The file must exist: the part is
written into it at `offset` without creating, truncating or leaving a hole in it, so a file longer than one request
(12 MiB less 64 KiB) goes as a PUT of its first part, then a PATCH of each next part at the offset where it goes.

Policy: `sandredu:sandbox:files`, as for PUT.

| Query parameter | Required | Meaning |
|---|---|---|
| `path` | yes | path in the guest; URL-encode it |
| `offset` | yes | where the part goes, in bytes from the start of the file: from 0 to the file's size (at its size, the part goes on the end) |

Body: the part's raw bytes, at most 12 MiB less 64 KiB, as for PUT.

```sh
split -b 12000000 -d big.tar part.                              # parts that fit one request each
curl -s -X PUT "$SANDREDU/v1/sandboxes/$ID/files?path=/root/big.tar" \
  -H "X-Auth-Token: $TOKEN" --data-binary @part.00
curl -s -X PATCH "$SANDREDU/v1/sandboxes/$ID/files?path=/root/big.tar&offset=12000000" \
  -H "X-Auth-Token: $TOKEN" --data-binary @part.01
```

Response 200 (`bytes`: the part's length; `size`: the file's size after the write):

```json
{"path": "/root/big.tar", "bytes": 12000000, "offset": 12000000, "size": 24000000}
```

While parts go in, the file in the sandbox holds what has come so far. To go on after a failure, read its size (a GET
with `Range: bytes=0-0` answers `Content-Range: bytes 0-0/<size>`, or 416 with `bytes */0` when it is empty; unit
test `test_the_client_says_what_is_left_when_the_api_takes_no_parts`) and send the next part from there. The Python
client does all of this: `Client.file_upload` (a file object, read one part at a time) and `Client.file_put` (bytes,
in parts when they do not fit one request); `openstack sandbox file put` sends files of any size.

Each part writes a `file.write` record with its `offset` and its SHA-256, and runs the rules, as a whole write does
(kind `file.write`): a rule that denies writes to a path denies every part (`_write_file_part`,
`sandredu/shim/core.py`; unit test `test_a_rule_on_a_files_writes_holds_for_its_parts`).

A method of its own, not an `offset` on PUT: an API from before ignores a query parameter it does not know
(`file_put`, `sandredu/api/app.py`), so a PUT with an offset would have replaced the whole file with the part. An API
from before answers PATCH with 405 and `Allow: GET, PUT`, before anything is written (code: the route match in
`API.__call__`, `sandredu/api/app.py`). The host agent, the owner process and the guest agent each have a new
operation (`write_file_part`) for the same reason: one from before refuses an operation it does not know, where it
would have ignored an offset.

Errors: 400 for no `path`, or no `offset` or one that is not a whole number of 0 or more; 403 (a rule); 404; 409 as
for exec; 413 for a part over the limit; 416 with code `past_end` for an offset past the end of the file, with
`Content-Range: bytes */<size>` and the size in the detail (nothing written); 501 when the sandbox's template has a
guest agent from before 19 Dec 2026 (build the template again) or its host runs an agent or owner process from
before; 502 with code `guest` from the guest, for example for a file that does not exist (it is not created). Unit
tests: `tests/unit/test_file_parts.py`; the guest's own: `guest/src/main.rs`, `write_part`.

### The action idle_pause

`POST /v1/sandboxes/{id}/action` `{"action": "idle_pause", "idle_pause_s": 600}` changes a living sandbox's
`metadata.idle_pause_s` (0 to 86400 seconds without activity before it is paused, 0 = never): in its owner process
first, counted from now (a shorter value does not pause it at once; turned off while it is idle-paused, its VM runs
again), then in its row, which its view, forks and lists show. A running, paused or suspended sandbox; a paused one
stays paused (a pause its owner asked for is not undone), a suspended one is not woken (the value applies once it
runs). Policy `sandredu:sandbox:action`. Answer 200: `{"action": "idle_pause", "sandbox": {...}, "result":
{"idle_pause_s": 600, "previous": 0}}`. Errors: 400 (`idle_pause_s` missing or not an integer from 0 to 86400), 403,
404 (also another project's sandbox), 409 `invalid_state` (not live), `in_progress` (another change of it under way),
`unsupported` (its owner process predates the action). The event log gets `idle_pause.set` (`from`, `to`).

### SSH: PUT, GET, DELETE /v1/sandboxes/{id}/ssh_keys and POST /v1/sandboxes/{id}/ssh

SSH into a sandbox with the user's own key (`docs/ssh.md`). `PUT .../ssh_keys` `{"keys": ["ssh-ed25519 AAAA...
alice@laptop"]}` replaces its authorized keys (1 to 32 plain public keys; no options; an empty list is 400): the
guest agent writes them to `/etc/sandredu/ssh/authorized_keys` and the template's own sshd starts with sandredu's
configuration (keys only, root by key only, no agent forwarding, `UsePAM no`) and the host keys the sandbox's owner
process made for it. A removed key's sessions end (through the engine for sure; in the guest as far as the guest does
it); `DELETE` revokes every key and stops the server (204). The answer (and `GET`) is `{"ssh": {"server", "keys":
[{"type", "fingerprint", "comment", "key"}], "host_keys": [{"type", "fingerprint", "key"}], "known_hosts": ["<sandbox
id>[,<address>] <host key>"], "address", "port": 22}}`; the sandbox's view carries `ssh: {"server", "keys",
"host_keys"}` (fingerprints). Policy `sandredu:sandbox:ssh` (reading: `sandredu:sandbox:get`). 400 a bad key or no
key; 403 a rule denied it (below); 404; 409 `unsupported` for a template without openssh-server (nothing changes in
the guest), `invalid_state`, `in_progress`; 502 the guest could not set it up. A suspended sandbox wakes for it. A
sandbox made from a user snapshot (a fork) starts with no SSH: its claim stops its parent's sshd and removes its files.

A sandbox with a floating IP is reached at that address on port 22 when its security groups let it in. Any sandbox is
reached through the engine: `POST .../ssh` answers a one-time token for sandredu-wsproxy (kind `ssh`, subprotocol
`sandredu.ssh.v1`; the errors of a terminal's), whose websocket carries the TCP bytes to the sandbox's `127.0.0.1:22`
as binary messages, and nothing else (no `ready` or `exit` text, unlike a terminal's; the end is the close):

```sh
openstack sandbox ssh key set <id> --key-file ~/.ssh/id_ed25519.pub
ssh -a -x -o ProxyCommand='openstack sandbox ssh proxy %h' root@<id>
```

The event log gets `ssh.open` (keys set: `via: keys`; a connection through the engine: `via: engine`), `ssh.close`
and `ssh.keys` (at each `PUT` or `DELETE`: types, fingerprints, comments). The sandbox's rules are asked about
`ssh.open`, and when no rule decides that, about the `exec.request` of root's login shell (`/bin/bash -l`, `ssh:
true`), as a terminal is: rules that deny commands deny SSH unless a rule on `ssh.open` allows it. A deny refuses the
keys (403) or the connection (4403); a `DELETE` is never refused. 4409 when its SSH server is not running (no keys
set).

### Secrets bound to hosts

A create's `secrets` and the action `secrets` (`POST /v1/sandboxes/{id}/action` `{"action": "secrets", "secrets":
[...]}`, an empty list removes them) give a sandbox API keys it can use but never read (`docs/secrets.md`):

```json
{"template": "agents", "secrets": [{"name": "ANTHROPIC_API_KEY", "value": "sk-ant-...", "hosts": ["api.anthropic.com"]}]}
```

The guest gets `ANTHROPIC_API_KEY=sandredu-ph-<32 hex>` in every command's env, and trusts a CA of the sandbox's own
(`/etc/sandredu/secrets-ca.pem`, the system bundles, `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`).
On a TLS connection to port 443 of a bound host, the egress proxy ends TLS with that CA (whose name constraints
permit only the bound hosts), replaces the placeholder in the requests' header values by the value, and connects
upstream verifying the host's certificate. A request whose `Host` is not the bound host, or that could smuggle, is
refused. Other hosts are spliced as before. The sandbox's view lists `secrets: [{"name", "hosts"}]`; the values are
kept only in the sandbox's owner process: never in the database, a log or the event log.

Policy `sandredu:sandbox:secrets`, default admin or project member. Errors: 400 (a bad name, value or host, or a
name the env also sets; never naming the value); 409 `no_egress_proxy` (the sandbox's connections pass no egress
proxy: a create then deletes the sandbox it made), `unsupported` (its host predates secrets), `in_progress`.
HTTP/2-only clients and clients with a trust store of their own (Java, rustls with webpki roots) do not get through to
a bound host (their TLS to the proxy fails; the value is not sent).

### POST /v1/sandboxes/{id}/terminal

A terminal (a PTY session) in the sandbox, for any sandbox, private ones included (`docs/terminal.md`). The answer is
a one-time token and the URL of **sandredu-wsproxy**, where the websocket is opened. The cloud offers terminals once
an operator set `[wsproxy] base_url` (Kolla: `enable_sandredu_wsproxy`) and the agents' data path is on.

Policy: `sandredu:sandbox:terminal`, default admin or project member. Another project's sandbox is 404 and a sandbox
that is not live 409, as for every sandbox route; a suspended sandbox wakes first, as for a command.

Body (every field optional):

| Field | Meaning |
|---|---|
| `command` | what runs on the PTY: a list of strings, or a string split as a shell splits words; default root's login shell (`/bin/bash -l`, else `/bin/sh -l`) |
| `cols`, `rows` | the terminal's size, 1 to 1000; default 80 by 24 |
| `env` | variables for the session, as exec's `env`; their names go to the event log, never their values |
| `cwd` | the working directory; default `/root` |
| `term` | `TERM`; default `xterm-256color` |
| `idle_timeout_s` | closes after this long without a byte either way, 60 to `[terminal] max_idle_timeout_s` (14400); default `[terminal] idle_timeout_s` (900) |

Response 201:

```json
{"terminal": {"id": "7f0c...", "url": "wss://sandbox.example.com:9072/v1/sandboxes/<id>/terminal",
              "token": "v1.Q0b...", "protocol": "sandredu.terminal.v1",
              "expires_at": "2026-11-22T23:59:00Z", "idle_timeout_s": 900}}
```

Open the websocket at `url` within `[wsproxy] token_ttl_s` (60 s), once: `GET` with `Upgrade: websocket`, the
subprotocol `sandredu.terminal.v1`, and the token as `Authorization: Bearer <token>` or, from a browser, as a second
subprotocol `sandredu.token.<token>`. Never put the token in a URL. A token that is missing, expired, used, for
another sandbox or malformed gets 401 before the upgrade.

On the websocket: binary messages from the client are the terminal's input, text messages from the client JSON
control (`{"type": "resize", "cols": 120, "rows": 40}`; other types are ignored); binary messages to the client are
its output; text messages to the client are `{"type": "ready", "id": "<session>", "pid": N}` once the command runs
and `{"type": "exit", "exit_code": N, "signal": S}` when it ends. Close codes: 1000 the command ended, 1001 the
client went quiet, 1008 the token was refused at the host, 1011 internal, 4403 a rule of the sandbox denied the
command, 4404 the sandbox is gone, 4408 idle timeout, 4409 the sandbox cannot take a terminal now (paused by its
owner or a rule), 4410 ended by its host (the sandbox was deleted), 4429 too many terminals (per proxy and project,
`[wsproxy] max_sessions_per_project`, 50; per sandbox, `[agent] max_streams_per_sandbox`, 4; per host, `[agent]
max_streams`, 128), 4501 the sandbox's template has a guest agent without terminals (build it again).

The event log gets `terminal.open` (session id, command, size, env names, user, request id) and `terminal.close`
(why: `ended`, `client`, `idle` or `destroyed`; bytes each way; duration); nothing of the session's bytes is written
anywhere. While a terminal is open the sandbox cannot be snapshotted or suspended (409); its input wakes an
idle-paused sandbox and counts as activity, its output does not.

Errors: 400 for a field out of range, or a command, env and cwd too large together (6 KiB); 403; 404; 409; 501 when
the cloud offers no terminals; 503 when the sandbox's host has no data path.

### POST /v1/sandboxes/{id}/action

Pause, resume, suspend, move, resize, extend or fork a sandbox, or replace its egress rules.

Policy: `sandredu:sandbox:action`, default admin or project member; for resize `sandredu:sandbox:resize` instead; for
suspend `sandredu:sandbox:suspend` as well; for egress_rules `sandredu:sandbox:egress_rules` as well.

Body: `{"action": "pause"}`, `{"action": "resume"}` or `{"action": "suspend"}`. When `action` is missing or empty, the API takes the first key
of the body, so the Nova style `{"pause": null}` also works (`sandredu/api/app.py: sandbox_action`; measured).

| Action | Effect | `result` |
|---|---|---|
| `pause` | the owner process pauses the VM; the database status becomes `paused` | `{"state": "paused"}` |
| `resume` | resumes the VM and sets the guest clock again; the status becomes `running`. On a suspended sandbox it wakes it: its vCPUs and memory are booked again on its host (409 when the host has no room for them now: it stays suspended, try again later), then its owner process restores its VM from its files and sets the guest clock | `{"state": "running"}`; from a suspended sandbox also `"from": "disk"` and `took_ms` |
| `suspend` | suspend to disk (decision D14, item 4; engines that can, Firecracker; policy `sandredu:sandbox:suspend` as well): the owner process writes the VM's memory and state to the sandbox's directory on its host, moves its scratch disk there and ends the VM. The status becomes `suspended`: it holds no memory, and its vCPUs and memory are no longer booked in Placement (its disk and its slot stay booked). It keeps its id, network and floating IP, files, rules, event log and lifetime, and wakes on `resume` or on its next exec or file call, on the same host. A suspended sandbox answers it again as it is (`"already": true`) | `{"state": "suspended", "took_ms", "bytes": what its files take on disk, "memory_mb"}` |
| `move` | `{"action": "move"}` or `{"action": "move", "host": "<name>"}` (decision D26, `docs/host-moves.md`; admins, policy `sandredu:sandbox:move` as well): the sandbox moves to another host and comes back there as it was (running, paused or suspended), with its id, port, address, floating IP, files, memory, rules, secrets and event log. Its host saves it (as a save for a maintenance does), the other host pulls its files over the agents' data path with TLS and checks the old host's certificate (decision D28: a move over a plain data path is refused), binds its port, plugs it and restores it. Without `host` the conductor picks an enabled host with the same engine and CPU fingerprint and room for it. The status is `moving` meanwhile: the sandbox's other calls answer 503 with code `moving` (try again), a delete 409. Firecracker only; 409 with a volume attached or while another change of the sandbox runs; 503 when no host can take it. A move that fails is rolled back (409 saying so: the sandbox is on its host as before), or, when it cannot be yet, stays `moving` until the conductor's reconcile finishes or rolls it back. Measured with real Firecracker (`tools/check_move.py`, 512 MiB, 1.85 GB moved): held 24.0 to 40.3 s | `result`: `sandbox_id`, `from`, `to`, `state`, `took_ms`, `save_ms`, `pull_ms`, `restore_ms`, `bytes` |
| `extend` | `{"action": "extend", "timeout_s": N}`: the sandbox ends N seconds from now, never sooner than it already would, and at most `[api] max_lifetime_days` (365 by default) after it began (its claim, or its create); a running, paused or suspended sandbox only. Where that option is 0 (no cap, decision D20), N may be 0: no end. A sandbox with no end keeps it: its extend changes nothing and answers `expires_at` null. The database only: the host is not asked | `{"expires_at", "timeout_s", "from": the expires_at before, "capped": true when the cap cut the ask}`, with `sandbox` |
| `resize` | elastic sandboxes (`docs/elastic.md`): a running sandbox gets `vcpus` and/or `memory_mb` (given in the body) within its template's elastic range, on its host | the size reached and the time it took; the answer also has `sandbox` at its new size |
| `fork` | a new sandbox from this one as it is now (decision D14): a snapshot taken, a sandbox started from it on the same host, the snapshot deleted. Body: `name`, `timeout_s`, `env`, `metadata` for the new one; it gets the parent's template, engine, size, network (on a network of the owner's, its security groups too), rules and idle pause, never the parent's other metadata. Policy `sandredu:sandbox:fork`, and `sandredu:sandbox:create` for the new one. Firecracker only (409 elsewhere); 409 for a parent on a port of its own, or not running or paused | `sandbox` (the new one, 201), `result`: `parent`, `snapshot_ms`, `total_ms` |
| `end_sessions` | `{"action": "end_sessions", "kind"?: "terminal" or "ssh", "session_id"?: "<id>"}`: the sandbox's terminal and SSH sessions through the engine ended now (all of them, those of one kind, or the one whose terminal or ssh answer gave `session_id`); their websockets close, and the event log gets their `terminal.close` or `ssh.close` with reason `ended by request` and a `sessions.ended`. Wakes nothing (a paused or suspended sandbox stays so). 400 for another kind or an id that is not one; 409 `invalid_state` for a sandbox that is not live, `unsupported` for one from before this release | `{"ended": n}` |
| `egress_rules` | `{"action": "egress_rules", "rules": [...]}`: a running or paused sandbox's egress rules replaced, without waking, pausing or resuming it (below). Policy `sandredu:sandbox:egress_rules` as well | `sandbox` (its `metadata.rules` the whole list now), `result`: `egress_rules` (ids), `count`, `sha256`, `seq` (its `egress.rules` record), `connections` (`open`, `closed`) |

```sh
curl -s -X POST "$SANDREDU/v1/sandboxes/$ID/action" \
  -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" -d '{"action": "pause"}'
```

Response 200 (measured shape before the timers; `timings` from code since redu's speed plan of 4 Dec 2026):

```json
{"action": "pause", "result": {"state": "paused", "timings": {"lock_ms": 0.002, "pause_ms": 0.4, "state_ms": 0.1,
  "total_ms": 0.6, "agent_before_owner_ms": 0.01, "agent_owner_call_ms": 0.9, "agent_after_owner_ms": 0.01,
  "agent_request_ms": 1.0}}}
```

A pause's and a resume's `timings` say where the host's time went: the owner process's own steps (`lock_ms` waiting
for the sandbox's lock, `pause_ms` or `unpause_ms` the engine's call, `state_ms` the state and its event log record,
for a resume `clock_ms` the guest clock set, `total_ms`), the host agent's steps around that call
(`agent_before_owner_ms`, `agent_owner_call_ms`, `agent_after_owner_ms`) and, through the data path, its time on the
request (`agent_request_ms`). The API puts them into its `Server-Timing` too (section 1, Headers). A pause that
hardened an idle pause answers `already` and no timings; a wake from disk answers its own (`took_ms`).

The database work of a pause and a resume (redu's speed plan of 4 Dec 2026, R1 to R3): no read of the row before a
resume (a suspended owner process answers `suspended`, which goes to the booked wake as before); the row is read only
when the API process does not know the sandbox's host yet (a suspended row read then goes to the booked wake at once,
as before) and after a resume refused as `invalid_state` (a row left `suspended` while the VM runs, after a wake whose
answers were lost: the booked wake settles it); the status is written without reading the row back; and these run on
a connection taken without a ping when it was used a moment ago (`db.sandbox_get_hot`, `db.sandbox_set_status`, as
the warm create's running write). Unit tests: `tests/unit/test_suspend.py` (`test_r1_*`).

Pause and resume write `vm.paused` and `vm.resumed` records with `reason: api`. A suspend writes `vm.suspended`
(`took_ms`, `bytes`, `from`: running or paused) and a wake `vm.resumed` with `from: disk` and its `reason`: `api`, or
the call that woke it (`exec`, `read_file`, `write_file`).

Suspend is refused (409) when a snapshot would be: a volume attached, a volume change or a resize under way, a
background command running, a command or a file transfer running; and while another resize, suspend or wake of the
sandbox runs (one at a time per sandbox). A suspended sandbox refuses pause (code `suspended`), snapshots, fork,
resize and volume changes (409: resume it first); `extend`, its floating IP, its events and its delete work as for any
sandbox, and it ends at its `expires_at`. A suspend whose memory could not be written leaves the sandbox running as it
was; a wake that fails leaves it suspended with its files. When the answer of a suspend or a wake never came, the API
asks the owner process what the sandbox is now, and answers that with `"settled": true` in `result`. A sandbox whose
owner process (or host agent) is from before suspend answers 409 and says so. Its owner process stays on its host while it is suspended
(about 25 MB), so a restart of the host's vmm service ends it as it ends a running sandbox (status `error`). Unit tests:
`tests/unit/test_suspend.py`; measured in the test VM: `tools/check_suspend.py`.

Errors: 400 for any other action (measured); 403; 404; 409 with code `invalid_state` for pause on a sandbox paused by
its owner or a rule (an idle-paused one is hardened instead: section 6) or resume on a running one (measured: `pause in
state paused`), for a pause while a volume is attached or detached (the
guest's mount or unmount would wait in a paused VM; unit test `test_an_api_pause_waits_for_no_volume_operation`), and
as for exec. Fork answered 501 until decision D14; now 201, or 409 where the engine cannot snapshot (unit test
`test_fork_works_where_the_engine_snapshots_and_is_refused_where_it_cannot`; the rest in `tests/unit/test_snapshots.py`).

Resize (`{"action": "resize", "vcpus": 2, "memory_mb": 1024}`, either or both; built for Firecracker, Cloud
Hypervisor and QEMU, unit tests `tests/unit/test_elastic.py` and `test_elastic_engines.py`, measured on the three in
the test VM: `docs/elastic.md`). The sandbox's template must set
its limits in `extra.elastic` (all of `max_vcpus`, `min_memory_mb`, `max_memory_mb`), and the size must be within the
sandbox's own range, which its view shows as `resize` (from the size it was created at, 21 Nov 2026: `docs/elastic.md`,
"The range"), with memory its `min_memory_mb` plus whole 2 MiB blocks; outside it, 400 naming the range. One resize at a time per
sandbox (taken under its row, `resizing_at`, migration 0009; one an API worker left behind is taken over after 10
minutes), the size read under the take. Quota counts what it grows by, and again, for what grew, after the larger size
is written to the row. The larger size is booked in Placement before the VM grows, on the providers that hold the
sandbox's vCPUs and memory (no move to another host), and the size the VM has after is booked and written. The guest's
vCPUs above the count go offline and the VM's cgroup caps follow; memory is plugged or given back through virtio-mem.
Asking for the size the sandbox shows still goes to the VM. Response 200: `{"action": "resize", "sandbox": {...},
"result": {"vcpus", "memory_mb", "from", "asked", "ms", "total_ms"}}`, and the event log gets `sandbox.resized`.
Errors: 400 for a size outside the range or no size at all; 409 when the sandbox is paused (resume it first) or not
running, still being handed over from the warm pool (a moment after its create), its engine cannot resize, its
template is not elastic, another resize of it runs, or its host has no room (nothing changes; the detail names no
host, P30); 413 over quota; 502
when the VM did not reach the size asked (the answer names the size it has, which the row and the booking say) or the
owner process failed with nothing changed (the booking goes back); 500, 503 or 504 when the outcome is not known (an
error inside the owner process, a service that did not answer, a call that timed out: the larger size stays booked and
counted until the next resize).


Extend (`{"action": "extend", "timeout_s": 3600}`, 2026-11-18, `API._extend` and `db.sandbox_extend`): `expires_at` becomes the later of what it is and now plus `timeout_s`, in one statement, so two extends at once never shorten it and repeated, it moves the end to `timeout_s` from the repeat (an agent's keep-alive), and a retry after a lost answer is safe; `timeout_s` follows, as the seconds from when the sandbox began. The total is capped at `[api] max_lifetime_days` (365 days by default, 30 until 30 Nov 2026) from its claim or create (`max_lifetime_s()`, the create's own cap); a sandbox that already ends later, under a cap since lowered, keeps its end (unit test `test_a_lower_cap_holds_for_extends_and_shortens_nothing`). An expired sandbox the reconciler has not deleted yet can still be kept: the reconciler's delete takes a row only while it is still expired (`delete_sandbox(expired_before=)`), so an extend that lands after the reconciler read the row wins (unit test `test_an_extend_after_the_reconciler_read_the_row_wins`, which fails on the code before). Errors: 400 without `timeout_s` or outside 1 to the cap in seconds (31536000 by default); 403; 404; 409 when the sandbox is neither running nor paused. The event log records no extend (it is written on the host, and an extend does not reach the host). No end (decision D20, `[api] max_lifetime_days` = 0): `timeout_s` 0 sets `expires_at` null and `timeout_s` 0; an extend of a sandbox with no end answers `{"expires_at": null, "timeout_s": 0, "from": null, "capped": false}` and changes nothing, also once a cap is set again (`db.sandbox_extend` keeps a null end null in the same statement; unit tests in `tests/unit/test_no_end.py`).
Egress rules (`{"action": "egress_rules", "rules": [...]}`, 21 Nov 2026, `API._egress_rules` and
`Shim.set_egress_rules`; unit tests `tests/unit/test_egress_rules_change.py`). `rules` is checked as a create checks
`metadata.rules` (section 6), and every rule must be an egress rule: `"source": "net"` and `"kind": "egress.connect"`,
both written out, no glob. The sandbox's egress rules are replaced by the list; its other rules stay, and the new egress
rules take the place of the first egress rule it had (the end when it had none); `[]` removes them. In its owner
process, under its egress proxy's decision lock (which every connection's `egress.connect` record and its decision
take too): an `api egress.rules` record, the swap, and every open connection decided again, those the new rules refuse
closed, each with a `rule.deny` that has `open: true` and `rules_seq` (a `kill` rule closes such a connection as a
`deny` does, it never destroys the sandbox, and a `pause` rule does not pause it). A connection whose `egress.connect`
comes after the `egress.rules` record was decided on the new rules. Then the row's `metadata.rules` gets the whole
list, which reads show and a fork copies. Taken under the row as a resize, a suspend and a wake are, so two changes at
once never leave the owner process on one list and the row on the other. Errors: 400 without `rules`, for a list that
does not load or a rule that is not an egress rule (nothing changes); 403; 404 (another project's sandbox); 409 with
`code` `invalid_state` (not running or paused: suspended, being created or deleted), `no_egress_proxy` (its connections
pass no egress proxy: it has no network, or its host runs with `[agent] egress_proxy` off), `in_progress` (a resize,
suspend, wake or another change of its egress rules under way: try again), `unsupported` (its owner process or host
agent is from before the action: sandboxes created after the upgrade can); 500, 503 or 504 when the outcome is not
known: the owner process may have the new rules and the row the old, and sending the same list again settles both.

### GET /v1/sandboxes/{id}/volumes

The sandbox's Cinder volumes, as in its `volumes` field. Policy: `sandredu:sandbox:get`.

```json
{"volumes": [{"volume_id": "edbf6a75-...", "mount_path": "/work", "guest_device": "vdc", "formatted": true,
              "status": "attached"}]}
```

### POST /v1/sandboxes/{id}/volumes

Attach a Cinder volume to a running sandbox and mount it in the guest; answers when it is mounted
([../volumes.md](../volumes.md)). Policy: `sandredu:sandbox:volumes`, default admin or project member.

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | a Cinder volume of the caller's, checked as at create (the caller's view in Cinder, `available`, not encrypted, not multiattach) |
| `mount_path` | no | absolute, outside the system's own directories, at most 255 characters, no control characters or backslashes; default `/mnt/volumes/<id>`. Taken as the guest's kernel resolves it (`//work` and `/work/` are `/work`); not another volume's path, nor inside or around one |
| `format` | no | default true: a volume that holds nothing at all is formatted as ext4; false: such a volume fails the attach |

The volume goes into the first free volume slot of the sandbox's VM (a sandbox from a warm VM has them too).
Response 200: `{"volume": {...}, "timings": {"api_total_ms", "owner_process_ms"}}`, the volume as in the list.

Errors: 400 for a bad field, or an engine without volume slots on the sandbox's host (the detail names no host,
P30); 403; 404 for an unknown or
hidden volume; 409 when the sandbox is not running (paused by its owner: resume it first; one paused for idleness is
woken), the volume is attached to it already (its id in any case) or not `available`, another volume is at that
path or in or around it, every slot is taken, or the sandbox was deleted during the attach; 502 with code `guest`
when the guest could not mount it (the message says why: a blank volume with `format` false, a mount path that
leads elsewhere through a symbolic link); 500 when Cinder or the host's connection failed; 504 when the agent did not
answer in time. A failed attach that let go of the volume leaves no entry; one that could not, and one the API
stopped waiting for, is `error` with a `fault`, and a detach lets go of what is left.

### DELETE /v1/sandboxes/{id}/volumes/{volume_id}

Detach a volume from a running sandbox: the guest syncs and unmounts it (every mount of its device), the slot goes
back to its placeholder, the host disconnects and Cinder deletes the attachment. Policy: `sandredu:sandbox:volumes`.

| Query parameter | Default | Meaning |
|---|---|---|
| `force` | false | `true`: kill (SIGKILL) the sandbox's processes that use the volume, then unmount |

Response 204: the volume is `available` in Cinder again. Also for a volume in `error`: it lets go of what is left.

Errors: 403; 404 when the volume is not attached to the sandbox; 409 with code `in_use` when something in the guest
uses the volume (a process with a file open there, its working or root directory, its program or a mapped file, or
a process in another mount namespace that has it mounted; the message names them as `pid(name)`) and `force` is not
set, and also with `force` when another filesystem is mounted on the volume or under its mount path, a device
(device-mapper, md, loop) or swap is on it, or its filesystem outlives its unmount with nothing to name (an overlay
with a layer on it, a mount namespace no process is in): remove those first; the volume stays mounted and attached
(what the guest unmounted is mounted again); 409 when the sandbox is paused, or the volume is being attached or
detached (an entry left so for ten minutes, by an API process that stopped, is taken over); 502 when the guest's
unmount failed otherwise, or a part of the volume could not be mounted again (a bind of a file replaced since cannot
be): the volume stays attached with status `error`, and later detaches answer 409 or 502 until the cause is gone.

### POST /v1/sandboxes/{id}/floating_ip

A floating IP on the port of a sandbox on a network of the caller's (decision D14: public reach, up to the floating
IP; a name for it is the deployer's, for example redu's DNS). Made with the caller's token, so it is in the caller's
project and Neutron quota, from `floating_network_id` in the body or `[neutron] floating_network_id` (Kolla:
`sandredu_floating_network_id`). Policy `sandredu:sandbox:floating_ip`, default admin or project member.

Body (optional): `floating_network_id`; `keep_on_delete` (true or false, default false: see below).

Response 201: `{"floating_ip": {"id", "address", "port_id", "keep_on_delete", "floating_network_id"}}`; 200 with the
one it has when asked again (a retry is safe). The sandbox's view carries `floating_ip_id`, `floating_ip_address` and
`floating_ip_keep`. sandredu describes each one it makes as `sandredu sandbox <id>`: one already on the sandbox's port
with that description (a create whose answer was lost, or two at the same moment) is recorded and answered, never made
twice; one without it is the caller's own, and the create is refused (409).

Errors: 400 without an external network or for one the caller cannot use, or a `keep_on_delete` that is not true or
false; 403; 404; 409 for a sandbox on the cloud's sandbox network (its port is sandredu's, and its group lets nothing
in: create it with `network_id` and groups that let your traffic in), a sandbox neither running nor paused, a floating
IP of the caller's own on the port, or Neutron refusing (its message's first line, for example an external network not
reachable from the subnet without a router, which Neutron answers as not found); 413 over Neutron's quota (Neutron's
409 OverQuota included), unless one made at the same moment is on the port, which is answered. Requests at the same
moment for one sandbox are safe: the record is a compare-and-set (never over another floating IP, never turning
`keep_on_delete` off), and a request whose sandbox went meanwhile deletes only a floating IP it made itself and nobody
recorded; when that delete fails, or it only found one nobody recorded, its id goes on the row and the reconciler
deletes it. One another request recorded is never deleted by this one.

What happens to it: `DELETE /v1/sandboxes/{id}/floating_ip` deletes it (204; 404 when there is none). The sandbox's
delete deletes it as the service (the delete may come from the reconciler, without the owner's token), or, when it was
asked with `keep_on_delete`, detaches it and leaves it in the owner's project, reaching nothing, for the owner to
release. Keep it when you give the address names: a deleted address goes back to the pool, and a name still
forwarding to it would serve the next project to draw it, so the owner releases it once nothing forwards there (as
Nova leaves a deleted server's floating IP allocated). When the delete or detach fails, its id stays on the deleted
row (which the purge keeps) and the reconciler tries again (`ConductorManager._delete_floating_ip`,
`db.sandbox_floating_leftovers`).

### POST /v1/sandboxes/{id}/snapshots

Take a snapshot of a running or paused sandbox (decision D14): its memory and disks, written on its host. The VM pauses
while its memory is written and its scratch disk copied (holes and reflinks skipped: about a second for 512 MiB and a
small disk, measured; longer for a large VM with a full disk), then goes on as it was. The snapshot has the size the VM
has (an elastic sandbox's, after a resize). Policy `sandredu:snapshot:create`, default admin or
project member.

Body (optional): `{"name": "..."}` (1 to 255 characters).

Response 201: `{"snapshot": {...}}` with `id`, `name`, `status` (`available`), `project_id`, `user_id`, `sandbox_id`,
`template_id`, `engine`, `vcpus`, `memory_mb`, `disk_gb`, `size_bytes` (what it takes on the host's disk: the memory
file, the state and the scratch disk's used blocks; the template's root filesystem is shared, not counted),
`created_at`, `fault`; `host` and `fault_details` for admins only.

Errors: 400 for a bad name; 403; 404 (the sandbox, or another project's); 409 when the sandbox is neither running nor
paused, its engine cannot snapshot (only Firecracker can, `engines.can_snapshot`), a volume is attached (detach it
first: a sandbox made from the snapshot would not have it), a background command runs, or a volume change or resize
is under way, or a command or a file transfer holds a connection to the guest (the snapshot resets the guest's
connections: take it when the call has ended); 413 over `[api] max_snapshots_per_project` (10: snapshots being taken
and available ones count; a fork's and one in error do not; checked again once the row is written, so requests at the
same moment cannot all pass). A snapshot that fails leaves no row: its files are removed by the agent, or by a delete
sent to the host when the API's wait ran out, and what a host still holds with no row is removed when it reports it
(`ConductorManager._remove_orphan_snapshots`); a row an API worker left in `creating` or `deleting` (a restart during
the call) is finished by the conductor after 15 minutes (`_reconcile_snapshots`).

Where it lives: on the sandbox's host, under `<state_path>/user-snapshots/<id>/` (`vmstate`, `mem`, the scratch disk,
a hard link to the template's root filesystem, `snapshot.json`), the memory and state mode 0640, readable by root and
the jailer's group. A memory snapshot restores only on a CPU like its host's, so a sandbox made from it starts on that
host. Under the jailer the snapshot is written inside the VM's jail under names of its own and moved out: the jail's
`vmstate` and `mem` are hard links to the template's snapshot files, which writing over would change for every clone
(`FirecrackerEngine.snapshot`).

### GET /v1/snapshots

The project's snapshots, oldest first (admins: `all_projects=1` for every project's). Policy `sandredu:snapshot:get`,
default admin or project reader. Response 200: `{"snapshots": [...]}`.

### GET /v1/snapshots/{id}

One snapshot. 404 for another project's, as for sandboxes.

### DELETE /v1/snapshots/{id}

Delete a snapshot: its files on its host are removed; sandboxes made from it go on (theirs are copies and links).
Policy `sandredu:snapshot:delete`. Response 204. Errors: 403; 404; 409 while it is being taken; 503 when its host does
not answer (the row is then `error`, and a later delete tries again).

### GET /v1/sandboxes/{id}/events

Read the sandbox's event log.

Policy: `sandredu:sandbox:events`, default admin or project reader.

| Query parameter | Default | Meaning |
|---|---|---|
| `since` | 0 | return records with `seq` greater than this; at least 0 |
| `limit` | 1000 | most records to return, at least 1, capped at 10000 |

To page through a long log, pass the last `seq` you got as `since`. A read starts at most about 1 MiB of the log
before the records after `since` (the log's index, one line per MiB beside it), never at its first line, so a page
costs the same in a sandbox's first hour as in its second year (decision D20; `EventLog.read`, `eventlog.read_log`;
measured in `tests/unit/test_eventlog_bounded.py`). The archived log of a deleted sandbox is read the same way. A
sandbox with no end has its records older than 30 days as one summary record a day (`summary` `part`, its seq the
last of that day's), and those older than 730 days as one trimmed record (P39): paging by `since` goes on through
them in order, and their hash chain checks with `openstack sandbox event export` (a part summarised while it read
the part is taken for the rest of what it stands for, and the export says how many were).

```sh
curl -s "$SANDREDU/v1/sandboxes/$ID/events?since=0&limit=100" -H "X-Auth-Token: $TOKEN"
```

Response 200: `{"events": [...]}` in `seq` order. Section 7 describes the records. This example is real (measured):
records 1 to 5 of a warm sandbox in the unit-test stack, with its fake engine and test project `p1`. The hashes are
the real ones, so the `verify` function in section 7 accepts them.

```json
{
  "events": [
    {"seq": 1, "t_ns": 1794026871642201791, "mono_ns": 77183590890853,
     "sandbox_id": "43fb43a4-afff-4677-b25d-040e6a115e34", "source": "engine", "kind": "shim.start", "trust": "host",
     "data": {"pid": 1548404, "engine": "fake", "snapshot": "node@fake-1"},
     "prev": "0000000000000000000000000000000000000000000000000000000000000000",
     "h": "7c06a7991e201830c03f084a430a62ea5132d81b0b9042217b37730bc910b149"},
    {"seq": 2, "t_ns": 1794026871642905153, "mono_ns": 77183591594144,
     "sandbox_id": "43fb43a4-afff-4677-b25d-040e6a115e34", "source": "engine", "kind": "vm.restored", "trust": "host",
     "data": {"timings": {"restore_ms": 0.202, "guest_connect_ms": 0.325, "prefault_ms": 0.113},
              "engine_timings": null, "guest_boot_id": "fake"},
     "prev": "7c06a7991e201830c03f084a430a62ea5132d81b0b9042217b37730bc910b149",
     "h": "9f96f4bef705ecba436b57c314714e8f82af41e62ec3cf1d8409793320eca516"},
    {"seq": 3, "t_ns": 1794026871643288072, "mono_ns": 77183591976934,
     "sandbox_id": "43fb43a4-afff-4677-b25d-040e6a115e34", "source": "engine", "kind": "vm.paused", "trust": "host",
     "data": {"reason": "warm"},
     "prev": "9f96f4bef705ecba436b57c314714e8f82af41e62ec3cf1d8409793320eca516",
     "h": "89f7cf5fa8322f42d4c99e6fe844f04cbd6a20b5b590ac083bc1e88817f6dbeb"},
    {"seq": 4, "t_ns": 1794026871681281052, "mono_ns": 77183629969924,
     "sandbox_id": "43fb43a4-afff-4677-b25d-040e6a115e34", "source": "api", "kind": "sandbox.claim", "trust": "host",
     "data": {"owner": {"project_id": "p1", "user_id": "alice"},
              "request_id": "req-23c1022b-3b39-4c78-b448-6f8baf9445d9", "rules": []},
     "prev": "89f7cf5fa8322f42d4c99e6fe844f04cbd6a20b5b590ac083bc1e88817f6dbeb",
     "h": "32faefef7571df4b35ba26f47f508f2133fa3d7d9bbfe30951d4466a8a837536"},
    {"seq": 5, "t_ns": 1794026871681529088, "mono_ns": 77183630217960,
     "sandbox_id": "43fb43a4-afff-4677-b25d-040e6a115e34", "source": "engine", "kind": "vm.resumed", "trust": "host",
     "data": {"timings": {"resume_ms": 0.054, "guest_claim_ms": 0.107, "claim_total_ms": 0.248}},
     "prev": "32faefef7571df4b35ba26f47f508f2133fa3d7d9bbfe30951d4466a8a837536",
     "h": "c9b732d49c746529b06aeea98f84becb69ec2791493180e7aef6ea6c2b9e532d"}
  ]
}
```

This endpoint does not check the sandbox's status. When the owner process is gone (status `error`, or the sandbox
deleted), the agent reads the archived log `<state_path>/sandboxes/archive/<UTC day>/<id>.events.jsonl` instead
(`AgentManager.events`, `eventlog.find_archive`).
The host keeps that archive for `[agent] events_retention_hours` (168), so a deleted sandbox's log can be read until
then (`API.sandbox_events` looks the sandbox up with `include_deleted=True`; before commit e99a4ff it answered 404).

A sandbox of a project in `[agent] long_retention_projects` has its archive under
`<state_path>/sandboxes/archive-long/<UTC day>/` instead: the full log until `long_retention_full_days` (30) after its
end, then its summary until `long_retention_days` (730), and this endpoint answers with whichever is there (the
conductor keeps such deleted rows as long, cleared of their name, metadata and addresses). A summary's records have
`"summary": "event"` (one per record of the full log, with its `seq` and `t_ns`), or for logs of more than 10000
records `"hour"` or `"day"` (one per UTC hour or day, source and kind: a `count`, `first_seq`, `last_seq` and sums),
and keep, in `data`, only byte sizes, durations and the `seq` of the record they answer, as the host measured them;
its last record is `log.summarised` (operator guide, section 8, "Event log retention for listed projects"; code:
`eventlog.summarise`, unit tests in `tests/unit/test_long_retention.py`).

Errors: 400 when `since` or `limit` is not an integer or below its minimum (unit test
`test_input_validation_answers_400_and_keeps_warm_vms`); 403; 404.

### GET /v1/sandboxes/{id}/usage

What one sandbox used since its claim (the Usage resource in section 2), a deleted one's too.

Policy: `sandredu:usage:get`, default admin or project reader.

```sh
curl -s "$SANDREDU/v1/sandboxes/$ID/usage" -H "X-Auth-Token: $TOKEN"
```

Response 200 (measured: the unit-test stack, a sandbox 1.2 s after its claim, with 0.84 s of CPU set by the test):

```json
{"usage": {"sandbox_id": "c6010a47-44bf-430b-9534-24e13ca2babd", "project_id": "p1", "user_id": "alice",
           "since": "2026-11-19T01:57:09.048Z", "at": "2026-11-19T01:57:10.268Z", "final": false, "vcpus": 1,
           "memory_mb": 512, "cpu_seconds": 0.84, "paused_seconds": 0.0, "suspended_seconds": 0.0,
           "wall_seconds": 1.219}}
```

Errors: 403; 404 when the caller's project has no such sandbox, as `GET /v1/sandboxes/{id}` answers, except that a
deleted sandbox is found (its usage row outlives its sandbox row) and a warm VM, which belongs to nobody, is not (unit
tests: `tests/unit/test_usage_api.py`).

### GET /v1/usage

What the project's sandboxes used since their claims: one Usage (section 2) per sandbox, sorted by `sandbox_id`.

Policy: `sandredu:usage:get`, default admin or project reader; with `project_id` naming another project, also
`sandredu:usage:list:project_id`, default admin.

| Query parameter | Default | Meaning |
|---|---|---|
| `since` | none | ISO 8601 (`2026-11-19T10:00:00Z`, or with an offset; no offset is read as UTC). Adds the sandboxes whose totals are final and were read (`at`) or written to the database at or after it |
| `project_id` | the token's project | another project's usage (admins) |

The answer holds every sandbox of the project whose totals are not final (each live sandbox, with zeros before its
first tick, and each deleted one still waiting for its final reading), and with `since` also the final ones read or
written at or after `since`. The write time matters: a final reading taken just before a reader's last read can
reach the database after it, with an `at` before that read; by its write it is in the next answer. So a reader that
passes the time of its previous read (less a minute or so for the clocks of the two machines) never misses a
sandbox's final totals, and a sandbox it sees twice changes nothing, since totals are cumulative. A row the conductor froze is in it too: the
freeze writes the row, so a `since` before the freeze returns it, now final, with the `at` it had. The read goes
through two indexes and touches only the rows it answers (migration 0015).

```sh
curl -s "$SANDREDU/v1/usage?since=2026-11-19T00:00:00Z" -H "X-Auth-Token: $TOKEN"
```

Response 200 (measured, the same sandbox as above): `{"usage": [{...the object above...}]}`.

Errors (measured): 400 `Invalid request: since must be an ISO 8601 time, for example 2026-11-19T10:00:00Z`; 403
`Forbidden: policy sandredu:usage:list:project_id` for a member naming another project.

### POST /v1/templates

Register a template.

Policy: `sandredu:template:create`, default admin or project member. Also `sandredu:template:publicize`, default
admin, when `visibility` is `public` or `local_path` is set (`sandredu/api/app.py:779-780`; measured: a member gets
403 for either).

Request body (`API.template_create`, `sandredu/api/app.py:771-824`):

| Field | Type | Required | Meaning |
|---|---|---|---|
| `name` | string | yes | unique within your project |
| `rootfs_image_id` | string | this or `local_path` | Glance image id of the root file system (raw ext4) |
| `kernel_image_id` | string | not for the API (see below) | Glance image id of the kernel |
| `local_path` | string | this or `rootfs_image_id` | a directory on every host holding `vmlinux`, `rootfs.ext4` and `scratch.ext4` (`sandredu/agent/templates.py:73-75`). Needs `sandredu:template:publicize` |
| `visibility` | string | no | `private` (default) or `public`. Every project can see and use a public template |
| `engine` | string | no | `firecracker` (default) or `cloud-hypervisor` |
| `boot_args` | string | no | kernel command line. Default `console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet` |
| `warmup` | string or list | no | commands run in the template VM before its snapshot. A string is split with `shlex.split` into one command; a list must be a list of argv lists, for example `[["node", "-v"]]` |
| `vcpus` | integer | no | default `[seam] default_vcpus` (1) |
| `memory_mb` | integer | no | default `[seam] default_memory_mb` (512) |
| `disk_gb` | integer | no | default `[seam] default_disk_gb` (4) |
| `extra` | object | no | stored, not returned. The default seam reads `extra.warm`: warm VMs to keep per host for this template, instead of `[seam] warm_per_template` (2) (`DefaultSeam.warm_targets`). Warm VMs belong to sandredu's service project, outside the caller's quota, so only admins may set it above `[seam] warm_per_template` (403 otherwise). `extra.elastic` (`max_vcpus`, `min_memory_mb`, `max_memory_mb`) makes the template elastic: its sandboxes can be resized, each within its own range inside those limits, from the size it is created at (`docs/elastic.md`; 400 when the limits do not hold `vcpus` and `memory_mb`, or the engine cannot resize). Reserved, 400 when given: `extra.source` (set by template builds) and `extra.image_generation` (set by `sandredu-manage template set-image`) |

`rootfs_image_id` and `kernel_image_id` must be images the caller's project could use in Glance: public or
community, its own, or shared with it and accepted (admins: any). Others answer 404, the same as unknown ids
(`sandredu/common/glance.py`). Hosts download images with sandredu's service user and check them against Glance's
`os_hash_value` (or the md5 `checksum` of older images); a mismatch fails the download.

A Glance template needs both `rootfs_image_id` and `kernel_image_id` (400 otherwise); hosts need both files
(`TemplateStore.files`, `sandredu/agent/templates.py:77-79`).

Each `warmup` command runs with a 120 s deadline, and a non-zero exit fails the snapshot (`TemplateStore.snapshot`,
`sandredu/agent/templates.py:107-113`). With `[agent] prefault = true` (the default), the last command also runs in
every warm clone before it waits for a claim (`AgentManager._start_vm`, `sandredu/agent/manager.py:247-250`).

Before it registers the template, the API checks that the caller's project could use each Glance image itself
(public, community, its own, or shared with it and accepted; any other answers 404 like a missing image), that a
reporting host offers `engine` (400), and that `vcpus` and `memory_mb` are within the engine's limits (400)
(`check_template_images`, `sandredu/common/glance.py`; `API.template_create`; since b5ef99a and f717922). The template
is `active` at once. Hosts build the snapshot when the conductor plans warm VMs or a cold create needs one.

```sh
curl -s -X POST "$SANDREDU/v1/templates" \
  -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "node", "rootfs_image_id": "0b8e3c1a-5d7f-4e2b-9a6c-3f1e0d2c4b5a",
       "kernel_image_id": "7d9f1b3e-2c4a-4f6e-8b0d-1a3c5e7f9b2d",
       "warmup": "node -v", "vcpus": 1, "memory_mb": 512}'
```

Response 201:

```json
{
  "template": {
    "id": "fc2c322a-a228-4af3-a000-d6ec215d4516",
    "name": "node",
    "project_id": "6c1f0b7e9a2d4c58b1e3f5a7c9d2e4f6",
    "visibility": "private",
    "engine": "firecracker",
    "rootfs_image_id": "0b8e3c1a-5d7f-4e2b-9a6c-3f1e0d2c4b5a",
    "kernel_image_id": "7d9f1b3e-2c4a-4f6e-8b0d-1a3c5e7f9b2d",
    "boot_args": "console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet",
    "warmup": [["node", "-v"]],
    "vcpus": 1,
    "memory_mb": 512,
    "disk_gb": 4,
    "status": "active",
    "created_at": "2026-11-07 04:20:13.118204"
  }
}
```

Errors: 400 for no `name`, or neither `rootfs_image_id` nor `local_path` (both measured), a `rootfs_image_id`
without `kernel_image_id`, a `visibility` other than `public` or `private`, or a non-integer `vcpus`, `memory_mb` or
`disk_gb`; 403 (measured); 404 for a Glance image the project cannot use; 409 for a name already used in the
project. The last two rows of 400 and the 409 were 500 before commit e99a4ff (measured then).

### GET /v1/templates

List templates.

Policy: `sandredu:template:get`, default admin or project reader.

```sh
curl -s "$SANDREDU/v1/templates" -H "X-Auth-Token: $TOKEN"
```

Response 200: `{"templates": [...]}` with your project's templates and every public template, oldest first, in the
form of section 2. Deleted templates are left out. Admins (the `context_is_admin` rule) can add `?all_projects=1` to
see every project's templates, and can show or delete any template by its ID (`sandredu/api/app.py`,
`template_list`, `_template_scope`).

Errors: 403.

### GET /v1/templates/{id}

Show a template, by id or by name.

Policy: `sandredu:template:get`, default admin or project reader.

```sh
curl -s "$SANDREDU/v1/templates/node" -H "X-Auth-Token: $TOKEN"
```

Response 200: `{"template": {...}}`. A deleted template answers 404 (`API.template_show`).

When several visible templates match a name (your private `node` and another project's public `node`), an id match
wins, then your own template, then a public one (`template_get`, `sandredu/db/api.py`).

Errors: 403; 404 for an unknown id or name, a deleted template, or another project's private template.

### DELETE /v1/templates/{id}

Delete a template, by id or by name. The delete is soft: the status becomes `deleted`.

Policy: `sandredu:template:delete`, default admin or member of the template's project. The check uses the template's
project, so a member of another project cannot delete a public template (`sandredu/api/app.py:844-852`).

```sh
curl -s -X DELETE "$SANDREDU/v1/templates/node" -H "X-Auth-Token: $TOKEN"
```

Response 204. A second delete answers 404 (`API.template_delete`; it answered 204 before commit e99a4ff, measured
then). The delete renames the template to `<name>.deleted.<first 8 characters of its id>`, so the name can be used
again at once (unit test `test_deleted_templates_hidden_and_name_reusable`).

Effects: creates from it by name answer 404 and by id 409 (inferred from the rename and from the `active` check in
`API.sandbox_create`; before the rename both answered 409, measured); the conductor's next warm plan removes its warm VMs
(`tests/unit/test_api_flow.py:test_deleted_template_warm_vms_are_trimmed`); hosts remove its files later
(`test_deleted_template_files_are_pruned_on_hosts`); sandboxes already made from it keep running (nothing in the
delete path touches them). The API clears its template cache only in the process that served the delete. Other API
processes can go on creating from the template for up to `[api] template_cache_s` (10 s) plus one background reload
(inferred from `API._template`, `sandredu/api/app.py:384-411`).

Errors: 403; 404.


### POST /v1/templates/builds

A private template of the caller's project, built from a container image (`docs/oci-templates.md`). The build is
recorded, run by a conductor, and answered 202 at once; poll `GET /v1/templates/builds/{id}`. Nothing from the image
runs: its layers are read as tar streams, the guest agent is added as `/sbin/sandredu-guest`, the root filesystem is
made, uploaded to Glance as the project's private image and registered as a template with the cloud's guest kernel.

Policy: `sandredu:template:build`, default admin or project member. Offered once an operator set `[template_builds]
enabled` (Kolla: `sandredu_template_builds`); otherwise 501.

Body:

| Field | Meaning |
|---|---|
| `name` | required: the template's name, free in the project (409 otherwise) |
| `image` | required: `[registry/]repository[:tag][@sha256:digest]`, Docker Hub when no registry is named |
| `vcpus`, `memory_mb`, `disk_gb` | the template's default size, as for `POST /v1/templates` |
| `registry_auth` | `{"username", "password"}` for a private image: used for this build's pull only, never stored or logged |

Response 202: `{"build": {...}}`, a build as below with `status` `queued`. One build per project at a time: 409 while
one is queued or running. 400 for a bad reference or size, or a registry the cloud does not build from (`[template_builds]
allowed_registries`).

A build: `id`, `project_id`, `user_id`, `name`, `image`, `status` (`queued`, `pulling`, `unpacking`, `building`,
`uploading`, `registering`, `done`, `failed`), `digest` (the manifest the image resolved to), `template_id` and
`rootfs_image_id` once done, `error` (why it failed, one line in fixed words), `sizes` (`download_bytes`,
`unpacked_bytes`, `rootfs_bytes`, `files`, `skipped`: device nodes and FIFOs not made), `params`, `cancel_requested`,
`created_at`, `started_at`, `finished_at`, `log` (its last 64 KiB; not in lists) and, for admins, `conductor`.

Limits, each failing the build with the limit named: `[template_builds] max_layers` (64), `max_download_mb` (4096),
`max_unpacked_mb` (8192), `max_read_mb` (16384, against decompression bombs), `max_files` (500000), `max_rootfs_gb`
(20), `max_build_s` (3600). A build reaches public addresses only (a registry or a redirect to a private, loopback,
link-local or CGNAT address fails it, and `[template_builds] deny_cidrs` more), over https, and the registry's token
never follows a redirect to another host. A failed build leaves nothing: its directory is removed and an image it
uploaded deleted. zstd and foreign layers are refused with a reason.

### GET /v1/templates/builds

The project's builds, oldest first, without their logs (`?all_projects=1` for admins). Policy `sandredu:template:get`.

### GET /v1/templates/builds/{id}

One build with its log. Another project's build is 404.

### DELETE /v1/templates/builds/{id}

A queued or running build is cancelled (202 with the build; it stops at its next step and cleans up); a finished one
is forgotten (204; its template stays). Policy `sandredu:template:build`.
### GET /v1/hosts

List sandredu hosts with their warm sets.

Policy: `sandredu:host:list`, default admin.

```sh
curl -s "$SANDREDU/v1/hosts" -H "X-Auth-Token: $TOKEN"
```

Response 200: `{"hosts": [...]}`, sorted by name. Each host has the fields of section 2 plus three more
(`API.host_list`, `sandredu/api/app.py:895-907`):

| Field | Type | Meaning |
|---|---|---|
| `warm` | object | ready warm VMs, keyed `<template id>:<vcpus>c<memory_mb>m` |
| `warm_building` | object | warm VMs being built, same keys |
| `warm_on_networks` | object | warm VMs already on projects' own networks (`[seam] warm_on_networks`, docs/warm-networks.md section 11), which `warm` and `warm_building` leave out: `{"ready": n, "building": n}` |
| `warm_backoff` | object or null | targets whose warm builds are paused after failures, same keys: `{"failures": n, "retry_at": "<UTC>"}` (written by the planning conductor) |
| `sandboxes` | integer | sandboxes on the host in `running`, `paused`, `suspended` or `claiming` |
| `state_disk` | object or null | the host's state filesystem (where sandboxes' disks and suspends are written) as its agent's last report read it with `statvfs`, refreshed every report: `{"total_bytes", "used_bytes", "free_bytes"}`, as `df` counts them (free is what an ordinary user may still write, so used plus free is less than the total by the root-reserved blocks); null when the agent could not read it or is from before 2026-11-21. Alert on it before the disk fills: an idle suspend skips a sandbox once its memory would leave less than max(10 % of the total, 2 GiB) free |

```json
{
  "hosts": [
    {
      "name": "compute1",
      "engines": ["firecracker"],
      "fingerprints": {"firecracker": "fcv1.17.0-3a9f0c2b7d41"},
      "compute_rp_uuid": "2d3c4b5a-6f7e-4d8c-9b0a-1e2f3a4b5c6d",
      "sandredu_rp_uuid": "bb0948b6-ca08-5cce-be20-94f7316dde62",
      "capacity": {"disk_gb": 100, "slots": 200},
      "snapshots": {"fc2c322a-1c512m-n-5e1d9a7b3c": true},
      "data_url": null,
      "disabled": false,
      "last_seen": "2026-11-07 04:47:41.595030",
      "created_at": "2026-11-06 23:58:02.110482",
      "warm": {"fc2c322a-a228-4af3-a000-d6ec215d4516:1c512m": 2},
      "warm_building": {},
      "warm_on_networks": {"ready": 0, "building": 0},
      "sandboxes": 1
    }
  ]
}
```

Errors: 403 for a caller without `admin` (`tests/unit/test_api_flow.py:156-157` expects it).

### GET /v1/metrics

Policy: `sandredu:metrics:get`, default admin. Prometheus text format (`text/plain`), counted from the database on
each request, so every API process answers the same: `sandredu_sandboxes{status,engine}` (warm VMs included),
`sandredu_warm_vms{host,template,vcpus,memory_mb}` (ready ones), `sandredu_warm_vms_on_networks{host}` (ready warm VMs already on projects' own networks, which `sandredu_warm_vms` leaves out), `sandredu_host_up{host}` (reported within
`[conductor] host_down_after_s`), `sandredu_host_disabled{host}`, `sandredu_warm_build_failures{host,template,size}`
(failed warm builds in a row while paused), `sandredu_templates` (`API.metrics`,
`sandredu/api/app.py`; unit-tested). A scraper needs a Keystone token, as for any other call.

### PATCH /v1/hosts/{name}

Disable (drain) or enable a host.

Policy: `sandredu:host:update`, default admin.

Body: exactly `{"disabled": true}` or `{"disabled": false}`. Any other key, or a value that is not a boolean, answers
400 (measured for an extra key; `tests/unit/test_api_flow.py:247` expects 400 for `"yes"`).

```sh
curl -s -X PATCH "$SANDREDU/v1/hosts/compute1" \
  -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" -d '{"disabled": true}'
```

A disabled host gets no cold creates (`Scheduler.candidates` skips it, `sandredu/scheduler/scheduler.py:26`) and no
new warm VMs, and the conductor's next warm plan removes the warm VMs it has (`ConductorManager.plan_warm`). Running
sandboxes stay until they end (`API.host_update`, `tests/unit/test_api_flow.py:test_disable_host_drains_it`). The
update wakes the planning conductor at once (`kick_warm_plan`, a fanout cast), so that warm plan runs within
`[conductor] warm_plan_min_gap_s` instead of at its next interval. Until it has run, creates can still claim warm
VMs already on the host, because the warm claim does not look at `disabled`: the claim query reads only its index,
which keeps concurrent claims from locking each other (`sandbox_claim_warm`, `sandredu/db/api.py`).

Response 200: `{"host": {...}}` with the stored fields of section 2 only (no `warm`, `warm_building`, `sandboxes`).

Errors: 400; 403 for a caller without `admin`; 404 `NotFound` with `host <name> not found` for an unknown host
(`tests/unit/test_api_flow.py:246,248` expects both).

### POST /v1/hosts/{name}/action

A host's maintenance without ending its sandboxes (decision D20, 1 Dec 2026). Policy:
`sandredu:host:update`, default admin.

| Body | What it does | Answer `result` |
|---|---|---|
| `{"action": "save", "wait_s": 30}` | Every claimed sandbox on the host written to the host's disk by its owner process (its memory as Firecracker's full snapshot, its scratch disk, and what the owner process holds), and its owner process ended; no new sandbox starts on the host until they are restored. The host must be disabled first (409 otherwise); its vmm must answer (500 `nothing was saved` otherwise). `wait_s` (0 to 600, 30 by default): how long commands and file calls already running may take to end. Safe to repeat | `host`, `saved` (ids), `not_saved` (`id`, `reason`: they end with the maintenance, as before), `warm` (warm VMs: the pool's, made again after), `took_s` |
| `{"action": "restore", "force": false}` | The saved sandboxes taken over by new owner processes, with the same id, port, address, secrets and event log; running ones run, paused ones are paused, suspended ones stay suspended. The agent does it by itself at its start and from its report loop once the host's vmm was recreated or the host rebooted (a sandbox whose save record does not show that waits); this call is for when that did not happen (`force`: under the same vmm) or to see the outcome | `host`, `restored` (`id`, `state`, `from`, `woke`, `error` when its VM could not come back: it stays suspended, its files kept), `failed` (`id`, `reason`: kept on disk, tried again), `waiting` (saved under the vmm that still runs) |

Both can take minutes (a save writes every sandbox's memory): the API waits up to an hour. While saved, a sandbox's
calls answer 503 with code `saved`, its events are read from its log where it is, and its row keeps its status; a
delete removes it and its files. What a save and a restore do, and what they do not keep (open connections, terminals,
the output of background commands): the operator guide, section 3, "Maintenance without ending sandboxes".

## 4. timings

`POST /v1/sandboxes` returns `timings`: durations in milliseconds, taken inside the services
(`sandredu/api/app.py:483-562`). It exists for measurement. Only the create response carries it.

| Key | Path | Meaning |
|---|---|---|
| `path` | both | `warm` or `cold` |
| `checks_ms` | both | policy, template lookup, seam sizing and quota together |
| `checks_detail_ms` | both | the same split into `policy`, `template`, `seam` and `quota` |
| `warm_db_claim_ms` | both | the warm claim in the database. On the cold path: the attempt that found nothing, or almost nothing when `network_id` ruled the warm path out |
| `agent_claim_ms` | warm | the call to the agent that resumes the VM (after a move, that call alone: the move is `network_attach_ms`) |
| `disk_allocation_ms` | warm | only when `disk_gb` is larger than the warm VM's: booking the larger disk in Placement (`grow_disk_allocation`) |
| `shim` | warm | the owner process's claim: `resume_ms`, `guest_claim_ms`, `claim_total_ms`, and `grow_scratch_ms` when the scratch disk grew; `guest_mtu_ms` when a move onto another network wrote the guest's MTU |
| `network_attach_ms` | warm, on another network | with `[api] warm_network_attach`: the agent call that moves the VM onto a port of that network (`attach_network`), apart from the claim and under `[api] warm_network_attach_timeout_s`; also after a refused or failed move |
| `network` | warm, on another network | the move's own parts (`NetworkManager.attach`): `attach` (true), `port_create_ms`, `plug_ms`, `ovn_installed_ms`, `ovn_installed`, `switch_ms`, `old_port_ms`, `mtu_changed`, `conntrack_flushed` (true: a move whose flush fails is a failed move); with `[agent] ready_ports`, `ready_port` (true: the port step took a port kept ready on that network, one read in Neutron instead of a port create; docs/warm-networks.md section 9) |
| `preplugged` | warm or cold, on another network | with `[seam] warm_on_networks`: true when a warm VM already on that network of the caller's project, with the groups the create named, served it (no move, no port: docs/warm-networks.md section 11), false when one was looked for and none was free; absent when none was looked for (the sandbox network, the owner's own port, volumes, a snapshot, the option off) |
| `conductor` | cold | the conductor's report, see below |
| `cold_reason` | cold | why the create did not take a warm VM: `no_warm_vm` (none free that fits), `no_host_up` (no host counted as up), `disk_does_not_fit` (the larger disk did not fit on the warm VM's host), `warm_claim_failed` (see `warm_claim_failed`), `network`, `volumes` or `snapshot` (requests no warm VM serves); with `[api] warm_network_attach` on, a create on another network also `no_attach_host` (no host up reports `network_attach`), `network_attach_refused` (the move was refused with nothing changed: the VM went back to the warm set, or was deleted when the create had grown its disk booking) and `network_attach_failed` (see `network_attach_failed`) |
| `warm_claim_failed` | cold | only after a failed warm claim: `ms`, how long the agent call took before it failed (at most about `[api] warm_claim_timeout_s`, 5 s by default), and `error`, the exception's class name (`MessagingTimeout` for a claim that outlived that bound) |
| `network_attach_failed` | cold | only after a failed move onto another network: `ms` and `error` as in `warm_claim_failed` (`MessagingTimeout` for a move that outlived `[api] warm_network_attach_timeout_s`, 35 s by default; `MoveFailed` for one that failed after the VM's namespace was touched: its conntrack flush, or its owner process's new egress exception); the VM was deleted |
| `cold_retried_after_delete` | cold | only when the cold path found no host after a failed warm claim and tried once more after that VM's delete freed its room |
| `api_total_ms` | both | the whole API handler |

`conductor` holds `conductor_total_ms`; `agent` with `snapshot_ready_ms`, `shim_start_ms`, `network` and `shim`; and
`claim`, the owner process's claim result with its own `timings` (`ConductorManager.create_sandbox`,
`AgentManager._start`). `network` has `port_create_ms`, `plug_ms`, `ovn_installed_ms`, `ovn_installed`,
`port_from_pool`, `iface_reused`, `gateway_ms` and `gateway_answered` (both null when the port was not checked at
its gateway, `[agent] gateway_check_s`), with `[agent] ready_ports` on another network also `ready_port` (as in the
move's `network` above), and is empty without a network (`sandredu/agent/network.py:1011-1014`).
`agent.shim` has `restore_ms`, `guest_connect_ms`, `start_total_ms`, and `guest_mtu_ms` and `prefault_ms` when they
apply (`Shim.start`).

When a warm claim failed and the request fell back to the cold path, `agent_claim_ms` and `shim` are absent,
`path` is `cold`, `cold_reason` is `warm_claim_failed` and `warm_claim_failed` holds the claim's time and error. The
failed VM's delete runs beside the cold path, not before it (code: `sandredu/api/app.py`, `sandbox_create`).

Cold path example. The shape is measured, except the `network` keys and `guest_mtu_ms`: the unit-test stack has no
network, so those come from the code cited above.

```json
"timings": {
  "checks_ms": 3.1,
  "checks_detail_ms": {"policy": 0.4, "template": 0.1, "seam": 0.1, "quota": 2.5},
  "warm_db_claim_ms": 2.9,
  "path": "cold",
  "conductor": {
    "conductor_total_ms": 790.2,
    "agent": {
      "snapshot_ready_ms": 0.6,
      "shim_start_ms": 402.3,
      "network": {"port_create_ms": 351.0, "plug_ms": 12.4, "ovn_installed_ms": 18.2,
                  "ovn_installed": true, "port_from_pool": false},
      "shim": {"restore_ms": 21.5, "guest_connect_ms": 4.2, "guest_mtu_ms": 1.1, "prefault_ms": 9.8,
               "start_total_ms": 38.0}
    },
    "claim": {"state": "running",
              "timings": {"resume_ms": 0.0, "guest_claim_ms": 3.4, "claim_total_ms": 3.6}}
  },
  "api_total_ms": 801.0
}
```

`POST .../exec` returns its own `timings` with `api_total_ms` and `shim_round_trip_ms` (see that endpoint).

## 5. metadata.rules

`metadata.rules` is a list of rules that the sandbox's owner process checks before a crossing proceeds
(`sandredu/shim/rules.py`). The API checks them before it claims anything (400 for a list that does not parse,
`_rules`, `sandredu/api/app.py`). It sends them to the owner process with the claim on the warm path, or at start on
the cold path. They cannot be changed after the create.

Rule format (`Rule`, `sandredu/shim/rules.py:31-52`):

| Key | Type | Required | Default | Meaning |
|---|---|---|---|---|
| `id` | string | yes | | name used in the `rule.*` records |
| `action` | string | yes | | `allow`, `deny`, `log`, `pause` or `kill` |
| `source` | string | no | `*` | glob on the record's `source` (`fnmatch.fnmatchcase`: case-sensitive, with `*`, `?` and `[...]`) |
| `kind` | string | no | `*` | glob on the record's `kind` |
| `match` | object | no | `{}` | field of `data` to a Python regular expression. Every entry must match. `re.search` is used, so a pattern is not anchored: add `^` and `$` yourself. A missing or null field never matches. Values are compared as `str(value)`, so a list such as `argv` is matched in its Python form; match commands on `cmdline` |
| `message` | string | no | `""` | for `deny`, the error `detail` |

Any other key is an error.

Evaluation (`RuleSet.evaluate`, `sandredu/shim/rules.py:71-80`): rules are tried in order. The first match with
`allow`, `deny`, `pause` or `kill` decides. `log` matches are collected and evaluation goes on. No match means allow.

Where rules run, and what each action does there (`Shim.claim`, `Shim.exec`, `Shim.write_file`, `Shim.read_file`,
`Shim._start_guest_events` in `sandredu/shim/core.py`; `EgressProxy._handle` in `sandredu/shim/egress.py:298-316`):

| Crossing | `source` | `kind` | `data` fields | `deny` | `pause` | `kill` | `log` |
|---|---|---|---|---|---|---|---|
| claim | `api` | `sandbox.claim` | `project_id`, `user_id` | claim refused | no effect | refused, not destroyed | not recorded |
| exec | `api` | `exec.request` | `argv`, `cmdline`, `cwd`, `request_id`, `stdin_bytes` | not run, 403 | runs, then the VM is paused | not run, 403, sandbox destroyed | `rule.match` record |
| file write | `api` | `file.write` | `path`, `bytes`, `sha256` | 403 | no effect | 403, not destroyed | not recorded |
| file read | `api` | `file.read` | `path` | 403 | no effect | 403, not destroyed | not recorded |
| egress connection | `net` | `egress.connect` | `dst_ip`, `dst_port`, `host`, `proto` | connection closed | no effect | closed, sandbox destroyed | not recorded |
| guest process event | `guest` | `proc.exec`, `proc.exit` | see section 7 | `rule.match` record only (it already happened) | VM paused if running | sandbox destroyed | not recorded |

A refusal writes a `rule.deny` record with the rule id. The 403 body does not name the rule: its `detail` is the
rule's `message`, or `denied by rule <id>` when the message is empty (`Denied`, `sandredu/shim/core.py:32-36`).

"Sandbox destroyed" means deleted: the owner process ends the VM at once (its event log's last record is `vm.destroyed`
with `reason` `rule <id>`), and at the host agent's next report (`[agent] report_interval`, 10 s by default; 30 s later
when the first ask could not be served; at most 2 a second per host, in bursts of 10) the conductor deletes the sandbox
as `DELETE /v1/sandboxes/{id}` does: status `deleted`, its vCPUs, memory and slot unbooked, `delete.end` sent, its event
log readable as any deleted sandbox's. An agent restart or the owner process dying in between leaves it `error` and
unbooked until it expires instead. That holds for every crossing where `kill` destroys (exec, a terminal or SSH open,
egress, guest events). Before 30 Nov 2026 such a sandbox stayed `running`, answering 409, and booked until it expired
(`Shim._end_itself`, `AgentManager.ended_sandboxes`, `ConductorManager.sandbox_ended`; unit tests in
`tests/unit/test_ended_sandboxes.py`).

A sandbox's egress rules (those with `source` exactly `net` and `kind` exactly `egress.connect`) can be replaced while
it runs or is paused: the action `egress_rules` (`POST /v1/sandboxes/{id}/action`, section on that route). A rule
whose `source` or `kind` is not a string, or whose `match` is not an object of strings, is refused when the list loads
(400 at create; it was a 500 or a rule that raised on every crossing before 21 Nov 2026).

A `pause` from a rule pauses the VM in the owner process only (`Shim.pause`). The database status stays `running`,
later exec and file calls answer 409 `invalid_state`, and `POST .../action` with `resume` resumes it.

In `egress.connect`, `host` is the TLS SNI or the HTTP `Host` of the connection, or an empty string when neither was
seen, and `proto` is `tls`, `http` or `tcp` (`sandredu/shim/egress.py`). The guest chooses that name, so the proxy
checks it with the sandbox's resolver: the connection goes to an address the name has, and when that differs from the
address the guest asked for, `dst_ip` is the one used and `dst_ip_requested` the one asked for. A name the resolver
does not know (or an address literal other than the destination) leaves `host` empty and is kept in `host_claimed`,
so rules on `host` never match a name that was not checked. Egress records exist only when the
sandbox has a network and `[agent] egress_proxy` is on. Guest records exist only when the guest agent streams process
events; otherwise the log has a `guest.events_unavailable` record.

Example, from the rule examples in `sandredu/shim/rules.py` and `tests/unit/test_api_flow.py`:

```sh
curl -s -X POST "$SANDREDU/v1/sandboxes" \
  -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" -d '{
  "template": "node",
  "metadata": {"rules": [
    {"id": "no-curl-pipe-sh", "source": "api", "kind": "exec.request",
     "match": {"cmdline": "curl .*\\| *(ba)?sh"}, "action": "deny", "message": "piping downloads to a shell"},
    {"id": "egress-allowlist", "source": "net", "kind": "egress.connect",
     "match": {"host": "^(?!(pypi\\.org|files\\.pythonhosted\\.org)$)"}, "action": "deny"},
    {"id": "no-miner", "source": "guest", "kind": "proc.exec",
     "match": {"cmdline": "xmrig"}, "action": "kill"}
  ]}}'
```

The second rule refuses every connection whose `host` is not exactly `pypi.org` or `files.pythonhosted.org`,
including connections with no known host.

An exec that the first rule refuses answers, on the data path and on the RPC path alike:

```json
{"errors": [{"status": 403, "title": "Sandbox error", "detail": "piping downloads to a shell", "code": "denied"}]}
```

The API checks the list before anything is claimed (`_rules`, `sandredu/api/app.py`): a list the owner process could
not load (unknown action, unknown key, bad regular expression, not a list of objects) answers 400, for example
`metadata.rules: rule r1: unknown action 'block'`. Before that check a bad list failed the create with 500 and, on the
warm path, cost a warm VM (measured early on 2026-11-07: one warm VM before the request and none after).

## 6. metadata.idle_pause_s

`metadata.idle_pause_s` asks the owner process to pause the VM after that many seconds of idleness and to resume it
on the next use.

- Value: an integer from 0 to 86400; `true` and `false` are refused. It is checked before anything is claimed, so a
  bad value answers 400 and uses no warm VM (`_idle_pause`, `sandredu/api/app.py:105-112`; measured).
- `0` turns it off. Without the key, the host's `[agent] idle_pause_s` applies, default 0 (`AgentManager._start_vm`,
  `sandredu/agent/manager.py:261-262`).
- Idle means: no API call (exec, file read or write), no guest process event, no egress connection, and VM CPU use
  under 5% of one CPU averaged over 5 s (`Shim._idle_loop`, `Shim.IDLE_CPU_SHARE`; every exec and file call sets
  the activity time, `Shim._exec`, `Shim._write_file`, `Shim._read_file` in `sandredu/shim/core.py`).
- The next exec, file read or file write resumes the VM first, and so does an inbound packet (`Shim._wake`,
  `sandredu/shim/core.py:521-538`). The owner process then sets the guest clock again.
- While the VM is idle-paused, the database status stays `running`: only the owner process knows. `POST .../action`
  with `pause` then hardens the pause (redu's speed plan of 4 Dec 2026, R0): the VM stays paused, its next command,
  file call or inbound packet no longer wakes it, the row says `paused`, the log gets `vm.paused` with `reason: api`
  and `was: idle`, and the answer is `{"state": "paused", "already": true}`; only a resume undoes it, as any pause
  asked for. Before, the pause answered 409 `pause in state paused`, so redu's payment suspension left the sandbox
  wakeable (unit tests `test_a_pause_asked_for_hardens_an_idle_pause_so_only_a_resume_undoes_it` and
  `test_a_pause_that_hardened_an_idle_pause_is_not_woken_by_traffic_once_suspended`). `resume` works.
- Background jobs inside a paused VM are frozen (`[agent] idle_pause_s` help, `sandredu/conf/__init__.py:170-173`).
- The pause writes `vm.paused` with `reason: idle` and `idle_s`; the resume writes `vm.resumed` with
  `reason: auto: <cause>` and `took_ms`.

## 7. Event log records

Every sandbox has one ordered log, written only by its owner process (`sandredu/shim/eventlog.py`). Each record:

| Field | Type | Meaning |
|---|---|---|
| `seq` | integer | 1, 2, 3 and so on, without gaps |
| `t_ns` | integer | host wall clock, nanoseconds since the Unix epoch |
| `mono_ns` | integer | host monotonic clock, nanoseconds; for durations on one host |
| `sandbox_id` | string | the sandbox |
| `source` | string | `engine`, `api`, `net`, `rule` or `guest` |
| `kind` | string | what happened; see the table below |
| `trust` | string | `host`: written by the owner process from what it saw. `guest`: reported by the guest, advisory, since a guest with root can forge it |
| `data` | object | depends on `kind` |
| `prev` | string | `h` of the previous record; 64 zeros for `seq` 1 |
| `h` | string | SHA-256, in hex, of this record without `h` |

`h` is `sha256(json.dumps(record_without_h, sort_keys=True, separators=(",", ":")))` (`_digest`,
`sandredu/shim/eventlog.py:25-27`). `prev` and `h` form a hash chain. A client can check the records it got from the
API the way `verify` (`sandredu/shim/eventlog.py:109-120`) checks the file:

```python
import hashlib
import json


def verify(records, since=0, prev="0" * 64):
    """Check records from GET .../events?since=<since>. prev: the h of record <since> (zeros when since is 0)."""
    for expect, rec in enumerate(records, since + 1):
        body = {k: v for k, v in rec.items() if k != "h"}
        h = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if rec["seq"] != expect or rec["prev"] != prev or rec["h"] != h:
            return False, rec["seq"]
        prev = rec["h"]
    return True, None
```

Measured: this function accepted all 19 records of a test sandbox as the API returned them, the 5 records in the
events example above, and a page starting at `since=3`.

A summary (records with `summary`, the long retention above) has a chain of its own from 64 zeros, but its seqs in
`event` mode are the full log's: they rise and may skip one the full log had lost. Check it with
`rec["seq"] <= last` (the previous record's seq, 0 at first) in place of `rec["seq"] != expect` (code:
`eventlog.Chain`). Its last record, `log.summarised`, has the full log's last `h` as `data.head`: a client that kept
that `h` from a read of the full log can tell the summary came from that log.

Limits (inferred): a client in another language must reproduce Python's `json.dumps` output byte for byte, including
`\uXXXX` escapes for non-ASCII text and Python's float format. The chain has no key and no signature: it shows that a
record in the middle was edited or removed, not that the log was cut at the end or rewritten as a whole.

Kinds (`sandredu/shim/core.py`, `sandredu/shim/egress.py`, `guest/src/events.rs:121-131`):

| `source` | `kind` | `trust` | `data` |
|---|---|---|---|
| `engine` | `shim.start` | host | `pid`, `engine`, `snapshot` |
| `engine` | `vm.saved` | host | `reason`, `from` (the state it was in), `took_ms`, `background_cut`, `bytes` and `memory_mb` when the VM was written now: saved for the host's maintenance (decision D20) |
| `engine` | `vm.save_failed` | host | `error`: its saved state could not be written; it stays suspended |
| `engine` | `sandbox.restoring` | host | `from`, `gap_s` (seconds since the save), `saved_at`; `log_behind` when the log ends before the save's own record |
| `engine` | `sandbox.restored` | host | `from`, `gap_s`, `saved_at`, `woke` (its VM back), `error` (it stays suspended), `took_ms` |
| `engine` | `vm.restore_failed` | host | `error`: the saved state could not be read; nothing changed |
| `engine` | `log.tail_dropped` | host | `bytes`: a last line its writer never finished, cut off when the log was opened again |
| `engine` | `secrets.ca_renewed` | host | `not_after`, `ca_bundles`: the secrets CA made again with the same key (every 30 days) |
| `engine` | `log.parts` | host | `full_days`, `keep_days`: a sandbox with no end, its live log in day parts from now (P39) |
| `engine` | `log.parts_aged` | host | appended (and synced) before the parts are replaced: `summarised`, `trimmed` (parts replaced by their summaries, summaries merged), `records` (each new record's `first_seq`, `seq` and `h`: the chain check needs a later record naming each summary's own hash) |
| `engine` | `log.parts_failed` | host | `error` (the class): the parts could not be aged; they stay as they were, tried again an hour later |
| `engine` | `log.summarised` with `summary` `part` | host | stands for the records `data.first_seq` to its seq (one UTC day of a sandbox with no end, older than 30 days): `data.buckets` (per UTC hour, source, kind and trust: `count`, `first_seq`, `last_seq`, the sums of the sizes and durations), `records`, `verified` (false: the check fails at `first_bad_seq`), `head` (the hash the next record names as `prev`), `claim_project` (when the sandbox's claim is in that day), `named` (the hashes that day's `log.parts_aged` records named) |
| `engine` | `log.trimmed` with `summary` `trimmed` | host | stands for the records `data.first_seq` to its seq, whose summaries were older than 730 days: `records`, `parts`, `verified`, `first_bad_seq`, `head`, `claim_project`, `named` |
| `engine` | `secrets.ca_renew_failed` | host | `error` (the class): tried again an hour later |
| `engine` | `vm.restored` | host | `timings`, `engine_timings`, `guest_boot_id` |
| `engine` | `vm.net_config` | host | `interface`, `mtu`, `ok`, `error` |
| `engine` | `vm.paused` | host | `reason`: `warm`, `api`, `idle` (with `idle_s`) or `rule <id>`; `was: idle` when the pause hardened an idle pause (the VM was already paused) |
| `engine` | `vm.resumed` | host | `timings` after a claim; `reason: api`; or `reason: auto: <cause>` with `took_ms`; a wake from a suspend: `from: disk`, `reason` (`api`, `exec`, `read_file`, `write_file`), `took_ms`, `engine_timings` |
| `engine` | `vm.snapshot` | host | `snapshot`, `took_ms`, `bytes` (a user snapshot or a fork's, decision D14) |
| `engine` | `vm.suspended` | host | `reason`, `from` (`running` or `paused`), `took_ms`, `bytes`, `memory_mb` |
| `engine` | `vm.suspend_failed` | host | `reason`, `error`: it goes on as it was |
| `engine` | `vm.disk_stranded` | host | `directory`, `error`: a failed suspend could not put the VM's disk back; it stays there |
| `engine` | `vm.stop_incomplete` | host | `error`: a suspend's VM was killed, and what it left goes with the engine's clean-up |
| `engine` | `vm.wake_failed` | host | `reason`, `error`: it stays suspended with its files |
| `engine` | `vm.net_rate` | host | `mbit`, `at` (`start` or `claim`): the bandwidth cap set on its VM (docs/net-rate.md); none without a cap |
| `engine` | `vm.destroyed` | host | `reason`; `suspended: true` when it was suspended |
| `engine` | `guest.events_unavailable` | host | `error` |
| `engine` | `guest.set_time_failed` | host | `error`: a wake could not set the guest's clock |
| `engine` | `events.guest_dropped` | host | `reason` (`size` or `rate`), `dropped`, `dropped_total`, `budget_bytes`, `rate_per_s`: guest events over the sandbox's budget, at most one note a minute |
| `engine` | `disk.grown`, `disk.not_grown` | host | `disk`, `from_bytes` and `to_bytes`, or `want_bytes` and `error` (a create's larger disk) |
| `engine` | `sandbox.resized`, `sandbox.resize_cpus_left` | host | the size reached (`docs/elastic.md`), or `vcpus` and `error` |
| `engine` | `volume.attached` | host | `volume_id`, `slot`, `guest_device`, `mount_path`, `formatted`, `ms` |
| `engine` | `volume.detached` | host | `volume_id`, `slot`, `unmounted`, `killed` (`<pid> <name>` of each process a forced or a delete's unmount killed); a detach of a running sandbox also `in_vm`, `forced`, `ms` |
| `api` | `sandbox.claim` | host | `owner` (`project_id`, `user_id`), `request_id`, `rules` (the rule ids) |
| `api` | `exec.request` | host | `argv`, `cmdline`, `cwd`, `request_id`, `stdin_bytes` |
| `api` | `exec.result` | host | `request_seq`, `exit_code`, `signal`, `guest_duration_us`, `host_round_trip_ms`, `stdout_bytes`, `stderr_bytes`, `stdout_sha256` |
| `api` | `file.write` | host | `path`, `bytes`, `sha256` |
| `api` | `file.read` | host | `path` |
| `net` | `egress.connect` | host | `dst_ip`, `dst_port`, `host`, `proto` |
| `net` | `egress.close` | host | `seq` (of the connect), `bytes_up`, `bytes_down`, `duration_ms` |
| `net` | `egress.bytes` | host | `bytes_up`, `bytes_down`: every connection's bytes since the sandbox's start (a warm VM: its claim, where a record of 0 follows any earlier one), open ones included; `open` (connections open then). Each time they grow by 256 MiB, at most a minute after they change, and at the end (docs/net-rate.md) |
| `net` | `egress.error` | host | `seq`, `error` |
| `api` | `egress.rules` | host | the action `egress_rules`: `rules` (the new egress rules' ids), `count`, `sha256` (of their canonical JSON), `definition` (the list, up to 64 KiB of JSON; else `definition_bytes`), `previous` (the same of the egress rules it replaced), `request_id`, `by` (`user_id`, `project_id`) |
| `rule` | `rule.deny` | host | `rule`, `message`, and `seq` for exec; for egress: `rule`, `seq` and the `egress.connect` fields; an open connection a change of egress rules closed also `open: true` and `rules_seq` (the `egress.rules` record) |
| `rule` | `rule.match` | host | for exec: `rules` (ids of the `log` rules) and `seq`; for guest events: `rule`, `action`, `seq` |
| `guest` | `proc.exec` | guest | `pid`, `ppid`, `argv`, `cmdline`, `t_ns` (guest clock) |
| `guest` | `proc.exit` | guest | `pid`, `exit_code`, `exit_signal`, `t_ns` |

The log keeps sizes and the SHA-256 of `stdout`, never the output or file content itself.

A warm sandbox's log starts with `shim.start`, `vm.restored` and `vm.paused` (`reason: warm`), written when the warm
VM was built, then `sandbox.claim` and `vm.resumed` (measured; `tests/unit/test_api_flow.py:112` checks the first
four).

## 8. Unclear or inconsistent in the code

This file documents the behavior as it is. Its first version listed 23 points; these are fixed now, each with a unit
test (commits e99a4ff and after):

- Errors after RPC: `<Class>_Remote` exceptions are mapped by their original name, without the remote traceback.
- Bad input answers 400: `vcpus`, `memory_mb`, `disk_gb`, `timeout_s` (create), `timeout_ms` (exec), `mode` (file
  write), `since` and `limit` (events), the types of `metadata` and `env`, a template name already used (409), a
  Glance template without `kernel_image_id`, a `visibility` other than `public` or `private`.
- `argv` must be a non-empty list (a string used to run its characters).
- `metadata.rules` is checked before a warm VM is claimed.
- Deleted templates are not listed or shown, a second delete answers 404, and the name can be used again.
- `?all_projects=1` lists no warm VMs that belong to no project.
- The event log of a deleted sandbox can be read (the host keeps the archive for
  `[agent] events_retention_hours`, or for `[agent] long_retention_projects` the full log and then its summary).
- The 504 detail names "conductor or host agent".
- Exec output says when it was cut (`stdout_truncated`, `stderr_truncated`).
- Exec can run as long as its own `timeout_ms`; the owner-process socket no longer stops it at 120 s.
- API calls on a sandbox count as activity for idle pause.
- A wrong method answers 405 with `Allow`.
- Fork answers 501 everywhere (it wrote a snapshot nothing could use).
- `fault` is returned with the sandbox.
- A template name that matches several templates resolves to the caller's own first, then a public one.
- `since` and `limit` are checked: below 0 (or 1 for `limit`) or not a number answers 400. The detail names the
  bound (`limit must be at least 1`); before 2026-11-07 10:55 UTC it said `between 1 and None`.

Still open:

1. Rule actions differ by crossing (section 5): `kill` destroys only for exec, egress and guest events; `pause` acts
   only for exec and guest events; `log` writes `rule.match` only for exec. `exception.Denied` is never raised, and a
   403 for a denial does not name the rule.
2. A `deny` rule on `sandbox.claim` makes both paths fail in turn: the warm claim is refused, the API deletes that
   warm VM, and the cold build is refused too (inferred from `API.sandbox_create` and `Shim.claim`, not run).
3. Ranged reads need a template whose guest agent knows `offset` (built after 2026-11-07); older templates answer 501
   for a part that starts after 0.
4. Idle pause is invisible in the API: the status stays `running` (the owner process resumes on the next call).
5. Exec, files and action check the database status only while the API process has not cached the sandbox's host
   (`API._where_is`). Later calls go straight to the agent, and the owner process's state decides.
6. The version headers are only on JSON responses, and `/v1/` (trailing slash) answers 404.
7. `engine` is checked against the engines hosts reported (400 for one no host runs), but only once a host has reported:
   before that, any name is accepted.
8. Disabling a host does not stop warm claims on it until the warm plan it wakes has run (section 3, PATCH;
   inferred: a short window, not measured).
9. `sandredu:template:publicize` also guards `local_path` (`sandredu/common/policies.py`).

## 9. How the measured claims were checked

On 2026-11-07 between 04:47 and 04:49 UTC, with the working tree at `d21d5d1` and the `.venv` packages (oslo.messaging
18.3.1, oslo.policy 6.0.1, WebOb 1.8.11, Routes 2.5.1, keystonemiddleware 13.0.2):

- A scratch pytest module, not kept in the repo, sent the requests named in this file through `API.__call__`. It
  used the fixtures of `tests/conftest.py` and `tests/unit/test_api_flow.py` (`stack`): the real API, conductor,
  agent and in-process owner process, with the fake engine and fake guest of `tests/unit/fakes.py`, SQLite and
  `[api] auth_strategy = noauth`. It ran in one process with `.venv/bin/python -m pytest -q -p no:cacheprovider`.
  The status codes and bodies it saw are the ones quoted in this file.
- The 413 body came from the same stack with `[quota] driver = unified_limits` and the `FakeEnforcer` of
  `tests/unit/test_quota.py`, with a `sandboxes` limit of 0.
- The RPC error shapes came from raising `ShimError` and `SandboxNotFound`, passing each through oslo.messaging's
  `serialize_remote_exception` and `deserialize_remote_exception` (the pair the AMQP driver uses), and raising the
  result from a stub agent behind `API.__call__`. Nothing was run against RabbitMQ.
- The fake engine has no network, no egress proxy and no fork support, so statements about those are **code** only.

Not run: Keystone and keystonemiddleware, the Kolla deployment, Firecracker and Cloud Hypervisor.

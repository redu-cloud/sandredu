# Using sandredu: a guide for agent developers

This guide is for people who write agents and tools that run code in sandredu sandboxes. It shows the common tasks
with the OpenStack CLI, `curl` and Python, and says what to expect from each call. Every field, status code and
record is in the [API reference](../reference/api.md); operators read the [operator guide](../admin/operator-guide.md).

A sandbox is a small virtual machine (a Firecracker or Cloud Hypervisor microVM) with its own kernel, root file
system, scratch disk and, when the cloud gives it one, a Neutron port. You create it from a template, run commands
and move files through the API, and delete it when you are done. Every call that crosses into the sandbox is written
to the sandbox's event log, and rules you give at create time can refuse or stop what you do not want.

Claims in this guide follow the repository's labels: **measured** (a command was run, the record is named),
**code** (read in the code, file named) or **inferred** (reasoning, not yet checked).

## Contents

1. [What you need](#1-what-you-need)
2. [Quick start](#2-quick-start)
3. [Creating a sandbox](#3-creating-a-sandbox)
4. [Running commands](#4-running-commands)
5. [Files](#5-files)
6. [Pause, resume, suspend and idle pause](#6-pause-resume-suspend-and-idle-pause)
7. [Network and egress](#7-network-and-egress)
8. [Rules](#8-rules)
9. [The event log](#9-the-event-log)
10. [Templates](#10-templates)
11. [Errors and retries](#11-errors-and-retries)
12. [Quotas and limits](#12-quotas-and-limits)
13. [Docker inside a sandbox](#13-docker-inside-a-sandbox)
14. [Snapshots and fork](#14-snapshots-and-fork)
15. [Patterns for agents](#15-patterns-for-agents)

## 1. What you need

- **A project-scoped Keystone token**, as for any OpenStack service. The `member` role in the project lets you
  create, run commands, move files and delete; `reader` lets you list, show and read event logs
  ([API reference, Authorization](../reference/api.md#authorization)). Operators can change this in `policy.yaml`.
- **The endpoint**, from the Keystone catalog: service type `sandbox`. The CLI and the Python client find it on
  their own.
- **The CLI plugin and Python client**, from this repository (the package is not on PyPI): `pip install .` in a
  checkout installs the `openstack sandbox ...` commands next to `python-openstackclient`, and the `sandredu.client`
  module (`setup.cfg`, `openstack.cli.extension`).
- **A template** to create sandboxes from. `openstack sandbox template list` shows your project's templates and the
  public ones. Section 10 says how to make your own.

Credentials come from the usual places: `clouds.yaml` with `--os-cloud` (or `OS_CLOUD`), or an `openrc` file.

```sh
export OS_CLOUD=mycloud
openstack sandbox template list
```

For `curl`, take the endpoint and a token from the CLI:

```sh
export SANDREDU=$(openstack endpoint list --service sandbox --interface public -f value -c URL)
export TOKEN=$(openstack token issue -f value -c id)
```

## 2. Quick start

### CLI

```sh
ID=$(openstack sandbox create --template node --name demo -f value -c id)
openstack sandbox exec "$ID" -- node -v
openstack sandbox delete "$ID"
```

`openstack sandbox exec` prints the command's standard output and standard error and exits with the command's exit
code, so it works in shell scripts and `&&` chains (`ExecSandbox`, `sandredu/osc/v1/sandboxes.py`; code). Commands
take the sandbox id, not its name: names are free-form and need not be unique.

### curl

```sh
ID=$(curl -s -X POST "$SANDREDU/v1/sandboxes" -H "X-Auth-Token: $TOKEN" \
       -H "Content-Type: application/json" -d '{"template": "node"}' | jq -r .sandbox.id)
curl -s -X POST "$SANDREDU/v1/sandboxes/$ID/exec" -H "X-Auth-Token: $TOKEN" \
     -H "Content-Type: application/json" -d '{"argv": ["node", "-v"]}'
curl -s -X DELETE "$SANDREDU/v1/sandboxes/$ID" -H "X-Auth-Token: $TOKEN"
```

### Python

`sandredu.client.Client` works on a keystoneauth session, the same session `openstacksdk` and the OpenStack CLI
use:

```python
import openstack
from sandredu.client import Client

conn = openstack.connect(cloud="mycloud")
c = Client(conn.session)

sb = c.sandbox_create("node", name="demo", timeout_s=900)
try:
    r = c.sandbox_exec(sb["id"], ["node", "-v"])
    print(r["exit_code"], r["stdout"])
finally:
    c.sandbox_delete(sb["id"])
```

The client raises `sandredu.client.APIError` for any status other than 200, 201 and 204; the exception has
`status` and `body` (`sandredu/client.py`; code).

If your code already uses openstacksdk, `sandredu.sdk` adds a `sandbox` proxy to the connection, with sandboxes and
templates as openstacksdk resources (`sandredu/sdk.py`; unit tests in `tests/unit/test_sdk.py`). It has no file calls:
use `sandredu.client` for those.

```python
from sandredu.sdk import SandboxService

conn.add_service(SandboxService(service_type="sandbox"))
sb = conn.sandbox.create_sandbox(template="node")
print(conn.sandbox.execute(sb, ["node", "-v"])["stdout"])
conn.sandbox.delete_sandbox(sb)
```

Any keystoneauth session can also call the API directly:

```python
ep = conn.endpoint_for("sandbox", interface="public").rstrip("/")
sb = conn.session.post(ep + "/v1/sandboxes", json={"template": "node"}).json()["sandbox"]
```

## 3. Creating a sandbox

`POST /v1/sandboxes` returns when the sandbox runs and can take commands
([reference](../reference/api.md#post-v1sandboxes)). The fields you will use most:

| Field | CLI option | Meaning |
|---|---|---|
| `template` | `--template` | template name or id (required) |
| `name` | `--name` | free-form label, shown in lists |
| `timeout_s` | `--timeout <seconds>` | lifetime. The sandbox is deleted when it ends. Default 3600, at most 365 days (31536000) unless your cloud set less |
| `env` | `--env KEY=VALUE` (repeat) | environment variables for every command in this sandbox |
| `vcpus`, `memory_mb`, `disk_gb` | `--vcpus`, `--memory <MiB>`, `--disk <GiB>` | size, if you need other than the template's |
| `network_id` | `--network` | a Neutron network of yours, or a shared one, instead of the default sandbox network |
| `metadata.rules` | `--rules <json>` | rules (section 8) |
| `metadata.idle_pause_s` | `--idle-pause <seconds>` | pause after this much idle time (section 6) |
| `metadata` (other keys) | `--metadata KEY=VALUE` | stored and returned as given |

### Warm and cold

Most creates take a **warm** VM: a VM restored from the template's snapshot ahead of time, waiting for a claim
(running for public templates, paused for private ones by default: `[agent] keep_warm_running`). The create resumes
it if it is paused and hands it your `env` and rules. Measured on the single-node test VM
(`docs/report.md`, numbers table; raw files in `docs/measurements/`): create to the end of the first command had a
median of 33 to 46 ms on the warm path, across both engines and both OpenStack releases tested, and about 480 ms on
the cold path, where a host restores a new VM for the request.

You get the cold path when:

- you ask for a `vcpus` or `memory_mb` other than the template's (warm VMs have the template's size),
- you give a `network_id` other than the default sandbox network,
- or no warm VM is left at that moment (for example in a burst larger than the warm set).

How many warm VMs a template keeps is the cloud operator's setting: a fixed count per host (a template's `--warm`,
or `[seam] warm_per_template`), or a count the service sizes from the template's recent creates
(`[seam] warm_max_per_template`, [operator guide](../admin/operator-guide.md), section 2).

A larger `disk_gb` keeps the warm path when the host has room: the scratch disk grows at the claim, and the guest
grows its file system online (code: `Shim._grow_scratch`, `sandredu/shim/core.py`; unit tests
`test_a_bigger_disk_grows_the_scratch_disk_at_claim` and `test_a_warm_claim_books_a_bigger_disk_in_placement_first`).

The create response has `timings.path`, `warm` or `cold`, so you can see which one you got. Claimed warm VMs are
replaced within moments (code: the conductor's warm planning runs again after each claim,
`ConductorManager.post_claim`, `sandredu/conductor/manager.py`).

### Lifetime

`timeout_s` sets `expires_at`. The conductor deletes sandboxes past it, checked every 60 s by default, so a sandbox
can live up to about a minute past its time (code: `ConductorManager.reconcile`). To keep it longer, extend it
(`{"action": "extend", "timeout_s": N}`, `openstack sandbox extend --timeout <seconds>`): it then ends N seconds from
then, never sooner than it already would. A sandbox lives at most 365 days from its create, extends included (the
cloud's `[api] max_lifetime_days`; 30 days until 30 Nov 2026): a create or extend asking for more than that in one go
answers 400, and an extend that would end later is cut to the last second of that time (`"capped": true`). Pick a
timeout that covers the task, and delete the sandbox yourself when the task ends. The timeout is the safety net for an
agent that crashes.

### Environment

`env` must be an object of strings: names not empty and without `=` or NUL, values without NUL, at most 64 KiB in
all. Anything else answers 400 before a warm VM is used (code: `_env`, `sandredu/api/app.py`). The values reach the
guest at the claim and are not stored in the database or the event log (code: `guest/src/main.rs`, `/run/sandredu-env`).
Even so, prefer short-lived credentials: a command in the sandbox can read them.

## 4. Running commands

`POST /v1/sandboxes/{id}/exec` runs one command and waits for it to end
([reference](../reference/api.md#post-v1sandboxesidexec)).

```sh
openstack sandbox exec "$ID" -- python3 -c 'print(6*7)'
openstack sandbox exec "$ID" --cwd /srv --env DEBUG=1 --timeout 120000 -- make test
openstack sandbox exec "$ID" --stdin "hello" -- wc -c
```

```python
r = c.sandbox_exec(sid, ["python3", "-c", "print(6*7)"])
r = c.sandbox_exec(sid, ["make", "test"], cwd="/srv", env={"DEBUG": "1"}, timeout_ms=120000)
```

Request fields:

- `argv`: a list, run without a shell. Use it for anything built from untrusted text: no quoting problems.
- `command`: a string, run as `/bin/sh -c <command>`, for pipes and redirects. If both are given, `argv` wins.
- `env`, `cwd`, `stdin`: extra variables for this command, the working directory (default `/root`), text for
  standard input (default: standard input is `/dev/null`).
- `timeout_ms`: default 60000 (one minute), at most 3600000 (one hour). At the deadline the guest kills the
  command's whole process group with SIGKILL.

The result:

```json
{"exit_code": 0, "signal": null, "stdout": "42\n", "stderr": "", "stdout_truncated": false,
 "stderr_truncated": false, "duration_ms": 9.8, "timings": {"api_total_ms": 16.1, "shim_round_trip_ms": 11.0}}
```

- `exit_code` is null when a signal ended the command; `signal` then holds it (9 after a timeout kill).
- A program that cannot start is not an API error: `exit_code` is 127 and `stderr` starts with `sandredu-guest:`.
- `stdout` and `stderr` are decoded as UTF-8 (bad bytes replaced) and cut at 1 MiB each by default;
  `stdout_truncated` and `stderr_truncated` say when that happened. For large or binary output, write it to a file
  and read the file (section 5).
- `duration_ms` is the time inside the guest. Measured on the test VM: about 5 ms for a whole exec through the API
  (`docs/report.md`).

Each command starts with a clean environment: `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`,
`HOME=/root`, `LANG=C.UTF-8`, `TERM=xterm`, then the create request's `env`, then this request's `env` (code:
`guest/src/main.rs`, `exec`). Commands run as root inside the VM. The VM, not the user inside it, is the boundary.

### Long-running and background work

An exec waits for the command, up to its `timeout_ms` (one hour at most), and every proxy on the way must keep the
request open that long. For longer work, servers, or output you want to see as it comes, start a **background
command**: `"wait": false` answers at once, and you read its output in parts, kill it, or list it later.

```sh
X=$(openstack sandbox exec "$ID" --background -- npm run build)     # prints the command's exec ID
openstack sandbox exec output "$ID" "$X" --follow                   # its output as it comes; exits with its code
openstack sandbox exec list "$ID"                                   # running ones and the last that ended
openstack sandbox exec kill "$ID" "$X" --signal TERM                # its whole process group
```

The same in Python (`sandredu.client.Client`):

```python
x = client.exec_start(sandbox_id, ["npm", "run", "build"])
for stream, text in client.exec_follow(sandbox_id, x["id"]):       # ("stdout" | "stderr", text), then ("exit", x)
    if stream == "exit":
        print("exit code", text["exit_code"])
    else:
        print(text, end="")
```

Over HTTP: `POST .../exec` with `"wait": false` answers 202 with `{"exec": {"id": ...}}`; `GET .../execs/{id}` with
`stdout_offset` and `stderr_offset` (the `*_next` of the last answer) and `wait_ms` (up to 20000) waits for new output
and returns it; `DELETE .../execs/{id}` sends a signal (KILL by default). Without `timeout_ms` a background command
runs until it ends, is killed, or the sandbox goes. The last 1 MiB of each output stream is kept; older output is
dropped and counted (`stdout_lost`). Details: [../reference/api.md](../reference/api.md), "Background commands".

A running background command keeps the sandbox from being paused for idleness, so a server started this way keeps
answering.

### Concurrency

A sandbox runs up to 16 commands at once by default, and a project up to 4 per API process. One more waits up to
2 s for a running command to end, then answers 429 `TooManyRequests` (code: `[agent] max_execs_per_sandbox`,
`[api] max_execs_per_project`, `[api] exec_slot_wait_ms`). Operators can change all three. Retry a 429 after a short
wait.

## 5. Files

```sh
openstack sandbox file put "$ID" ./data.csv /srv/data.csv --mode 0644
openstack sandbox file get "$ID" /srv/report.json --output report.json
```

```python
c.file_put(sid, "/srv/data.csv", open("data.csv", "rb").read(), mode="0644")
with open("big.tar", "rb") as f:                      # any size, read and sent one part at a time
    c.file_upload(sid, "/srv/big.tar", f)
data = c.file_get(sid, "/srv/report.json")
```

- `PUT .../files?path=...` writes the body to the path, replacing a file that is there and creating missing parent
  directories. `mode` is octal (`0644`, `755`).
- One request carries at most 12 MiB less 64 KiB (12517376 bytes) of a file; a larger body answers 413 before
  anything is sent (code: `MAX_FILE_BYTES`, `sandredu/api/app.py`). A longer file goes in parts: its first part
  with PUT, each next part with `PATCH .../files?path=...&offset=N`, written in place at that offset in the file
  (decision D27; [API reference](../reference/api.md), "PATCH /v1/sandboxes/{id}/files"). The Python client's
  `file_put` and `file_upload` and `openstack sandbox file put` do that for you, so they write files of any size.
  Templates built before 19 Dec 2026 take no parts (501, nothing written): build them again.
- `GET .../files?path=...` returns the raw bytes when the file fits in one answer (8 MiB). A longer file answers
  413 with its size; read it in parts with `Range: bytes=start-end` (206 answers with `Content-Range`). The Python
  client's `file_get` and `openstack sandbox file get` do that for you, so they read files of any size (code:
  `API.file_get`, `Client.file_get`; unit tests in `tests/unit/test_file_ranges.py`). Templates built before
  2026-11-07 can only read from the start of a file: a part from a later offset answers 501.
- Large uploads: the client and the CLI send them in parts (above), or the sandbox downloads them itself when it
  has a network (section 7).
- A missing file answers 502 with code `guest` and the guest's error text.

Each read and write is recorded in the event log with the path; writes also record the size and SHA-256. The
content itself is never logged.

## 6. Pause, resume, suspend and idle pause

```sh
openstack sandbox pause "$ID"
openstack sandbox resume "$ID"
```

A paused sandbox keeps its memory and stops running. Exec and file calls on it answer 409 until you resume it.
Resume also sets the guest clock again.

**Idle pause** pauses the VM by itself when nothing happens, and resumes it on the next call:

```sh
openstack sandbox create --template node --idle-pause 300
```

- Idle means no exec or file call, no process starting in the guest, no network connection out, and less than 5%
  of one CPU used over 5 s (code: `Shim._idle_loop`, `sandredu/shim/core.py`).
- The next exec or file call resumes the VM first, and so does a packet arriving for it. That call takes a little
  longer than usual. `tools/measure_idle_resume.py` measures how much against a real cloud.
- While idle-paused, the sandbox still shows `running`. Only its event log (`vm.paused` with `reason: idle`) tells.
- Background jobs inside a paused VM are frozen. A background command started with `--background` (`"wait": false`)
  keeps the sandbox from idle pause while it runs; jobs started some other way (`nohup ... &` inside an exec) do not.

Without `idle_pause_s`, the host's default applies, which is off unless the operator set one.

**Suspend to disk** frees the memory too: the sandbox's memory and disks go to its host's disk and its VM ends.

```sh
openstack sandbox suspend "$ID"
openstack sandbox resume "$ID"      # or just run a command in it
```

- A suspended sandbox shows `suspended`. It keeps its id, its network and floating IP, its files, its rules, its
  event log and its lifetime: it still ends at its `expires_at`, and `extend` works on it.
- It wakes on `resume` or on its next exec or file call, and, when idle pause had put it to sleep (the host suspends
  sandboxes paused that long), on inbound traffic: the first request waits for the wake instead of being refused. It
  wakes on the same host, where it was: its processes go on, its
  memory and files are as they were, and its clock is set again. A Docker container keeps running across it. In the
  test cloud a 1 GiB sandbox suspended in 1.6 to 11.7 s (the slowest with the test PC short of memory), and a
  command woke it in 0.31 to 0.37 s.
- After a wake its memory comes back from the host's disk as it is used, so work that touches a lot of memory is slow
  at first: reading 300 MB the sandbox held took 4 to 18 s right after a wake, against 0.19 to 0.24 s before the
  suspend, and a suspend soon after a wake took up to 26 s (measured in the nested test VM, `tools/check_suspend.py`;
  a host on bare metal reads its disk faster).
- Its host may give its CPUs and memory to other sandboxes meanwhile. When the host has no room for it when it should
  wake, the call answers 409 and it stays suspended: try again later.
- It cannot be suspended while a volume is attached, while a background command runs, or while a command or a file
  transfer is under way (409, nothing changes). Detach, wait for the command, or kill it first.
- Pause, snapshots, fork, resize and volume changes answer 409 while it is suspended: resume it first.
- Suspend needs an engine that can snapshot a sandbox (Firecracker); elsewhere it answers 409.

## 7. Network and egress

With a network, a sandbox gets a Neutron port and an IP address (`ip_address` in the sandbox). On the shared
sandbox network a deleted sandbox's port may be given to a later sandbox, so do not treat an address as a lasting
identity. How it can reach out
depends on the deployment; with the defaults (code: `[agent] egress_proxy = True`, `[agent] egress_non_tcp = dns`,
`sandredu/conf/__init__.py`; `sandredu/agent/network.py`):

- **TCP** connections leave through a proxy owned by the sandbox's host process. The proxy records each connection
  in the event log (`egress.connect`, then `egress.close` with byte counts) and applies your rules to it.
- **DNS** goes to the sandbox's own resolver, which the proxy also uses.
- **Link-local addresses** such as the cloud's metadata service (169.254.169.254) are refused (code:
  `EgressProxy._local`, `sandredu/shim/egress.py`).
- **Other traffic** (UDP other than DNS, ICMP and the rest) is dropped. Measured in the VM on 2026-11-07 at 09:04
  UTC: UDP to 1.1.1.1:53 got no answer and ping failed, while HTTPS to pypi.org worked (`RUNLOG.md`).
- **Inbound**: sandboxes on the shared sandbox network get a security group with no ingress rules, so other
  sandboxes cannot reach them (`kolla/ansible/roles/sandredu/tasks/register_security_group.yml`; code).

For a connection, the proxy takes the name the guest sent (TLS SNI or HTTP `Host`) and checks it with the
sandbox's resolver. The connection goes to an address that name has. A name the resolver does not know leaves the
record's `host` empty, so a rule on `host` cannot be fooled by a made-up name (code: `sandredu/shim/egress.py`;
measured at the same time: a request with the name `pypi.org` sent to 1.1.1.1 went to a pypi.org address, and a
made-up name was kept as `host_claimed` with `host` empty).

To allow only some sites, add an egress rule (section 8). With your own `network_id`, the sandbox uses your network
and its security groups; the create takes the cold path.

## 8. Rules

Rules are a list in `metadata.rules`, given at create time. The sandbox's host process checks them before each
crossing: a command, a file read or write, a network connection, or a process the guest reports. They cannot be
changed after the create. The API checks the list before anything is claimed, so a broken rule answers 400 and
costs nothing (code: `_rules`, `sandredu/api/app.py`).

A rule:

```json
{"id": "no-curl-pipe-sh", "source": "api", "kind": "exec.request",
 "match": {"cmdline": "curl .*\\| *(ba)?sh"}, "action": "deny", "message": "piping downloads to a shell"}
```

- `id`: a name for the rule; it appears in the event log.
- `source` and `kind`: which records it looks at (globs). The useful pairs: `api` `exec.request` (commands),
  `api` `file.write` and `api` `file.read` (files), `net` `egress.connect` (connections), `guest` `proc.exec`
  (processes started in the guest).
- `match`: field of the record to a regular expression. Every entry must match. The search is not anchored: add `^`
  and `$` yourself. Match commands on `cmdline` (the command as one string), not on `argv`.
- `action`: `allow` or `deny`; `kill` (deny and destroy the sandbox: its VM ends at once, and at the host agent's
  next report, 10 s by default, it is deleted as a `DELETE` does, so it books nothing after); `pause` (let it run,
  then pause the VM); `log` (record a match and go on).
- `message`: the error text a `deny` returns.

Rules are tried in order and the first match decides; `log` matches are recorded and evaluation goes on. No match
means allow.

Three examples, as one create:

```sh
openstack sandbox create --template node --rules '[
  {"id": "no-curl-pipe-sh", "source": "api", "kind": "exec.request",
   "match": {"cmdline": "curl .*\\| *(ba)?sh"}, "action": "deny", "message": "piping downloads to a shell"},
  {"id": "only-pypi", "source": "net", "kind": "egress.connect",
   "match": {"host": "^(?!(pypi\\.org|files\\.pythonhosted\\.org)$)"}, "action": "deny"},
  {"id": "no-miner", "source": "guest", "kind": "proc.exec", "match": {"cmdline": "xmrig"}, "action": "kill"}
]'
```

- The first refuses a command such as `curl https://x | sh` with 403 and `"code": "denied"`. The command does not
  run.
- The second refuses every connection whose checked name is not exactly `pypi.org` or `files.pythonhosted.org`,
  including connections with no known name.
- The third destroys the sandbox when a process named like `xmrig` starts inside it, however it was started.

What each action does depends on the crossing: for example, a `deny` on a guest process cannot undo it (the
process already started), so it only records the match. The table in the
[API reference, section 5](../reference/api.md#5-metadatarules) lists every case.

Guest process records (`trust: guest`) come from the guest agent. A program with root in the sandbox could stop or
forge them, so treat rules on them as a tripwire, not a wall. Rules on `api` and `net` records act on what the host
itself sees.

## 9. The event log

```sh
openstack sandbox event list "$ID" --limit 50
openstack sandbox event export "$ID" -o events.jsonl
```

Every sandbox has one ordered log, written by its host process: commands (`exec.request` and `exec.result`), files,
connections, pauses, rule decisions, and processes the guest reports. Each record has `seq` (1, 2, 3, without gaps),
times, `source`, `kind`, `trust` (`host` or `guest`), `data`, and two hashes: `prev` and `h`. Records chain by hash,
so an edited or removed record in the middle shows.

- `GET .../events?since=<seq>&limit=<n>` pages through the log (up to 10000 records a page). Pass the last `seq` you
  got as `since`.
- `openstack sandbox event export` fetches every page and checks the chain as it goes (`--no-verify` to skip). The
  Python client has `sandbox_events_all(sid)`, which pages for you.
- The log keeps sizes and SHA-256 of output and files, not the content.
- The log can still be read after the sandbox is deleted, while the host keeps it (168 hours by default; code:
  `[agent] events_retention_hours`). A cloud can keep the logs of chosen projects longer (`[agent]
  long_retention_projects`): in full for 30 days, then only their times, kinds, sizes and durations until 730 days
  after the end. Those later records have `"summary"`, and their chain is their own (the API reference, section 7).

Checking the chain in Python (the same check the export runs):

```python
import hashlib
import json


def verify(records, since=0, prev="0" * 64):
    for expect, rec in enumerate(records, since + 1):
        body = {k: v for k, v in rec.items() if k != "h"}
        h = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if rec["seq"] != expect or rec["prev"] != prev or rec["h"] != h:
            return False, rec["seq"]
        prev = rec["h"]
    return True, None
```

The chain has no key: it shows edits in the middle, not a log cut at the end or rewritten whole. If you need that,
keep the last `h` you saw and compare it later.

## 10. Templates

A template is a root file system and a kernel (two Glance images), a default size, an engine and optional warm-up
commands. sandredu makes a snapshot of a booted VM from it, and every sandbox starts from that snapshot.

```sh
openstack image create --disk-format raw --container-format bare --file rootfs.ext4 my-rootfs
openstack image create --disk-format aki --container-format aki --file vmlinux my-kernel
openstack sandbox template create my-tools --rootfs my-rootfs-id --kernel my-kernel-id \
  --vcpus 1 --memory 1024 --warmup "python3 -c 'import numpy'"
```

- The root file system is a raw ext4 image whose `/sbin/sandredu-guest` is the guest agent, started as PID 1 by the
  default boot arguments. `scripts/build-template.sh` builds one (Ubuntu 24.04 with Node.js) without host root; the
  operator guide's templates section has the details.
- Warm-up commands run once in the template VM before the snapshot, each with a 120 s deadline. Load what your
  sandboxes will need (imports, caches), so every sandbox starts with it in memory.
- `--engine` picks `firecracker` (default) or `cloud-hypervisor`. Both gave close numbers in the measurements.
- Your templates are private to your project. Public templates, and templates from a host path, need the admin
  role.
- Deleting a template stops new creates from it; sandboxes already made from it keep running.

## 11. Errors and retries

Errors share one body: `{"errors": [{"status": ..., "title": ..., "detail": ..., "code": ...}]}`. `code` is set only
for errors from the sandbox's host process. The request id is in the `x-openstack-request-id` header; give it to
your operator with any report.

| Status | Meaning | What to do |
|---|---|---|
| 400 | bad input | fix the request; do not retry |
| 401 | no or expired token | get a new token |
| 403 | policy, or code `denied`: a rule refused it | do not retry the same call |
| 404 | no such sandbox (or another project's), or code `gone` | the sandbox is gone; create a new one |
| 409 | the sandbox is paused, being deleted or not ready; suspended, and its host has no room to wake it now; or code `invalid_state` | resume it (later, for a suspended one), or check its status |
| 413 | quota exceeded; the body or file is too large; or a file read without `Range` is longer than 8 MiB | delete sandboxes you no longer need or ask for a higher limit; read long files in parts (section 5) |
| 416 | a `Range` that starts at or after the end of the file | the file is shorter than you thought: `Content-Range` gives its size |
| 429 | too many commands running at once | wait a moment and retry |
| 500 | an error inside the service | retry once; if it repeats, report it with the request id |
| 501 | fork, or a file part from an offset after 0 on a template built before 2026-11-07 | not available there; rebuild the template for parts |
| 502 | code `guest`: the guest agent failed the call, for example a missing file | read `detail`; usually do not retry |
| 503 | on a create: no host can take the sandbox now (`NoValidHost`). On a call to a sandbox: its host has stopped reporting (`AgentUnavailable`, the detail says for how long). Any call: a service the cloud needs did not answer (`Service Unavailable`) | create: retry after some seconds. Call: the sandbox is unreachable until its host comes back; retry later, or create a new one if you cannot wait. `Service Unavailable`: retry with backoff |
| 504 | the call timed out inside the cloud | check the state (see below) before retrying |

A create is not idempotent. If a create answers 504 or the connection drops, the sandbox may still have been made:
list your sandboxes, find it by the `name` you gave (names are yours to make unique), and use or delete it (inferred
from `API.sandbox_create`: a cold create the conductor finishes after the API gave up is kept; the timeout deletes it
in the end).

## 12. Quotas and limits

When the operator turns quotas on, four Keystone unified limits apply to your project: `sandboxes`, `sandbox_vcpus`,
`sandbox_memory_mb` and `sandbox_disk_gb` (code: `RESOURCES`, `sandredu/common/quota.py`). The Kolla role registers
defaults of 20 sandboxes, 40 vCPUs, 40960 MiB and 400 GiB (`kolla/ansible/roles/sandredu/defaults/main.yml`); your
cloud may set others. Over a limit, a create answers 413. Warm VMs waiting in the warm set do not count against your
project; a sandbox counts while it is `building`, `claiming`, `running`, `paused` or `suspended` (code: `project_usage`,
`sandredu/db/api.py`).

Other limits, with their defaults (operators can change most):

| What | Limit |
|---|---|
| Lifetime | `timeout_s`, default 3600 s, at most 365 days from the create, extends included |
| Command deadline | `timeout_ms`, default 60 s, at most 1 h |
| Command output | 1 MiB each for stdout and stderr, then cut |
| Commands at once | 16 per sandbox, 4 per project per API process |
| File write | 12 MiB less 64 KiB per request; longer files in parts (`PATCH` at an offset) |
| File read | 8 MiB per answer; longer files in parts (`Range`) |
| Request body | 16 MiB |
| `env` | 64 KiB in all |
| Event log page | 10000 records |

## 13. Docker inside a sandbox

Docker runs in a sandbox (decision D14; **measured** in the test VM on Firecracker under the jailer, 1 vCPU and
1024 MiB: `docs/measurements/vm_docker_inside_8ce49a0_firecracker.json`, `tools/check_docker_inside.py`). The guest
kernel has what Docker needs (namespaces, cgroup v2 with the cpu, memory, io and pids controllers, overlayfs, veth,
bridge, netfilter with NAT; not IPVS, which only Swarm's load balancer uses), and the guest mounts cgroup v2 itself.
Two things to know: the sandbox's root is an overlay, on which Docker's overlay2 driver cannot stack, so put
`/var/lib/docker` on the scratch disk's ext4; and there is no init system, so start `dockerd` yourself, as a background
command.

```sh
# 1. install (Ubuntu's archive; 30.1 s measured)
apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends docker.io
# 2. /var/lib/docker on the scratch disk's ext4
mkdir -p /run/sandredu-scratch && (mountpoint -q /run/sandredu-scratch || mount -o noatime /dev/vdb /run/sandredu-scratch)
mkdir -p /run/sandredu-scratch/docker /var/lib/docker && mount --bind /run/sandredu-scratch/docker /var/lib/docker
# 3. dockerd as a background command (exec with "wait": false), ready in 1.1 s measured
dockerd --storage-driver=overlay2 >/tmp/dockerd.log 2>&1
```

Then `docker run`, `docker build` and containers' own network work as usual: measured, a container ran in 0.30 s,
fetched a file from the internet through Docker's NAT and the sandbox's egress in 0.37 s, and a Dockerfile built in
0.63 s (Docker 29.1.3, containerd 2.2.1, runc 1.3.4, storage driver overlay2, cgroup driver cgroupfs). Images come
from wherever the sandbox's egress and rules let it reach. A sandbox of 512 MiB is tight for apt and dockerd
together: 1024 MiB had 750 MiB available after the checks.

**Docker ready in about a second, every time.** Install it once, then take a snapshot of that sandbox while dockerd
runs (section 14), and start each new sandbox from the snapshot: measured, a new sandbox in 2.61 s whose dockerd
answered 0.91 s later and ran a container in 1.03 s, its containers' network working (`tools/check_docker_snapshot.py`,
`docs/measurements/vm_docker_snapshot_0e8aaf5_firecracker.json`). For that, start dockerd detached from an ordinary
command (`nohup dockerd --storage-driver=overlay2 >/tmp/dockerd.log 2>&1 &`), not as a background command: a snapshot
is refused while a background command runs.

## 14. Snapshots and fork

A snapshot keeps a sandbox as it is at that moment, its memory and its disks, so new sandboxes can start from exactly
there (decision D14; Firecracker sandboxes). A fork does both at once: a new sandbox that is a running copy of this
one, for trying two things from one state.

```sh
openstack sandbox snapshot create --name before-upgrade <sandbox>     # the sandbox pauses while its memory is written
openstack sandbox snapshot list
curl -X POST "$SANDREDU/v1/sandboxes" -d '{"snapshot": "<snapshot id>", "name": "try-a"}' ...  # starts from it
openstack sandbox fork --name try-b <sandbox>                         # a running copy, now; no snapshot left behind
openstack sandbox snapshot delete <snapshot>                          # what was made from it goes on
```

What to know:
- A sandbox made from a snapshot has the snapshot's template, engine and size, and its processes go on where they
  were (programs running, files written, memory as it was); it is a new sandbox with its own id, network address and
  lifetime. Connections that were open at the snapshot are cut.
- A memory snapshot restores only on a CPU like the one it was taken on, so the snapshot stays on its sandbox's host
  and sandboxes made from it start there: if that host is full or down, the create fails.
- Not with a volume attached (detach it first), not while a background command runs, and not while a command or a file
  transfer is under way (the snapshot resets the guest's connections; take it when the call has ended); a fork of a
  sandbox on a port of its own is refused (a port serves one sandbox). A fork does not copy the parent's metadata
  except its rules and idle pause.
- A project holds at most `[api] max_snapshots_per_project` snapshots (10 by default); a fork's snapshot is not
  counted (it is deleted once the new sandbox runs), nor is one in error (delete it).

## 15. Patterns for agents

- **One sandbox per task.** Create it when the task starts, delete it when the task ends, set `timeout_s` to a
  little more than the task's budget. Creates are cheap on the warm path, so there is little reason to share a
  sandbox between tasks or users.
- **Use `argv` for anything a model wrote.** It avoids shell quoting, and rules see the command as given.
- **Put guardrails in rules, not in the agent.** A rule is enforced by the host, even when the agent's own checks
  are wrong or the model is talked into something.
- **Keep the event log.** Export it before you delete the sandbox if you need it longer than the host keeps it. It
  is the record of what the agent did.
- **Long sessions:** use idle pause, so a session that waits for a person does not hold a running VM; start servers
  and long jobs as background commands, which keep it awake while they run.
- **Check `timings.path`** in create responses if latency matters: a cold create is about ten times slower than a
  warm one, and usually means your request's size or network differs from the warm VMs'.
- **Treat a sandbox as lost on 503 `AgentUnavailable`.** Its host stopped reporting; it may come back, but a task
  with a deadline is better served by a new sandbox (creates avoid that host) than by waiting. Retry 503 `NoValidHost`
  and `Service Unavailable` with backoff; they say the cloud is short of room or of a service for a moment.
- **Do not reuse an id after a 409 `SandboxDestroyed`.** Something deleted the sandbox while it was built (your own
  cleanup, for example); create a new one.

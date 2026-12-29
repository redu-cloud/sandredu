# Direct commands on a network of the owner's

A sandbox on a network of its owner's (a create with `network_id` of the project's own) can answer commands directly:
its owner process serves `POST /exec` on `[agent] direct_port` of the sandbox's own address, inside the sandbox's
network namespace, to whoever holds the sandbox's token. A client on that network (another sandbox of the project, a VM
there) then runs a command in about the owner process's own round trip to the guest, instead of through the API, any
service in front of it, and the agent. Built 2 Dec 2026 for a startup of about 36 ms measured from one sandbox starting
another on the same network: through the API a command cost 40 to 45 ms from inside a sandbox, most of it the hops,
not the command (the owner process's own round trip: 2.25 ms p50 on a live cloud that day).

## When a sandbox gets one

All of these, checked by the API before the claim (`_direct_wanted`) and by the agent at it (`_direct_for`):

- the create asks for it: `"direct": true` in its body (a front service asks only for callers it lets run commands,
  so no endpoint runs for one that never uses it);
- the claim's host reports a `direct_port` (its agent runs this release with the setting on); an agent from before is
  never asked;
- the caller passes `sandredu:sandbox:exec`;
- the network is the caller's project's own: Neutron, asked as the caller, says it is the project's, not shared and not
  external (on another party's network the sandbox's address may later be someone else's, who would then receive the
  commands meant for it); not a port the caller brought. Neutron says `shared` relative to the project asking, so a
  network its owner shares with chosen projects (an RBAC `access_as_shared` policy) still counts as the owner's own:
  those projects can reach the port where the security group lets them, and an address freed by a sandbox's end may go
  to one of their ports. Share such a network only with projects you trust, or keep direct commands off;
- the VM's namespace was made with the port's rule (`NetHandle.direct_port`): never on the cloud's sandbox network,
  never a namespace made before the setting;
- a warm claim (a VM moved onto the network, or one already there). Cold creates, forks and creates from snapshots get none;
  so a create that starts cold because the warm VMs left are on a host that lacks the CPU for it (`cold_reason` `busy_host`:
  [placement.md](placement.md#where-a-sandbox-gets-its-cpu)) gets none either.

The agent makes a new token at each such claim (`secrets.token_urlsafe(32)`) and gives it to the owner process with
the API's own exec limits. The owner process starts the endpoint once the VM is handed over, bound to the sandbox's own
address only, and answers with the port only; one that cannot start leaves the sandbox without it (`direct.failed` in
its event log, by the error's type). The API puts `direct: {"address": "IP:PORT", "token": ...}` into the create's
answer: in that answer only, never in the database, never in a later read, never logged.

### The socket bound ahead (5 Dec 2026)

A warm VM built on a network of an owner's, in a namespace with the port's rule (`[seam] warm_on_networks`), has the
endpoint's socket made when it starts (redu's speed plan of 4 Dec 2026, S3 M1): its owner process binds the sandbox's
own address and the port inside the namespace, by a thread of its own as before, and does not listen. The kernel
refuses every connection to a port where a socket is bound but not listening, as where nothing is bound: no handshake
completes and nothing waits in a queue (tested in `tests/unit/test_direct_prebound.py`). The agent names it
(`direct_bind` in the owner's configuration) only under the conditions above that do not depend on a claim: the setting
on, the namespace's rule, the network not the cloud's sandbox network, an address. The claim that asks for the endpoint
then only listens on that socket and wakes the thread that waited to accept on it, with the token and limits that claim
brings (a live cloud, 4 Dec: 1.7 to 1.9 ms p50 of a claim went to making those threads and the socket). It serves one
claim at most, for that namespace, address and port only. A claim that does not ask, a VM moved by `attach_network`
(another address), a start that fails, the agent's `direct_stop` and a destroy close it unused; the socket is then made
at the claim as before. Every property on this page holds unchanged: who gets an endpoint and when, the token made per
claim, the limits, nothing on stderr, the guest refused its own endpoint, the port taken from guests, where it can be
reached from.

## The endpoint

`POST /exec` with `Authorization: Bearer <token>` and a `Content-Length`. The body and the answer are the API's
(`POST /v1/sandboxes/{id}/exec`): `argv` or `command`, `stdin`, `cwd`, `env` (no NUL bytes, at most 64 KiB, as the
API), `timeout_ms`; `exit_code`, `signal`, `stdout`, `stderr`, `stdout_truncated`, `stderr_truncated`, `duration_ms`, and
`timings` (`direct_total_ms`, `shim_round_trip_ms`). Plain HTTP/1.1 with kept connections.

| Answer | When | Connection |
|---|---|---|
| 401 `unauthorized` | no token, another scheme, a wrong token (constant-time compare), or an endpoint that was replaced | closed, no body read |
| 404, 405, 411, 413 | another path, another method, no `Content-Length` (or `Transfer-Encoding`), a body over 1 MiB | closed, no body read |
| 431 | a head over 16 KiB or 32 header lines | closed |
| 400 `invalid_request` | a body the API would refuse | kept |
| 403 `denied_by_rule` | the sandbox's rules refuse the command | kept |
| 409 `sandbox_suspended`, `sandbox_not_running` | the API wakes a suspended sandbox: ask it there | kept |
| 409 `sandbox_paused` | the command would wake a sandbox idle pause put to sleep, and no lease allows `resume` (below): nothing ran | kept |
| 503 `sandbox_saved` | saved for its host's maintenance: ask the API | kept |
| 429 `busy` | 8 commands already run through the endpoint | kept |
| 502 `guest_error`, 500 `internal` | the guest did not answer, or anything else; no detail is given | kept |

A request's head and body must arrive within 5 s of its first byte; an answer may be read at 256 KiB/s or more after
that; a kept connection with no request for 30 s is closed; at most 16 connections, 4 from one address; 8 commands at
once, counted apart from the API's own count of a sandbox's commands. Nothing is ever written to the owner process's
stderr.

A client goes back to the API when it could not connect, and on every answer but 200, 400 and 403. A network error
after the request was sent leaves it unknown whether the command ran: a client never runs it again on its own (the
TypeScript SDK answers `ran: "unknown"`).

## What it keeps and what it does not

- Every command runs through `Shim.exec`, as the API's do: the sandbox's rules apply, and `exec.request` (with
  `via: direct` and the client's address) and `exec.result` go into its event log. An idle-paused VM is woken only
  while the front service's lease allows `resume` for this token (rule I11 of docs/direct-pause-resume.md); otherwise
  409 `sandbox_paused`, and the command goes to the API, which checks the account's gates before it wakes it.
- Not on this path: the API's per-project command slots, keystone authentication, and anything a service in front
  of the API does per command (its audit rows, rate limits and API key scopes). The token stands for all of it: it
  goes only to a caller that may run commands, and only once.
- A credential limited by URL path (keystone application credential access rules, a front service's per-route
  scopes) that may create sandboxes but not call `POST .../exec` still gets a token through the create; a front service
  must hand `direct` on only to callers it lets run commands (redu: the key's exec scope).
- The guest's egress proxy refuses it the sandbox's own address on that port (a new proxy too, after a failed save), and
  the endpoint does not listen on the TAP's link-local address. With `[agent] egress_proxy = false`, or through a
  floating IP or a machine of its own that the security group lets in, the guest can reach its own endpoint like any
  client; it still needs the token, and holding it gives nothing the guest cannot already do in its own VM.
- Reaching the port needs the security group of the sandbox's port to let it in (for example from the project's own
  group); the cloud's sandbox network lets nothing in.
- A sandbox's own TCP to that port of another address on its own subnet is forwarded by its namespace, not through its
  egress proxy (3 Dec 2026: a new connection through the proxy cost 5 to 9 ms and every command a relay each way).
  Those connections are not in its egress log and not under its egress rules; the endpoint they reach logs every
  command with the client's address. Its TCP to its own address on that port is dropped.
- The token travels in plain HTTP on the owner's own network, as any service of the owner's on that network would.
- A sandbox restored after its host's maintenance (Shim.save) starts without an endpoint; a client finds it gone and
  goes back to the API.

## Pause and resume (5 Dec 2026)

A token may also carry `pause` and `resume` (a create that asks `"direct_ops": ["pause", "resume"]`, with `[api]
direct_state_ops` on, a caller that passes `sandredu:sandbox:action`, a host that reports them and an owner process
that confirms them; the create's `direct` then names `ops`, always with `exec`). `POST /pause` and `POST /resume` on
the same endpoint, with no body (or `{}`), change the VM only while the owner process holds a valid lease from the
front service, which says the account's gates pass; a direct resume undoes only a direct pause; each call's record is
written ahead with a number without gaps (`direct_n`). The whole contract, its answers and its records:
[direct-pause-resume.md](direct-pause-resume.md).

## Revoking a token

`POST /v1/sandboxes/{id}/action` with `{"action": "direct_revoke", "reason": "..."}` (policy
`sandredu:sandbox:direct_revoke`, the front service's role; served whatever `[api] direct_state_ops` says): every
request checked after it is refused (401, exec included), answered at once, and the endpoint then stops with every
connection. An owner process from before it is stopped through its `direct_stop`. A front service revokes the tokens
of a deleted or expired API key this way (closes finding 4 of the 2 Dec 2026 review).

## Switching it off

Set `[agent] direct_port = 0` and reconfigure the agents: at its start each agent stops every running owner process's
endpoint whose port is not the setting's (`_direct_sweep`, op `direct_stop`, `direct.stopped` in the event log), and
every connection to it ends. A claim also stops any endpoint from before it. One sandbox's token: the revoke above.
Pause, resume and wakes alone: `[api] direct_state_ops = false` (every lease lapses within 7 s; exec goes on).

## Settings

| Setting | Where | Default |
|---|---|---|
| `[agent] direct_port` | each agent (`sandredu_agent_direct_port` in the role); never the egress proxy's port | `0`: off |
| `[api] direct_state_ops` | the API: pause and resume on new tokens, and the lease route served | `false` |

The port is taken from guests on networks of their owners: TCP to it never reaches the guest once the setting is on
(the namespace's rule delivers it in the namespace, before the DNAT to the guest), whether or not an endpoint runs.
Customers' own services must use other ports. The rule is written when the namespace is made or moved, so the setting
reaches warm VMs built after it.

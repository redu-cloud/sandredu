# Interactive terminals (design)

Status: design, 2026-11-22. Built in the commits that follow this note;
what was measured is in RUNLOG.

## What is asked

A terminal (a PTY session) for any sandbox, private ones included, over a websocket, authorised and project-scoped
exactly like the API's other sandbox routes, so that redu can relay it to a browser without the sandbox having a
public address. Idle timeout, one session per request, output never logged. Today redu starts ttyd inside public
sandboxes only (redu-webservice `backend/src/services/cloud/sandbox/terminal.ts`, read, not changed), and the engine
has no PTY exec.

## Choice: a session token from the API, the websocket at a proxy (as Nova's consoles)

The API runs under uWSGI with a fixed number of threads per process (`kolla/ansible/roles/sandredu/templates/
sandredu-api-uwsgi.ini.j2`: `threads = {{ sandredu_api_threads }}`, 8 by default). A websocket held in an API thread
for a terminal's life would take that thread from every other request: eight open terminals stop the process
(**inferred** from the ini; uWSGI gives each request a thread until it returns). Nova solved the same problem for VNC
and serial consoles with a separate websocket proxy and short-lived tokens (`POST /servers/{id}/remote-consoles`
answers a URL with a token; nova-novncproxy and nova-serialproxy check it). sandredu does the same, so operators meet
a pattern they know (decision D8):

1. `POST /v1/sandboxes/{id}/terminal` on the API: Keystone token, the sandbox looked up as every sandbox route does
   (`API._where_is`: another project's sandbox is 404, a sandbox that is not live 409), policy
   `sandredu:sandbox:terminal` (default: admin or member, as exec). It answers a one-time token and the websocket URL.
2. `GET <url>` with `Upgrade: websocket` at **sandredu-wsproxy**, a small asyncio service. It checks the token and
   opens a stream to the agent on the sandbox's host over the signed data path (P14). The token carries what the
   proxy needs, so the proxy reads no database.
3. The agent opens the stream to the sandbox's owner process, which opens a vsock connection to the guest agent;
   the guest agent starts the command on a new PTY.

Each layer is a byte pipe after the open; only the ends (the proxy and the guest agent) read the frames.

## The token

`v1.<base64url>`: AES-256-GCM over a JSON object, with the token key, HMAC-SHA256(`[data_path] secret`,
"sandredu-wsproxy-token"). The API derives it from the secret it has; the proxy is configured with the key itself
(`[wsproxy] token_key`, printed by `sandredu-manage data-path token-key`; Kolla writes it) and with nothing else of
the cloud's secrets. The object: kind (`terminal`), sandbox id, project, user, session id, idle timeout, the agent's
data path URL, `exp`, a 128-bit nonce, and the agent's stream request itself: its JSON body (sandbox, nonce, expiry,
the session's command, size, env, cwd) and its `X-Sandredu-Auth` signature, made by the API with the host's key. The
proxy forwards that request as it is: it cannot sign one, so a proxy taken over cannot reach an agent with anything
the API did not authorise (security review, finding 3). Encrypted, not only signed, because the env may hold values
the caller would not want readable by whoever relays the token.

The token lives `[wsproxy] token_ttl_s` (60 s), at most `[data_path] max_skew_s` less 15 s, since the agent checks the
signature's time against that skew. One session per token: the proxy and the agent each remember the nonce until it
expires, at most 2000 live nonces of one project per proxy (one project cannot fill the table for the others), and
the agent's data path also refuses a replayed signature. An agent restart forgets its nonces; a token then still
expires within its time.

The token travels in a header, never in the URL (proxies and HAProxy log URLs): `Authorization: Bearer <token>` for
servers such as redu's backend, or, for a browser (which cannot set headers on a websocket), as the subprotocol
`sandredu.token.<token>` next to `sandredu.terminal.v1`. The token's characters are all allowed in a subprotocol.

## The websocket (what redu implements)

- Client to proxy, binary message: input bytes for the terminal (keystrokes, pastes).
- Client to proxy, text message: JSON. `{"type": "resize", "cols": C, "rows": R}`. Other types are ignored.
- Proxy to client, binary message: the terminal's output bytes.
- Proxy to client, text message: `{"type": "ready", "pid": N}` once the command runs; `{"type": "exit",
  "exit_code": N, "signal": S}` when it ends, then a close with 1000.
- Close codes: 1000 the command ended; 1001 the client left, does not answer pings or does not read; 1008 token
  refused after the upgrade (reuse at the host); 1011 internal error; 4403 a rule denied it; 4404 the sandbox is gone;
  4408 idle timeout; 4409 the sandbox cannot take a terminal now (suspended, paused by its owner, being destroyed);
  4410 ended by its host (the sandbox was deleted); 4429 too many sessions; 4501 the sandbox's template has a guest
  agent without terminals, or the cloud's data path to the host is not TLS. The close reason is fixed words; nothing
  from the host or the guest.
- A token that is missing, malformed, expired or for another path is refused before the upgrade with 401.
- The proxy pings every `[wsproxy] ping_interval_s` (30 s) and closes a client that does not answer within two.

## Guest agent: the `pty` operation

`{"op": "pty", "argv": [...], "env": {...}, "cwd": ..., "cols": C, "rows": R, "term": ...}` on a vsock connection of
its own. The guest agent opens a PTY (`/dev/pts/ptmx`), starts the command in a new session with the PTY as its
controlling terminal, and answers `{"type": "pty_opened", "pid": N}`. With no argv it starts root's login shell
(`/bin/bash -l`, else `/bin/sh -l`). The env is built as exec builds it (PATH, HOME, LANG, the sandbox's env from its
claim, the request's), with `TERM` (`xterm-256color` unless given), `USER`, `LOGNAME` and `SHELL`.

After that answer the connection carries binary frames both ways: one byte kind, four bytes length (big-endian), the
payload, at most 64 KiB.

| kind | direction | payload |
|---|---|---|
| 1 data | both | input to the PTY, or its output |
| 2 resize | host to guest | cols and rows, two bytes each |
| 3 exit | guest to host | JSON `{"exit_code", "signal"}`; the last frame |

When the command ends the guest sends `exit` and closes. When the host closes first (the user left, the idle timeout,
a destroy), the guest closes the PTY's master: the kernel sends SIGHUP to the session, as a dropped SSH connection
does; a command still running 3 s later gets SIGKILL to its process group. Jobs the user put in their own process
groups (`nohup`, `setsid`, `&` with job control) are not killed, as after an SSH logout.

A template built before this guest agent answers `unknown variant pty`: the owner process reports `unsupported`, the
proxy closes with 4501. Such a template gets terminals once it is built again with the new guest agent.

## Owner process (sandredu-shim)

A `stream_open` request on a control-socket connection of its own turns that connection into the stream. Before the
guest is asked:

- the call counts as a call that uses the VM for the stream's whole life (`Shim._vm_call`): a suspend is refused
  while a terminal is open (its VM would end under it), and a suspended sandbox answers `suspended`;
- an idle-paused VM is woken (`Shim._wake`); a VM paused by its owner or a rule answers `invalid_state`;
- at most `limit` streams per sandbox (the agent sends `[agent] max_streams_per_sandbox`, 4);
- `terminal.open` goes to the event log (source `api`) with the session id, the command (root's login shell is
  written as `/bin/bash -l` with `login_shell: true`), the size, the user and the request id, and the sandbox's rules
  are evaluated on it as an `exec.request` (with `terminal: true`), so a rule that denies a command denies the same
  command as a terminal, and `{"match": {"terminal": "True"}, "action": "deny"}` turns terminals off. Rules never see
  what is typed into a terminal;
- the guest's answer to `pty` must come within `STREAM_OPEN_S` (15 s) in all, at most 4 KiB, for this request: a
  guest that stalls or sends other frames does not keep the stream's slot (security review, finding 5); only an
  integer `pid` of it reaches the client.

While it lasts, input bytes are activity for idle pause (and wake an idle-paused VM), output is not (a busy program
keeps the VM awake by its CPU anyway); an open terminal with nothing typed lets the VM pause, and the next key wakes
it. A snapshot is refused while a stream is open (a snapshot resets the guest's vsock connections); a destroy closes
every stream. With no byte either way for the session's idle timeout (default `[terminal] idle_timeout_s`, 900 s;
a request may ask for 60 s up to `[terminal] max_idle_timeout_s`, 14400 s), the owner process closes it.

`terminal.close` goes to the event log with the session id, why it ended (`ended`, `idle`, `client`, `destroyed`),
the bytes each way and the duration. No output, no input and no hash of either is written anywhere: a hash of a
short session can be guessed.

## Agent

`POST /v1/stream/terminal` on the data path, signed like `/v1/call/*` (the host's key over the method, path and
body; the API signs it). The agent refuses a token nonce it has seen (`[wsproxy] token_ttl_s` plus the clock skew),
counts streams (`[agent] max_streams`, 128, below the data path's `max_connections`, and `[agent]
max_streams_per_project`, 32), opens a connection to the owner process,
sends `stream_open` and reads its answer. On success it answers `101 Switching Protocols` (`Upgrade:
sandredu-stream/1`) with the owner process's answer in the `X-Sandredu-Stream` header, and copies bytes both ways
until either side closes. On failure it answers the error as calls do (JSON, the owner process's code). The copy is
one thread per stream with non-blocking sockets, because the data path may be TLS and an SSL socket must not be
read and written from two threads at once.

## sandredu-wsproxy

A process of its own (console script `sandredu-wsproxy`, Kolla container `sandredu_wsproxy` from the API's image,
HAProxy frontends internal and external on `[wsproxy] bind_port`, 9072; the agent data path has 9071). Its config is
its own (Kolla renders `sandredu-wsproxy.conf.j2`): the token key, its listener, `[data_path] ca_file` for agents
with TLS, nothing else; it reads no database and holds no Keystone, RabbitMQ or database credentials. It connects to
an agent only over TLS unless `[wsproxy] allow_plain_agents` (off by default, and the API then answers 501 for a host
with a plain data path): after the upgrade a terminal's bytes carry no signature, so on plain HTTP anyone on the
management network could read and type into the session (security review, finding 2). Its own listener can be TLS
(`[wsproxy] cert_file`, `key_file`; not wired in the Kolla role yet). Limits: `[wsproxy] max_sessions` (1000 per
process) and `max_sessions_per_project` (50); every write to a client or an agent is bounded by `[wsproxy]
ping_interval_s`, so a client that stops reading is closed, and the agent's connection is closed whatever ends a
session (security review, findings 1 and 4). It logs one line when a session opens and one when it closes (sandbox, project,
user, duration, bytes each way, close code), never data and never the token. The websocket is wsproto (sans-IO, in
OpenStack's upper constraints) over asyncio streams.

The API answers the URL from `[wsproxy] base_url` (for example `wss://sandbox.example.com:9072`); without it a
terminal request answers 501, as a cloud that does not offer terminals.

## What redu does with it

redu's backend asks `POST /v1/sandboxes/{id}/terminal` with the caller's project token (as for exec), opens the
websocket at `url` with `Authorization: Bearer <token>` and the subprotocol `sandredu.terminal.v1`, and relays
messages to the browser's websocket as they are. It may also hand `url` and `token` to the browser, which then offers
`["sandredu.terminal.v1", "sandredu.token." + token]`; the proxy must then be reachable from browsers. Nothing is
started inside the sandbox (no ttyd, no port opened, no public address).

## Ending sessions on demand (redu's review of 892a71a, item 2)

An engine terminal is a root shell, and only its idle timeout (up to 4 h, and none while bytes flow) or the sandbox's
end used to end it. `POST /v1/sandboxes/{id}/action` `{"action": "end_sessions"}` ends the sandbox's terminal and SSH
sessions through the engine now: all of them, `"kind": "terminal"` or `"ssh"`, or the one `"session_id"` (the `id`
its answer gave). The owner process stops their relays and closes their guest connections (`Shim.end_sessions`), the
proxy closes their websockets, and the event log records each close with reason `ended by request` and one
`sessions.ended` (kind, session, how many, request and user). It answers `{"ended": n}`, needs no VM and wakes
nothing. A session handed out before it (a token not used yet, valid up to a minute) does not open after it: the
API stamps each token's time, and the owner process refuses one older than the last end of its kind or of all, or
whose id was ended (4409). redu calls it from its `DELETE /v1/sandboxes/:id/terminal`. Programs a user started in the background from
a terminal (`nohup`, `setsid`) go on: they are the sandbox's, as any command's. Unit tests:
`tests/unit/test_end_sessions.py`.

## Not covered

- No recording or replay of sessions (output is never kept).
- No shared sessions (two viewers of one PTY).
- A terminal of a sandbox whose host has no data path (`[api] data_path` not `direct`) is refused: streams have no
  RPC fallback.

## Security review (2026-11-22, of 9c11d51)

An adversarial review found no way into another project's sandbox, a warm VM or another host's sandbox, and no
leak of the token or of a session's bytes to logs. Its findings, each fixed with a regression test in
`tests/unit/test_terminal.py` (`test_f*`), the reviewer's reproductions measured on 9c11d51:

1. Medium: a client that reset the connection before `ready` left the stream running at the agent, the owner process
   and the guest, uncounted by the proxy: the agent's connection is now closed whatever ends a session.
2. Medium: the bytes after the upgrade are not signed: terminals need TLS on the agents' data path unless an operator
   allows plain HTTP (`[wsproxy] allow_plain_agents`).
3. Medium: the proxy's container had every secret of the shared `sandredu.conf`: it now gets a config of its own with
   the token key only, and the API signs the agent's request inside the token.
4. Low: a client that stopped reading was never closed: every write is bounded.
5. Low: a guest could hold the open forever: a total deadline and a size cap on its answer.
6. Low: one project could fill the proxy's nonce table: per-project bound, expiry by heap.
7. Low: rules saw the login shell as an empty command: they see `/bin/bash -l`.
8. Low: per-project limits were per proxy process only: the agent counts per project too.
9. Hardening: the guest's `pid` reaches the client only as an integer; the guest's and agent's error texts reach the
   proxy's log only as codes; a garbled handshake is closed quietly; the log names the client from
   `X-Forwarded-For`.

Left as they are (reported): the proxy's own listener is plain behind HAProxy unless `cert_file` is set (Kolla does
not wire it yet); `ws://` is answered when Kolla's external TLS is off; a session has no maximum length while bytes
flow (it can outlive a revoked role); a destroy's `terminal.close` is not written once the event log is closed.

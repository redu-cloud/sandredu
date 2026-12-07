# Direct pause and resume (design, 4 Dec 2026; revised 5 Dec)

Status: a design for review, the contract two builders implement: this service, and the front service in front of it
(redu; its side is `internal/product/DIRECT_PAUSE_RESUME_REDU_2026-12-04.md` in redu-webservice, branch
`dpr-design-2026-12-04`). This service's side is built on branch `direct-pause-resume-2026-12-05` (from
`speed-engine-2026-12-04` at b261806; local, not released, never pushed; section 21); redu's side is not built. The design was approved on 4 Dec 2026 with one rule,
no security trade-off: every control redu applies to a pause and a resume today stays, enforced where the
work happens or recorded after the answer, and nothing the security review of 2 Dec 2026 closed opens again. Revised on
5 Dec after a read-only security and billing review (against 09d0e08, a0d2cf8 and redu 60bd55f06); its items are tagged
where they land (M1 to M5, S1 to S7).

Labels: CODE = read in the code at the commit named (this service at 09d0e08, release 15; redu at origin/production
60bd55f06; the TypeScript SDK at 124caf4); RUN = measured on production; DATA = configuration, logs or earlier notes;
INFERRED = an estimate. Sentences that say what something "will" do, or that state a rule, are the design. Numbers come
from redu's `internal/product/PLAN_START_RESUME_2026-12-04.md`, section "Resume" (origin/master be38b6a53), and the
local evidence `~/Desktop/redu/overnight-2026-12-04-startup/run26/` (`RUN26_DATA.md`, `analysis-resume.json`, whose
skeptic's corrections are used here).

## 1. In short

A sandbox on a network of its owner's already takes commands at its owner process (docs/direct.md). This design lets
the same endpoint pause and resume it: `POST /pause` and `POST /resume`, with the same token.

- Who: the holder of the sandbox's token, and only for the operations the token carries (`exec`, `pause`, `resume`).
  The front service asks for `pause` and `resume` only for a caller that may pause and resume through its own API
  (redu: an API key with those scopes). This service authorizes each operation at the create, as it does exec today.
- When: only while the owner process holds a valid lease from the front service that says the account's gates pass.
  A lease lives at most 6 s after it was sent (7 s with the largest clock difference allowed), is renewed every 2 s for
  accounts active lately, never rests on gate reads older than 59 s, and is withdrawn the moment anything about the
  account changes. No valid lease: 403 `no_lease`, and the client goes through the API, which runs every gate.
- Wakes: a command through the endpoint wakes an idle-paused sandbox only under such a lease; otherwise 409
  `sandbox_paused` and the client sends that command to the API (M4). Today it wakes without redu's payment-hold,
  deleted-account and preview checks (section 2).
- What: a direct resume undoes only a direct pause. A pause made through the API, by a rule, by the platform or by idle
  pause is never undone here (409 `pause_not_direct`). A pause through the API of a direct pause hardens it (R0,
  extended).
- Records: a call's record is written before the VMM is touched, with a counter that has no gaps (`direct_n`); its
  outcome follows. The front service reconciles them into its audit rows after the answer, with or without a lease.
- Rate: each lease grants a number of calls out of the user's remaining budget; the owner adds its own bucket (5 a
  second, 10 at once).
- Billing: unchanged. The paused seconds billing reads come from the owner's state setter, which a direct pause passes
  through like every other pause.
- Revocation: a route of its own, answered at once, for every operation (exec included), per sandbox and so per key,
  on owner processes from before this release too. This closes finding 4 of the 2 Dec review.
- Residual: section 14 states it plainly (milliseconds normally, up to 7 s when a withdrawal or revoke is lost).
- Expected (INFERRED from RUN parts, section 18): about 1.8 to 2.0 ms for a resume on a kept connection, about 4.5 to
  6 ms on a new one. Today a resume takes 29.7 ms through the API (RUN, 19:36 speed test of 4 Dec, true median).

Limits, by design: callers on the project's own network only; pauses shorter than `[agent] idle_suspend_s` (900 s on
production, DATA: redu ROADMAP.md:32): after it the sandbox is suspended and its resume is the API's booked wake; the
console, sessions and agents outside the network keep the API's path.

## 2. Today

A resume through the API, 19:36 speed test, medians per request (RUN; the skeptic's join in `analysis-resume.json`):
sandbox A to redu 3.2 ms, redu outside its handler 1.5, its handler 0.7, its row read 1.6, redu to this service 4.0,
this service 17.3, of which the host's part (agent and owner process) 2.5. A sees 29.7 to 30.1 ms (medians do not add).
The VM's own resume, its unpause plus the guest clock call: 0.67 to 0.90 ms (DATA: four idle wakes of 22 Nov,
`vm.resumed` took_ms, redu `internal/product/ENGINE_COMMAND_PATH_HANDOFF_2026-12-02.md:33-34`). The path to the owner
process on a kept direct connection: 1.09 ms (RUN: a second direct command, 3.07 ms, minus its own guest round trip,
1.94 ms). A new TCP connection to the endpoint: 2.59 ms p50 (RUN, `connect_ms`).

What redu checks today on `POST /v1/sandboxes/{id}/resume` (CODE, redu at 60bd55f06): the caller (`apiAuth`: the key
row exists and is not expired, apiAuth.ts:156-164); its scope (`enforceScopes`: `sandbox:resume`, an explicit scope,
enforceScopes.ts:95-106, actionCatalog.ts:344); the payment hold and the deleted account (keycloak.protect's
`billingRecoveryGate`, billingRecoveryGate.ts:74-101); the sandboxes preview (sandboxesPreview.ts:36-39); the paid gates
(`keptUsePass(freeSandboxUseOr(requireTrialCapability("Paid sandboxes"), requireActiveSubscription))`,
routes/v1/sandboxes.ts:118); the caller's live row, not being deleted, its end not passed
(sandboxController.ts:2111-2116; store.ts:82-84); one state change at a time (2120); then this service's own policy
(`sandredu:sandbox:action`, api/app.py:2294) and the booked wake of a suspended sandbox (2298-2306). After the answer:
the audit row (sandboxController.ts:2248-2252) and the status row. Rate limits: 2000 a minute per credentialed address
(app.ts:147-155) and 300 a minute per user, exact (app.ts:209-214; userRateLimit.ts:77-84). A pause carries the same
except the paid gates (routes/v1/sandboxes.ts:116, 35-37). Billing reads none of it (section 10).

The owner process today (CODE, 09d0e08): `Shim.pause` refuses any state but running (shim/core.py:2724-2725) and marks
every pause it makes as asked for (2734); `Shim.resume` resumes any paused VM (2753-2758). R0 (redu's plan) is built on
branch `speed-engine-2026-12-04` (a0d2cf8, not released): a pause asked for of a VM that idle pause put to sleep
hardens it and answers `already`; a pause of a VM paused by its owner or a rule is still refused (CODE a0d2cf8,
shim/core.py `pause`).

A gap live since 2 Dec (CODE; effect INFERRED, not reproduced; redu ROADMAP.md:442 at origin/master c0932ea19): a
direct command runs through `Shim.exec` (direct.py:391-394), which first wakes a VM that idle pause put to sleep
(core.py:1405, 2700-2718). redu's own command route checks the payment hold, the deleted account and the preview first
(routes/v1/sandboxes.ts:111; keycloak.ts:26-27; billingRecoveryGate.ts:78-94). So a direct command can wake, and
restart the charge of, a sandbox redu would not wake. Rule I11 closes it (M4).

## 3. The rules

Numbered so that tests and reviews can name them.

- I1. The endpoint pauses or resumes only for a request whose token is the sandbox's current token, not revoked, and
  carries that operation.
- I2. ... and only while a valid lease is held (section 7) with calls left in its grant (section 8), checked under the
  owner's lock immediately before the VMM call, so a withdrawal or a revoke applied before that check always wins.
- I3. A direct resume changes only a direct pause.
- I4. A direct pause never makes a pause softer: a hard pause stays hard; an idle pause becomes a direct pause, which
  only the token holder with a lease, or the API, undoes.
- I5. A pause asked for through the API, by a rule or by the platform, of a sandbox already paused directly or by idle
  pause, makes it hard (R0, extended to direct pauses).
- I6. Write ahead (M2): every call that passes I1, I2 and the bucket first writes its `direct.pause` or `direct.resume`
  record, which takes the next `direct_n`; no record, no `n` and no change (a failed write answers 500). Its outcome is
  in that record, or, when the VMM is called, in the `vm.*` record that follows and names `direct_n`.
- I7. A revoke sets its flag and is answered at once; every request checked after it is refused; the endpoint then
  stops and every connection ends (S1).
- I8. A lease never widens the token: the operations it allows are the intersection of its own and the token's.
- I9. Nothing on this path writes a row of this service's database; billing reads only the owner's counters.
- I10. Any doubt is a refusal: no lease, a message too old or from the future, an unknown field, the lock not taken in
  time. Every refusal sends the client to the API, where every gate runs.
- I11. A call through the endpoint wakes an idle-paused VM only while a valid lease allows `resume`; otherwise it
  answers 409 `sandbox_paused`, nothing runs and nothing wakes (M4). Checked inside `_wake`, under the owner's lock, so
  an idle pause that lands between a command's first look and its run cannot slip past.
- I12. Lock order: `Shim._lock` before `_lease_lock`, never the other way (S1).

## 4. Pause states in the owner process

A paused VM is in one of three kinds, held in the owner process only (never in a database row):

| Kind | Flag | Made by | Undone by |
|---|---|---|---|
| hard | neither | the API (`reason: api`: redu's own pause and its payment suspension), a rule (`rule <id>`), a restore after maintenance (`restored`), a hardening (I5) | the API's resume only (redu's resume route, every gate) |
| idle | `_auto_paused` (exists) | the idle loop (shim/core.py:2679-2690) | the API's resume; the next command or file call through the API, or through the endpoint under a lease (I11); an inbound packet (2700-2718, 1405); a pause asked for hardens it (R0) |
| direct | `_direct_paused` (new) | `POST /pause` on the endpoint | the API's resume; `POST /resume` on the endpoint with a lease |

Transitions (the new ones in bold; the rest is today's code, cited):

| From | Event | To | Records |
|---|---|---|---|
| running | API or platform pause | paused, hard | `vm.paused {reason: api}` (core.py:2731-2735) |
| running | a rule's pause | paused, hard | `vm.paused {reason: rule <id>}` (908-910, 1398-1399, 1448-1449) |
| running | idle loop | paused, idle | `vm.paused {reason: idle, idle_s}` (2683-2690) |
| running | **direct pause** | **paused, direct** | **`direct.pause {n}`, then `vm.paused {reason: direct, direct_n}`** |
| paused, idle | API, platform or rule pause | paused, hard | `vm.paused {reason, was: idle}` (R0, a0d2cf8) |
| paused, direct | **API, platform or rule pause** | **paused, hard** | **`vm.paused {reason, was: direct}`; answer `{state: paused, already: true}`** |
| paused, hard | API pause | unchanged | 409 `invalid_state` as today (a0d2cf8 keeps it) |
| paused, idle | **direct pause** | **paused, direct** | **`direct.pause {n, was: idle}`, then `vm.paused {reason: direct, was: idle, direct_n}`** |
| paused, direct or hard | **direct pause** | **unchanged** | **`direct.pause {n, outcome: already, was}`** |
| paused, direct | **direct resume** | **running** | **`direct.resume {n}`, then `vm.resumed {reason: direct, direct_n, timings}`** |
| paused, idle or hard | **direct resume** | **unchanged** | **`direct.resume {n, outcome: not_direct}`; 409 `pause_not_direct`** |
| running | **direct resume** | **unchanged** | **`direct.resume {n, outcome: already}`** |
| paused, any kind | API resume | running | `vm.resumed {reason: api}` (2753-2758); clears both flags |
| paused, idle | a command through the API, a file call, an inbound packet | running | `vm.resumed {reason: auto: ...}` (2700-2718) |
| paused, idle | **a command through the endpoint** | **running with a lease allowing `resume`; else unchanged** | **as today with the lease; else 409 `sandbox_paused` and `direct.refused` (I11)** |
| paused, direct or hard | command, file call | unchanged | 409 `sandbox_not_running` (1405-1408, direct.py:405-406) |
| paused, any kind | suspend (API, or idle suspend after `idle_suspend_s`) | suspended | as today; clears both flags; only an idle sleep is woken by traffic (2937: `_slept_idle` reads `_auto_paused`) |
| suspended | **direct pause or resume** | **unchanged** | **409 `sandbox_suspended`** (the API books and wakes it) |
| saved or being saved | **direct pause or resume** | **unchanged** | **503 `sandbox_saved`** |
| paused, direct | save, then restore after maintenance | paused, hard (`restored`) | today's restore (3257-3264): `saved.json` keeps `auto_paused` only, and no endpoint is restored (docs/direct.md:86-87) |

The idle loop pauses only a running VM (2668-2690), so it never touches a direct pause. The paused seconds count the
same for every kind (section 10).

## 5. The endpoint: `POST /pause` and `POST /resume`

Same server, same port, same connection rules as `POST /exec` (shim/direct.py). Request: `Authorization: Bearer
<token>`, `Content-Length: 0` (or a body `{}`), nothing else needed. Checks, in this order:

1. The head, as today: size, lines, form, no `Transfer-Encoding` (direct.py:214-235).
2. The path: `/exec`, `/pause` or `/resume`; anything else 404 and close, no body read (today: `/exec` only, 236-237).
3. The method: POST, else 405 and close (238-239).
4. The token, from the head alone, compared in constant time; the endpoint still the sandbox's (`current`); the token
   not revoked. Else 401 and close, no body read (240-243, plus the revoked flag).
5. `Content-Length` as today: 411 without one, 413 above the cap (244-249). Then the body, within the request's 5 s.
   For `/pause` and `/resume` a body other than empty or `{}` is 400 `invalid_request` (kept).
6. Into the owner (`Shim.direct_change(op, client, endpoint)`):
   1. `Shim._lock`, waited for at most 2 s; not taken in time: 409 `sandbox_busy`;
   2. under `_lease_lock` (new, small; I12): the endpoint still current and not revoked (else 401 and close); the
      operation in the token's (else 403 `op_not_allowed`); a valid lease that allows it (section 7; else 403
      `no_lease`, or 429 `rate_limited` with `Retry-After` when the last withdrawal said `reason: rate`); a call left
      in the lease's grant (else 429 `rate_limited`, `Retry-After: 2`); a token in the owner's bucket (else 429
      `rate_limited`, `Retry-After: 1`);
   3. the call's record, `direct.pause` or `direct.resume`, appended with the next `direct_n` (I6); the append raising
      (shim/eventlog.py:476-515 raises on a failed write) answers 500 `internal` with nothing changed and no `n` used;
   4. the state machine (section 4). With no VMM call the outcome is in that record. With one, the VMM call, then
      `vm.paused` or `vm.resumed` with `direct_n` (a resume sets the guest clock after the unpause, as `Shim.resume`
      does: core.py:2760-2767), or on an engine error `vm.pause_failed` or `vm.resume_failed` with `direct_n`, the
      state unchanged, and 500;
   5. the lock let go.
7. The answer.

Pause and resume never take one of the endpoint's 8 command slots (direct.py:38, 263-264): a pause while commands run
is valid, as through the API.

Answers of `/pause` and `/resume` (and the one new answer of `/exec`):

| Answer | When | Connection |
|---|---|---|
| 200 `{"state": "paused" or "running", "already": bool, "direct_n": n, "timings": {...}}` | done, or nothing to do | kept |
| 400 `invalid_request` | a body other than empty or `{}` | kept |
| 401 `unauthorized` | no token, another scheme, a wrong token, a replaced or revoked endpoint | closed, no body read |
| 403 `op_not_allowed` | the token does not carry this operation | kept |
| 403 `no_lease` | no valid lease (none, lapsed, withdrawn, another epoch) | kept |
| 404, 405, 411, 413, 431 | as for `/exec` today | closed |
| 409 `pause_not_direct` | a resume of a pause made by the API, a rule, the platform or idle pause | kept |
| 409 `sandbox_paused` | `/exec` only: the sandbox is idle-paused and no lease allows `resume`; nothing ran (I11) | kept |
| 409 `sandbox_suspended` | suspended, or being suspended: the API wakes it, booked | kept |
| 409 `sandbox_busy` | the owner's lock not taken in 2 s, or a volume change or resize under way (core.py:2726-2730) | kept |
| 409 `sandbox_not_running` | new, warm or destroyed | kept |
| 429 `rate_limited` | the lease's grant used up, the bucket empty, or the front service holds the account for its rate; `Retry-After` in seconds | kept |
| 503 `sandbox_saved` | saved, or being saved, for its host's maintenance | kept |
| 500 `internal` | the record could not be written (nothing changed), or a VMM error (the state unchanged); no detail | kept |

`timings`: `direct_total_ms`, and the owner's parts `lock_ms`, `vmm_ms`, `clock_ms`, `log_ms` (the timer the plan
asks for in the owner's resume, item C1; `Shim.resume` and `Shim.pause` get the same parts for the API's path, so the
host's 2.5 ms splits on both paths). Messages name no internal service.

A client (section 13 has the SDK's rules): it sends pause or resume to the endpoint first when the token carries the
operation; it goes to the API when it could not connect, on every answer but 200, and when the connection broke after
the request was sent (pause and resume are safe to repeat: a change that landed reads as `already` through the API,
and a pause through the API of a direct pause hardens it, which is safe). A command answered 409 `sandbox_paused` goes
to the API. It stops using the endpoint for every operation only on 401. On 404 from `/pause` or `/resume` (an owner
process from before this release) it stops using it for pause and resume only. Every other refusal sends that one call
to the API and keeps the endpoint.

## 6. The token and its operations

Issued as today (docs/direct.md "When a sandbox gets one"), with operations:

1. The front service's create asks `"direct": true` (as today) and, new, `"direct_ops": ["pause", "resume"]` (either or
   both; exec is always implied by `direct`). A service from before this release ignores the new field and makes an
   exec-only token.
2. The API (`_direct_wanted`, api/app.py:183-200) keeps today's checks and adds: `pause` and `resume` only when
   `[api] direct_state_ops` is on (new, default off), the host's agent reports them (`capacity.direct_ops`, new, beside
   `direct_port`: agent/manager.py:2388-2390), and the caller passes `sandredu:sandbox:action` on the project (the rule
   the API's pause and resume use: app.py:2294; common/policies.py:66). Exec stays `sandredu:sandbox:exec` (194).
3. The agent (`_direct_for`, agent/manager.py:1022-1038) copies `ops` (known names only) with the new token, and gives
   the owner process the list.
4. The owner process keeps the list on its `DirectEndpoint` and answers `{"port", "ops"}` (core.py:1142-1165); the agent
   (`_direct_answer`, manager.py:1063-1074) passes on only the operations the owner process confirmed; the API
   (`_direct_view`, app.py:173-180) answers `direct: {"address", "token", "ops"}`, with `ops` a subset of `exec`,
   `pause`, `resume` that always holds `exec`. An owner process from before this release confirms none: exec only.
5. As today: the token in the create's answer only (app.py:1702-1705), never stored, never logged, never in a later read.
   The operations are not secret: the front service records them (redu: `sandboxes.direct_ops`), never the token.

The token's operations never change after the claim, except to none (a revoke). A lease cannot add one (I8). An
exec-only token never gets a lease, so its commands never wake an idle-paused sandbox directly (I11): they go to the
API.

## 7. The lease channel

### 7.1 Who sends, by which path

The sender is the front service's one lease leader (redu: one API process at a time, holding a database lock; its
note, section 4). Path:

1. front service to `POST /v1/direct/leases` on this service's API: policy `sandredu:direct:lease` (new), default
   `role:sandredu_direct`, a role held only by the front service's service user (S5; never `role:admin`, which on redu's
   cloud has been cloud-wide: redu workers/migrate-customer-roles.ts:1-8). With `[api] direct_state_ops` off the API
   refuses the route (403 `direct_state_off`), so every lease lapses within 7 s (S7). The API keeps nothing: it checks
   the message, finds each sandbox's host (its `_where` cache, else the row: app.py:1090-1104), and makes one call per
   host;
2. the API to the host's agent: `direct_leases` (new; added to the data path's `METHODS`, agent/datapath.py:52-53, and to
   RPC), signed with that host's own key, with a nonce and the clock check (common/datapath.py:9-13, 32-38, 73-107);
   RPC when the data path cannot be reached (agent/rpcapi.py:49-77);
3. the agent to each owner process: one `direct_lease` call per owner per message, carrying all of that owner's items,
   over the agent's kept connections (shim/client.py:46-104; the owner's server runs a thread per connection, not per
   call: shim/server.py:193), at most 8 owners at once, one call bounded at 1 s (S3);
4. the owner process applies the items in order under `_lease_lock` and answers.

### 7.2 The message

`POST /v1/direct/leases` body (unknown fields at any level make that item, or the whole message, `invalid`):

```json
{"epoch": 1764900000123, "sent_at_ms": 1764900000123, "items": [
  {"sandbox_id": "...", "seq": 1093, "kind": "lease", "ops": ["pause", "resume"], "valid_ms": 6000,
   "calls_from_n": 41, "calls": 10},
  {"sandbox_id": "...", "seq": 1094, "kind": "withdraw", "reason": "account"},
  {"sandbox_id": "...", "seq": 1095, "kind": "withdraw", "reason": "rate", "retry_after_ms": 41000}]}
```

- `epoch`: the leader's term, an integer that only grows (redu takes the larger of a database sequence and the wall
  clock in ms, and moves past any larger epoch an owner reports: S4). A larger epoch replaces every lease of a smaller
  one.
- `sent_at_ms`: the front service's wall clock when it sent the message (Unix ms).
- `seq`: per (epoch, sandbox), strictly increasing, assigned when the item is built (redu's note 4.4).
- `kind`:
  - `lease`: the account's gates pass for these operations; `valid_ms` at most 6000; `calls_from_n` and `calls`: the
    grant (section 8), `calls` at most 10.
  - `withdraw`: no lease from now on; `reason` (`account`, `feed`, `key`, `deleting`, `ended`, `rate`, `inactive`,
    `leader`) and, for `rate`, `retry_after_ms`.
- Revocation is not on this channel: it has its own route (7.6), which the switch above does not close.
- At most 2000 items, at most 1 MiB.

### 7.3 Checks at each hop

- The API: the policy; the switch; the shape; `sent_at_ms` no more than 1000 ms ahead of its clock and no more than
  3000 ms behind it, else the whole message is answered `stale` and nothing is sent on; each sandbox one it knows, live,
  with a host (else `gone`); a host whose agent does not report `direct_ops` gets nothing (`unsupported`).
- The agent: the same clock window by its own clock; each sandbox one of its live owner processes (else `gone`).
- The owner process: the same clock window by its own clock; then the order rule: it keeps `(epoch, seq)` of the last
  item it applied; an item with a smaller epoch, or the same epoch and a `seq` not larger, is `stale` and changes
  nothing; an item with a larger epoch first drops any lease held.

The hosts' clocks are already kept close for the data path's signatures (`[data_path] max_skew_s`, 60 s by default:
sandredu/conf/__init__.py:568). This design needs them within 1 s; a host further off refuses every lease (I10), so a
clock problem shows as direct calls going to the API, never as a lease living longer.

### 7.4 Validity

At its receipt the owner process sets `until = now_monotonic + min(valid_ms, 6000) - age`, with `age = max(0,
now_wall - sent_at_ms)`. A lease is valid while: it is the newest item applied for this sandbox and of kind `lease`;
its epoch is the newest seen; `now_monotonic < until`; the token is not revoked; the operation is in the lease's `ops`
and in the token's (I8).

### 7.5 Lifetimes, cadence and what follows

The front service sets (redu's numbers, its note section 4):

- `valid_ms = min(6000, 59000 - decision age, key expiry - now - 1000, sandbox end - now - 1000)` (M5: the 1000 is the
  clock difference allowed, so no lease outlives the key or the sandbox's end, which redu checks on every request:
  apiAuth.ts:162-164, store.ts:82-84), the decision age counted from just before the gate reads began; an item with
  `valid_ms` under 500 is not sent (the lease lapses; a new decision is due);
- a renewal (a new `lease` item, next `seq`) every 2000 ms while the decision holds; a new decision, from fresh gate
  reads, at least every 30 000 ms; only for accounts active lately (redu's note 4.2);
- a `withdraw` at once on any change (7.7), and no renewal for that sandbox until a newer decision says the gates pass.

Bounds that follow from these rules (INFERRED, to be held by tests in section 17):

- A change the front service learns of reaches the owner process in the time the push takes (milliseconds while the
  path works).
- When items stop arriving (a crash, a cut path, a feed the front service no longer trusts, a leader that stepped down,
  the switch turned off) the owner refuses at most 6 s after the last item it applied, plus at most 1 s of clock
  difference: 7 s. That is the bound redu's kept passes have when notices stop arriving (CODE redu
  accountGateEvents.ts:23-24 and 123-124: `PING_EVERY_MS` 5000 + `PING_TIMEOUT_MS` 2000).
- The gate reads a valid lease rests on are at most 59 s old, plus at most 1 s of clock difference: 60 s, today's
  kept-pass window (CODE redu keptGatePass.ts:59, `SANDBOX_GATE_CACHE_MS` 60 000 by default).

### 7.6 Revocation (its own route; S1, S7)

`POST /v1/sandboxes/{id}/action` with `{"action": "direct_revoke", "reason": "..."}`: policy
`sandredu:sandbox:direct_revoke` (new, default `role:sandredu_direct`), served whatever `[api] direct_state_ops` says.
The API calls the host's agent (`action`, whose allowed list, agent/manager.py:1352-1353, gains `direct_revoke`):

- An owner process of this release sets its revoked flag under `_lease_lock` and answers at once (`{"revoked": true}`),
  never waiting for `Shim._lock`; from then on every request checked is refused (401 and close, exec included); it
  drops the lease, writes `direct.revoked {reason}`, and a thread then stops the endpoint as `direct_stop` does
  (`reason: revoked`; every connection ends: core.py:1181-1189, direct.py:375-389) once `Shim._lock` is free. The flag
  never clears: only a new claim makes a new token, and a claimed sandbox is never claimed again.
- An owner process from before this release (a sandbox with no end keeps its owner across releases) does not know the
  flag: the agent calls its `direct_stop` (core.py:1181-1189; shim/server.py:44-45), which stops the endpoint after
  waiting for that owner's lock.
- Idempotent; answered for a sandbox with no endpoint too (`stopped: false`).
- Per key: the front service revokes every live sandbox the key created, whatever operations it recorded (redu:
  `sandboxes.api_key_id`; rows from before this release have no recorded operations but may hold an exec token).
- The whole host: `[agent] direct_port = 0` and the agent's sweep at its start, as today (agent/manager.py:1046-1061).
- A request checked before a revoke applied completes and is recorded (it is linearized at its check, I2); one checked
  after is refused.

### 7.7 Withdrawal triggers (the front service's)

Any notice of the account in its change feed; its feed not live (every lease withdrawn); the sandbox's delete begun (redu
stops renewing and revokes before it marks the sandbox deleting: its note 5, M5); its end reached; its key deleted or
expired (then also a revoke); the account over its rate budget (`reason: rate`); the account inactive for N minutes
(`reason: inactive`); the leader stepping down (it stops sending; the next leader's larger epoch replaces). Listed with
redu's code in its note, section 4.

### 7.8 The answer

Per item, in the order sent:

```json
{"sandbox_id": "...", "seq": 1093, "result": "applied", "epoch": 1764900000123, "state": "paused",
 "paused_via": "direct", "direct_n_taken": 12, "direct_n_written": 12, "direct_in_flight": false,
 "direct_seq": 4411, "endpoint": true, "revoked": false}
```

`result`: `applied`, `stale`, `gone`, `unreachable` (the owner process did not answer in 1 s), `unsupported` (an
owner process or agent from before this release), `invalid`. `epoch`: the owner's current one (S4). `paused_via`:
`direct`, `idle`, `hard` or null. The counters are section 9's. `endpoint: false` with `revoked: false` says the sandbox
has no endpoint (one that could not start, or a sandbox restored after maintenance): the front service stops leasing
it. The owner's `status` op (core.py:3498-3530) reports the same facts, never the token.

## 8. Rate limit (M3)

- The grant: a `lease` item lets the owner accept a pause or resume only while its `direct_n_taken` is below
  `calls_from_n + calls`; with none left it answers 429 `rate_limited`. The front service gives grants only out of the
  user's remaining budget and charges a grant to that budget when it sends it (redu's note 7), so the user's API calls
  and direct calls together never pass the user's limit, as today's 300 a minute per user is exact
  (userRateLimit.ts:77-84; app.ts:209-214). A newer item's grant replaces the older one.
- The bucket, the owner's own and always on: 5 calls a second, at most 10 at once, whatever a lease says (an engine
  constant); empty: 429 `rate_limited`, `Retry-After: 1`. It also bounds the log: at most 2 records a call, so at most
  10 records a second per sandbox.
- Kept as they are: 16 connections, 4 from one address, 8 commands at once (direct.py:38-40).

## 9. Records (M1, M2)

In the event log (hash chained, one writer: shim/eventlog.py:1-10, 476-515), source `api` or `engine`, trust `host`:

- `direct.pause` and `direct.resume`: `{"n", "client", "request_id", "was", "outcome"}`, written ahead (I6). `n` is the
  next `direct_n`, taken inside the append and kept only when the append succeeds, so `n` never has a gap of its own
  making. `outcome` is in it when no VMM call follows (`already`, `not_direct`, `suspended`, `busy`, `saved`,
  `not_running`); otherwise the outcome is the next record naming `direct_n`: `vm.paused` or `vm.resumed` (done) or
  `vm.pause_failed` or `vm.resume_failed` (an engine error, nothing changed). The request id is the owner's own
  (`direct-<16 hex>`, as exec's: direct.py:393), never the client's.
- The counters: `direct_n_taken` (the last `n` written), `direct_n_written` (the last `n` whose outcome is written) and
  `direct_in_flight` (a call between its two records). They come with every lease answer (7.8), with the owner's
  `status`, and with every events read (the owner's `events` op adds them, and the API's `GET
  /v1/sandboxes/{id}/events` passes them on: app.py:3199-3204, with a new optional `kinds` filter), so the front
  service can reconcile without any lease and after the switch is off (M1). `vm.destroyed` carries the final ones;
  `saved.json` keeps them across a save (core.py:3151-3178, read back by `restore_saved`, 3180-3278).
- A failed append of an outcome answers 500; the counters then show `direct_n_taken` above `direct_n_written` with
  nothing in flight, which the front service records as an unknown outcome, with an alert. A gap that a read cannot
  fill (a damaged log) is closed only by an operator: an admin action, policy `sandredu:sandbox:direct_gap_close`
  (default `role:sandredu_direct`), appends `direct.gap_closed {"from_n", "to_n", "reason", "by"}`, and the front
  service's reader moves past it. The front service records the close in its own audit too.
- `direct.refused`: refusals of a request with a good token (`op_not_allowed`, `no_lease`, `rate_limited`,
  `sandbox_paused`), at most one record per code a minute, with the count (as `events.guest_dropped` is noted:
  core.py:875-884). 401s are never written, as today (nothing a client without the token sends reaches the log).
- `direct.lease_on` and `direct.lease_off`: when a lease starts to hold after none, and when it ends (a withdrawal with
  its reason, or a lapse found at a check), never per renewal. `direct.revoked {reason}`, then today's `direct.stopped`.
- A hardening: `vm.paused {reason, was: direct}`.

The front service reads these records after the answer, whatever happens to leases (redu's note 6). They must be read
in time: a sandbox with no end has its log's parts summarised, content dropped, after `[agent] no_end_log_full_days`
(30 by default: conf/__init__.py:268-274). After a delete the log stays in the host's archive for `[agent]
events_retention_hours` (168 h by default: conf/__init__.py:246; eventlog.py:886-910), which the same read reaches
(agent/manager.py:1428-1449).

## 10. Billing: unchanged

The chain, each link read in the code (CODE):

1. Every change of state passes the owner's state setter, which opens and closes the paused and suspended intervals on
   the monotonic clock (shim/core.py:2477-2495); `usage()` reports `paused_seconds`, `suspended_seconds`,
   `wall_seconds` and `cpu_seconds` (2512-2539). A direct pause sets `self.state = "paused"` through the same setter.
2. The agent reads every owner's `usage` (agent/manager.py:1834-1859) and casts the totals, signed, to the conductor
   (1871-1883); totals are cumulative, so a lost cast is made good by the next.
3. The conductor records them (conductor/manager.py:803-825); `GET /v1/usage` answers them (api/app.py:3223-3243).
4. redu's spend sweep reads only that (`listUsage`: redu spend.ts:4, 312) and prices it from the four totals
   (price.ts:115-130: running time at the memory rate, stopped time at the storage rate, CPU seconds at the CPU rate).
   redu's recorder files `billing.ts` and `usageRecorder.ts` hold no `status` at all (RUN: grep at 60bd55f06; the same
   pattern finds `status` in spend.ts:316, so it works).

No row's status, no event record and no lease enters billing. A direct pause bills exactly as an API pause.

## 11. Reachability

Unchanged, the endpoint being the same: only a network that is the project's own, neither shared nor external, never a
port the caller brought (api/app.py:190-198; agent/manager.py:1029-1033); bound to the sandbox's own address inside its
namespace (shim/direct.py:59-88, 309-321); reached only through a security group rule that lets in that one port from
the project's own group (redu closedGroup.ts:25-37, `isDirectPortRule` 120-125); the guest refused its own endpoint
(core.py:982-986, 1158-1159).

## 12. Every control, where it is enforced

| Control today (redu's API, then this service) | In the direct path | Today's code | The change |
|---|---|---|---|
| Who the caller is: a key that exists and has not expired | The token, handed only to that key's create; revoked when the key goes or expires (7.6); a lease ends 1 s before the key's expiry (7.5) | redu apiAuth.ts:156-164; directCommands.ts:43-55 | revoke route and flag; redu's revocation |
| Its scope: `sandbox:pause`, `sandbox:resume` | The token's operations, decided at the create by redu's own scope check of those routes, and by this service's policy | enforceScopes.ts:95-106; app.py:194, 2294 | ops in the create, the claim and the endpoint (section 6) |
| This service's policy on every call, with the user's token (`sandredu:sandbox:action`: a member of the project) | At the create, per operation; after it, the lease: redu's decision reads the user's role assignments on the project | app.py:2294; common/policies.py:8-12, 66 | redu's note 4.3 |
| The account's gates: payment hold, deleted account, preview, trial, subscription, budget, abuse hold, plan | The lease, decided by the resume route's own gates with fresh reads, checked at the owner under its lock | billingRecoveryGate.ts:74-101; sandboxesPreview.ts:36-39; routes/v1/sandboxes.ts:118; keptGatePass.ts:24-105 | section 7; redu's note 4 |
| A command's gates before it wakes an idle-paused sandbox: payment hold, deleted account, preview | No wake through the endpoint without a lease (I11) | routes/v1/sandboxes.ts:111; keycloak.ts:26-27; billingRecoveryGate.ts:78-94 | `_wake` checks the lease (M4) |
| The sandbox's live row: not being deleted, its end not passed | A revoke before the delete marks it; a lease ends 1 s before the end | sandboxController.ts:2115-2116; store.ts:82-84, 195-200 | redu's note 4 and 5 (M5) |
| One state change at a time | The owner's lock serializes every change (API and direct alike); a direct call never starts a workflow | sandboxController.ts:2120; core.py:2721, 2745 | lock wait bounded at 2 s (409 `sandbox_busy`) |
| A pause by redu, a rule or the platform stays until the API resumes it | I3 to I5 in the owner | core.py:2724-2735; a0d2cf8 | `_direct_paused`; R0 extended |
| Rate limits: 300 a minute per user, exact | Grants out of the user's remaining budget, charged when given; the owner's bucket | app.ts:147-155, 209-214; userRateLimit.ts:77-166 | section 8; redu's note 7 (M3) |
| The audit row, after the answer | Written ahead at the owner; reconciled by redu after the answer, with or without a lease; a gap or an unknown outcome alerts | sandboxController.ts:2248-2252; audit.ts:26-46 | section 9; redu's note 6 (M1, M2) |
| Billing | Unchanged: the owner's counters only | section 10 | none |
| Reachability: the project's own network | Unchanged | section 11 | none |
| A suspended sandbox wakes only booked | The endpoint refuses (409 `sandbox_suspended`); only the API wakes it | app.py:2298-2306; core.py:2748-2752 | none |

## 13. The client (SDK) contract

Direct first, the API on any refusal. The rules of section 5, and for the TypeScript SDK (the only one with direct
commands: redu-sandbox-sdk-ts 124caf4 `src/direct.ts`; RUN: a grep finds no direct endpoint in the other SDKs' checked
out heads, and finds it there):

- `pause(id)` and `resume(id)` go to the endpoint when the client holds it with that operation, in Node, with direct
  on; a connection not made in 300 ms goes to the API (direct.ts:42); an answer not back in 2 s goes to the API.
- 200: the API's result shape (`id`, `action`, `status`, `already`), plus `via: "direct"`, and `expires_at` as the
  client last saw it (its create's or extend's answer).
- Any other answer, or a connection that broke: the same call to the API. Only 401 retires the endpoint; 404 on pause
  or resume turns those off for that sandbox. For exec, a 409 (`sandbox_paused` included), 429, 503 or 5xx sends that
  command to the API and keeps the endpoint (today any answer but 200, 400 and 403 retires it: direct.ts:198-201; a
  direct pause, or I11, would otherwise end direct commands for that sandbox).
- Kept connections: closed after 25 s idle, under the endpoint's 30 s (direct.py:41); the SDK's 60 s and its comment
  "the endpoint closes one after 120 s" are wrong today (direct.ts:49-50).
- Before any publish: `pause()`'s text says a paused sandbox is billed for its memory as while it runs
  (sandboxes.ts:980-984); production bills paused time at the storage rate (redu price.ts:27-29).

## 14. Fail closed: every failure, and what is left

| Failure | What happens |
|---|---|
| No lease ever arrived | 403 `no_lease`; the client goes to the API |
| Renewals stop (the leader crashed or stepped down, the front service's feed went down, a path is cut, the switch is off) | the owner refuses at most 7 s after the last item it applied (7.5) |
| A withdrawal lost in transit | the leader sends no renewal for that sandbox after deciding to withdraw, so the held lease lapses within 7 s; the withdrawal is sent again until applied |
| A redu deploy | its API is down for about 10 s (DATA: redu ROADMAP.md:454-460 at c0932ea19); every lease lapses within 7 s; direct pause, resume and wakes go to the API until the new process leads; commands on running sandboxes go on |
| The agent restarts | items stop meanwhile; owner processes keep their state and lapse within 7 s; at its start the agent's sweep runs as today (manager.py:2509); renewals resume after |
| An owner process restarts | the sandbox is cleaned up (owner gone: manager.py:2328-2332), or, after a host's maintenance, restored with no endpoint and its direct pause made hard (`restored`) |
| This service's API is down or restarting | items stop; lapse within 7 s; the client's API path fails as it fails today |
| The front service restarts, or its leader changes | the old leader stops sending; the new one's larger epoch replaces; refusals until its first items |
| A key revoked during a call | a call checked before the revoke applied completes and is recorded and audited; one checked after is refused; the flag is set under `_lease_lock`, which every check takes, and answered at once (7.6) |
| A revoke while a long call holds the owner's lock | the flag holds at once; the endpoint stops when the lock is free. An owner from before this release waits for its lock (its `direct_stop`) |
| A cut between the client and the sandbox | no connection within 300 ms: the client goes to the API |
| A host clock more than 1 s behind or 3 s ahead | its items are dropped as stale: every lease lapses; direct calls go to the API until it is fixed |
| The owner's lock held for long (a suspend, a snapshot, a save) | 409 `sandbox_busy` after 2 s; the client goes to the API |
| The call's record cannot be written | 500; nothing changed; no `n` used |
| A VMM error, or the outcome's record cannot be written | 500; the state unchanged (VMM error) or unknown to the client (record); the counters show it and redu alerts |
| The answer to the client is lost | the client sends the same call to the API: safe to repeat (section 5) |
| An item the owner does not understand | `invalid`; nothing changes |

What is left, plainly: the account's gates and a key's deletion reach the sandbox after the push time (milliseconds),
and after up to 7 s when a withdrawal or a revoke is lost; that is the worst case accepted on 3 Dec for kept passes
and key rows (redu accountGateEvents.ts:23-29, apiAuth.ts:67-70), now reachable a second way. It holds for pause,
resume and wakes. A command on a running sandbox stops when the revoke arrives, and while the path to its host is cut
it does not arrive (open question 2).

## 15. docs/direct.md and the 2 Dec review, checked

Properties of docs/direct.md at 09d0e08:

| Property (docs/direct.md lines) | Verdict |
|---|---|
| When a sandbox gets one: the create asks, the host reports a port, the caller may exec, the project's own network, the namespace rule, warm claims only (11-29) | Holds. Narrower for pause and resume: each needs `sandredu:sandbox:action` and the front service's scope |
| A new token per claim, made by the agent; the endpoint bound to the sandbox's own address; the token in the create's answer only, never stored or logged (31-35) | Holds. The answer adds `ops` (not secret); redu stores the operations and the key, never the token |
| `POST /exec` with a bearer token and a length; the API's body and answer (37-42) | Holds. `POST /pause` and `POST /resume` are added, with no body |
| The answers: 401 closes with no body read, and so on (44-54) | Holds for every path. New answers for pause and resume, all on a connection that passed the token; `/exec` gains 409 `sandbox_paused` |
| Limits: 5 s per request, 256 KiB/s, 30 s idle, 16 connections, 4 per address, 8 commands (56-59) | Holds. Pause and resume take no command slot and are bounded by the grant, the bucket and the owner's lock |
| Nothing written to stderr (59) | Holds |
| A client goes back to the API when it could not connect, and on every answer but 200, 400 and 403; a command is never run again after it was sent (61-63) | Holds for exec. For pause and resume: the API on every answer but 200, and also after a broken connection, since they are safe to repeat |
| Every command runs through `Shim.exec`: an idle-paused VM is woken, the rules apply, `exec.request` logged with the client (67-68) | Changes, stricter: a command that would wake an idle-paused VM needs a lease (I11). Before, it woke without the checks redu's command route makes (section 2) |
| Not on this path: per-project slots, keystone, the front service's audit rows, rate limits and scopes; the token stands for all of it (69-71) | Improves for pause, resume and wakes: the front service's audit rows, rate budget, scopes and account gates apply (sections 7 to 9, 12). Unchanged for exec on a running sandbox, except revocation |
| A credential limited by path still gets a token through the create; a front service hands it on only to callers it lets run commands (72-74) | Holds, and per operation: pause and resume only to callers it lets pause and resume |
| The guest refused its own endpoint; holding the token gives the guest nothing it cannot already do (75-78) | Holds. A guest that reached its own endpoint could pause itself, which it cannot undo while paused, and could resume nothing it had not paused |
| Reaching the port needs the security group's rule (79-80) | Holds |
| Connections between sandboxes are not through the egress proxy; the endpoint logs every command with the client's address (81-84) | Holds; every pause and resume is logged with the client's address too |
| The token in plain HTTP on the owner's own network (85) | Holds. The token can now also pause and resume, both bounded by the lease and the rate; it already ran any command |
| A sandbox restored after maintenance has no endpoint (86-87) | Holds; a direct pause becomes hard at the restore |
| Switching off with `direct_port = 0`; no per-sandbox revoke yet (89-94) | Holds, and improves: revocation per sandbox and per key, and a switch for pause, resume and wakes alone (16) |
| The port is taken from guests on owners' networks (102-105) | Holds |

The 2 Dec 2026 review (f388f72) and its re-review (a9115e0):

| Finding | Verdict |
|---|---|
| 1 (high): an unauthenticated client could hold memory and every connection | Holds: the same server; the new paths are checked from the head before any body, and their bodies are empty |
| 2 (medium): nothing reaches stderr | Holds |
| 3 (medium): only on the project's own network | Holds (section 11) |
| 4 (medium): no per-sandbox revoke | Improves: closed for every operation, per sandbox and per key, on old owners too (7.6) |
| 5 (low): a front service hands direct on only to callers it lets run commands | Holds, extended per operation |
| 6 (low): every claim stops a previous endpoint; stop ends every connection; a replaced endpoint refuses | Holds; the revoke uses the same stop, after a flag every check reads |
| 7 (low): the port is taken from guests; never the egress proxy's | Holds |
| 8 (low): env limits, the API's exec limits, the client's address on `exec.request` | Holds; the client's address on every `direct.*` record |
| 9 (low): bound to the sandbox's own address, never outside a namespace; the guest refused its own endpoint | Holds |
| Re-review: an endpoint only when the create asks | Holds |
| Re-review item 2: a new egress proxy refuses the guest its own endpoint | Holds |
| Re-review item 3: answers read at 256 KiB/s or more | Holds (pause and resume answers are under 300 bytes) |
| Re-review item 6: `direct_stop` under the claim's lock | Holds; a revoke first sets its flag under `_lease_lock` and answers, so it takes effect while a long call holds the claim's lock |
| Re-review item 7: a connection whose thread cannot start is closed and its counts undone | Holds |

One property was weaker than redu's API before this design and is closed by it: a direct command woke an idle-paused
sandbox, restarting its charge, without the payment-hold, deleted-account and preview checks redu's command route
makes (section 2; redu ROADMAP.md:442 at c0932ea19). With I11 the direct path is weaker than redu's API nowhere, within
the residual bounds of section 14. The token's power grows by pause and resume, both narrower than the command
execution it already carries.

## 16. Settings, rollout and rollback

| Setting | Where | Default |
|---|---|---|
| `[api] direct_state_ops` | the API: new tokens get `pause` and `resume`, and `POST /v1/direct/leases` is served. Off refuses that route, so within 7 s every issued token loses pause, resume and wakes, while exec on running sandboxes goes on (S7) | false |
| `sandredu:direct:lease`, `sandredu:sandbox:direct_revoke`, `sandredu:sandbox:direct_gap_close` | policies | `role:sandredu_direct`, a role held only by the front service's service user (S5) |
| `capacity.direct_ops` | the agent's report: the operations its owner processes serve | set by the release |

No owner setting: an owner process answers pause and resume, and lets a command wake, only while it holds a lease.

Rollout (each step on the operator's go): engine release with `[api] direct_state_ops` off; redu deploy with its switch off; the
option on; redu's switch on. Rollback: redu's switch off, or the option off: every lease lapses within 7 s; tokens keep
exec; revocation and redu's audit reconcile keep working (their own route and read).

## 17. Tests

Unit tests in this repository, one per rule and failure (new files `tests/unit/test_direct_state.py` and
`tests/unit/test_direct_leases.py`; `tests/unit/test_direct_endpoint.py` extended):

- The endpoint: the routes; the token checked from the head with no body read (401 and close), for `/pause` and
  `/resume` as for `/exec`; 403 `op_not_allowed` for an exec-only token; 403 `no_lease` with no lease, a lapsed one, a
  withdrawn one, one of an older epoch, one whose `sent_at_ms` was 3.5 s old or 1.5 s ahead; 429 when the grant is used
  up, when the bucket is empty (an 11th call at once), and on a `rate` withdrawal; 400 for a body; no command slot
  taken; each answer of section 5.
- I2: a withdrawal, and a revoke, applied while a call waits for `Shim._lock`: the call is refused (a barrier holds the
  lock).
- I6: an append made to raise: 500, the state unchanged, `direct_n_taken` unchanged; an outcome append made to raise:
  500, the counters show taken above written with nothing in flight.
- I11: an idle-paused sandbox, `/exec` with no lease: 409 `sandbox_paused`, nothing ran, the VM still paused; with a
  lease allowing `resume`: it wakes and runs; an idle pause landing between the command's first look and `_wake`: still
  refused (a barrier in the idle loop).
- I12: a lock wrapper that records the order fails the test on `_lease_lock` taken before `Shim._lock`; the revoke
  answered while `Shim._lock` is held.
- The state machine: every row of section 4's transitions, through the owner process (a fake engine); the API's pause
  of a direct pause answers `already` and makes it hard, after which `/resume` answers 409 `pause_not_direct`; exec on
  a direct pause answers 409 `sandbox_not_running`; the idle loop never resumes a direct pause; a suspend clears the
  flag and arms no traffic wake; save and restore make it hard and keep the counters.
- Records and counters: one request record per checked call with `n` without a gap, across outcomes and a save and
  restore; the counters in lease answers, `status`, events reads and `vm.destroyed`; `direct.gap_closed`;
  `direct.refused` at most once a minute per code; 401s never logged.
- Billing: `usage()` counts a direct pause's seconds exactly as an API pause's (same clock, same totals).
- The lease channel: the API's policy (a member and an admin without `sandredu_direct` get 403); the switch refuses it;
  the clock window at each hop; the order rule; a larger epoch drops the older lease; the owner reports its epoch;
  unknown fields `invalid`; old agents and owners answer `unsupported`; one call per owner per message; a 1 s owner
  timeout answers `unreachable`.
- Revocation: the route works with the switch off; an old owner (no `direct_lease` op) is revoked through
  `direct_stop`; a sandbox with no endpoint answers `stopped: false`.
- Issuance: ops only as asked, as the policy allows, as the agent reports, as the owner process confirms; an old owner
  process gives exec only; the answer's `ops` always holds `exec`.

Mutation checks, each guard removed or inverted once, each must fail at least one test: the lease check; the re-check
under the lock; the epoch rule; the `seq` rule; the clock window (each of the three hops); `valid_ms` capped at 6000;
the intersection of ops (I8); the grant; the bucket; the revoke flag in the check; the flag answered before the lock;
the endpoint stopped by a revoke; the old owners' `direct_stop`; `_direct_paused` set only by a direct pause; a direct
resume refused for a hard and for an idle pause; the hardening of a direct pause (I5); the lease check in `_wake`
(I11); the write-ahead order (I6); `n` kept only on a successful append; the counters saved at a save; the policies; the
switch on the lease route; `ops` from the owner's confirmation only.

Integration on the test VM (the nested three-node test stack, never production), with
a small test sender standing in for redu's leader:

1. Two sandboxes A and B on one project network; B created with `direct_ops` `pause` and `resume`.
2. From A: `/pause` then `/resume` of B with a lease: 200; `usage()` paused seconds grow by the pause's length.
3. Stop the sender: `/resume` refused within 7 s (403 `no_lease`).
4. A withdrawal: refused at once.
5. An API pause of B while paused directly: `already`; then `/resume` answers 409 `pause_not_direct`; the API's resume
   works.
6. B idle-paused and no lease: a direct command answers 409 `sandbox_paused` and B stays paused; through the API it
   wakes.
7. A revoke: the open connection ends, a new one is refused (connection refused), the API's exec still works.
8. B paused directly for longer than `idle_suspend_s` (set to 60 s on the test stack): `/resume` answers 409
   `sandbox_suspended`; the API's resume wakes it booked.
9. The event log's chain verifies (`eventlog.verify`) and holds every `direct.*` record and its outcome.

## 18. Measurement

The plan's figures are estimates until measured (INFERRED): about 1.8 to 2.0 ms for a resume within 30 s of the last
request on a kept connection (1.09 ms path, RUN, plus 0.67 to 0.90 ms VM resume, DATA), about 4.5 to 6 ms on a new
connection (plus connect 2.59 ms and a first request's 1.1 ms, RUN). Pause the same way. The write-ahead record adds one
append before the VMM call (INFERRED: tens of microseconds, a buffered local write); the timings split it out
(`log_ms`).

1. On the test VM, during the integration test: the owner's timings (`lock_ms`, `vmm_ms`, `clock_ms`, `log_ms`) for
   both paths, to split the host's 2.5 ms before any figure is relied on.
2. On production, after the engine release and redu's deploy (each on the operator's go), with a test API key:
   the speed harness of run 26 (`inner.mjs`, `outer.mjs`) extended to pause B directly, wait, resume it directly, then
   run one command. Waits of 5 s and 20 s (the kept connection) and 60 s, 300 s and 840 s (a new connection: the
   endpoint closes an idle one at 30 s; 840 s stays under `idle_suspend_s` 900 and under the 15 minutes of activity
   the leases need). 40 resumes per wait, run as 10 sandboxes at a time in 4 waves. The same waits through the API path
   (direct off) as the baseline: no cold resume has been measured yet (RUN gap named in the plan).
3. Per round: the client's time, the raw socket's connect, first byte and total (as `inner.mjs` times exec), the owner's
   timings from the answer, and whether the call went direct or to the API and why (the answer's code). A pause sent in
   the first moments after the create can find no lease yet (redu records the sandbox after the create's answer, and
   its first lease follows the record: INFERRED tens of ms); such rounds are counted apart, never mixed into the direct
   figures.
4. The channel's cost: items a second, the API's time for `POST /v1/direct/leases`, the agent's and the owner
   processes' CPU; refusals by code (`no_lease` should be near 0 for active accounts).
5. Medians, p90 and the slowest; certified with three independent recounts before any number is published (the plan,
   "Order", item 5).

## 19. Open questions

The same three as redu's note (section 16 there), each set out there with its choice and what each answer changes: how
a direct pause reads (`running` as an idle pause reads today, or `paused`); whether a direct command on a running
sandbox also needs a lease (a wake needs one either way, I11); and the activity window for leases (N minutes, 15
recommended).

## 20. Not in this design

The API path's trims (the plan's R1 to R7 and redu's RR items) are separate. A sandbox that idle pause put to sleep and
the platform then suspended stays wakeable by traffic and is skipped by redu's payment selection until its next
evaluation (the plan names it as open after R0); a direct pause never reaches that state (`_slept_idle` reads the idle
flag only: core.py:2937). redu's own command route wakes an idle-paused sandbox with no paid gate
(routes/v1/sandboxes.ts:111): the API's behaviour, unchanged here. A route for customers to revoke one sandbox's token is not proposed: a customer
deletes the key (7.6); redu can add one later on the same revoke route. Keeping a direct connection open across long
pauses (an `IDLE_S` above 30 s, or a ping) would save the reconnect on resumes after 30 s; it changes a reviewed limit,
so it is left to a measurement and a review of its own.

## 21. As built (5 Dec 2026)

This service's side, on branch `direct-pause-resume-2026-12-05`: the owner process (`sandredu/shim/core.py`,
`direct_change`, `direct_lease`, `direct_revoke`, `direct_gap_close`, `direct_events`, `DirectCounts`), the endpoint
(`sandredu/shim/direct.py`), the message's one definition for the three hops (`sandredu/common/directlease.py`), the
agent (`sandredu/agent/manager.py`, `direct_leases`, `_direct_revoke`), the API (`sandredu/api/app.py`,
`direct_leases`, `_direct_revoke`, `_direct_gap_close`, `sandbox_events`), `[api] direct_state_ops` and the three
policies. Tests: `tests/unit/test_direct_state.py`, `tests/unit/test_direct_leases.py`, and
`tests/unit/test_direct_endpoint.py` extended; every guard broken once in a mutation check (RUNLOG, 5 Dec).

The three open questions, settled 5 Dec: a directly paused sandbox reads `running` (no new column); a direct command on
a running sandbox needs no lease, any wake of a paused one through the endpoint needs a lease that allows `resume`
(else 409 `sandbox_paused`); the activity window is 15 minutes (redu's side).

Where this note left a choice open, the build chose (each held by a test):

- A direct pause of an idle pause answers `already: true`, as R0's API pause of one does: the vCPUs were stopped
  already; its kind changes (`direct.pause {was: idle}`, then `vm.paused {reason: direct, was: idle, direct_n}`), with
  no VMM call.
- `valid_ms` above 6000 and `calls` above 10 are cut to those limits (7.4 states the first), never invalid. A lease's
  `ops` are pause and resume only, each at most once; `exec` in a lease is invalid (a command on a running sandbox
  needs none). A withdrawal with an unknown reason, or `retry_after_ms` without the reason `rate`, is invalid and
  changes nothing: the held lease still lapses within 7 s, since the leader renews nothing after deciding to withdraw.
- `direct_seq` in the answers: the event log's seq of the newest record that carries an `n` (a call's record or its
  outcome's), 0 for none. The counters are read before the records in every events read.
- The direct path's timings are `lock_ms`, `vmm_ms`, `clock_ms`, `log_ms` and, at the endpoint, `direct_total_ms`;
  the API path's timers of ece2965 keep their names. A direct resume writes `vm.resumed` right after the unpause, as
  `Shim.resume` writes its own, then sets the guest clock (`clock_ms` in the answer only).
- A direct pause while a volume change or a resize is under way answers 409 `sandbox_busy` (outcome `busy`), as the
  API's pause refuses then. A rate withdrawal's Retry-After is its remaining time rounded up, at least 1 s.
- The revoke of a sandbox with no owner process here, or saved, answers `{"revoked": true, "stopped": false,
  "gone"|"saved": true}`; a deleted row answers `gone` without asking its host; an unknown id is 404. The revoke and
  the gap close check the caller's role on its own project before they look the sandbox up in any project. A gap close
  changes no counter. `direct.revoked` is written once.
- At the API, a message out of the clock window answers 200 with every item `stale` and `"stale": true`; a malformed
  message 400, one over 1 MiB 413. `kinds` takes names or `x.*` prefixes, at most 20; a filtered read looks at most at
  20000 records and answers `scanned_to`. The events read carries `direct` for every caller who may read the events
  (its facts are not secret), from agents of this release.
- A lapse is recorded (`direct.lease_off`, reason `lapsed`) when a call or the next lease item finds it.
- The event log's append, on a write that fails, now gives its seq back and cuts the line it began, so the next record
  continues the chain (`n` is taken inside the append and kept only once its record is written).


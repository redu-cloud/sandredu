# SSH into a sandbox (design)

Status: design, 2026-11-22. Built in the commits that follow this note;
what was measured is in RUNLOG.

## What is asked

SSH into a sandbox with the user's public key, the key placed by the guest agent, revocable; reached through the
public address for a sandbox that has one, and through the engine for a private one.

## Keys

- `PUT /v1/sandboxes/{id}/ssh_keys` `{"keys": ["ssh-ed25519 AAAA... alice@laptop", ...]}` replaces the sandbox's
  authorized keys (1 to 32 plain public keys: no options such as `command=` or `from=`, types ed25519, ECDSA, RSA and
  their security-key forms; an empty list is 400). `DELETE` revokes them all. `GET` shows them. Policy
  `sandredu:sandbox:ssh` (default admin or member). A suspended sandbox wakes for a `PUT` or a `DELETE`.
- The answer, and the sandbox's view under `ssh`, give each key's type, SHA256 fingerprint and comment, and the
  sandbox's SSH host keys (their fingerprints and `known_hosts` lines naming the sandbox's id, and its public address
  when it has one), so a client pins the host from the first connection. The database keeps the public keys and
  fingerprints (public data), never anything private.
- The host keys (one ed25519, one ECDSA P-256) are made by the sandbox's owner process the first time its keys are
  set, kept in that process for the sandbox's life and written into the guest at each change of the keys, on the
  stdin of the command below, which writes them under `umask 077` (the guest agent's file write makes a file before
  it sets its mode). What the API shows is what the owner process made, never what the guest prints: no two
  sandboxes share one (a fork gets its own), and a guest cannot put anything into the database or the views through
  them.
- In the guest, through the guest agent's file writes and one command (no new guest operation, so templates built
  before work): the new files are written into `/etc/sandredu/ssh/new` and moved into place by the command only when
  the template has `sshd`: `/etc/sandredu/ssh/authorized_keys` (root's, 0600), a config of sandredu's own
  (`/etc/sandredu/ssh/sshd_config`: keys only, no passwords, no keyboard-interactive, root by key only, no X11, no
  agent forwarding, `UsePAM no`), the host keys, and the template's own `sshd` started with that config
  (`/run/sandredu-sshd.pid`; a running one is told to read its files again). sshd reads the keys file at each login,
  so a removed key opens nothing new. A root account locked with `!` in `/etc/shadow` is set to `*` (no password at
  all), because sshd without PAM refuses a locked account even by key.
- A removed key ends the SSH sessions open in the sandbox: those through the engine for sure (the owner process ends
  their streams), those the guest's sshd serves as far as the guest does it (every process under the sshd the pid
  file names, when that process is an sshd, and every process in the sessions they started: OpenSSH runs a session's
  command in a session of its own). The keys file in the guest counts as well as the owner process's memory, so a
  key that was in the file and is not in the new list ends the sessions (a key whose comment changed counts as
  removed). The engine's streams end even when the guest's command fails. An empty list stops the server and removes
  every file of sandredu's SSH. A key holder had root in the sandbox: to cut someone off for sure, close port 22 in
  the sandbox's security groups and delete the sandbox (or make a new one); `server` and `ended_sessions` say what the
  guest reported.
- A template without `sshd` (openssh-server) answers 409 `unsupported` and nothing changes in the guest. The agents
  template (`templates/agents/`) gets openssh-server.
- A sandbox made from a user snapshot (a fork, a create from a snapshot) carries its parent's memory and disks, so
  its parent's sshd, keys and host keys: its claim stops that sshd, ends its sessions and removes the files, as far
  as the guest does it, so the sandbox starts with no SSH, as its view says (`ssh.reset` in its event log). A parent
  whose root broke its own shell turns that into nothing; a key holder of the parent had root there, and so in the
  fork. This adds one command to such a claim (inferred: a few milliseconds; the claim's `timings.ssh_reset_ms` will
  show it on a host).

## Reaching it

- A sandbox with a public address (a floating IP on its owner's network, decision D14): `ssh -a -x root@<address>`,
  when the sandbox's security groups let port 22 in (the owner's groups; sandredu opens nothing).
- Any sandbox, private ones included, through the engine: `POST /v1/sandboxes/{id}/ssh` answers a one-time token for
  sandredu-wsproxy, as a terminal does (`docs/terminal.md`), kind `ssh`, path `/v1/sandboxes/{id}/ssh`, subprotocol
  `sandredu.ssh.v1`. The websocket carries the TCP bytes of a connection the guest agent opens to `127.0.0.1:22` in
  the sandbox (guest operation `connect`, port 22 only): binary messages both ways, a close when either end closes,
  and nothing else: no text message, so the first message is the server's `SSH-2.0-...` banner and any ProxyCommand
  that writes the messages out works (`websocat --binary --protocol sandredu.ssh.v1 -H='Authorization: Bearer <token>'
  <url>`, redu's). Until 27 Nov 2026 the proxy sent a terminal's `{"type": "ready", ...}` on SSH streams too, and ssh
  through websocat failed "banner exchange: ... invalid format" (measured on a live cloud, and here with websocat
  1.13.0: its output began with that JSON). The client is `ssh -a -x -o ProxyCommand='openstack sandbox ssh proxy %h'
  root@<id>`, which mints the token and pipes the websocket to stdin and stdout (binary messages only; a text one,
  from a proxy before that day, is skipped).
- `-a` keeps the user's SSH agent out of the sandbox: the sandbox's sshd refuses agent forwarding, but its root
  processes are not the user's to trust, and they could run another sshd.

The path through the engine needs a guest agent with `connect` (templates built from this release on), the agents'
data path over TLS (as terminals), and the proxy turned on. SSH's own encryption and host key check run end to end
between the client and the sandbox's sshd, so the hops between carry only SSH's ciphertext.

## In the owner process and the agent

A stream of kind `ssh` is a terminal's stream with another guest operation: the same limits per sandbox, project and
host, the same idle timeout (no byte either way for `idle_timeout_s`; SSH clients keep a connection alive with
`ServerAliveInterval`), the same refusal of snapshots and suspends while it is open, the same end at a delete. Its
close reasons name SSH, not a terminal.

The event log gets `ssh.open` when SSH is opened to keys (`via: keys`, their fingerprints, before anything is
written) and for each connection through the engine (`via: engine`, the session), `ssh.close` (session id, bytes each
way, duration), and `ssh.keys` at each `PUT` or `DELETE` (each key's type, fingerprint and comment, the host keys'
fingerprints, whether sessions ended and how many engine streams). The sandbox's rules decide SSH in both places:
they are asked about `ssh.open` (source `api`); when no rule decides that, about the `exec.request` of root's login
shell (`argv` `["/bin/bash", "-l"]`, `ssh: true`), as a terminal is. So a rule on `ssh.open` turns SSH off or on by
name, and rules written before SSH that deny commands deny SSH too, since it gives a root shell. A deny refuses the
keys with 403 before anything is written (a `DELETE` is never refused). The public path is decided by the sandbox's
security groups once its keys are set.

## Does removing a key end the sessions it opened? (asked by redu's review of 892a71a)

OpenSSH's sshd does not: it reads the authorized keys only when a connection authenticates, and a session already open
goes on (measured on 27 Nov 2026 with OpenSSH 9.6p1 in a microVM of each public template: a session stayed open while
its key was taken out of `authorized_keys` behind sshd's back; `docs/measurements/pc_template_check_20261127_*.jsonl`).
sandredu ends them itself: when the keys file in place holds a line the new one does not, or on `DELETE`, the guest's
script (`sandredu/shim/sshkeys.py`, `end_sessions`) ends every process under the sandbox's sshd (each connection's own
sshd processes and what they run), every process in the sessions those started, and the children of those. Each pass
reads every process's stat file once (whole, with shell builtins: a process may give itself any name, newlines and
parentheses too) and works on that list; each process it finds is stopped (SIGSTOP, so it starts nothing more) once its
start time has been read again, passes go on until one finds nothing new (at most 20), and then every stopped process
is killed. It never touches sessions 0 and 1, sshd's own session, its own, pid 1, itself or its parent. `DELETE`
removes the keys file before anything else, so no key logs in again whatever happens next; a removed key's keys file
is in place before its sessions end. The owner process ends the engine's SSH streams whatever the guest answers.

Measured with the same OpenSSH: a client running `ssh root@<sandbox> 'sleep 300'` ended 0.04 to 0.06 s after the revoke
and no `sleep` was left (`docs/measurements/pc_template_check_20261127_final_*.jsonl`); in `tests/unit/test_ssh.py`, against
a stand-in sshd: a command in a session of its own, one that keeps starting processes (the sweep ends: the review of 27
Nov found that the first version scanned /proc again and again and never ended, so the guest agent's deadline killed
it and `DELETE` left the keys in place), a process outside sshd's tree that survives, and, over a fake process table,
a process named ") 1 <master> 1 <session>" and a newline, which no longer passes for the master's child.

Before 27 Nov the script signalled sshd's children only. With OpenSSH 9.6 that ended the connection but not the
command: OpenSSH runs a session's command in a session of its own, so `sleep` went on with init as its parent. The
earlier test's stand-in ran its session child directly and could not show it; the real sshd did. The fix is in the
owner process's script, so it reaches a sandbox when its host runs this release, whatever its template.

Not ended: a process whose session no longer holds anything under sshd: one a user detached (`setsid`, a daemon), or
left in the background once its command's shell ended (`ssh <sandbox> 'cmd &'`, `nohup cmd &`), even while the
connection is still open; sessions whose sshd process ended (killed, or the guest ran out of memory); and a second
sshd a root user started in the guest. To cut someone off for sure, close port 22 and replace the sandbox.
`end_sessions` with `kind` `ssh` ends the engine's SSH streams without touching keys (docs/terminal.md).

## Not covered

- Users other than root (every command in a sandbox runs as root).
- Certificates (`TrustedUserCAKeys`), and keys with options.
- SSH to a port other than 22 through the engine (a general port forward).

## Security review (2026-11-23, of 792338a)

An adversarial review found no way from one project to another's sandbox (every route is 404 for another project's
sandbox, an SSH token opens nothing but an SSH stream of its sandbox, nonces are used once at the proxy and the agent,
the guest connects to 127.0.0.1:22 only) and no injection through key lines (options, control characters, other line
separators and type mismatches are refused). It found, all fixed:

1. Medium: the host keys the API showed were the lines the guest printed, without a limit: a guest could put
   megabytes into the database row and into every view of the sandbox (20,000 lines made a 3.6 MiB row, measured by
   the review). The owner process makes the host keys and never reads them from the guest.
2. Medium: a fork ran its parent's sshd with the parent's keys and host keys while its view said no SSH, and its
   first key change ended no sessions (the owner process's memory of the keys was empty). The claim of a sandbox made
   from a user snapshot resets its SSH; the keys file in the guest counts for ending sessions; the host keys are
   made per owner process.
3. Medium: the sandbox's rules could not turn SSH off: setting keys was asked of no rule, so a sandbox whose rules
   denied commands and SSH still got a root sshd. The rules are asked before anything is written, as above.
4. Low: a revoked key's engine streams stayed open when the guest did not end them, and a reused pid in the pid file
   could be signalled. The owner process ends the engine's SSH streams itself; the script signals the pid file's
   process only when it is an sshd. In the guest, ending sessions stays as far as the guest does it (written above).
5. Low: a suspended sandbox did not wake for its keys (and secrets, the same code): the wake waited 120 s for this
   request's own take of the row, then answered 409. The wake runs before the take.
6. Low: `openstack sandbox ssh key set --key-file id_ed25519` (no `.pub`) sent the private key to the API, which
   refused it after it arrived. The CLI refuses a private key file and checks every line before sending anything.
7. Hardening: sshd allowed agent forwarding: off, and the documented commands use `ssh -a -x`.
8. Hardening: `known_hosts` named only the sandbox's id, which `ssh root@<address>` does not match: the lines name
   its public address too (`-o HostKeyAlias=<id>` works for any address).

The docs' claims the review found false are corrected above (nothing changes without sshd; 1 to 32 keys; the
`ssh.keys` record's contents; the rules; SSH's close reasons). Regression tests: `tests/unit/test_ssh.py` (`test_f*`,
the guest script run for real against a fake sshd under a scratch root) and
`tests/unit/test_secrets.py::test_a_suspended_sandbox_wakes_for_its_secrets`; they fail on 4269963 and pass (measured,
RUNLOG).

The same reviewer checked the fixes (85a4663): findings 1, 3, 6, 7 and 8 closed, 2 closed for a guest that does its
part. It found, fixed in the next commit with regression tests that fail on 85a4663 and pass:

- New hardening point: the owner process's private host keys were written by the guest agent's file write, which
  makes the file before it sets its mode, so another user of the guest could read one in that moment (reasoned, not
  run). They go to the guest's command on its stdin, written under `umask 077`.
- Finding 4, partly closed: a command that failed after it had moved the new keys file in (sshd could not start)
  answered 502 before the engine's SSH streams were ended (demonstrated). They end whatever the guest answers.
- Finding 5, partly closed: a row that says running while its owner process is suspended (a suspend whose API worker
  stopped before it wrote the row) answered 409 suspended twice (demonstrated). An owner process that answers
  suspended is woken, whatever the row says.
- Robustness: the pid check needed `readlink`; without it, `clear` said stopped and left sshd running. It falls back
  to the process's name (`/proc/<pid>/comm`).

Left as it is (reported): sessions whose sshd ended (killed, or the guest's memory ran out) are re-parented
and not found when a key is removed; running sshd in a cgroup of its own and killing that cgroup would find them, but
it would also end every program started over SSH, and it needs cgroup2 in the guest. A root process in the guest can
keep a removed key working in many ways (its own sshd, a changed config): a key holder had root.

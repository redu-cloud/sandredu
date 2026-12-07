# desktop-browser: a sandbox with a desktop and a browser

A sandbox template: Ubuntu 24.04 with an Xfce desktop, Firefox, and noVNC, so the desktop opens in a browser tab
through one public name on port 6080. Built rootless on this PC; nothing is uploaded by the scripts here.

| | |
|---|---|
| Size | 2 vCPUs, 2048 MiB, 4 GiB disk (the operator steps below) |
| Port | 6080: noVNC's page and its websocket (websockify). Nothing else listens on other addresses |
| Inside | TigerVNC (`Xtigervnc`, display `:1`, 127.0.0.1:5901 only), Xfce 4.18, Firefox 160 from Mozilla's apt repository (a .deb, no snap), noVNC 1.3.0 |
| User | `desktop` (uid 1000, passwordless sudo) runs everything; commands through the API run as root as in every template |
| Commands | `desktop-start` (the warm-up, and what the boot hook runs), `desktop-password`, `desktop-stop`, all in `/usr/local/bin` |
| Root filesystem | 1.68 GB raw ext4 (1.2 GB used), init `/sbin/sandredu-guest` with boot hooks; the kernel is the one `ubuntu-node` already uses |

## How it starts in a sandbox

A sandbox's PID 1 is `sandredu-guest`. Its init mounts the filesystems, starts its agent and the template's boot
hooks, the executable files in `/etc/sandredu/boot.d`, at every boot of the VM (code: `start_boot_hooks`,
`guest/src/main.rs`; added 21 Nov 2026, so the root filesystem needs a guest agent built since: `build.sh` checks).
This template has one, `50-desktop`, which runs `desktop-start`:

- **At every boot.** Firecracker and Cloud Hypervisor boot a template once per size and host, run its warm-up and
  snapshot it; every sandbox is restored from that snapshot with the desktop already running. QEMU boots every
  sandbox, and its cold creates run no warm-up (`prefault_cold` is off, `sandredu/agent/manager.py:316`): there the
  boot hook is what starts the desktop.
- **Port 6080 opens only when the desktop is ready.** `desktop-start` starts websockify (noVNC, the one listener on
  6080) last: after the X display answers, the VNC server greets and Xfce's window manager has taken the screen
  (`_NET_SUPPORTING_WM_CHECK` on the root window). A connection the port accepts gets a desktop, never an empty
  screen, so a proxy or a check that waits for the port waits for the desktop. Firefox comes later, with the password
  (below).
- `desktop-start` is also the template's `--warmup`. It runs in the template boot before the memory snapshot
  (code: `TemplateStore.snapshot`, `sandredu/agent/templates.py`), waits for the boot hook's run (a lock) and finds
  everything up, so the snapshot is never taken with the desktop half started; every sandbox starts from a snapshot in
  which the X display, Xfce and noVNC already run. **Firefox is not in the snapshot** (next point).
- Firefox starts only once a password is set, that is after the claim, for the sandbox's owner: `desktop-password`
  sets the password and starts it. A program running in the snapshot is the same program with the same memory in
  every sandbox restored from it, and the claim reseeds only the kernel's random pool (`add_entropy`,
  `guest/src/main.rs`; `docs/engines.md`), never a running program's own random generator. Firefox's (NSS, used for
  TLS keys and WebCrypto) would start from the same state in every desktop sandbox. Before a password exists the
  warm-up runs Firefox once headless with a throwaway profile that it removes, so Firefox's files are in the
  snapshot's page cache and no Firefox profile is in the snapshot either. A Firefox running while no password is set
  fails the warm-up (a guard).
- What it costs: the browser window is up **1.2 s** after `desktop-password` (measured in the podman container,
  19 Nov, with Firefox's files warm; a microVM is not measured), instead of being there at the claim. `desktop-password`
  itself still returns at once (0.17 s, measured): Firefox starts in the background, so the wait overlaps the user
  opening the address.
- With `[agent] prefault` (on by default) the agent runs the last warm-up command again in each warm clone before it
  waits for a claim (code: `sandredu/agent/manager.py:310-322`). `desktop-start` finds everything running there and
  returns in about 0.3 s (measured in the container, below).
- It is idempotent: it starts only what is not running and returns once noVNC serves its page, the VNC server greets
  and, with a password set, Firefox has mapped its window. Two runs at once take turns (a lock). A user or redu can
  run it again at any time, for example after `desktop-stop`.
- Everything it starts is detached from its stdout and stderr (logs in `/var/log/desktop/`): the guest agent's exec
  answers only once the command's pipes close (code: `exec`, `guest/src/main.rs`).
- The guest agent sets the sandbox's own host name at the claim, after the snapshot (code: `Op::Claim`,
  `guest/src/main.rs`). The X cookie is written for any host name, so programs started after the claim still reach
  the display (measured: the smoke test changes the host name and opens a terminal and a second Firefox command).

## Logging in

There is no password in the template. Until `desktop-password` has run, every login is refused ("No password
configured for VNC Auth", measured). Then:

```
desktop-password            # as root in the sandbox: makes a random 8-character password, sets it, prints it
echo 'abcd1234' | desktop-password -     # or sets this one (1 to 8 characters; VNC uses only 8)
```

Both also start Firefox (in the background; its window is up about a second later).

The VNC server reads the password file at every login: no restart, and viewers already connected stay connected
(measured: set after the start, the login succeeded). The address to give the user:

```
https://<public name for port 6080>/#password=<password>
```

The landing page sends the browser on to `vnc.html?autoconnect=1&resize=remote&reconnect=1`, keeping the fragment;
noVNC 1.3.0 reads settings from the fragment before the query (code: `getConfigVar`,
`/usr/share/novnc/app/webutil.js:61-69` in the image), and a fragment never reaches a server or a proxy log.
Without the fragment, noVNC asks for the password. `resize=remote` makes the desktop the size of the browser window.

Security notes:

- VNC listens on 127.0.0.1 and ::1 only (measured: `/proc/net/tcp*`), so the only way in is websockify on 6080, and
  only with the password. The X server does not listen on TCP.
- VNC authentication is a DES challenge with an 8-character password: about 47 bits for a random one. The traffic is
  protected by the public name's HTTPS (wss), not by VNC.
- No lockout: TigerVNC's blacklist is off (`-UseBlacklist=0`). It counts failures per client address, and every
  login comes from one address (websockify on 127.0.0.1), so the owner and a stranger share one entry: anyone who
  finds the page could keep the owner out at any threshold, since each block doubles (by default 5 failures, then
  10 s). Measured in the smoke test: 120 wrong passwords, then the right one logs in at once; with the blacklist on
  (TigerVNC's defaults, or the earlier 100 failures and 1 s) the right one is refused. What stops guessing is the
  password: 8 random characters from 62 are about 47.6 bits, about 1.1 x 10^14 tries on average. One client tried
  about 5 a second (measured); even at 10,000 a second, many clients at once, that is about 350 years (inferred).
  Each try costs the sandbox some busy CPU, which its owner pays for. (a proposal, with the reason
  above.)
- Firefox's policies (`/etc/firefox/policies/policies.json`) turn off app updates (the root filesystem is read-only;
  a new build brings a new Firefox), telemetry, studies and the default-browser check. Firefox still shows its
  "Welcome to Firefox" terms dialog once. Its `SkipTermsOfUse` policy would skip it (the name is in this Firefox's
  `omni.ja`, measured), but accepting Mozilla's terms on the user's behalf is the operator's call, so it is not set.

## Build

Needs podman (rootless), `gpgv`, `gpg`, `curl`, `mkfs.ext4`, the guest agent built (see `CONTRIBUTING.md`), about 5 GB of
disk while it runs (it stops if less than 30 GB would stay free) and about 3 minutes with a warm podman cache.

```
templates/desktop-browser/build.sh          # BUILD_LAYERS=1 keeps the build cache; IMAGE_ONLY=1 stops after the image
templates/desktop-browser/smoke-test.sh     # needs more than 6 GB of memory available; stops the container under 3 GB
podman rmi localhost/sandredu-desktop-browser:build      # when done
```

Output in the main checkout's `.cache/templates/desktop-browser/`: `rootfs.ext4`, `template.json` (sources, sha256s,
size, warm-up), `packages.txt` (every package and version), `smoke/` (the smoke test's summary, logs, screenshots).

Sources, all checked (RUNLOG 2026-11-19):

| What | From | Check |
|---|---|---|
| Ubuntu 24.04.5 base (`ubuntu-base-24.04.5-base-amd64.tar.gz`) | cdimage.ubuntu.com | sha256 against `SHA256SUMS`, whose signature `gpgv` checks with the Ubuntu CD image key in `/usr/share/keyrings/ubuntu-archive-keyring.gpg` |
| Ubuntu packages | the Ubuntu archive | apt's signature checks |
| Firefox | packages.mozilla.org (Mozilla's own apt repository) | the repository key's fingerprint `35BAA0B33E9EB396F59CA838C0BA5CE6DC6315A3` before the build, then apt's signature checks |
| `/sbin/sandredu-guest` | this repository, `guest/` | sha256 in `template.json` (the same binary as `.cache/templates/prod-0.2.0rc`: `508a54b7...`) |

Both download hosts are the projects' own official sources, which the answer to Q12 allows (`docs/questions.md`).

The guest kernel needs nothing new: its configuration (read from the `vmlinux` of `ubuntu-node`) has SysV IPC, memfd,
user namespaces, seccomp filters, inotify and Unix sockets, which X, GTK and Firefox use.

## Smoke test

`smoke-test.sh` runs the image as a rootless podman container limited to 2 vCPUs and 2048 MB (no VM). It runs
`desktop-start` the way a warm-up runs (root, a clean environment, stdout a pipe, 120 s), twice, then checks from the
host through noVNC's websocket with `tools/rfb_probe.py`, which logs in as a noVNC tab does and saves one frame as a
PNG. It removes only its own container and never prunes.

Measured on this PC, 2026-11-19 02:28 to 02:38 UTC, three runs in a row, 22 of 22 checks passed in each; the checks
added with the Firefox and blacklist changes, 03:16 to 03:25 UTC, 29 of 29 passing on the final scripts (`smoke/summary.json`):

| Check | Result |
|---|---|
| warm-up, first run / second run | 2.1 to 2.4 s / 0.2 to 0.4 s, both exit 0 |
| before `desktop-password` (what the snapshot holds) | no Firefox process, no Firefox profile, the throwaway profile removed |
| noVNC page on 6080 | answers |
| login before `desktop-password` | refused |
| Firefox's window after `desktop-password` | 1.2 s (19 Nov 03:16 UTC) |
| 120 wrong passwords, then the right one | all wrong ones refused, the right one logs in (about 5 tries a second) |
| login with the password, through the websocket | ok: 1280x800, desktop "sandbox", a frame showing Xfce and Firefox |
| wrong password | refused |
| Firefox, Xfce, the VNC server | running as `desktop`; one Firefox after two warm-up runs |
| VNC address | 127.0.0.1 and ::1 only |
| host name changed (as at a claim), then an X program, a second `firefox` command, a terminal | all ok, still one Firefox |
| `desktop-stop`, then `desktop-start` | everything back, the same password works |
| memory of the whole container | about 520 MB of 2048 MB |
| busy CPU while idle | 0.09 vCPU (02:38) and 0.019 vCPU (03:24) in the minute after the checks (which opened a tab and a terminal), 0.002 vCPU two minutes later |

At the recommended price (GBP 0.038 per busy vCPU-hour, GBP 0.012 per GB-hour of memory, `SANDBOX_PRICING_2026-11-16`)
an idle desktop sandbox costs about GBP 0.024 an hour for its memory and next to nothing for CPU (inferred from the
numbers above).

Booted as a Firecracker microVM in the test VM on 21 Nov (**measured**, `docs/template-boot-test.md`, results there):
the template boot with the boot hook and the warm-up, the snapshot with X running and no Firefox, clones restored
from it on the cold and the warm path, the desktop through noVNC's websocket, Firefox's window after
`desktop-password` (frame: `docs/measurements/vm_template_boot_desktop_warm_1eba097_frame.png`), port 6080 opening
only when ready, and a template without its warm-up started by the boot hook alone. Two things seen there, not
settled: the first cold create at 2 vCPUs and 2048 MiB timed out while it built its snapshot (warm VMs build it
outside any create), and in warm clones Firefox's window took about a minute right after the claim (1.8 to 2.4 s in
other clones). Still not tested: the way through redu, a public name on 6080 and the websocket through the proxy
(redu's proxy hosts have `allow_websocket_upgrade: true`, code: redu-webservice
`backend/src/services/cloud/dns/dns.ts:670`); the first production step below settles it.

## Adding it to production (an operator's steps; nothing here has been run)

Run where you run `openstack` commands for production with admin credentials, the sandredu client installed. Each
step is safe to stop after; the last section removes everything.

1. Build and check on this PC (above), then copy `rootfs.ext4` there and compare its sha256 with `rootfs_sha256` in
   `template.json`.

2. Read what `ubuntu-node` uses (read only):

   ```
   openstack sandbox template show ubuntu-node -f yaml      # kernel_image_id, rootfs_image_id, boot_args
   openstack image show <ubuntu-node's rootfs_image_id> -c visibility -c properties -f yaml
   ```

3. Upload the root filesystem with the same visibility as `ubuntu-node`'s (if that image is hidden from image lists
   with `os_hidden`, add `--hidden` too, so customers do not see it among the VM images):

   ```
   openstack image create --disk-format raw --container-format bare --file rootfs.ext4 \
       --property sandredu_role=rootfs --property sandredu_engine=firecracker \
       <--public or --private, as ubuntu-node's> sandredu-desktop-browser-rootfs-20261119
   ```

   Glance stores 1.68 GB; each host downloads it once, at its first warm build (about 15 s at line rate on a 1 Gbps
   NIC, inferred from `docs/glance.md`).

4. Create the template, with `ubuntu-node`'s kernel:

   ```
   openstack sandbox template create desktop-browser --rootfs <new image id> --kernel <ubuntu-node's kernel_image_id> \
       --vcpus 2 --memory 2048 --disk 4 --warmup /usr/local/bin/desktop-start --warm 1 --public
   ```

   Leaving out `--boot-args` gives the default ones, the same as `ubuntu-node`'s unless step 2 shows others; then pass
   those. `--warm 1` (a proposal): each warm VM books 2 vCPUs and 2048 MiB on every host that runs the
   engine, and memory is the constraint; the default is 2.

5. Check (as a user, through redu, for example its MCP): `openstack sandbox host list` shows
   `desktop-browser` warm VMs within a minute or two; then create a public sandbox from `desktop-browser`, run
   `desktop-password` in it, add a public name for port 6080, open `https://<name>/#password=<password>`, see the
   desktop and load a page in Firefox, and delete the sandbox. If the warm builds fail, `openstack sandbox host list`
   shows `warm_backoff` and the agent log on a host says why.

To take it out: `openstack sandbox template delete desktop-browser`, then `openstack image delete <the image id>`.
Running sandboxes of it keep running; hosts remove its files at a later reconcile (operator guide, section 4).

What redu would add to offer it (not built in this track): after a create from `desktop-browser`, run
`desktop-password` (which also starts Firefox) and add a name on 6080, and answer the address with the fragment once,
as the web terminal does for its port.

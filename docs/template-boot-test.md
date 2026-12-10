# Boot test: the docker and desktop-browser templates as microVMs

What it proves, for each template: its root filesystem boots as a sandbox microVM, the guest's init starts the
template's service at boot (boot hooks, `/etc/sandredu/boot.d`, `start_boot_hooks` in `guest/src/main.rs`), the
service is ready in a sandbox restored from the template's snapshot, and what a user does first works. It runs in
the test VM `sandredu-aio` (start it only with 12 GiB or more available on the PC, with
`scripts/mem-watchdog.sh` running, and shut it down after), through the API as a project member would, on the code
deployed there: the templates need nothing new on the host side, only the guest agent in their root filesystems.

## Steps

On the PC, in a checkout of this branch:

1. Build the guest agent (`(cd guest && cargo build --release -j 4 --target x86_64-unknown-linux-musl)`), then
   `templates/docker/build.sh` and `templates/desktop-browser/build.sh` (both refuse a guest agent without boot hooks).
   Optional, no VM: `SMOKE_IDLE_S=0 templates/desktop-browser/smoke-test.sh` (the desktop in a podman container).
2. `free -g` (12 GiB or more available), `nohup scripts/mem-watchdog.sh >> .vm/watchdog.log 2>&1 &`,
   `scripts/vm-create.sh` (it starts the existing VM). In a worktree, `.vm` is a link to the main checkout's.
3. Neutron after a boot of the VM: if `neutron_server` stays unhealthy, `scripts/vm/neutron-hash-ring-fix.sh` as root
   in the VM.
4. Copy into the VM, under `~/bt-in`: the two root filesystems as `docker.rootfs.ext4` and
   `desktop-browser.rootfs.ext4` (with `tar -S` through `scripts/vm-ssh.sh`, which keeps them sparse; compare their
   sha256 with `rootfs_sha256` in each `template.json`), `tools/check_template_boot.py`,
   `templates/desktop-browser/tools/rfb_probe.py` (at the same relative path) and `scripts/vm/template-boot-test.sh`.
5. In the VM: `bash ~/bt-in/template-boot-test.sh ~/bt-in /home/sandredu/m-template-boot`. It makes four templates
   (below), runs the checks, deletes the templates and prints one line per run with every failed check.
6. Copy the results back (`m-template-boot/*.json` and the desktop frames) into `docs/measurements/`, shut the VM down
   (`scripts/vm-stop.sh`), stop the watchdog.

The four templates, each with the kernel `ubuntu-node-v2` uses there and the scratch disk the agent makes for Glance
templates (`local_path`: no Glance copy and no second copy on the agent, the VM's disk being small), none with warm
VMs, so every create is cold: the template's boot, its warm-up and snapshot, then a sandbox restored from it.

| Template | Size | Warm-up | What it shows |
|---|---|---|---|
| `docker-e` | 2 vCPUs, 2048 MiB, 10 GiB | `docker-start` | the template's own values (`templates/docker/README.md`) |
| `docker-e-boothook` | 1 vCPU, 1024 MiB, 10 GiB | none | only the boot hook can have started Docker; the small end of the sizes |
| `desktop-e` | 2 vCPUs, 2048 MiB, 4 GiB | `desktop-start` | the template's own values (`templates/desktop-browser/README.md`) |
| `desktop-e-boothook` | 1 vCPU, 1024 MiB, 4 GiB | none | only the boot hook can have started the desktop |

Without a warm-up the snapshot is taken as soon as the guest agent answers, while the boot hook may still be
starting the service; the sandbox restored from it carries on from there, so the test first waits (at most 120 s) for
the service to answer and records how long that took.

## Checks (`tools/check_template_boot.py`)

Docker, in a sandbox whose egress is closed (one rule refusing every connection: `egress.connect`, `dst_ip` `.*`,
`deny`):

| Check | Passes when |
|---|---|
| `boot_hook_log` | `/run/sandredu-boot/50-docker.log` ends with `docker-start: ready` |
| `dockerd_started_at_boot` | dockerd's start time (`/proc/<pid>/stat`, seconds after the VM's boot) is printed: it ran from the template's boot |
| `storage` | `/` is `overlay`, `/var/lib/docker` is `ext4` (the scratch disk), the driver is `overlay2`; size and room printed |
| `local_images` | `local/busybox:latest` is there |
| `container_no_network` | `docker run --rm local/busybox echo ...` prints it (timed: the first container of the sandbox) |
| `container_bridge` | a container has a 172.x address on Docker's bridge |
| `build_no_network` | `docker build` of `FROM local/busybox` with a `RUN` step, then a container of it |
| `compose_no_network` | `docker compose run` of a service on `local/busybox` |
| `egress_closed_pull_refused`, `egress_closed_guest_refused` | `docker pull hello-world` and `curl` to the Ubuntu archive both fail |
| `stop_and_start_again` | `docker-stop`, `docker-start`, and a container runs |

Desktop:

| Check | Passes when |
|---|---|
| `boot_hook_log` | `/run/sandredu-boot/50-desktop.log` ends with `desktop-start: ready` |
| `xvnc_started_at_boot` | the VNC server's start time after the VM's boot is printed |
| `processes_before_password` | Xtigervnc, xfce4-session, xfwm4 and websockify run as `desktop`; no Firefox, no password |
| `novnc_page`, `listeners` | noVNC's page answers 200 on 6080; 5901 listens on localhost only |
| `login_refused_before_password` | `rfb_probe.py` through noVNC's websocket: refused (exit 2) |
| `firefox_window_after_password` | after `desktop-password`, Firefox's window is mapped (timed) |
| `login_with_password`, `frame_saved` | the login succeeds and one frame is saved as a PNG |
| `wrong_password_refused`, `firefox_as_desktop_user` | as named |
| `port_opens_only_when_ready` | after `desktop-stop`, `desktop-start` is watched every 50 ms: when port 6080 first accepts, the window manager check and the VNC greeting already answer |
| `login_after_restart` | the same password logs in after that |

## Results (21 Nov 2026, the test VM, Firecracker under the jailer, nested virtualization)

**Measured**, on the code deployed there (226afe6) with the guest agent of 399fac5 (sha256 `b916df7b...`) in both root
filesystems; JSON in `docs/measurements/vm_template_boot_*`. Every run below passed every check (`ok` true).

Docker (root filesystem of c0c08db, sha256 `b7601842...`), egress closed:

| | boot hook only (1 vCPU, 1024 MiB, cold) | warm path (2 vCPUs, 2048 MiB) |
|---|---|---|
| create | 3.52 s (its snapshot built in it) | 0.48 s (the warm VM was ready 66 s after the template's create) |
| Docker ready | 4.38 s after the create, started by the boot hook alone | in the warm VM already |
| dockerd started | 1 s after the VM's boot | 4 s after the template's boot |
| storage | `/` overlay, `/var/lib/docker` ext4 (`/dev/vdb[/docker]`), overlay2, cgroupfs, cgroup v2, Docker 29.1.3, 9998 MB (10 GiB, grown at the claim) | the same |
| `docker run --rm local/busybox echo` | 0.26 s, then 0.24 s | 0.63 s, then 0.43 s |
| build / compose with no network | 0.99 s / 0.54 s | 1.65 s / 0.80 s |
| `docker pull hello-world`, `curl` out | both refused (the proxy reset the connections) | both refused |
| `docker-stop`, `docker-start`, a container | 3.45 s | 8.12 s |
| memory used | 227 of 984 MB | 235 of 1991 MB |

Desktop (root filesystem of 1eba097, sha256 `7e4237b1...`), egress open:

| | boot hook only (1 vCPU, 1024 MiB, cold) | warm path (2 vCPUs, 2048 MiB) |
|---|---|---|
| create | 3.22 s | 0.33 s (the warm VM was ready 131 s after the template's create) |
| desktop ready | 9.49 s after the create (port 6080 and the boot hook's `ready` line), started by the boot hook alone | in the warm VM already |
| VNC server started | 1 s after the VM's boot | 4 s after the template's boot |
| before the password | Xtigervnc, Xfce, xfwm4, websockify running; no Firefox; no password; a login refused | the same |
| listeners | 6080 on 0.0.0.0; 5901 on 127.0.0.1 and ::1 only | the same |
| Firefox's window after `desktop-password` | listed 1.4 s, viewable 1.8 s | listed 52.0 s, viewable 60.5 s |
| login through noVNC's websocket | ok, 1280x800, frame saved | ok, frame with Firefox: `vm_template_boot_desktop_warm_1eba097_frame.png` |
| port 6080 after `desktop-stop`, `desktop-start` | refused until ready, accepted 1.09 s after the start, the window manager and the VNC greeting answering then | accepted 7.15 s after, the same |
| memory used | 503 of 984 MB | 497 of 1991 MB |

Found and fixed on the way (each on the run named):

- The first run refused every create: the kernel copied for the `local_path` templates kept the agent's mode 0640
  without its group (the jailer's), so Firecracker could not open it. The test script now installs it 0644.
- `docker-start` and `desktop-start` counted their waits on bash's `SECONDS` (the wall clock), which a claim moves
  forward in a restored VM; now on the guest's uptime. `docker-start` runs its check container at every run, so a
  warm VM's prefault warms `docker run` too (first container 3.8 s in a cold clone of the earlier scripts, 0.63 s on the
  warm path after).
- `desktop-stop` returned while its KILLed processes were still exiting: port 6080 answered 18 ms after the next
  start (the old websockify). It now waits for them (1eba097).
- The test's own first Firefox check took a window listed in the X tree for one on screen; the frames of those runs
  showed the desktop without Firefox. It now waits until the window is viewable, and the frames show Firefox.

Seen and not settled:

- **The first cold create of the desktop at 2 vCPUs and 2048 MiB timed out** (HTTP 500, `MessagingTimeout` after about
  58 s): a cold create builds the shape's snapshot inside the create, and that build (the boot, the boot hook and the
  warm-up with Firefox's files read, a 2 GiB memory file written) took longer than the RPC limit in this nested VM. The
  snapshot was finished anyway and later creates restored from it. With warm VMs the build happens in the warm planner,
  outside any create (the warm runs above). Docker's first cold create (the earlier scripts, before c0c08db) built its
  snapshot inside the create and answered in 38.3 s (`vm_template_boot_docker_cold_before_c0c08db_firecracker.json`;
  its build and compose checks failed on the test's own quoting, fixed and passed after).
- **Firefox took about a minute to show its window in warm clones** (50.5, 58.4 and 60.5 s in three runs), against 1.8
  to 2.4 s in clones of the boot-hook-only template and 1.2 s in the podman container. Measured beside it (a run with
  `--page-cache-ab`, right after the claim, `vm_template_boot_desktop_page_cache_ab_*_c0c08db_firecracker.json`): reading Firefox's `libxul.so` (190 MB) from disk took 14.7 s in the warm
  clone (guest load 2.59) and 0.66 s in the boot-hook-only clone; from the snapshot's page cache 2.39 s; from the page
  cache again 15 ms. So the warm clone itself was slow right after its claim, not the template's files. Causes that
  give the same numbers and are not ruled out: the host busy right after a warm claim (the replacement warm VM's
  restore and its warm-up run, in a 4-vCPU nested VM), the guest busy after the claim's clock jump and host name change,
  or the claimed VM's cgroup throttled. What would settle it: the same A/B after the replacement warm VM is ready and
  the guest's load has settled, with the VM cgroup's `cpu.stat` (`nr_throttled`) read on the host; and the same run on
  bare-metal hosts. Docker on the warm path showed no such delay (its first container 0.63 s).
- The boot hooks on QEMU (where they matter most: QEMU boots every sandbox) and on Cloud Hypervisor were not run: the
  test VM's agent runs Firecracker and Cloud Hypervisor, and the runs used Firecracker. Neither template was run at 4
  vCPUs or 8 GiB (the test VM has 8 GiB in all).

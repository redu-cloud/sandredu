# docker: a sandbox where Docker runs containers

A sandbox template: Ubuntu 24.04 with Docker from the Ubuntu archive (`docker.io`, `docker-buildx`,
`docker-compose-v2`), started at every boot, with its data on the sandbox's own disk and one local image, so
`docker run`, `docker build` and `docker compose` work at once, with egress closed too. Built rootless on this PC;
nothing is uploaded by the scripts here. Not on production: when to offer it is the operator's call.

| | |
|---|---|
| Size | 2 vCPUs, 2048 MiB, 10 GiB disk (the operator steps below); works from 1 vCPU and 1024 MiB to 4 vCPUs and 8192 MiB |
| Inside | Docker 29.1.3, containerd 2.2.1, runc 1.3.4, buildx 0.30.1, compose 2.40.3 (Ubuntu's packages; `packages.txt`) |
| Storage | `/var/lib/docker` on the scratch disk's ext4, outside the overlay root; the `overlay2` driver |
| Images | `local/busybox:latest` and `local/busybox:1.36.1` (Ubuntu's busybox-static), loaded in every sandbox |
| Commands | `docker-start` (the warm-up, and what the boot hook runs), `docker-stop`, in `/usr/local/bin` |
| Root filesystem | 989 MB raw ext4 (575 MB used), init `/sbin/sandredu-guest` with boot hooks; the kernel is the one `ubuntu-node` uses |

## How Docker starts, and where its data goes

- **At every boot.** A sandbox's PID 1 is `sandredu-guest`. Its init now starts the template's boot hooks, the
  executable files in `/etc/sandredu/boot.d`, at every boot of the VM (code: `start_boot_hooks`,
  `guest/src/main.rs`); this template has one, `50-docker`, which runs `docker-start`. Firecracker and Cloud
  Hypervisor boot a template once per size and host, run its warm-up and snapshot it, and every sandbox is restored
  from that snapshot with dockerd already running; QEMU boots every sandbox, and the hook starts Docker there too
  (QEMU's cold creates run no warm-up: `prefault_cold` is off, `sandredu/agent/manager.py:316`).
- **The warm-up is `docker-start` too.** It waits for the boot's run (a lock), finds everything up and returns, so the
  snapshot is never taken with dockerd half started. A warm-up that fails (no dockerd, a container that does not run)
  fails the template's warm build, which `openstack sandbox host list` shows as `warm_backoff`.
- **Ready means a container ran.** `docker-start` exits 0 only after dockerd answers, the storage driver is `overlay2`,
  the images are loaded and one container from them has run (at every run of it). That container run also leaves the
  code of a first `docker run` (containerd's shim, runc, the bridge) warm: in the template's snapshot, and in each
  warm VM, where the agent runs the last warm-up command again before a claim (`[agent] prefault`).
- **Its waits count on the guest's uptime**, not the wall clock: a claim sets a restored VM's clock forward by as long
  as the snapshot was kept, and a start that a snapshot caught half way must not find its time used up.
- **Data on the scratch disk, not the overlay root.** The sandbox's root is an overlay of the read-only root
  filesystem under the scratch disk `/dev/vdb` (code: `setup_overlay_root`, `guest/src/main.rs`), and `overlay2`
  cannot stack on an overlay. `docker-start` mounts the scratch disk's ext4 a second time at
  `/run/sandredu-scratch` (as the guest agent does to grow it) and binds `/var/lib/docker` to a directory there,
  beside the overlay's upper layer: `overlay2` on ext4, as on any VM. It refuses to start dockerd if
  `/var/lib/docker` is on an overlay or a tmpfs. Docker's data is the sandbox's own: as large as its disk (a claim
  grows the disk online to the size asked, 10 GiB by default), copied for each sandbox from the template's snapshot
  with the images already loaded, gone with the sandbox. Container logs rotate (`/etc/docker/daemon.json`: 10 MB, 3
  files), so they cannot fill it.
- **Images with no network.** `/usr/local/share/docker-images` holds image archives in `docker save` format, each with
  a `.tags` file; `docker-start` loads one whenever a tag of it is missing. The build makes `busybox.tar` from Ubuntu's
  `busybox-static` with `tools/make-image-archive` (no registry, no Docker needed; byte for byte the same from the
  same package). So in a sandbox whose egress is closed:

  ```
  docker run --rm local/busybox echo hello            # runs: the image is local
  printf 'FROM local/busybox\nRUN echo hi > /x\n' | docker build -t mine -    # builds with no network
  docker pull hello-world                              # fails: no registry reachable
  ```

  With egress open, images come from wherever the sandbox's egress and rules let it reach.
- **Again by hand.** `docker-stop` stops dockerd as a shutdown does (its containers first); `docker-start` brings it
  back. Logs: `/run/sandredu-boot/50-docker.log` (the boot's run), `/var/log/docker/dockerd.log`, `images.log`.
- Nothing restarts dockerd if it dies (the boot hook runs once per boot, as the docs of the boot hooks say); run
  `docker-start`.

A process in the snapshot is the same process in every sandbox restored from it. dockerd and containerd are Go
programs whose random numbers (`crypto/rand`) come from the kernel at each call, and the claim reseeds the kernel's
pool (`add_entropy`, `guest/src/main.rs`); so, unlike a browser with its own generator (the desktop-browser template
keeps Firefox out of its snapshot for that reason), they hold no per-process key material that clones would share
(**inferred** from Go's `crypto/rand`; no TLS or swarm keys are made in the template boot).

## Build

Needs podman (rootless), `gpgv`, `curl`, `mkfs.ext4`, the guest agent built from this checkout (it must have the boot
hooks: the build checks), about 3 GB of disk while it runs (it stops if less than 30 GB would stay free) and about 2
minutes.

```
(cd guest && cargo build --release -j 4 --target x86_64-unknown-linux-musl)
templates/docker/build.sh            # BUILD_LAYERS=1 keeps the build cache; IMAGE_ONLY=1 stops after the image
podman rmi localhost/sandredu-docker:build      # when done
```

Output in the main checkout's `.cache/templates/docker/`: `rootfs.ext4`, `template.json` (sources, sha256s, size,
warm-up, the local images), `packages.txt` (every package and version). The build also loads the image archive with
podman and runs a container from it with no network, in a podman storage of its own that it removes after (this PC's
podman images are never touched).

Sources, all checked:

| What | From | Check |
|---|---|---|
| Ubuntu 24.04.5 base (`ubuntu-base-24.04.5-base-amd64.tar.gz`) | cdimage.ubuntu.com | sha256 against `SHA256SUMS`, whose signature `gpgv` checks with the Ubuntu CD image key |
| Docker, containerd, runc, buildx, compose, busybox-static and the rest | the Ubuntu archive | apt's signature checks |
| `/sbin/sandredu-guest` | this repository, `guest/` | sha256 in `template.json` |

No registry is used: Docker Hub is not an approved source (Q12's answer, `docs/questions.md`), so the local image is
made from Ubuntu's package.

## Boot test

`docs/template-boot-test.md`: in the test VM, through the API as a project member, with egress closed, on the warm
path and with a copy of the template without its warm-up (only the boot hook can start Docker there). **Measured** on
21 Nov, every check passed: Docker ready 4.4 s after a create from the copy without a warm-up (the boot hook alone);
on the warm path a create in 0.48 s, `/var/lib/docker` on the scratch disk's ext4 (overlay2, 10 GiB after the claim),
the first `docker run --rm local/busybox echo` in 0.63 s, a build in 1.65 s and a compose service in 0.80 s with no
network, `docker pull` and `curl` refused, 235 MB of memory in use. Not run: QEMU and Cloud Hypervisor, 4 vCPUs and
8 GiB.

## Adding it to production (an operator's steps; nothing here has been run)

As for desktop-browser (its README, "Adding it to production"), with these values:

1. Build and check on this PC, copy `rootfs.ext4` where you run `openstack` commands for production and compare its
   sha256 with `rootfs_sha256` in `template.json`.
2. Read `ubuntu-node`'s `kernel_image_id`, `boot_args` and its root filesystem image's visibility (read only).
3. Upload: `openstack image create --disk-format raw --container-format bare --file rootfs.ext4 --property
   sandredu_role=rootfs --property sandredu_engine=firecracker <visibility as ubuntu-node's> sandredu-docker-rootfs-<date>`
   (989 MB in Glance; each host downloads it once, at its first warm build).
4. Create the template:

   ```
   openstack sandbox template create docker --rootfs <new image id> --kernel <ubuntu-node's kernel_image_id> \
       --vcpus 2 --memory 2048 --disk 10 --warmup /usr/local/bin/docker-start --warm 1 --public
   ```

   `--disk 10` and `--warm 1` are proposals: Docker images need room (10 GiB is a claim's online grow from
   the 4 GiB scratch disk, not measured on production), and each warm VM books 2 vCPUs and 2048 MiB on every host.
5. Check as a user, through redu: a sandbox from `docker`, `docker run --rm local/busybox echo hi`, a `docker build`,
   then delete it.

To take it out: `openstack sandbox template delete docker`, then `openstack image delete <the image id>`.

What redu would add to offer it, not built here: the template in its sandbox catalogue, and a registry mirror or
pull-through cache. With egress open, every sandbox behind the same egress addresses shares Docker Hub's limit for
pulls without an account (**inferred** from Docker's published limits, not measured), so many Docker sandboxes
pulling at once would hit it; a mirror (in `daemon.json`'s `registry-mirrors`) avoids that.

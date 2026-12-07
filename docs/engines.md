# Engines: one interface, three kinds of engine

The interface is `sandredu/engines/base.py` (`Engine`, `Capabilities`, `TemplateArtifacts`, `Snapshot`, `VMSpec`,
`VMHandle`). Third-party engines load through stevedore (`sandredu.engines` in `setup.cfg`); the built-in ones
are imported directly, which saves each owner process about 12 ms at start. Everything above the engine (API,
seam, Placement, OVN, owner process, event log, rules) is shared (decision D2).

## The interface, shaped by the critical path

| Method | When | Critical path? |
|---|---|---|
| `build_snapshot(template, dir, warmup)` | first use of a template shape on a host | no |
| `restore(snapshot, spec, resume)` | warm-set fill | no (unless no warm VM) |
| `pause(handle)` | end of warm fill | no |
| `resume(handle)` | the claim | **yes**: the only engine call on the path |
| `snapshot(handle, dir)` | fork, hibernate | user-initiated |
| `destroy(handle)` | delete | no |
| `capabilities()`, `host_fingerprint()` | scheduling (traits) | no |

`host_fingerprint()` becomes a Placement trait on the host's sandredu provider (`CUSTOM_SANDREDU_FP_*`), because a
memory snapshot restores only on a matching CPU and engine build (Firecracker's own constraint, options doc risk 5).

## Firecracker (implemented, tested)

code: `sandredu/engines/firecracker.py`; API at `firecracker@v1.17.0:src/firecracker/swagger/firecracker.yaml`.

- Snapshot load with `mem_backend: File` (private mapping of the memory file: clones share page cache),
  `vsock_override` (per-clone guest socket), `network_overrides` (per-clone TAP), `clock_realtime` (advance kvmclock;
  absent from snapshots taken inside a nested VM, measured, so the engine falls back and the guest `claim` sets the
  clock), `resume_vm`. Lines `:1697-1790`.
- Relative drive paths at template boot, so every clone's `rootfs.ext4`/`scratch.ext4` resolve in its own directory
  (the jailer's chroot gives the same property).
- VMGenID (guest 5.18+) reseeds the guest RNG on restore (`firecracker@v1.17.0:docs/snapshotting/random-for-clones.md`);
  the guest agent also mixes host entropy and forces a CRNG reseed at claim (`RNDRESEEDCRNG`).
- Measured on this PC (bare host, no network): warm claim + first `node -v` 15.5 ms median; through the owner process
  with prefault 8.3 ms; full service in the nested VM: see RUNLOG / `docs/report.md`.
- Jailer per VM (chroot, uid 42500, seccomp, NoNewPrivs) and per-VM cgroup v2 limits (cpu.max = vCPUs, memory.max =
  guest + 128 MiB): exercised in the VM (RUNLOG 01:44); the warm path stayed at 49.8 ms median (RUNLOG 01:45).

## Cloud Hypervisor (implemented: `sandredu/engines/cloud_hypervisor.py`)

API: `cloud-hypervisor@main:vmm/src/api/openapi/cloud-hypervisor.yaml` (pinned 9ba619f9); built and run against the
v54.0 static release binary (sha256 in RUNLOG and `kolla/docker/sandredu/sandredu-agent/Dockerfile.j2`).

| Interface | Cloud Hypervisor | Fit |
|---|---|---|
| `build_snapshot` | `PUT /api/v1/vm.create` + `vm.boot`, then `vm.pause` + `vm.snapshot` (`destination_url`) (yaml `:76`, `:103`, `:115`, `:511`) | direct |
| `restore` | `vm.restore` with `source_url`, `prefault`, `resume`, `memory_restore_mode` `Copy`/`OnDemand`/`CopyOnWrite` (`:560`, schema `:1772-1790`) | direct; `CopyOnWrite` maps the memory file copy-on-write so clones share page cache, the equivalent of Firecracker's private file mapping (`cloud-hypervisor@main:docs/snapshot_restore.md:154-160`) |
| per-clone NIC | the VMM starts inside the sandbox's netns, where the TAP is always `tap0` | same namespace design as Firecracker; `net_fds` on restore (`docs/snapshot_restore.md:199-214`) not needed |
| guest channel | hybrid vsock: host sends `CONNECT <port>\n`, gets `OK <port>\n` (`virtio-devices/src/vsock/unix/muxer.rs:742`) | the same `GuestClient` works unchanged (measured) |
| `pause`/`resume` | `vm.pause`/`vm.resume` (`:115`, `:129`) | direct |
| extras | VFIO (GPU), live migration, hotplug, SEV-SNP/TDX | Cloud Hypervisor supports them, but this engine configures none, so it declares `gpu=False, confidential=False` (and `fork=False`: no `snapshot()` of a running VM); D3 says GPUs may not be offered at all |

How it is built (code: `sandredu/engines/cloud_hypervisor.py`):
- A snapshot directory holds `config.json` (absolute paths), `state.json` and `memory-ranges`. Every clone gets its
  own `restore/` directory: `state.json` and `memory-ranges` hardlinked (one page cache), `config.json` rewritten so
  disks and the vsock socket point into the clone's directory (`prepare_workdir`, `_rewrite_paths`).
- Disks need `"image_type": "Raw"` in v54 (measured: `vm.create` fails with "Image type required for disk"
  without it).
- Same guest kernel, rootfs, guest agent, owner process, event log, rules and egress proxy as Firecracker. Placement
  carries `CUSTOM_SANDREDU_ENGINE_CLOUD_HYPERVISOR` on the host provider when the agent enables the engine, and a
  template picks its engine (`engine` field), so one host serves both engines.

Measured:
- Bare host, same template, 30 runs each (`docs/measurements/firecracker_host_bench-20261107T022500Z.json`,
  `cloud-hypervisor_host_bench-20261107T022504Z.json`):

  | Path (median / p95, ms) | Firecracker v1.17.0 | Cloud Hypervisor v54.0 |
  |---|---|---|
  | warm: resume + claim + first `node -v` | 14.5 / 16.4 | 16.4 / 25.8 |
  | cold: prepare + spawn + load + connect + claim + `node -v` | 27.3 / 28.4 | 32.7 / 38.9 |
  | warm set fill (restore + connect + ping + pause, off path) | 14.2 / 21.2 | 15.3 / 27.6 |
  | exec round trip `true` | 0.97 / 1.19 | 0.89 / 1.17 |
  | VMM RSS after claim | 41 MB | 46 MB |

- In the VM through the whole service (RUNLOG 02:28 to 02:43): warm claim, `node -v`, HTTPS egress through the proxy
  (200) and an event log with api, engine, guest and net rows, all on a Cloud Hypervisor template; 30-run numbers in
  `docs/report.md`.

Confinement (Cloud Hypervisor has no jailer; built in `CloudHypervisorEngine`, on by default in the Kolla role):
- Landlock: each clone's config enables it with one rule, the clone's own directory (rw); CH adds its config's
  paths itself and applies the ruleset after mapping the snapshot memory (code:
  `cloud-hypervisor@v54.0:vmm/src/lib.rs:2135-2152`). Measured on the host: with Landlock the VMM refused to open a
  disk outside its directory ("Permission denied (os error 13)"), without it the same hot-add was accepted.
- Per-VM cgroup v2 `sandredu/<sandbox id>` with `cpu.max` = vCPUs and `memory.max` = guest + 128 MiB, entered by the
  child before exec, removed on destroy.
- Unprivileged: `setpriv` to uid/gid 42500 (the jailer's) plus /dev/kvm's group, no capabilities, no_new_privs; the
  sandbox TAP belongs to 42500; shared snapshot files stay root-owned and only group-readable (0640 root:42500), so
  a VMM cannot change what later clones start from; the state directories are 0750 root:42500.
- Measured in the VM (RUNLOG 03:16 to 03:26): VMM uid 42500, CapEff 0, CapBnd 0, NoNewPrivs 1, Seccomp 2,
  cpu.max "100000 100000", memory.max 671088640, `node -v` works, cgroup gone after destroy; a 0666 file outside the
  sandbox directory was refused by Landlock; create to first command 40.6 ms median confined against 38.0 ms
  unconfined (100 runs each).
- Not a chroot: Landlock limits file access instead. The VMM still sees the container's mount namespace (paths it
  cannot open).
- With a network, the Landlock rules also allow `/dev/net/tun` (rw) and `/sys/devices/virtual/net` (r): CH v54
  adds no rule for net devices, and with `vm.create` the ruleset is in force before `vm.boot` opens the TAP (code:
  `cloud-hypervisor@v54.0:net_util/src/open_tap.rs:43-48`; measured failure without them, RUNLOG 05:38).

Template builds (issue #4, measured in the VM at 06:54): a build boots a member-supplied image, so it is confined
like a clone. Cloud Hypervisor builds run as uid 42500 without capabilities, with Landlock, in a build directory
handed to that uid only for the build and returned to root:42500 afterwards (snapshot files 0640, nothing left
owned by the uid). Firecracker builds run under the jailer (`/firecracker --id tpl-...` as uid 42500); rootfs,
kernel and scratch are linked into the jail and the snapshot is moved out, then the jail is removed. Builds get no
cgroup limits: they run in the agent, whose cgroup cannot enable controllers (the vmm's can).

## QEMU, for hosts without KVM (implemented: `sandredu/engines/qemu.py`)

Software emulation (TCG), so sandredu runs where there is no `/dev/kvm`: VMs without nested virtualization
(VirtualBox, many cloud VMs) and test machines (decision D9). QEMU 8.2.2 from Ubuntu's packages: `qemu-system-x86` in the agent's image (the version and sha256 the test
VM's image got: `docs/measurements/vm_qemu_tcg_agent-packages-new-sha256.txt`).

| Interface | QEMU | Fit |
|---|---|---|
| `capabilities()` | `snapshot_restore=False`, `fork=False`, `pause=True`, `network=True`, `guest_channel="vsock"`, at most 4 vCPUs and 8192 MiB | declared as they are; what follows from them is under "What it does not do" |
| `build_snapshot` | a validation boot of the template with its warm-up commands, then `snapshot.json` with the template's files (rootfs, kernel, scratch) and boot arguments | no memory: the "snapshot" records what to boot |
| `restore` | a boot: the clone's files linked or sparse-copied into its directory, QEMU started, the guest agent awaited | a boot instead of a restore |
| `pause`/`resume` | QMP `stop`/`cont` | direct: a warm VM is booted ahead of time and paused, a claim resumes it |
| `resize_disk` | QMP `block_resize` on the scratch drive | direct; the guest sees the new size (functional test) |
| `destroy` | the process group killed, the cgroup and the directory removed | direct |
| `host_fingerprint()` | `qemu<version>-<accel>`, for example `qemu8.2.2-tcg` | nothing restores from memory, so the CPU model does not matter |

How it runs (code: `QemuEngine.command`, `_start`, `_wait_guest` in `sandredu/engines/qemu.py`):
- Machine `q35` with virtio over PCI, the template's `vmlinux` booted directly, `-accel tcg,tb-size=64`, `-cpu max`,
  `-no-reboot`, a QMP socket in the VM's directory for control. The `microvm` machine crashed the 6.18 guest kernel
  about 0.07 s into boot in 5 of 6 tries, q35 booted 6 of 6 (**measured**, RUNLOG 2026-11-12, D1); `[qemu] machine`
  still allows it.
- The guest channel is the kernel's vhost-vsock (`/dev/vhost-vsock`, module `vhost_vsock`), and it works under TCG
  (**measured**: on this host and in the VM without KVM). Each VM gets a random context id, retried when taken (ids
  are host-wide); `GuestClient` takes `vsock:<cid>` addresses (AF_VSOCK, no hybrid handshake).
- Why every VM boots: under TCG a saved state restored in 3.85 s against boots of 1.2 to 3.2 s (**measured** on this
  host, RUNLOG 2026-11-12, D1).
- `[qemu] accel = kvm` (or `auto`: KVM when `/dev/kvm` opens, TCG otherwise) runs the same engine with KVM and
  `-cpu host` (**measured** on this host: `tests/functional/test_qemu_engine.py::test_accel_kvm_where_there_is_kvm`,
  the guest sees the host's CPU). The Kolla precheck then requires `/dev/kvm`.

Confinement (on by default in the Kolla role, `[qemu] cgroup_limits` and `unprivileged`):
- seccomp: `-sandbox on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny`.
- Unprivileged: `setpriv` to uid/gid 42500 (the jailer's) plus the groups of `/dev/vhost-vsock` and `/dev/kvm` (where they exist), no
  capabilities, no_new_privs; the sandbox TAP belongs to 42500.
- A cgroup v2 per VM: `cpu.max` = vCPUs, `memory.max` = guest + `memory_overhead_mb` (256) + the translation cache
  (64 MiB). QEMU runs in the sandbox's network namespace, like the other engines.
- **Measured** in the VM without KVM (`docs/measurements/vm_qemu_tcg_confinement.txt`): uid 42500, CapEff and CapBnd
  0, NoNewPrivs 1, Seccomp 2, memory.max 872415232, cpu.max "100000 100000".
- No Landlock and no chroot: QEMU sees the container's files, limited by its uid and the seccomp filter. That is
  less than Cloud Hypervisor's Landlock (**inferred**: a QEMU escape could read files the uid can read in the
  container; a Landlock or chroot wrapper would settle it).

What it does not do, and what the API answers (code: `API.template_create`, `API.sandbox_action`,
`AgentManager._start_vm`):
- Fork and user snapshots (decision D14): Firecracker only (`FirecrackerEngine.snapshot`, written inside the
  jail and moved out); Cloud Hypervisor and QEMU answer 409.
- A template above 4 vCPUs or 8192 MiB: 400 at template create, from the declared capabilities.
- A template on an engine no host runs: 400 at template create. A plan for an engine a host stopped running before
  its next report fails with NoValidHost naming the engine (it was a bare `KeyError`, **measured** in the VM).
- Warm sets work differently: a warm VM is a booted, paused VM holding its own memory, about 278 MiB resident for a
  512 MiB guest (**measured**, paused), where Firecracker and Cloud Hypervisor clones share their snapshot's page
  cache. Size `warm_per_template` and `max_sandboxes` with that.
- The same as the other engines: the egress proxy, rules, event log, data path and files, since they live in the
  owner process and the sandbox namespace (**measured** end to end, below).

**Measured** in the test VM with nested virtualization off (no svm, no `/dev/kvm`; RUNLOG 2026-11-12, D2), and
Firecracker with KVM in the same VM on the same code, rootfs and kernel the same day:

| Path, median (p95) | QEMU, TCG, no KVM | Firecracker, KVM |
|---|---|---|
| Warm create + first command (`node -v`), quiet host, 20 runs | 168.3 ms (215.4) | 60.8 ms (233.2) |
| of which the create (the claim) / `node -v` | 30.5 / 136.3 ms | 31.8 / 29.1 ms |
| Cold create + first command, 5 runs | 2791.1 ms (3039.4) | 433.6 ms (588.1) |
| A template's first create (builds it) | 5051.4 ms | 3033.7 ms |
| Exec `true` on a running sandbox, 100 runs | 36.75 ms (103.81) | 9.3 ms (16.84) |
| of which the command in the guest | 29.41 ms | 1.77 ms |
| End to end (`tools/check_engine_e2e.py`) | ok | ok |

Files: `docs/measurements/vm_qemu_tcg_*` (`qemu_20_settled`, `fc_20_settled`, `cold_5`, `fc_cold_5`, `exec_qemu`,
`exec_fc`, `e2e`, `fc_e2e`). The claim costs the same on both; whatever the guest computes is emulated, so commands
are slower and a cold create is a boot under emulation.

## Kernelless (Hyperlight style) (checked against the interface, not implemented)

Hyperlight is a library: "No kernel or OS in the VM. Guests are regular ELF binaries written in `no_std` Rust or C",
"Host and guest communicate through typed function calls" (`hyperlight@main:README.md:12-15`). API:
`MultiUseSandbox::snapshot()`/`restore()` and `call()` (`src/hyperlight_host/src/sandbox/initialized.rs:440,706,928`),
`UninitializedSandbox::evolve()` (`uninitialized.rs:199`).

| Interface | Kernelless | Fit |
|---|---|---|
| `capabilities()` | `GuestKind.FUNCTION`, `guest_channel="function-call"`, `network=False`, `pause` trivial | specified, not built: today the API checks only that some host offers the template's engine and that its size is within `max_vcpus` and `max_memory_mb` (`template_create`, `sandredu/api/app.py`); refusing exec, files and network by capability would come with this engine |
| `build_snapshot` | load the guest binary, `evolve()`, run init function, `snapshot()` | direct (the snapshot lives in the owner process's memory or a file) |
| `restore`/`resume` | `restore(snapshot)` then `call()` | direct; restore is microseconds per Hyperlight's README (vendor claim) |
| exec | `call(function, args)` | maps `exec` to a function call (argv[0] = function name) |
| owner process | Hyperlight runs in-process, so the owner process IS the VMM | fits P2 exactly; needs the owner process in Rust (or Python bindings) |

Gap: the owner process is Python today; a Hyperlight engine needs a Rust shim (the "Rust where measurement shows the
need" line in P3 becomes "Rust where the engine is a library").

## Unikernel (Unikraft style)

A unikernel image boots on Firecracker or Cloud Hypervisor, so it is a template of an existing engine with
`GuestKind.UNIKERNEL` (exec = the image's entry point, no shell, maybe no vsock agent). No new engine class needed
(inferred from Unikraft's support for both VMMs; not checked in code in this run).

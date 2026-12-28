# Engine plugins

An engine is the part of sandredu that runs sandboxes on one kind of VMM or sandbox runtime. Three engines work
today: Firecracker (`sandredu/engines/firecracker.py`), Cloud Hypervisor (`sandredu/engines/cloud_hypervisor.py`) and
QEMU (`sandredu/engines/qemu.py`, software emulation for hosts without KVM; it boots every VM instead of restoring a
snapshot, an example of an engine without `snapshot_restore`). A fourth, `kernelless`
(`sandredu/engines/kernelless.py`), is a stub that only declares its capabilities. This guide is for adding another
engine.

Read `sandredu/engines/base.py` first (190 lines, the whole interface), then one real engine from top to bottom.
`docs/engines.md` has the design notes, the API mapping of each engine and measured comparisons.

How claims are labelled. A plain statement is **code**: read in this repository and cited as `path: function` or
`path:line` (line numbers as of 2026-11-07; function names are the stable reference). **measured** marks a result
that was run, with where it is recorded. **inferred** marks reasoning not yet checked, with what would settle it.

## 1. What an engine is responsible for

An engine "turns a template into restorable state, and that state into running sandboxes"
(`sandredu/engines/base.py`, module docstring). In practice it:

- starts and stops one VMM process per sandbox, confined as far as the VMM allows;
- builds a template snapshot once per shape and host: cold boot, wait for the guest agent, run the warm-up, take the
  snapshot, write `snapshot.json` (`build_snapshot`);
- gives each clone private files that share the snapshot safely, and restores the VM from them (`restore`);
- pauses and resumes vCPUs (`pause`, `resume`), snapshots a running VM if it can (`snapshot`), stops a VM and removes
  its files (`destroy`);
- exposes the host end of the guest channel as a Unix socket path (`VMHandle.guest_socket`);
- names the hosts that can share its snapshots (`host_fingerprint`) and declares what it supports (`capabilities`);
- removes its own leftovers outside the sandbox directory, such as jails and cgroups (`garbage_collect`).

Everything above the engine is the same for every engine (`base.py`, module docstring; decision D2 in
`docs/decisions.md`). These are not the engine's job:

| Not the engine's job | Done by |
|---|---|
| Network namespace, TAP, OVS and Neutron port, NAT, MTU | `sandredu/agent/network.py: NetworkManager.prepare` per sandbox, `NetworkManager.template_netns` for template builds. The engine only starts the VMM inside the namespace it is given and attaches `tap0`. The owner process sets the guest MTU (`sandredu/shim/core.py: Shim.start`). |
| Egress proxy | the owner process (`sandredu/shim/egress.py`, started in `Shim.start`) |
| Event log | the owner process (`sandredu/shim/eventlog.py`). The engine writes no events. Its restore timings (`handle.meta["timings"]`) are logged in `vm.restored` as `engine_timings` (`Shim.start`); an exception from `restore` is logged as `vm.start_failed` (`sandredu/cmd/shim.py: main`). |
| Rules | the owner process (`sandredu/shim/rules.py`). A rule that kills or pauses a sandbox calls `destroy` or `pause` through `Shim`. |
| Placement and scheduling | `sandredu/placement/client.py: report_host` turns engine names and fingerprints into traits; `sandredu/scheduler/scheduler.py` and the seam (`sandredu/seam/`) choose hosts, sizes and warm counts. |
| Claim, exec, files | the owner process over the guest channel (`sandredu/guest_client.py`). The claim sets the guest's clock, entropy, hostname and environment (`GuestClient.claim`). |
| Template files | `sandredu/agent/templates.py: TemplateStore.files` (kernel and rootfs from Glance, an empty scratch disk). |
| The guest agent | `guest/` (`sandredu-guest`), shared by every Linux engine. |

## 2. Where the engine is called

Engine instances live in two kinds of process.

- **The agent** (`sandredu-agent`, one per host) builds one instance per name in `[agent] engines` when it starts:
  `load_engine(n, **engine_options(n))` in `sandredu/agent/manager.py: AgentManager.__init__`.
- **The owner process** (`sandredu-shim`, one per sandbox) builds its own instance. `sandredu/agent/shims.py:
  ShimSupervisor.start` writes `<state_path>/sandboxes/<sandbox id>.shim.json` with the engine name and options;
  `sandredu/cmd/shim.py: main` loads the engine and the snapshot (`base.load_snapshot`) from that file and runs
  `Shim.start`. With `[agent] shim_mode = inline` (tests only) the owner logic runs inside the agent, on the agent's
  instances.

| Method | Called from | When | Critical path |
|---|---|---|---|
| `host_fingerprint()` | agent: `TemplateStore.snapshot`, `AgentManager.fingerprints` | every sandbox start, every report | no |
| `build_snapshot()` | agent: `TemplateStore.snapshot` | first start of a shape (template, vCPUs, memory, network) on a host | no |
| `restore()` | owner: `Shim.start` | warm fill, or a cold create when no warm VM fits (`AgentManager.build_sandbox`) | cold create only |
| `pause()` | owner: `Shim.start` (warm VMs), `Shim.pause` (API or rule), `Shim._idle_loop` (idle pause) | end of a warm fill, on request | no |
| `resume()` | owner: `Shim.claim`, `Shim.resume`, `Shim._wake` | the claim | yes: the only engine call on the warm path |
| `snapshot()` | owner: `Shim.take_snapshot` | a user snapshot or the action `fork` (decision D14) | no |
| `suspend_snapshot()`, `stop()` | owner: `Shim.suspend` | the action `suspend` (decision D14, item 4) | no |
| `restore_suspended()` | owner: `Shim.resume` (`_wake_from_disk`) | `resume`, or an exec or a file call, on a suspended sandbox | the wake: the first call after a suspend waits for it |
| `destroy()` | owner: `Shim.destroy` | delete, a rule's `kill`, SIGTERM | no |
| `stats()` | owner: `Shim.status` | status calls | no |
| `garbage_collect()` | agent: `AgentManager.startup`, `AgentManager.report` (through `_gc_engines`) | at start, then at most every 600 s | no |
| `capabilities()` | `tests/unit/test_engines.py` only | never at run time (section 9) | no |

## 3. The data types

All are in `sandredu/engines/base.py`.

**`TemplateArtifacts`** (`:52-64`), the input of `build_snapshot`. `TemplateStore.files` fills it and
`TemplateStore.snapshot` sets the shape.

- `name`: the template's name.
- `kernel`, `rootfs`: local files, one directory per Glance image (`<state_path>/images/<kernel image id>/vmlinux`,
  `<state_path>/images/<rootfs image id>/rootfs.ext4`), or files in the template's `local_path`.
- `scratch`: a pre-formatted empty ext4 disk shared by every Glance template
  (`<state_path>/images/scratch-4096M.ext4`, `TemplateStore._scratch`). Copy it. Never write it.
- `boot_args`: the kernel command line. The API default is
  `console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet`
  (`sandredu/api/app.py: API.template_create`).
- `vcpus`, `memory_mb`, `network`: the shape to build. `network` attaches a NIC at template boot, because it "cannot
  be hot-added later" (`:63`).
- `extra`: holds `netns` when `network` is true, a throwaway namespace with only `tap0`
  (`NetworkManager.template_netns`).

`kernel`, `rootfs` and `scratch` are `Optional` for engines without a Linux guest. Both VM engines assert them.

**`Snapshot`** (`:67-82`): a restorable state. `directory` holds the files, `files` maps a role to a file name inside
it, and `path(role)` joins the two. Roles are private to the engine. `host_fingerprint`, `vcpus`, `memory_mb` and
`network` describe what was snapshotted; `meta` is free-form. Section 6 has the on-disk form.

**`VMSpec`** (`:85-93`), the per-sandbox input of `restore`, built by `Shim.start`:

- `sandbox_id`: a UUID string (`sandredu/conductor/manager.py`).
- `workdir`: `<state_path>/sandboxes/<sandbox id>`. It exists already and also holds the owner process's
  `events.jsonl` and `shim.sock`. Do not use those names.
- `netns`, `tap_name`: the sandbox's namespace (`sbx-<11 hex digits>`) and TAP (always `tap0`), or `None` without a
  network.
- `cgroup`: never set by a caller and read by neither engine. Engines name their own cgroups (section 10).

**`VMHandle`** (`:96-124`): the engine's runtime state of one VM. `restore` returns it; every later call gets it.

- `engine`, `sandbox_id`.
- `workdir`: where the VM's files are; `destroy` removes it. Usually `spec.workdir`; under the Firecracker jailer it
  is the jail root (`FirecrackerEngine.vm_dir`).
- `pid`: the VMM's own pid. The owner process reads `/proc/<pid>/stat` to tell an idle VM from a busy one
  (`Shim._vm_cpu_seconds`). If you wrap the VMM, make each wrapper exec the next command (the cgroup wrapper in
  `CloudHypervisorEngine._spawn` ends in `exec "$@"`).
- `api_socket`: the VMM's control socket, if it has one.
- `guest_socket`: the host end of the guest channel (section 8). Required: `Shim._new_guest` asserts it.
- `state`: `running` or `paused` after `restore`. `pause`, `resume`, `destroy` and `stop` (`stopped`) keep it current.
- `meta`: free-form. Both engines put restore timings in `timings`, and the `subprocess.Popen` in `_proc` so that
  `destroy` can kill and reap it.

`to_dict` and `from_dict` exist "so a restarted shim can re-attach" (`:98`). Nothing calls them yet. `to_dict()`
leaves out `meta` keys that start with `_`, which hold live objects such as the `Popen` both engines keep in
`meta["_proc"]`; the handle itself keeps them (`:109-116`, unit test
`tests/unit/test_engines.py: test_vmhandle_to_dict_skips_live_objects`). Put any live object of your own under a key
that starts with `_`.

**`EngineError`** and **`Unsupported`** (`:138-143`): raise `EngineError` when the engine fails, and `Unsupported` (a
subclass) for an operation it cannot do.

**`load_snapshot(directory)`** (`:127-135`) reads `directory/snapshot.json`. Both engines also expose it as
`load_snapshot = staticmethod(base.load_snapshot)`, which `tools/fc_host_bench.py` uses.

## 4. The methods

The shape of an engine:

```python
from sandredu.engines import base


class ExampleEngine(base.Engine):
    name = "example"   # entry point name, [agent] engines entry, template "engine" field

    def __init__(self, example_bin: str = "example-vmm", api_timeout: float = 10.0,
                 boot_timeout: float = 60.0):
        ...            # store the options; no I/O, no CONF

    def capabilities(self) -> base.Capabilities: ...
    def host_fingerprint(self) -> str: ...
    def build_snapshot(self, template, directory, warmup=None) -> base.Snapshot: ...
    def restore(self, snapshot, spec, resume=True) -> base.VMHandle: ...
    def pause(self, handle) -> None: ...
    def resume(self, handle) -> None: ...
    def destroy(self, handle) -> None: ...
    # optional: snapshot(handle, directory), stats(handle), garbage_collect(live_ids)
```

### Constructor and `name`

`load_engine(name, **options)` calls the class with the options of your config group (section 12).

- It must work with no arguments: `tests/unit/test_engines.py` loads every engine with `load_engine(name)`.
- Do no work that can fail. Both engines run `<vmm> --version` only on first use, in `version()`, and cache it.
- Do not read `CONF`. The owner process never loads `sandredu.conf`; its engine gets options only from the JSON file
  (`sandredu/cmd/shim.py: main`). No engine module imports `CONF`.
- `name` is the entry point name (the unit test asserts it). It is stored in `Snapshot.engine` and `VMHandle.engine`,
  matched against `[agent] engines` and the template's `engine` field, and turned into a Placement trait by
  `sandredu/placement/client.py: engine_trait`. That function upper-cases the name and replaces `-` with `_`, nothing
  else. Use lower-case letters, digits and `-`.

### `capabilities()`

Return a static `Capabilities` for this engine on this host. See section 9.

### `host_fingerprint()`

Return the string that names hosts whose snapshots are interchangeable. It must be the same in every process on the
host, cheap, and must never raise where the engine is enabled. See section 11.

### `build_snapshot(template, directory, warmup=None)`

"Cold-boot the template once, wait for the guest agent, run `warmup(guest)` and snapshot it" (`base.py:163-168`).

Inputs:

- `template`: section 3.
- `directory`: `<state_path>/snapshots/<key>.building`, which does not exist yet. `TemplateStore.snapshot` renames it
  to `<key>` after you return, so nothing in it may depend on its path (section 6).
- `warmup`: `None`, or a callable that takes a connected `GuestClient` and runs the template's warm-up commands. It
  raises `EngineError` when one exits non-zero (`TemplateStore.snapshot`).

What both engines do, in this order:

1. Create `directory`. Hardlink the rootfs into it and sparse-copy the scratch disk (`_link_or_copy` and
   `_sparse_copy` in `firecracker.py`).
2. Start the VMM inside `template.extra.get("netns")`, with its files in `directory`.
3. Configure the VM:
   - kernel and `boot_args`; with `template.network`, append `ip=169.254.0.2::169.254.0.1:255.255.255.252::eth0:off`
     (from `GUEST_NET` in `firecracker.py`);
   - the rootfs first and read-only, the scratch disk second and writable. The guest agent mounts `/dev/vda` as the
     read-only lower layer and `/dev/vdb` as the writable upper layer of an overlay root
     (`guest/src/main.rs: setup_overlay_root`);
   - vsock with guest CID 3 and its Unix socket in `directory`;
   - an entropy device (Firecracker `/entropy`, Cloud Hypervisor `rng`);
   - with `template.network`, one NIC on `tap0` with MAC `06:00:a9:fe:00:02`. The guest must see it as `eth0`: the
     `ip=` argument names it, and the owner process writes `/sys/class/net/eth0/mtu` (`Shim.start`).
4. Boot. Then `GuestClient(<vsock socket>).connect(deadline_s=boot_timeout)`, `ping()`, `warmup(guest)` if given,
   `exec(["sync"])` and `close()`. Close it before the snapshot: vsock connections do not survive one (`Shim.fork`).
5. Pause, write the snapshot into `directory`, and make the shared files readable for the clones' VMM user
   (section 7).
6. In a `finally`: kill the VMM and delete its API and vsock sockets.
7. Write `snapshot.json` last and return the `Snapshot`.

Output: `TemplateStore.snapshot` drops the returned object and reloads `snapshot.json` from the renamed directory.
Everything `restore` needs must be in that file or that directory. Both engines keep the guest's ping reply, timings,
the VMM version and `built_at` in `meta`.

Errors: let the `EngineError` from `warmup` through, and raise `EngineError` for VMM failures. The `finally` is the
only process cleanup. A failed build's directory is removed by the next attempt, or by `TemplateStore.prune` once it
is older than `[agent] template_gc_min_age_s`.

Threads: only one build per snapshot key runs at a time (`TemplateStore._lock`), but builds of different shapes can
run at once on the agent's single instance. Keep per-build state in local variables.

Template builds run unconfined in both engines (`FirecrackerEngine.build_snapshot` spawns with `jailed=False`,
`CloudHypervisorEngine.build_snapshot` with `confine=False`).

### `restore(snapshot, spec, resume=True)`

"Create a VM from a snapshot" (`base.py:170-172`). `Shim.start` always passes `resume=True`. It then connects to the
guest, sets the MTU, runs the prefault command and, for a warm VM, calls `pause`.

What it must do:

1. Make the clone's private files (section 7). Both engines have a `prepare_workdir(snapshot, spec)` helper for this,
   which is easy to unit-test.
2. Start the VMM in a new session (`start_new_session=True`, so `os.killpg` stops it and its children), inside
   `spec.netns` when that is set.
3. Wait for its API with a deadline (`api_timeout`, 10 s in both), and fail early if the process exits (`_wait_api`
   in both).
4. Load the snapshot so that disks and the guest socket resolve inside the clone's directory, and the NIC uses
   `spec.tap_name`. Sandbox and template namespaces both name the TAP `tap0`, so a NIC config stored in the snapshot
   works unchanged (comment in `CloudHypervisorEngine.build_snapshot`). Firecracker still passes
   `network_overrides`.
5. Return a `VMHandle` (section 3). `Shim.start` connects to `guest_socket` right away and retries for 10 s
   (`Shim._new_guest`).

Errors: if `restore` raises, the owner process has no handle, so `Shim.destroy` cannot call your `destroy` (it checks
`self.handle is not None`). Kill what you started, and remove what you created outside `spec.workdir`, before you
raise. Both engines do this on every failure path (section 16).

Extra arguments: `FirecrackerEngine.restore` also takes `prepared` (skip `prepare_workdir`) and `connect_guest`
(unused). `CloudHypervisorEngine.restore` takes `prepared` and ignores it. The owner process passes neither.

Guest clock: Firecracker asks the VMM to advance the guest clock on load (`clock_realtime`). Where the host cannot, it
falls back without it and records that in a `clock_realtime` file in the snapshot directory, for every owner process.
An engine does not have to do this: the guest `claim` carries the host time (`GuestClient.claim`), and `Shim.resume`
and `Shim._wake` send `set_time` after a resume.

### `pause(handle)` and `resume(handle)`

"Stop the vCPUs; memory stays" and "Start the vCPUs again" (`base.py:174-180`). Set `handle.state` to `paused` or
`running`. Use one VMM call each: Firecracker `PATCH /vm` with `Paused` or `Resumed`, Cloud Hypervisor
`PUT /api/v1/vm.pause` or `vm.resume`. `resume` is the claim, the only engine call on the warm path
(`docs/engines.md`), so do no guest traffic and no file work in it. A paused VM does not answer on the guest channel.
The owner process pauses only a running VM and resumes only a paused one (`Shim.pause` and `Shim.resume` raise
`InvalidState` otherwise). VMM API errors propagate (`APIError` from `sandredu/engines/uds_http.py`).

**measured** reference (bare host, 30 runs, `docs/measurements/firecracker_host_bench-20261107T022500Z.json` and
`cloud-hypervisor_host_bench-20261107T022504Z.json`): resume, guest claim and a first `node -v` take 14.5 ms
(Firecracker) and 16.4 ms (Cloud Hypervisor) median.

### `snapshot(handle, directory)` (optional)

A running or paused sandbox's state as a snapshot (decision D14: user snapshots and fork). The default raises
`Unsupported`; an engine that implements it sets the class attribute `snapshots = True` (`engines.can_snapshot`).
`Shim.take_snapshot` closes its pooled guest connections first and passes `<state_path>/user-snapshots/<id>`.
`FirecrackerEngine.snapshot` pauses the VM if it runs, writes a full snapshot (under the jailer inside the jail, then
moved out), links the rootfs, copies the scratch disk, writes a complete `snapshot.json` with the VM's size now, and
resumes the VM if it was running.

### `suspend_snapshot(handle, directory)`, `stop(handle)`, `restore_suspended(snapshot, spec)` (optional)

Suspend to disk (decision D14, item 4), for engines with `snapshots`. `suspend_snapshot` writes the VM's state for a
suspend and leaves the VM paused (default: `snapshot(..., resume=False)`); the snapshot is used once, so an engine may
move its disks into it rather than copy them, but it must put them back when it raises, so the VM can go on.
`stop` ends the VM and removes what only it used, never the owner process's directory, where the suspend snapshot
and the owner's control socket and event log are (default: `destroy`, right for an engine whose `destroy` keeps that
directory; Firecracker without the jailer keeps its VM's files in it and so overrides it). `restore_suspended` starts
the VM again from that snapshot, running (default: `restore(..., resume=True)`); when it raises, the VM must not have
run, so the snapshot can be tried again; once it returns, the owner process deletes the snapshot.
`FirecrackerEngine` moves the scratch disk out for the suspend and links it back for the wake: a rename and a link,
never a copy of a disk of gigabytes.

### `destroy(handle)`

"Stop the VM and remove its private files" (`base.py:186-188`). `Shim.destroy` calls it under the owner's lock,
after it has moved `events.jsonl` out of the workdir. Both engines:

- send SIGKILL to the process group and reap the `Popen` (`_kill`), or `os.killpg(handle.pid, ...)` when `_proc` is
  missing;
- set `state` to `stopped`;
- `shutil.rmtree(handle.workdir, ignore_errors=True)`;
- remove the VM's cgroup or jail.

It must not raise when the process or the files are already gone. Without the jailer, `handle.workdir` is the sandbox
directory itself, so this also removes the owner process's control socket.

### `stats(handle)` (optional)

The default returns `{}`. Both engines return `state` plus `VmRSS`, `RssAnon` and `RssFile` from
`/proc/<pid>/status`, or `state: gone`. `Shim.status` calls it without the owner's lock, at any time. Keep it read
only, with no VMM API call.

### `garbage_collect(live_ids)` (optional)

"Remove what VMs that no longer exist left behind outside their sandbox directory" (`base.py:151-153`). The default
returns 0. The agent calls it:

- at start, with the sandboxes whose owner process answered (`AgentManager.startup`);
- from `AgentManager.report`, at most every 600 s, with the sandboxes that have a control socket. This call is
  skipped when `[agent] events_retention_hours` is 0.

Return how many items you removed. Exceptions are logged (`AgentManager._gc_engines`). Never remove something that is
being set up right now: Firecracker skips jails younger than `min_age_s` (300 s). The method exists because an owner
process that dies with its container never runs `destroy`: **measured** in the VM, 77 jails for 7 live sandboxes,
17 GB (RUNLOG 04:14, quoted in `FirecrackerEngine.garbage_collect`). Leave `<state_path>/sandboxes/<id>` alone; the
agent removes it (`ShimSupervisor.destroy`, `ShimSupervisor.prune`).

### `attach_volume(handle, slot, device_path)`, `detach_volume(handle, slot)`, `layout()` (optional)

Cinder volumes ([../volumes.md](../volumes.md)): `capabilities().volumes` says how many slots a VM has, `attach_volume`
gives the running VM a host block device in a slot and returns the guest's device name, `detach_volume` takes it out
again after the guest unmounted it. `layout()` names what a snapshot holds beyond the template and the fingerprint
(Firecracker: `vol2` with two slots), so a snapshot without slots is never used where they are needed. The defaults:
no volumes, an empty layout.

### `host_problems()` (optional)

What this host lacks for the engine as configured: its binaries, devices, cgroup v2 when its limits are on. Return
sentences an operator can act on; the agent logs each as CRITICAL and refuses to start before it serves anything
(`sandredu/agent/hostcheck.py`). The default returns an empty list. `base.binary_problem` and `base.device_problem`
help, and `cgroups.v2_problem()` says whether per-VM limits can work. Check what is configured, not what might be
used: the qemu engine asks for `/dev/kvm` only with `accel = kvm` (`QemuEngine.host_problems`).

## 5. Rules for every method

### Errors

- Raise `EngineError` with a message an operator can act on. When the VMM exits before its API is up, Firecracker
  adds the tail of `firecracker.log` (`FirecrackerEngine._wait_api`). Do the same: send the VMM's stdout and stderr
  to a log file in its directory, as both engines do (`firecracker.log`, `cloud-hypervisor.log`).
- Raise `Unsupported` for what the engine cannot do (`kernelless.py` does this for every method it lacks).
- What callers see: the owner process's control socket returns any exception other than `Denied`, `InvalidState` and
  `GuestError` as `{"ok": false, "code": "internal", "error": "<Type>: <message>"}`
  (`sandredu/shim/server.py: _Handler.handle`). A failed start logs `vm.start_failed`, and the owner process exits
  with 1 (`sandredu/cmd/shim.py: main`).
- `build_snapshot` and `restore` clean up after themselves on failure (section 4).

### Threads

- The agent's instance is shared by RPC threads, one thread per warm fill (`AgentManager.fill_warm`) and the report
  thread. `host_fingerprint`, `build_snapshot` and `garbage_collect` can run at the same time. With
  `shim_mode = inline` the same instance also restores, pauses, resumes and destroys every sandbox.
- An owner process's instance serves one sandbox. `restore`, `pause`, `resume`, `snapshot` and `destroy` run under
  `Shim._lock` (an `RLock`), called from control socket threads (`ShimServer` is a threading server), the idle-pause
  thread and rule threads. `stats` runs without that lock.
- Caches are fine (Firecracker caches `_version` and `_clock_realtime`). Anything that several owner processes must
  agree on goes in a file (the `clock_realtime` marker).

### Paths and Unix socket length

A Unix socket path (`sun_path`) holds 108 bytes. sandredu's own sockets go through `sandredu/common/uds.py`, which
connects and binds through `/proc/self/fd/<directory fd>/<name>` once a path reaches 100 bytes (`_short`). That
covers sandredu's side of the VMM API (`UnixHTTPClient`), of the guest channel (`GuestClient`) and the owner process's
control socket.

It does not cover the sockets the VMM binds itself. Its API socket and the hybrid vsock socket get the exact path you
pass. Keep them short:

- Use short names: `fc.sock`, `ch.sock`, `v.sock`.
- Pass a relative path when the VMM accepts one. Firecracker gets `--api-sock fc.sock` with its working directory set
  to the workdir, and `uds_path: v.sock` at template boot. In a chroot the paths are `/fc.sock` and `/v.sock`.
- The absolute paths left are `<workdir>/<name>`: Firecracker's `vsock_override` on restore without the jailer, and
  Cloud Hypervisor's `--api-socket path=` and vsock socket. With a 36-character sandbox id,
  `<state_path>/sandboxes/<id>/ch.sock` is `len(state_path) + 55` bytes. The default `/var/lib/sandredu` gives 72.
- During `build_snapshot` the sockets are in `<state_path>/snapshots/<key>.building/`. `TemplateStore.snapshot_key`
  keeps keys short for this reason (its docstring).
- In tests, pytest's `tmp_path` is too deep. `tests/conftest.py` points `state_path` at
  `tempfile.mkdtemp(prefix="sr-")` (comment there), and the functional tests use `tempfile.mkdtemp(prefix="sr-fc-")`
  and similar.

## 6. The snapshot directory and `snapshot.json`

```
<state_path>/snapshots/<key>/   key: <template id, 8 chars>-<vcpus>c<memory>m-<n|x>-<10 hex> (TemplateStore.snapshot_key)
    snapshot.json               the index; written by the engine, last
    ...                         the engine's files, named in "files"
    template_id                 written by TemplateStore.snapshot after the build
    last_used                   written by TemplateStore._touch on every use
```

| | Firecracker | Cloud Hypervisor |
|---|---|---|
| VM state | `vmstate` (role `vmstate`) | `snap/` (role `snapdir`): `config.json`, `state.json`, `memory-ranges` |
| Guest memory | `mem` (role `memory`) | `snap/memory-ranges` |
| Rootfs | `rootfs.ext4`, a hardlink to the image (role `rootfs`) | same |
| Scratch disk as at snapshot time | `scratch.ext4` (role `scratch`) | same |
| Other | `firecracker.log`; `clock_realtime`, written later by `restore` | `serial.log`, `cloud-hypervisor.log` |

The keys of `snapshot.json` (`base.load_snapshot` needs all of them except `meta`):

| Key | Content | Rule |
|---|---|---|
| `id` | both engines: `<template name>@<host fingerprint>` | shown in the event log (`shim.start`) |
| `engine` | your `name` | |
| `files` | role to file name | names relative to the directory |
| `host_fingerprint` | `host_fingerprint()` at build time | must equal the current value, or `TemplateStore.prune` deletes the snapshot once unused |
| `vcpus`, `memory_mb` | the shape | used for limits on restore |
| `network` | whether a NIC was attached at build | |
| `meta` | free-form, written with `json.dumps(..., default=str)` | Cloud Hypervisor keeps `built_in` here |

The file does not store its directory: `load_snapshot` uses wherever the file is. That is what lets the agent build
in `<key>.building` and rename. It also means the engine's own files must not hold the build path:

- Firecracker configures drives and the vsock socket with relative paths at template boot. They stay relative in
  `vmstate` and resolve against each clone's working directory (`firecracker.py`, module docstring, "Paths"). The
  state and memory files are passed at load time from `snapshot.path(...)`, which is the current location.
- Cloud Hypervisor's `config.json` holds absolute paths. The engine resolves `directory` and records it as
  `meta["built_in"]`. Each clone's `prepare_workdir` replaces that prefix with the clone's directory in its private
  `config.json` (`_rewrite_paths`).

Never name your own files `snapshot.json`, `template_id` or `last_used`. `TemplateStore.snapshot` treats a directory
that has `snapshot.json` as built.

## 7. How clones share snapshot files

Many clones start from one snapshot. They should share one copy of the read-only data in the host page cache, and no
clone may change what later clones start from.

| File | What a clone gets | Why it is safe |
|---|---|---|
| Rootfs | a hardlink (`_link_or_copy`: `os.link`, or a copy as the scratch disk's when linking fails) | attached read-only (Firecracker `is_read_only`, Cloud Hypervisor `readonly`); the guest writes to an overlay on the scratch disk |
| Scratch disk | a private copy of the snapshot's `scratch.ext4` (`_sparse_copy`): it shares the snapshot's blocks where the filesystem can (`base.share_blocks`, docs/admin/shared-disks.md), otherwise `cp --sparse=always` | private: either file's later writes go to blocks of its own |
| Memory | Firecracker: the snapshot's `mem` with `mem_backend: File`, "mapped privately, so clones share the host page cache until they write" (module docstring). Cloud Hypervisor: a hardlink to `memory-ranges`, restored with `memory_restore_mode: CopyOnWrite` (the default of `[cloud_hypervisor] memory_restore_mode`) | guest writes go to private pages, never to the file |
| VM state | Firecracker: the snapshot's `vmstate` (a hardlink inside the jail). Cloud Hypervisor: a hardlink to `state.json`, plus a private, rewritten `config.json` | read only |

Rules that follow:

1. No VMM may write a shared file. Firecracker sets `vmstate` and `mem` to 0644 after the build, for jailed non-root
   VMMs, and under the jailer it gives only the jail root and the scratch copy to the jailer uid
   (`FirecrackerEngine.prepare_workdir`). Cloud Hypervisor's `_share_read_only` makes shared files root-owned and
   0640 for the VM group when the VMM runs unprivileged and the agent is root; otherwise it makes sure everyone can
   read them (0644).
2. A hardlink is the same inode. A `chmod` or `chown` on one clone's link changes the snapshot and every other clone.
   Chown only the clone's own files (Cloud Hypervisor: the workdir, `restore/`, `scratch.ext4`, `config.json`).
3. Keep sandbox directories and jails on the same filesystem as `<state_path>/snapshots`. Otherwise `_link_or_copy`
   falls back to copying, and under the jailer that copies the whole memory file for each clone. The defaults
   (`[DEFAULT] state_path = /var/lib/sandredu`, `[firecracker] chroot_base = /var/lib/sandredu/jail`) keep them
   together.
4. The snapshot holds its own hardlink to the rootfs, so it keeps working after the image cache is pruned (comment in
   `TemplateStore.prune`).

`tests/unit/test_engines.py: test_cloud_hypervisor_clone_config_paths_and_landlock` checks the sharing without KVM:
the clone's `memory-ranges` has the same inode as the snapshot's.

## 8. The guest channel

The owner process reaches the guest agent through `sandredu/guest_client.py: GuestClient`, on `handle.guest_socket`,
port 1024 (`Shim._new_guest`). It is the only guest transport the owner process speaks today.

1. Connect to the Unix socket, send `CONNECT 1024\n`, and read one line that starts with `OK ` (at most 64 bytes)
   (`GuestClient.connect`, `GuestClient._readline`).
2. The connection is now a byte stream to the guest's AF_VSOCK listener on port 1024
   (`guest/src/main.rs: vsock_listen`).
3. Frames are a 4-byte big-endian length followed by JSON, at most 16 MiB (`MAX_FRAME`). A request has an `id` and an
   `op`. Responses echo the `id` and carry `ok`. Frames with `id` 0 are events (`GuestClient.request`,
   `GuestClient.stream_events`). The format is shared with `guest/src/proto.rs`.

Firecracker and Cloud Hypervisor both implement this hybrid vsock handshake, so one client serves both
(`guest_client.py`, module docstring). A VMM with the same scheme only needs `guest_socket` set. A VMM with another
transport (no Unix socket on the host, or no vsock) needs a change in `Shim._new_guest`, or a small proxy that serves
this protocol on a Unix socket (inferred: neither exists yet; the first such engine will show which is simpler).

## 9. Capabilities and guest kinds

`Capabilities` (`base.py:31-49`):

| Field | Meaning | Default | Firecracker | Cloud Hypervisor | kernelless | `FakeEngine` |
|---|---|---|---|---|---|---|
| `guest` | guest kind (below) | `LINUX` | `LINUX` | `LINUX` | `FUNCTION` | `LINUX` |
| `snapshot_restore` | can create a VM from a memory snapshot | False | True | True | True | True |
| `fork` | can snapshot a running sandbox and restore copies | False | True | True | True | False |
| `pause` | can pause and resume | False | True | True | True | True |
| `network` | TAP-backed virtio-net | False | True | True | False | False |
| `guest_channel` | `vsock`, `none` or `function-call` | `vsock` | `vsock` | `vsock` | `function-call` | `vsock` |
| `gpu` | GPU passthrough | False | False | True | False | False |
| `confidential` | AMD SEV-SNP or Intel TDX guests | False | False | True | False | False |
| `max_vcpus`, `max_memory_mb` | largest VM | 32, 32768 | 32, 32768 | defaults | defaults | defaults |

Nothing reads `capabilities()` at run time today. The class docstring says "The API checks these before accepting an
operation", and `docs/engines.md` says the API refuses exec, files and network for a function guest. But no code in
`sandredu/` calls `capabilities()` or `as_dict()`; only `tests/unit/test_engines.py` does. So:

- Declare what the engine really does. Cloud Hypervisor declares `fork=True` but has no `snapshot()`. Do not copy
  that.
- Do not count on a capability to keep a call away. Raise `Unsupported` from every method you cannot do.
- `snapshot_restore=False` is meant for engines whose warm set is booted, paused VMs (`base.py`, module docstring).
  But the agent always calls `build_snapshot` and then `restore`. Such an engine would have to record a boot config in
  `build_snapshot` and boot it in `restore` (inferred; the first engine without snapshots will settle it).

Guest kinds (`GuestKind`, `base.py:25-28`):

- `LINUX`: a Linux guest running `sandredu-guest`; exec runs POSIX processes. The owner process assumes this today: it
  runs argv lists, writes `/sys/class/net/eth0/mtu` and streams process events.
- `UNIKERNEL`: one application image; exec maps to its entry point. `docs/engines.md` expects this to be a template of
  an existing VM engine, not a new engine class (marked inferred there).
- `FUNCTION`: kernelless, Hyperlight style; exec maps to a guest function call, and `guest_channel` is
  `function-call`. The library runs in-process, so the owner process itself would host the VM and has to be written
  in Rust (`kernelless.py`, module docstring).

## 10. Confinement

The VMM handles untrusted guest input. Each engine confines it as far as the VMM allows, and each switch is an option.

**Firecracker: the jailer** (`[firecracker] use_jailer`, off by default; Kolla `sandredu_use_jailer`, false by
default). `FirecrackerEngine._spawn` with `jailed=True`:

- chroot at `<chroot_base>/firecracker/<vm id>/root` (`jail_root`). `vm id` is the sandbox id with `_` turned into
  `-`, at most 64 characters;
- runs as `jailer_uid`/`jailer_gid` (42500 by default);
- joins the sandbox namespace (`--netns /var/run/netns/<netns>`);
- with `cgroup_limits` (on by default, used only with the jailer): cgroup v2 `<parent_cgroup>/<vm id>` with `cpu.max`
  set to `<vcpus x 100000> 100000` and `memory.max` set to guest memory plus `memory_overhead_mb`;
- seccomp: Firecracker's default filter (comment in `_spawn`).

Inside the jail, paths are relative to the chroot (`/vmstate`, `/mem`, `/v.sock`, `/fc.sock` in `restore`), and the
snapshot's state and memory files are hardlinked into it (`prepare_workdir`). `destroy` and `garbage_collect` remove
the jail and its cgroup (`_remove_jail`). The jailer refuses a jail it has already populated, so the clock fallback in
`restore` removes and re-prepares the jail before it retries (comment there; measured in the VM per RUNLOG 04:09).

**Cloud Hypervisor: no jailer.** Three switches (`CloudHypervisorEngine.__init__`, docstring), each an option in
`[cloud_hypervisor]`:

- `landlock`: `landlock_enable` with one rule, the clone's own directory (read and write). The VMM adds its config's
  own paths and applies the ruleset after it maps the snapshot memory
  (`cloud-hypervisor@v54.0:vmm/src/lib.rs:2135-2152`, cited in the code). `prepare_workdir` sets it from the engine's
  current option, whatever the snapshot was built with.
- `cgroup_limits`: cgroup v2 `<parent_cgroup>/<sandbox id>` with the same `cpu.max` and `memory.max`. The child
  writes its own pid into `cgroup.procs` and then execs the VMM (`sh -c 'echo $$ > "$0" && exec "$@"'`), so nothing
  it allocates is charged elsewhere. It needs the controllers delegated, "as sandredu_vmm does" (option help).
  `destroy` removes it (`_remove_cgroup`).
- `unprivileged`: `run_as_uid` and `run_as_gid`, which `engine_options` takes from `[firecracker] jailer_uid` and
  `jailer_gid`. The VMM starts through `setpriv` with that uid and gid plus the group of `/dev/kvm`, with no
  inheritable or bounding capabilities, and with no_new_privs.

The Kolla role turns `landlock` and `cgroup_limits` on; `unprivileged` follows `sandredu_use_jailer`
(`kolla/ansible/roles/sandredu/defaults/main.yml`). **measured** in the VM (RUNLOG 03:16 to 03:26, summarized in
`docs/engines.md`): VMM uid 42500, CapEff 0, CapBnd 0, NoNewPrivs 1, Seccomp 2, the cgroup limits applied, and
Landlock refused a file outside the sandbox directory; create to first command took 40.6 ms median confined against
38.0 ms unconfined. Landlock is not a chroot: the VMM still sees the container's mount namespace (`docs/engines.md`).

**Dropping root touches code outside the engine.** An unprivileged VMM needs:

- the sandbox TAP owned by its uid: `sandredu/agent/network.py: tap_owner_args`, which checks
  `[firecracker] use_jailer` and `[cloud_hypervisor] unprivileged` by name;
- traverse rights for the VM group on `<state_path>` and `<state_path>/sandboxes` (0750, root and the VM group):
  `AgentManager._open_state_to_vm_group`, and the state directory task in
  `kolla/ansible/roles/sandredu/tasks/config.yml`;
- shared snapshot files that the VM group can read but that stay owned by root: `_share_read_only`.

The last two were found by running it: **measured** in the VM, confined Cloud Hypervisor VMs first failed to create
their API socket and then to open the snapshot state, until both were fixed (RUNLOG 03:16 to 03:21). A new engine
that drops privileges has to extend `tap_owner_args` and `_open_state_to_vm_group` by name.

**What a new engine should do** (taken from what both engines do):

1. Start the VMM inside `spec.netns`, so the only NIC it can open is that sandbox's `tap0`.
2. Run it without root, without capabilities and with no_new_privs, where the VMM allows it.
3. Limit the files it can open to its own directory (a chroot, or Landlock).
4. Put it in its own cgroup v2, sized from `snapshot.vcpus` and `snapshot.memory_mb` plus an overhead option.
5. Never let it write a file that another clone reads (section 7).
6. Remove cgroups, jails and the like in `destroy`, and in `garbage_collect` for VMs whose owner process died.
7. Make each switch an option, and test it by behaviour (section 14).

Template builds run unconfined in both engines (section 4).

## 11. Host fingerprints and Placement traits

A memory snapshot restores only on a host with a matching CPU and VMM build (`docs/engines.md`). `host_fingerprint()`
names that class of hosts.

Both engines take the first processor block of `/proc/cpuinfo` (`vendor_id`, `cpu family`, `model`, `model name`,
`flags`) and the VMM version, hash them as sorted JSON with sha256, keep 12 hex digits, and prefix an engine tag and
the version: `fc<version>-<hash>` and `ch<version>-<hash>`.

Where the value goes:

1. **The snapshot key.** `TemplateStore.snapshot_key` hashes the template id, the shape and the fingerprint. A new VMM
   version or another CPU builds a new snapshot instead of restoring one that does not fit.
2. **`snapshot.json`** (`host_fingerprint`) and the snapshot `id`.
3. **Pruning.** `TemplateStore.prune` deletes snapshots whose fingerprint is none of the host's current ones.
4. **Placement.** `report_host` puts `CUSTOM_SANDREDU_FP_<fingerprint>` on the host's sandredu provider
   (`fingerprint_trait`: upper-cased, every character that is not a letter or digit turned into `_`, at most 200
   characters), next to `CUSTOM_SANDREDU_ENGINE_<NAME>` for each enabled engine. The agent does this after it starts,
   until it first succeeds (`AgentManager.report`).
5. **The conductor** gets every engine's fingerprint with each host report (`AgentManager.report`).

Why traits: Placement can then send a request that needs a given snapshot only to hosts that can restore it. Today
the scheduler requires only the engine trait (`sandredu/scheduler/scheduler.py: Scheduler.candidates`), because each
host builds its own snapshots. The fingerprint trait is there for snapshots that move between hosts (inferred from
`docs/engines.md`; nothing requires it yet, and the first cross-host restore will settle how it is used).

Rules for your `host_fingerprint()`:

- **Deterministic**: the same string in the agent and in every owner process on the host, across restarts.
- **Complete**: include everything that makes your snapshots host-specific. Both engines use the CPU identity and the
  VMM version. If your VMM's snapshot format depends on more, such as host kernel or KVM features, add it (inferred:
  the VMM's snapshot compatibility notes settle it).
- **Cheap**: it runs on every sandbox start (`TemplateStore.snapshot`) and every report (`AgentManager.fingerprints`).
- **Never raising** where the engine is enabled. `AgentManager.report` calls `fingerprints()` outside any `try` when
  it reports to the conductor, so one failing engine stops that host's reports. The kernelless stub raises
  `Unsupported` here, so it cannot be enabled.
- **Tagged** with your engine, so that two engines never produce the same trait.

## 12. Configuration

Each engine has its own option group, named after the engine with `_` for `-`, the way Nova has `[libvirt]`:
`[firecracker]` and `[cloud_hypervisor]` (`sandredu/conf/__init__.py`: `engine_firecracker_opts`,
`engine_cloud_hypervisor_opts`, both in `GROUPS`). `GROUPS` feeds `register_opts` and `list_opts`, and
`oslo-config-generator` reads `list_opts` through the `oslo.config.opts` entry point in `setup.cfg`.

For a new engine:

1. Add `engine_<name>_opts` with help text on every option, and put the group in `GROUPS`.
2. Regenerate the sample: `oslo-config-generator --config-file etc/sandredu/sandredu-config-generator.conf` writes
   `etc/sandredu/sandredu.conf.sample`.
3. Add a branch to `sandredu/agent/manager.py: engine_options` that maps the group to constructor arguments. It
   returns `{}` for a name it does not know, so without a branch the engine silently runs on constructor defaults.

How options travel: the agent builds its engines with `engine_options(name)` (`AgentManager.__init__`) and gives the
same dicts to `ShimSupervisor`, which writes them into each sandbox's `<sandbox id>.shim.json`. The owner process
builds its engine from that file (`cmd/shim.py: main`). So:

- Options must be JSON-serializable.
- An owner process keeps the options it started with. Under `sandredu-vmm` (`[agent] shim_launcher = vmm`) it outlives
  agent restarts, so a changed option reaches only sandboxes started after the change.
- Not every constructor argument needs an option. `api_timeout`, `boot_timeout` and `parent_cgroup` stay at their
  defaults in both engines.
- Reading another engine's group couples the two: Cloud Hypervisor's `unprivileged` takes its uid and gid from
  `[firecracker]`.
- `[engine_firecracker]` and `[engine_cloud_hypervisor]` are deprecated aliases of the two existing groups
  (`conf/__init__.py:183-188`). A new group needs none.

## 13. Registration and enabling

**Register** the class in `setup.cfg` under `[entry_points]`:

```ini
sandredu.engines =
    firecracker = sandredu.engines.firecracker:FirecrackerEngine
    cloud-hypervisor = sandredu.engines.cloud_hypervisor:CloudHypervisorEngine
    kernelless = sandredu.engines.kernelless:KernellessEngine
```

An engine in its own package registers in the same `sandredu.engines` namespace from its own packaging, and sandredu
loads it with no change (`sandredu/engines/__init__.py: load_engine`, a stevedore `DriverManager`). An in-tree engine
also goes in `_BUILTIN` in the same file, the fallback for a source checkout without installed entry points (tests
and tools). `load_engine` falls back to `_BUILTIN` on any exception from stevedore; for a name that is not in
`_BUILTIN` it re-raises that exception. Check that your engine loads with your real options, not only with defaults.

**Enable** it on a host in `[agent] engines` (a list, default `firecracker`):

```ini
[agent]
engines = firecracker,cloud-hypervisor
```

With Kolla, set `sandredu_engines` (`kolla/ansible/roles/sandredu/defaults/main.yml`); `templates/sandredu.conf.j2`
renders it into `[agent] engines`.

What enabling changes:

- The agent loads the engine when it starts and reports the engine trait and the fingerprint (section 11).
- The default seam plans warm VMs on a host only for templates whose `engine` is in that host's list
  (`sandredu/seam/default.py: DefaultSeam.warm_targets`).
- The scheduler asks Placement only for providers with the template's engine trait (`Scheduler.candidates`).

A template picks its engine with the `engine` field when it is created (`API.template_create`, default
`firecracker`). The API does not check the name: a template whose engine no host enables fails at scheduling with
"Placement returned no host". One host can serve several engines: **measured** in the VM, the host's provider carried
both `CUSTOM_SANDREDU_ENGINE_FIRECRACKER` and `CUSTOM_SANDREDU_ENGINE_CLOUD_HYPERVISOR`, and a Cloud Hypervisor
template filled warm VMs and served a create from the warm path (RUNLOG 02:28:59).

## 14. Testing

Run the tests with `.venv/bin/python -m pytest -q -p no:cacheprovider tests` (in one process; `CONTRIBUTING.md`, "Run the
tests").

**Unit tests** (no KVM):

1. Add your name to the loop in `tests/unit/test_engines.py: test_all_engines_load_and_declare_capabilities`. It
   loads each engine with no options and checks the type, the name and the capabilities.
2. Test your file handling without a VMM. `test_cloud_hypervisor_clone_config_paths_and_landlock` writes a snapshot
   directory by hand, calls `prepare_workdir`, and checks the rewritten paths, that nothing points at the build
   directory, the Landlock setting both ways, and the shared inode of `memory-ranges`.
3. The rest of sandredu is tested on `tests/unit/fakes.py: FakeEngine`, which is also the smallest working engine:
   - `build_snapshot` writes `snapshot.json` and returns `base.load_snapshot(directory)`;
   - `restore` binds a `FakeGuest` on `<workdir>/v.sock` that answers `CONNECT 1024` with `OK 1073741824` and speaks
     the guest protocol, and returns a handle with `guest_socket`;
   - `pause` makes the fake guest stop answering, as a paused VM does.

   `tests/unit/test_api_flow.py: stack` runs the API, conductor, agent and owner process in one process, with
   `AgentManager(..., engines={"fake": FakeEngine()})`, `[agent] shim_mode = inline` and templates created with
   `"engine": "fake"`. `tests/unit/test_shim_net_config.py` drives `Shim` directly on `FakeEngine`. A new engine needs
   no change to `FakeEngine`; change it only when the interface changes.
4. `tests/conftest.py` gives every test a short `state_path` (section 5).

**Functional tests on real KVM** (`tests/functional/test_firecracker_engine.py`, which holds the Cloud Hypervisor
tests too):

- Mark them `kvm` (registered in `pyproject.toml`), and skip them unless `/dev/kvm`, the VMM binary in `.cache/bin/`
  and a built snapshot in `.cache/snapshots/` exist (`pytestmark` and the per-test `skipif`).
- Build the snapshot with `scripts/build-template.sh` and `tools/fc_host_bench.py --engine <name> --iterations 1`
  (module docstring). Add your engine to the `--engine` choices of `tools/fc_host_bench.py` (with a snapshot
  directory suffix; Cloud Hypervisor's is `-ch`) and of `tools/shim_smoke.py`.
- Drive the engine through the real owner process: `Shim(sid, wd / sid, snap, eng)`, then `start(warm=True)`,
  `claim`, `exec`, `write_file`, `read_file`, `pause`, `resume`, `fork` if supported, and `destroy` in a `finally`.
  `test_cloud_hypervisor_through_the_same_owner_process` is the shortest example; it also checks that the guest's
  `proc.exec` events reach the log.
- Keep sandbox directories short with `tempfile.mkdtemp(prefix="sr-...")`.
- Test confinement by behaviour. `test_cloud_hypervisor_landlock_confines_the_vmm` asks the VMM to hot-add a disk
  outside its directory and expects a refusal with Landlock on and success with it off.
- `tools/shim_smoke.py --engine <name>` starts several owner processes as separate processes, the production
  `shim_mode = process` path.

## 15. Checklist, with Cloud Hypervisor as the worked example

1. **Map the VMM onto the interface** and write the mapping into `docs/engines.md`. Pin the upstream ref in
   `docs/upstream-refs.md` and cite its API at that ref. Cloud Hypervisor: a table from `vm.create`, `vm.boot`,
   `vm.pause`, `vm.snapshot`, `vm.restore` and `vm.resume` to the methods, plus the per-clone NIC (the VMM starts in
   the sandbox namespace), the guest channel (hybrid vsock, so `GuestClient` works unchanged) and the extras (`gpu`,
   `confidential`).
2. **Download the binary from the official release and check it.** Add a function to `scripts/fetch-downloads.sh`
   and record the sha256 in `RUNLOG.md`. Cloud Hypervisor: `fetch_cloud_hypervisor`. Its release has no checksum
   file, so the script checks the digest that GitHub's release API publishes (RUNLOG 02:23).
3. **Write `sandredu/engines/<module>.py`**, a `base.Engine` subclass with `name`. Reuse what fits. Cloud Hypervisor
   imports `GUEST_NET`, `_link_or_copy` and `_sparse_copy` from `firecracker.py`, and uses `UnixHTTPClient` (HTTP over
   a Unix socket, `uds_http.py`, one connection per request) and `GuestClient`.
4. **`capabilities()` and `host_fingerprint()`.** Cloud Hypervisor: `gpu=True`, `confidential=True`;
   `ch<version>-<hash>`.
5. **`build_snapshot`** (section 4). Cloud Hypervisor: `vm.create` with the whole VM config, `vm.boot`, ping, warm-up,
   `sync`, `vm.pause`, `vm.snapshot` into `snap/`, `_share_read_only`, then `snapshot.json` with the roles `snapdir`,
   `rootfs` and `scratch` and with `meta["built_in"]`. Found by running it: v54 wants `"image_type": "Raw"` on every
   disk ("Image type required for disk" otherwise; comment in `build_snapshot`).
6. **`prepare_workdir` and `restore`** (sections 4 and 7). Cloud Hypervisor: a private `restore/` directory with
   hardlinked `state.json` and `memory-ranges`, a rewritten `config.json` (`_rewrite_paths`) carrying the current
   Landlock option, then the VMM, then `vm.restore` with `source_url`, `resume` and `memory_restore_mode`.
7. **`pause`, `resume`, `destroy`, `stats`.** Add `snapshot` only if you declare `fork=True`, and `garbage_collect`
   for whatever you create outside `spec.workdir`.
8. **Confinement**, one option per switch (section 10). Cloud Hypervisor: `landlock`, `cgroup_limits`, `unprivileged`,
   plus `tap_owner_args`, `_open_state_to_vm_group` and the Kolla state directory task.
9. **Configuration** (section 12): the `[<name>]` group with help text, `GROUPS`, the regenerated sample and the
   `engine_options` branch. Cloud Hypervisor: `engine_cloud_hypervisor_opts` and the `cloud-hypervisor` branch.
10. **Registration** (section 13): the `setup.cfg` entry point and `_BUILTIN`.
11. **Tests** (section 14): the unit loop, a unit test of `prepare_workdir`, functional tests through `Shim`, and the
    engine in `tools/fc_host_bench.py` and `tools/shim_smoke.py`.
12. **Kolla**: the binary in `kolla/docker/sandredu/sandredu-agent/Dockerfile.j2` with a pinned version and sha256
    (Cloud Hypervisor: `ch_version`, `ch_sha256`); option defaults in `kolla/ansible/roles/sandredu/defaults/main.yml`
    (Cloud Hypervisor: `sandredu_ch_landlock`, `sandredu_ch_cgroup_limits`, `sandredu_ch_unprivileged`); a
    `[<name>]` section in `templates/sandredu.conf.j2`.
13. **Measure and record.** Run `tools/fc_host_bench.py --engine <name>` on the host and keep its JSON in
    `docs/measurements/`. Add the numbers to the comparison in `docs/engines.md`, a row to `docs/build-map.md`, and
    entries with UTC times to `RUNLOG.md`. Cloud Hypervisor: **measured**, 30 runs each on the bare host (RUNLOG
    02:24:56); the Firecracker and Cloud Hypervisor medians were 14.5 and 16.4 ms on the warm path, and 27.3 and
    32.7 ms on the cold path.
14. **Run it through the whole service** in the VM: a template with `"engine": "<name>"`, a warm fill, a claim, exec,
    egress through the proxy, and event log rows from the api, engine, guest and net sources. Cloud Hypervisor:
    RUNLOG 02:28:59.

## 16. Where the two engines differ today

Where they disagree, this is what the code does now and what a new engine should follow. The rows `restore` cleanup
and `VMHandle.to_dict()` no longer differ (fixed 2026-11-07, RUNLOG 05:05); they stay for the last column.

| Point | Firecracker | Cloud Hypervisor | Follow |
|---|---|---|---|
| `fork` | declared and implemented | declared (`fork=True`), but `snapshot()` is the base one and raises `Unsupported` | declare only what you implement |
| Fork result | `snapshot()` writes a complete `snapshot.json` with the VM's size now, its network and meta, so it restores like a template's (decision D14) | no fork | write a complete `snapshot.json` |
| Suspend | `suspends`: `suspend_snapshot()` moves the scratch disk out, `stop()` keeps the sandbox directory, `restore_suspended()` links the disk back (decision D14, item 4) | not declared: its `destroy` removes the sandbox directory | set `suspends` only with a `stop()` that keeps that directory |
| `restore` cleanup | kills the VMM, and under the jailer removes the jail and its cgroup, when the API never comes up, when the snapshot load fails or gets no answer, and when the retry without `clock_realtime` fails (`sandredu/engines/firecracker.py:311-317`, `:312-317`, `:333-341`) | kills the VMM and removes its cgroup when the API never comes up and when `vm.restore` fails (`sandredu/engines/cloud_hypervisor.py:368-373`, `:332-337`) | clean up on every failure path, as both do |
| `restore` extras | `prepared` honoured, `connect_guest` unused | `prepared` accepted and ignored | keep the base signature |
| `garbage_collect` | removes leaked jails and their cgroups | none, though its per-VM cgroups are outside the sandbox directory | collect everything outside `spec.workdir` |
| Unknown constructor options | `TypeError` | dropped (`**_ignored`) | either; strict catches typos |
| VMM exits before its API is up | the error includes the log tail | exit code only | include the log tail |
| cgroup limits | only under the jailer | in any mode | |
| `handle.workdir` | the jail root under the jailer, so `destroy` leaves `<state_path>/sandboxes/<id>` to the agent | the sandbox directory | |
| `VMHandle.to_dict()` | works: it skips `meta["_proc"]` and every other `_` key (section 3) | same | keep live objects under `_` keys; nothing calls it yet |

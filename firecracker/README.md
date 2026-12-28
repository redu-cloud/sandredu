# Firecracker patches

The engine runs upstream Firecracker v1.17.0 (`kolla/docker/sandredu/sandredu-agent/Dockerfile.j2`), with the
patches here applied where a host needs them.

## 0001: the virtio-mem region within the host's address reach

`patches/0001-virtio-mem-region-within-host-address-reach.patch`, against tag v1.17.0 (95f868c), only
`src/vmm/src/builder.rs`.

**Why.** Live resize (an elastic template's memory, virtio-mem) failed on a host whose CPU has 39 physical address
bits (21 Nov 2026), as some Intel desktop and entry-level server CPUs have, and Firecracker allocates the hotplug
region past the 64-bit MMIO window, at
512 GiB = 2^39 and up (`past_mmio64_memory`). KVM cannot map that there, and the guest, which is given the host's
width, cannot reserve it: `virtio_mem: could not reserve device region`, probe error -16, the device never activates
and every resize is refused. Hosts with wider addresses (46 bits, for example) are not affected. Upstream main
(c774bdd, 6 Nov 2026) places the region the same way.

**What it changes.** Where the region fits below 2^(host physical address bits) (CPUID 0x80000008), nothing: it
stays at 512 GiB. On a narrower host without PCI (the engine always boots with PCI off) it goes in the 64-bit MMIO
window instead, 256 GiB to 512 GiB, which only PCI BARs and the PCI root bridge use. With PCI on, such a host refuses
the configuration at boot (`VirtioMemOutOfReach`) rather than starting a VM that cannot resize. The fallback is
logged ("virtio-mem region placed at ..."). A snapshot keeps the address it was made with; restores do not re-place
it.

**Limits, by design** (0002 changed the first: without PCI the width is at most 39 bits on every host). The width is the host's, which KVM gives the guest unchanged; a custom CPU template that gives
the guest a smaller width is not taken into account (the engine uses no CPU template). virtio-pmem still allocates at
512 GiB (the engine uses no pmem). A snapshot made on a wider host still cannot resize on a narrower one; the
engine's host fingerprint (CPU model and flags, Firecracker version) never restores across those CPUs.

**Review, 21 Nov 2026** (one reviewer, the VMM being the security boundary): nothing blocking. Nothing else uses 256
to 512 GiB without PCI (every `mmio64_memory` user is PCI code, guest RAM skips the gap, E820 and ACPI do not
describe it); the allocator is left exactly as before on every refused path; no restore path re-places the region;
aarch64 is unchanged; a guest gains no new reach (plug requests stay bounded by the device's own range). Taken from
it: the safe CPUID wrapper instead of new unsafe code, the log line, and test cases exactly at the limit.

**Lab evidence, 21 Nov 2026** (`scripts/vm-physbits.sh 39` gives the VM `sandredu-aio` a 39-bit CPU, then
`tools/fc_virtio_mem_probe.py` boots the templates' guest kernel, sha256 af348226..., as an elastic template boots,
and asks for 1024 MiB):

| Host width | Firecracker | Region start | Result |
|---|---|---|---|
| 39 bits | v1.17.0 release | 0x8000000000 (512 GiB) | probe error -16; PATCH 400 "Device is not active"; 0 MiB plugged |
| 39 bits | patched (lab debug build) | 0x4000000000 (256 GiB) | 1024 MiB plugged in 0.5 s |
| 48 bits | patched (lab debug build) | 0x8000000000 (512 GiB) | 1024 MiB plugged: the placement is unchanged |
| 48 bits | `firecracker-v1.17.0-redu1-x86_64` | 0x8000000000 (512 GiB) | 1024 MiB plugged |
| 39 bits | v1.17.0 release, same boot as below | 0x8000000000 (512 GiB) | probe error -16; 0 MiB plugged |
| 39 bits | `firecracker-v1.17.0-redu1-x86_64` | 0x4000000000 (256 GiB) | 1024 MiB plugged |

The first shipped binary, `firecracker-v1.17.0-redu1-x86_64` (this patch alone), was built by `build-release.sh`
with Rust 1.97.0 for x86_64-unknown-linux-musl: static, the release seccomp filters compiled in, debug info split off
as upstream does (the `.debug` file is machine-local, `.cache/fc-bin/redu1/`). With the same toolchain and target,
Firecracker's unit tests of the builder, virtio-mem and the resource allocator pass: 56 of 56, the new
`test_virtio_mem_range_placement` among them.

**Building it for production.** `build-release.sh SRC OUT` on Ubuntu 24.04 (a VM, or a container as root): it applies
every patch here to a clean checkout of tag v1.17.0, then builds with the toolchain the tree pins (`rust-toolchain.toml`, 1.97.0) for
`x86_64-unknown-linux-musl`, so the release seccomp filters (`resources/seccomp/x86_64-unknown-linux-musl.json`) are
compiled in. The first lab binary (the table above) was a debug glibc build made with Rust 1.94 and carries no
seccomp filter: never ship it. The patched binary still reports version 1.17.0, so the
engine's host fingerprint, and with it every snapshot on the 46-bit hosts, stays valid. The 39-bit host's
template snapshots were made with the release binary and must be deleted (look first) before it is enabled again.

## 0002: snapshots that start on any host

`patches/0002-snapshots-on-any-host.patch`, on top of 0001: `src/vmm/src/builder.rs` and
`src/vmm/src/arch/x86_64/vcpu.rs`. For sandboxes whose snapshots start on hosts with different CPUs
([../docs/snapshots-any-host.md](../docs/snapshots-any-host.md)).

**What it changes.**

- **A restore on a host that cannot scale the TSC.** Firecracker sets the snapshot's TSC rate at a restore when the host's
  differs by more than 250 ppm, and a host without TSC scaling refuses that when it is the faster one. Now such a host is
  asked only for a guest that was told its TSC is invariant (CPUID 0x80000007 EDX bit 8), whose clock would be wrong. A
  guest that was not told reads time from kvm-clock, which KVM makes for the rate of the host it runs on: it is started at
  the host's own rate, and a line in the log says so. A host that can scale does so for every guest, as before.
- **An MSR that the host refuses.** A snapshot has every MSR that its host's KVM lists, also those its guest was never
  offered, and a restore failed on a host whose KVM lists fewer. Now one that is refused is left out when there is nothing
  to set: it has the snapshot's value on this host already, or this host's KVM does not know it and it was 0. The log
  names it. One with another value is an error as before, and the log now says which. Where every MSR is taken nothing
  changes: the same calls as before.
- **The virtio-mem region without PCI** goes where a 39-bit CPU reaches it on every host, not only on a 39-bit one: an
  elastic sandbox's snapshot from a wide host can then resize on a narrow one. A snapshot keeps the address it was made
  with, so earlier ones are as they were. Checked with `tools/check_any_host.py` between two test machines of 46 and 39
  address bits: memory added on the second works, and with redu1 it does not ("Device is not active").

**Tests** (`cargo test -p vmm --lib -- tsc virtio_mem reachable cpu_template cpuid snapshot msrs vcpu::`, Rust 1.97.0):
80 passed; `persist::tests::test_microvm_state_snapshot` needs root for a network device and failed without it, with and
without the patch. `test_reachable_phys_addr_bits`, `test_has_invariant_tsc` and `test_restore_msrs_refused_by_this_host` are new.

**The shipped binary**, `kolla/docker/sandredu/sandredu-agent/firecracker-v1.17.0-redu2-x86_64` (sha256 in
`firecracker-v1.17.0-redu2-x86_64.sha256`, pinned in that image's `Dockerfile.j2`), has both patches: built
by `build-release.sh` in an Ubuntu 24.04 container.

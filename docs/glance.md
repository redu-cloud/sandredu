# Glance: templates

Refs pinned in `docs/upstream-refs.md`. Labels: **code**, **measured**, **inferred**.

## Shape

A sandredu template is a row in sandredu's own database that points at two Glance images:

| Image | disk_format / container_format | Content |
|---|---|---|
| root filesystem | `raw` / `bare` | ext4 image; `/sbin/sandredu-guest` is init; read-only and shared by every clone |
| kernel | `aki` / `aki` | uncompressed `vmlinux` (Firecracker boots ELF vmlinux on x86_64) |

Template create refuses other formats with 400: the root filesystem must be `raw`, the kernel `aki` or `raw` (code:
`check_template_images` in `sandredu/common/glance.py`). The agent uses the files as they are, so a qcow2 image used
to be accepted and fail at the first warm VM.

`aki` (the old Amazon kernel image format) is still in Glance's default `disk_formats` and `container_formats`
(code: `glance@stable/2026.2:glance/common/config.py:94,100-102`, same at `unmaintained/2025.1:87,93-94`), so no
Glance change is needed. Images carry free-form properties `sandredu_role` (rootfs | kernel) and
`sandredu_engine`. Optional upstream nicety: a metadefs namespace (`glance/etc/metadefs/`) describing those
properties for Horizon; not required.

The template row adds what Glance does not hold: engine, boot arguments, default size, the warm-up command
(run once before the snapshot, so its binaries are in the snapshot's page cache), and visibility.

## Flow on a host (measured in the VM, 2026-11-07 00:51 and 03:50)

1. The first warm fill on a host that lacks an image downloads it with `GET /v2/images/{id}/file`
   (route: `glance@stable/2026.2:glance/api/v2/router.py:473`) into `/var/lib/sandredu/images/<image id>/`
   (`rootfs.ext4` or `vmlinux`; `/var/lib/sandredu` is `[DEFAULT] state_path`). There is one copy per Glance image,
   shared by every template that uses it (code: `sandredu/agent/templates.py:33`, `:44-56`). The scratch disk is
   made once for all templates, `images/scratch-4096M.ext4` (`mkfs.ext4`, sparse 4 GiB, `:58-67`). The 1.83 GB
   rootfs and 28 MB kernel arrived within the same minute on the single node (file store in the VM, 00:51, when
   files were still kept per template). Files per image since 03:49; at 03:50 one rootfs and one kernel sat under
   `/var/lib/sandredu/images` and the old per-template copies were pruned (RUNLOG 03:47 to 03:51).
   Since commit b5ef99a the download fails on a non-200 answer and is checked against the image's
   `os_hash_algo`/`os_hash_value` (Glance's multihash, sha512 by default) or, for older images, the md5 `checksum`;
   a mismatch removes the file (code: `sandredu/common/glance.py`, unit-tested). Template create also checks that
   the caller's project may use both images (public, community, its own, shared and accepted).
2. The agent boots the template once (nested KVM in the VM: guest agent reachable after the boot), runs the warm-up,
   snapshots it, and keeps the snapshot under `/var/lib/sandredu/snapshots/<template8>-<c>c<m>m-<n|x>-<hash>/`.
3. Every clone hardlinks the rootfs and copies the sparse scratch disk; the memory file is mapped privately, so all
   clones share the host page cache until they write.

Production note (inferred, from the Kolla config): Glance, Cinder and Nova use Ceph behind a 1 Gbps NIC. The
template download crosses that NIC once per host per template (about 15 s for 1.8 GB at line rate), then
everything is local (decision P5). Snapshot memory files are never on Ceph.

## Not done yet

- Template build from an OCI image inside the service (today `scripts/build-template.sh` builds the rootfs offline
  and an operator uploads it). Proposed: a `POST /v1/templates` variant that takes an image reference and builds the
  rootfs on an agent, the same path the serverless product needs ("deploy from container image").
- Glance image signature verification (`img_signature_*` properties) before boot.

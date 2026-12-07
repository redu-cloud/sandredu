# Shared storage for many sandboxes (scoping)

Status: scoping only, 2026-11-22. Nothing is built. What exists today,
the options, the engine work each needs, and the risks; the choice is the operator's.

## What is asked

Storage that many sandboxes mount at once: a team's workspace, a dataset several agents read, a cache their builds
share.

## What exists today

- Cinder volumes (`docs/volumes.md`): one volume in one sandbox at a time. A volume is attached through a placeholder
  drive (Firecracker has no block hotplug), mounted ext4 in the guest, and kept after the sandbox. Multiattach volumes
  are refused (`sandredu/api/app.py`, `_volumes_request`: two guests mounting one ext4 would corrupt it). Read-only
  attachments are not supported (Firecracker cannot change a drive's read-only flag in a running VM).
- The template's root filesystem: one read-only image shared by every sandbox of the template on a host (one page
  cache), with each sandbox's writes on its own scratch disk (the overlay in `guest/src/main.rs`). Read-only sharing
  is how the engine already works; it is not offered for user data.
- Snapshots and forks copy a sandbox's disks; they are not shared storage.
- Files go in and out one sandbox at a time (`/files`, at most 12 MiB per write).
- Egress: every guest TCP connection passes the sandbox's egress proxy and the platform's deny list (`[agent]
  egress_deny_cidrs`), which on redu's cloud covers the internal ranges; a share on an internal network is not
  reachable from a sandbox today.

## Options

### A. Manila shares over the network (NFS or CephFS)

The project creates a Manila share (OpenStack's shared file systems) and grants access; sandboxes mount it from
inside the guest. Nothing changes in the VM layer.

- Engine work: an API to attach a share to a sandbox (`POST /v1/sandboxes/{id}/shares` with the share id and mount
  path), which checks the share is the caller's (as volumes are checked in Cinder), adds an access rule for the
  sandbox's address (`ip` rules for NFS, a cephx id per sandbox or project for CephFS), opens the share's export
  addresses in the platform's deny list for that sandbox only (the exception the deny list already has for a
  sandbox's own subnet, `EgressProxy.set_own_cidrs`, extended to named addresses), and mounts it in the guest (`mount
  -t nfs4` or `ceph-fuse`/kernel cephfs). Detach removes the access rule. Rule removal at delete in the conductor's
  cleanup, as ports are.
- Templates need an NFS client (`nfs-common`) or the CephFS client in the guest. The guest kernel the templates use
  (Firecracker CI 6.18.56) has NFS and NFSv4 (`CONFIG_NFS_FS=y`, `CONFIG_NFS_V4=y`) and FUSE (`CONFIG_FUSE_FS=y`),
  but not the kernel CephFS client (`# CONFIG_CEPH_FS is not set`), so CephFS would go through `ceph-fuse`
  (**measured**: its `.config` in `.cache/downloads/fc-ci-20261105-6ea6634994fa-0/`, 2026-11-22).
- Network: the share's export network must be reachable from the sandbox's network: on the cloud's sandbox network a
  route to Manila's share network; on an owner's network, whatever the owner set up.
- Throughput: NFS over the egress proxy is a TCP splice in Python threads (one per connection); a share used heavily
  would want the proxy bypassed for the export addresses (an nftables exception in the sandbox's namespace, which
  also takes it out of the event log).
- Risks: tenant isolation rests on Manila's access rules and the cephx keys (a cephx key in the guest is the guest's
  to read: per-sandbox keys, or secrets bound to hosts do not help here since it is not HTTP); NFS `ip` rules trust
  source addresses, which OVN's port security keeps honest on the sandbox network; a hung NFS server hangs the guest's
  processes in D state, which then blocks suspend and snapshot of that sandbox; whether Manila runs on redu's cloud was
  not checked (no production access in this run).
- Cost: moderate engine work (API, access rules, deny list exception, cleanup), no VM layer change. Works on every
  engine.

### B. Read-only shared datasets as extra drives

A Glance image (ext4 or squashfs) attached read-only to many sandboxes: models, corpora, toolchains. Every VM opens the
same host file read-only, as the template's root filesystem already is.

- Engine work: a create parameter naming the images (checked as template images are, `glance.check_template_images`),
  a read-only drive per image (Firecracker: `is_read_only` at boot; on the warm path a placeholder drive as volumes
  have, pointed at the image's file with `PATCH /drives`, which keeps the drive's read-only flag from the snapshot, so
  the placeholder slots must be read-only ones), the agent's template store fetching and keeping the images (as
  rootfs images), and a mount in the guest.
- Risks: a guest cannot write the drive (read-only at the VMM), so no cross-tenant write path; a dataset image is
  readable by every sandbox it is given to, so access is decided by Glance visibility, checked at create. The host
  keeps one copy per image (disk), and the page cache is shared.
- Cost: moderate (drives, slots in snapshots, store), all engines. Writes are not shared: a team workspace needs A
  or C.

### C. A host-side file service per project over vsock

The owner process serves a project's directory on the host to its sandboxes through a FUSE file system in the guest
(9p or a small protocol over vsock), the directory on the host's local disk or on CephFS mounted on the host.

- Engine work: large: a file server in the owner process (or a per-project daemon), a FUSE client in the guest agent
  (or a kernel 9p over virtio, which Firecracker does not have), locking and caching semantics, quotas, and sharing
  across hosts (local disk is one host's: CephFS on the hosts would be needed for sandboxes of one project on
  different hosts).
- Risks: a file server running as root on the host parsing guest requests is a large attack surface (path traversal,
  symlinks, races), the exact class of problems the OCI builder had to guard against; correctness of concurrent writes
  from several guests is the service's.
- Cost: high. Cloud Hypervisor and QEMU have virtio-fs (with virtiofsd on the host), which would replace the protocol
  part on those engines; Firecracker does not, and the templates' guest kernel has no virtio-fs either (`# CONFIG_
  VIRTIO_FS is not set`, measured as above).

### D. Object storage mounted in the guest

Swift or S3 buckets mounted with a FUSE client (rclone, s3fs) in the guest, or used through their APIs.

- Engine work: none for the mount (a template with the client); with secrets bound to hosts (`docs/secrets.md`) the
  object store's credentials need never enter the guest when the client signs with a bearer token in a header (Swift
  `X-Auth-Token`); S3's signatures are computed in the client from the secret key, so the key must be in the guest
  for S3.
- Risks: object semantics (no locking, no rename, eventual listings), so a workspace behaves oddly; fine for datasets
  and artefacts.
- Cost: lowest; mostly documentation and a template.

## Recommendation (a proposal)

1. D now, as documentation and a template choice: it needs no engine change, and with secrets bound to hosts a Swift
   token stays out of the guest.
2. B next, for read-only datasets shared by many sandboxes: moderate work in code sandredu already has (placeholder
   drives, the template store), no cross-tenant write path.
3. A when a writable team workspace is wanted and Manila is deployed: no VM change, but it needs Manila on the cloud,
   a route from the sandbox network to the share network, and a per-sandbox exception in the deny list.
4. Not C: the attack surface of a host-side file server is not worth it while A and virtio-fs exist.

What only the operator can decide: whether redu deploys Manila (A), which datasets would be offered read-only (B), and
whether a workspace shared between sandboxes of one project is a product redu wants at all.

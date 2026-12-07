# Templates from container images (design)

Status: design, 2026-11-22. Built in the commits that follow this note;
what was measured is in RUNLOG.

## What is asked

A project builds its own PRIVATE template from a container image (OCI or Docker format): the layers pulled and
unpacked WITHOUT running anything from the image, the guest agent added as `/sbin/sandredu-guest` as
`scripts/build-template.sh` does, the root filesystem made, uploaded to Glance as the project's private image and
registered with the existing template create (`API.template_create` already takes a project's private Glance rootfs
and a kernel). Size and layer limits, a build log, clear failure reasons, cleanup on failure. Then agent templates
(Claude Code, Codex, OpenCode preinstalled) built the same way, ready for an operator to publish (publishing on
production is the operator's call).

## The API (what redu calls)

- `POST /v1/templates/builds` `{"name", "image", "vcpus"?, "memory_mb"?, "disk_gb"?, "registry_auth"?:
  {"username", "password"}}` (policy `sandredu:template:build`, default admin or member). Checks the name is free in
  the project and the image reference is well formed, records a build (`queued`) and answers 202 with it. Only one
  build per project runs at a time (409 while one is queued or running).
- `GET /v1/templates/builds`, `GET /v1/templates/builds/{id}`: the project's builds; a build has `status` (`queued`,
  `pulling`, `unpacking`, `building`, `uploading`, `registering`, `done`, `failed`), the image, the manifest digest it
  resolved to, sizes, `template_id` once done, `error` (one fixed-words line) and `log` (the build log, the last
  64 KiB). Another project's build is 404.
- `DELETE /v1/templates/builds/{id}`: a queued or running build is cancelled (it stops at its next step and cleans
  up); a finished one is forgotten (its template stays).

The template it registers is the project's own, private, named as asked, with the cloud's guest kernel
(`[template_builds] kernel_image_id`, a public Glance image) and the default boot arguments. From there it is an
ordinary template: created from, deleted, warm VMs as any.

## Where it runs

In the conductor, one build at a time per conductor (`[template_builds] max_concurrent`, 1), in `[template_builds]
work_dir` (Kolla: a volume of its own). The pull and the conversion run in a child process of their own
(`sandredu/templates/child.py`), which limits itself (address space `[template_builds] max_memory_mb`, 3072; CPU
seconds `max_build_s`; a lower priority) and which the conductor kills with its whole session at the build's deadline
or a cancel: an image that makes the builder use memory or CPU without end ends there, and the conductor's own
threads never wait on it (security review, findings 1 to 3). The conductor runs as the `sandredu` user (Kolla image),
and fakeroot never tries the real chown. The API casts `build_template` to a conductor; the build's row is the record
(status, log, error), so any API process answers for it. Registry credentials travel in that cast only, sealed for the
conductors (AES-GCM, a key derived from `[data_path] secret`), reach the child on its stdin, and are never written to
the database or a log. A conductor that restarts marks its unfinished builds failed, deletes an image one of them had
uploaded, and empties the work directory (`interrupted`).

## Nothing from the image runs

- The layers are read as tar streams by Python's `tarfile` and never extracted by a tool that interprets them. The
  final file tree is computed in memory first (the layers in order, whiteouts and opaque directories applied), every
  path normalised: absolute paths made relative, `..` refused, NUL refused, a parent that is a symbolic link in the
  tree resolved inside the tree (as the image's own filesystem would), never on the host.
- The tree is then written into an empty directory by `sandredu.templates.ociwrite`, which opens every directory
  component with `O_NOFOLLOW | O_DIRECTORY` relative to its parent's descriptor and creates every file with
  `O_CREAT | O_EXCL | O_NOFOLLOW`: no symbolic link in the image is ever followed on the host, whatever its target.
  Device nodes and FIFOs are not made (devtmpfs gives the guest its `/dev`), and counted in the log. Owners and
  modes (setuid bits too) are recorded by `fakeroot`, which the writer and `mke2fs -d` run under, so the builder
  needs no root and the host's files stay the builder's, without setuid bits that anyone but the builder could use.
- `mke2fs -t ext4 -d` copies the directory into `rootfs.ext4`. Nothing in the image is executed at any step: no
  entrypoint, no command, no shell, no package manager.

The image's `Env` is written to `/etc/sandredu/image.env` (and `/etc/profile.d/00-sandredu-image-env.sh`, for login
shells), which the guest agent reads before the sandbox's own env, so `python` in a `python:3.12` image is found as
it is in a container. `WorkingDir`, `User`, `Entrypoint` and `Cmd` are recorded in the build, not used: commands in a
sandbox run as root from `/root`, as in every template.

## Pulling, and what the builder may reach

The registry API is the OCI distribution protocol (`/v2/.../manifests`, `/v2/.../blobs`), with Docker Hub's and
GHCR's token flow (anonymous, or `registry_auth` as basic credentials for the token), and the `linux/amd64` entry of
an index. Every manifest and blob is checked against its digest as it arrives. A reference without a registry is
Docker Hub's (`library/` for one-word names).

The builder runs on the control plane, so a reference must not reach anything a tenant could not reach from the
internet: every connection resolves the host, refuses it unless every address is public (no loopback, private,
link-local, CGNAT, multicast, reserved or unique-local address, and nothing in `[template_builds] deny_cidrs`), connects
to one of those addresses (so a second resolution cannot change them) and checks the certificate for the name. It tries
the addresses as RFC 8305's happy eyeballs does (`Fetcher._tcp_connect`): the two families in turn, a new attempt every
0.25 s while none has connected (at once when one fails), at most two under way at once, each with 5 s to connect, at
most 16 addresses; an address whose socket cannot be made (a kernel without IPv6) is skipped; the first with a peer is
used, and it reads with the 60 s timeout. Two at a time, not all: more made a tenant's registry name a fast scanner of
other hosts' silent ports from the control plane's address (its review, 27 Nov). On production (27 Nov 2026) IPv6 TCP
from the controllers got no answer, and one 60 s connect per address in the resolver's order (IPv6 first) left a Docker
Hub build in "pulling" for minutes; measured in `tests/unit/test_oci_connect.py`, an address that never answers before a
working one costs 0.25 s. Only `https`. A redirect (registries send blobs to a CDN) is checked the same way at every
hop, and the registry's token never follows it to another host. `[template_builds] allowed_registries` limits the
registries further.

The login a registry asks for (its auth challenge's `realm`, a URL the registry names) is followed only on the
registry's own host or a known login host of a public registry (Docker Hub's `auth.docker.io`, GitLab's
`gitlab.com`, NVIDIA's `authn.nvidia.com`, Elastic's `docker-auth.elastic.co`; an operator adds others with
`[template_builds] auth_hosts`, `registry=login` pairs): on any host, a tenant's registry could make the control
plane fetch whatever it named. The login also never follows a redirect off those hosts: the token a host there gave
would go on to the tenant's registry, a way to read anything a URL hands the control plane's address. Once a fetch
has left the registry's host (a redirect, a CDN), everything that happens there is told in fixed words, "the
download failed where the registry sent it": its status, its content's type and length, a digest that does not
match and how a connection failed go to the conductor's log only; the login service's answer is "the registry's
login gave no token" (redu's security review of 892a71a, item 3, and the review of its fixes). What stays visible:
the registry's own host and its answers, which the tenant chooses (`allowed_registries` closes that), and how long a
build took.

## Limits and failures

`[template_builds]`: `max_layers` 64, `max_download_mb` 4096 (all blobs), `max_unpacked_mb` 8192 (the files of
the final tree), `max_read_mb` 16384 (everything read from the layers, against decompression bombs), `max_files`
500000, `max_rootfs_gb` 20, `max_build_s` 3600, `max_memory_mb` 3072, a manifest or config at most 4 MiB within
60 s, each layer at 32 KiB/s on average or faster, every path at most 4096 bytes once its links are resolved and all
paths together at most 256 MiB. A project has at most `max_templates_per_project` (10) active templates built from
images and `max_gb_per_project` (50) of their root filesystems (Glance's quotas do not see uploads made by sandredu's
service user); deleting such a template deletes its image. The sizes are each template's own, which its build records
in the template (`extra.source.rootfs_bytes`; only builds set `extra.source`): a build's row goes when the project
forgets it or the engine keeps only the last `keep_per_project`, and summing the rows left let a project build,
forget and repeat past the cap (redu's review of 892a71a, item 1). The size is the larger of Glance's count and the
builder's. A build checks both caps again with its own size when it registers its template, and fails over them
(its image deleted): two builds that raced past the API's check cannot both end, and no build ends over the room. The
image is the service project's (the tenant's project is its `sandredu_project` property): a tenant who owned it could
protect it in Glance, so that the template's delete left it while the template no longer counted. A built template
from before the size was kept (none on production: builds were never on) counts at its build's row, or 20 GiB once
that row is gone. A build that goes
over one fails at once with the limit named. Every failure is one fixed-words line in `error` (what failed, not a
traceback; the conductor's log has the rest under the build id), and the build's directory is removed, and an image
it uploaded to Glance deleted, whatever step it failed at. A build that succeeded removes its directory too: the
template's files are in Glance.

## Agent templates

`templates/agents/` builds an image with Claude Code, Codex and OpenCode preinstalled (a Containerfile on the same
Ubuntu base as `templates/docker/`, Node.js from nodejs.org, the three CLIs from npm), saves it as an OCI archive with
rootless podman, and converts it with the same code (`sandredu-manage template build-oci oci-archive:<file>`), so the
operator gets `rootfs.ext4` and the steps to publish it (one Glance upload, one template create with visibility
public). Publishing is an operator's step (redu's for its cloud).

## Not covered

- Images for other architectures, zstd layers (refused with a clear reason: ask the registry's gzip variant),
  foreign layers, signatures (cosign) and registry mirrors.
- A build cache: each build pulls again (Docker Hub limits anonymous pulls per address).

## Security review (2026-11-22, of 0998aab)

An adversarial review found no escape onto the conductor host (links replaced by directories and back, whiteouts
of links, opaque directories under links, `/etc`, `/sbin` and `/root` linked to a canary, hard links through links:
the canary stayed untouched) and no connection to a non-public address. It found resource control weak; fixed:

1. High: links chained through links grew each entry's path to tens of KiB (memory without bound): resolved paths
   are capped at 4096 bytes and all paths at 256 MiB, and the build runs in a child process with an address-space
   limit.
2. High: a build's CPU work had no bound and starved the conductor's threads: the child process has a CPU limit and
   a lower priority, and is killed at the deadline or a cancel.
3. Medium: network reads had no total deadline: a manifest within 60 s, each blob at 32 KiB/s on average, and the
   child killed at `max_build_s`.
4. Medium: built images bypassed Glance's quotas: caps per project, and a deleted built template takes its image.
5. Medium: a conductor's death left the work directory and an uploaded image: the image id is recorded at the upload,
   and a restart deletes it and empties the work directory.
6. Low: a cancel after the last layer was ignored: every step checks it.
7. Low: a failure after the template was registered left it on a deleted image: the template is removed too.
8. Low: a timeout killed only the fakeroot shell: the whole session is killed.
9. Low: under Kolla the builder ran as root: the conductor image runs as `sandredu`, and fakeroot never tries the
   real chown.
11. Low: basic credentials followed the token service's redirects: stripped on another host, as the token is.
12. Low: the log cap counted characters: it counts bytes.
13. Low: the writer kept a descriptor per directory: at most 128, trimmed between operations.
14. Low: a whiteout named `.wh.` alone removed the root: ignored.
15. Hardening: `::/96`, `fec0::/10` and `3fff::/20` are not public; the credentials are sealed in the RPC cast;
    tenant strings reach the conductor's log as `repr`; the guest agent in the conductor is root's.

Regression tests: `tests/unit/test_template_builds.py` (`test_f*`); the unit-level ones (paths, the log in bytes,
the empty whiteout, the address ranges) fail on 0998aab and pass. Left as it is (reported): one build per project is
checked, then inserted, without a lock (two concurrent requests on MariaDB could both start); the build volume has no
size cap of its own; `deny_cidrs` and the limits are not set by the Kolla role.

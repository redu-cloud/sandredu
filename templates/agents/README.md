# The agents template

Ubuntu 24.04 with Node.js and three coding agents preinstalled: Claude Code (`claude`), Codex (`codex`) and OpenCode
(`opencode`), plus git, ripgrep, Python 3, build tools and the usual shell tools. Built with the same conversion as a
project's own template builds (`docs/oci-templates.md`): the image is built rootless with podman, saved as an OCI
archive, and turned into the root filesystem without running anything from it.

Status: the scripts are written (2026-11-22); the template was not built on this PC and is not in any cloud. Building
it downloads from the Ubuntu archive, nodejs.org and the npm registry (each the project's own source), and publishing
it is an operator's step (on redu's cloud, redu's call).

## Build

```sh
templates/agents/build.sh
```

Needs rootless podman, fakeroot, e2fsprogs, gpgv with Ubuntu's archive keyring, the guest agent built for
x86_64-unknown-linux-musl (CONTRIBUTING.md) and sandredu's venv (`.venv`). Pin the agents for a build you will publish:
`CLAUDE_CODE_VERSION=... CODEX_VERSION=... OPENCODE_VERSION=... templates/agents/build.sh` (the defaults take npm's
latest; `versions.txt` records what was installed). Output in `.cache/templates/agents/`: `rootfs.ext4`, `build.json`
(the image digest, sizes, sha256 of the root filesystem and of the guest agent) and `versions.txt`.

## Publish (operator)

The kernel is the guest kernel image the cloud's other templates use.

```sh
openstack image create --disk-format raw --container-format bare --public \
  --file .cache/templates/agents/rootfs.ext4 sandredu-agents-rootfs
openstack sandbox template create agents --rootfs <image id> --kernel <kernel image id> \
  --vcpus 2 --memory 2048 --disk 10 --public
```

(Or `POST /v1/templates` with `visibility` public, as an admin.) 2048 MiB is a proposal: the agents run Node.js and
an agent's tools; 1024 MiB works for one agent with light work (inferred, not measured).

## Use

The agents need their providers' credentials at run time: `ANTHROPIC_API_KEY` for Claude Code, `OPENAI_API_KEY` for
Codex, the provider's key for OpenCode. Give them in the create's `env`, or bind them to their hosts with a secret
(`docs/secrets.md`) so that the key never enters the sandbox. A terminal (`docs/terminal.md`) runs them
interactively.

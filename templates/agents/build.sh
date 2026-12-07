#!/usr/bin/env bash
# Build the agents template's root filesystem without host root (README.md):
#   1. the verified downloads: the Ubuntu 24.04 base tarball (SHA256SUMS, signed by the Ubuntu CD image key, gpgv)
#      and Node.js (nodejs.org's SHASUMS256.txt);
#   2. `podman build` (rootless) of the Containerfile: Ubuntu packages, Node.js, and Claude Code, Codex and OpenCode
#      from npm at the pinned versions;
#   3. `podman save --format oci-archive`, then the same conversion as the service's template builds
#      (`sandredu-manage template build-oci`, docs/oci-templates.md): nothing of the image runs, the guest agent is
#      added as /sbin/sandredu-guest, and rootfs.ext4 is written with owners kept (fakeroot, no root).
# Output: <cache>/templates/agents/{rootfs.ext4, build.json, versions.txt}
#
# Usage: templates/agents/build.sh
# Environment:
#   SANDREDU_CACHE       downloads, work and output (default: the main checkout's .cache)
#   GUEST_BIN            the guest agent (default: guest/target/x86_64-unknown-linux-musl/release/sandredu-guest)
#   CLAUDE_CODE_VERSION, CODEX_VERSION, OPENCODE_VERSION   npm versions to install (default: latest; versions.txt
#                        records what was installed: pin them for a rebuild)
#   NODE_VERSION         default v26.13.0
#   MIN_FREE_GB          disk that must stay free on the host after each step (default 30)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TOP="$(git -C "$HERE" rev-parse --show-toplevel)"
MAIN="$(cd "$(git -C "$HERE" rev-parse --path-format=absolute --git-common-dir)/.." && pwd)"
CACHE="${SANDREDU_CACHE:-$MAIN/.cache}"
GUEST_BIN="${GUEST_BIN:-$TOP/guest/target/x86_64-unknown-linux-musl/release/sandredu-guest}"
IMAGE="${IMAGE:-localhost/sandredu-agents:build}"
MIN_FREE_GB="${MIN_FREE_GB:-30}"
NODE_VERSION="${NODE_VERSION:-v26.13.0}"
NAME=agents
UBUNTU_BASE_URL="https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release"
UBUNTU_BASE="ubuntu-base-24.04.5-base-amd64.tar.gz"
BOOT_ARGS="console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet"
UBUNTU_KEYRING=/usr/share/keyrings/ubuntu-archive-keyring.gpg
NODE_TARBALL="node-$NODE_VERSION-linux-x64.tar.xz"
DL_UB="$CACHE/downloads/ubuntu-base-noble"
DL_NODE="$CACHE/downloads/node-$NODE_VERSION"
WORK="$CACHE/work/$NAME"
OUT="$CACHE/templates/$NAME"
PY="${PYTHON:-$TOP/.venv/bin/python}"

need_disk() {
    local free_gb
    free_gb=$(( $(df -Pk "$CACHE" | awk 'NR==2 {print $4}') / 1024 / 1024 ))
    if [ "$free_gb" -lt $(( MIN_FREE_GB + $1 )) ]; then
        echo "build.sh: ${free_gb} GB free; the next step needs about $1 GB and ${MIN_FREE_GB} GB must stay free" >&2
        exit 1
    fi
}

[ -x "$GUEST_BIN" ] || { echo "build.sh: no guest agent at $GUEST_BIN (build it first, see CONTRIBUTING.md)" >&2; exit 1; }
command -v fakeroot >/dev/null && command -v mke2fs >/dev/null \
    || { echo "build.sh: needs fakeroot and e2fsprogs" >&2; exit 1; }
mkdir -p "$DL_UB" "$DL_NODE" "$WORK" "$OUT"

# 1. downloads, verified
for f in SHA256SUMS SHA256SUMS.gpg; do
    [ -f "$DL_UB/$f" ] || curl -fsSL -o "$DL_UB/$f" "$UBUNTU_BASE_URL/$f"
done
gpgv --keyring "$UBUNTU_KEYRING" "$DL_UB/SHA256SUMS.gpg" "$DL_UB/SHA256SUMS"
if [ ! -f "$DL_UB/$UBUNTU_BASE" ]; then
    curl -fsSL -o "$DL_UB/$UBUNTU_BASE.part" "$UBUNTU_BASE_URL/$UBUNTU_BASE"
    mv -f "$DL_UB/$UBUNTU_BASE.part" "$DL_UB/$UBUNTU_BASE"
fi
(cd "$DL_UB" && grep " \*$UBUNTU_BASE\$" SHA256SUMS | sed 's/ \*/  /' | sha256sum -c -)
[ -f "$DL_NODE/SHASUMS256.txt" ] || curl -fsSL -o "$DL_NODE/SHASUMS256.txt" "https://nodejs.org/dist/$NODE_VERSION/SHASUMS256.txt"
if [ ! -f "$DL_NODE/$NODE_TARBALL" ]; then
    curl -fsSL -o "$DL_NODE/$NODE_TARBALL.part" "https://nodejs.org/dist/$NODE_VERSION/$NODE_TARBALL"
    mv -f "$DL_NODE/$NODE_TARBALL.part" "$DL_NODE/$NODE_TARBALL"
fi
(cd "$DL_NODE" && grep "  $NODE_TARBALL\$" SHASUMS256.txt | sha256sum -c -)

# 2. the image
rm -f "$OUT/rootfs.ext4" "$OUT/build.json" "$OUT/versions.txt"
need_disk 4
CTX="$WORK/context"
rm -rf "$CTX"; mkdir -p "$CTX"
cp -a "$HERE/Containerfile" "$HERE/apt" "$CTX/"
ln -f "$DL_UB/$UBUNTU_BASE" "$CTX/$UBUNTU_BASE" 2>/dev/null || cp -f "$DL_UB/$UBUNTU_BASE" "$CTX/$UBUNTU_BASE"
ln -f "$DL_NODE/$NODE_TARBALL" "$CTX/$NODE_TARBALL" 2>/dev/null || cp -f "$DL_NODE/$NODE_TARBALL" "$CTX/$NODE_TARBALL"
podman build --layers=false --pull=never --build-arg "UBUNTU_BASE=$UBUNTU_BASE" --build-arg "NODE_TARBALL=$NODE_TARBALL" \
    --build-arg "CLAUDE_CODE_VERSION=${CLAUDE_CODE_VERSION:-latest}" --build-arg "CODEX_VERSION=${CODEX_VERSION:-latest}" \
    --build-arg "OPENCODE_VERSION=${OPENCODE_VERSION:-latest}" -t "$IMAGE" -f "$CTX/Containerfile" "$CTX"
rm -rf "$CTX"
podman run --rm --network=none "$IMAGE" sh -c \
    'node --version; npm ls -g --depth=0 2>/dev/null; dpkg-query -W -f "\${Package} \${Version}\n"' >"$OUT/versions.txt"

# 3. the OCI archive and the conversion (the same code as the service's builds)
need_disk 4
ARCHIVE="$WORK/$NAME.oci.tar"
rm -f "$ARCHIVE"
podman save --format oci-archive -o "$ARCHIVE" "$IMAGE"
rm -rf "$WORK/out"
PYTHONPATH="$TOP" "$PY" -m sandredu.cmd.manage template build-oci "oci-archive:$ARCHIVE" --out "$WORK/out" \
    --guest-agent "$GUEST_BIN"
mv -f "$WORK/out/rootfs.ext4" "$WORK/out/build.json" "$OUT/"
rm -rf "$WORK/out" "$ARCHIVE"
# template.json as the other templates have it (redu's upgrade scripts read rootfs_sha256 and the size); the size is
# the one README.md registers it with
cat >"$OUT/template.json" <<EOF
{
  "name": "$NAME",
  "engine": "firecracker",
  "rootfs": "rootfs.ext4",
  "kernel": "the guest kernel image already in Glance (the one ubuntu-node uses): see README.md",
  "vcpus": 2,
  "memory_mb": 2048,
  "disk_gb": 10,
  "warmup": [],
  "rootfs_source": "$UBUNTU_BASE sha256 $(sha256sum "$DL_UB/$UBUNTU_BASE" | cut -d' ' -f1) (SHA256SUMS signature checked) + Ubuntu archive packages + $NODE_TARBALL sha256 $(sha256sum "$DL_NODE/$NODE_TARBALL" | cut -d' ' -f1) + npm: $(grep -oE '(@anthropic-ai/claude-code|@openai/codex|opencode-ai)@[0-9][^ ]*' "$OUT/versions.txt" | paste -sd' ')",
  "guest_agent_sha256": "$(sha256sum "$GUEST_BIN" | cut -d' ' -f1)",
  "rootfs_sha256": "$(sha256sum "$OUT/rootfs.ext4" | cut -d' ' -f1)",
  "boot_args": "$BOOT_ARGS",
  "built_at": "$(date -u +%FT%TZ)"
}
EOF
ls -la "$OUT"
echo "build.sh: image $IMAGE kept; remove it with: podman rmi $IMAGE"

#!/usr/bin/env bash
# Build the docker template's root filesystem without host root:
#   1. the verified download: the Ubuntu 24.04 base tarball (SHA256SUMS signed by the Ubuntu CD image key, gpgv);
#   2. `podman build` (rootless) of the Containerfile: Docker from the Ubuntu archive and the local busybox image;
#   3. a check of that image archive: podman loads it and runs a container from it with no network, in a podman
#      storage of its own under the work directory (removed after), so this PC's podman images are never touched;
#   4. `podman export` unpacked inside `podman unshare` (a user namespace where you are uid 0, so file owners are
#      kept), the guest agent added as /sbin/sandredu-guest (init), then `mkfs.ext4 -d` into rootfs.ext4.
# Output: <cache>/templates/docker/{rootfs.ext4, template.json, packages.txt}
# The kernel is not built here: the template reuses the guest kernel image already in Glance (README).
#
# Usage: templates/docker/build.sh
# Environment:
#   SANDREDU_CACHE   downloads, work and output (default: the main checkout's .cache, shared by its worktrees)
#   GUEST_BIN        the guest agent, with boot hooks (default: guest/target/x86_64-unknown-linux-musl/release/
#                    sandredu-guest of this checkout; build it first, see CONTRIBUTING.md)
#   IMAGE            the podman image to build (default: localhost/sandredu-docker:build)
#   BUILD_LAYERS     1 keeps podman's build cache between runs (faster rebuilds, more disk); default 0
#   MIN_FREE_GB      disk that must stay free on the host after each step (default 30)
#   IMAGE_ONLY       1 builds the podman image only, no root filesystem
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TOP="$(git -C "$HERE" rev-parse --show-toplevel)"
MAIN="$(cd "$(git -C "$HERE" rev-parse --path-format=absolute --git-common-dir)/.." && pwd)"
CACHE="${SANDREDU_CACHE:-$MAIN/.cache}"
GUEST_BIN="${GUEST_BIN:-$TOP/guest/target/x86_64-unknown-linux-musl/release/sandredu-guest}"
IMAGE="${IMAGE:-localhost/sandredu-docker:build}"
BUILD_LAYERS="${BUILD_LAYERS:-0}"
MIN_FREE_GB="${MIN_FREE_GB:-30}"
NAME=docker

UBUNTU_BASE_URL="https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release"
UBUNTU_BASE="ubuntu-base-24.04.5-base-amd64.tar.gz"
UBUNTU_KEYRING=/usr/share/keyrings/ubuntu-archive-keyring.gpg     # holds the Ubuntu CD image key (2012)
BOOT_ARGS="console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet"

DL_UB="$CACHE/downloads/ubuntu-base-noble"
WORK="$CACHE/work/$NAME"
OUT="$CACHE/templates/$NAME"

need_disk() {   # $1: GB the next step may write
    local free_gb
    free_gb=$(( $(df -Pk "$CACHE" | awk 'NR==2 {print $4}') / 1024 / 1024 ))
    if [ "$free_gb" -lt $(( MIN_FREE_GB + $1 )) ]; then
        echo "build.sh: ${free_gb} GB free; the next step needs about $1 GB and ${MIN_FREE_GB} GB must stay free" >&2
        exit 1
    fi
}

[ -x "$GUEST_BIN" ] || { echo "build.sh: no guest agent at $GUEST_BIN (build it first, see CONTRIBUTING.md)" >&2; exit 1; }
# the boot hooks are what start dockerd at boot: a guest agent without them would boot a template with no Docker
grep -q /etc/sandredu/boot.d "$GUEST_BIN" \
    || { echo "build.sh: $GUEST_BIN has no boot hooks (/etc/sandredu/boot.d); rebuild it from this checkout" >&2; exit 1; }
mkdir -p "$DL_UB" "$WORK" "$OUT"

# 1. the download, verified
curl -fsSL -o "$DL_UB/SHA256SUMS" "$UBUNTU_BASE_URL/SHA256SUMS"
curl -fsSL -o "$DL_UB/SHA256SUMS.gpg" "$UBUNTU_BASE_URL/SHA256SUMS.gpg"
gpgv --keyring "$UBUNTU_KEYRING" "$DL_UB/SHA256SUMS.gpg" "$DL_UB/SHA256SUMS"
if [ ! -f "$DL_UB/$UBUNTU_BASE" ]; then
    curl -fsSL -o "$DL_UB/$UBUNTU_BASE.part" "$UBUNTU_BASE_URL/$UBUNTU_BASE"
    mv -f "$DL_UB/$UBUNTU_BASE.part" "$DL_UB/$UBUNTU_BASE"
fi
(cd "$DL_UB" && grep " \*$UBUNTU_BASE\$" SHA256SUMS | sed 's/ \*/  /' | sha256sum -c -)

# 2. the image (the previous output goes first: it is rebuilt below, and the disk is needed)
rm -f "$OUT/rootfs.ext4" "$OUT/template.json"
need_disk 2
CTX="$WORK/context"
rm -rf "$CTX"; mkdir -p "$CTX"
cp -a "$HERE/Containerfile" "$HERE/apt" "$HERE/rootfs" "$HERE/tools" "$CTX/"
ln -f "$DL_UB/$UBUNTU_BASE" "$CTX/$UBUNTU_BASE" 2>/dev/null || cp -f "$DL_UB/$UBUNTU_BASE" "$CTX/$UBUNTU_BASE"
layers=false; [ "$BUILD_LAYERS" = 1 ] && layers=true
podman build --layers="$layers" --pull=never --build-arg "UBUNTU_BASE=$UBUNTU_BASE" -t "$IMAGE" -f "$CTX/Containerfile" "$CTX"
rm -rf "$CTX"
podman run --rm --network=none "$IMAGE" dpkg-query -W -f '${Package} ${Version}\n' >"$OUT/packages.txt"
DOCKER_VERSION=$(awk '$1=="docker.io" {print $2}' "$OUT/packages.txt")

# 3. the local image archive, loaded and run with no network by podman, in a storage of its own
ARCHIVE="$WORK/busybox.tar"
podman run --rm --network=none "$IMAGE" cat /usr/local/share/docker-images/busybox.tar >"$ARCHIVE"
LOCAL_TAGS=$(podman run --rm --network=none "$IMAGE" cat /usr/local/share/docker-images/busybox.tags | paste -sd' ')
ARCHIVE_SHA=$(sha256sum "$ARCHIVE" | cut -d' ' -f1)
PSTORE="$WORK/podman-check"
PRUN="${XDG_RUNTIME_DIR:-/tmp}/sandredu-check-$$"     # podman wants a run root of at most 50 characters
podman unshare rm -rf "$PSTORE" "$PRUN"
CHECK_PODMAN=(podman --root "$PSTORE" --runroot "$PRUN")
loaded=$("${CHECK_PODMAN[@]}" load -q -i "$ARCHIVE" | head -1)
ref=${loaded##* }                                   # "Loaded image: <name>" or "Loaded image(s): <name>"
out=$("${CHECK_PODMAN[@]}" run --rm --network=none "$ref" echo container-ran 2>"$WORK/archive-check.err") || true
podman unshare rm -rf "$PSTORE" "$PRUN"
[ "$out" = container-ran ] \
    || { echo "build.sh: a container from the archive did not run ($loaded): $(cat "$WORK/archive-check.err")" >&2; exit 1; }
echo "build.sh: the local image archive loads and a container from it runs with no network ($loaded)"
rm -f "$ARCHIVE" "$WORK/archive-check.err"

if [ "${IMAGE_ONLY:-0}" = 1 ]; then
    echo "build.sh: image $IMAGE built (IMAGE_ONLY=1: no root filesystem)"
    exit 0
fi

# 4. the root filesystem
need_disk 3
EXPORT_CTR="sandredu-docker-export-$$"
podman create --name "$EXPORT_CTR" --network=none "$IMAGE" /bin/true >/dev/null
trap 'podman rm -f "$EXPORT_CTR" >/dev/null 2>&1 || true' EXIT
# The step runs in the user namespace; its stdin is the exported container's tar.
UNSHARE_STEP=$(cat <<'EOS'
GUEST="$1"; WORK="$2"; OUT="$3"
R="$WORK/root"
rm -rf "$R"; mkdir -p "$R"
# device nodes cannot be made in a user namespace; the guest mounts devtmpfs on /dev at boot
tar -x -p --numeric-owner --exclude='./dev/*' --exclude='dev/*' -f - -C "$R"
install -m 0755 -o 0 -g 0 "$GUEST" "$R/sbin/sandredu-guest"
mkdir -p "$R/overlay" "$R/newroot" "$R/lower" "$R/root"
# podman leaves its own versions of these three; a sandbox's are set here (resolver: scripts/build-template.sh)
echo sandbox >"$R/etc/hostname"
printf '127.0.0.1 localhost\n127.0.1.1 sandbox\n::1 localhost ip6-localhost ip6-loopback\n' >"$R/etc/hosts"
rm -f "$R/etc/resolv.conf"; printf 'nameserver 169.254.0.1\n' >"$R/etc/resolv.conf"
: >"$R/etc/machine-id"
# Docker's data is never in the root filesystem: /var/lib/docker is only the mount point docker-start binds
rm -rf "$R/var/lib/docker" "$R/var/lib/containerd"; install -d -m 0710 "$R/var/lib/docker"
rm -rf "$R/var/cache/apt/archives/"*.deb "$R/var/lib/apt/lists/"* "$R/tmp/"* "$R/var/tmp/"*
# sanity: what the guest needs to boot and what starts Docker at boot
for f in sbin/sandredu-guest usr/bin/bash usr/local/bin/docker-start etc/sandredu/boot.d/50-docker usr/bin/dockerd \
         usr/bin/docker usr/bin/containerd usr/sbin/runc; do
    [ -x "$R/$f" ] || { echo "build.sh: $f missing in the root filesystem" >&2; exit 1; }
done
[ -s "$R/usr/local/share/docker-images/busybox.tar" ] || { echo "build.sh: no local image archive" >&2; exit 1; }
SIZE_MB=$(( $(du -sm "$R" | cut -f1) * 12 / 10 + 256 ))
rm -f "$OUT/rootfs.ext4"
mkfs.ext4 -q -F -L sandredu-root -O ^has_journal -d "$R" "$OUT/rootfs.ext4" "${SIZE_MB}M"
rm -rf "$R"
EOS
)
podman export "$EXPORT_CTR" | podman unshare bash -euo pipefail -c "$UNSHARE_STEP" unshare-step "$GUEST_BIN" "$WORK" "$OUT"
podman rm -f "$EXPORT_CTR" >/dev/null; trap - EXIT

cat >"$OUT/template.json" <<EOF
{
  "name": "$NAME",
  "engine": "firecracker",
  "rootfs": "rootfs.ext4",
  "kernel": "the guest kernel image already in Glance (the one ubuntu-node uses): see README.md",
  "vcpus": 2,
  "memory_mb": 2048,
  "disk_gb": 10,
  "warmup": [["/usr/local/bin/docker-start"]],
  "boot_hooks": ["/etc/sandredu/boot.d/50-docker"],
  "local_images": "$LOCAL_TAGS",
  "local_image_archive_sha256": "$ARCHIVE_SHA",
  "rootfs_source": "$UBUNTU_BASE sha256 $(sha256sum "$DL_UB/$UBUNTU_BASE" | cut -d' ' -f1) (SHA256SUMS signature checked) + Ubuntu archive packages (docker.io $DOCKER_VERSION); package list in packages.txt",
  "guest_agent_sha256": "$(sha256sum "$GUEST_BIN" | cut -d' ' -f1)",
  "rootfs_sha256": "$(sha256sum "$OUT/rootfs.ext4" | cut -d' ' -f1)",
  "boot_args": "$BOOT_ARGS",
  "built_at": "$(date -u +%FT%TZ)"
}
EOF
ls -la "$OUT"
du -sh --apparent-size "$OUT/rootfs.ext4"; du -sh "$OUT/rootfs.ext4"
echo "build.sh: image $IMAGE kept; remove it with: podman rmi $IMAGE"

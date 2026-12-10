#!/usr/bin/env bash
# Build a sandbox template rootfs without host root: Ubuntu 24.04 (official cloud squashfs, checksummed) + Node.js LTS
# (official tarball, checksummed) + the sandredu-guest agent as /sbin/sandredu-guest (init).
# Ownership is preserved by doing the unpack and mkfs inside `podman unshare` (a user namespace where the invoking user is uid 0).
# The cloud image ships OpenSSH's sshd (checked below), which sandredu starts with its own configuration when a
# sandbox's keys are set (docs/ssh.md); host keys are never baked in (each sandbox gets its own).
# Output: <cache>/templates/<name>/{rootfs.ext4,scratch.ext4,vmlinux,template.json}; template.json names rootfs_sha256
# (what redu's upgrade scripts check before an upload).
# Usage: scripts/build-template.sh [name]      (default name: ubuntu-24.04-node; redu's public template is ubuntu-node)
# Environment: SANDREDU_CACHE (downloads, work, output; default the main checkout's .cache, shared by its worktrees),
#   GUEST_BIN (default this checkout's musl build), MIN_FREE_GB (default 30)
set -euo pipefail
cd "$(dirname "$0")/.."
TOP="$(pwd)"
MAIN="$(cd "$(git rev-parse --path-format=absolute --git-common-dir)/.." && pwd)"
CACHE="${SANDREDU_CACHE:-$MAIN/.cache}"
MIN_FREE_GB="${MIN_FREE_GB:-30}"
NAME="${1:-ubuntu-24.04-node}"
NODE_VERSION="${NODE_VERSION:-v26.13.0}"
KERNEL="$CACHE/downloads/fc-ci-20261105-6ea6634994fa-0/vmlinux-6.18.56"
GUEST_BIN="${GUEST_BIN:-$TOP/guest/target/x86_64-unknown-linux-musl/release/sandredu-guest}"
UB="$CACHE/downloads/ubuntu-noble"
SQ="ubuntu-24.04-server-cloudimg-amd64.squashfs"
ND="$CACHE/downloads/node-$NODE_VERSION"
NT="node-$NODE_VERSION-linux-x64.tar.xz"
OUT="$CACHE/templates/$NAME"
WORK="$CACHE/work/$NAME"

[ -x "$GUEST_BIN" ] || { echo "build the guest agent first (see CONTRIBUTING.md)"; exit 1; }
free_gb=$(( $(df -Pk "$CACHE" | awk 'NR==2 {print $4}') / 1024 / 1024 ))
[ "$free_gb" -ge $(( MIN_FREE_GB + 6 )) ] || { echo "${free_gb} GB free: the build needs about 6 GB and ${MIN_FREE_GB} GB must stay free" >&2; exit 1; }
mkdir -p "$UB" "$ND" "$OUT" "$WORK"

# 1. downloads, verified
if [ ! -f "$UB/$SQ" ]; then
  curl -fsSL -o "$UB/$SQ.part" "https://cloud-images.ubuntu.com/releases/noble/release/$SQ"
  mv -f "$UB/$SQ.part" "$UB/$SQ"
fi
(cd "$UB" && grep " \*$SQ\$" SHA256SUMS | sed 's/ \*/  /' | sha256sum -c -)
[ -f "$ND/SHASUMS256.txt" ] || curl -fsSL -o "$ND/SHASUMS256.txt" "https://nodejs.org/dist/$NODE_VERSION/SHASUMS256.txt"
[ -f "$ND/$NT" ] || { curl -fsSL -o "$ND/$NT.part" "https://nodejs.org/dist/$NODE_VERSION/$NT" && mv -f "$ND/$NT.part" "$ND/$NT"; }
(cd "$ND" && grep "  $NT\$" SHASUMS256.txt | sha256sum -c -)
# Node.js 24+ binaries need libatomic.so.1, which the Ubuntu cloud image does not ship. Fetch the .deb from the
# Ubuntu archive: noble-updates' InRelease checked with the Ubuntu archive key (gpgv, the signed text only), the
# Packages index against its sha256 there, the .deb against its sha256 in the index (the review of 27 Nov: the index
# itself was not checked before).
DEBS="$CACHE/downloads/ubuntu-debs"; mkdir -p "$DEBS"
UB_DISTS="http://archive.ubuntu.com/ubuntu/dists/noble-updates"
curl -fsSL -o "$DEBS/InRelease" "$UB_DISTS/InRelease"
rm -f "$DEBS/Release"
gpgv --keyring /usr/share/keyrings/ubuntu-archive-keyring.gpg --output "$DEBS/Release" "$DEBS/InRelease"
PG_SHA=$(awk '/^SHA256:/ {s = 1; next} /^[^ ]/ {s = 0} s && $3 == "main/binary-amd64/Packages.gz" {print $1}' \
  "$DEBS/Release")
curl -fsSL -o "$DEBS/Packages.gz" "$UB_DISTS/main/binary-amd64/Packages.gz"
echo "$PG_SHA  $DEBS/Packages.gz" | sha256sum -c -
LA_LINE=$(gunzip -c "$DEBS/Packages.gz" \
  | awk -v RS= '/^Package: libatomic1\n/' | grep -E '^(Filename|SHA256):' | awk '{print $2}' | paste -sd' ')
LA_FILE=$(echo "$LA_LINE" | cut -d' ' -f1); LA_SHA=$(echo "$LA_LINE" | cut -d' ' -f2); LA_DEB="$DEBS/$(basename "$LA_FILE")"
[ -f "$LA_DEB" ] || curl -fsSL -o "$LA_DEB" "http://archive.ubuntu.com/ubuntu/$LA_FILE"
echo "$LA_SHA  $LA_DEB" | sha256sum -c -

# 2. unpack and customise inside the user namespace (the user = uid 0 there), then make the ext4 image
podman unshare bash -euo pipefail -s "$UB/$SQ" "$ND/$NT" "$GUEST_BIN" "$WORK" "$OUT" "$LA_DEB" <<'EOS'
SQ="$1"; NT="$2"; GUEST="$3"; WORK="$4"; OUT="$5"; LA_DEB="$6"
rm -rf "$WORK/root"
# character devices in /dev cannot be created in a user namespace; devtmpfs replaces /dev at boot anyway
unsquashfs -q -no-xattrs -ignore-errors -d "$WORK/root" "$SQ" >/dev/null 2>&1 || true
[ -x "$WORK/root/usr/bin/bash" ] || { echo "unsquashfs failed"; exit 1; }
R="$WORK/root"
tar -xJf "$NT" -C "$R/usr/local" --strip-components=1 --no-same-owner \
  --exclude='*/CHANGELOG.md' --exclude='*/README.md' --exclude='*/LICENSE' --exclude='*/include'
dpkg-deb -x "$LA_DEB" "$R"
install -m 0755 "$GUEST" "$R/sbin/sandredu-guest"
# SSH (docs/ssh.md): sandredu starts the image's own sshd with its configuration and the sandbox's host keys
[ -x "$R/usr/sbin/sshd" ] || { echo "the image has no /usr/sbin/sshd"; exit 1; }
rm -f "$R"/etc/ssh/ssh_host_*
mkdir -p "$R/overlay" "$R/newroot" "$R/lower" "$R/root"
echo sandbox > "$R/etc/hostname"
rm -f "$R/etc/resolv.conf"; printf 'nameserver 169.254.0.1\n' > "$R/etc/resolv.conf"
# services that make no sense inside a sandbox microVM (init is sandredu-guest, not systemd)
rm -rf "$R/var/lib/snapd" "$R/var/cache/apt/archives/"*.deb
chown -R 0:0 "$R/usr/local"
SIZE_MB=$(( $(du -sm "$R" | cut -f1) * 12 / 10 + 256 ))
rm -f "$OUT/rootfs.ext4"
mkfs.ext4 -q -F -L sandredu-root -O ^has_journal -d "$R" "$OUT/rootfs.ext4" "${SIZE_MB}M"
rm -f "$OUT/scratch.ext4"
mkfs.ext4 -q -F -L sandredu-scratch "$OUT/scratch.ext4" 4096M
rm -rf "$R"                      # the unpacked tree (about 2.5 GB) is in rootfs.ext4 now
EOS

cp -f "$KERNEL" "$OUT/vmlinux"
cat > "$OUT/template.json" <<EOF
{
  "name": "$NAME",
  "engine": "firecracker",
  "kernel": "vmlinux",
  "kernel_source": "firecracker-ci 20261105-6ea6634994fa-0 vmlinux-6.18.56 sha256 $(sha256sum "$KERNEL" | cut -d' ' -f1)",
  "rootfs": "rootfs.ext4",
  "scratch": "scratch.ext4",
  "rootfs_source": "$SQ sha256 $(sha256sum "$UB/$SQ" | cut -d' ' -f1) + $NT sha256 $(sha256sum "$ND/$NT" | cut -d' ' -f1) + $(basename "$LA_DEB") sha256 $LA_SHA",
  "guest_agent_sha256": "$(sha256sum "$GUEST_BIN" | cut -d' ' -f1)",
  "rootfs_sha256": "$(sha256sum "$OUT/rootfs.ext4" | cut -d' ' -f1)",
  "boot_args": "console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootfstype=ext4 init=/sbin/sandredu-guest quiet",
  "built_at": "$(date -u +%FT%TZ)"
}
EOF
ls -la "$OUT"
du -sh --apparent-size "$OUT"/*.ext4; du -sh "$OUT"/*.ext4

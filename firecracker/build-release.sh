#!/usr/bin/env bash
# Build the patched Firecracker release binary on Ubuntu 24.04 (a VM with passwordless sudo, or a container as root), as
# upstream builds releases: the toolchain the tree pins (rust-toolchain.toml, 1.97.0), target
# x86_64-unknown-linux-musl (static, with the release seccomp filters compiled in), profile release.
# Usage: build-release.sh SRC OUT
#   SRC: a Firecracker git repository that has tag v1.17.0 (95f868c); only read. What is built is that commit with the
#        patches in patches/ applied in their order, in a new directory, whatever SRC has checked out or changed.
#   OUT: where the binary and its sha256 go.
# Downloads (approved 21 Nov 2026): rustup-init and the toolchain from static.rust-lang.org (rustup-init checked
# against its published sha256; rustup checks every component against the channel manifest); musl-tools and
# libseccomp-dev from the Ubuntu archive. Crates from crates.io, pinned by Cargo.lock's checksums.
set -euo pipefail
SRC=$(realpath "${1:?SRC}"); OUT=$(realpath -m "${2:?OUT}")
PATCHES="$(dirname "$(realpath "$0")")/patches"
COMMIT=95f868c8e345b1cc8faccd1a3c910b4989dc3f58
NAME=firecracker-v1.17.0-redu2-x86_64
SUDO=$([ "$(id -u)" = 0 ] || echo sudo)
PKGS="musl-tools libseccomp-dev linux-libc-dev libclang-dev git curl ca-certificates cmake g++ file"
# shellcheck disable=SC2086
dpkg -s $PKGS >/dev/null 2>&1 || { $SUDO apt-get update -qq; $SUDO apt-get install -y -qq $PKGS; }
B=$(mktemp -d "${FC_BUILD_DIR:-${TMPDIR:-/tmp}}/fc-build.XXXXXX")
trap 'rm -rf "$B"' EXIT
git -c safe.directory='*' clone -q --no-checkout "$SRC" "$B/src"
git -C "$B/src" -c advice.detachedHead=false checkout -q "$COMMIT"
for p in "$PATCHES"/0*.patch; do
  echo "applying $(basename "$p")"
  git -C "$B/src" apply --index "$p"
done
# musl-gcc sees only musl's headers, and the C part of userfaultfd-sys includes the kernel's UAPI headers (linux/,
# asm/), which do not depend on the libc: a directory with only those, as upstream's build container has them
KH="$HOME/.cache/musl-kernel-headers"
mkdir -p "$KH"
ln -sfn /usr/include/linux "$KH/linux"
ln -sfn /usr/include/asm-generic "$KH/asm-generic"
ln -sfn /usr/include/x86_64-linux-gnu/asm "$KH/asm"
export CFLAGS_x86_64_unknown_linux_musl="-isystem $KH"
if ! [ -x "$HOME/.cargo/bin/rustup" ]; then
  d=$(mktemp -d)
  base=https://static.rust-lang.org/rustup/dist/x86_64-unknown-linux-gnu
  curl -fsSL -o "$d/rustup-init" "$base/rustup-init"
  curl -fsSL -o "$d/rustup-init.sha256" "$base/rustup-init.sha256"
  (cd "$d" && echo "$(cut -d' ' -f1 rustup-init.sha256)  rustup-init" | sha256sum -c -)
  echo "rustup-init sha256 $(sha256sum "$d/rustup-init" | cut -d' ' -f1)"
  chmod +x "$d/rustup-init"
  "$d/rustup-init" -y -q --profile minimal --default-toolchain none --no-modify-path
  rm -rf "$d"
fi
export PATH="$HOME/.cargo/bin:$PATH"
cd "$B/src"
rustup show active-toolchain || rustup toolchain install          # installs what rust-toolchain.toml pins
cargo build --release --target x86_64-unknown-linux-musl -p firecracker -j 4
mkdir -p "$OUT"
bin=build/cargo_target/x86_64-unknown-linux-musl/release/firecracker
install -m 0755 "$bin" "$OUT/$NAME"
# as upstream's release does: the debug info split into its own file, linked from the stripped binary
(cd "$OUT" && objcopy --only-keep-debug $NAME $NAME.debug \
  && objcopy --strip-debug --add-gnu-debuglink=$NAME.debug $NAME \
  && sha256sum $NAME > $NAME.sha256)
file "$OUT/$NAME"; cat "$OUT/$NAME.sha256"
rustc --version

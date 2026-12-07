#!/usr/bin/env bash
# Build the patched Firecracker release binary inside the test VM `sandredu-aio` (Ubuntu 24.04, passwordless sudo),
# as upstream builds releases: the toolchain the tree pins (rust-toolchain.toml, 1.97.0), target
# x86_64-unknown-linux-musl (static, with the release seccomp filters compiled in), profile release.
# Usage: build-release.sh SRC OUT
#   SRC: a Firecracker git tree at tag v1.17.0 (95f868c) whose only change is patches/0001 (checked here).
#   OUT: where the binary and its sha256 go.
# Downloads (approved 21 Nov 2026): rustup-init and the toolchain from static.rust-lang.org (rustup-init checked
# against its published sha256; rustup checks every component against the channel manifest); musl-tools and
# libseccomp-dev from the Ubuntu archive. Crates from crates.io, pinned by Cargo.lock's checksums.
set -euo pipefail
SRC=$(realpath "${1:?SRC}"); OUT=$(realpath -m "${2:?OUT}")
PATCH="$(dirname "$(realpath "$0")")/patches/0001-virtio-mem-region-within-host-address-reach.patch"
[ "$(git -C "$SRC" rev-parse HEAD)" = 95f868c8e345b1cc8faccd1a3c910b4989dc3f58 ] || { echo "SRC is not at v1.17.0"; exit 1; }
cmp -s <(git -C "$SRC" diff) "$PATCH" || { echo "SRC's changes are not exactly $PATCH"; exit 1; }

dpkg -s musl-tools libseccomp-dev linux-libc-dev >/dev/null 2>&1 \
  || { sudo apt-get update -qq; sudo apt-get install -y -qq musl-tools libseccomp-dev linux-libc-dev; }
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
cd "$SRC"
rustup show active-toolchain || rustup toolchain install          # installs what rust-toolchain.toml pins
cargo build --release --target x86_64-unknown-linux-musl -p firecracker -j 4
mkdir -p "$OUT"
bin=build/cargo_target/x86_64-unknown-linux-musl/release/firecracker
install -m 0755 "$bin" "$OUT/firecracker-v1.17.0-redu1-x86_64"
# as upstream's release does: the debug info split into its own file, linked from the stripped binary
(cd "$OUT" && objcopy --only-keep-debug firecracker-v1.17.0-redu1-x86_64 firecracker-v1.17.0-redu1-x86_64.debug \
  && objcopy --strip-debug --add-gnu-debuglink=firecracker-v1.17.0-redu1-x86_64.debug firecracker-v1.17.0-redu1-x86_64 \
  && sha256sum firecracker-v1.17.0-redu1-x86_64 > firecracker-v1.17.0-redu1-x86_64.sha256)
file "$OUT/firecracker-v1.17.0-redu1-x86_64"; cat "$OUT/firecracker-v1.17.0-redu1-x86_64.sha256"
rustc --version

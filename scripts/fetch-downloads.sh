#!/usr/bin/env bash
# Download the artifacts the local run needs, from official sources, and verify published checksums.
# Each artifact lands in its own directory under .cache/downloads/. Prints one line per artifact with its sha256.
set -euo pipefail
cd "$(dirname "$0")/.."
D=.cache/downloads
mkdir -p "$D"

FC_VERSION="${FC_VERSION:-v1.17.0}"
CH_VERSION="${CH_VERSION:-v54.0}"
UBUNTU_BASE="https://cloud-images.ubuntu.com/releases/noble/release"
UBUNTU_IMG="ubuntu-24.04-server-cloudimg-amd64.img"

fetch_firecracker() {
  local dir="$D/firecracker-$FC_VERSION"
  mkdir -p "$dir"
  local base="https://github.com/firecracker-microvm/firecracker/releases/download/$FC_VERSION"
  local tgz="firecracker-$FC_VERSION-x86_64.tgz"
  if [ ! -f "$dir/$tgz" ]; then
    curl -fsSL -o "$dir/$tgz.part" "$base/$tgz"
    mv -f "$dir/$tgz.part" "$dir/$tgz"
  fi
  curl -fsSL -o "$dir/$tgz.sha256.txt" "$base/$tgz.sha256.txt"
  (cd "$dir" && sha256sum -c "$tgz.sha256.txt")
  echo "firecracker $FC_VERSION sha256 $(sha256sum "$dir/$tgz" | cut -d' ' -f1)"
}

fetch_ubuntu() {
  local dir="$D/ubuntu-noble"
  mkdir -p "$dir"
  curl -fsSL -o "$dir/SHA256SUMS" "$UBUNTU_BASE/SHA256SUMS"
  if [ ! -f "$dir/$UBUNTU_IMG" ]; then
    curl -fsSL -o "$dir/$UBUNTU_IMG.part" "$UBUNTU_BASE/$UBUNTU_IMG"
    mv -f "$dir/$UBUNTU_IMG.part" "$dir/$UBUNTU_IMG"
  fi
  (cd "$dir" && grep " \*$UBUNTU_IMG\$" SHA256SUMS | sed 's/ \*/  /' | sha256sum -c -)
  echo "ubuntu $UBUNTU_IMG sha256 $(sha256sum "$dir/$UBUNTU_IMG" | cut -d' ' -f1)"
}

fetch_cloud_hypervisor() {
  # The release has no checksum file; GitHub publishes each asset's sha256 digest in the release API.
  local dir="$D/cloud-hypervisor-$CH_VERSION"
  mkdir -p "$dir"
  local repo="cloud-hypervisor/cloud-hypervisor" asset="cloud-hypervisor-static"
  if [ ! -f "$dir/$asset" ]; then
    curl -fsSL -o "$dir/$asset.part" "https://github.com/$repo/releases/download/$CH_VERSION/$asset"
    mv -f "$dir/$asset.part" "$dir/$asset"
  fi
  local want
  want=$(curl -fsSL "https://api.github.com/repos/$repo/releases/tags/$CH_VERSION" | python3 -c '
import json, sys
for a in json.load(sys.stdin)["assets"]:
    if a["name"] == sys.argv[1]:
        print((a.get("digest") or "").removeprefix("sha256:"))
' "$asset")
  [ -n "$want" ] || { echo "no published digest for $asset" >&2; return 1; }
  echo "$want  $dir/$asset" | sha256sum -c -
  install -m 0755 "$dir/$asset" .cache/bin/cloud-hypervisor
  echo "cloud-hypervisor $CH_VERSION sha256 $want"
}
case "${1:-all}" in
  firecracker) fetch_firecracker ;;
  ubuntu) fetch_ubuntu ;;
  cloud-hypervisor) fetch_cloud_hypervisor ;;
  all) fetch_firecracker; fetch_ubuntu; fetch_cloud_hypervisor ;;
esac

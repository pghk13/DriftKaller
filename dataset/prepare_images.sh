#!/usr/bin/env bash
# Build the QEMU rootfs disks and SSH keys into ./images.
# This runs dataset/create-image.sh (syzkaller's debootstrap image builder).
# It does not symlink to another checkout. Needs sudo, debootstrap, and network.
# arm64 also needs qemu-user-static.
#
#   ./prepare_images.sh              # amd64 bullseye + arm64 bookworm
#   ./prepare_images.sh amd64        # one arch
#   SIZE_MB=4096 ./prepare_images.sh amd64
#
# Outputs:
#   images/linux-amd64.img
#   images/linux-amd64.img.key
#   images/linux-arm64.img
#   images/linux-arm64.id_rsa
set -euo pipefail
cd "$(dirname "$0")"

# debootstrap outlives the default sudo timestamp. Refresh it in this tty.
if ! sudo -n -v 2>/dev/null; then
  sudo -A -v
fi
( while true; do sudo -n -v; sleep 20; done ) >/dev/null 2>&1 &
sudo_keep=$!
trap 'kill "$sudo_keep" 2>/dev/null || true' EXIT

SIZE_MB=${SIZE_MB:-2048}
want=${1:-all}

build_one() {
  local arch=$1 debarch=$2 release=$3 img_name=$4 key_name=$5
  local out_img=images/$img_name
  local out_key=images/$key_name
  if [[ -f $out_img && ! -L $out_img && -f $out_key && ! -L $out_key ]]; then
    echo "already there: $out_img"
    return 0
  fi
  # A symlink here would make the builder overwrite the link target.
  rm -f "$out_img" "$out_key"
  local work
  work=$(mktemp -d "${TMPDIR:-/tmp}/dataset-image.XXXXXX")
  echo "create $release $debarch -> $out_img (${SIZE_MB}M)"
  echo "  workdir $work"
  (
    cd "$work"
    # Prefer the cached sudo timestamp. Ask once if it has expired.
    sudo() { command sudo -n "$@" || command sudo -A "$@"; }
    export -f sudo
    bash "$OLDPWD/create-image.sh" -a "$arch" -d "$release" -s "$SIZE_MB" -o linux-guest
  )
  mkdir -p images
  mv "$work/linux-guest.img" "$out_img"
  mv "$work/linux-guest.id_rsa" "$out_key"
  chmod 600 "$out_key"
  rm -f "$work/linux-guest.id_rsa.pub"
  sudo rm -rf "$work/linux-guest" "$work"
  echo "wrote $out_img"
  echo "wrote $out_key"
}

case "$want" in
  all)
    build_one x86_64 amd64 bullseye linux-amd64.img linux-amd64.img.key
    build_one aarch64 arm64 bookworm linux-arm64.img linux-arm64.id_rsa
    ;;
  amd64)
    build_one x86_64 amd64 bullseye linux-amd64.img linux-amd64.img.key
    ;;
  arm64)
    build_one aarch64 arm64 bookworm linux-arm64.img linux-arm64.id_rsa
    ;;
  *)
    echo "usage: $0 [all|amd64|arm64]" >&2
    exit 2
    ;;
esac

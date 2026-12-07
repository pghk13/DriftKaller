#!/usr/bin/env bash
# Clone the bare upstream and downstream distro kernel git repositories.
# Run from this directory. Each repo is ./<distro>/<distro>.git.
# An existing bare repo is left in place.
#
#   ./prepare_dataset.sh
set -euo pipefail
cd "$(dirname "$0")"

clone_one() {
  local distro=$1 url=$2
  local dest=./$distro/$distro.git
  if [[ -d $dest ]]; then
    local origin
    origin=$(git --git-dir "$dest" config --get remote.origin.url || true)
    echo "already there: $dest"
    echo "  $origin"
    return 0
  fi
  mkdir -p "./$distro"
  echo "clone $url"
  echo "  -> $dest"
  git clone --bare "$url" "$dest"
}

clone_one ubuntu 'https://git.launchpad.net/~ubuntu-kernel/ubuntu/+source/linux/+git/jammy'
clone_one debian 'https://salsa.debian.org/kernel-team/linux.git'
clone_one fedora 'https://gitlab.com/cki-project/kernel-ark.git'
clone_one suse   'https://github.com/SUSE/kernel.git'
clone_one linux  'https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git'

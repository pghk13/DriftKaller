#!/usr/bin/env bash
# Checkout the target_tag recorded in dataset/dataset.json.
# target_tag.py only looks the tag up. This script extracts it.
#
# ./checkout.sh <distro> <bug_id> [--force] [--dataset dataset/dataset.json]
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

main() {
  force=0
  dataset_file=""
  args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --force) force=1; shift ;;
      --dataset)
        dataset_file=${2:-}
        if [[ -z $dataset_file ]]; then
          echo "--dataset needs a path" >&2
          return 2
        fi
        shift 2
        ;;
      -h|--help)
        echo "usage: $0 [distro] <bug_id> [--force] [--dataset FILE]"
        echo "distro: ubuntu debian fedora suse linux"
        exit 0
        ;;
      -*) echo "unknown option: $1" >&2; return 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done

  if [[ ${#args[@]} -lt 1 || ${#args[@]} -gt 2 ]]; then
    echo "usage: $0 [distro] <bug_id> [--force] [--dataset FILE]" >&2
    exit 2
  fi

  bug_id=${args[-1]}
  if [[ ! $bug_id =~ ^[[:xdigit:]]{20}$ ]]; then
    echo "invalid bug_id: $bug_id" >&2
    return 2
  fi
  dataset=$here
  tag_args=()
  if [[ -n $dataset_file ]]; then
    tag_args+=(--dataset "$dataset_file")
  fi
  if ! lines=$(python3 "$here/target_tag.py" "${tag_args[@]}" "${args[@]}"); then
    exit 1
  fi
  while read -r distro arch tag; do
    [[ -n ${distro:-} ]] || continue
    checkout_one "$distro" "$arch" "$tag" || return 1
  done <<<"$lines"
}

debian_upstream_version() {
  local tag=$1
  if [[ $tag =~ ^debian/([0-9]+\.[0-9]+\.[0-9]+)(-|$) ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
    return 0
  fi
  echo "cannot parse upstream version from tag $tag" >&2
  return 1
}

# debian.git only stores debian/. The compilable tree is the kernel.org
# tarball for the version in the tag, plus that tag's debian/ and its patches.
checkout_debian() {
  local mirror=$1 tag=$2 dest=$3
  local ver url tar cache
  ver=$(debian_upstream_version "$tag") || return 1
  if ! command -v quilt >/dev/null; then
    echo "need quilt to apply debian patches: sudo apt install quilt" >&2
    return 1
  fi
  cache=$dataset/debian/upstream
  tar=$cache/linux-${ver}.tar.xz
  url=https://cdn.kernel.org/pub/linux/kernel/v${ver%%.*}.x/linux-${ver}.tar.xz
  mkdir -p "$cache" || return 1
  if [[ ! -f $tar ]]; then
    echo "  upstream $url"
    if ! curl -fL --retry 3 -o "$tar.partial" "$url"; then
      rm -f "$tar.partial"
      echo "download failed: $url" >&2
      return 1
    fi
    mv "$tar.partial" "$tar" || return 1
  fi
  if ! pv -N upstream "$tar" | tar -xJ -C "$dest" --strip-components=1; then
    echo "extract $tar failed" >&2
    return 1
  fi
  if ! git --git-dir "$mirror" archive --format=tar "$tag" debian | tar -x -C "$dest"; then
    echo "git archive $tag debian failed" >&2
    return 1
  fi
  if ! (
    cd "$dest"
    QUILT_PATCHES="$dest/debian/patches" QUILT_PC=.pc quilt push --quiltrc - -a -q --fuzz=0
  ); then
    echo "debian patches failed for $tag" >&2
    return 1
  fi
}

checkout_one() {
  local distro=$1 arch=$2 tag=$3
  local mirror=$dataset/$distro/$distro.git
  local dest=$dataset/$distro/${bug_id}_${arch}

  local commit
  case "$arch" in amd64|arm64) ;; *) echo "unsupported arch: $arch" >&2; return 1 ;; esac
  if [[ $force -eq 0 && -f $dest/Makefile && -d $dest/arch ]]; then
    write_distro_config "$distro" "$arch" "$dest" "$tag" || return 1
    echo "ready: $dest"
    return 0
  fi
  if [[ ! -d $mirror ]]; then
    echo "missing full-history git: $mirror" >&2
    return 1
  fi
  if ! commit=$(git --git-dir "$mirror" rev-parse --verify "${tag}^{commit}"); then
    echo "tag $tag not in $mirror" >&2
    return 1
  fi

  if ! command -v pv >/dev/null; then
    echo "need pv to show progress: sudo apt install pv" >&2
    return 1
  fi

  echo "checkout $distro $bug_id"
  echo "  tag $tag"
  echo "  -> $dest"
  rm -rf "$dest" || return 1
  mkdir -p "$dest" || return 1
  if [[ $distro == debian ]]; then
    if ! checkout_debian "$mirror" "$tag" "$dest"; then
      rm -rf "$dest"
      return 1
    fi
  elif ! git --git-dir "$mirror" archive --format=tar "$commit" | pv -N "$distro" | tar -x -C "$dest"; then
    rm -rf "$dest"
    echo "git archive $tag failed" >&2
    return 1
  fi
  if [[ ! -f $dest/Makefile || ! -d $dest/arch ]]; then
    rm -rf "$dest"
    echo "tree incomplete after checkout: $dest" >&2
    return 1
  fi
  if ! write_distro_config "$distro" "$arch" "$dest" "$tag"; then
    echo "source preserved for retry: $dest" >&2
    return 1
  fi
  echo "done $dest"
}

write_distro_config() (
  # A private config file prevents errors from replacing a working .config.
  local distro=$1 arch=$2 dest=$3 tag=$4 work out symbol=CONFIG_X86_64
  [[ $arch != arm64 ]] || symbol=CONFIG_ARM64
  if [[ -s $dest/.config ]]; then
    if ! grep -qx "${symbol}=y" "$dest/.config"; then
      echo "existing .config does not enable $symbol" >&2
      return 1
    fi
    echo "config already there: $dest/.config"
    return 0
  fi
  work=$(mktemp -d "$dest/.config-stage.XXXXXX") || return 1
  trap 'rm -rf "$work"' EXIT
  out=$work/.config
  echo "  config $distro $arch"
  case "$distro" in
    ubuntu) write_ubuntu_config "$arch" "$dest" "$out" ;;
    debian) write_debian_config "$arch" "$dest" "$out" ;;
    fedora) write_fedora_config "$arch" "$dest" "$out" ;;
    suse) write_suse_config "$arch" "$dest" "$tag" "$out" ;;
    linux) write_linux_config "$arch" "$dest" "$out" ;;
    *) echo "unknown distro $distro" >&2; return 1 ;;
  esac || return 1
  if ! grep -q '^CONFIG_[A-Z0-9_]*=' "$out"; then
    echo "empty or invalid distro config: $distro $tag" >&2
    return 1
  fi
  python3 "$here/config.py" finish "$dest" "$arch" "$out" || return 1
  if ! grep -qx "${symbol}=y" "$out"; then
    echo "generated config does not enable $symbol" >&2
    return 1
  fi
  mv "$out" "$dest/.config"
)

write_ubuntu_config() {
  local arch=$1 dest=$2 out=$3
  local script=$dest/debian/scripts/misc/annotations
  local data=$dest/debian.master/config/annotations
  local config=$dest/debian.master/config
  if [[ -f $config/config.common.ubuntu ]]; then
    # Old Jammy tags use config fragments; annotations is not the full config.
    local fragments=("$config/config.common.ubuntu" "$config/$arch/config.common.$arch"
                     "$config/$arch/config.flavour.generic")
    local fragment
    for fragment in "${fragments[@]}"; do
      [[ -f $fragment ]] || { echo "missing Ubuntu fragment: $fragment" >&2; return 1; }
    done
    [[ ! -f $config/OVERRIDES ]] || fragments+=("$config/OVERRIDES")
    cat "${fragments[@]}" > "$out" || return 1
    return
  fi
  if [[ ! -f $script || ! -f $data ]]; then
    echo "ubuntu: missing annotations" >&2
    return 1
  fi
  python3 "$script" -f "$data" --arch "$arch" --flavour generic --export > "$out"
}

write_debian_config() {
  local arch=$1 dest=$2 out=$3
  python3 "$here/config.py" debian "$dest" "$arch" "$out"
}

write_fedora_config() {
  local arch=$1 dest=$2 out=$3
  local fedarch
  case "$arch" in
    amd64) fedarch=x86_64 ;;
    arm64) fedarch=aarch64 ;;
    *) echo "fedora: unknown arch $arch" >&2; return 1 ;;
  esac
  local script=$dest/redhat/configs/build_configs.sh
  if [[ ! -f $script ]]; then
    echo "fedora: missing redhat/configs/build_configs.sh" >&2
    return 1
  fi
  # build_configs.sh is normally called by redhat/Makefile with exported
  # variables. Supply them explicitly for an archived tree without .git.
  local build_args=(kernel fedora)
  if grep -q '^SUBARCH=' "$script"; then
    build_args=(kernel "$fedarch" fedora)
  fi
  if ! ( cd "$dest/redhat/configs" &&
      RHTEST= ARCH_MACH="$fedarch" RHJOBS=1 ENABLE_WERROR= count=1 \
      ./build_configs.sh "${build_args[@]}" ); then
    echo "fedora: build_configs.sh failed" >&2
    return 1
  fi
  local generated=$dest/redhat/configs/kernel-${fedarch}-fedora.config
  if [[ ! -s $generated ]]; then
    echo "fedora: missing $generated" >&2
    return 1
  fi
  cp "$generated" "$out"
}

write_suse_config() {
  local arch=$1 dest=$2 tag=$3 out=$4
  local cfg
  case "$arch" in
    amd64) cfg=x86_64 ;;
    arm64) cfg=arm64 ;;
    *) echo "suse: unknown arch $arch" >&2; return 1 ;;
  esac
  # Resolve the config tag before downloading, including annotated tags.
  local refs config_commit url
  refs=$(git ls-remote https://github.com/openSUSE/kernel-source.git \
    "refs/tags/$tag" "refs/tags/$tag^{}") || return 1
  config_commit=$(printf '%s\n' "$refs" | awk '
    /\^\{\}$/ { peeled=$1 } { if (NF == 2) direct=$1 }
    END { print (peeled ? peeled : direct) }')
  if [[ ! $config_commit =~ ^[0-9a-f]{40}$ ]]; then
    echo "suse: no kernel-source tag $tag" >&2
    return 1
  fi
  url=https://raw.githubusercontent.com/openSUSE/kernel-source/${config_commit}/config/${cfg}/default
  echo "  $url"
  if ! curl -fsSL --retry 3 -o "$out" "$url"; then
    echo "suse tag $tag has no ${cfg} shipping config" >&2
    return 1
  fi
}

write_linux_config() {
  local arch=$1 dest=$2 out=$3
  local syz_cfg=$dataset/assets/$bug_id/inputs/kernel.config
  if [[ -s $syz_cfg ]]; then
    cp "$syz_cfg" "$out"
    return 0
  fi
  local karch=x86
  [[ $arch != arm64 ]] || karch=arm64
  make -C "$dest" ARCH="$karch" KCONFIG_CONFIG="$out" defconfig
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  main "$@"
fi

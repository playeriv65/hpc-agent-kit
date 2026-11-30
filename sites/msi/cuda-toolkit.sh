#!/usr/bin/env bash
set -euo pipefail

# Materialize a CUDA toolkit on an MSI GPU node from NVIDIA's redistributable
# archives. See cuda-toolkit.env for why MSI needs this at
# all; the short version is that the newest CUDA module on this cluster cannot
# compile FlashInfer, and the cu129 wheels do not ship nvcc.
#
# Usage:
#   cuda-toolkit ensure   Build the toolkit if absent, then print CUDA_HOME
#   cuda-toolkit path     Print CUDA_HOME without building
#   cuda-toolkit doctor   Verify an existing toolkit
#
# `ensure` is idempotent: a toolkit whose nvcc already reports the configured
# version is reused, so it costs one nvcc invocation on later allocations.

config_file="${MSI_CUDA_TOOLKIT_ENV:-$HOME/.config/msi-allocate/cuda-toolkit.env}"
[[ -r "$config_file" ]] || {
  printf 'Missing CUDA toolkit config: %s\n' "$config_file" >&2
  exit 2
}
set -a
# shellcheck disable=SC1090
source "$config_file"
set +a

: "${MSI_CUDA_REDIST_RELEASE:?set MSI_CUDA_REDIST_RELEASE}"
: "${MSI_CUDA_TOOLKIT_VERSION:?set MSI_CUDA_TOOLKIT_VERSION}"

local_base="${MSI_LOCAL_BASE:?MSI_LOCAL_BASE names the job-local directory}"
toolchain_root="$local_base/toolchain"
cuda_home="$toolchain_root/cuda-$MSI_CUDA_TOOLKIT_VERSION"
download_dir="$toolchain_root/redist-$MSI_CUDA_REDIST_RELEASE"
manifest="$download_dir/redistrib_$MSI_CUDA_REDIST_RELEASE.json"
redist_base="https://developer.download.nvidia.com/compute/cuda/redist"

# The toolkit is only usable if nvcc runs and reports the configured version. A
# partially extracted tree would otherwise be reused and fail much later, in
# the middle of a FlashInfer JIT build inside a timed experiment.
toolkit_is_current() {
  local reported
  [[ -x "$cuda_home/bin/nvcc" ]] || return 1
  reported="$("$cuda_home/bin/nvcc" --version 2>/dev/null |
    sed -n 's/.*, V\([0-9.]\{1,\}\)$/\1/p' | tail -n 1)"
  [[ "$reported" == "$MSI_CUDA_TOOLKIT_VERSION" ]]
}

expose_cccl_headers() {
  # CUDA 13 moves CCCL below include/cccl; existing extension include paths
  # still expect cub/, thrust/ and cuda/ directly below CUDA_HOME/include.
  local directory
  for directory in cub thrust cuda nv; do
    if [[ -d "$cuda_home/include/cccl/$directory" && ! -e "$cuda_home/include/$directory" ]]; then
      ln -s "cccl/$directory" "$cuda_home/include/$directory"
    fi
  done
}

require_headers() {
  local header
  for header in cuda_runtime.h crt/host_config.h cub/cub.cuh curand.h cublas_v2.h; do
    [[ -e "$cuda_home/include/$header" ]] || {
      printf 'CUDA toolkit is missing %s\n' "include/$header" >&2
      return 1
    }
  done
}

fetch_component() {
  local component="$1" mode="$2" relative_path checksum archive top
  relative_path="$(python3 - "$manifest" "$component" <<'PY'
import json
import sys

manifest, component = sys.argv[1], sys.argv[2]
with open(manifest, encoding="utf-8") as handle:
    payload = json.load(handle)
entry = payload.get(component, {}).get("linux-x86_64")
if not entry:
    raise SystemExit(f"{component} has no linux-x86_64 build in {manifest}")
print(entry["relative_path"])
print(entry.get("sha256", ""))
PY
)"
  checksum="$(sed -n 2p <<<"$relative_path")"
  relative_path="$(sed -n 1p <<<"$relative_path")"
  archive="$download_dir/$(basename -- "$relative_path")"
  if [[ ! -f "$archive" ]]; then
    curl -sSfL -o "$archive.part" "$redist_base/$relative_path"
    mv -f "$archive.part" "$archive"
  fi
  # NVIDIA publishes a sha256 per archive in the same manifest that named it.
  # Verifying it here is what makes an interrupted or truncated download fail
  # now rather than as a confusing compiler error later.
  if [[ -n "$checksum" ]]; then
    printf '%s  %s\n' "$checksum" "$archive" | sha256sum -c --status || {
      printf 'Checksum mismatch for %s\n' "$archive" >&2
      return 1
    }
  fi
  top="$(basename -- "${archive%.tar.xz}")"
  if [[ "$mode" == include-only ]]; then
    tar -xJf "$archive" -C "$cuda_home" --strip-components=1 "$top/include"
  else
    tar -xJf "$archive" -C "$cuda_home" --strip-components=1
  fi
}

build_toolkit() {
  local component
  mkdir -p "$cuda_home" "$download_dir"
  if [[ ! -f "$manifest" ]]; then
    curl -sSfL -o "$manifest.part" \
      "$redist_base/redistrib_$MSI_CUDA_REDIST_RELEASE.json"
    mv -f "$manifest.part" "$manifest"
  fi
  for component in ${MSI_CUDA_FULL_COMPONENTS:-}; do
    fetch_component "$component" full
  done
  for component in ${MSI_CUDA_INCLUDE_ONLY_COMPONENTS:-}; do
    fetch_component "$component" include-only
  done
  # Some archives lay libraries down under lib/ while build systems written for
  # a system CUDA install look for lib64/.
  [[ -e "$cuda_home/lib64" ]] || ln -sfn lib "$cuda_home/lib64"
}

case "${1:-ensure}" in
  path)
    printf '%s\n' "$cuda_home"
    ;;
  doctor)
    toolkit_is_current || {
      printf 'No usable CUDA %s toolkit at %s\n' \
        "$MSI_CUDA_TOOLKIT_VERSION" "$cuda_home" >&2
      exit 1
    }
    require_headers
    printf 'MSI_CUDA_TOOLKIT_OK %s %s\n' "$cuda_home" "$MSI_CUDA_TOOLKIT_VERSION"
    ;;
  ensure)
    if ! toolkit_is_current; then
      build_toolkit
      toolkit_is_current || {
        printf 'Built toolkit does not report CUDA %s: %s\n' \
          "$MSI_CUDA_TOOLKIT_VERSION" "$cuda_home" >&2
        exit 1
      }
    fi
    expose_cccl_headers
    require_headers
    printf '%s\n' "$cuda_home"
    ;;
  *)
    printf 'Usage: cuda-toolkit [ensure|path|doctor]\n' >&2
    exit 2
    ;;
esac

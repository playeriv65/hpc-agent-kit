#!/usr/bin/env bash
# Site toolchain step shared by workspace bootstrap and batch jobs.
#
# Usage: toolchain env --kind gpu|cpu --local-dir DIR
#
# Prints the job environment as KEY=VALUE lines with literal values. Callers
# export them (batch jobs) or publish them to the compute tmux (workspaces).
set -euo pipefail
config_dir="${MSI_ALLOCATE_CONFIG_DIR:-$HOME/.config/msi-allocate}"
core_bin="${HPC_CORE_BIN:?HPC_CORE_BIN is set by allocate.env}"
kind='' local_dir=''
[[ "${1:-}" == env ]] || { printf 'Usage: toolchain env --kind gpu|cpu --local-dir DIR\n' >&2; exit 2; }
shift
while (($#)); do
  case "$1" in
    --kind) kind="$2"; shift 2 ;;
    --local-dir) local_dir="$2"; shift 2 ;;
    *) printf 'toolchain: unknown option %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ "$kind" == gpu || "$kind" == cpu ]] || { printf 'toolchain: --kind must be gpu or cpu\n' >&2; exit 2; }
[[ "$local_dir" == /* ]] || { printf 'toolchain: --local-dir must be absolute\n' >&2; exit 2; }

printf 'HPC_LOCAL_DIR=%s\nMSI_LOCAL_BASE=%s\n' "$local_dir" "$local_dir"

# MSI nodes carry no CUDA toolkit, so the settings that keep vLLM off its JIT
# paths, and the cache locations that keep large artifacts on the job-local
# disk, belong to every process rather than to individual commands. Values may
# reference $MSI_LOCAL_BASE; nothing else is expanded, so a stray line in this
# file cannot execute anything.
runtime_env="$config_dir/runtime.env"
if [[ -r "$runtime_env" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}" value="${line#*=}"
    value="${value//\$MSI_LOCAL_BASE/$local_dir}"
    case "$key" in
      *_CACHE_DIR|HF_HOME|HF_HUB_CACHE|HF_DATASETS_CACHE|VLLM_CACHE_ROOT) mkdir -p "$value" ;;
    esac
    printf '%s=%s\n' "$key" "$value"
  done < "$runtime_env"
  printf 'MSI_ALLOCATE_RUNTIME_READY=1\n'
fi

# The newest CUDA module on MSI cannot compile FlashInfer, so the toolkit that
# matches the locked PyTorch cu129 build is materialized once per GPU job. The
# host compiler module is only named here, not loaded: loading it would put a
# newer libstdc++ on LD_LIBRARY_PATH for every process, so each repository
# launcher applies MSI_HOST_COMPILER_MODULE itself. CPU jobs skip this step.
toolkit_env="$config_dir/cuda-toolkit.env"
if [[ "$kind" == gpu && -r "$toolkit_env" ]]; then
  mkdir -p "$HOME/logs/msi"
  toolkit_log="$HOME/logs/msi/cuda-toolkit-${SLURM_JOB_ID:-manual}.log"
  if cuda_home="$(timeout -k 10 "${MSI_TOOLCHAIN_TIMEOUT_SECONDS:-180}" env MSI_LOCAL_BASE="$local_dir" \
      "$core_bin/cuda-toolkit" ensure 2>"$toolkit_log")"; then
    module="$(sed -n 's/^MSI_CUDA_HOST_COMPILER_MODULE=//p' "$toolkit_env" | tail -n 1)"
    printf 'CUDA_HOME=%s\nMSI_CUDA_HOME=%s\nMSI_HOST_COMPILER_MODULE=%s\nMSI_TOOLCHAIN_READY=1\n' \
      "$cuda_home" "$cuda_home" "$module"
  else
    # Work that does not JIT-compile still runs; report and continue.
    printf 'toolchain: cuda-toolkit failed; see %s\n' "$toolkit_log" >&2
  fi
fi

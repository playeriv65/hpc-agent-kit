#!/usr/bin/env bash
# Batch-job runner: the workspace boot steps without tmux, autosave or keepalive.
#
# Usage: job-run --kind gpu|cpu --name NAME [--chdir DIR] [--checkpoint-dir DIR] -- COMMAND [ARG...]
#
# The command's failure ends the job at once. Outputs written below
# $HPC_OUTPUT_DIR on local disk are copied to persistent storage however the
# job ends. With --checkpoint-dir, SIGUSR1 from Slurm (--signal=B:USR1@N) is
# forwarded to the command so it can write a checkpoint before the deadline.
set -euo pipefail
config="${@PREFIX@_ALLOCATE_CONFIG:-$HOME/.config/@SITE@-allocate/allocate.env}"
set -a; source "$config"; set +a
: "${SLURM_JOB_ID:?job-run must run inside a Slurm job}"
core_bin="${HPC_CORE_BIN:?HPC_CORE_BIN is set by allocate.env}"
die() { printf 'job-run: %s\n' "$*" >&2; exit 1; }

kind=cpu name='' chdir="$HOME" checkpoint=''
while (($#)); do
  case "$1" in
    --kind) kind="$2"; shift 2 ;;
    --name) name="$2"; shift 2 ;;
    --chdir) chdir="$2"; shift 2 ;;
    --checkpoint-dir) checkpoint="$2"; shift 2 ;;
    --) shift; break ;;
    *) die "unknown option $1" ;;
  esac
done
(($# > 0)) || die 'a command is required after --'
[[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$ ]] || die 'invalid job name'

job_id="$SLURM_JOB_ID"
# Local disk is required; a site without it never falls back to home.
[[ -n "${HPC_LOCAL_ROOT:-}" && -d "$HPC_LOCAL_ROOT" ]] || \
  die "local disk ${HPC_LOCAL_ROOT:-(not configured)} is absent on $(hostname -s)"
local_dir="${HPC_JOB_LOCAL_DIR:?HPC_JOB_LOCAL_DIR is set by allocate.env}"
local_dir="${local_dir//\{job\}/$job_id}"
results="${HPC_RESULTS:?HPC_RESULTS names persistent storage for job outputs}/jobs/$name-$job_id"
mkdir -p "$local_dir/output" "$results"
export HPC_LOCAL_DIR="$local_dir" HPC_OUTPUT_DIR="$local_dir/output" HPC_RESULTS_DIR="$results" HPC_JOB_NAME="$name"
export TMPDIR="$local_dir/tmp"; mkdir -p "$TMPDIR"

copy_outputs() {
  local rc=$?
  trap - EXIT
  mkdir -p "$results/output"
  cp -a "$HPC_OUTPUT_DIR/." "$results/output/" || printf 'job-run: copying outputs to %s failed\n' "$results" >&2
  printf 'HPC_JOB_END job=%s exit=%s results=%s at=%s\n' "$job_id" "$rc" "$results" "$(date -Is)"
  exit "$rc"
}
trap copy_outputs EXIT
printf 'HPC_JOB_START job=%s host=%s local=%s results=%s at=%s\n' \
  "$job_id" "$(hostname -s)" "$local_dir" "$results" "$(date -Is)"

# Site toolchain step shared with workspace bootstrap.
if [[ -x "$core_bin/toolchain" ]]; then
  "$core_bin/toolchain" env --kind "$kind" --local-dir "$local_dir" > "$local_dir/toolchain.env"
  while IFS= read -r line; do export "${line%%=*}=${line#*=}"; done < "$local_dir/toolchain.env"
else
  export HPC_LOCAL_DIR="$local_dir"
fi

cd "$chdir"
# A locked uv project gets its environment and cache on local disk.
if [[ -f uv.lock ]]; then
  command -v uv >/dev/null || die "uv.lock in $chdir but uv is not on PATH"
  export UV_CACHE_DIR="$local_dir/cache/uv" UV_PROJECT_ENVIRONMENT="$local_dir/venv" UV_LINK_MODE=copy
  uv sync --locked
fi

if [[ -z "$checkpoint" ]]; then
  "$@"
  exit 0
fi
export HPC_CHECKPOINT_DIR="$checkpoint"
mkdir -p "$checkpoint"
"$@" &
child=$!
trap 'printf "HPC_JOB_SIGNAL USR1 forwarded to %s at %s\n" "$child" "$(date -Is)"; kill -USR1 "$child" 2>/dev/null || true' USR1
while :; do
  rc=0
  wait "$child" || rc=$?
  # A trapped signal interrupts wait while the command keeps running.
  kill -0 "$child" 2>/dev/null || break
done
exit "$rc"

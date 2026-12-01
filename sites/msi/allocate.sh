#!/usr/bin/env bash
set -euo pipefail

config_file="${MSI_ALLOCATE_CONFIG:-$HOME/.config/msi-allocate/allocate.env}"
if [[ -r "$config_file" ]]; then set -a; source "$config_file"; set +a; fi

state_dir="${MSI_ALLOCATE_STATE_DIR:-$HOME/.local/state/msi-allocate}"
export MSI_ALLOCATE_STATE_DIR="$state_dir"
route_dir="$state_dir/routes"
outer_socket="${MSI_REMOTE_SOCKET:-msi-inner}"
outer_session="${MSI_REMOTE_SESSION:-msi}"
control_window="${MSI_REMOTE_CONTROL_WINDOW:-control}"
request_window="${MSI_ALLOCATE_REQUEST_WINDOW:-allocate}"
default_window="${MSI_ALLOCATE_DEFAULT_WINDOW:-run}"
core_bin="${HPC_CORE_BIN:?HPC_CORE_BIN is set by allocate.env}"

usage() {
  cat <<'EOF'
Usage:
  allocate gpu [TYPE [COUNT [WALLTIME]]] [OPTIONS]
  allocate cpu [CORES [WALLTIME]] [OPTIONS]
  allocate run [--job JOB_ID] [--request REQUEST_ID] [--wait] WINDOW -- COMMAND [ARG...]
  allocate release [--job JOB_ID] [--no-save]
  allocate allocation REQUEST_ID
  allocate task REQUEST_ID
  allocate windows [--job JOB_ID]
  allocate status
  allocate ensure-login-tmux

Options: --request ID  --begin TIME  --tmp SIZE  --mem SIZE  --account NAME
         --partition NAME  --constraint FEATURES
         --task-id ID --task-window WINDOW -- COMMAND [ARG...]
           queue a task with the request; the bootstrap dispatches it through
           allocate-inner-run as soon as the workspace is ready
Partitions, GPU types, limits and defaults come from allocate.env.
BEGIN uses Slurm syntax, for example "10:00 09/01/26".
EOF
}

die() {
  printf 'allocate: %s\n' "$*" >&2
  exit 1
}

# Create the login tmux session when it is missing. An existing session and its
# windows are never modified.
ensure_login_tmux() {
  local error
  tmux -L "$outer_socket" has-session -t "=$outer_session" 2>/dev/null && return 0
  if error="$(tmux -L "$outer_socket" new-session -d -s "$outer_session" -n "$control_window" \
      -c "$HOME" /bin/bash --noprofile --norc 2>&1)"; then
    printf 'allocate: created login tmux %s/%s with window %s\n' \
      "$outer_socket" "$outer_session" "$control_window" >&2
    return 0
  fi
  # A concurrent caller may have created it between the check and new-session.
  tmux -L "$outer_socket" has-session -t "=$outer_session" 2>/dev/null || \
    die "cannot create login tmux $outer_socket/$outer_session: $error"
}

collect_routes() {
  local requested_job="$1" route_file route_job route_host route_socket route_session state
  active_routes=()
  shopt -s nullglob
  for route_file in "$route_dir"/*.route; do
    IFS=$'\t' read -r route_job route_host route_socket route_session < "$route_file" || continue
    [[ "$route_job" =~ ^[0-9]+$ ]] || continue
    [[ -z "$requested_job" || "$route_job" == "$requested_job" ]] || continue
    state="$(squeue -h -j "$route_job" -o '%T')" || die 'Slurm query failed; route state unknown'
    [[ "$state" == RUNNING ]] || continue
    active_routes+=("$route_job"$'\t'"$route_host"$'\t'"$route_socket"$'\t'"$route_session")
  done
  shopt -u nullglob
}

select_route() {
  local requested_job="$1"
  collect_routes "$requested_job"
  ((${#active_routes[@]} > 0)) || die "no active READY allocation"
  if ((${#active_routes[@]} > 1)); then
    printf 'allocate: multiple active jobs; use --job:\n' >&2
    printf '  %s\n' "${active_routes[@]}" >&2
    exit 2
  fi
  IFS=$'\t' read -r selected_job selected_host selected_socket selected_session <<< "${active_routes[0]}"
}

request_allocation() {
  local plan allocation_request allocation_kind
  local -a salloc_args=() allocation_fields=() allocation_env=()
  plan="$("$core_bin/allocation" plan "$@")" || exit 2
  eval "$plan"

  ensure_login_tmux
  # One holder window per request, so workspaces run side by side; tmux reads
  # "." in a target as a pane separator.
  local window="$request_window-${allocation_request//./_}"
  if ! tmux -L "$outer_socket" list-windows -t "$outer_session" -F '#{window_name}' | \
      grep -Fxq "$window"; then
    tmux -L "$outer_socket" new-window -d -t "$outer_session" -n "$window" \
      /bin/bash --noprofile --norc
  fi
  local -a delegate_env=(/usr/bin/env)
  local key
  for key in HPC_CORE_BIN HPC_CORE_JOB_NAME MSI_ALLOCATE_CONFIG MSI_ALLOCATE_STATE_DIR MSI_LOCAL_BASE MSI_LOCAL_SNAPSHOT_ARCHIVE MSI_ALLOCATE_AUTOSAVE_INTERVAL MSI_LOCAL_SNAPSHOT_READY_SECONDS; do
    [[ -z "${!key:-}" ]] || delegate_env+=("$key=${!key}")
  done
  "$core_bin/allocation" submit "$allocation_request" \
    --socket "$outer_socket" --target "$outer_session:$window" \
    "${allocation_fields[@]}" --field "job_name=${HPC_CORE_JOB_NAME:-}" \
    -- "${delegate_env[@]}" "${allocation_env[@]}" "$core_bin/allocate" _allocate "${salloc_args[@]}"
}

allocate_internal() {
  mkdir -p "$state_dir/allocations"
  local allocation_log="$state_dir/allocations/request-$(date +%s%N).log"
  exec > >(tee -a "$allocation_log") 2>&1
  printf 'ALLOCATE_REQUEST host=%s kind=%s args=%s log=%s\n' \
    "$(hostname -s)" "${HPC_ALLOCATION_KIND:?allocation kind required}" "$*" "$allocation_log"
  local -a args=("$@" "--job-name=${HPC_CORE_JOB_NAME:-msi-workspace}")
  [[ -z "${HPC_ALLOCATION_COMMENT:-}" ]] || args+=("--comment=$HPC_ALLOCATION_COMMENT")
  exec salloc "${args[@]}" srun --pty --export=ALL "$core_bin/allocate-boot"
}

run_command() {
  local requested_job="" wait_flag="" window="$default_window" window_set=false
  local payload remote_command request_id=''
  while (($#)); do
    case "$1" in
      --job) requested_job="$2"; shift 2 ;;
      --request) request_id="$2"; shift 2 ;;
      --wait) wait_flag=--wait; shift ;;
      --) shift; break ;;
      *)
        [[ "$window_set" == false ]] || die "expected -- before command"
        window="$1"; window_set=true; shift
        [[ "${1:-}" == -- ]] || die "expected -- after window name"
        shift; break
        ;;
    esac
  done
  (($# > 0)) || die "run requires a command"
  [[ "$window" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "invalid window name"
  select_route "$requested_job"
  printf -v command_string '%q ' "$@"
  payload="$(printf '%s' "${command_string% }" | base64 -w 0)"
  request_id="${request_id:-$(date +%s%N)-$$}"
  [[ "$request_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || die 'invalid request ID'
  printf -v remote_command '%q ' \
    /usr/bin/env "MSI_ALLOCATE_STATE_DIR=$state_dir" \
    "$core_bin/allocate-inner-run" --job "$selected_job" --window "$window" --payload "$payload" --request "$request_id" ${wait_flag:+$wait_flag}
  printf 'request=%s job=%s window=%s\n' "$request_id" "$selected_job" "$window" >&2
  ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR \
    "$selected_host" "${remote_command% }"
}

# End one job this helper allocated: save the workspace, then cancel it.
release_job() {
  local requested_job="" save=true detail state attempt
  while (($#)); do
    case "$1" in
      --job) (($# >= 2)) || die '--job requires an ID'; requested_job="$2"; shift 2 ;;
      --no-save) save=false; shift ;;
      *) die 'usage: allocate release [--job JOB_ID] [--no-save]' ;;
    esac
  done
  if [[ -z "$requested_job" ]]; then
    # Pending and running jobs alike: select by the request comment, not by route.
    local rows row comment
    local -a managed=()
    rows="$(squeue -h -u "$USER" -o '%i|%k')" || die 'Slurm query failed; job unknown'
    while IFS='|' read -r row comment; do
      [[ "$comment" == hpc-core:msi:* ]] && managed+=("$row")
    done <<< "$rows"
    ((${#managed[@]} > 0)) || die 'no workspace job in the queue'
    ((${#managed[@]} == 1)) || die "several workspace jobs (${managed[*]}); use --job"
    requested_job="${managed[0]}"
  fi
  [[ "$requested_job" =~ ^[0-9]+$ ]] || die "invalid job ID: $requested_job"
  detail="$(scontrol show job -o "$requested_job")" || die "cannot read job $requested_job"
  [[ " $detail " == *" UserId=$USER("* ]] || die "job $requested_job does not belong to $USER"
  [[ " $detail " == *" Comment=hpc-core:msi:"* ]] || \
    die "job $requested_job was not allocated by this kit; not cancelled"
  # Bind the job to its request before cancelling, so the request can finish.
  "$core_bin/allocation" adopt --job "$requested_job" >/dev/null || \
    die "cannot bind job $requested_job to its allocation request; not cancelled"
  if [[ "$save" == true && " $detail " == *" JobState=RUNNING "* ]]; then
    run_command --job "$requested_job" --request "release-save-$requested_job-$(date +%s)" --wait release-save -- \
      "$core_bin/local-snapshot" save || \
      die "final snapshot save failed; job $requested_job is still running (--no-save skips the save)"
  fi
  scancel "$requested_job"
  for ((attempt = 0; attempt < 60; attempt++)); do
    state="$(squeue -h -j "$requested_job" -o '%T' 2>/dev/null || true)"
    [[ -n "$state" ]] || break
    sleep 2
  done
  [[ -z "$state" ]] || die "job $requested_job is still $state after scancel"
  "$core_bin/allocation" settle --job "$requested_job" || \
    die "job $requested_job was cancelled but its allocation request could not be reconciled"
  printf 'released job=%s\n' "$requested_job"
}

show_windows() {
  local requested_job=""
  local remote_command
  if [[ "${1:-}" == --job ]]; then requested_job="$2"; shift 2; fi
  (($# == 0)) || die "windows accepts only --job JOB_ID"
  select_route "$requested_job"
  printf -v remote_command '%q ' \
    tmux -L "$selected_socket" list-windows -t "$selected_session" \
    -F '#{window_index}|#{window_name}|#{window_active}|#{pane_current_command}'
  ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR \
    "$selected_host" "${remote_command% }"
}

show_status() {
  printf '=== Slurm ===\n'
  squeue -u "$USER" -o '%.18i|%.12a|%.12P|%.2t|%.10M|%.10l|%R'
  printf '=== Routes ===\n'
  collect_routes ""
  if ((${#active_routes[@]} == 0)); then
    printf 'No active READY routes.\n'
  else
    printf '%s\n' "${active_routes[@]}"
  fi
}

case "${1:-}" in
  allocation) shift; exec "$core_bin/allocation" get "$@" ;;
  task) shift; exec "$core_bin/agent-state" task "$@" ;;
  _allocate) shift; allocate_internal "$@" ;;
  run) shift; run_command "$@" ;;
  release) shift; release_job "$@" ;;
  windows) shift; show_windows "$@" ;;
  status) shift; (($# == 0)) || die "status takes no arguments"; show_status ;;
  ensure-login-tmux) shift; (($# == 0)) || die "ensure-login-tmux takes no arguments"; ensure_login_tmux ;;
  help|-h|--help) usage ;;
  *) request_allocation "$@" ;;
esac

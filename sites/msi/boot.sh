#!/usr/bin/env bash
set -euo pipefail
config_file="${MSI_ALLOCATE_CONFIG:-$HOME/.config/msi-allocate/allocate.env}"
if [[ -r "$config_file" ]]; then set -a; source "$config_file"; set +a; fi

: "${SLURM_JOB_ID:?allocate-boot must run inside a Slurm allocation}"

unset TMOUT
unset TMUX
export TERM=xterm-256color

job_id="$SLURM_JOB_ID"
host_name="$(hostname -s)"
socket="alloc-$job_id"
session="work"
state_dir="${MSI_ALLOCATE_STATE_DIR:-$HOME/.local/state/msi-allocate}"
route_dir="$state_dir/routes"
route_file="$route_dir/$job_id.route"
local_base="${MSI_LOCAL_BASE:?MSI_LOCAL_BASE names the job-local directory}"
local_base="${local_base//\{job\}/$job_id}"
[[ -d "${HPC_LOCAL_ROOT:?HPC_LOCAL_ROOT names the local-disk mount}" ]] || {
  printf 'allocate-boot: local disk %s is absent on %s; request it with --tmp\n' "$HPC_LOCAL_ROOT" "$host_name" >&2
  exit 1
}
export MSI_LOCAL_BASE="$local_base" HPC_LOCAL_DIR="$local_base"
workspace="$local_base/workspace"
uv_cache="$local_base/cache/uv"
inner_tmux=(/usr/bin/tmux -L "$socket" -f "$HOME/.config/msi-allocate/tmux.compute.conf")
core_bin="${HPC_CORE_BIN:?HPC_CORE_BIN is set by allocate.env}"
snapshot="$core_bin/local-snapshot"
if [[ -n "${HPC_ALLOCATION_REQUEST_ID:-}" ]]; then
  MSI_ALLOCATE_STATE_DIR="$state_dir" "$core_bin/allocation" bind "$HPC_ALLOCATION_REQUEST_ID" --job "$job_id"
fi

@BOOT_GUARD@

cleanup_route() {
  rm -f "$route_file"
}
trap cleanup_route EXIT

mkdir -p "$route_dir" "$HOME/logs/msi"
chmod 700 "$state_dir" "$route_dir" 2>/dev/null || true

MSI_LOCAL_BASE="$local_base" "$snapshot" restore 2>&1 | tee "$HOME/logs/msi/local-restore-$job_id.log"
mkdir -p "$workspace" "$uv_cache"

"${inner_tmux[@]}" new-session -d -s "$session" -n setup -c "$workspace" \
  /bin/bash --noprofile --norc
"${inner_tmux[@]}" set-environment -g MSI_WORKSPACE "$workspace"
"${inner_tmux[@]}" set-environment -g UV_CACHE_DIR "$uv_cache"
"${inner_tmux[@]}" set-environment -g UV_LINK_MODE clone
for key in HPC_ALLOCATION_KIND HPC_CORE_BIN MSI_LOCAL_SNAPSHOT_ARCHIVE MSI_LOCAL_SNAPSHOT_READY_SECONDS MSI_ALLOCATE_AUTOSAVE_INTERVAL; do
  [[ -z "${!key:-}" ]] || "${inner_tmux[@]}" set-environment -g "$key" "${!key}"
done
end_time="$(scontrol show job "$job_id" -o | sed -n 's/.* EndTime=\([^ ]*\).*/\1/p')"
end_epoch="$(date -d "$end_time" +%s 2>/dev/null || true)"
[[ -z "$end_epoch" ]] || "${inner_tmux[@]}" set-environment -g HPC_SNAPSHOT_END_EPOCH "$end_epoch"

# The site toolchain step is shared with batch jobs: job-local directory,
# runtime settings, caches and, for GPU allocations, the CUDA toolkit.
while IFS= read -r line; do
  "${inner_tmux[@]}" set-environment -g "${line%%=*}" "${line#*=}"
done < <("$core_bin/toolchain" env --kind "${HPC_ALLOCATION_KIND:-cpu}" --local-dir "$local_base")

setup_command="export MSI_LOCAL_BASE='$local_base' HPC_LOCAL_DIR='$local_base' MSI_WORKSPACE='$workspace' UV_CACHE_DIR='$uv_cache' UV_LINK_MODE=clone; cd '$workspace'; printf 'MSI_ALLOCATE_READY job=%s host=%s local=%s\\n' '$job_id' '$host_name' '$local_base'"
"${inner_tmux[@]}" send-keys -t "$session:setup" -l "$setup_command"
"${inner_tmux[@]}" send-keys -t "$session:setup" Enter

"${inner_tmux[@]}" new-window -d -t "$session:" -n autosave -c "$workspace" \
  /bin/bash --noprofile --norc
autosave_command="exec env MSI_LOCAL_BASE='$local_base' PATH='$core_bin:/usr/bin:/bin' '$snapshot' autosave ${MSI_ALLOCATE_AUTOSAVE_INTERVAL:-300} >> '$HOME/logs/msi/autosave-$job_id.log' 2>&1"
"${inner_tmux[@]}" send-keys -t "$session:autosave" -l "$autosave_command"
"${inner_tmux[@]}" send-keys -t "$session:autosave" Enter
MSI_LOCAL_BASE="$local_base" "$snapshot" ready

route_tmp="$route_file.tmp.$$"
printf '%s\t%s\t%s\t%s\n' "$job_id" "$host_name" "$socket" "$session" > "$route_tmp"
chmod 600 "$route_tmp"
mv -f "$route_tmp" "$route_file"
if [[ -n "${HPC_ALLOCATION_REQUEST_ID:-}" ]]; then
  MSI_ALLOCATE_STATE_DIR="$state_dir" "$core_bin/allocation" bind "$HPC_ALLOCATION_REQUEST_ID" --job "$job_id" --ready
fi

printf 'MSI_ALLOCATE_READY job=%s host=%s local=%s socket=%s session=%s\n' \
  "$job_id" "$host_name" "$local_base" "$socket" "$session"
flock -u 8
exec 8>&-
"${inner_tmux[@]}" attach-session -t "$session" || true

while "${inner_tmux[@]}" has-session -t "$session" 2>/dev/null; do
  sleep 60
done

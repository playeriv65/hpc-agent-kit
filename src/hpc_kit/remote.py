"""Bash scripts executed on the site login node through the transport."""
import base64
import shlex

# Functions available to every login-node script. Exit codes follow the CLI:
# 1 error, 2 usage, 5 refused by a guard.
LIBRARY = r'''
die() { printf 'hpc: %s\n' "$2" >&2; exit "$1"; }
helper() { local name=$1; shift; "$HPC_CORE_BIN/$name" "$@"; }
load_config() { set -a; source "$hpc_config"; set +a; }
# Print the Slurm job of a workspace given its request ID or job ID.
resolve_workspace() {
  local ident=$1 job
  if [[ "$ident" =~ ^[0-9]+$ ]]; then printf '%s\n' "$ident"; return; fi
  [[ "$ident" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || die 2 "invalid workspace ID: $ident"
  [[ -f "$hpc_state/allocations/$ident.json" ]] || die 1 "no workspace request $ident"
  job="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("job_id") or "")' "$hpc_state/allocations/$ident.json")"
  [[ -n "$job" ]] || die 1 "workspace $ident has no Slurm job yet; see: hpc workspace show $ident"
  printf '%s\n' "$job"
}
# Print the job of the given workspace, or of the only running workspace.
pick_workspace() {
  local route job state
  local -a running=()
  if [[ -n "$1" ]]; then resolve_workspace "$1"; return; fi
  shopt -s nullglob
  for route in "$hpc_state"/routes/*.route; do
    job="$(cut -f1 "$route")"
    state="$(squeue -h -j "$job" -o %T 2>/dev/null || true)"
    [[ "$state" != RUNNING ]] || running+=("$job")
  done
  shopt -u nullglob
  ((${#running[@]} > 0)) || die 1 'no running workspace; create one with: hpc workspace create'
  ((${#running[@]} == 1)) || die 2 "several running workspaces (${running[*]}); choose with --workspace ID"
  printf '%s\n' "${running[0]}"
}
# Run a command string in a compute window; print only its output, return its status.
compute_run() {
  local job=$1 window=$2 command=$3 stamp out status_file inner dispatch rc
  mkdir -p "$hpc_state/commands"
  stamp="$hpc_state/commands/hpc-$(date +%s%N)-$$"
  out="$stamp.out" status_file="$stamp.rc"
  printf -v inner '{ %s; } > %q 2>&1; printf "%%s\\n" $? > %q' "$command" "$out" "$status_file"
  dispatch="$(helper allocate run --job "$job" --wait "$window" -- bash -lc "$inner" 2>&1)" || true
  cat "$out" 2>/dev/null || true
  rc="$(cat "$status_file" 2>/dev/null || true)"
  rm -f "$out" "$status_file"
  [[ "$rc" =~ ^[0-9]+$ ]] || { printf '%s\n' "$dispatch" >&2; die 1 "the compute command left no exit status"; }
  return "$rc"
}
'''


def prelude(site, require=True):
    namespace = site.namespace
    check = '[[ -x "$HPC_CORE_BIN/allocate" ]] || die 1 "remote helpers are not deployed; run: hpc site deploy"\n'
    return ('set -euo pipefail\n'
            'export HPC_CORE_BIN="$HOME/' + site.helper_dir + '"\n'
            'export PATH="$HOME/.local/bin:$PATH"\n'
            'hpc_config="$HOME/.config/' + namespace + '-allocate/allocate.env"\n'
            'hpc_state="$HOME/.local/state/' + namespace + '-allocate"\n'
            + LIBRARY + (check if require else ''))


def quote(arguments):
    return shlex.join([str(item) for item in arguments])


def heredoc(data, marker='HPC_DATA'):
    """Base64 payload as a here-document body for `base64 -d`."""
    encoded = base64.encodebytes(data).decode()
    return "<<'" + marker + "'\n" + encoded + marker + '\n'

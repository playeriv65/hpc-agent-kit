# Agent tooling and operations

Start with the repository's [README](../README.md) and
[hpc-workflow skill](../skills/hpc-workflow/SKILL.md). The agent stays on the
user's machine and drives the cluster through `hpc`; the cluster runs the
kit's helpers, deployed by `hpc site deploy` over the authenticated route.

## Components

| Component | Purpose |
| --- | --- |
| `src/hpc_kit/` | The `hpc` command: site selection, transports, authentication, commands, release rendering. |
| `sites/ADAPTER/` | Public site adapter: `adapter.toml` defaults (login, partitions, GPU types, local disk) and site helpers (allocator, bootstrap, toolchain). |
| `common/allocation.py` | Validate `gpu|cpu` requests against site configuration (also for batch jobs and estimates); persist request identity before tmux dispatch; recover by Slurm owner/comment. |
| `common/task-runner.sh` | Deduplicate named workspace commands and retain output/exit status. |
| `common/job-run.sh` | Batch-job runner: local disk, toolchain, `uv sync --locked`, run once, copy outputs, forward the checkpoint signal. |
| `common/local-snapshot.sh` | Restore, verify, autosave, compact and retain immutable generations. |
| `common/agent-state.py`, `common/health.py` | Queue observations, task records, current process health and archive integrity. |
| `common/install-release.py` | Remote transactional installer: quiescence guards, exact backup, rollback. |
| `common/profile.py`, `common/deploy_bundle.py` | JSON profile bundles for sites without an `hpc` adapter (`direct-ssh`, `psc-bridge`). |

## Site files and selection

Each machine keeps private site files in `~/.config/hpc-agent-kit/sites/NAME.toml`.
A file names its adapter (`adapter = "msi"`) and overrides only what is personal
or different: login user and node, holder alias, key and control socket on the
holder, account, local-disk directory and persistent paths. See
[examples/sites](../examples/sites/). The site is chosen by `--site NAME`, then
`HPC_SITE`, then `hpc site use NAME`, then the only installed file.

`login.auth = "held-master"` keeps one authenticated OpenSSH master on an
always-on holder. On the holder `hpc` opens channels on that master; on other
machines it runs the holder's `hpc` over SSH (`login.holder`). Only
`hpc auth login` may start MFA; every other call fails with exit code 3 when the
master is gone. `login.auth = "ssh-key"` opens ordinary key-authenticated
connections. See [persistent SSH](msi-persistent-ssh.md).

## Deploy

```sh
hpc site deploy --dry-run      # rendered release versus installed hashes
hpc site deploy                # refuses while kit jobs run; prints the backup path
hpc site rollback BACKUP       # restore that exact prior installation
hpc doctor                     # deployed release matches this kit, routes, autosave
```

`deploy` and `rollback` refuse (exit 5) while a kit-managed job (Slurm comment
`hpc-core:` or `hpc-job:`) is RUNNING, while an allocation reservation has no
bound job, and while an archive writer holds its lease. Pending kit jobs and
unrelated jobs never block.

Helpers install off `PATH` under `~/.local/share/hpc-agent-kit/NAMESPACE/bin`;
configuration under `~/.config/NAMESPACE-allocate/` is rendered from the site
file. A release may retire helpers of an earlier layout into its backup. After an
interruption, inspect `~/.local/state/NAMESPACE-allocate/deployment.json` and
deploy the same release again; do not clear uncertain records by hand.

## Workspaces

```sh
hpc workspace create --gpu a100:1 --time 08:00:00 --request ws-001
hpc workspace show ws-001          # phase, node, time, local-disk path and size
hpc task run --workspace ws-001 --name train --id t-001 --wait -- COMMAND ...
hpc task list --workspace ws-001
hpc task logs t-001 --follow
hpc exec --on compute -- nvidia-smi
hpc snapshot save
hpc workspace release ws-001       # saves the workspace first unless --no-save

hpc workspace create --cpu 4 --time 02:00:00 --request ws-002 --task-name prep \
  -- python prep.py                 # returns at once; task ws-002-prep starts when ready
hpc task show ws-002-prep           # queued, then reserved/running/completed
```

`--task-name WINDOW [--task-id TASK] -- COMMAND` queues a task with the request.
The command returns right after submission and prints the request and task IDs;
nothing on the client waits. When the bootstrap reports the workspace ready, it
dispatches the task through the same task runner as `hpc task run`, so the task
has a durable record, `hpc task logs` and the same replay rule: its ID (default
`REQUEST-WINDOW`) never dispatches twice. The task belongs to the request
identity, so a replay with a different task is refused. A failed dispatch is
recorded in the workspace record and reported by `hpc task show` as
`dispatch_failed`; the workspace stays up. `never_started` means the allocation
ended before it became ready.

Other jobs never block a new workspace or batch job. Duplicates are prevented
per request ID: a replay of `--request ID` reports the existing job and never
submits again, also when the earlier outcome is unknown. Without `--request` a
fresh ID is generated and printed on stderr; persist it.

Resources: `--gpu TYPE[:COUNT]` or `--cpu CORES`, `--time`, `--mem`,
`--local-disk SIZE`, `--partition` (only configured partitions), `--constraint`,
`--begin`, `--account`, and `--archive PATH` for a workspace-specific snapshot
archive: workspaces running side by side need distinct archives, because one
autosave writer holds each archive's lease. Before submitting (also with
`--dry-run`), `create` reads the latest committed generation of the archive and
refuses with exit 5 when the local disk is smaller than the restore needs: the
recorded unpacked size of the chain plus its largest pack (restore copies each
pack onto local disk before extracting it), plus `local_disk.restore_margin_percent`
of the site. The message names the size; pass a larger `--local-disk SIZE`, or
`--archive PATH` to restore a different archive. An archive without a generation
passes; a generation committed before 0.7.1 records no unpacked size, so only
its largest pack is checked. Every request is one task on one node. Login tmux holds
the allocation in its `allocate` window; each job owns compute tmux
`alloc-JOB_ID` with `setup`, `autosave` and named task windows. Do not add `srun`
steps for ordinary work. `release` checks that the job belongs to the user and
carries this installation's request comment before `scancel`.

## Batch jobs

```sh
hpc job submit --gpu h100:2 --time 24:00:00 --name run1 --chdir ~/repo \
  --checkpoint-dir /persistent/run1/ckpt -- uv run python train.py
hpc job submit --cpu 4 --time 00:30:00 --name prep --after 123456 -- python prep.py
hpc job submit existing.sbatch     # submitted as is
hpc job list
hpc job show JOB_ID                # state, exit code, elapsed, node (sacct)
hpc job logs JOB_ID --follow
hpc job cancel JOB_ID              # only jobs submitted by hpc
```

The generated script runs `job-run`: it refuses to start without the site's local
disk, exports `HPC_LOCAL_DIR`, `HPC_OUTPUT_DIR`, `HPC_RESULTS_DIR` (and
`HPC_CHECKPOINT_DIR`), applies the site toolchain step shared with workspaces,
runs `uv sync --locked` with the environment on local disk when `--chdir` holds a
`uv.lock`, then runs the command once. A failing command ends the job. Files
written to `HPC_OUTPUT_DIR` are copied to `RESULTS/jobs/NAME-JOB_ID/output`
however the job ends. The log is `RESULTS/jobs/NAME-JOB_ID-TIMESTAMP.log`. With
`--checkpoint-dir` (persistent storage only) Slurm sends `USR1` 300 seconds
before the time limit and `job-run` forwards it to the command. `--after` adds
`--dependency=afterok:JOB_ID`.

`hpc estimate` resolves the same resource options locally and runs
`sbatch --test-only`; nothing is submitted and no deployed helper is needed. `hpc queue` shows partition load, free GPUs per type and
pending depth for the configured partitions.

## Backups and health

Bootstrap restores and verifies committed snapshots, starts autosave and waits
for a successful save from the current writer. Defaults are five-minute
increments, six-hour full compaction and a save before Slurm's end time.
Immutable generations commit through an atomic pointer; corrupt latest
generations fall back to verified predecessors. Each generation's manifest
records the unpacked size of every pack. A snapshot transaction (restore, save,
incremental save) that fails removes its uncommitted `stage-*` directory under
`ARCHIVE.generations`; its error stays in the bootstrap or autosave log. A writer
killed by Slurm (SIGKILL, walltime, node loss) runs no cleanup, so every writing
transaction first removes, under the archive lock, leftover `stage-*` directories
without a manifest and, when no autosave holds the archive's writer lease, a stale
`ARCHIVE.autosave.pid`; each removal is logged (`SNAPSHOT_STAGE_REMOVED`,
`SNAPSHOT_AUTOSAVE_PID_REMOVED`). `gen-*` directories, the current generation and
a sealed stage stay untouched; `verify` removes nothing.
Snapshots exclude `.venv` and large model caches.

`hpc doctor` checks the deployed release, current compute access, autosave
process identity, save freshness, current-writer identity and failure counts;
`--verify-backup` also reads the full archive chain. Checks distinguish `passed`,
`failed`, `unknown` and `not_checked`. Historical READY is not a current health
guarantee. An SSH disconnect does not prove that the allocation ended; persistent
SSH does not extend walltime.

## Profile bundles for other sites

Sites without an `hpc` adapter (including the PSC reference) use JSON profiles:

```sh
uv run python common/profile.py private/site.json --output outputs/site-bundle
uv run python common/deploy_bundle.py outputs/site-bundle
uv run python common/deploy_bundle.py outputs/site-bundle --apply
```

They install `SITE-allocate`, `SITE-agent-state` and the other helpers on `PATH`
with the `direct-ssh` or `psc-bridge` adapter; see the
[MSI](../examples/msi.example.json) and [PSC](../examples/psc.example.json) templates.

## Runtime requirements

`hpc` uses uv and Python 3.12+ on Windows, Linux or macOS and the system OpenSSH
client. Cluster helpers use Bash 4+, Python 3.6+, tmux, GNU tar with listed
incrementals, zstd, flock, GNU coreutils/date, awk, find, sort and pgrep. Probe
both login and compute nodes. Workspaces require Slurm `salloc` plus a bootstrap
`srun --pty`; batch jobs require `sbatch`.

## Maintaining the repository

Maintain both README languages together; the agent contract lives only in
`AGENTS.md`. Shared templates under `common/` are authoritative.

```sh
uv run python common/build_skill.py
uv run python common/build_skill.py --check
uv run python common/check_repo.py
uv run python common/run_linux_tests.py --host LINUX_HOST
```

`check_repo.py` checks versions, Python 3.6 compatibility of cluster helpers,
shell syntax, the packaged skill and the absence of private keys. Keep text files
in LF format as specified by `.gitattributes`. Keep credentials, private site
files, research data and deployment logs out of the public checkout.

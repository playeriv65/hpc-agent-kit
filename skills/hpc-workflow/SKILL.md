---
name: hpc-workflow
description: Set up, adapt, operate or recover agent-operated Slurm work through the `hpc` command - persistent GPU or CPU workspaces (nested tmux, durable requests, job-local disk, verified automatic backups) and batch jobs that end on failure. Use when asked to establish an HPC workflow, run or monitor cluster work, or recover an existing installation.
license: MIT OR MIT-0
metadata:
  author: playeriv65
  version: "0.7.0"
  repository: https://github.com/playeriv65/hpc-agent-kit
---

# Agent-operated HPC workflow

Use a local coding agent with shell access and uv. Install the command once per
machine with `uv tool install git+https://github.com/playeriv65/hpc-agent-kit`
(it carries the site adapters and cluster helpers). This skill adds operating
notes under `references/`, profile-bundle tooling under `scripts/` for sites
without an `hpc` adapter, and templates under `assets/`. Read
[the operating contract](references/agent-contract.md) and
[runtime requirements](references/runtime.md). Verify packaged files with
`uv run --no-project --python 3.12 python scripts/verify_bundle.py`.

## Operate an installed site

Start with `hpc status`. Its first line names the site, login identity and
account. Exit code 3 means not authenticated: run `hpc auth login`, tell the user
immediately to approve the MFA push on their phone, wait at most the approval
window (60 seconds) and never start a second attempt. No other command triggers
MFA. Exit code 5 is a safety guard; read its message instead of retrying.

- Debugging and interactive work: `hpc workspace create --gpu TYPE:COUNT|--cpu CORES
  --time HH:MM:SS --request ID`, then `hpc task run --workspace ID --name WINDOW
  --id TASK --wait -- COMMAND ...`, `hpc task logs TASK`, `hpc exec --on compute`,
  `hpc snapshot save`, and finally `hpc workspace release ID`.
- Work that should start whenever the allocation does: `hpc workspace create ...
  --request ID --task-name WINDOW [--task-id TASK] -- COMMAND ...` returns after
  submission; the workspace bootstrap on the cluster dispatches the task once
  ready, so the local machine may disconnect or sleep. Follow with `hpc task show
  TASK` (`queued`, then the task runner's phases) and `hpc task logs TASK`.
- Stable long runs: `hpc job submit --gpu TYPE:COUNT --time ... --name NAME
  [--checkpoint-dir PERSISTENT] [--chdir REPO] -- COMMAND ...`; follow with
  `hpc job show ID` and `hpc job logs ID --follow`. The command runs once and its
  failure ends the job; outputs written to `HPC_OUTPUT_DIR` are copied to
  persistent storage; with `--checkpoint-dir`, `USR1` arrives 300 s before the limit.
- Before choosing resources: `hpc estimate` (sbatch --test-only) and `hpc queue`.

Persist workspace request IDs and task IDs before submitting, and reuse exactly
the same ID and configuration after disconnects; a repeated ID never dispatches
again, and reservation or submission uncertainty never authorizes another ID.
`hpc workspace show ID` reconciles the durable record with Slurm and lists the
node, time and local-disk path. A record without a job ID is finished only when
accounting shows its unique job name terminal, or when `salloc` ended without
creating one; otherwise new requests are refused with the exact check to run.
READY is historical bootstrap evidence, not a current health guarantee.

Code sees job-local disk as `HPC_LOCAL_DIR`; keep environments and caches there
and recreate `.venv` with `uv sync --locked` through the repository's launcher.
Store checkpoints and results explicitly on persistent storage; snapshots exclude
`.venv` and large model caches. Never classify an incomplete checkpoint as
resumable. `hpc doctor` checks the deployed release, compute access, autosave
identity, save freshness and failure counts; `--verify-backup` also reads the
archive chain. Unreachable, stale and unchecked are distinct from healthy.

Normal monitoring reads status and logs. Allocation retries, authentication and
destructive recovery are separate decisions: do not send repeated MFA challenges,
cancel research jobs, discard uncertain records, reset live tmux, delete evidence
or overwrite checkpoints as an automatic response to a failed observation. Read
[recovery](references/recovery.md) for failure-specific actions and
[operating lessons](references/operations.md) for desktop transports, CUDA/worker
environments and job completion.

## Establish or adapt a site

Inspect the existing connection, jobs, tmux hierarchy and operator instructions
first; reuse a healthy installation. Read [persistent SSH](references/msi-persistent-ssh.md)
for an MFA route through an always-on holder, then [site probing](references/site-probing.md)
to establish transport, Slurm/QoS permissions, disk-backed local paths and the
persistent archive. Unknown facts stay unknown; idle hardware does not establish
project access.

For a site with an adapter in the kit (`sites/msi`), write the private site file
`~/.config/hpc-agent-kit/sites/NAME.toml` on each machine with `adapter`, login
user and node, the holder alias (or, on the holder, key and control socket),
account and persistent results directory. Then `hpc site deploy --dry-run`,
`hpc site deploy` (refuses while a kit-managed job runs, keeps the exact prior installation as a
backup; `hpc site rollback BACKUP` restores it) and `hpc doctor`.

For other Slurm sites, add an adapter under `sites/` from observed facts and test
it, or render a JSON profile bundle with the packaged scripts: `direct-ssh` when
login-to-compute SSH is proven, `psc-bridge` for PSC's allocation-terminal bridge.
`uv run --no-project --python 3.12 python scripts/common/profile.py PROFILE.json
--output NEW_STAGING_DIRECTORY`, then `scripts/common/deploy_bundle.py BUNDLE`
(review) and `--apply`. The renderer rejects unfilled values, unverified storage
and QoS outside the project/partition intersection; it validates supplied facts,
it does not discover them. Keep toolchain versions in explicit site or repository
configuration; do not carry MSI/PSC compiler choices to an unrelated cluster.

Read [acceptance](references/acceptance.md) and perform the applicable checks.
Write the site's private notes with its entry command, paths, resource defaults,
recovery commands and exact verification limits. Keep private site files,
generated bundles and logs outside this installed directory. Preserve the user's
existing transport and research data. Installing this skill does not authenticate
to an HPC or request allocations.

# Agent operating contract

This file is the agent operating contract; Claude Code and Codex read it directly.
After edits run `uv run python common/check_repo.py`.

## Deliver the user's working site

Read `skills/hpc-workflow/SKILL.md` to establish, adapt or recover an installation.
The output is an authenticated connection, a reviewed private site file, deployed
helpers and a verified operating contract. Use the user's existing route and
authorization. Do not install an agent on the HPC or invent an authentication
mechanism. A natural-language setup request is the entry point.

Keep site files, credentials, probe output and installed-site notes under
`~/.config/hpc-agent-kit/` or `private/`, never in public files. Document observed
login identity, authentication owner, adapter, accounts/partitions/QoS, local and
persistent paths, runtime requirements, defaults, resource limits, deployed
version and recovery commands. Separate verified facts from pending checks and
requested resources from actual grants. Validate compute capabilities on compute,
not only on login nodes.

## Operating invariants

- Start with `hpc status`. Exit code 3 means not authenticated: run
  `hpc auth login`, tell the user at once to approve the MFA push, wait at most
  the approval window and never start a second attempt. No other command may
  trigger MFA.
- Use `hpc workspace` for debugging and interactive work and `hpc job submit` for
  stable long runs. Check `hpc estimate` before choosing resources.
- A workspace holds its allocation in login tmux and runs tasks in job-specific
  compute tmux. Persist a request ID (`--request`) before `hpc workspace create`
  and replay it with the same parameters after a disconnect. An unknown
  scheduler result or ambiguous reservation must not produce another allocation
  or deletion of its record. End it with `hpc workspace release ID`.
- Use stable task IDs (`hpc task run --id`) and named windows. A repeated ID never
  dispatches again. Inspect durable logs and records; a historical READY or
  running marker is not a current health check.
- To start work without waiting for the allocation, queue the task with the
  request: `hpc workspace create ... --request ID --task-name WINDOW [--task-id
  TASK] -- COMMAND`. It returns after submission; the workspace bootstrap
  dispatches the task through the task runner once ready, with no client
  involved. The task ID (default `ID-WINDOW`) is part of the request identity;
  replay the same create after a disconnect and follow with `hpc task show`.
- A batch job runs its command once; failure ends the job. Put checkpoints in a
  persistent `--checkpoint-dir`; results land under the site's persistent results
  directory. Establish a job's outcome with `hpc job show` (accounting).
- Use disk-backed, job-isolated local storage (`HPC_LOCAL_DIR`) for environments
  and caches, and persistent storage for snapshots, results and complete
  checkpoints. Restore verifies before extraction; `.venv` is recreated with
  `uv sync --locked`. Never fall back to home when local disk is missing.
- Check `hpc doctor --verify-backup` when adopting a restored workspace.
  Distinguish `passed`, `failed`, `unknown` and `not_checked` checks. Workspace
  recovery does not resume an experiment unless it has a checkpoint.
- Other jobs never block a new workspace or batch job; duplicates are prevented
  only per request ID. Without `--request` a fresh ID is generated and printed.
- Deploy with `hpc site deploy`. It refuses (exit 5) while a kit-managed job
  (Slurm comment `hpc-core:` or `hpc-job:`) is RUNNING, while an allocation
  reservation has no bound job, and while an archive writer holds its lease;
  pending kit jobs and unrelated jobs never block. It keeps the exact prior
  installation as a backup (`hpc site rollback BACKUP`). Inspect
  `deployment.json` after interruptions.

Read `skills/hpc-workflow/references/recovery.md` for failure-specific actions.
Read `skills/hpc-workflow/references/operations.md` for desktop transports,
compute environments, storage budgets and scoped job observation.
Preserve research jobs, uncertain records, archives and failure evidence. Do not
cancel unrelated work, overwrite checkpoints, retry MFA automatically or replace
a healthy transport. A user's setup/repair request authorizes ordinary scoped
installation; it does not authorize publication or unrelated cleanup.

## Maintaining this repository

Keep `README.md` and `README.zh-CN.md` aligned when changing user-facing behavior
or supported scope. MSI is the verified site of `hpc`; PSC is a verified reference
site of the shared workspace core through profile bundles. Adapt other Slurm
sites through observed facts and tested adapters under `sites/`.

`hpc` (in `src/hpc_kit`) uses uv and Python 3.12+. Cluster helpers support Python
3.6+; keep remote code compatible with that runtime. Shared templates under
`common/` are authoritative; site adapters under `sites/` describe actual
differences. Personal values live only in private site files. Do not patch an
installed or generated helper without fixing its maintained source.

Run `common/check_repo.py` and the Linux suite under `common/tests` before shipping
(`common/run_linux_tests.py --host LINUX_HOST` stages it in a temporary directory).
After changing maintained sources, run `common/build_skill.py` and then
`common/build_skill.py --check`; do not hand-edit packaged script copies.
The suite renders actual helpers and uses real tmux, a fake SSH route, synthetic
storage and stub schedulers; it consumes no allocations. Follow the skill's
acceptance procedure for authorized live checks. Report fixture tests, actual
installation checks and real allocation acceptance separately. Keep pending
validation visible in the handoff.

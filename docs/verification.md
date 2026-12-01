# Verification record

MSI and PSC Bridges-2 are reference deployments of the shared workspace design.
A generated installation still needs its own
[site acceptance](../skills/hpc-workflow/references/acceptance.md).

## Source-site allocation acceptance

| Site | Evidence | Version boundary |
| --- | --- | --- |
| PSC Bridges-2 | Two-allocation V100 lifecycle on 2026-10-06: request replay, live backup health/integrity, automatic recovery on a different node, current-writer lease exclusion and pre-deadline backup. | v0.3.1 |
| MSI | Source-site two-allocation test. | v0.3.0 |

Version 0.3.1 preserves the allocation's controlling terminal while logging,
including through the PSC bridge, and isolates a PSC scratch root of `/local`
inside a job-specific subdirectory. These corrections have Linux fixture
coverage and the PSC live acceptance above. Tiny archives can trigger the
configured incremental-size limit; successful full compaction is a valid
deadline backup fallback.

## Public version 0.4.0

Version 0.4.0 adds deployment journaling, automatic failure rollback and explicit
rollback, check coverage reporting, expected-compaction classification, identical
agent contracts and public generated-workspace regression tests. The historical
GPU acceptance above is not a new v0.4.0 GPU certification.

## Public version 0.5.0

Version 0.5.0 replaces the GPU-only allocator with one `allocate` command for
GPU and CPU-only allocations. Partitions, limits and defaults per kind come from
the site configuration; CPU allocations boot without the CUDA toolkit step. The
helper, state, configuration and tmux names change from `gpu` to `allocate`
(`SITE-allocate`, `allocate.env`, window `allocate`, socket `alloc-JOB_ID`) with
no aliases. `release` ends a job after owner and request-identity checks, and a
release may retire helpers of an earlier layout into its backup. The contract
lives only in `AGENTS.md`.

## Version 0.6.0: the `hpc` command (MSI)

Version 0.6.0 adds the `hpc` command, private TOML site files, the MSI adapter
under `sites/msi`, batch jobs, estimates and a queue view. MSI helpers moved off
`PATH`; the release retired the earlier `msi-*` helpers into its backup. Other
jobs no longer block a new workspace or job; deployment refuses only while a
kit-managed job runs.

Live checks on MSI on 2026-11-30, from Windows, the Linux holder and a second
Linux client, with an unrelated pending GPU job of the same user in the queue:

| Check | Result |
| --- | --- |
| `hpc auth status`, `status`, `queue`, `estimate` (GPU and CPU), `exec --on login` | Passed on all three machines through the held master; no new MFA. |
| `hpc site deploy` | Committed with the unrelated pending job and pending kit jobs queued; refused with exit 5 while a kit workspace was running. |
| Workspace, CPU (`interactive`, 4 cores, 16G, 20G local disk, workspace-specific archive) | create → ready on a compute node, `task run --wait` (replay did not dispatch again), `task logs`, `task list`, `exec --on compute`, `snapshot save`, `doctor` (compute storage and autosave passed), `release` with final save → `CANCELLED`, record terminal. |
| Batch job, success | `COMPLETED 0:0`; log and `HPC_OUTPUT_DIR` contents on persistent storage; `HPC_LOCAL_DIR` on the job's local disk. |
| Batch job, failing command | `FAILED 7:0`; the command after the failure never ran; outputs copied. |
| Request-ID replay of `job submit` | Second call reported the same job; no second `sbatch`. |

Pending: a GPU batch job and a GPU workspace on this version (every GPU estimate
was more than one hour away), the checkpoint signal on a real time limit, and
`hpc auth login` against a real expired master (fixture-tested only).

## Version 0.7.0: tasks queued with a workspace request (MSI)

Version 0.7.0 adds `hpc workspace create ... --task-name WINDOW [--task-id TASK]
-- COMMAND`: the task is part of the allocation request record, and the
workspace bootstrap dispatches it through the task runner once the workspace is
ready, without any client. The Linux suite covers it end to end through the CLI,
the login tmux holder, a stub `salloc` and the real bootstrap.

Live check on MSI on 2026-11-30 from Windows, with unrelated pending GPU jobs of
the same user in the queue: `hpc site deploy` committed; a CPU workspace
(`interactive`, 2 cores, 8G, 5G local disk, workspace-specific archive) with
task `bash -c 'hostname; sleep 30; echo done'`. `create` returned after 1.9 s
with the job pending; with no further client call the job started about five
minutes later, the bootstrap dispatched the task 21 s after the job start and
it completed with exit 0 (`task show`, `task logs`, `task list`). Replaying the
same `create` reported the existing request and did not run the task again;
`release` saved and cancelled the job. A first attempt with the default site
archive failed in bootstrap because restoring that archive needs more than 5G
of local disk; its task is reported as `never_started`.

## Version 0.7.1: restore-sized local disk and failed-stage cleanup (MSI)

That failure left an uncommitted `stage-*` directory under the archive's
generations. Version 0.7.1 removes the stage of any failed snapshot transaction
(the error stays in the log; committed generations are untouched), records each
pack's unpacked size in the generation manifest, and makes `hpc workspace create`
refuse (exit 5) before submitting when the local disk cannot hold the restore.
The Linux suite covers a restore that fails with `No space left on device`, the
recorded sizes across save, incremental save and restore, and the CLI refusal
with and without `--dry-run`.

Live check on MSI on 2026-11-30: with the default site archive (latest generation
committed before 0.7.1, largest pack 10.8G), `create --cpu 2 --mem 8G --time
00:15:00 --local-disk 5G --dry-run` exited 5 naming at least 13G and both fixes;
the default 100G and a fresh `--archive` passed. Four leftover `stage-*`
directories (2026-11-09, 11-10 and 11-30) were removed after confirming that no
manifest, no writer lock and no kit job existed; their packs were hard links or
copies of the committed generations and the legacy chain.

## Version 0.7.2: leftovers of a killed writer

A job killed by Slurm (SIGKILL, walltime, node loss) never runs the cleanup of a
failed transaction. From 0.7.2 every writing transaction, under the archive lock,
removes leftover `stage-*` directories without a manifest and, when the autosave
writer lease is free, a stale autosave pid file; each removal is logged. A writer
starting during that momentary lease probe waits up to
`MSI_LOCAL_SNAPSHOT_LEASE_WAIT_SECONDS` (site prefix; default 10) instead of failing. The Linux suite
covers a killed stage, a sealed stage, a pid file while the lease is held and after
it is released, a read-only `verify`, and a restore that waits for the lease.

The Linux suite uses synthetic data and stub schedulers with real tmux. Windows
checks verify the public inventory, versions and syntax compatibility. These
tests do not consume allocations and do not certify site permissions, actual compute
access or remote storage. Current CI results are available in
[GitHub Actions](https://github.com/playeriv65/hpc-agent-kit/actions/workflows/validate.yml).

```sh
uv run python -m unittest discover -s common/tests -v
uv run python common/check_repo.py
```

Keep fixture tests, installed-site checks and real allocation acceptance distinct in
reports. Abrupt node loss can recover only already committed backups. Keep
checkpoints and results on persistent storage through explicit experiment options.

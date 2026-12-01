# HPC Agent Kit

[English](README.md) | [简体中文](README.zh-CN.md)

**Persistent Slurm workspaces and batch jobs, GPU or CPU-only, for coding agents.**

One `hpc` command connects your agent to a Slurm cluster, keeps an interactive
workspace alive across desktop disconnects, submits batch jobs that end as soon
as their command fails, and restores verified workspace backups when a new
allocation starts.

[Quick start](#quick-start) · [Commands](#commands) · [How it works](#how-it-works) · [Compatibility](#compatibility) · [Guides](#guides)

## Why use it?

- Keep remote work running through desktop disconnects while the allocation is alive.
- Run long training as plain batch jobs: no idle allocation after a failure, outputs copied to persistent storage, checkpoint signal before the deadline.
- Put code, environments and caches on fast, job-local disk instead of filling home.
- Restore verified snapshots at bootstrap and autosave during the allocation.
- Reuse allocation and task IDs after disconnects, avoiding duplicate work.
- Queue a task with a workspace request: the cluster starts it as soon as the allocation is ready, while your machine may sleep.
- Authenticate once on an always-on host when the site requires interactive MFA; ordinary calls reuse that connection and never prompt.

The agent stays on your machine. The cluster runs the kit's helpers and your
workloads. `AGENTS.md` holds the operating contract.

## Quick start

Install the command with [uv](https://docs.astral.sh/uv/) on every machine that
drives the cluster (Windows, Linux or macOS):

```sh
uv tool install git+https://github.com/playeriv65/hpc-agent-kit
```

Then give your coding agent this prompt, replacing the placeholder:

```text
Use https://github.com/playeriv65/hpc-agent-kit to set up my Slurm HPC workflow.
My cluster is [cluster name or SSH alias].
Read AGENTS.md and skills/hpc-workflow/SKILL.md, inspect my existing connection,
jobs, permissions and storage, write my private site file, deploy the helpers
with `hpc site deploy` and verify workspaces, batch jobs and backups. Preserve my
existing jobs and data. Ask me for missing access details or interactive
authentication when needed.
```

The private site file lives at `~/.config/hpc-agent-kit/sites/NAME.toml` on each
machine and holds only your values: login user and node, the holder alias,
account and persistent paths. Public site facts come from the adapter under
[`sites/`](sites/); see the [MSI example](examples/sites/msi.toml).

The skill is also available on its own:

```sh
npx skills add playeriv65/hpc-agent-kit --skill hpc-workflow
```

Find it on [skills.sh](https://skills.sh/playeriv65/hpc-agent-kit/hpc-workflow)
and [ClawHub](https://clawhub.ai/playeriv65/skills/hpc-workflow).
See [distribution](docs/distribution.md) for registry publishing and licensing.

## Commands

```sh
hpc status                                   # site, auth, queue and workspaces
hpc auth login                               # the only command that may start MFA
hpc estimate --gpu a100:1 --time 02:00:00    # expected start; nothing submitted
hpc queue                                    # partition load and free GPUs

hpc workspace create --cpu 8 --time 04:00:00 --request ws-001
hpc task run --workspace ws-001 --name train --id task-001 --wait -- python train.py
hpc task logs task-001 --follow
hpc workspace release ws-001

hpc workspace create --gpu a100:1 --time 08:00:00 --request ws-002 \
  --task-name train -- python train.py      # returns at once; task ws-002-train starts when ready
hpc task show ws-002-train

hpc job submit --gpu h100:2 --time 24:00:00 --name run1 \
  --checkpoint-dir /persistent/run1/ckpt -- uv run python train.py
hpc job show JOB_ID
hpc job logs JOB_ID --follow
```

Every command accepts `--site`, `--json`, `--no-input`, `-q`, `-h`; commands that
change state accept `--dry-run`. Data goes to stdout, messages to stderr. Exit
codes: `0` ok, `1` error, `2` usage, `3` not authenticated (run `hpc auth login`),
`4` MFA timeout, `5` refused by a safety guard. `hpc help` lists every command.

Use a **workspace** for debugging and interactive work: a persistent allocation
with nested tmux, named task windows, snapshot restore and autosave. Use a
**job** for stable long runs: a plain `sbatch` job whose command failure ends it
at once, with logs and outputs on persistent storage.

## How it works

```mermaid
flowchart LR
    A["Local agent<br/>hpc"] -->|"SSH (or via holder)"| L["Login node<br/>login tmux + helpers"]
    L -->|"salloc + srun"| C["Workspace<br/>compute tmux, autosave"]
    L -->|"sbatch"| J["Batch job<br/>job-run"]
    C --> W["Job-local disk"]
    J --> W
    W -->|"verified snapshots"| P["Persistent storage"]
    J -->|"logs, outputs, checkpoints"| P
    P -->|"restore on next workspace"| W
```

The login session holds each workspace's Slurm allocation; each job has its own
compute tmux and named task windows. Bootstrap restores verified snapshots and
starts periodic saves: five-minute increments, six-hour full compaction and a save
before the job deadline. Batch jobs share the site toolchain and local-disk steps
but run no tmux, autosave or keepalive. Local disk is transparent: the site file
declares how to request it, and code sees the directory as `HPC_LOCAL_DIR`. A site
without local disk fails clearly; nothing falls back to home. `hpc workspace create`
refuses, before submitting, a local disk too small to restore the archive.

For interactive MFA, an always-on host keeps the authenticated SSH master. Read
the [persistent SSH guide](docs/msi-persistent-ssh.md) for login ownership,
connection reuse and recovery. Sessions remain subject to Slurm walltime; a
workspace restore does not resume an experiment without its own checkpoint.

## Compatibility

The shared core targets Slurm on Linux. **MSI is the verified site of the `hpc`
command** and PSC Bridges-2 a verified reference site of the shared workspace
core; the [verification record](docs/verification.md) has the evidence per version.

| Route | Support |
| --- | --- |
| Interactive MFA through a held master (`held-master`) | MSI adapter; verified. |
| Key-only SSH (`ssh-key`) | Transport implemented in `hpc`; needs a site adapter. |
| Workspaces through `salloc` + bootstrap `srun` | MSI adapter; PSC through rendered profile bundles. |
| Batch jobs through `sbatch` | MSI adapter. |
| Other Slurm sites | Add an adapter under `sites/` from observed facts, then run site acceptance. |
| Other schedulers | Need a scheduler adapter. |

[`sbatch`](https://slurm.schedmd.com/sbatch.html),
[`salloc`](https://slurm.schedmd.com/salloc.html) and
[`srun`](https://slurm.schedmd.com/srun.html) availability and permitted use
depend on the site. `hpc` needs uv and Python 3.12+. Cluster helpers require
Bash 4+, Python 3.6+, tmux, GNU tar, zstd, flock and GNU tools on login and
compute nodes. See [operations](docs/usage.md).

## Guides

- [Agent skill](skills/hpc-workflow/SKILL.md): establish, operate and recover a site.
- [Operations](docs/usage.md): commands, deployment, health and rollback.
- [Persistent SSH](docs/msi-persistent-ssh.md): MSI and adaptable held-master routes.
- [Site probing](skills/hpc-workflow/references/site-probing.md): connection, resources, storage and toolchain evidence.
- [Operating lessons](skills/hpc-workflow/references/operations.md): tmux namespaces, CUDA/worker environments and job completion.
- [Acceptance](skills/hpc-workflow/references/acceptance.md) and [verification record](docs/verification.md).
- [Recovery](skills/hpc-workflow/references/recovery.md): failure-specific actions.
- [Related tools](docs/related-tools.md): other HPC clients, interfaces and skill collections.

## Try it on your cluster

Adapting another Slurm site? [Open an issue](https://github.com/playeriv65/hpc-agent-kit/issues/new/choose)
with the connection method, allocation policy and storage layout. Keep private
site files, credentials, research data and raw logs out of public reports.

Maintain both README languages and the agent contract in `AGENTS.md`. See the
[maintenance notes](docs/usage.md#maintaining-the-repository). Repository source
code is [MIT](LICENSE); the complete [skill package](skills/hpc-workflow/LICENSE.txt)
also offers MIT-0 for registries that require it.

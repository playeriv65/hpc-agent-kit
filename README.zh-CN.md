# HPC Agent Kit

[English](README.md) | [简体中文](README.zh-CN.md)

**面向编程 agent 的持久化 Slurm 工作区和批处理作业，支持 GPU 或纯 CPU。**

一个 `hpc` 命令把 agent 接到 Slurm 集群：交互式工作区在桌面断线后继续存活；批处理作业的命令一失败就立即结束；新分配启动时自动恢复经过校验的工作区备份。

[快速开始](#快速开始) · [命令](#命令) · [工作方式](#工作方式) · [兼容性](#兼容性) · [指南](#指南)

## 为什么用它

- 分配存活期间，桌面断线不影响远程工作。
- 长训练用普通批处理作业：失败后不留空闲分配，输出复制到持久存储，到期前发检查点信号。
- 代码、环境和缓存放在作业本地的高速盘上，不占满 home。
- 启动时恢复经过校验的快照，分配期间自动保存。
- 断线后复用分配 ID 和任务 ID，避免重复工作。
- 随工作区请求排队一个任务：分配一就绪，集群就启动它，本机可以休眠。
- 站点要求交互式 MFA 时，在常开主机上认证一次；普通调用复用这条连接，从不弹出认证。

agent 留在你自己的机器上，集群只运行 kit 的辅助脚本和你的任务。`AGENTS.md` 是操作约定。

## 快速开始

在每台要操作集群的机器上（Windows、Linux 或 macOS）用 [uv](https://docs.astral.sh/uv/) 安装命令：

```sh
uv tool install git+https://github.com/playeriv65/hpc-agent-kit
```

然后把下面这段提示交给编程 agent，替换占位符：

```text
请根据 https://github.com/playeriv65/hpc-agent-kit 为我建立 Slurm HPC 工作流程。
我的集群是 [集群名称或 SSH 别名]。
阅读 AGENTS.md 和 skills/hpc-workflow/SKILL.md，检查我现有的连接、作业、权限和存储，
写好我的私有站点文件，用 `hpc site deploy` 部署辅助脚本，并验证工作区、批处理作业和备份。
保留我现有的作业和数据。缺少访问信息或需要交互式认证时再问我。
```

私有站点文件放在每台机器的 `~/.config/hpc-agent-kit/sites/NAME.toml`，只写你自己的值：登录用户和节点、持有机别名、账户和持久路径。公开的站点事实来自 [`sites/`](sites/) 下的适配器，参见 [MSI 示例](examples/sites/msi.toml)。

skill 也可以单独安装：

```sh
npx skills add playeriv65/hpc-agent-kit --skill hpc-workflow
```

可在 [skills.sh](https://skills.sh/playeriv65/hpc-agent-kit/hpc-workflow) 和
[ClawHub](https://clawhub.ai/playeriv65/skills/hpc-workflow) 找到。市场发布与授权方式见[分发说明](docs/distribution.md)。

## 命令

```sh
hpc status                                   # 站点、认证、队列和工作区
hpc auth login                               # 唯一可能发起 MFA 的命令
hpc estimate --gpu a100:1 --time 02:00:00    # 预计开始时间；不提交
hpc queue                                    # 分区负载和空闲 GPU

hpc workspace create --cpu 8 --time 04:00:00 --request ws-001
hpc task run --workspace ws-001 --name train --id task-001 --wait -- python train.py
hpc task logs task-001 --follow
hpc workspace release ws-001

hpc workspace create --gpu a100:1 --time 08:00:00 --request ws-002 \
  --task-name train -- python train.py      # 立即返回；就绪后任务 ws-002-train 自动启动
hpc task show ws-002-train

hpc job submit --gpu h100:2 --time 24:00:00 --name run1 \
  --checkpoint-dir /persistent/run1/ckpt -- uv run python train.py
hpc job show JOB_ID
hpc job logs JOB_ID --follow
```

每个命令都接受 `--site`、`--json`、`--no-input`、`-q`、`-h`；会改变状态的命令接受 `--dry-run`。数据写 stdout，提示写 stderr。退出码：`0` 成功，`1` 错误，`2` 用法错误，`3` 未认证（运行 `hpc auth login`），`4` MFA 超时，`5` 被安全检查拒绝。`hpc help` 列出全部命令。

调试和交互用**工作区**：持久分配，带嵌套 tmux、命名任务窗口、快照恢复和自动保存。稳定的长时间运行用**作业**：普通 `sbatch` 作业，命令失败立即结束，日志和输出写到持久存储。

## 工作方式

```mermaid
flowchart LR
    A["本地 agent<br/>hpc"] -->|"SSH（或经持有机）"| L["登录节点<br/>登录 tmux + 辅助脚本"]
    L -->|"salloc + srun"| C["工作区<br/>计算节点 tmux、自动保存"]
    L -->|"sbatch"| J["批处理作业<br/>job-run"]
    C --> W["作业本地盘"]
    J --> W
    W -->|"经校验的快照"| P["持久存储"]
    J -->|"日志、输出、检查点"| P
    P -->|"下次工作区恢复"| W
```

登录节点会话持有每个工作区的 Slurm 分配；每个作业有自己的计算节点 tmux 和命名任务窗口。启动时恢复经校验的快照并开始周期保存：五分钟增量、六小时完整压缩、作业到期前再保存一次。批处理作业共用站点工具链和本地盘步骤，但不运行 tmux、自动保存或保活。本地盘对使用者透明：站点文件声明如何申请，代码通过 `HPC_LOCAL_DIR` 看到这个目录。站点没有本地盘时直接报错，绝不退回 home。本地盘装不下归档的恢复时，`hpc workspace create` 在提交前就拒绝。

交互式 MFA 由常开主机持有已认证的 SSH master。登录归属、连接复用和恢复见[持久 SSH 指南](docs/msi-persistent-ssh.md)。会话仍受 Slurm walltime 限制；恢复工作区本身不会续跑实验，续跑需要实验自己的检查点。

## 兼容性

共享核心面向 Linux 上的 Slurm。**MSI 是 `hpc` 命令已验证的站点**，PSC Bridges-2 是共享工作区核心已验证的参考站点；各版本证据见[验证记录](docs/verification.md)。

| 路线 | 支持情况 |
| --- | --- |
| 经持有 master 的交互式 MFA（`held-master`） | MSI 适配器；已验证。 |
| 纯密钥 SSH（`ssh-key`） | `hpc` 已实现该传输方式；需要站点适配器。 |
| `salloc` + 启动 `srun` 的工作区 | MSI 适配器；PSC 通过渲染的 profile bundle。 |
| `sbatch` 批处理作业 | MSI 适配器。 |
| 其他 Slurm 站点 | 根据实际观察在 `sites/` 下新增适配器，再做站点验收。 |
| 其他调度器 | 需要调度器适配器。 |

[`sbatch`](https://slurm.schedmd.com/sbatch.html)、[`salloc`](https://slurm.schedmd.com/salloc.html)
和 [`srun`](https://slurm.schedmd.com/srun.html) 是否可用、允许怎样使用取决于站点。`hpc` 需要 uv 和 Python 3.12+。集群辅助脚本要求登录节点和计算节点都有 Bash 4+、Python 3.6+、tmux、GNU tar、zstd、flock 和 GNU 工具。详见[运行与操作](docs/usage.md)。

## 指南

- [Agent skill](skills/hpc-workflow/SKILL.md)：建立、操作和恢复站点。
- [运行与操作](docs/usage.md)：命令、部署、健康检查和回滚。
- [持久 SSH](docs/msi-persistent-ssh.md)：MSI 以及可适配的持有 master 路线。
- [站点探测](skills/hpc-workflow/references/site-probing.md)：连接、资源、存储和工具链证据。
- [操作经验](skills/hpc-workflow/references/operations.md)：tmux 命名空间、CUDA/worker 环境和作业结束判断。
- [验收](skills/hpc-workflow/references/acceptance.md)和[验证记录](docs/verification.md)。
- [恢复](skills/hpc-workflow/references/recovery.md)：针对具体故障的处理。
- [相关工具](docs/related-tools.md)：其他 HPC 客户端、界面和 skill 合集。

## 在你的集群上试用

正在适配另一个 Slurm 站点？欢迎[提交 issue](https://github.com/playeriv65/hpc-agent-kit/issues/new/choose)，说明连接方式、分配策略和存储布局。公开报告里不要放私有站点文件、凭据、研究数据和原始日志。

两种语言的 README 和 `AGENTS.md` 中的 agent 约定要同步维护，见[维护说明](docs/usage.md#maintaining-the-repository)。仓库源代码采用 [MIT](LICENSE) 许可；完整的 [skill 包](skills/hpc-workflow/LICENSE.txt)同时提供 MIT-0，供要求该许可的市场使用。

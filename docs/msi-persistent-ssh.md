# MSI: authenticate once, reuse the connection

This guide describes the transport used by the source MSI installation and how
an agent can adapt it to another user's environment. A trusted, always-on Linux
host retains the authenticated MSI SSH connection. The desktop opens short SSH
calls to that host, which opens channels on the existing MSI connection.

```text
Desktop agent: hpc
  -> SSH to an always-on host on the permitted network
       -> transport tmux pane running the master (hpc on the holder)
            -> foreground OpenSSH master to one MSI login node
                 -> login tmux: control + allocate window (allocation holder)
                      -> allocated node: job-specific compute tmux
                           -> setup, autosave, named experiment windows
```

The source installation uses Windows and Linux desktops and an always-on lab server.
The agent stays on the desktop. The transport tmux runs on the lab server; login
and compute tmux run on MSI. Closing the desktop terminal or shutting down the
desktop does not own the lab server's SSH process. A healthy retained connection
lets subsequent commands reuse the completed authentication.

## Establish the actual route

Read MSI's [connection requirements](https://msi.umn.edu/getting-started/connecting/connecting-to-msi-systems)
and [SSH key guide](https://msi.umn.edu/getting-started/getting-started-and-access/interactive-connections-faqs/how-do-i-set-up-ssh-keys).
MSI documents campus/VPN access and Duo, including Duo when using registered SSH
keys. A public VPS is not automatically an eligible jump host. Establish a
permitted network route and the user's key registration before adapting this
pattern. Reusing an authenticated connection does not change the site's access
or authentication policy.

Record these facts privately:

- Desktop-to-holder SSH alias, owner and authentication method.
- Holder hostname, network access, OpenSSH/tmux versions and uptime expectations.
- MSI user and a permitted, named login node. The source route pins a named node;
  other users must verify their own node and shared-home service requirements.
- Private configuration, key and control-socket paths on the holder.
- Who performs explicit login, where prompts appear and when an attempt expires.
- The supported ordinary-command wrapper and its no-new-authentication behavior.

`ProxyJump` can provide network routing, but a master running on the desktop still
belongs to the desktop. To retain it across desktop shutdown, run the master on
the always-on host. The desktop and holder authenticate their own respective hops.
Do not depend on forwarding a laptop's SSH agent to keep the holder usable.

## Holder site file

`hpc` implements this route as `login.auth = "held-master"` in the MSI adapter.
On the holder, the private site file names the registered key and the control
socket; it has no `holder` entry because the master runs here:

```toml
# ~/.config/hpc-agent-kit/sites/msi.toml on the holder
adapter = "msi"

[login]
user = "YOUR_MSI_USER"
host = "NAMED_LOGIN_NODE.msi.umn.edu"
identity_file = "~/.config/hpc-agent-kit/sites/msi/id_ed25519"
control_path = "~/.ssh/hpc-control/msi.sock"

[slurm]
account = "YOUR_ACCOUNT"
```

Other machines name the holder's SSH alias instead (`holder = "HOLDER_ALIAS"`);
`hpc` there runs the holder's `hpc` over a plain SSH connection. Keep the site
file and key mode 600 and the socket directory mode 700: access to the control
socket grants use of the authenticated connection. `hpc` passes every OpenSSH
option itself (`-F none`), so user SSH configuration cannot redirect the master.
Verify the login node's host key through the site's trusted channel and the
user's normal interactive connection; the adapter default is
`StrictHostKeyChecking yes`.

The master runs with `-M -N` in the holder's transport tmux
(`login.transport_tmux`, default `hpc-transport`), with `ControlMaster no` and
`ControlPersist no` for every other client, so no ordinary call can elect itself
as a new master. See the OpenSSH
[ControlMaster](https://man.openbsd.org/ssh_config.5#ControlMaster),
[ControlPersist](https://man.openbsd.org/ssh_config.5#ControlPersist) and
[ServerAliveInterval](https://man.openbsd.org/ssh_config.5#ServerAliveInterval)
documentation. Keepalive settings detect a broken connection; they cannot
preserve it through host restart, network loss or server-side expiry. To adopt an
existing master, set `control_path` and `login.transport_tmux` to its socket and
tmux names; `hpc auth status` then reports it without touching it.

## Explicit login owns authentication

`hpc auth login` is the only command that may start MFA. It:

- reuses a healthy master (`HPC_LOGIN_REUSED`);
- serializes attempts with a lock and refuses a concurrent one (exit 5);
- removes a control socket only when it refuses connections, because a stale
  socket would make a new master run with multiplexing disabled;
- starts the master in the transport tmux and reads only pane output after its
  own attempt marker, never retained scrollback;
- answers one MFA prompt with the push option (`MFA_PUSH_REQUESTED`), reports the
  server's confirmation (`MFA_PUSH_SENT`) and waits the approval window
  (60 seconds), then fails with exit 4 without another attempt;
- stops a master that reports "disabling multiplexing" and fails at once;
- stops with exit 3 when a password is requested: the user answers it in the
  holder's transport tmux.

On other machines `hpc auth login` runs the holder's `hpc auth login` over SSH,
so the attempt and its lock stay on the holder. Do not put passwords or MFA
responses in scripts, site files, repository files or captured reports. Confirm
success with `hpc status`, which runs a real login-node command.
`hpc auth logout` stops the master and refuses while jobs are queued unless
`--force` is given.

## Ordinary calls reuse the master and fail closed

Every other command checks the control socket (`ssh -O check`) and opens a channel
on the master with public-key, password, keyboard-interactive, host-based and
GSSAPI authentication disabled. Without a master it returns exit code 3 and the
message to run `hpc auth login`; it never opens a new authenticated connection.
Scripts travel on stdin to `bash -s`, so no argument limit or quoting layer of the
desktop shell applies; files travel with SHA-256 verification (`hpc push`,
`hpc pull`).

## Recovery and connection capacity

| Observation | Action |
| --- | --- |
| Desktop disconnected; holder master healthy | Reconnect to the holder and reuse the master; inspect queue and routes. |
| Master absent or broken | Ordinary calls return failure. Inspect the transport pane; explicit login may create one new attempt. |
| Authentication pending or timed out | Complete the pending attempt or report its timeout; do not automatically send another Push. |
| Holder restarted or MSI closed the connection | Reauthenticate explicitly, then inspect the existing jobs and tmux hierarchy. |
| Multiplexed channel refused or commands saturate the connection | Bound Agent concurrency and close completed client channels. Record the site's actual channel limits; never fall back to a fresh authenticated connection. |
| SSH recovered, but an allocation holder or compute route is missing | Reconcile the durable request ID with Slurm and the existing tmux state before any replacement allocation. |

Keep SSH transport recovery, Slurm allocation ownership and workspace backup
recovery separate. Retaining an SSH connection does not extend a job's walltime;
losing it does not prove a job ended. Restore only verified, committed workspace
snapshots. Experiment resume requires its own complete checkpoint.

When adapting the pattern, verify that two independent ordinary calls use the
same master, that a disposable client's disconnect leaves it alive, and that
a missing master causes failure with no new authentication. Test connection
loss only against an isolated holder; never terminate the user's healthy master
as a test. Record observed host identities and pending checks in private notes.

## Smaller alternative: local ControlPersist

On a Linux/macOS desktop with a proven SSH route, `ControlMaster auto`, a private
`ControlPath` and `ControlPersist 10m` can retain an idle master after a terminal
closes. It expires after the configured idle interval and belongs to that
desktop. This is useful when desktop lifetime is sufficient. The always-on
holder pattern moves connection ownership away from the desktop and adds an
explicit login/ordinary-call boundary. Choose the variant that matches the
user's actual reliability requirements and permitted access.

"""Explicit authentication for held-master sites, run on the holder.

`login` is the only code path that may start MFA. It serializes attempts,
reuses a healthy master, removes only a control socket that refuses
connections, observes only pane output after its own attempt marker, answers
one MFA prompt, waits for the approval window and never retries on its own.
"""
import fcntl
import os
from pathlib import Path
import re
import shlex
import socket
import stat
import subprocess
import sys
import time

from .config import expand
from .errors import HpcError, ERROR, NOT_AUTHENTICATED, MFA_TIMEOUT, REFUSED
from .paths import state_dir
from .transport import check_master, master_options


def say(message):
    print(message, file=sys.stderr, flush=True)


def tmux(site, *arguments, check=False):
    argv = ['tmux', '-L', site.login['transport_tmux']['socket']] + list(arguments)
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, check=check)


def target(site):
    pane = site.login['transport_tmux']
    return pane['session'] + ':' + pane['window']


def pane_state(site):
    """'absent', or '<command>|<dead>' of the transport pane."""
    if tmux(site, 'has-session', '-t', site.login['transport_tmux']['session']).returncode != 0:
        return 'absent'
    return tmux(site, 'display-message', '-p', '-t', target(site), '#{pane_current_command}|#{pane_dead}').stdout.strip()


def site_state(site):
    path = state_dir() / 'sites' / site.name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def master_command(site, marker):
    argv = ['ssh'] + master_options(site) + ['-M', '-N', site.destination]
    # The marker separates this attempt from retained tmux scrollback. A held
    # master never depends on a forwarded agent.
    return 'printf "%s\\n" ' + shlex.quote(marker) + '; unset SSH_AUTH_SOCK; exec ' + shlex.join(argv)


def output_after(text, marker):
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if marker in lines[index]:
            return '\n'.join(lines[index + 1:])
    return ''


def login(site):
    host = socket.gethostname().split('.')[0]
    if check_master(site)[0]:
        say('HPC_LOGIN_REUSED ' + host)
        return 'reused'
    directory = site_state(site)
    lock = open(directory / 'login.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise HpcError(REFUSED, 'HPC_LOGIN_ALREADY_PENDING: another login attempt holds ' + str(directory / 'login.lock'))
    if check_master(site)[0]:
        say('HPC_LOGIN_REUSED ' + host)
        return 'reused'
    # A master that died without cleanup leaves its ControlPath behind; a new
    # `ssh -M` would then authenticate but run with multiplexing disabled.
    path = expand(site.login['control_path'])
    if path.exists() or path.is_symlink():
        ok, probe = check_master(site)
        if ok:
            say('HPC_LOGIN_REUSED ' + host)
            return 'reused'
        # Only a socket that refuses connections has no listening master.
        if stat.S_ISSOCK(os.lstat(path).st_mode) and 'Connection refused' in probe:
            path.unlink()
            say('HPC_STALE_SOCKET_REMOVED ' + str(path))
        else:
            raise HpcError(ERROR, 'HPC_LOGIN_FAILED: ControlPath %s exists but is not a stale socket: %s' % (path, probe))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker_file = directory / 'login-attempt.marker'
    state = pane_state(site)
    if state == 'ssh|0':
        if not marker_file.is_file():
            raise HpcError(REFUSED, 'HPC_LOGIN_PENDING_UNTRACKED: inspect the existing authentication pane')
        marker = marker_file.read_text().strip()
    else:
        marker = 'HPC_AUTH_ATTEMPT_%d_%d' % (time.time(), os.getpid())
        marker_file.write_text(marker + '\n')
        marker_file.chmod(0o600)
        command = master_command(site, marker)
        pane = site.login['transport_tmux']
        if state == 'absent':
            tmux(site, 'new-session', '-d', '-s', pane['session'], '-n', pane['window'], command, check=True)
        else:
            tmux(site, 'respawn-pane', '-k', '-t', target(site), command, check=True)
    mfa = site.login['mfa']
    sent = notified = False
    deadline = time.monotonic() + mfa['attempt_seconds']
    while time.monotonic() < deadline:
        if check_master(site)[0]:
            say('HPC_LOGIN_OK ' + host)
            return 'authenticated'
        text = output_after(tmux(site, 'capture-pane', '-p', '-t', target(site), '-S', '-200').stdout, marker)
        if re.search(mfa['sent'], text, re.I):
            if not notified:
                say('MFA_PUSH_SENT: approve the push on your phone within %d seconds' % mfa['approval_seconds'])
                notified = True
            if not sent:
                sent, deadline = True, time.monotonic() + mfa['approval_seconds']
        if not sent and re.search(re.escape(mfa['prompt']), text, re.I):
            tmux(site, 'send-keys', '-t', target(site), mfa['reply'], 'Enter')
            say('MFA_PUSH_REQUESTED: waiting for the server to confirm the push')
            sent, deadline = True, time.monotonic() + mfa['approval_seconds']
        if re.search(mfa['multiplexing_disabled'], text, re.I):
            # The authenticated master has no control socket, so nothing can reuse it.
            stopped = tmux(site, 'kill-pane', '-t', target(site)).returncode == 0
            raise HpcError(ERROR, 'HPC_LOGIN_FAILED: the new master could not bind %s (multiplexing disabled); %s'
                           % (path, 'stopped it, inspect that path before retrying' if stopped else 'could not stop its pane'))
        if re.search(re.escape(mfa['password']), text, re.I):
            pane = site.login['transport_tmux']
            raise HpcError(NOT_AUTHENTICATED, 'HPC_PASSWORD_REQUIRED: on %s run `tmux -L %s attach -t %s` and answer it'
                           % (host, pane['socket'], pane['session']))
        state = pane_state(site)
        if state == 'absent' or state.endswith('|1'):
            raise HpcError(ERROR, 'HPC_LOGIN_FAILED: authentication pane exited; no replacement attempt started')
        time.sleep(1)
    raise HpcError(MFA_TIMEOUT, 'HPC_LOGIN_TIMEOUT: no second authentication attempt was started')


def status(site):
    ok, detail = check_master(site)
    return dict(authenticated=ok, holder=socket.gethostname().split('.')[0], master=detail, pane=pane_state(site))


def logout(site):
    """Stop the held master; the caller has already applied the live-work guard."""
    argv = ['ssh'] + master_options(site) + ['-O', 'exit', site.destination]
    result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    if result.returncode != 0:
        raise HpcError(ERROR, 'master did not stop: ' + result.stdout.strip())
    return result.stdout.strip()

"""Run scripts on the site login node over the site's authentication route.

held-master: an OpenSSH master to the login node runs on an always-on holder.
On the holder, calls open channels on that master and never authenticate; a
missing master fails with exit code 3. Elsewhere, calls run the holder's `hpc`
over a plain SSH connection to the holder.

ssh-key: calls open an ordinary key-authenticated connection to the login node.
"""
import shlex
import subprocess
import sys

from .config import expand
from .errors import HpcError, ERROR, NOT_AUTHENTICATED

# A channel on an existing master must never fall back to new authentication.
NO_AUTH = ['-o', 'BatchMode=yes', '-o', 'PubkeyAuthentication=no', '-o', 'HostbasedAuthentication=no',
           '-o', 'KbdInteractiveAuthentication=no', '-o', 'PasswordAuthentication=no',
           '-o', 'GSSAPIAuthentication=no']
UNREACHABLE = 255


def not_authenticated(site):
    return HpcError(NOT_AUTHENTICATED, site.name + ': not authenticated; run `hpc auth login`')


def master_options(site):
    """Options shared by the master and its channels; user SSH config is not read."""
    login = site.login
    return ['-F', 'none', '-o', 'IdentityFile=' + str(expand(login['identity_file'])), '-o', 'IdentitiesOnly=yes',
            '-o', 'ControlPath=' + str(expand(login['control_path'])), '-o', 'ControlMaster=no',
            '-o', 'ControlPersist=no', '-o', 'ServerAliveInterval=' + str(login['server_alive_interval']),
            '-o', 'ServerAliveCountMax=' + str(login['server_alive_count_max']),
            '-o', 'ConnectTimeout=' + str(login['connect_timeout']), '-o', 'ForwardAgent=no',
            '-o', 'StrictHostKeyChecking=' + login['strict_host_key_checking'], '-o', 'TCPKeepAlive=yes']


def check_master(site):
    """True when the control socket answers; a check never opens a new connection."""
    argv = ['ssh'] + master_options(site) + ['-o', 'BatchMode=yes', '-o', 'ProxyCommand=false',
                                            '-O', 'check', site.destination]
    result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return result.returncode == 0, result.stdout.decode(errors='replace').strip()


def holder_argv(site, arguments, tty=False):
    login = site.login
    command = login['holder_command'] + ' ' + shlex.join(['--site', login.get('holder_site', site.name)] + arguments)
    return (['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=' + str(login['connect_timeout'])]
            + (['-tt'] if tty else []) + [login['holder'], command])


def login_argv(site, remote_command, tty=False):
    """Argv that runs REMOTE_COMMAND on the login node from this machine (holder or ssh-key)."""
    tty_flag = ['-tt'] if tty else []
    if site.auth == 'held-master':
        ok, _ = check_master(site)
        if not ok:
            raise not_authenticated(site)
        return ['ssh'] + master_options(site) + NO_AUTH + tty_flag + [site.destination, remote_command]
    login = site.login
    return (['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=' + str(login['connect_timeout'])]
            + tty_flag + [site.destination, remote_command])


def forwarded(site):
    return site.auth == 'held-master' and bool(site.holder)


def finish(site, result):
    if result.returncode == UNREACHABLE:
        target = site.holder if forwarded(site) else site.login['host']
        raise HpcError(ERROR, site.name + ': SSH to ' + target + ' failed')
    return result


def run_script(site, script, capture=False):
    """Run a Bash script on the login node; stdin carries the script, never argv."""
    data = script.replace('\r\n', '\n').encode()
    if forwarded(site):
        argv = holder_argv(site, ['_held-exec'])
    else:
        argv = login_argv(site, 'bash -s')
    stdout = subprocess.PIPE if capture else None
    sys.stdout.flush()
    return finish(site, subprocess.run(argv, input=data, stdout=stdout))


def interactive(site, remote_command, hpc_arguments):
    """Attach a terminal: locally through the master, or via the holder's `hpc`."""
    argv = holder_argv(site, hpc_arguments, tty=True) if forwarded(site) else login_argv(site, remote_command, tty=True)
    return finish(site, subprocess.run(argv)).returncode


def forward(site, hpc_arguments, capture=False):
    """Run the holder's `hpc` with the same arguments (authentication lives there)."""
    stdout = subprocess.PIPE if capture else None
    return finish(site, subprocess.run(holder_argv(site, hpc_arguments), stdout=stdout))

"""Shared fixtures: a private MSI site file and its rendered release in a fake home."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from hpc_kit import config, render  # noqa: E402

PRIVATE = '''adapter = "msi"
[login]
user = "tester"
host = "login.invalid"
holder = "{holder}"
identity_file = "~/.ssh/id_test"
control_path = "{control}"
[login.transport_tmux]
socket = "{tmux}"
session = "{tmux}"
[slurm]
account = "test-account"
[local_disk]
root = "{local}"
workspace_dir = "{local}/$USER/workspace-{{job}}"
job_dir = "{local}/$USER/job-{{job}}"
[storage]
results = "{results}"
'''


def write_site(directory, holder='', name='msi'):
    """Create HPC_CONFIG_DIR content under DIRECTORY and return its path."""
    directory = Path(directory)
    (directory / 'config/sites').mkdir(parents=True, exist_ok=True)
    (directory / 'local').mkdir(exist_ok=True)
    text = PRIVATE.format(holder=holder, control=directory / 'ctl.sock', tmux='hpc-test-' + directory.name[-8:],
                          local=directory / 'local', results=directory / 'results')
    (directory / 'config/sites' / (name + '.toml')).write_text(text)
    return directory / 'config'


def load(config_dir, name='msi'):
    previous = os.environ.get('HPC_CONFIG_DIR')
    os.environ['HPC_CONFIG_DIR'] = str(config_dir)
    try:
        return config.load_site(name)
    finally:
        if previous is None:
            del os.environ['HPC_CONFIG_DIR']
        else:
            os.environ['HPC_CONFIG_DIR'] = previous


def install(site, home):
    """Write the rendered release where the installer would put it; return the helper directory."""
    home = Path(home)
    for name, data in render.release(site).items():
        kind, member = name.split('/', 1)
        target = home / (site.helper_dir if kind == 'libexec' else '.config/' + site.namespace + '-allocate') / member
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o700 if kind == 'libexec' else 0o600)
    return home / site.helper_dir

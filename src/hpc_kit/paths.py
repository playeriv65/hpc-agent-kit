"""Locate kit resources in an installed wheel or a source checkout."""
import os
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent


def kit_root():
    """Directory holding common/ and sites/ (bundled in wheels, repository root otherwise)."""
    bundled = PACKAGE / 'kit'
    return bundled if bundled.is_dir() else PACKAGE.parents[1]


def config_dir():
    return Path(os.environ.get('HPC_CONFIG_DIR') or Path.home() / '.config' / 'hpc-agent-kit')


def state_dir():
    return Path(os.environ.get('HPC_STATE_DIR') or Path.home() / '.local' / 'state' / 'hpc-agent-kit')

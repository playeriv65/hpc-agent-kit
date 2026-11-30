"""Verify versions, remote-runtime compatibility, the packaged skill and the absence of keys."""
import ast
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
# Helpers that run on cluster nodes with system Python 3.6.
REMOTE_PYTHON = ('common/allocation.py', 'common/agent-state.py', 'common/health.py', 'common/install-release.py')
KEY = re.compile(rb'BEGIN (?:OPENSSH |RSA |EC |DSA )?PRIVATE KEY')


def files():
    """Tracked files in a checkout; every file outside ignored directories in an unpacked copy."""
    if (ROOT / '.git').exists():
        listing = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, stdout=subprocess.PIPE, check=True).stdout
        return [ROOT / name for name in listing.decode().split('\0') if name and (ROOT / name).is_file()]
    ignored = {'.git', '.venv', '__pycache__', 'private', 'outputs'}
    return [path for path in ROOT.rglob('*') if path.is_file() and not ignored & set(path.relative_to(ROOT).parts)]


def check():
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    package = re.search(r"__version__ = '([^']+)'", (ROOT / 'src/hpc_kit/__init__.py').read_text()).group(1)
    skill = re.search(r'^  version: "?([^"\n]+)"?$', (ROOT / 'skills/hpc-workflow/SKILL.md').read_text(), re.M).group(1)
    if not version == package == skill:
        raise ValueError('Versions differ: pyproject %s, package %s, skill %s' % (version, package, skill))
    for name in REMOTE_PYTHON:
        ast.parse((ROOT / name).read_text(), feature_version=(3, 6))
    bash = shutil.which('bash')
    shell = [path for path in files() if path.read_bytes().startswith(b'#!/usr/bin/env bash') or path.suffix == '.sh']
    if bash and sys.platform != 'win32':
        for path in shell:
            subprocess.run([bash, '-n', str(path)], check=True)
    for path in files():
        if KEY.search(path.read_bytes()):
            raise ValueError('Private key material in ' + str(path.relative_to(ROOT)))
    subprocess.run([sys.executable, str(ROOT / 'common/build_skill.py'), '--check'], check=True, capture_output=True)
    return dict(version=version, files=len(files()), shell_checked=bool(bash and sys.platform != 'win32'))


if __name__ == '__main__':
    print(json.dumps(check(), sort_keys=True))

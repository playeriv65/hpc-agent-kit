"""Run the Linux suite on a Linux host over SSH in a fresh temporary directory, then remove it.

Usage: uv run python common/run_linux_tests.py --host SSH_ALIAS [unittest arguments...]
The host needs Python 3.12+, Bash 4+, tmux, zstd, flock and GNU tools. No scheduler,
GPU or site connection is used.
"""
import argparse
import io
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]


def tracked_files():
    listing = subprocess.run(['git', 'ls-files', '-co', '--exclude-standard', '-z'], cwd=ROOT,
                             stdout=subprocess.PIPE, check=True).stdout
    return [name for name in listing.decode().split('\0') if name and (ROOT / name).is_file()]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--host', required=True)
    parser.add_argument('--python', default='python3')
    args, unittest_args = parser.parse_known_args()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        for name in tracked_files():
            archive.add(ROOT / name, arcname=name)
    command = ('set -e; dir="$(mktemp -d "${TMPDIR:-/tmp}/hpc-kit-test.XXXXXX")"; trap \'rm -rf "$dir"\' EXIT; '
               'tar -xzf - -C "$dir"; cd "$dir"; echo "fixture: $dir"; '
               + shlex.quote(args.python) + ' common/check_repo.py && '
               + shlex.quote(args.python) + ' -m unittest discover -s common/tests ' + shlex.join(unittest_args or ['-v']))
    result = subprocess.run(['ssh', '-o', 'BatchMode=yes', args.host, command], input=buffer.getvalue())
    return result.returncode


if __name__ == '__main__':
    sys.exit(main())

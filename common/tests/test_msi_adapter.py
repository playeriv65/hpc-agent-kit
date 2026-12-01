"""MSI adapter helpers rendered from the kit; real tmux, stub scheduler, no allocation."""
import ast
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import uuid

import kit_fixture


class MsiAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.site = kit_fixture.load(kit_fixture.write_site(self.base))
        self.home = self.base / 'home'
        self.helpers = kit_fixture.install(self.site, self.home)
        self.label = 'hpc-test-' + uuid.uuid4().hex[:10]

    def test_release_helpers_parse_and_live_off_path(self):
        names = sorted(path.name for path in self.helpers.iterdir())
        self.assertEqual(names, ['agent-state', 'allocate', 'allocate-boot', 'allocate-inner-run', 'allocation',
                                 'cuda-toolkit', 'health', 'job-run', 'job-submit', 'local-snapshot', 'toolchain'])
        for path in self.helpers.iterdir():
            data = path.read_text()
            self.assertNotIn('@SITE@', data); self.assertNotIn('@HELPER@', data); self.assertNotIn('@BOOT_GUARD@', data)
            self.assertNotIn('$core_bin/msi-', data)
            with self.subTest(helper=path.name):
                if data.startswith('#!/usr/bin/env bash'):
                    subprocess.check_call(['bash', '-n', str(path)])
                else:
                    ast.parse(data, feature_version=(3, 6))
        config = (self.home / '.config/msi-allocate/allocate.env').read_text()
        self.assertIn('HPC_CORE_BIN="$HOME/.local/share/hpc-agent-kit/msi/bin"', config)
        self.assertIn('MSI_ALLOCATE_ACCOUNT="test-account"', config)
        self.assertIn('MSI_ALLOCATE_GPU_TMP="100G"', config)

    def test_login_tmux_is_created_once_and_never_modified(self):
        config = self.base / 'allocate.env'
        config.write_text('HPC_CORE_BIN=' + str(self.helpers) + '\nMSI_REMOTE_SOCKET=' + self.label + '\nMSI_REMOTE_SESSION=validation\n')
        env = dict(os.environ, MSI_ALLOCATE_CONFIG=str(config))
        self.addCleanup(subprocess.call, ['tmux', '-L', self.label, 'kill-server'], stderr=subprocess.DEVNULL)

        def ensure():
            return subprocess.run(['bash', str(self.helpers / 'allocate'), 'ensure-login-tmux'], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=15)

        def windows():
            return subprocess.check_output(['tmux', '-L', self.label, 'list-windows', '-t', 'validation', '-F',
                                            '#{window_id}|#{window_name}|#{pane_pid}'], universal_newlines=True)

        created = ensure()
        self.assertEqual(created.returncode, 0, created.stdout)
        self.assertIn('created login tmux', created.stdout)
        self.assertEqual([line.split('|')[1] for line in windows().splitlines()], ['control'])
        subprocess.check_call(['tmux', '-L', self.label, 'new-window', '-d', '-t', 'validation:', '-n', 'allocate',
                               'bash', '--noprofile', '--norc'])
        before = windows()
        repeated = ensure()
        self.assertEqual((repeated.returncode, repeated.stdout), (0, ''))
        self.assertEqual(windows(), before)

    def test_allocation_delegation_reaches_the_candidate_helper(self):
        bin_path = self.base / 'candidate'; bin_path.mkdir()
        marker = self.base / 'delegation'
        stub = bin_path / 'allocate'
        stub.write_text('#!/bin/bash\nprintf "%s|%s|%s\\n" "$HPC_CORE_BIN" "$MSI_LOCAL_SNAPSHOT_ARCHIVE" "$*" > ' + str(marker) + '\n')
        stub.chmod(0o700)
        helper = bin_path / 'allocation'
        helper.write_bytes((self.helpers / 'allocation').read_bytes()); helper.chmod(0o700)
        for name, body in {'squeue': 'exit 0', 'pgrep': 'exit 1'}.items():
            fake = bin_path / name; fake.write_text('#!/bin/bash\n' + body + '\n'); fake.chmod(0o700)
        config = self.base / 'allocate.env'
        config.write_text(''.join('MSI_ALLOCATE_' + line + '\n' for line in (
            'GPU_TYPES=v100', 'GPU_V100_PARTITION=gpu-test', 'GPU_V100_COUNTS=1', 'GPU_WALLTIME=00:04:00')) +
            'HPC_CORE_BIN=' + str(bin_path) + '\nMSI_REMOTE_SOCKET=' + self.label + '\nMSI_REMOTE_SESSION=validation\n')
        env = dict(os.environ, PATH=str(bin_path) + ':' + os.environ['PATH'], MSI_ALLOCATE_CONFIG=str(config),
                   MSI_LOCAL_SNAPSHOT_ARCHIVE=str(self.base / 'archive with spaces'),
                   MSI_ALLOCATE_STATE_DIR=str(self.base / 'state'))
        subprocess.check_call(['tmux', '-L', self.label, 'new-session', '-d', '-s', 'validation', '-n', 'control',
                               'bash', '--noprofile', '--norc'])
        self.addCleanup(subprocess.call, ['tmux', '-L', self.label, 'kill-server'])
        result = subprocess.run(['bash', str(self.helpers / 'allocate'), 'gpu', 'v100', '1', '00:04:00', '--account', 'other-acct'],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        for _ in range(50):
            if marker.exists(): break
            time.sleep(0.1)
        hpc_core_bin, archive, arguments = marker.read_text().strip().split('|')
        self.assertEqual((hpc_core_bin, archive), (str(bin_path), str(self.base / 'archive with spaces')))
        self.assertIn('--account=other-acct', arguments)
        self.assertIn('--partition=gpu-test', arguments)

    def test_toolchain_builds_cuda_only_for_gpu_jobs(self):
        marker = self.base / 'toolkit-ran'
        toolkit = self.helpers / 'cuda-toolkit'
        toolkit.write_text('#!/bin/bash\ntouch "' + str(marker) + '"\necho /local/cuda\n'); toolkit.chmod(0o700)
        local = self.base / 'local/job'
        for kind in ('gpu', 'cpu'):
            with self.subTest(kind=kind):
                marker.unlink() if marker.exists() else None
                output = subprocess.check_output([str(self.helpers / 'toolchain'), 'env', '--kind', kind, '--local-dir', str(local)],
                                                 env=dict(os.environ, HOME=str(self.home), HPC_CORE_BIN=str(self.helpers)),
                                                 universal_newlines=True)
                values = dict(line.split('=', 1) for line in output.splitlines())
                self.assertEqual(values['HPC_LOCAL_DIR'], str(local))
                self.assertEqual(values['HF_HOME'], str(local / 'cache/huggingface'))
                self.assertTrue((local / 'cache/huggingface').is_dir())
                self.assertEqual(marker.exists(), kind == 'gpu')
                self.assertEqual(values.get('CUDA_HOME'), '/local/cuda' if kind == 'gpu' else None)
                self.assertEqual(values.get('MSI_HOST_COMPILER_MODULE'), 'gcc/11.3.0' if kind == 'gpu' else None)


if __name__ == '__main__':
    unittest.main()

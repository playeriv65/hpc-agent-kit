"""The `hpc` command end to end against a fake SSH route, a fake login home and stub Slurm."""
import json
import os
from pathlib import Path
import random
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import kit_fixture

FAKE_SSH = r'''#!/bin/bash
# Fake OpenSSH: -O obeys FAKE_MASTER; other calls run the remote command locally.
printf '%s\n' "$*" >> "$FAKE_SSH_LOG"
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [[ "${args[i]}" == -O ]]; then
    case "${args[i+1]}" in
      check) [[ "${FAKE_MASTER:-1}" == 1 ]] && { echo 'Master running (pid=1)'; exit 0; }
             echo 'Control socket connect: No such file or directory' >&2; exit 255 ;;
      exit) echo 'Exit request sent.'; exit 0 ;;
    esac
  fi
done
command="${args[-1]}"
if [[ "$command" == *'/hpc '* ]]; then
  exec env HOME="$FAKE_HOLDER_HOME" HPC_CONFIG_DIR="$FAKE_HOLDER_CONFIG" bash -c "$command"
fi
exec env HOME="$FAKE_REMOTE_HOME" USER=tester bash -c "$command"
'''

STUBS = {
    'squeue': 'cat "$HOME/queue" 2>/dev/null || true',
    'sacct': 'cat "$HOME/sacct" 2>/dev/null || true',
    'scontrol': 'exit 0',
    'sbatch': '''if [[ " $* " == *" --test-only "* ]]; then
  echo "sbatch: Job 99 to start at 2026-12-01T10:00:00 using 4 processors on nodes cn1 in partition msismall" >&2; exit 0
fi
echo call >> "$HOME/sbatch.calls"
printf '%s\\n' "$@" > "$HOME/sbatch.args"; cp "${@: -1}" "$HOME/job.sbatch"; echo 4242''',
}

# salloc grants FAKE_JOB_ID once $HOME/go exists, then runs the step command as srun would.
SALLOC = '''#!/bin/bash
echo call >> "$HOME/salloc.calls"
printf 'salloc: Granted job allocation %s\n' "$FAKE_JOB_ID"
while [[ ! -e "$HOME/go" ]]; do sleep 0.1; done
while (($#)) && [[ "$1" != srun ]]; do shift; done
shift
while [[ "${1:-}" == --* ]]; do shift; done
SLURM_JOB_ID="$FAKE_JOB_ID" exec "$@"
'''


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / 'remote'; self.remote.mkdir()
        self.holder_home = self.root / 'holder'; (self.holder_home / '.local/bin').mkdir(parents=True)
        self.holder_config = kit_fixture.write_site(self.root / 'holder-site')
        self.client_config = kit_fixture.write_site(self.root / 'client-site', holder='holder-alias')
        self.site = kit_fixture.load(self.holder_config)
        fake = self.root / 'bin'; fake.mkdir()
        (fake / 'ssh').write_text(FAKE_SSH)
        for name, body in STUBS.items():
            (fake / name).write_text('#!/bin/bash\n' + body + '\n')
        for path in fake.iterdir():
            path.chmod(0o700)
        hpc = self.holder_home / '.local/bin/hpc'
        hpc.write_text('#!/bin/bash\nexec "%s" -m hpc_kit "$@"\n' % sys.executable); hpc.chmod(0o700)
        self.log = self.root / 'ssh.log'
        self.env = dict(os.environ, PATH=str(fake) + ':' + os.environ['PATH'], PYTHONPATH=str(kit_fixture.ROOT / 'src'),
                        FAKE_SSH_LOG=str(self.log), FAKE_REMOTE_HOME=str(self.remote), FAKE_HOLDER_HOME=str(self.holder_home),
                        FAKE_HOLDER_CONFIG=str(self.holder_config), HPC_CONFIG_DIR=str(self.holder_config),
                        HPC_STATE_DIR=str(self.root / 'state'), FAKE_MASTER='1')

    def hpc(self, *arguments, client=False, **env):
        environment = dict(self.env, **env)
        if client:
            environment['HPC_CONFIG_DIR'] = str(self.client_config)
        return subprocess.run([sys.executable, '-m', 'hpc_kit'] + list(arguments), env=environment, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=60)

    def deploy(self):
        result = self.hpc('site', 'deploy', '--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_calls_without_a_master_report_not_authenticated(self):
        for client in (False, True):
            with self.subTest(client=client):
                result = self.hpc('exec', '--', 'true', client=client, FAKE_MASTER='0')
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn('hpc auth login', result.stderr)

    def test_exec_returns_output_and_status_directly_and_through_the_holder(self):
        for client in (False, True):
            with self.subTest(client=client):
                result = self.hpc('exec', '--', 'bash', '-c', 'echo "a b"; exit 7', client=client)
                self.assertEqual((result.returncode, result.stdout), (7, 'a b\n'), result.stderr)
        self.assertIn('holder-alias', self.log.read_text())

    def test_status_headline_and_auth(self):
        self.deploy()
        result = self.hpc('status')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], 'site msi · tester@login.invalid · account test-account')
        result = self.hpc('auth', 'status', '--json', client=True, FAKE_MASTER='0')
        self.assertEqual(result.returncode, 3)
        self.assertFalse(json.loads(result.stdout)['auth']['authenticated'])

    def test_push_and_pull_verify_checksums(self):
        source = self.root / 'data.bin'; source.write_bytes(os.urandom(70000) + b"'quote\n")
        result = self.hpc('push', str(source), '~/inbox/data.bin', client=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.remote / 'inbox/data.bin').read_bytes(), source.read_bytes())
        target = self.root / 'back.bin'
        result = self.hpc('pull', '~/inbox/data.bin', str(target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_deploy_installs_off_path_retires_old_helpers_and_guards_live_jobs(self):
        old = self.remote / '.local/bin/msi-allocate'; old.parent.mkdir(parents=True); old.write_text('#!/bin/bash\n')
        result = self.deploy()
        record = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(record['action'], 'committed')
        self.assertIn('.local/bin/msi-allocate', record['retired'])
        self.assertFalse(old.exists())
        self.assertTrue((self.remote / '.local/share/hpc-agent-kit/msi/bin/allocate').is_file())
        self.assertTrue(Path(record['backup']).is_dir())
        again = json.loads(self.deploy().stdout)
        self.assertEqual(set(again['changes'].values()), {'unchanged'})
        (self.remote / 'queue').write_text('123|RUNNING|hpc-job:msi:train\n')
        refused = self.hpc('site', 'rollback', record['backup'])
        self.assertEqual(refused.returncode, 5, refused.stderr)
        self.assertIn('deployment refused', refused.stderr)
        # Unrelated running jobs and pending kit jobs never block.
        (self.remote / 'queue').write_text('120|RUNNING|\n121|PENDING|hpc-core:msi:abc\n')
        restored = self.hpc('site', 'rollback', record['backup'])
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        self.assertTrue(old.exists())

    def test_logout_refuses_with_queued_jobs_unless_forced(self):
        (self.remote / 'queue').write_text('123\n')
        self.assertEqual(self.hpc('auth', 'logout').returncode, 5)
        self.assertNotIn('-O exit', self.log.read_text())
        self.assertEqual(self.hpc('auth', 'logout', '--force').returncode, 0)
        self.assertIn('-O exit', self.log.read_text())

    def test_estimate_parses_the_scheduler_answer_without_deployed_helpers(self):
        result = self.hpc('estimate', '--cpu', '4', '--time', '00:30:00', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual((data['start'], data['partition'], data['submitted']), ('2026-12-01T10:00:00', 'msismall', False))

    def submit(self, name, *command, extra=()):
        result = self.hpc('job', 'submit', '--cpu', '4', '--time', '00:10:00', '--name', name, *extra, '--json', '--', *command)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def run_job(self, **env):
        return subprocess.Popen(['bash', str(self.remote / 'job.sbatch')], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True, env=dict(os.environ, HOME=str(self.remote), USER='tester',
                                                                  SLURM_JOB_ID='4242', PATH=self.env['PATH'], **env))

    def test_job_submit_runs_once_and_copies_outputs(self):
        self.deploy()
        record = self.submit('smoke', 'bash', '-c', 'echo result > "$HPC_OUTPUT_DIR/result.txt"; echo "$HPC_LOCAL_DIR"')
        self.assertEqual(record['job_id'], '4242')
        arguments = (self.remote / 'sbatch.args').read_text().splitlines()
        for expected in ('--partition=msismall', '--cpus-per-task=4', '--account=test-account', '--tmp=100G',
                         '--time=00:10:00', '--job-name=smoke'):
            self.assertIn(expected, arguments)
        output = next(item for item in arguments if item.startswith('--output='))
        self.assertTrue(output.startswith('--output=' + str(self.root / 'holder-site/results/jobs/smoke-%j-')), output)
        process = self.run_job()
        out, _ = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, out)
        local = self.root / 'holder-site/local/tester/job-4242'
        self.assertIn(str(local), out)
        results = self.root / 'holder-site/results/jobs/smoke-4242'
        self.assertEqual((results / 'output/result.txt').read_text(), 'result\n')
        self.assertIn('HPC_JOB_END job=4242 exit=0', out)

    def test_request_id_replay_reports_the_job_instead_of_submitting_again(self):
        self.deploy()
        (self.remote / 'queue').write_text('77|RUNNING|\n')  # unrelated jobs never block
        first = self.submit('replay', 'true', extra=('--request', 'r-1'))
        second = self.submit('replay', 'true', extra=('--request', 'r-1'))
        self.assertEqual((first['job_id'], second['job_id'], second.get('reused')), ('4242', '4242', True))
        self.assertEqual((self.remote / 'sbatch.calls').read_text(), 'call\n')
        self.assertIn('--comment=hpc-job:msi:r-1', (self.remote / 'sbatch.args').read_text().splitlines())
        changed = self.hpc('job', 'submit', '--cpu', '2', '--name', 'replay', '--request', 'r-1', '--', 'true')
        self.assertEqual(changed.returncode, 2, changed.stderr)

    def test_unknown_submission_outcome_never_submits_again(self):
        self.deploy()
        sbatch = Path(self.env['PATH'].split(':')[0]) / 'sbatch'
        sbatch.write_text('#!/bin/bash\necho call >> "$HOME/sbatch.calls"; kill -9 $PPID\n')
        result = self.hpc('job', 'submit', '--cpu', '4', '--time', '00:10:00', '--name', 'lost', '--request', 'r-2', '--', 'true')
        self.assertNotEqual(result.returncode, 0)
        again = self.hpc('job', 'submit', '--cpu', '4', '--time', '00:10:00', '--name', 'lost', '--request', 'r-2', '--json', '--', 'true')
        self.assertEqual(again.returncode, 5, again.stdout + again.stderr)
        self.assertEqual(json.loads(again.stdout)['phase'], 'submission_unknown')
        self.assertEqual((self.remote / 'sbatch.calls').read_text(), 'call\n')

    def test_failing_command_ends_the_job_at_once(self):
        self.deploy()
        self.submit('broken', 'bash', '-c', 'echo partial > "$HPC_OUTPUT_DIR/partial.txt"; exit 3')
        started = time.monotonic()
        process = self.run_job()
        out, _ = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 3, out)
        self.assertLess(time.monotonic() - started, 20)
        self.assertIn('HPC_JOB_END job=4242 exit=3', out)
        self.assertTrue((self.root / 'holder-site/results/jobs/broken-4242/output/partial.txt').is_file())

    def test_checkpoint_signal_reaches_the_command(self):
        self.deploy()
        checkpoint = self.root / 'holder-site/results/checkpoints'
        program = ('import os, signal, sys, time\n'
                   'def save(*_):\n    open(os.path.join(os.environ["HPC_CHECKPOINT_DIR"], "saved"), "w").close(); sys.exit(0)\n'
                   'signal.signal(signal.SIGUSR1, save)\nprint("ready", flush=True)\ntime.sleep(60)\n')
        self.submit('ckpt', sys.executable, '-c', program, extra=('--checkpoint-dir', str(checkpoint)))
        self.assertIn('--signal=B:USR1@300', (self.remote / 'sbatch.args').read_text().splitlines())
        process = self.run_job()
        for line in process.stdout:
            if line.strip() == 'ready':
                break
        process.send_signal(signal.SIGUSR1)
        out, _ = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, out)
        self.assertTrue((checkpoint / 'saved').exists())

    def test_job_without_local_disk_fails_instead_of_using_home(self):
        self.deploy()
        self.submit('nolocal', 'true')
        (self.root / 'holder-site/local').rmdir()
        process = self.run_job()
        out, _ = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1, out)
        self.assertIn('local disk', out)

    def test_workspace_create_queues_a_task_the_cluster_starts_when_ready(self):
        self.deploy()
        job, label = str(800000000 + random.randrange(100000000)), 'hpc-test-' + uuid.uuid4().hex[:10]
        salloc = Path(self.env['PATH'].split(':')[0]) / 'salloc'
        salloc.write_text(SALLOC); salloc.chmod(0o700)
        for socket_name in (label, 'alloc-' + job):
            self.addCleanup(subprocess.call, ['tmux', '-L', socket_name, 'kill-server'], stderr=subprocess.DEVNULL)
        env = dict(MSI_REMOTE_SOCKET=label, MSI_REMOTE_SESSION='login', FAKE_JOB_ID=job, MSI_ALLOCATE_AUTOSAVE_INTERVAL='3600',
                   HPC_ALLOWED_LOCAL_PREFIX=str(self.root / 'holder-site/local/tester') + '/',
                   MSI_LOCAL_SNAPSHOT_ARCHIVE=str(self.root / 'archive/workspace.tar.zst'))
        count = self.root / 'count'
        create = ('workspace', 'create', '--cpu', '2', '--time', '00:15:00', '--request', 'ws-q', '--task-name', 'smoke',
                  '--', 'bash', '-c', 'echo ran >> "$0"; echo done', str(count))
        started = time.monotonic()
        result = self.hpc(*create, **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn('task ID: ws-q-smoke', result.stderr)
        queued = json.loads(self.hpc('task', 'show', 'ws-q-smoke', '--json').stdout)
        self.assertEqual((queued['phase'], queued['workspace'], queued['window']), ('queued', 'ws-q', 'smoke'))
        # No client call from here on: the allocation starts and its bootstrap dispatches the task.
        (self.remote / 'go').touch()
        done = self.remote / '.local/state/msi-allocate/completions/ws-q-smoke.done'
        for _ in range(900):
            if done.exists(): break
            time.sleep(0.1)
        evidence = [self.remote / '.local/state/msi-allocate/allocations/ws-q.log', self.remote / ('logs/msi/autosave-' + job + '.log')]
        self.assertTrue(done.exists(), '\n'.join(path.read_text(errors='replace') for path in evidence if path.exists()))
        shown = json.loads(self.hpc('task', 'show', 'ws-q-smoke', '--json').stdout)
        self.assertEqual((shown['phase'], shown['exit_code'], shown['job_id']), ('completed', 0, job))
        self.assertIn('done', self.hpc('task', 'logs', 'ws-q-smoke').stdout)
        workspace = self.hpc('workspace', 'show', 'ws-q', **env).stdout
        self.assertIn('task        ws-q-smoke in window smoke; dispatched', workspace)
        replay = self.hpc(*create, **env)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(((self.remote / 'salloc.calls').read_text(), count.read_text()), ('call\n', 'ran\n'))
        changed = self.hpc(*create[:-2], 'echo other', str(count), **env)
        self.assertNotEqual(changed.returncode, 0, changed.stdout)
        self.assertIn('changed configuration', changed.stderr + changed.stdout)
        self.assertEqual(self.hpc('workspace', 'create', '--cpu', '2', '--task-name', 'x').returncode, 2)

    def test_workspace_create_refuses_a_local_disk_smaller_than_the_restore(self):
        self.deploy()
        archive = self.root / 'archive/workspace.tar.zst'
        generation = Path(str(archive) + '.generations/gen-20261130T000000000000000-test')
        (generation / 'full.tar.zst.inc').mkdir(parents=True)
        with (generation / 'full.tar.zst').open('wb') as stream:
            stream.truncate(2 ** 30)
        (generation / 'full.tar.zst.inc/snapshot.snar').write_text('')
        record = dict(schema_version=1, files={'full.tar.zst': '0', 'full.tar.zst.inc/snapshot.snar': '0'},
                      unpacked_bytes={'full.tar.zst': 6 * 2 ** 30})
        (generation / 'manifest.json').write_text(json.dumps(record))
        Path(str(archive) + '.current').symlink_to(generation)
        env = dict(MSI_LOCAL_SNAPSHOT_ARCHIVE=str(archive))
        create = ('workspace', 'create', '--cpu', '2', '--mem', '8G', '--time', '00:15:00')
        # (6G unpacked + 1G largest pack) * 1.2 = 8.4G
        for extra in ((), ('--dry-run',)):
            result = self.hpc(*create, '--local-disk', '5G', *extra, **env)
            self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
            self.assertIn('needs 9G', result.stderr)
            self.assertIn('--local-disk 9G', result.stderr)
            self.assertIn('--archive PATH', result.stderr)
        self.assertFalse((self.remote / 'salloc.calls').exists())
        self.assertEqual(list((self.remote / '.local/state/msi-allocate/allocations').glob('*.json')), [])
        result = self.hpc(*create, '--local-disk', '9G', '--dry-run', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('holds the restore of ' + generation.name, result.stdout)
        result = self.hpc(*create, '--local-disk', '5G', '--archive', '~/fresh/workspace.tar.zst', '--dry-run', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('has no generation to restore', result.stdout)
        # A generation committed before unpacked sizes were recorded still needs its staged pack.
        del record['unpacked_bytes']
        (generation / 'manifest.json').write_text(json.dumps(record))
        result = self.hpc(*create, '--local-disk', '1G', '--dry-run', **env)
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn('needs at least 2G', result.stderr)
        (generation / 'invalid').touch()
        result = self.hpc(*create, '--local-disk', '1G', '--dry-run', **env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_checkpoint_dir_on_local_disk_is_refused(self):
        self.deploy()
        result = self.hpc('job', 'submit', '--cpu', '4', '--name', 'bad', '--checkpoint-dir',
                          str(self.root / 'holder-site/local/ckpt'), '--', 'true')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('persistent storage', result.stderr)


if __name__ == '__main__':
    unittest.main()

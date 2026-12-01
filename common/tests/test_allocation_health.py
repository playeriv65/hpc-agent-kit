import argparse
import base64
import concurrent.futures
import datetime
import importlib.util
import json
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
import kit_fixture

RELEASE = tempfile.TemporaryDirectory()
HELPERS = kit_fixture.install(kit_fixture.load(kit_fixture.write_site(RELEASE.name)), Path(RELEASE.name) / 'home')


def module(name):
    path = HELPERS / name
    spec = importlib.util.spec_from_loader(name, loader=None)
    result = importlib.util.module_from_spec(spec)
    result.__file__ = str(path)
    exec(compile(path.read_text(), str(path), 'exec'), result.__dict__)
    return result


class AllocationTests(unittest.TestCase):
    def test_interrupted_deployment_blocks_allocation_before_queue_dispatch(self):
        self.root.joinpath('deployment.json').write_text(json.dumps(dict(phase='installing')))
        allocations = self.root / 'allocations'; allocations.mkdir()
        with patch.object(self.module, 'queue') as query:
            with self.assertRaisesRegex(RuntimeError, 'Incomplete deployment'):
                self.module.submit(allocations, self.args)
        query.assert_not_called()

    def setUp(self):
        self.module = module('allocation')
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.args = argparse.Namespace(request='stable', socket='isolated', target='test:allocate',
            field=['count=1'], command=['/bin/true'])

    def reserve(self):
        with patch.object(self.module, 'queue', return_value=[]), patch.object(self.module, 'command', return_value='bash|123'), patch.object(self.module.subprocess, 'run', return_value=argparse.Namespace(returncode=1)), patch.object(self.module.subprocess, 'check_call') as dispatch:
            record = self.module.submit(self.root, self.args)
        self.assertEqual(dispatch.call_count, 2)
        return record

    def test_replay_and_changed_configuration(self):
        self.reserve()
        with patch.object(self.module, 'queue', return_value=[]), patch.object(self.module, 'command', return_value=''), patch.object(self.module.subprocess, 'check_call') as dispatch:
            record = self.module.submit(self.root, self.args)
            self.assertEqual(record['phase'], 'submission_unknown')
            dispatch.assert_not_called()
            self.args.field = ['count=2']
            with self.assertRaisesRegex(RuntimeError, 'changed configuration'):
                self.module.submit(self.root, self.args)

    def test_other_jobs_and_requests_do_not_block_and_unknown_queue_fails_closed(self):
        self.reserve(); self.args.request = 'second'
        with patch.object(self.module, 'queue', side_effect=RuntimeError('scheduler offline')), self.assertRaisesRegex(RuntimeError, 'scheduler offline'):
            self.module.submit(self.root, self.args)
        self.assertFalse((self.root / 'second.json').exists())
        others = [dict(job_id='77', slurm_state='RUNNING', node='n1', name='unrelated-research')]
        with patch.object(self.module, 'queue', return_value=others), patch.object(self.module, 'command', return_value='bash|123'),                 patch.object(self.module.subprocess, 'run', return_value=argparse.Namespace(returncode=1)),                 patch.object(self.module.subprocess, 'check_call') as dispatch:
            record = self.module.submit(self.root, self.args)
        self.assertEqual((record['request_id'], record['phase'], dispatch.call_count), ('second', 'dispatched', 2))

    def test_disconnect_recovers_pending_job_by_comment_and_owner(self):
        record = self.reserve()
        jobs = [dict(job_id='123', slurm_state='PENDING', node='', name=record['job_name'])]
        detail = 'JobId=123 UserId=' + os.environ['USER'] + '(42) Comment=' + record['comment']
        with patch.object(self.module, 'command', return_value=detail):
            restored = self.module.reconcile(record, jobs)
        self.assertEqual(restored['job_id'], '123'); self.assertEqual(restored['phase'], 'pending')
        with patch.object(self.module, 'command', return_value=detail.replace(record['comment'], 'foreign')), self.assertRaisesRegex(RuntimeError, 'comment mismatch'):
            self.module.reconcile(record, jobs)

    def test_old_job_does_not_adopt_later_same_name(self):
        record = self.reserve(); record['job_id'] = '123'
        jobs = [dict(job_id='124', slurm_state='RUNNING', node='node', name=record['job_name'])]
        with patch.object(self.module, 'command', return_value='123|TIMEOUT|0:0'):
            restored = self.module.reconcile(record, jobs)
        self.assertEqual(restored['job_id'], '123'); self.assertEqual(restored['phase'], 'terminal')

    def test_concurrent_cli_reserves_only_one_dispatch(self):
        fake = self.root / 'bin'; fake.mkdir()
        log = self.root / 'dispatch.log'
        for name, body in {'squeue': 'exit 0', 'sacct': 'exit 0', 'pgrep': 'exit 1', 'tmux':
            'if [[ "$*" == *display-message* ]]; then echo "bash|123"; else echo dispatch >> "' + str(log) + '"; fi'}.items():
            path = fake / name; path.write_text('#!/bin/bash\n' + body + '\n'); path.chmod(0o700)
        env = dict(os.environ, PATH=str(fake) + ':' + os.environ['PATH'], MSI_ALLOCATE_STATE_DIR=str(self.root / 'state'))
        argv = ['python3', str(HELPERS / 'allocation'), 'submit', 'race', '--socket', 'fake', '--target', 'test:allocate', '--field', 'count=1', '--', '/bin/true']
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: subprocess.run(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True), range(2)))
        self.assertTrue(all(r.returncode == 0 for r in results), [r.stdout for r in results])
        self.assertEqual(log.read_text().splitlines(), ['dispatch', 'dispatch'])

    def test_holder_preserves_controlling_terminal_and_exit_status(self):
        record = self.reserve()
        self.module.atomic(self.root / 'stable.json', record)
        args = argparse.Namespace(request='stable', command=['python3', '-c',
            'import os; assert all(os.isatty(fd) for fd in (0,1,2)); '
            'fd=os.open("/dev/tty",os.O_RDWR); os.close(fd); '
            'print("CONTROLLING_TTY_PASSED",flush=True); raise SystemExit(7)'])
        with patch.object(self.module, 'queue', return_value=[]), patch.object(self.module, 'command', return_value=''), patch.dict(os.environ, HPC_ALLOCATION_KEEP_PANE='0'):
            self.assertEqual(self.module.hold(self.root, args), 7)
        self.assertIn(b'CONTROLLING_TTY_PASSED', (self.root / 'stable.log').read_bytes())
        self.assertEqual(json.loads((self.root / 'stable.json').read_text())['holder_exit_code'], 7)

    def scheduler(self, detail='', accounting=''):
        """Stub scontrol/sacct output by command name."""
        def run(argv):
            return {'scontrol': detail, 'sacct': accounting}[argv[0]]
        return patch.object(self.module, 'command', side_effect=run)

    def test_holder_records_pending_job_id_before_the_job_starts(self):
        record = self.reserve()
        path = self.root / 'stable.json'
        # The child prints salloc's pending line, then waits until the holder has
        # stored that job ID, as it would while the job sits in the queue.
        child = ('import json,sys,time\n'
                 'print("salloc: Pending job allocation 4242", flush=True)\n'
                 'print("salloc: job 4242 queued and waiting for resources", flush=True)\n'
                 'deadline = time.time() + 10\n'
                 'while time.time() < deadline:\n'
                 '    record = json.load(open(sys.argv[1]))\n'
                 '    if record.get("job_id") == "4242":\n'
                 '        sys.exit(0 if record["phase"] == "pending" else 4)\n'
                 '    time.sleep(0.05)\n'
                 'sys.exit(3)\n')
        args = argparse.Namespace(request='stable', command=['python3', '-c', child, str(path)])
        with patch.object(self.module, 'queue', return_value=[]), self.scheduler(accounting='4242|CANCELLED by 42|0:0'), \
                patch.dict(os.environ, HPC_ALLOCATION_KEEP_PANE='0'):
            self.assertEqual(self.module.hold(self.root, args), 0)
        final = json.loads(path.read_text())
        self.assertEqual((final['job_id'], final['phase'], final['slurm_state']), ('4242', 'terminal', 'CANCELLED by 42'))
        self.assertEqual(final['comment'], record['comment'])

    def test_holder_keeps_first_job_id(self):
        self.reserve()
        path = self.root / 'stable.json'
        self.module.bind_submitted(self.root, path, '10', False)
        self.module.bind_submitted(self.root, path, '11', True)
        record = json.loads(path.read_text())
        self.assertEqual((record['job_id'], record['phase']), ('10', 'dispatched'))

    def test_release_while_pending_finishes_request(self):
        record = self.reserve()
        detail = 'JobId=77 UserId=' + os.environ['USER'] + '(42) JobState=PENDING Comment=' + record['comment']
        pending = [dict(job_id='77', slurm_state='PENDING', node='', name=record['job_name'])]
        with patch.object(self.module, 'queue', return_value=pending), self.scheduler(detail=detail):
            adopted = self.module.adopt(self.root, '77')
        self.assertEqual((adopted[0]['job_id'], adopted[0]['phase']), ('77', 'pending'))
        with patch.object(self.module, 'queue', return_value=[]), self.scheduler(accounting='77|CANCELLED by 42|0:0'):
            settled = self.module.settle(self.root, '77')
        self.assertEqual((settled[0]['phase'], settled[0]['slurm_state']), ('terminal', 'CANCELLED by 42'))
        self.assertEqual(json.loads((self.root / 'stable.json').read_text())['phase'], 'terminal')
        with patch.object(self.module, 'queue', return_value=[]), self.scheduler(detail=detail.replace(record['comment'], 'hpc-core:msi:other')):
            self.assertEqual(self.module.adopt(self.root, '78'), [])
        with patch.object(self.module, 'queue', return_value=[]), self.scheduler(detail=detail.replace('JobId=77', 'JobId=79')), \
                self.assertRaisesRegex(RuntimeError, 'bound to job 77, not 79'):
            self.module.adopt(self.root, '79')

    def test_release_command_finds_and_finishes_pending_job(self):
        state = self.root / 'state'; allocations = state / 'allocations'; allocations.mkdir(parents=True)
        with patch.object(self.module, 'queue', return_value=[]), patch.object(self.module, 'command', return_value='bash|123'), \
                patch.object(self.module.subprocess, 'run', return_value=argparse.Namespace(returncode=1)), \
                patch.object(self.module.subprocess, 'check_call'):
            record = self.module.submit(allocations, self.args)
        fake = self.root / 'bin'; fake.mkdir()
        cancelled = self.root / 'cancelled'
        stubs = {
            'allocation': 'exec python3 "%s" "$@"' % (HELPERS / 'allocation'),
            'squeue': 'if [[ -e "%s" ]]; then exit 0; fi\n'
                      'case "$*" in *"%%i|%%k"*) echo "77|%s" ;; *"%%i|%%T"*) echo "77|PENDING|%s|" ;; *) echo PENDING ;; esac'
                      % (cancelled, record['comment'], record['job_name']),
            'scontrol': 'echo "JobId=77 JobName=%s UserId=$USER(42) JobState=PENDING Comment=%s"' % (record['job_name'], record['comment']),
            'scancel': '[[ "$*" == 77 ]] && touch "%s"' % cancelled,
            'sacct': 'echo "77|CANCELLED by 42|0:0"',
        }
        for name, body in stubs.items():
            path = fake / name; path.write_text('#!/bin/bash\n' + body + '\n'); path.chmod(0o700)
        env = dict(os.environ, PATH=str(fake) + ':' + os.environ['PATH'], HPC_CORE_BIN=str(fake),
                   MSI_ALLOCATE_STATE_DIR=str(state), MSI_ALLOCATE_CONFIG=str(self.root / 'absent.env'))
        result = subprocess.run(['bash', str(HELPERS / 'allocate'), 'release', '--no-save'], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('released job=77', result.stdout)
        final = json.loads((allocations / 'stable.json').read_text())
        self.assertEqual((final['job_id'], final['phase']), ('77', 'terminal'))

    def test_unbound_record_terminal_in_accounting_is_finished(self):
        record = self.reserve()
        with self.scheduler(accounting='900|' + record['job_name'] + '|CANCELLED by 42|0:0|2099-01-01T00:00:00'):
            restored = self.module.reconcile(record, [])
        self.assertEqual((restored['job_id'], restored['phase'], restored['slurm_state']), ('900', 'terminal', 'CANCELLED by 42'))
        self.module.atomic(self.root / 'stable.json', restored)
        self.args.request = 'next'
        with patch.object(self.module, 'queue', return_value=[]), \
                patch.object(self.module.subprocess, 'run', return_value=argparse.Namespace(returncode=1)), \
                patch.object(self.module.subprocess, 'check_call'), \
                patch.object(self.module, 'command', side_effect=lambda argv: 'bash|123' if argv[0] == 'tmux' else '900|CANCELLED by 42|0:0'):
            self.assertEqual(self.module.submit(self.root, self.args)['phase'], 'dispatched')

    def test_unbound_record_still_pending_is_adopted_by_name(self):
        record = self.reserve()
        jobs = [dict(job_id='901', slurm_state='PENDING', node='', name=record['job_name'])]
        detail = 'JobId=901 UserId=' + os.environ['USER'] + '(42) Comment=' + record['comment']
        with self.scheduler(detail=detail):
            restored = self.module.reconcile(record, jobs)
        self.assertEqual((restored['job_id'], restored['phase']), ('901', 'pending'))

    def test_unbound_record_with_ambiguous_evidence_keeps_refusing(self):
        name = self.reserve()['job_name']
        cases = {
            'accounted but not queued': ('902|' + name + '|PENDING|0:0|2099-01-01T00:00:00', 'squeue -j 902'),
            'several jobs': ('903|' + name + '|CANCELLED|0:0|2099-01-01T00:00:00\n904|' + name + '|COMPLETED|0:0|2099-01-01T00:00:00',
                             'several jobs named ' + name + r' \(903, 904\)'),
            'holder not finished': ('', 'holder has not finished'),
            'earlier job with the same name': ('905|' + name + '|COMPLETED|0:0|2000-01-01T00:00:00', 'holder has not finished'),
        }
        for label, (accounting, message) in cases.items():
            with self.subTest(label):
                record = json.loads((self.root / 'stable.json').read_text())
                with self.scheduler(accounting=accounting):
                    restored = self.module.reconcile(record, [])
                self.assertEqual(restored['phase'], 'submission_unknown')
                self.assertIsNone(restored['job_id'])
                self.assertRegex(restored['recovery'], message)
                # Replaying the same request ID never dispatches a second submission.
                with patch.object(self.module, 'queue', return_value=[]), self.scheduler(accounting=accounting), \
                        patch.object(self.module.subprocess, 'check_call') as dispatch:
                    replayed = self.module.submit(self.root, self.args)
                dispatch.assert_not_called()
                self.assertEqual(replayed['phase'], 'submission_unknown')

    def test_unbound_record_without_job_after_holder_ended_is_finished(self):
        record = self.reserve(); record.update(holder_started_at='x', holder_ended_at='y', holder_exit_code=1)
        with self.scheduler(accounting=''):
            restored = self.module.reconcile(record, [])
        self.assertEqual((restored['phase'], restored['slurm_state'], restored['job_id']), ('terminal', 'NOT_SUBMITTED', None))
        self.assertNotIn('recovery', restored)

SITE_CONFIG = {
    'MSI_ALLOCATE_ACCOUNT': 'lab',
    'MSI_ALLOCATE_GPU_TYPES': 'a100 h100', 'MSI_ALLOCATE_GPU_DEFAULT_TYPE': 'a100',
    'MSI_ALLOCATE_GPU_DEFAULT_COUNT': '2', 'MSI_ALLOCATE_GPU_WALLTIME': '08:00:00',
    'MSI_ALLOCATE_GPU_CPUS': '8', 'MSI_ALLOCATE_GPU_MEMORY': '64G', 'MSI_ALLOCATE_GPU_TMP': '100G',
    'MSI_ALLOCATE_GPU_A100_PARTITION': 'a100-4', 'MSI_ALLOCATE_GPU_A100_COUNTS': '1 2 3 4',
    'MSI_ALLOCATE_GPU_H100_PARTITION': 'hopper', 'MSI_ALLOCATE_GPU_H100_GRES': 'h100-80',
    'MSI_ALLOCATE_GPU_H100_QOS': 'gpuq', 'MSI_ALLOCATE_GPU_H100_COUNTS': '1 2 4',
    'MSI_ALLOCATE_GPU_H100_NAME_PATTERN': 'H100',
    'MSI_ALLOCATE_CPU_PARTITION': 'small', 'MSI_ALLOCATE_CPU_PARTITIONS': 'small shared',
    'MSI_ALLOCATE_CPU_CORES': '8', 'MSI_ALLOCATE_CPU_MAX_CORES': '128', 'MSI_ALLOCATE_CPU_MAX_CORES_SHARED': '64',
    'MSI_ALLOCATE_CPU_MEMORY': '32G', 'MSI_ALLOCATE_CPU_WALLTIME': '04:00:00', 'MSI_ALLOCATE_CPU_TMP': '50G',
}


class PlanTests(unittest.TestCase):
    """allocate gpu|cpu builds salloc arguments from site configuration only."""

    def setUp(self):
        self.module = module('allocation')
        patcher = patch.dict(os.environ, SITE_CONFIG)
        patcher.start(); self.addCleanup(patcher.stop)

    def plan(self, *argv):
        return self.module.plan(list(argv))

    def test_cpu_request_is_one_task_on_one_node_with_explicit_memory(self):
        result = self.plan('cpu', '4', '00:30:00', '--mem', '8G', '--tmp', '10G', '--request', 'cpu-1')
        self.assertEqual(result['salloc'], ['--partition=small', '--nodes=1', '--ntasks=1', '--cpus-per-task=4',
                                            '--mem=8G', '--time=00:30:00', '--tmp=10G', '--account=lab'])
        self.assertEqual(result['env'], {'HPC_ALLOCATION_KIND': 'cpu'})
        self.assertEqual((result['request'], result['fields']['cores'], result['fields']['partition']), ('cpu-1', '4', 'small'))

    def test_cpu_defaults_come_from_configuration(self):
        result = self.plan('cpu')
        self.assertIn('--cpus-per-task=8', result['salloc']); self.assertIn('--mem=32G', result['salloc'])
        self.assertIn('--time=04:00:00', result['salloc']); self.assertIn('--tmp=50G', result['salloc'])
        self.assertNotIn('--gres', ' '.join(result['salloc']))

    def test_partition_override_is_limited_to_configured_partitions(self):
        result = self.plan('cpu', '64', '--partition', 'shared', '--constraint', 'genoa')
        self.assertIn('--partition=shared', result['salloc']); self.assertIn('--constraint=genoa', result['salloc'])
        with self.assertRaisesRegex(ValueError, 'between 1 and 64'):
            self.plan('cpu', '65', '--partition', 'shared')
        with self.assertRaisesRegex(ValueError, 'must be one of: small, shared'):
            self.plan('cpu', '8', '--partition', 'gpu-nodes')

    def test_partition_that_assigns_memory_refuses_mem(self):
        with patch.dict(os.environ, MSI_ALLOCATE_CPU_MEMORY_REQUEST='0'):
            self.assertFalse(any(arg.startswith('--mem') for arg in self.plan('cpu', '16')['salloc']))
            with self.assertRaisesRegex(ValueError, 'assigns memory per core'):
                self.plan('cpu', '16', '--mem', '8G')

    def test_gpu_type_selects_partition_gres_qos_and_name_pattern(self):
        result = self.plan('gpu', 'h100', '4', '02:00:00', '--begin', '10:00 09/01/26')
        self.assertEqual(result['salloc'], ['--partition=hopper', '--nodes=1', '--ntasks=1', '--cpus-per-task=8',
                                            '--gres=gpu:h100-80:4', '--mem=64G', '--time=02:00:00', '--tmp=100G',
                                            '--qos=gpuq', '--account=lab', '--begin=10:00 09/01/26'])
        self.assertEqual(result['env'], {'HPC_ALLOCATION_KIND': 'gpu', 'HPC_EXPECTED_GPU_NAME_PATTERN': 'H100'})
        self.assertIn('--gres=gpu:a100:2', self.plan('gpu')['salloc'])

    def test_invalid_requests_fail_before_submission(self):
        for argv, message in ((['h100', '1'], 'usage'), (['gpu', 'v100'], 'one of: a100, h100'),
                              (['gpu', 'h100', '3'], 'one of: 1, 2, 4'), (['cpu', '8', '8h'], 'HH:MM:SS'),
                              (['cpu', '0'], 'between 1 and 128'), (['cpu', '--mem'], 'requires a value'),
                              (['cpu', '--mem', 'lots'], 'size'), (['cpu', '--memory', '8G'], 'unknown option'),
                              (['cpu', '8', '01:00:00', 'extra'], 'too many')):
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, message):
                self.plan(*argv)

    def test_shell_plan_round_trips_through_bash(self):
        rendered = self.module.shell_plan(self.plan('cpu', '2', '--begin', "now+1hour", '--request', 'quoted'))
        script = rendered + 'printf "%s\\n" "$allocation_request" "$allocation_kind" "${salloc_args[@]}"'
        output = subprocess.check_output(['bash', '-c', script], universal_newlines=True).splitlines()
        self.assertEqual(output[:2], ['quoted', 'cpu'])
        self.assertIn('--begin=now+1hour', output)

    def test_queued_task_is_part_of_the_request_identity(self):
        result = self.plan('cpu', '2', '--request', 'ws-1', '--task-id', 'ws-1-train', '--task-window', 'train',
                           '--', 'python', 'train.py', '--note', "it's literal")
        fields = result['fields']
        self.assertEqual((fields['task_id'], fields['task_window']), ('ws-1-train', 'train'))
        self.assertEqual(base64.b64decode(fields['task_payload']).decode(), "python train.py --note 'it'\"'\"'s literal'")
        self.assertNotIn('task_id', self.plan('cpu', '2')['fields'])
        for argv, message in ((['--task-window', 'train', '--', 'true'], 'needs --task-id'),
                              (['--task-id', 't', '--task-window', 'train'], 'COMMAND'),
                              (['--', 'true'], 'needs --task-id'),
                              (['--task-id', 't', '--task-window', 'setup', '--', 'true'], 'task window'),
                              (['--task-id', '-bad', '--task-window', 'train', '--', 'true'], 'task ID')):
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, message):
                self.plan('cpu', '2', *argv)


class QueuedTaskTests(unittest.TestCase):
    """bind --ready starts the queued task through the task runner; failures never break the bootstrap."""

    def setUp(self):
        self.module = module('allocation')
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.root = self.state / 'allocations'; self.root.mkdir()
        self.job = str(700000000 + random.randrange(100000000))
        with patch.dict(os.environ, SITE_CONFIG):
            fields = self.module.plan(['cpu', '2', '--request', 'ws-q', '--task-id', 'ws-q-run', '--task-window', 'run',
                                       '--', 'bash', '-c', 'echo ran >> "$0"', str(self.state / 'count')])['fields']
        args = argparse.Namespace(request='ws-q', socket='isolated', target='test:allocate', command=['/bin/true'],
                                  field=[key + '=' + value for key, value in sorted(fields.items())])
        with patch.object(self.module, 'queue', return_value=[]), patch.object(self.module, 'command', return_value='bash|123'),                 patch.object(self.module.subprocess, 'run', return_value=argparse.Namespace(returncode=1)),                 patch.object(self.module.subprocess, 'check_call'):
            self.record = self.module.submit(self.root, args)
        self.env = dict(os.environ, MSI_ALLOCATE_STATE_DIR=str(self.state), SLURM_JOB_ID=self.job,
                        HPC_ALLOCATION_COMMENT=self.record['comment'], MSI_WORKSPACE=str(self.state))

    def bind(self):
        return subprocess.run([sys.executable, str(HELPERS / 'allocation'), 'bind', 'ws-q', '--job', self.job, '--ready'],
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)

    def task(self):
        return json.loads(subprocess.run([sys.executable, str(HELPERS / 'agent-state'), 'task', 'ws-q-run'], env=self.env,
                                         stdout=subprocess.PIPE, universal_newlines=True).stdout)

    def test_ready_workspace_runs_the_task_once(self):
        self.assertEqual(self.task()['phase'], 'queued')
        socket_name = 'alloc-' + self.job
        subprocess.check_call(['tmux', '-L', socket_name, 'new-session', '-d', '-s', 'work', '-n', 'setup',
                               'bash', '--noprofile', '--norc'])
        self.addCleanup(subprocess.call, ['tmux', '-L', socket_name, 'kill-server'])
        subprocess.check_call(['tmux', '-L', socket_name, 'set-environment', '-g', 'SLURM_JOB_ID', self.job])
        for _ in range(2):
            result = self.bind()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['task_dispatch']['exit_code'], 0, result.stdout)
            done = self.state / 'completions/ws-q-run.done'
            for _ in range(100):
                if done.exists(): break
                time.sleep(0.1)
        record = self.task()
        self.assertEqual((record['phase'], record['exit_code'], record['window']), ('completed', 0, 'run'))
        self.assertEqual((self.state / 'count').read_text(), 'ran\n')
        self.assertEqual(json.loads((self.root / 'ws-q.json').read_text())['phase'], 'ready')

    def test_failed_dispatch_is_recorded_and_bind_still_succeeds(self):
        result = self.bind()  # no compute tmux: the runner refuses
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['phase'], 'ready')
        record = self.task()
        self.assertEqual(record['phase'], 'dispatch_failed')
        self.assertIn('inner tmux unavailable', record['dispatch']['output'])
        self.assertFalse((self.state / 'count').exists())


class HealthTests(unittest.TestCase):
    def test_doctor_without_compute_does_not_claim_checks_ran(self):
        state = module('agent-state')
        with tempfile.TemporaryDirectory() as temporary, patch.object(state, 'capture', return_value=('', None)):
            result = state.status(Path(temporary), True, True)
        self.assertEqual(set(result['checks_not_performed']),
                         {'compute_storage', 'autosave_liveness', 'snapshot_integrity', 'toolchain'})
        self.assertTrue(result['next_actions'])

    def test_unreachable_compute_keeps_storage_and_autosave_unchecked(self):
        state = module('agent-state')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); (root / 'routes').mkdir()
            (root / 'routes/123.route').write_text('123\tnode\talloc-123\twork\n')
            with patch.object(state, 'capture', side_effect=[('123|RUNNING|test|node', None), (None, 'SSH disconnected')]):
                result = state.status(root, True)
            self.assertIn('compute_storage', result['checks_not_performed'])
            self.assertIn('autosave_liveness', result['checks_not_performed'])

    def test_current_live_writer_stale_time_and_job_mismatch(self):
        health = module('health')
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / 'work.tar.zst'; archive.touch()
            pid = os.getpid(); start = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
            Path(str(archive)[:-8] + '.autosave.pid').write_text('%s\t%s\t%s\n' % (pid, socket.gethostname(), start))
            record = dict(last_success_at=datetime.datetime.now(datetime.timezone.utc).isoformat(), last_success_job='123',
                          last_success_autosave_id='%s:%s:%s' % (socket.gethostname(), pid, start), consecutive_failures=0)
            path = Path(str(archive) + '.health.json'); path.write_text(json.dumps(record))
            self.assertTrue(health.observe(archive, '123')['healthy'])
            self.assertFalse(health.observe(archive, '124')['healthy'])
            record['last_success_at'] = '2000-01-01T00:00:00+00:00'; path.write_text(json.dumps(record))
            self.assertEqual(health.observe(archive, '123')['freshness'], 'stale')
            record['last_success_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat(); record['consecutive_failures'] = 1
            path.write_text(json.dumps(record)); self.assertFalse(health.observe(archive, '123')['healthy'])

    def test_doctor_reports_unhealthy_compute_backup(self):
        state = module('agent-state')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); (root / 'routes').mkdir(); (root / 'routes/123.route').write_text('123\tnode\talloc-123\twork\n')
            observations = [('123|RUNNING|hpc-msi-test|node', None), ('', None),
                            ('HPC_HEALTH_JSON=' + json.dumps(dict(job_id='123', healthy=False, autosave_state='stale')), None)]
            with patch.object(state, 'capture', side_effect=observations):
                result = state.status(root, True)
            self.assertEqual(result['routes'][0]['health']['autosave_state'], 'stale')
            self.assertIn('unhealthy backup on job 123', result['errors'])

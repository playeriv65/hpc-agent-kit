#!/usr/bin/env python3
"""Submit one batch job per request ID; a replay reports the existing job. Python 3.6.

Usage: job-submit --request ID --name NAME --kind gpu|cpu|script --script PATH [--log PATTERN] -- SBATCH_ARGS...

The request record is written before sbatch runs. A replay with a bound job
reports that job; a replay whose earlier outcome is unknown looks the job up by
its Slurm comment and never submits a second time. Other jobs never block.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

SITE = '@SITE@'
PREFIX = '@PREFIX@'
IDENT = r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
UNKNOWN = 5


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def atomic(path, data):
    temporary = path.with_name(path.name + '.tmp.' + str(os.getpid()))
    with temporary.open('w') as stream:
        json.dump(data, stream, sort_keys=True)
        stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
    os.replace(str(temporary), str(path))


def output(record, code=0):
    print(json.dumps(record, sort_keys=True))
    return code


def run(argv, timeout=60):
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)


def find(comment, since):
    """The job carrying COMMENT, from the queue or accounting; None when absent."""
    queue = run(['squeue', '-h', '-u', os.environ['USER'], '-o', '%i|%k'])
    if queue.returncode != 0:
        raise RuntimeError('squeue failed: ' + queue.stderr.strip())
    for line in queue.stdout.splitlines():
        job, _, found = line.partition('|')
        if found.strip() == comment:
            return job.strip()
    accounting = run(['sacct', '-nXP', '-u', os.environ['USER'], '-S', since[:19], '-o', 'JobID,Comment'])
    if accounting.returncode != 0:
        raise RuntimeError('sacct failed: ' + accounting.stderr.strip())
    for line in accounting.stdout.splitlines():
        job, _, found = line.partition('|')
        if found.strip() == comment:
            return job.strip()
    return None


def bind(state, record, job):
    record.update(job_id=job, phase='submitted', observed_at=now())
    if record.get('log'):
        record['log'] = record['log'].replace('%j', job)
    else:
        detail = run(['scontrol', 'show', 'job', '-o', job]).stdout
        match = re.search(r'\bStdOut=(\S+)', detail)
        record['log'] = match.group(1) if match else None
    if record['identity']['kind'] != 'script':
        results = os.environ.get('HPC_RESULTS', '')
        record['results'] = os.path.join(results, 'jobs', record['name'] + '-' + job) if results else None
        record['local_dir'] = os.environ.get('HPC_JOB_LOCAL_DIR', '').replace('{job}', job).replace('$USER', os.environ['USER'])
    atomic(state / (job + '.json'), record)


def main():
    parser = argparse.ArgumentParser()
    for name in ('--request', '--name', '--kind', '--script'):
        parser.add_argument(name, required=True)
    parser.add_argument('--log', default='')
    args, rest = parser.parse_known_args()
    sbatch = rest[1:] if rest[:1] == ['--'] else rest
    if not re.match(IDENT, args.request) or not re.match(IDENT, args.name):
        print(SITE + ' job-submit: invalid request ID or name', file=sys.stderr)
        return 2
    state = Path(os.environ.get(PREFIX + '_ALLOCATE_STATE_DIR', str(Path.home() / '.local/state' / (SITE + '-allocate')))) / 'jobs'
    requests = state / 'requests'
    requests.mkdir(parents=True, exist_ok=True)
    script = Path(args.script).read_bytes()
    # The log name carries the submission time, so it is not part of the request identity.
    identity = dict(name=args.name, kind=args.kind, sbatch=[item for item in sbatch if not item.startswith('--output=')],
                    script_sha256=hashlib.sha256(script).hexdigest())
    comment = 'hpc-job:' + SITE + ':' + args.request
    path = requests / (args.request + '.json')
    with (state / 'submit.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            record = json.loads(path.read_text())
            if record['identity'] != identity:
                print(SITE + ' job-submit: request ID ' + args.request + ' was used with a different job', file=sys.stderr)
                return 2
            if record.get('job_id'):
                record['reused'] = True
                return output(record)
            if record['phase'] != 'rejected':
                try:
                    job = find(comment, record['created_at'])
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    record.update(phase='submission_unknown', recovery=str(error))
                    return output(record, UNKNOWN)
                if job:
                    bind(state, record, job)
                    record['reused'] = True
                    atomic(path, record)
                    return output(record)
                record.update(phase='submission_unknown', recovery=(
                    'sbatch may have run but no job with comment ' + comment + ' is queued or accounted; '
                    'inspect squeue/sacct before using a new request ID'))
                atomic(path, record)
                return output(record, UNKNOWN)
        record = dict(schema_version=1, cluster=SITE, request_id=args.request, name=args.name, identity=identity,
                      comment=comment, phase='reserved', created_at=now(), job_id=None, log=args.log or None,
                      script=args.script)
        atomic(path, record)  # From here on, uncertainty never causes resubmission.
        try:
            result = run(['sbatch', '--parsable'] + sbatch + ['--comment=' + comment, args.script], timeout=120)
        except (OSError, subprocess.SubprocessError) as error:
            record.update(phase='submission_unknown', recovery=str(error))
            atomic(path, record)
            return output(record, UNKNOWN)
        if result.returncode != 0:
            # sbatch rejected the request; no job exists, so the ID may be submitted again.
            record.update(phase='rejected', error=result.stderr.strip())
            atomic(path, record)
            print(result.stderr.strip(), file=sys.stderr)
            return output(record, 1)
        bind(state, record, result.stdout.strip().split(';')[0])
        atomic(path, record)
        return output(record)


if __name__ == '__main__':
    sys.exit(main())

"""`hpc`: persistent Slurm workspaces and batch jobs for coding agents."""
import argparse
import base64
import datetime
import hashlib
import json
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys

from . import __version__, config, plan, render, transport
from .errors import HpcError, ERROR, USAGE, NOT_AUTHENTICATED, REFUSED
from .remote import prelude, quote, heredoc

GPU = re.compile(r'^([a-z][a-z0-9-]*)(?::([1-9][0-9]*))?$')
TIME = re.compile(r'^[0-9]+:[0-5][0-9]:[0-5][0-9]$')
SIZE = re.compile(r'^[1-9][0-9]*[KMGT]?$')
JOB_ID = re.compile(r'^[0-9]+$')
IDENT = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$')


class Context:
    def __init__(self, args):
        self.args = args
        self.json = args.json
        self.quiet = args.quiet
        self._site = None

    @property
    def site(self):
        if self._site is None:
            self._site = config.select_site(self.args.site)
        return self._site

    def info(self, message):
        if not self.quiet:
            print(message, file=sys.stderr, flush=True)

    def emit(self, data, text=None):
        """Data to stdout: JSON with --json, otherwise TEXT (or indented JSON)."""
        if self.json or text is None:
            print(json.dumps(data, indent=None if self.json else 2, sort_keys=True, ensure_ascii=False))
        elif text:
            print(text)

    def remote(self, body, capture=False, require=True):
        result = transport.run_script(self.site, prelude(self.site, require) + body, capture)
        if capture:
            return result.returncode, result.stdout.decode(errors='replace')
        return result.returncode

    def remote_json(self, body):
        code, out = self.remote(body, capture=True)
        if code:
            raise HpcError(code, 'remote command failed (exit %d)' % code)
        try:
            return json.loads(out)
        except ValueError:
            raise HpcError(ERROR, 'unexpected remote output: ' + out.strip()[:400])


def dry(ctx, description, script=None):
    ctx.emit(dict(dry_run=True, action=description, script=script),
             description + ('\n' + script if script else ''))
    return 0


# ---------------------------------------------------------------- resources

def resource_arguments(args, site):
    """Translate --gpu/--cpu/--time and options into the shared allocation plan arguments."""
    if bool(args.gpu) == bool(args.cpu):
        raise HpcError(USAGE, 'choose exactly one of --gpu TYPE[:COUNT] or --cpu CORES')
    if args.time and not TIME.match(args.time):
        raise HpcError(USAGE, '--time must be HH:MM:SS')
    if args.gpu:
        match = GPU.match(args.gpu)
        if not match:
            raise HpcError(USAGE, '--gpu must be TYPE or TYPE:COUNT, for example a100:1')
        slurm = site.config['slurm']
        argv = ['gpu', match.group(1), match.group(2) or str(slurm['gpu_default_count']),
                args.time or slurm['gpu_walltime']]
    else:
        if not JOB_ID.match(args.cpu):
            raise HpcError(USAGE, '--cpu must be a core count')
        argv = ['cpu', args.cpu, args.time or site.config['slurm']['cpu_walltime']]
    if not site.config.get('local_disk', {}).get('root'):
        raise HpcError(ERROR, site.name + ' has no local disk configured; this kit never falls back to home')
    for option, value in (('--mem', args.mem), ('--tmp', args.local_disk)):
        if value is not None and not SIZE.match(value):
            raise HpcError(USAGE, option + ' must be a size such as 32G')
    for option, value in (('--mem', args.mem), ('--tmp', args.local_disk), ('--partition', args.partition),
                          ('--constraint', args.constraint), ('--begin', getattr(args, 'begin', None)),
                          ('--account', args.account)):
        if value is not None:
            argv += [option, value]
    return argv


# ---------------------------------------------------------------- auth

def auth_state(ctx):
    site = ctx.site
    if site.auth == 'held-master':
        if site.holder:
            result = transport.forward(site, ['auth', 'status', '--json', '-q'], capture=True)
            try:
                return json.loads(result.stdout.decode())['auth']
            except (ValueError, KeyError):
                raise HpcError(ERROR, 'holder ' + site.holder + ' returned no auth status')
        from . import auth
        return auth.status(site)
    code = transport.run_script(site, 'true\n').returncode
    return dict(authenticated=code == 0, route='ssh-key')


def auth_line(state):
    if not state['authenticated']:
        return 'auth: not authenticated; run `hpc auth login`'
    return 'auth: authenticated' + (' (master on ' + state['holder'] + ')' if state.get('holder') else '')


def cmd_auth(ctx):
    site, action = ctx.site, ctx.args.auth_command
    if action == 'status':
        state = auth_state(ctx)
        ctx.emit(dict(site=site.name, headline=site.headline(), auth=state), site.headline() + '\n' + auth_line(state))
        return 0 if state['authenticated'] else NOT_AUTHENTICATED
    if site.auth == 'ssh-key':
        if action == 'login':
            return cmd_auth_status_only(ctx)
        raise HpcError(USAGE, 'ssh-key sites hold no connection to log out of')
    if ctx.args.dry_run:
        return dry(ctx, action + ': ' + ('forwarded to holder ' + site.holder if site.holder else
                                         'on this holder; at most one MFA attempt' if action == 'login' else 'stop the held master'))
    if site.holder:
        extra = ['--force'] if action == 'logout' and ctx.args.force else []
        return transport.forward(site, ['auth', action] + extra + (['--json'] if ctx.json else [])).returncode
    from . import auth
    if action == 'login':
        result = auth.login(site)
        ctx.emit(dict(site=site.name, result=result), '')
        return 0
    # logout: live work keeps running, but reaching it again needs a new MFA login.
    if not ctx.args.force:
        code, out = ctx.remote('squeue -h -u "$USER" -o %i\n', capture=True, require=False)
        if code or out.strip():
            raise HpcError(REFUSED, 'jobs are queued or running (%s); use --force to log out anyway'
                           % (' '.join(out.split()) or 'queue unknown'))
    ctx.emit(dict(site=site.name, result='logged_out', detail=auth.logout(site)), 'logged out')
    return 0


def cmd_auth_status_only(ctx):
    state = auth_state(ctx)
    ctx.emit(dict(site=ctx.site.name, auth=state), auth_line(state))
    return 0 if state['authenticated'] else NOT_AUTHENTICATED


def cmd_held_exec(ctx):
    """Internal: run a stdin script through this holder's master."""
    script = sys.stdin.buffer.read()
    argv = transport.login_argv(ctx.site, 'bash -s')
    return subprocess.run(argv, input=script).returncode


# ---------------------------------------------------------------- status and doctor

def cmd_status(ctx):
    site = ctx.site
    state = auth_state(ctx)
    lines = [site.headline(), auth_line(state)]
    data = dict(site=site.name, headline=site.headline(), auth=state)
    if not state['authenticated']:
        ctx.emit(data, '\n'.join(lines))
        return NOT_AUTHENTICATED
    remote = ctx.remote_json('helper agent-state status\n')
    data['remote'] = remote
    jobs = remote.get('jobs', [])
    lines.append('queue: ' + (', '.join('%s %s %s' % (job['job_id'], job['slurm_state'], job['name']) for job in jobs)
                              if jobs else 'no jobs' if remote.get('queue_state') == 'known' else 'unknown'))
    active = [record for record in remote.get('allocations', []) if record.get('phase') != 'terminal']
    lines.append('workspaces: ' + (', '.join('%s (job %s, %s)' % (record.get('request_id'), record.get('job_id') or '-',
                                                                  record.get('phase')) for record in active) or 'none'))
    ctx.emit(data, '\n'.join(lines))
    return 0


def installed_hashes(ctx, names):
    """sha256 of each release member as installed, or '' when absent."""
    script = 'cd "$HOME"\n'
    for name, target in names.items():
        script += 'printf "%s\\t%s\\n" ' + shlex.quote(name) + ' "$(sha256sum ' + shlex.quote(target) + ' 2>/dev/null | cut -d " " -f1)"\n'
    code, out = ctx.remote(script, capture=True, require=False)
    if code:
        raise HpcError(code, 'could not read the installed release')
    return dict(line.split('\t', 1) for line in out.splitlines() if '\t' in line)


def release_targets(site, files):
    targets = {}
    for name in files:
        kind, member = name.split('/', 1)
        targets[name] = (site.helper_dir if kind == 'libexec' else '.config/' + site.namespace + '-allocate') + '/' + member
    return targets


def cmd_doctor(ctx):
    site = ctx.site
    state = auth_state(ctx)
    data = dict(site=site.name, headline=site.headline(), auth=state)
    lines = [site.headline(), auth_line(state)]
    if not state['authenticated']:
        ctx.emit(data, '\n'.join(lines))
        return NOT_AUTHENTICATED
    files = render.release(site)
    installed = installed_hashes(ctx, release_targets(site, files))
    drift = sorted(name for name, data_ in files.items() if installed.get(name) != hashlib.sha256(data_).hexdigest())
    data['release'] = dict(version=__version__, matches_kit=not drift, differs=drift)
    lines.append('release: ' + ('matches this kit ' + __version__ if not drift else 'differs from this kit: '
                                + ', '.join(drift) + '; run `hpc site deploy --dry-run`'))
    if drift and any(not installed.get(name) for name in files if name.startswith('libexec/')):
        ctx.emit(data, '\n'.join(lines))
        return ERROR
    command = 'helper agent-state doctor' + (' --verify-backup' if ctx.args.verify_backup else '') + '\n'
    code, out = ctx.remote(command, capture=True)
    try:
        data['remote'] = json.loads(out)
    except ValueError:
        raise HpcError(ERROR, 'unexpected doctor output: ' + out.strip()[:400])
    for name, check in sorted(data['remote'].get('checks', {}).items()):
        lines.append('%-18s %-11s %s' % (name, check.get('state'), check.get('reason', '')))
    ctx.emit(data, '\n'.join(lines))
    return code or (ERROR if drift else 0)


# ---------------------------------------------------------------- workspaces

def cmd_workspace(ctx):
    args, action = ctx.args, ctx.args.workspace_command
    if action == 'create':
        request = request_id('ws', args.request)
        argv = resource_arguments(args, ctx.site) + ['--request', request] + queued_task(args, request)
        # Workspaces running side by side need distinct archives; one writer holds each lease.
        if args.archive and not re.match(r'^(/|~/)[A-Za-z0-9_./-]+$', args.archive):
            raise HpcError(USAGE, '--archive must be an absolute path on persistent storage')
        disk = restore_disk_check(ctx)
        if args.dry_run:
            planned = plan.plan(ctx.site, argv)
            text = 'salloc ' + quote(planned['salloc']) + '\n' + disk
            if args.command:
                text += ('\nthen task ' + planned['fields']['task_id'] + ' in window ' + args.task_name
                         + ' once the workspace is ready: ' + quote(args.command))
            return dry(ctx, text)
        ctx.info('request ID: ' + request)
        if args.command:
            ctx.info('task ID: ' + argv[argv.index('--task-id') + 1])
        if args.archive:
            variable = ctx.site.namespace.upper().replace('-', '_') + '_LOCAL_SNAPSHOT_ARCHIVE'
            return ctx.remote('env ' + variable + '="' + args.archive.replace('~/', '$HOME/', 1) + '" '
                              '"$HPC_CORE_BIN/allocate" ' + quote(argv) + '\n')
        return ctx.remote('helper allocate ' + quote(argv) + '\n')
    if action == 'list':
        remote = ctx.remote_json('helper agent-state status\n')
        records = [record for record in remote.get('allocations', []) if args.all or record.get('phase') != 'terminal']
        rows = ['%-28s %-10s %-11s %s' % ('REQUEST', 'JOB', 'PHASE', 'STATE')]
        jobs = {job['job_id']: job for job in remote.get('jobs', [])}
        for record in records:
            job = jobs.get(record.get('job_id') or '', {})
            rows.append('%-28s %-10s %-11s %s' % (record.get('request_id'), record.get('job_id') or '-',
                                                 record.get('phase'), job.get('slurm_state', '-')))
        ctx.emit(dict(workspaces=records), '\n'.join(rows) if records else 'no workspaces')
        return 0
    if action == 'show':
        return workspace_show(ctx, args.id)
    if action == 'release':
        if args.dry_run:
            return ctx.remote('job="$(resolve_workspace ' + shlex.quote(args.id) + ')"\n'
                              'printf "would release job %s (%s)\\n" "$job" "$(squeue -h -j "$job" -o "%T %P %N" || true)"\n')
        return ctx.remote('job="$(resolve_workspace ' + shlex.quote(args.id) + ')"\n'
                          'helper allocate release --job "$job"' + (' --no-save' if args.no_save else '') + '\n')
    raise HpcError(USAGE, 'unknown workspace command')


RESTORE_SIZE = r'''python3 - "$archive" <<'HPC_PY'
import json, os, sys
archive = sys.argv[1]
directory = archive + '.generations'
# The order restore selects in: CURRENT, then newer committed generations first.
candidates = [os.path.realpath(archive + '.current')] if os.path.lexists(archive + '.current') else []
if os.path.isdir(directory):
    candidates += [os.path.join(directory, name) for name in sorted(os.listdir(directory), reverse=True)
                   if name.startswith('gen-')]
result = dict(archive=archive, generation=None, unpacked_bytes=None, largest_pack_bytes=None)
for path in candidates:
    manifest = os.path.join(path, 'manifest.json')
    if os.path.exists(os.path.join(path, 'invalid')) or not os.path.isfile(manifest):
        continue
    with open(manifest) as stream:
        record = json.load(stream)
    unpacked = record.get('unpacked_bytes')
    result.update(generation=os.path.basename(path), unpacked_bytes=sum(unpacked.values()) if unpacked else None,
                  largest_pack_bytes=max(os.path.getsize(os.path.join(path, name))
                                         for name in record['files'] if name.endswith('.tar.zst')))
    break
print(json.dumps(result, sort_keys=True))
HPC_PY
'''

SIZE_UNITS = dict(K=1, M=2, G=3, T=4)


def size_bytes(text):
    """Bytes of a Slurm size: units are powers of 1024 and a bare number is in megabytes."""
    unit = text[-1] if text[-1] in SIZE_UNITS else 'M'
    return int(text.rstrip(''.join(SIZE_UNITS))) * 1024 ** SIZE_UNITS[unit]


def restore_disk_check(ctx):
    """Refuse before submission when the requested local disk cannot hold the snapshot restore.

    Restore copies one compressed pack at a time onto local disk and extracts the
    chain beside it: it needs the recorded unpacked bytes plus the largest pack,
    plus the site's margin. A generation committed before unpacked sizes were
    recorded yields only the pack term; an archive without a generation passes."""
    args, disk = ctx.args, ctx.site.config['local_disk']
    requested = args.local_disk or disk['default_size']
    archive = ('archive="' + args.archive.replace('~/', '$HOME/', 1) + '"\n' if args.archive
               else archive_line(ctx.site))
    found = ctx.remote_json(archive + RESTORE_SIZE)
    if found['generation'] is None:
        return 'local disk %s; %s has no generation to restore' % (requested, found['archive'])
    unpacked, pack, margin = found['unpacked_bytes'], found['largest_pack_bytes'], disk['restore_margin_percent']
    needed = ((unpacked or 0) + pack) * (100 + margin) / 100
    needed_g = -(-int(needed) // 1024 ** 3)
    terms = ['unpacked %.1fG' % (unpacked / 1024 ** 3) if unpacked is not None else 'unpacked size not recorded',
             'largest pack %.1fG' % (pack / 1024 ** 3), '%d%% margin' % margin]
    summary = '%s %dG (%s)' % ('needs' if unpacked is not None else 'needs at least', needed_g, ', '.join(terms))
    if size_bytes(requested) < needed:
        size = ('%dG' if unpacked is not None else 'SIZE well above %dG') % needed_g
        raise HpcError(REFUSED, 'local disk %s cannot hold the restore of %s, which %s; pass --local-disk %s, '
                       'or --archive PATH to restore a different archive' % (requested, found['generation'], summary, size))
    return 'local disk %s holds the restore of %s, which %s' % (requested, found['generation'], summary)


def queued_task(args, request):
    """Allocation arguments that queue `-- COMMAND` with the request; the cluster dispatches it when ready."""
    if not args.command:
        if args.task_name or args.task_id:
            raise HpcError(USAGE, '--task-name and --task-id need -- COMMAND')
        return []
    if not args.task_name or not NAME.match(args.task_name):
        raise HpcError(USAGE, '-- COMMAND needs --task-name WINDOW (letters, digits, ., _, -)')
    # The default task ID follows from the request ID, so a replay names the same task.
    task = args.task_id or request + '-' + args.task_name
    if not IDENT.match(task):
        raise HpcError(USAGE, 'invalid task ID: ' + task)
    return ['--task-id', task, '--task-window', args.task_name, '--'] + args.command


WORKSPACE_SHOW = r'''
import json, os, subprocess, sys
state, ident, template = sys.argv[1:4]
records = []
for name in sorted(os.listdir(os.path.join(state, 'allocations'))):
    if name.endswith('.json'):
        with open(os.path.join(state, 'allocations', name)) as stream:
            record = json.load(stream)
        if not record.get('deployment_guard') and ident in (record.get('request_id'), str(record.get('job_id') or '')):
            records.append(record)
if not records:
    print('hpc: no workspace ' + ident, file=sys.stderr); sys.exit(1)
record = records[-1]
core = os.environ['HPC_CORE_BIN']
if record.get('phase') != 'terminal':
    refreshed = subprocess.run([os.path.join(core, 'allocation'), 'get', record['request_id']],
                               stdout=subprocess.PIPE, universal_newlines=True)
    if refreshed.returncode == 0:
        record = json.loads(refreshed.stdout)
job = record.get('job_id')
detail = {}
if job:
    out = subprocess.run(['scontrol', 'show', 'job', '-o', str(job)], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, universal_newlines=True).stdout
    for token in out.split():
        if '=' in token:
            key, value = token.split('=', 1)
            detail[key] = value
route = os.path.join(state, 'routes', str(job) + '.route')
record['slurm'] = {key: detail.get(key) for key in ('JobState', 'NodeList', 'RunTime', 'TimeLimit', 'EndTime', 'Partition', 'MinTmpDiskNode', 'TRES')}
record['local_disk'] = dict(path=template.replace('{job}', str(job)).replace('$USER', os.environ['USER']) if job else None,
                            size=detail.get('MinTmpDiskNode') or record.get('identity', {}).get('spec', {}).get('scratch'))
try:
    with open(route) as stream:
        record['route'] = stream.read().split()
except OSError:
    # Bootstrap removes the route when the allocation ends.
    record['route'] = None
print(json.dumps(record, sort_keys=True))
'''


def workspace_show(ctx, ident):
    template = ctx.site.config['local_disk']['workspace_dir']
    record = ctx.remote_json('python3 - "$hpc_state" ' + quote([ident, template]) + " <<'HPC_PY'\n" + WORKSPACE_SHOW + 'HPC_PY\n')
    slurm, disk = record.get('slurm', {}), record.get('local_disk', {})
    text = '\n'.join([
        'request     ' + str(record.get('request_id')),
        'job         ' + str(record.get('job_id') or '-'),
        'phase       ' + str(record.get('phase')) + ('; ' + record['recovery'] if record.get('recovery') else ''),
        'state       ' + str(slurm.get('JobState') or '-') + ' on ' + str(slurm.get('NodeList') or '-'),
        'time        ' + str(slurm.get('RunTime') or '-') + ' of ' + str(slurm.get('TimeLimit') or '-'),
        'local disk  ' + str(disk.get('path') or '-') + ' (' + str(disk.get('size') or '-') + ')',
        'log         ' + str(record.get('log_path'))] + task_lines(record))
    ctx.emit(record, text)
    return 0


def task_lines(record):
    """The task queued with a workspace request and whether the bootstrap dispatched it."""
    spec = (record.get('identity') or {}).get('spec') or {}
    if not spec.get('task_id'):
        return []
    dispatch = record.get('task_dispatch')
    state = ('queued until ready' if not dispatch else 'dispatched ' + dispatch['at'] if dispatch.get('exit_code') == 0
             else 'dispatch failed: ' + str(dispatch.get('output')))
    return ['task        ' + spec['task_id'] + ' in window ' + spec['task_window'] + '; ' + state]


# ---------------------------------------------------------------- tasks

def cmd_task(ctx):
    args, action = ctx.args, ctx.args.task_command
    if action == 'run':
        if not args.command:
            raise HpcError(USAGE, 'task run needs -- COMMAND')
        if not NAME.match(args.name):
            raise HpcError(USAGE, 'invalid --name window')
        if args.id and not IDENT.match(args.id):
            raise HpcError(USAGE, 'invalid --id')
        options = (['--request', args.id] if args.id else []) + (['--wait'] if args.wait else [])
        body = 'job="$(resolve_workspace ' + shlex.quote(args.workspace) + ')"\n'
        if args.dry_run:
            return ctx.remote(body + 'printf "would run in job %s window %s: %s\\n" "$job" '
                              + quote([args.name, quote(args.command)]) + '\n')
        return ctx.remote(body + 'helper allocate run --job "$job" ' + quote(options + [args.name, '--'] + args.command) + '\n')
    if action == 'list':
        body = ('job="$(resolve_workspace ' + shlex.quote(args.workspace) + ')"\n' if args.workspace else 'job=\n')
        data = ctx.remote_json(body + 'helper agent-state tasks --job "$job"\n')
        rows = ['%-36s %-10s %-16s %-10s %s' % ('TASK', 'JOB', 'WINDOW', 'PHASE', 'EXIT')]
        for task in data.get('tasks', []):
            rows.append('%-36s %-10s %-16s %-10s %s' % (task['request_id'], task.get('job_id'), task.get('window'),
                                                        task.get('phase'), task.get('exit_code')))
        ctx.emit(data, '\n'.join(rows) if data.get('tasks') else 'no tasks')
        return 0
    if not IDENT.match(args.id):
        raise HpcError(USAGE, 'invalid task ID')
    if action == 'show':
        data = ctx.remote_json('helper agent-state task ' + shlex.quote(args.id) + ' || true\n')
        ctx.emit(data)
        return 0 if data.get('phase') != 'not_found' else ERROR
    # logs
    path = '"$hpc_state/requests/' + args.id + '/output.log"'
    body = '[[ -f ' + path + ' ]] || die 1 "no output for task ' + args.id + '"\n'
    if not args.follow:
        return ctx.remote(body + 'tail -n ' + str(args.lines) + ' ' + path + '\n')
    return ctx.remote(body + 'tail -n ' + str(args.lines) + ' -F ' + path + ' & tailer=$!\n'
                      'until [[ "$(cut -f1 "$hpc_state/requests/' + args.id + '/state" 2>/dev/null)" == completed ]]; do sleep 2; done\n'
                      'sleep 1; kill "$tailer" 2>/dev/null || true\n')


# ---------------------------------------------------------------- batch jobs

def batch_script(site, args, kind):
    runner = ['--kind', kind, '--name', args.name]
    if args.chdir:
        runner += ['--chdir', args.chdir]
    if args.checkpoint_dir:
        runner += ['--checkpoint-dir', args.checkpoint_dir]
    return ('#!/bin/bash\n# Generated by `hpc job submit`; the command runs once and its failure ends the job.\n'
            'exec "$HOME/' + site.helper_dir + '/job-run" ' + quote(runner + ['--'] + args.command) + '\n')


def cmd_job(ctx):
    args, action, site = ctx.args, ctx.args.job_command, ctx.site
    if action == 'submit':
        return job_submit(ctx)
    if action == 'list':
        data = ctx.remote_json(JOB_LIST)
        rows = ['%-10s %-24s %-12s %-6s %-10s %s' % ('JOB', 'NAME', 'STATE', 'EXIT', 'ELAPSED', 'NODE')]
        for job in data['jobs']:
            rows.append('%-10s %-24s %-12s %-6s %-10s %s' % (job['job_id'], job['name'], job.get('state'), job.get('exit_code'),
                                                            job.get('elapsed'), job.get('node')))
        ctx.emit(data, '\n'.join(rows) if data['jobs'] else 'no jobs')
        return 0
    if not JOB_ID.match(args.id):
        raise HpcError(USAGE, 'job ID must be numeric')
    record = '"$hpc_state/jobs/' + args.id + '.json"'
    if action == 'show':
        data = ctx.remote_json(JOB_SHOW.replace('JOB_ID', args.id))
        text = '\n'.join('%-10s %s' % (key, data.get(key)) for key in
                         ('job_id', 'name', 'state', 'exit_code', 'elapsed', 'node', 'start', 'end', 'log', 'results', 'local_dir'))
        ctx.emit(data, text)
        return 0
    if action == 'logs':
        body = ('[[ -f ' + record + ' ]] || die 1 "job ' + args.id + ' was not submitted by hpc"\n'
                'log="$(python3 -c \'import json,sys; print(json.load(open(sys.argv[1]))["log"])\' ' + record + ')"\n'
                '[[ -f "$log" ]] || die 1 "no log yet at $log (job pending?)"\n')
        if not args.follow:
            return ctx.remote(body + 'tail -n ' + str(args.lines) + ' "$log"\n')
        return ctx.remote(body + 'tail -n ' + str(args.lines) + ' -F "$log" & tailer=$!\n'
                          'while [[ -n "$(squeue -h -j ' + args.id + ' -o %i 2>/dev/null)" ]]; do sleep 5; done\n'
                          'sleep 2; kill "$tailer" 2>/dev/null || true\n')
    # cancel: only jobs this kit submitted
    body = ('[[ -f ' + record + ' ]] || die 5 "job ' + args.id + ' was not submitted by hpc; not cancelled"\n'
            '[[ -n "$(squeue -h -u "$USER" -j ' + args.id + ' -o %i 2>/dev/null)" ]] || die 1 "job ' + args.id + ' is not queued or running"\n')
    if args.dry_run:
        return ctx.remote(body + 'echo "would cancel job ' + args.id + '"\n')
    return ctx.remote(body + 'scancel ' + args.id + ' && echo "cancelled job ' + args.id + '"\n')


JOB_LIST = r'''python3 - "$hpc_state" <<'HPC_PY'
import json, os, subprocess, sys
state = sys.argv[1]
directory = os.path.join(state, 'jobs')
records = []
if os.path.isdir(directory):
    for name in os.listdir(directory):
        if name.endswith('.json'):
            with open(os.path.join(directory, name)) as stream:
                records.append(json.load(stream))
records = sorted(records, key=lambda record: int(record['job_id']), reverse=True)[:30]
rows = {}
if records:
    out = subprocess.run(['sacct', '-nXP', '-j', ','.join(record['job_id'] for record in records),
                          '--format=JobID,State,ExitCode,Elapsed,NodeList'], stdout=subprocess.PIPE,
                         universal_newlines=True).stdout
    for line in out.splitlines():
        fields = line.split('|')
        if len(fields) == 5:
            rows[fields[0]] = fields
for record in records:
    fields = rows.get(record['job_id'], [record['job_id'], 'UNKNOWN', '', '', ''])
    record.update(state=fields[1].split()[0] if fields[1] else 'UNKNOWN', exit_code=fields[2], elapsed=fields[3], node=fields[4])
print(json.dumps(dict(jobs=records), sort_keys=True))
HPC_PY
'''

JOB_SHOW = r'''python3 - "$hpc_state" JOB_ID <<'HPC_PY'
import json, os, subprocess, sys
state, job = sys.argv[1:3]
path = os.path.join(state, 'jobs', job + '.json')
record = json.load(open(path)) if os.path.exists(path) else dict(job_id=job, submitted_by_hpc=False)
out = subprocess.run(['sacct', '-nXP', '-j', job, '--format=JobID,JobName,State,ExitCode,Elapsed,NodeList,Start,End'],
                     stdout=subprocess.PIPE, universal_newlines=True).stdout
row = next((line.split('|') for line in out.splitlines() if line.split('|')[0] == job), None)
if row:
    record.update(name=record.get('name') or row[1], state=row[2].split()[0], exit_code=row[3], elapsed=row[4],
                  node=row[5], start=row[6], end=row[7])
else:
    record['state'] = 'UNKNOWN'
print(json.dumps(record, sort_keys=True))
HPC_PY
'''


def request_id(prefix, given):
    """A given request ID, or a fresh one; agents persist it to replay after disconnects."""
    if given:
        if not IDENT.match(given):
            raise HpcError(USAGE, 'invalid request ID: ' + given)
        return given
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return prefix + '-' + stamp + '-' + secrets.token_hex(2)


def job_submit(ctx):
    args, site = ctx.args, ctx.site
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    if args.script:
        if args.command or args.gpu or args.cpu:
            raise HpcError(USAGE, 'submit either SCRIPT.sbatch as is, or resources and -- COMMAND')
        data, name = Path(args.script).read_bytes(), re.sub(r'[^A-Za-z0-9._-]', '-', Path(args.script).stem)
        request, kind, sbatch, log = request_id('job-' + name, args.request), 'script', [], ''
    else:
        if not args.command:
            raise HpcError(USAGE, 'job submit needs SCRIPT.sbatch, or resources and -- COMMAND')
        if not args.name or not NAME.match(args.name):
            raise HpcError(USAGE, '--name NAME is required (letters, digits, ., _, -)')
        if args.after and not JOB_ID.match(args.after):
            raise HpcError(USAGE, '--after takes a job ID')
        if args.checkpoint_dir and not args.checkpoint_dir.startswith('/'):
            raise HpcError(USAGE, '--checkpoint-dir must be an absolute path on persistent storage')
        results = site.config['storage'].get('results')
        if not results:
            raise HpcError(ERROR, site.name + ': storage.results (persistent job output) is not configured')
        name, request = args.name, request_id('job-' + args.name, args.request)
        argv = resource_arguments(args, site)
        kind = argv[0]
        sbatch = plan.plan(site, argv + ['--request', request])['salloc'] + ['--job-name=' + name]
        if args.after:
            sbatch.append('--dependency=afterok:' + args.after)
        if args.checkpoint_dir:
            sbatch.append('--signal=B:USR1@' + str(site.config['jobs']['checkpoint_signal_seconds']))
        log = results.rstrip('/') + '/jobs/' + name + '-%j-' + stamp + '.log'
        sbatch.append('--output=' + log)
        data = batch_script(site, args, kind).encode()
    ctx.info('request ID: ' + request)
    body = ('load_config\nmkdir -p "$hpc_state/jobs/scripts"\n'
            'script="$hpc_state/jobs/scripts/' + request + '.sbatch"\nbase64 -d > "$script" ' + heredoc(data))
    if kind != 'script':
        body += 'mkdir -p "$(dirname ' + shlex.quote(log) + ')"\n'
    if args.checkpoint_dir:
        # Job-local disk and memory-backed file systems disappear with the job.
        body += ('checkpoint="$(realpath -m ' + shlex.quote(args.checkpoint_dir) + ')"; existing="$checkpoint"\n'
                 'while [[ ! -e "$existing" ]]; do existing="$(dirname "$existing")"; done\n'
                 'case "$checkpoint/" in "$HPC_LOCAL_ROOT"/*) '
                 'die 2 "--checkpoint-dir must be on persistent storage, not job-local $checkpoint" ;; esac\n'
                 'case "$(stat -f -c %T "$existing")" in tmpfs|ramfs) '
                 'die 2 "--checkpoint-dir must be on persistent storage, not memory-backed $checkpoint" ;; esac\n')
    if args.dry_run:
        return ctx.remote(body + 'printf "sbatch %s\\n" ' + shlex.quote(quote(sbatch)) + '\ncat "$script"\n'
                          'sbatch --test-only ' + quote(sbatch) + ' "$script" 2>&1 || true\n')
    return ctx.remote(body + 'helper job-submit ' + quote(['--request', request, '--name', name, '--kind', kind,
                                                          '--log', log]) + ' --script "$script" -- ' + quote(sbatch) + '\n')


# ---------------------------------------------------------------- estimate and queue

def cmd_estimate(ctx):
    """sbatch --test-only with the planned resources; needs no deployed helpers."""
    argv = resource_arguments(ctx.args, ctx.site)
    resources = plan.plan(ctx.site, argv + ['--request', 'estimate'])['salloc']
    code, out = ctx.remote('sbatch --test-only ' + quote(resources) + ' --wrap=true 2>&1\n', capture=True, require=False)
    # Slurm versions differ in text between the start time and "using".
    match = re.search(r'Job (\d+) to start at (\S+).*? using (\d+) processors on nodes (\S+) in partition (\S+)', out)
    if code or not match:
        raise HpcError(code or ERROR, 'estimate failed: ' + out.strip())
    data = dict(start=match.group(2), processors=int(match.group(3)), nodes=match.group(4), partition=match.group(5),
                sbatch=resources, submitted=False)
    ctx.emit(data, 'start %s on %s (%s, %d processors)' % (data['start'], data['nodes'], data['partition'], data['processors']))
    return 0


QUEUE = r'''load_config
python3 - <<'HPC_PY'
import json, os, re, subprocess
prefix = [key[:-len('_ALLOCATE_ACCOUNT')] for key in os.environ if key.endswith('_ALLOCATE_ACCOUNT')][0]
parts = set()
for key, value in os.environ.items():
    if key.startswith(prefix + '_ALLOCATE_') and key.endswith(('_PARTITION', '_PARTITIONS')):
        parts.update(value.split())
parts = sorted(parts)
def run(argv):
    return subprocess.run(argv, stdout=subprocess.PIPE, universal_newlines=True).stdout
result = dict(partitions={}, gpus={})
for line in run(['sinfo', '-h', '-p', ','.join(parts), '-o', '%P|%a|%l|%F|%C']).splitlines():
    name, avail, limit, nodes, cpus = line.split('|')
    name = name.rstrip('*')
    alloc, idle, other, total = nodes.split('/')
    calloc, cidle, cother, ctotal = cpus.split('/')
    result['partitions'][name] = dict(available=avail, time_limit=limit, nodes_idle=int(idle), nodes_total=int(total),
                                      cpus_idle=int(cidle), cpus_total=int(ctotal), pending=0)
for name in result['partitions']:
    result['partitions'][name]['pending'] = len(run(['squeue', '-h', '-p', name, '-t', 'PD', '-o', '%i']).split())
seen = set()
for line in run(['sinfo', '-h', '-N', '-p', ','.join(parts), '-O', 'NodeHost:60,Partition:40,Gres:120,GresUsed:120,StateCompact:20']).splitlines():
    fields = line.split()
    if len(fields) < 5 or fields[0] in seen:
        continue
    seen.add(fields[0])
    usable = not re.search(r'drain|down|maint|fail|resv', fields[4])
    total = {m.group(1): int(m.group(2)) for m in re.finditer(r'gpu:([^:(,]+):(\d+)', fields[2])}
    used = {m.group(1): int(m.group(2)) for m in re.finditer(r'gpu:([^:(,]+):(\d+)', fields[3])}
    for gpu, count in total.items():
        entry = result['gpus'].setdefault(gpu, dict(total=0, free=0, nodes_with_free=0))
        entry['total'] += count
        free = count - used.get(gpu, 0) if usable else 0
        entry['free'] += max(free, 0)
        entry['nodes_with_free'] += 1 if free > 0 else 0
print(json.dumps(result, sort_keys=True))
HPC_PY
'''


def cmd_queue(ctx):
    data = ctx.remote_json(QUEUE)
    rows = ['%-18s %-10s %-12s %-14s %s' % ('PARTITION', 'LIMIT', 'IDLE NODES', 'IDLE CPUS', 'PENDING')]
    for name, part in sorted(data['partitions'].items()):
        rows.append('%-18s %-10s %-12s %-14s %d' % (name, part['time_limit'], '%d/%d' % (part['nodes_idle'], part['nodes_total']),
                                                   '%d/%d' % (part['cpus_idle'], part['cpus_total']), part['pending']))
    rows.append('')
    rows.append('%-10s %-10s %s' % ('GPU', 'FREE', 'NODES WITH FREE'))
    for name, gpu in sorted(data['gpus'].items()):
        rows.append('%-10s %-10s %d' % (name, '%d/%d' % (gpu['free'], gpu['total']), gpu['nodes_with_free']))
    ctx.emit(data, '\n'.join(rows))
    return 0


# ---------------------------------------------------------------- exec, shell, files

def cmd_exec(ctx):
    args = ctx.args
    if not args.command:
        raise HpcError(USAGE, 'exec needs -- COMMAND')
    command = quote(args.command)
    if args.on == 'login':
        limit = int(ctx.site.login['exec_timeout'])
        return ctx.remote(('timeout ' + str(limit) + ' ' if limit else '') + 'bash -c ' + shlex.quote(command) + ' </dev/null\n',
                          require=False)
    return ctx.remote('job="$(pick_workspace ' + shlex.quote(args.workspace or '') + ')"\n'
                      'compute_run "$job" exec ' + shlex.quote(command) + '\n')


def cmd_shell(ctx):
    site, args = ctx.site, ctx.args
    tmux = site.login['tmux']
    hpc_arguments = ['shell', '--on', args.on] + (['--workspace', args.workspace] if args.workspace else [])
    core = '"$HOME/' + site.helper_dir + '"'
    if args.on == 'login':
        command = (core + '/allocate ensure-login-tmux && exec tmux -L ' + shlex.quote(tmux['socket'])
                   + ' attach-session -t ' + shlex.quote(tmux['session']))
    else:
        if transport.forwarded(site):
            return transport.interactive(site, '', hpc_arguments)
        code, out = ctx.remote('job="$(pick_workspace ' + shlex.quote(args.workspace or '') + ')"\n'
                               'cat "$hpc_state/routes/$job.route"\n', capture=True)
        if code:
            return code
        job, host, socket_name, session = out.split()[:4]
        command = 'ssh -tt ' + shlex.quote(host) + ' ' + shlex.quote('tmux -L ' + socket_name + ' attach-session -t ' + session)
    return transport.interactive(site, command, hpc_arguments)


def cmd_push(ctx):
    args = ctx.args
    data = Path(args.local).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if not re.match(r'^[0-7]{3,4}$', args.mode):
        raise HpcError(USAGE, '--mode must be an octal file mode')
    body = ('dest=' + shlex.quote(args.remote) + '\ncase "$dest" in "~/"*) dest="$HOME/${dest#\\~/}";; esac\n'
            'mkdir -p "$(dirname "$dest")"\ntmp="$(mktemp "$(dirname "$dest")/.hpc-push.XXXXXX")"\n'
            'trap \'rm -f "$tmp"\' EXIT\nbase64 -d > "$tmp" ' + heredoc(data) +
            '[[ "$(sha256sum "$tmp" | cut -d " " -f1)" == ' + digest + ' ]] || die 1 "checksum mismatch after transfer"\n'
            'chmod ' + args.mode + ' "$tmp"\nmv -f -- "$tmp" "$dest"\ntrap - EXIT\n'
            'printf \'{"path": "%s", "bytes": ' + str(len(data)) + ', "sha256": "' + digest + '"}\\n\' "$dest"\n')
    if args.dry_run:
        return dry(ctx, 'push %s (%d bytes) to %s' % (args.local, len(data), args.remote))
    return ctx.remote(body, require=False)


def cmd_pull(ctx):
    args = ctx.args
    body = ('src=' + shlex.quote(args.remote) + '\ncase "$src" in "~/"*) src="$HOME/${src#\\~/}";; esac\n'
            '[[ -f "$src" ]] || die 1 "no file $src"\nsha256sum "$src" | cut -d " " -f1\nbase64 "$src"\n')
    code, out = ctx.remote(body, capture=True, require=False)
    if code:
        return code
    digest, _, encoded = out.partition('\n')
    data = base64.b64decode(encoded)
    if hashlib.sha256(data).hexdigest() != digest.strip():
        raise HpcError(ERROR, 'checksum mismatch after transfer')
    target = Path(args.local)
    if target.is_dir():
        target = target / Path(args.remote).name
    target.write_bytes(data)
    ctx.emit(dict(path=str(target), bytes=len(data), sha256=digest.strip()), str(target))
    return 0


# ---------------------------------------------------------------- snapshot, cuda

SNAPSHOT_LIST = r'''python3 - "$archive" <<'HPC_PY'
import datetime, json, os, sys
archive = sys.argv[1]
directory = archive + '.generations'
current = os.path.basename(os.path.realpath(archive + '.current')) if os.path.lexists(archive + '.current') else None
rows = []
if os.path.isdir(directory):
    for name in sorted(os.listdir(directory), reverse=True):
        if name.startswith('gen-'):
            path = os.path.join(directory, name)
            size = sum(os.path.getsize(os.path.join(path, item)) for item in os.listdir(path) if os.path.isfile(os.path.join(path, item)))
            rows.append(dict(generation=name, current=name == current, bytes=size,
                             modified=datetime.datetime.fromtimestamp(os.path.getmtime(path)).isoformat()))
print(json.dumps(dict(archive=archive, generations=rows), sort_keys=True))
HPC_PY
'''


def archive_line(site):
    prefix = site.namespace.upper().replace('-', '_')
    return ('load_config\narchive="${' + prefix + '_LOCAL_SNAPSHOT_ARCHIVE:-$HOME/.local/share/'
            + site.namespace + '-local-snapshot/workspace.tar.zst}"\n')


def cmd_snapshot(ctx):
    args, site = ctx.args, ctx.site
    action = args.snapshot_command
    if action == 'status':
        return ctx.remote(archive_line(site) + 'helper local-snapshot status --json "$archive"\n')
    if action == 'list':
        data = ctx.remote_json(archive_line(site) + SNAPSHOT_LIST)
        rows = ['%s %-40s %12s  %s' % ('*' if row['current'] else ' ', row['generation'], row['bytes'], row['modified'])
                for row in data['generations']]
        ctx.emit(data, '\n'.join([data['archive']] + rows))
        return 0
    body = 'job="$(pick_workspace ' + shlex.quote(args.workspace or '') + ')"\n'
    if args.dry_run:
        return ctx.remote(body + 'echo "would run local-snapshot ' + action + ' in job $job"\n')
    return ctx.remote(body + 'compute_run "$job" snapshot "\\"\\$HPC_CORE_BIN/local-snapshot\\" ' + action + '"\n')


def cmd_cuda(ctx):
    args, site = ctx.args, ctx.site
    helper_name = site.config['remote'].get('cuda_helper')
    if not helper_name:
        raise HpcError(USAGE, site.name + ' has no CUDA toolkit helper')
    body = 'job="$(pick_workspace ' + shlex.quote(args.workspace or '') + ')"\n'
    if args.dry_run:
        return ctx.remote(body + 'echo "would run ' + helper_name + ' ' + args.action + ' in job $job"\n')
    return ctx.remote(body + 'compute_run "$job" cuda "\\"\\$HPC_CORE_BIN/' + helper_name + '\\" ' + args.action + '"\n')


# ---------------------------------------------------------------- site

def cmd_site(ctx):
    args, action = ctx.args, ctx.args.site_command
    if action == 'list':
        default = config.default_site()
        sites = config.installed_sites()
        ctx.emit(dict(sites=sites, default=default), '\n'.join(('* ' if name == default else '  ') + name for name in sites)
                 or 'no sites in ' + str(config.config_dir() / 'sites'))
        return 0
    if action == 'use':
        config.set_default_site(args.name)
        ctx.emit(dict(default=args.name), 'default site: ' + args.name)
        return 0
    site = ctx.site
    if action == 'show':
        ctx.emit(dict(site=site.name, file=str(site.path), adapter=site.adapter, config=site.config))
        return 0
    if action == 'rollback':
        if args.dry_run:
            return dry(ctx, 'roll back ' + site.name + ' to ' + args.backup)
        guard_quiescent(ctx)
        return ctx.remote(render.installer_script(render.payload(site, {}, rollback=args.backup)), require=False)
    files = render.release(site)
    installed = installed_hashes(ctx, release_targets(site, files))
    changes = {name: ('unchanged' if installed.get(name) == hashlib.sha256(data).hexdigest() else
                      'changed' if installed.get(name) else 'new') for name, data in sorted(files.items())}
    pending = [name for name, change in changes.items() if change != 'unchanged']
    if args.dry_run or not pending:
        ctx.emit(dict(site=site.name, version=__version__, changes=changes, retire=site.config['remote']['retire'],
                      applied=False), '\n'.join('%-10s %s' % (change, name) for name, change in changes.items())
                 + ('\nnothing to deploy' if not pending else ''))
        return 0
    guard_quiescent(ctx)
    return ctx.remote(render.installer_script(render.payload(site, files)), require=False)


# Slurm comment prefixes of jobs that execute the kit's helpers.
KIT_COMMENTS = ('hpc-core:', 'hpc-job:')


def guard_quiescent(ctx):
    """Refuse while a kit-managed job runs; pending kit jobs and unrelated jobs never block."""
    code, out = ctx.remote('squeue -h -u "$USER" -o "%i|%T|%k"\n', capture=True, require=False)
    if code:
        raise HpcError(ERROR, 'queue state unknown; deployment refused')
    rows = [line.split('|', 2) for line in out.splitlines() if line.count('|') >= 2]
    running = [row[0] for row in rows if row[1] == 'RUNNING' and row[2].startswith(KIT_COMMENTS)]
    if running:
        raise HpcError(REFUSED, 'kit-managed jobs are running (' + ', '.join(running) + '); deployment refused')


# ---------------------------------------------------------------- parser

def common_options(parser, top=False):
    # Accepted before or after the subcommand; a subcommand's copy only overrides when given.
    value = None if top else argparse.SUPPRESS
    flag = False if top else argparse.SUPPRESS
    parser.add_argument('--site', default=value, help='site name (default: HPC_SITE, `hpc site use`, or the only site)')
    parser.add_argument('--json', action='store_true', default=flag, help='machine-readable output')
    parser.add_argument('--no-input', action='store_true', default=flag, help='never wait for interactive input')
    parser.add_argument('-q', '--quiet', action='store_true', default=flag, help='suppress progress messages')


def resource_options(parser, workspace=True):
    group = parser.add_argument_group('resources')
    group.add_argument('--gpu', metavar='TYPE[:COUNT]')
    group.add_argument('--cpu', metavar='CORES')
    group.add_argument('--time', metavar='HH:MM:SS')
    group.add_argument('--mem', metavar='SIZE')
    group.add_argument('--local-disk', metavar='SIZE', help='node-local disk size (default from the site)')
    group.add_argument('--partition')
    group.add_argument('--constraint')
    group.add_argument('--account', help='Slurm account (default from the site)')
    if workspace:
        group.add_argument('--begin', metavar='TIME')


def build_parser():
    parser = argparse.ArgumentParser(prog='hpc', description=__doc__)
    parser.add_argument('--version', action='version', version='hpc ' + __version__)
    common_options(parser, top=True)
    commands = parser.add_subparsers(dest='subcommand', metavar='COMMAND')

    def command(name, handler, help_text, parent=commands, state_changing=False):
        sub = parent.add_parser(name, help=help_text, description=help_text)
        common_options(sub)
        if state_changing:
            sub.add_argument('--dry-run', action='store_true', help='show what would happen; change nothing')
        sub.set_defaults(handler=handler)
        return sub

    commands.add_parser('help', help='show this help').set_defaults(handler=lambda ctx: parser.print_help() or 0)
    command('status', cmd_status, 'site, authentication, queue and workspaces')
    command('doctor', cmd_doctor, 'deployed release, routes, autosave and storage checks') \
        .add_argument('--verify-backup', action='store_true', help='also read the full snapshot chain')

    auth = commands.add_parser('auth', help='authentication').add_subparsers(dest='auth_command', metavar='ACTION', required=True)
    command('login', cmd_auth, 'authenticate (the only command that may start MFA)', auth, True)
    command('status', cmd_auth, 'show whether calls can reach the login node', auth)
    command('logout', cmd_auth, 'stop the held connection', auth, True) \
        .add_argument('--force', action='store_true', help='log out even with queued or running jobs')

    workspace = commands.add_parser('workspace', help='persistent interactive allocations') \
        .add_subparsers(dest='workspace_command', metavar='ACTION', required=True)
    create = command('create', cmd_workspace, 'allocate a workspace (nested tmux, snapshots, autosave); '
                     '`--task-name WINDOW -- COMMAND` queues a task the cluster starts when it is ready', workspace, True)
    resource_options(create)
    create.add_argument('--request', metavar='ID', help='stable request ID; reuse it after disconnects')
    create.add_argument('--archive', metavar='PATH', help='snapshot archive for this workspace (default: the site archive)')
    create.add_argument('--task-name', metavar='WINDOW', help='with -- COMMAND: run it in this window as soon as the '
                        'workspace is ready, without any client')
    create.add_argument('--task-id', metavar='TASK', help='stable task ID of -- COMMAND (default: REQUEST-WINDOW)')
    command('list', cmd_workspace, 'workspace requests', workspace).add_argument('--all', action='store_true',
                                                                                 help='include finished requests')
    command('show', cmd_workspace, 'one workspace by request ID or job ID', workspace).add_argument('id')
    release = command('release', cmd_workspace, 'save the workspace, then end its allocation', workspace, True)
    release.add_argument('id')
    release.add_argument('--no-save', action='store_true')

    task = commands.add_parser('task', help='commands in a workspace').add_subparsers(dest='task_command', metavar='ACTION', required=True)
    run = command('run', cmd_task, 'run a command in a named workspace window', task, True)
    run.add_argument('--workspace', required=True, metavar='ID')
    run.add_argument('--name', required=True, metavar='WINDOW')
    run.add_argument('--id', metavar='TASK', help='stable task ID; a repeat never dispatches again')
    run.add_argument('--wait', action='store_true', help='wait and print the output and exit status')
    command('list', cmd_task, 'task records', task).add_argument('--workspace', metavar='ID')
    command('show', cmd_task, 'one task record', task).add_argument('id')
    logs = command('logs', cmd_task, 'task output', task)
    logs.add_argument('id')
    logs.add_argument('--lines', type=int, default=200)
    logs.add_argument('--follow', action='store_true')

    job = commands.add_parser('job', help='batch jobs (sbatch)').add_subparsers(dest='job_command', metavar='ACTION', required=True)
    submit = command('submit', cmd_job, 'submit a batch job; its command failing ends the job', job, True)
    submit.add_argument('script', nargs='?', metavar='SCRIPT.sbatch', help='submit an existing script as is')
    resource_options(submit, workspace=False)
    submit.add_argument('--name')
    submit.add_argument('--after', metavar='JOB_ID', help='start after JOB_ID completes successfully')
    submit.add_argument('--checkpoint-dir', metavar='PATH', help='persistent directory; USR1 is forwarded 300 s before the end')
    submit.add_argument('--chdir', metavar='DIR', help='working directory (a uv.lock there is synced onto local disk)')
    submit.add_argument('--request', metavar='ID', help='stable request ID; a replay reports the existing job')
    command('list', cmd_job, 'batch jobs submitted by hpc', job)
    command('show', cmd_job, 'state, exit code, elapsed time and node', job).add_argument('id')
    job_logs = command('logs', cmd_job, 'job log', job)
    job_logs.add_argument('id')
    job_logs.add_argument('--lines', type=int, default=200)
    job_logs.add_argument('--follow', action='store_true')
    command('cancel', cmd_job, 'cancel a job submitted by hpc', job, True).add_argument('id')

    resource_options(command('estimate', cmd_estimate, 'expected start time (sbatch --test-only; nothing is submitted)'))
    command('queue', cmd_queue, 'partition load, free GPUs per type and pending depth')

    exec_ = command('exec', cmd_exec, 'run a command on the login node or in the running workspace')
    exec_.add_argument('--on', choices=['login', 'compute'], default='login')
    exec_.add_argument('--workspace', metavar='ID')
    shell = command('shell', cmd_shell, 'attach to the login or workspace tmux')
    shell.add_argument('--on', choices=['login', 'compute'], default='login')
    shell.add_argument('--workspace', metavar='ID')
    push = command('push', cmd_push, 'copy a local file to the site (checksum verified)', state_changing=True)
    push.add_argument('local')
    push.add_argument('remote')
    push.add_argument('--mode', default='600')
    pull = command('pull', cmd_pull, 'copy a site file here (checksum verified)')
    pull.add_argument('remote')
    pull.add_argument('local')

    snapshot = command('snapshot', cmd_snapshot, 'workspace snapshots', state_changing=True)
    snapshot.add_argument('snapshot_command', choices=['save', 'list', 'restore', 'status'])
    snapshot.add_argument('--workspace', metavar='ID')
    cuda = command('cuda', cmd_cuda, 'CUDA toolkit in the running workspace', state_changing=True)
    cuda.add_argument('action', choices=['ensure', 'path', 'doctor'])
    cuda.add_argument('--workspace', metavar='ID')

    site = commands.add_parser('site', help='site configuration and deployment') \
        .add_subparsers(dest='site_command', metavar='ACTION', required=True)
    command('list', cmd_site, 'configured sites', site)
    command('show', cmd_site, 'merged configuration of the selected site', site)
    command('use', cmd_site, 'make NAME the default site', site).add_argument('name')
    command('deploy', cmd_site, 'install the remote helpers of this kit (refuses live jobs)', site, True)
    command('rollback', cmd_site, 'restore a saved release backup', site, True).add_argument('backup')

    return parser


def split_command(argv):
    """Everything after the first `--` is the literal remote command."""
    if '--' in argv:
        index = argv.index('--')
        return argv[:index], argv[index + 1:]
    return argv, []


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8')
    options, command = split_command(argv)
    parser = build_parser()
    if '_held-exec' in options:
        # Internal holder entry: `hpc --site NAME _held-exec` with the script on stdin.
        options.remove('_held-exec')
        args = parser.parse_args(options)
        args.handler = cmd_held_exec
    else:
        args = parser.parse_args(options)
    args.command = command
    for name in ('json', 'quiet', 'no_input'):
        setattr(args, name, bool(getattr(args, name, False)))
    if not hasattr(args, 'handler'):
        parser.print_help()
        return USAGE
    if not hasattr(args, 'dry_run'):
        args.dry_run = False
    ctx = Context(args)
    try:
        return args.handler(ctx)
    except HpcError as error:
        print('hpc: ' + str(error), file=sys.stderr)
        return error.code
    except FileNotFoundError as error:
        print('hpc: ' + str(error), file=sys.stderr)
        return ERROR
    except KeyboardInterrupt:
        return 130

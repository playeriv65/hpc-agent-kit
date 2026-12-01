#!/usr/bin/env python3
"""Python 3.6 remote installer; PAYLOAD is supplied by the authenticated caller."""
import ast
import base64
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import types


def atomic(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix='.hpc-install-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(temporary, mode); os.replace(temporary, str(path))
        directory = os.open(str(path.parent), os.O_RDONLY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def write_json(path, data):
    atomic(path, (json.dumps(data, sort_keys=True) + '\n').encode())


def target_for(home, site, name):
    if name.startswith('bin/') and re.fullmatch(r'[A-Za-z0-9._-]+', name[4:]):
        return home / '.local/bin' / name[4:]
    if name.startswith('libexec/') and re.fullmatch(r'[A-Za-z0-9._-]+', name[8:]):
        # Kit-internal helpers stay off PATH; the `hpc` command addresses them here.
        return home / ('.local/share/hpc-agent-kit/' + site + '/bin') / name[8:]
    if name.startswith('config/') and re.fullmatch(r'[A-Za-z0-9._-]+', name[7:]):
        return home / ('.config/' + site + '-allocate') / name[7:]
    if name == 'profile.json':
        return home / ('.config/' + site + '-allocate/profile.json')
    raise ValueError('Unsupported release member: ' + name)


def retired_path(home, site, name):
    # A release may retire helpers, configuration or state left by an earlier
    # layout. Retired paths move into the backup and return on rollback.
    parts = Path(name).parts
    allowed = (len(parts) == 3 and parts[:2] in (('.local', 'bin'), ('.local', 'state'))) or (
        len(parts) >= 2 and parts[0] == '.config')
    if Path(name).is_absolute() or '..' in parts or not allowed:
        raise ValueError('Unsupported retired path: ' + name)
    if parts[:2] == ('.local', 'state') and parts[2] in (site + '-allocate', 'hpc-core-backups'):
        raise ValueError('Cannot retire current state: ' + name)
    return home / name


def release_rules(payload):
    """Load the release's own allocation helper, so its reconcile rules decide what is finished."""
    names = [name for name in ('bin/' + payload['site'] + '-allocation', 'libexec/allocation') if name in payload.get('files', {})]
    if not names: return None
    name = names[0]
    data = base64.b64decode(payload['files'][name])
    if hashlib.sha256(data).hexdigest() != payload['hashes'][name]: raise RuntimeError('Hash mismatch: ' + name)
    module = types.ModuleType('hpc_release_allocation')
    exec(compile(data.decode(), name, 'exec'), module.__dict__)
    return module


def check_allocations(home, site, state, rules=None):
    for path in (state / 'allocations').glob('*.json'):
        record = json.loads(path.read_text())
        if path.name == 'hpc-deployment-guard.json' and record.get('deployment_guard') and record.get('cluster') == site:
            journal = home / ('.local/state/' + site + '-allocate/deployment.json')
            if journal.exists() and record.get('backup') == json.loads(journal.read_text()).get('backup'):
                continue
        if record.get('phase') == 'terminal': continue
        # A request bound to a job is resolved; only a running kit job blocks (quiescent).
        if record.get('job_id'): continue
        if rules is not None:
            # Observe through accounting without rewriting the record.
            observed = rules.reconcile(dict(record), [])
            if observed['phase'] == 'terminal': continue
            raise RuntimeError('Unresolved allocation request: ' + str(path) + ' (' + observed['phase']
                               + (': ' + observed['recovery'] if observed.get('recovery') else '') + ')')
        raise RuntimeError('Unresolved allocation request: ' + str(path))


# Jobs started by this kit carry one of these Slurm comment prefixes.
KIT_COMMENTS = ('hpc-core:', 'hpc-job:')


def running_kit_jobs():
    """Running jobs that execute this kit's helpers; pending and unrelated jobs never block."""
    queue = subprocess.check_output(['squeue', '-h', '-u', os.environ['USER'], '-o', '%i|%T|%k'],
                                    universal_newlines=True, timeout=30)
    rows = [line.split('|', 2) for line in queue.splitlines() if line.strip()]
    return [row[0] + ' ' + row[1] for row in rows
            if len(row) == 3 and row[1] == 'RUNNING' and row[2].startswith(KIT_COMMENTS)]


def quiescent(home, site, retire=(), rules=None):
    running = running_kit_jobs()
    if running: raise RuntimeError('Kit-managed jobs are running; deployment refused: ' + ', '.join(running))
    check_allocations(home, site, home / ('.local/state/' + site + '-allocate'), rules)
    for name in retire:
        path = retired_path(home, site, name)
        if not (path / 'allocations').is_dir(): continue
        # A retired state directory must hold no live reservation or deployment.
        check_allocations(home, site, path, rules)
        journal = path / 'deployment.json'
        if journal.exists() and json.loads(journal.read_text()).get('phase') in ('installing', 'rolling_back', 'rollback_failed'):
            raise RuntimeError('Incomplete deployment in retired state: ' + str(journal))


def restore(home, site, backup, journal):
    index = json.loads((backup / 'index.json').read_text())
    if index['site'] != site: raise ValueError('Backup site mismatch')
    # Verify every prior byte before changing any target.
    for name, entry in index['files'].items():
        target_for(home, site, name)
        if entry['exists'] and hashlib.sha256((backup / name).read_bytes()).hexdigest() != entry['sha256']:
            raise RuntimeError('Backup hash mismatch: ' + name)
    write_json(journal, dict(phase='rolling_back', backup=str(backup)))
    for name, entry in index['files'].items():
        target = target_for(home, site, name)
        if entry['exists']: atomic(target, (backup / name).read_bytes(), entry['mode'])
        elif target.exists() or target.is_symlink(): target.unlink()
    for name, existed in index.get('retired', {}).items():
        saved = backup / 'retired' / name
        if existed and (saved.exists() or saved.is_symlink()):
            target = retired_path(home, site, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(str(saved), str(target))
    write_json(journal, dict(phase='rolled_back', backup=str(backup)))
    remove_guard(home, site)


def remove_guard(home, site):
    guard = home / ('.local/state/' + site + '-allocate/allocations/hpc-deployment-guard.json')
    if guard.exists():
        record = json.loads(guard.read_text())
        if not record.get('deployment_guard') or record.get('cluster') != site:
            raise RuntimeError('Deployment guard identity mismatch')
        guard.unlink()


def install(payload):
    home = Path.home(); site = payload['site']
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,30}', site): raise ValueError('Invalid site')
    state = home / ('.local/state/' + site + '-allocate')
    allocations = state / 'allocations'; allocations.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (allocations / 'submit.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    retire = list(payload.get('retire', []))
    for name in retire: retired_path(home, site, name)
    quiescent(home, site, retire, release_rules(payload))
    journal = state / 'deployment.json'
    archive = os.path.expandvars(payload.get('archive', ''))
    if not archive:
        config = home / ('.config/' + site + '-allocate/allocate.env')
        variable = site.upper().replace('-', '_') + '_LOCAL_SNAPSHOT_ARCHIVE'
        command = 'set -e; [[ ! -f "$1" ]] || source "$1"; printf "%s" "${' + variable + ':-${HPC_ARCHIVE:-}}"'
        archive = subprocess.check_output(['bash', '-c', command, 'probe', str(config)],
                                         universal_newlines=True, timeout=30).strip()
    if not archive:
        archive = str(home / (('project/local-workspaces/local-' + os.environ['USER'] + '.tar.zst')
                             if site == 'psc' else '.local/share/' + site + '-local-snapshot/workspace.tar.zst'))
    if Path(archive + '.lock').is_dir(): raise RuntimeError('Legacy snapshot lock exists; inspect before deployment')
    # Create the lock even on an empty archive, so a concurrent writer uses the same inode.
    Path(archive).parent.mkdir(parents=True, exist_ok=True)
    lease = open(archive + '.autosave.core.lock', 'a')
    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    prior = json.loads(journal.read_text()) if journal.exists() else {}
    if prior.get('phase') in ('installing', 'rolling_back', 'rollback_failed'):
        restore(home, site, Path(prior['backup']), journal)
    if payload.get('rollback'):
        backup = Path(payload['rollback']).expanduser().resolve()
        allowed = (home / '.local/state/hpc-core-backups').resolve()
        if allowed not in backup.parents: raise ValueError('Rollback target must be a saved release backup')
        restore(home, site, backup, journal)
        print(json.dumps(dict(site=site, action='rolled_back', backup=str(backup))))
        return
    files = {name: base64.b64decode(data) for name, data in payload['files'].items()}
    manifest_name = 'config/core-manifest.json'
    manifest_bytes = (json.dumps(payload['manifest'], sort_keys=True) + '\n').encode()
    if manifest_name in files: raise ValueError('Manifest is managed by the installer')
    # Syntax-check every member before any target changes; the copies are temporary.
    with tempfile.TemporaryDirectory(prefix='hpc-stage-', dir=str(home)) as stage:
        for name, data in files.items():
            target_for(home, site, name)
            if hashlib.sha256(data).hexdigest() != payload['hashes'][name]: raise RuntimeError('Hash mismatch: ' + name)
            temporary = Path(stage) / name; temporary.parent.mkdir(parents=True, exist_ok=True); temporary.write_bytes(data)
            if data.startswith(b'#!/usr/bin/env bash') or name.endswith(('.env', '.sh')):
                subprocess.check_call(['bash', '-n', str(temporary)])
            elif data.startswith(b'#!/usr/bin/env python3'): ast.parse(data.decode())
    files[manifest_name] = manifest_bytes
    backup = home / ('.local/state/hpc-core-backups/' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + site)
    backup.mkdir(parents=True, mode=0o700)
    index = dict(site=site, files={})
    targets = {target_for(home, site, name) for name in files}
    for name in retire:
        path = retired_path(home, site, name)
        if any(path == target or path in target.parents for target in targets):
            raise ValueError('Retired path overlaps the release: ' + name)
    for name in files:
        target = target_for(home, site, name)
        if target.is_symlink(): raise RuntimeError('Symlink install target needs explicit inspection: ' + str(target))
        entry = dict(exists=target.exists())
        if entry['exists']:
            data = target.read_bytes(); entry.update(mode=target.stat().st_mode & 0o777, sha256=hashlib.sha256(data).hexdigest())
            atomic(backup / name, data)
        index['files'][name] = entry
    index['retired'] = {name: os.path.lexists(str(retired_path(home, site, name))) for name in retire}
    write_json(backup / 'index.json', index)
    write_json(journal, dict(phase='installing', backup=str(backup), core_version=payload['manifest']['core_version']))
    # Older allocation helpers already reject another unresolved reservation.
    # This barrier protects upgrades even before the new journal-aware helper lands.
    guard = allocations / 'hpc-deployment-guard.json'
    if guard.exists() and not json.loads(guard.read_text()).get('deployment_guard'):
        raise RuntimeError('Deployment guard request ID is already in use')
    write_json(guard, dict(schema_version=1, cluster=site, request_id='hpc-deployment-guard',
                          deployment_guard=True, backup=str(backup), phase='reserved', job_id=None,
                          identity={}, job_name='hpc-deployment-guard', comment='hpc-deployment-guard',
                          created_at=datetime.datetime.now(datetime.timezone.utc).isoformat()))
    def interrupted(signum, frame): raise RuntimeError('Deployment interrupted by signal ' + str(signum))
    signal.signal(signal.SIGTERM, interrupted); signal.signal(signal.SIGHUP, interrupted)
    try:
        for name, existed in index['retired'].items():
            if existed:
                saved = backup / 'retired' / name
                saved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.rename(str(retired_path(home, site, name)), str(saved))
        for name, data in files.items():
            atomic(target_for(home, site, name), data, 0o700 if name.startswith(('bin/', 'libexec/')) else 0o600)
            if hashlib.sha256(target_for(home, site, name).read_bytes()).hexdigest() != hashlib.sha256(data).hexdigest():
                raise RuntimeError('Installed hash mismatch: ' + name)
        write_json(journal, dict(phase='committed', backup=str(backup), core_version=payload['manifest']['core_version']))
        remove_guard(home, site)
    except BaseException:
        try: restore(home, site, backup, journal)
        except BaseException:
            write_json(journal, dict(phase='rollback_failed', backup=str(backup)))
            raise
        raise
    print(json.dumps(dict(site=site, core_version=payload['manifest']['core_version'], verified_files=len(files)-1,
                         retired=sorted(name for name, existed in index['retired'].items() if existed),
                         backup=str(backup), action='committed')))


if __name__ == '__main__':
    install(json.loads(base64.b64decode(PAYLOAD)))

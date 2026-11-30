"""Site selection and configuration: public adapter defaults plus a private site file."""
import os
from pathlib import Path
import re
import tomllib

from .errors import HpcError, USAGE, ERROR
from .paths import config_dir, kit_root

NAME = re.compile(r'^[a-z][a-z0-9-]{0,30}$')
AUTH = ('held-master', 'ssh-key')
# Relative to the remote home; the installer places `libexec/` members here.
HELPER_DIR = '.local/share/hpc-agent-kit/{namespace}/bin'


def merge(base, override):
    result = dict(base)
    for key, value in override.items():
        result[key] = merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else value
    return result


def site_files():
    return sorted((config_dir() / 'sites').glob('*.toml'))


def installed_sites():
    return [path.stem for path in site_files()]


def default_site():
    path = config_dir() / 'config.toml'
    if path.is_file():
        return tomllib.loads(path.read_text(encoding='utf-8')).get('default_site', '')
    return ''


def set_default_site(name):
    if name not in installed_sites():
        raise HpcError(USAGE, 'no site file ' + str(config_dir() / 'sites' / (name + '.toml')))
    path = config_dir() / 'config.toml'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('default_site = "' + name + '"\n', encoding='utf-8')


def select_site(explicit=None):
    """--site, then HPC_SITE, then the configured default, then the only installed site."""
    sites = installed_sites()
    name = explicit or os.environ.get('HPC_SITE') or default_site()
    if not name:
        if len(sites) == 1:
            name = sites[0]
        elif not sites:
            raise HpcError(USAGE, 'no site configured; create ' + str(config_dir() / 'sites' / 'NAME.toml')
                           + ' from examples/sites/ in the kit')
        else:
            raise HpcError(USAGE, 'several sites configured (' + ', '.join(sites)
                           + '); choose with --site NAME or `hpc site use NAME`')
    return load_site(name)


class Site:
    def __init__(self, name, path, config):
        self.name, self.path, self.config = name, path, config
        self.adapter = config['adapter']
        self.adapter_dir = kit_root() / 'sites' / self.adapter
        self.login = config['login']
        self.namespace = config['remote']['namespace']
        self.helper_dir = HELPER_DIR.format(namespace=self.namespace)

    @property
    def auth(self):
        return self.login['auth']

    @property
    def holder(self):
        return self.login.get('holder', '')

    @property
    def destination(self):
        return self.login['user'] + '@' + self.login['host']

    @property
    def account(self):
        return self.config['slurm'].get('account', '')

    def headline(self):
        return 'site {} · {} · account {}'.format(self.name, self.destination, self.account or '(none)')


def load_site(name):
    if not NAME.match(name):
        raise HpcError(USAGE, 'invalid site name: ' + name)
    path = config_dir() / 'sites' / (name + '.toml')
    if not path.is_file():
        raise HpcError(USAGE, 'no site file ' + str(path) + '; installed: ' + (', '.join(installed_sites()) or 'none'))
    try:
        private = tomllib.loads(path.read_text(encoding='utf-8'))
    except tomllib.TOMLDecodeError as error:
        raise HpcError(ERROR, str(path) + ': ' + str(error))
    adapter = private.get('adapter', '')
    defaults = kit_root() / 'sites' / adapter / 'adapter.toml'
    if not adapter or not defaults.is_file():
        raise HpcError(ERROR, str(path) + ': `adapter` must name a directory under sites/ in the kit')
    config = merge(tomllib.loads(defaults.read_text(encoding='utf-8')), private)
    login = config['login']
    if login.get('auth') not in AUTH:
        raise HpcError(ERROR, str(path) + ': login.auth must be one of ' + ', '.join(AUTH))
    for key in ('user', 'host'):
        if not login.get(key):
            raise HpcError(ERROR, str(path) + ': login.' + key + ' is required')
    if login['auth'] == 'held-master' and not login.get('holder'):
        for key in ('identity_file', 'control_path'):
            if not login.get(key):
                raise HpcError(ERROR, str(path) + ': login.' + key + ' is required on the holder')
    return Site(name, path, config)


def expand(path):
    return Path(os.path.expandvars(os.path.expanduser(path)))

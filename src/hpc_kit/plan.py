"""Resolve resource requests locally with the same rules the cluster helper applies."""
import os
import sys
import types

from . import render
from .errors import HpcError, USAGE
from .paths import kit_root


def allocation_module(site):
    # The helper imports POSIX-only modules that planning never calls.
    for name in ('fcntl', 'pty'):
        try:
            __import__(name)
        except ImportError:
            sys.modules[name] = types.ModuleType(name)
    body = render.tokens((kit_root() / 'common/allocation.py').read_text(encoding='utf-8'), site.namespace,
                         site.config['remote'].get('flavor', site.namespace))
    module = types.ModuleType('hpc_allocation')
    exec(compile(body, 'allocation.py', 'exec'), module.__dict__)
    return module


def plan(site, argv):
    """Return {'salloc': [...], 'request': ..., 'kind': ...} for `gpu|cpu ...` arguments."""
    module = allocation_module(site)
    prefix = module.PREFIX + '_ALLOCATE_'
    values = {key: render.value_text(key, value) for key, value in render.allocate_values(site) if key.startswith(prefix)}
    saved = {key: value for key, value in os.environ.items() if key.startswith(prefix)}
    try:
        for key in saved:
            del os.environ[key]
        os.environ.update(values)
        return module.plan(list(argv))
    except ValueError as error:
        raise HpcError(USAGE, str(error))
    finally:
        for key in values:
            os.environ.pop(key, None)
        os.environ.update(saved)

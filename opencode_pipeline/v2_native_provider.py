"""Native OpenCode provider execution in the existing restricted Docker pilot.

The custom HTTP gateway remains available for other routes. The native client
owns provider authentication and transport; the trusted local plugin bounds
native requests and records metadata only. No provider credentials on argv.
"""
from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .v2_budget import Limits, valid_id
from .v2_direct_provider import PROXY_URL
from .v2_pilot_profile import edit_config

PLUGIN = '/tmp/r1221-native-guard'
EVENTS = '/tmp/r1221-native-http.jsonl'
SOURCE = Path(__file__).resolve().parents[1] / 'scripts/ecc_v2_port/native_guard.mjs'
OFFICIAL_HOST = 'opencode.ai'


def selected(config: dict[str, str] | None, *, runtime_unqualified: bool) -> bool:
    # The native client is required for the OpenCode free tier. Preserve the
    # explicit legacy transports for other providers and qualified campaigns.
    return bool(runtime_unqualified and config and config['provider'] == 'opencode'
                and urlsplit(config['base_url']).hostname == OFFICIAL_HOST)


def config(model: str, allowed: tuple[str, ...], calls: int, seconds: int) -> str:
    provider, sep, identifier = model.partition('/')
    if provider != 'opencode' or not sep or not valid_id(identifier):
        raise ValueError('native-provider-model')
    Limits(calls, seconds, 1)
    cfg = edit_config({'OPENCODE_RUNTIME': 'v2'}, editable=allowed)
    # Do not override OpenCode's built-in provider, package, URL, headers or
    # authentication. All auxiliary requests use the same explicitly chosen model.
    cfg.pop('providers')
    cfg['model'] = cfg['small_model'] = model
    for name, agent in cfg['agents'].items():
        agent['model'] = model
        if name == 'pipeline-edit':
            agent['steps'] = calls
    cfg['policies'] = [row for row in cfg['policies'] if row['action'] != 'provider.use']
    cfg['policies'] += [{'action': 'provider.use', 'resource': '*', 'effect': 'deny'},
                        {'action': 'provider.use', 'resource': provider, 'effect': 'allow'}]
    # No shell, write plugin, arbitrary filesystem reads or other tools that
    # could expose the client credential. Existing scoped edit rules stay.
    for tool in ('glob', 'grep'):
        rule = {'action': tool, 'resource': '*', 'effect': 'deny'}
        cfg['permissions'].append(rule)
        cfg['agents']['pipeline-edit']['permissions'].append(rule)
        cfg['policies'].append({'action': 'tool.use', 'resource': tool + ':*', 'effect': 'deny'})
    # The only read scope is the staged /work tree; the hook additionally checks
    # the realpath (including symlinks) before any native read is performed.
    for rules in (cfg['permissions'], cfg['agents']['pipeline-edit']['permissions']):
        denies = [r for r in rules if r['action'] == 'read' and r['effect'] == 'deny' and r['resource'] != '*']
        rules += [{'action': 'read', 'resource': '*', 'effect': 'deny'},
                  {'action': 'read', 'resource': '/work', 'effect': 'allow'},
                  {'action': 'read', 'resource': '/work/*', 'effect': 'allow'},
                  *denies]
    return json.dumps(cfg, sort_keys=True)


def configure(cfg: str) -> str:
    row = json.loads(cfg)
    row['plugins'].append(PLUGIN)
    row['policies'].append({'action': 'plugin.use', 'resource': PLUGIN, 'effect': 'allow'})
    return json.dumps(row, sort_keys=True)


def stage(model: str, calls: int, seconds: int) -> str:
    # All sources are from the trusted controller. Nothing comes from the issue.
    text = SOURCE.read_text(encoding='utf-8')
    package = '{"name":"pipeline-r1221-native-guard","version":"1.0.0","private":true,"type":"module","exports":"./index.js"}'
    lines = ['umask 077', 'mkdir ' + PLUGIN]
    for name, content in [('index.js', text), ('package.json', package)]:
        dest = PLUGIN + '/' + name
        lines += ['printf %s ' + shlex.quote(content) + ' > ' + dest,
                  'printf "%s  %s\\n" ' + hashlib.sha256(content.encode()).hexdigest() + ' ' + dest + ' | sha256sum -c - >/dev/null']
    lines += ['chmod 0500 ' + PLUGIN + '; chmod 0400 ' + PLUGIN + '/*',
              'IFS= read -r OPENCODE_API_KEY', 'test -n "$OPENCODE_API_KEY"', 'export OPENCODE_API_KEY',
              'export PIPELINE_NATIVE_MODEL=' + shlex.quote(model),
              'export PIPELINE_NATIVE_CALLS=' + str(calls), 'export PIPELINE_NATIVE_SECONDS=' + str(seconds),
              'export HTTPS_PROXY=' + PROXY_URL + ' HTTP_PROXY=' + PROXY_URL + ' ALL_PROXY=' + PROXY_URL,
              'export https_proxy="$HTTPS_PROXY" http_proxy="$HTTP_PROXY" all_proxy="$ALL_PROXY" NO_PROXY= no_proxy=']
    return '\n'.join(lines) + '\n'


REASONS = frozenset({'native-price-unverified', 'native-model-mismatch', 'native-budget-exhausted',
                     'native-request-refused', 'native-guard-setup', 'native-read-outside-work',
                     'native-unsupported-transport'})


def diagnostic(raw: bytes, *, calls: int, require_success: bool = False) -> dict[str, Any]:
    """Only bounded counters, fixed reason labels and status codes leave tmpfs."""
    rows = [json.loads(line) for line in raw.splitlines()]
    if len(rows) > 2*calls+20:
        raise ValueError('native-guard-evidence')
    setup = False
    requests = results = successful = 0
    statuses: set[int] = set()
    errors = []
    for row in rows:
        if row == {'event': 'setup'} and not setup:
            setup = True
        elif row == {'event': 'request'} and setup:
            requests += 1
        elif isinstance(row, dict) and set(row) == {'event', 'status'} and setup and row['event'] == 'response' and type(row['status']) is int and 100 <= row['status'] <= 599:
            results += 1
            successful += 200 <= row['status'] < 300
            statuses.add(row['status'])
        elif isinstance(row, dict) and set(row) == {'event', 'reason'} and row['event'] == 'denied' and isinstance(row['reason'], str) and row['reason'] in REASONS:
            errors.append({'reason': row['reason']})
        else:
            raise ValueError('native-guard-evidence')
    if requests > calls or results > requests or (require_success and (not setup or not successful or errors)):
        raise ValueError('native-guard-evidence')
    return {'available': setup, 'requests': requests, 'results': results, 'successful': successful,
            'http_statuses': sorted(statuses), 'transport_errors': errors}

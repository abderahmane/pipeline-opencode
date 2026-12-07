"""Operator entry for the native V2 candidate: one explicit JSON task profile."""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_contract import parse_json
from scripts import v2_ecc_local as local
from scripts.v2_operator import serve

PATHS = frozenset({'source', 'out', 'task_file', 'lock', 'seccomp', 'scanner', 'monitor_directory'})
STRINGS = frozenset({'commit', 'scanner_sha256', 'network', 'provider', 'model'})
REQUIRED = PATHS | STRINGS | {'allow', 'provider_port', 'schema'}
OPTIONAL = {'seconds', 'test_timeout'}


def load_config(path: Path) -> argparse.Namespace:
    with path.open('rb') as stream:
        raw = stream.read(32769)
    if len(raw) > 32768:
        raise ValueError('profile-size')
    row = parse_json(raw)
    if (not isinstance(row, dict) or row.get('schema') != 'r113-ecc-launch/1'
            or not REQUIRED <= set(row) or set(row) - REQUIRED - OPTIONAL):
        raise ValueError('profile-schema')
    args: dict[str, Any] = {}
    for name in PATHS | STRINGS:
        value = row[name]
        if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
            raise ValueError('profile-string')
        if name in PATHS:
            target = Path(value)
            if not target.is_absolute():
                raise ValueError('profile-absolute-path-required')
            args[name] = target
        else:
            args[name] = value
    if (not isinstance(row['allow'], list) or not row['allow']
            or any(not isinstance(p, str) or not p or len(p) > 4096 or any(ord(c) < 32 for c in p) for p in row['allow'])):
        raise ValueError('profile-allow')
    args['allow'] = row['allow']
    for name, default, maximum in (('provider_port', None, 65535), ('seconds', 180, 300), ('test_timeout', 120, 300)):
        value = row.get(name, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError('profile-limit')
        args[name] = value
    args['authorize_local_provider'] = False
    return argparse.Namespace(**args)


def waiting_reader(root: Path) -> dict[str, Any]:
    # A monitor can be opened before the run; never hide malformed/stale data.
    if root != root.resolve() or not root.parent.is_dir():
        raise ValueError('monitor-path')
    if not root.exists():
        return {'phase': 'WAITING_FOR_RUN', 'attempt': 'NONE', 'children': dict.fromkeys(local.COMMANDS, 'WAITING'),
                'history': [], 'updated': time.time(), 'production_ready': False}
    return local.snapshot(root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('check', 'run', 'monitor'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--config', type=Path, required=True)
        if action == 'run':
            cmd.add_argument('--authorize-local-provider', action='store_true')
        if action == 'monitor':
            cmd.add_argument('--port', type=int, default=8787)
    cli = parser.parse_args()
    try:
        args = load_config(cli.config)
        if cli.action == 'monitor':
            if not 1024 <= cli.port <= 65535:
                raise ValueError('monitor-port')
            serve(args.monitor_directory, cli.port, reader=waiting_reader, page=local.PAGE)
            return 0
        if cli.action == 'check':
            local.preflight(args)
            result = {'status': 'READY_FOR_CANDIDATE_RUN', 'provider_called': False, 'production_ready': False}
            print(json.dumps(result))
            return 0
        if not cli.authorize_local_provider:
            raise ValueError('local-provider-authorization-required')
        args.authorize_local_provider = True
        result = local.run_local(args)
        print(json.dumps(result, sort_keys=True))
        return int(result['status'] != 'PASS')
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        # Never print raw task/config contents or subprocess arguments.
        print(json.dumps({'status': 'BLOCKED', 'error_type': type(exc).__name__, 'production_ready': False}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

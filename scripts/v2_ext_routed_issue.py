"""Opt-in V2 private-issue entrypoint with an additional campaign reservation.

The V2 controller still performs its own independent issue authorization,
provider checks, per-request quota and draft-publication gates. This wrapper
only accepts `run`; it cannot publish and is not production admission.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_acceptance_resume import read_private
from opencode_pipeline.v2_contract import parse_json
from scripts import v2_ext_routing, v2_r13_private_issue


def run(args: argparse.Namespace, row: dict[str, Any], env: dict[str, str],
        token: str, password: str, *, now: int,
        dispatch: Callable[..., dict[str, Any]] = v2_r13_private_issue.dispatch) -> dict[str, Any]:
    if dispatch is v2_r13_private_issue.dispatch:
        from scripts import v2_ext_operational_runner
        v2_ext_operational_runner.require_inference_config(
            getattr(args, 'strict_central_config', None), 'private-issue')
    if (sys.platform != 'linux' or os.getenv('GITHUB_ACTIONS') == 'true'
            or args.command != 'run' or args.confirm_free_only is not True
            or args.authorize_external_processing is not True or args.exclusive_gateway is not True
            or not token or not password or not v2_ext_routing.pin(args.approve)):
        raise ValueError('v2-routed-private-authorization')
    receipt = v2_ext_routing.reserve_dispatch(v2_ext_routing.RoutingLedger(args.routing_ledger),
        row, args.routing_approve, purpose='private-issue', scope_sha256=args.approve,
        calls=args.calls, now=now)
    result = dispatch(args, env, token, password)
    if (result.get('production_ready') is not False or result.get('published') is not False
            or result.get('free_proven') is not False):
        raise ValueError('v2-routed-unexpected-admission')
    return {**result, 'routing': receipt}


def main(argv: list[str] | None = None) -> int:
    parser = v2_r13_private_issue.parser()
    parser.add_argument('--routing-input', type=Path, required=True)
    parser.add_argument('--routing-ledger', type=Path, required=True)
    parser.add_argument('--routing-approve', required=True)
    parser.add_argument('--strict-central-config', type=Path)
    args = parser.parse_args(argv)
    token = os.environ.pop('GITLAB_TOKEN', '')
    password = os.environ.pop('V2_FREELLMAPI_ADMIN_PASSWORD', '')
    try:
        from scripts import v2_ext_operational_runner
        v2_ext_operational_runner.require_inference_config(args.strict_central_config, 'private-issue')
        row = parse_json(read_private(args.routing_input, v2_ext_routing.MAX_INPUT))
        result = run(args, row, dict(os.environ), token, password, now=int(time.time()))
    except (ValueError, TypeError, OSError, RuntimeError, KeyError, AttributeError, sqlite3.Error):
        print(json.dumps({'status': 'BLOCKED', 'production_ready': False}), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get('status') == 'PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())

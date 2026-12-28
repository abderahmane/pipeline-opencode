"""Explicit local operator CLI. Run from repository root with python -m."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from opencode_pipeline.v2_external_gateway import (
    GATEWAYS,
    PORTS,
    ProbeQuota,
    Route,
    catalog,
    probe,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('gateway', choices=sorted(GATEWAYS))
    parser.add_argument('--provider', required=True)
    parser.add_argument('--model', required=True, help='Expected exact upstream model')
    parser.add_argument('--request-model', help='Exact model ID from gateway catalog')
    parser.add_argument('--port', type=int)
    parser.add_argument('--probe', action='store_true', help='One synthetic inference, never repository code')
    parser.add_argument('--tools', action='store_true', help='Test one synthetic tool declaration; never execute')
    parser.add_argument('--confirm-isolated-free-account', action='store_true',
                        help='Operator confirms isolated free-only upstream, one enabled route, no paid fallback')
    args = parser.parse_args()
    if (args.tools and not args.probe) or (args.probe and not args.confirm_isolated_free_account):
        parser.error('synthetic inference requires --confirm-isolated-free-account')
    os.umask(0o077)
    try:
        model = args.request_model or (args.provider + '/' + args.model if args.gateway == 'omniroute' else args.model)
        route = Route(args.gateway, args.provider, args.model, model,
                      args.port if args.port is not None else PORTS[args.gateway])
        # Never accept a credential via argv, or write it into config or report.
        key = getpass.getpass('Gateway API key: ')
        if args.probe:
            directory = Path.home() / '.opencode-v2-gateway-probes'
            report = probe(route, key, ProbeQuota(directory), operator_confirmed=args.confirm_isolated_free_account,
                           tools=args.tools)
        else:
            report = catalog(route, key)
        print(json.dumps(report, sort_keys=True, indent=2))
        return 0 if report['status'] in {'LISTED', 'SYNTHETIC_PASS'} else 2
    except Exception:
        print('gateway-probe-refused', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

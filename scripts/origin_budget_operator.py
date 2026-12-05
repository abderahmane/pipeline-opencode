"""Explicit host-side budget operations. No automatic migration or refund."""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
from pathlib import Path

from opencode_pipeline.origin_budget import OriginError, RootKey, Store


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('init')
    for action in ('enroll', 'status', 'reset'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--root', nargs=4, required=True, metavar=('FORGE', 'INSTANCE', 'PROJECT', 'IID'))
        if action != 'status':
            cmd.add_argument('--actor', required=True)
        if action == 'enroll':
            cmd.add_argument('--evidence', required=True)
            cmd.add_argument('--attest-zero-history', action='store_true', required=True)
        if action == 'reset':
            cmd.add_argument('--reason', required=True)
            cmd.add_argument('--confirm-reset', action='store_true', required=True)
    args = parser.parse_args()
    store = Store(args.directory)
    try:
        if args.action == 'init':
            store.initialize()
            return 0
        root = RootKey(*args.root[:3], int(args.root[3]))
        if args.action == 'status':
            print(json.dumps({'usage': asdict(store.usage(root)), 'pending': store.pending(root), 'audit': store.audit(root)}, ensure_ascii=False))
        else:
            actor = f'uid:{os.geteuid()}:{args.actor}'
            if args.action == 'enroll':
                store.enroll(root, args.evidence, actor=actor)
            elif args.action == 'reset':
                store.reset(root, actor=actor, reason=args.reason)
        return 0
    except (OriginError, ValueError, OSError):
        print('Opération refusée ; registre non modifié ou initialisation incomplète.')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

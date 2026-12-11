#!/usr/bin/env python3
"""Validate an option-A candidate layout. No process or remote action."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from opencode_pipeline.multi_repo import Worker, validate_layout
from opencode_pipeline.parallel_slots import SlotError


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--execute', action='store_true', help='refusé avant qualification')
    args = parser.parse_args()
    if args.execute:
        parser.error('V2-L13: exécution verrouillée ; recette et admission réelle non qualifiées')
    try:
        with args.manifest.open('rb') as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError('manifest trop grand')
        data = json.loads(raw)
        workers = tuple(Worker(row['repo'], Path(row['data']), Path(row['state']), Path(row['cache']),
                               row['agent_endpoint'], row['network'], row['cgroup']) for row in data['workers'])
        validate_layout(workers, Path(data['registry']))
    except (OSError, ValueError, TypeError, KeyError, SlotError):
        parser.error('manifest ou isolation statique invalide')
    print(json.dumps({'schema': 'v2-l13-layout/v1', 'workers': len(workers),
                      'static_layout_valid': True, 'production_ready': False, 'decision': 'no-go'}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

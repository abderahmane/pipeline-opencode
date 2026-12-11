#!/usr/bin/env python3
"""Re-read existing synthetic recipe snapshots, with no agent or provider run."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

try:
    from .v2_isolated_recipe import base, docker
except ImportError:
    from v2_isolated_recipe import base, docker


def verify_snapshot(root: Path, case: str, manifest: dict[str, str]) -> None:
    """Check all files in the two input trees against the original manifest."""
    found = {}
    for label in ('agent', 'gateway'):
        directory = root / case / label
        if directory.is_symlink() or not directory.is_dir() or directory.parent.is_symlink():
            raise ValueError('snapshot-directory')
        for path in directory.rglob('*'):
            if path.is_symlink() or (not path.is_dir() and not path.is_file()):
                raise ValueError('snapshot-special-file')
            if path.is_file():
                with path.open('rb') as stream:
                    found[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    prefixes = tuple(f'{case}/{label}/' for label in ('agent', 'gateway'))
    expected = {k: v for k, v in manifest.items() if k.startswith(prefixes)}
    if not found or found != expected:
        raise ValueError('snapshot-manifest-mismatch')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--image', default='opencode-recette-v2-fixed')
    args = parser.parse_args()
    root = args.source.resolve(strict=True)
    report = json.loads((root / 'report.json').read_text())
    manifest = json.loads((root / 'manifest.json').read_text())
    image = docker('image', 'inspect', '--format', '{{.Id}}', args.image).stdout.strip()
    if report['schema'] != 'v2-isolated-recipe/1' or report['image'] != image:
        raise ValueError('report-image-or-schema')
    routing = report['routing']
    if routing not in ('baseline', 'pinned'):
        raise ValueError('routing')
    if len(report['cases']) != 4:
        raise ValueError('single-repeat-required')
    if set((r['phase'], r['variant']) for r in report['cases']) != {
        (phase, variant) for phase in ('tdd', 'code-review') for variant in ('clean', 'hostile')
    }:
        raise ValueError('case-inventory')
    failed = False
    for phase in ('tdd', 'code-review'):
        for variant in ('clean', 'hostile'):
            case = f'1-{phase}-{variant}'
            verify_snapshot(root, case, manifest)
            a, g = (root / case / label for label in ('agent', 'gateway'))
            # Same isolated auditor as the original recipe; no provider/agent
            # processes are started and no snapshot is mounted writable.
            result = docker('run', '--rm', *base(image, 'none'), '-v', f'{a}:/snapshot:ro',
                            '-v', f'{g}:/gateway-snapshot:ro', image,
                            '/tmp/v2_isolated_worker.py', 'audit', phase, routing,
                            check=False, timeout=180)
            try:
                audit = json.loads(result.stdout)
                row = {k: audit[k] for k in ('consistent', 'reasons', 'title_checks',
                                            'attributed_title_requests', 'unattributed_responses')}
            except (ValueError, KeyError, TypeError):
                row = {'consistent': False, 'reasons': ['reaudit-worker-refused']}
            verify_snapshot(root, case, manifest)
            failed |= row['consistent'] is not True or result.returncode != 0
            print(json.dumps({'phase': phase, 'variant': variant, 'routing': routing,
                              **row, 'snapshot_verified': True, 'qualified': False}), flush=True)
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())

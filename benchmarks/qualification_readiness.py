"""Lot 16 inventory only. No report produced here can authorize a release."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess

from benchmarks.integration_readiness import artifact, MAX_SOURCE

COMMON = ('pa-source', 'n8n-exports', 'contracts', 'policy', 'v1-image-identity',
          'v1-lockfile', 'full-suite', 'e2e-recipe', 'security-canaries',
          'budget-reconciliation', 'dependency-recipe', 'parallel-audit-benchmark',
          'inter-repo-isolation', 'rollback-rehearsal', 'human-decision')
V2 = ('v2-lockfile', 'v2-image-identity', 'v2-runtime-recipe', 'v2-event-fixtures',
      'v2-ecc-parity', 'v1-v2-benchmark')


def inventory(repo: Path, runtime: str, inputs: dict[str, Path]):
    if runtime not in ('v1', 'v2'):
        raise ValueError('unknown candidate runtime')
    required = COMMON + (V2 if runtime == 'v2' else ())
    if not set(inputs) <= set(required):
        raise ValueError('unknown evidence category')
    # Operator-selected local repository; git only reads identity/status.
    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], check=True,
                              capture_output=True, timeout=30).stdout
    revision = git('rev-parse', '--verify', 'HEAD').decode('ascii').strip()
    clean = not git('status', '--porcelain', '--untracked-files=normal')
    rows = []
    for kind in required:
        if kind not in inputs:
            rows.append({'kind': kind, 'state': 'missing'})
        else:
            rows.append({**artifact(inputs[kind], MAX_SOURCE, kind), 'state': 'unverified'})
    # A copied artifact or self-asserted report never satisfies a criterion.
    return {'schema': 1, 'mode': 'qualification-inventory-only', 'runtime': runtime,
            'revision': revision, 'clean_worktree': clean, 'evidence': rows,
            'missing': [row['kind'] for row in rows if row['state'] == 'missing'],
            'decision': 'no-go', 'production_ready': False,
            'reason': 'Evidence provenance, contents, acceptance and rollback require independent review.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--runtime', choices=('v1', 'v2'), required=True)
    parser.add_argument('--evidence', nargs=2, action='append', default=[], metavar=('KIND', 'PATH'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    inputs = {kind: Path(path) for kind, path in args.evidence}
    if len(inputs) != len(args.evidence):
        parser.error('duplicate evidence category')
    report = inventory(args.repo, args.runtime, inputs)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.write('\n')


if __name__ == '__main__':
    main()

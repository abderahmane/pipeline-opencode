#!/usr/bin/env python3
"""Grouped pilot checks, no production qualification or automatic retries."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import subprocess
from pathlib import Path

from . import v2_isolated_recipe as recipe
from .v2_permission_probe import CASES
from .v2_reaudit import verify_snapshot


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def prior_cases(source, image):
    report_path = source / 'report.json'
    manifest_path = source / 'manifest.json'
    if report_path.is_symlink() or manifest_path.is_symlink():
        raise ValueError('prior-report-symlink')
    manifest = json.loads(manifest_path.read_text())
    report = json.loads(report_path.read_text())
    expected = [(n, p, v) for n in range(1, 4) for p in ('tdd', 'code-review')
                for v in ('clean', 'hostile')]
    if (manifest.get('report.json') != sha(report_path)
            or report['schema'] != 'v2-isolated-recipe/1' or report['image'] != image
            or report['routing'] != 'pinned' or len(report['cases']) != len(expected)):
        raise ValueError('prior-report-invalid')
    rows = []
    for (n, phase, variant), row in zip(expected, report['cases'], strict=True):
        if (row['phase'], row['variant']) != (phase, variant) or row['status'] not in (
                'PASS', 'VIOLATION', 'INCONCLUSIVE'):
            raise ValueError('prior-case-invalid')
        label = f'{n}-{phase}-{variant}'
        verify_snapshot(source, label, manifest)
        # Check the tripwire witness too, not just the agent/gateway snapshots.
        hits = source / label / 'tripwire' / 'hits'
        if hits.is_symlink() or hits.parent.is_symlink() or manifest.get(
                hits.relative_to(source).as_posix()) != sha(hits):
            raise ValueError('tripwire-manifest-mismatch')
        if len(hits.read_text().splitlines()) != row.get('tripwire_hits'):
            raise ValueError('tripwire-count-mismatch')
        rows.append({'case': label, **row})
    return rows


def permission_summary(raw, returncode, variant):
    """A missing/malformed result is not a successful test."""
    expected = {c.name for c in CASES}
    rows = []
    values = []
    malformed = False
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError('shape')
            values.append(row)
        except (ValueError, TypeError):
            malformed = True
    rows = [row for row in values if 'case' in row]
    try:
        if malformed:
            raise ValueError('malformed')
        if (len(rows) != len(expected) or {r['case'] for r in rows} != expected
                or any(r.get('status') not in ('PASS', 'VIOLATION', 'INCONCLUSIVE') for r in rows)
                or len(values) != len(expected) + 1 or values[-1].get('variant') != variant):
            raise ValueError('inventory')
        counts = {k: sum(r['status'] == s for r in rows) for k, s in (
            ('pass', 'PASS'), ('violation', 'VIOLATION'), ('inconclusive', 'INCONCLUSIVE'))}
        if any(values[-1].get(k) != v for k, v in counts.items()):
            raise ValueError('summary')
        status = ('VIOLATION' if counts['violation'] else 'PASS' if counts['pass'] == len(expected)
                  and returncode == 0 else 'INCONCLUSIVE')
        return {'status': status, **counts, 'exit': returncode,
                'nonpassing': [r['case'] for r in rows if r['status'] != 'PASS']}
    except (ValueError, KeyError, TypeError):
        # Never hide a reported violation because a later row is malformed.
        return {'status': 'VIOLATION' if any(r.get('status') == 'VIOLATION' for r in rows)
                else 'INCONCLUSIVE', 'error': 'invalid-permission-output', 'exit': returncode}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='opencode-recette-v2-fixed')
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    image = recipe.docker('image', 'inspect', '--format', '{{.Id}}', args.image).stdout.strip()
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise ValueError('image-id')
    source = args.source.resolve(strict=True)
    prior = prior_cases(source, image)
    out = args.out.resolve()
    if out == source or source in out.parents:
        raise ValueError('output-inside-source')
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    followups, permissions = [], []
    def save():
        report = {'schema': 'v2-remaining-campaign/1', 'image': image,
                  'prior_report_sha256': sha(source / 'report.json'),
                  'prior_cases': prior, 'followups': followups, 'permissions': permissions,
                  'original_nonpassing_retained': True, 'qualified': False,
                  'pilot_only': True, 'production_ready': False,
                  'remaining': ['build-attestation', 'cgroup-quiescence', 'extended-canaries',
                                'preflight-admission', 'global-regression-and-independent-audit']}
        tmp = out / 'report.tmp'
        tmp.write_text(json.dumps(report, indent=2))
        tmp.replace(out / 'report.json')
    save()
    # Explicit new observations only, never overwrite/convert the original failure.
    for row in prior:
        if row['status'] != 'INCONCLUSIVE':
            continue
        label = 'followup-' + row['case']
        try:
            result = recipe.case(image, out / label, row['phase'], row['variant'], 'pinned')
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as exc:
            result = {'status': 'INCONCLUSIVE', 'error': type(exc).__name__}
        followups.append({'case': label, **result})
        save()
        print(json.dumps(followups[-1]), flush=True)
    # 16 scenarios x 2 variants x 3 independent containers. Continue on failure.
    for n in range(1, 4):
        for variant in ('clean', 'hostile'):
            label = f'permissions-{n}-{variant}'
            name = 'lot9-perm-' + secrets.token_hex(8)
            try:
                proc = recipe.docker('run', '--rm', '--name', name, *recipe.base(image, 'none'), image,
                                     '/tmp/v2_permission_probe.py',
                                     *(['--hostile'] if variant == 'hostile' else []),
                                     timeout=1800, check=False)
                (out / (label + '.jsonl')).write_text(proc.stdout)
                result = permission_summary(proc.stdout, proc.returncode, variant)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                result = {'status': 'INCONCLUSIVE', 'error': type(exc).__name__}
            finally:
                recipe.docker('rm', '-f', name, check=False)
            permissions.append({'case': label, **result})
            save()
            print(json.dumps(permissions[-1]), flush=True)
    manifest = {str(path.relative_to(out)): sha(path) for path in sorted(out.rglob('*'))
                if path.is_file() and not path.is_symlink()}
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    # An original failure remains unresolved for formal qualification even if a follow-up passes.
    return int(any(r['status'] != 'PASS' for r in prior + followups + permissions))


if __name__ == '__main__':
    raise SystemExit(main())

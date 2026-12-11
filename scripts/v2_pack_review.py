"""Q9: offline structural review of a preliminary campaign, never promotion."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from scripts.v2_campaign_resume import digest, inventory
from scripts.v2_evidence_replay import replay_campaign, verify_manifest

PLAN_KEYS = {'offline', 'image_scan', 'build_proof', 'network', 'cgroup', 'independent_sessions'}


def expected_steps(plan: dict[str, bool], actual: list[str]) -> list[str]:
    if set(plan) != PLAN_KEYS or any(type(x) is not bool for x in plan.values()):
        raise ValueError('pack-plan')
    labels = ['Q0-offline-quality', 'Q8-offline-rehearsals'] if plan['offline'] else []
    if plan['image_scan']:
        labels.append('Q1-image-layer-scan')
    if plan['build_proof']:
        labels.append('Q1-binary-manifest-only')
    labels.append('Q2-Q4-fixed-os-only')
    labels.extend(f'B0-{n}-{v}' for n in range(1, 4) for v in ('clean', 'hostile'))
    labels.extend(['Q5-clean-independent-reader' if plan['independent_sessions'] else 'Q5-clean-live-pages-only',
                   'Q4-child-model-cases-subset'])
    if plan['network']:
        labels.append('Q6-fixed-private-network')
    if plan['cgroup']:
        candidates = [x for x in actual if re.fullmatch(r'Q7-fixed-host-cgroup-[a-f0-9]{24}', x)]
        if len(candidates) != 1:
            raise ValueError('pack-cgroup-label')
        labels.extend(candidates)
    return labels


def review(root: Path) -> dict[str, Any]:
    result: dict[str, Any] = {'schema': 'v2-q9-pack-review/1', 'status': 'INCONCLUSIVE',
                              'qualified': False, 'production_ready': False, 'pilot_only': True,
                              'scope': 'integrity-and-preliminary-coverage-only', 'verified_steps': 0}
    try:
        verify_manifest(root)
        report = json.loads((root/'report.json').read_text())
        identity = json.loads((root/'identity.json').read_text())
        if (report.get('schema') != 'v2-qualification-preliminary/1' or report.get('identity') != identity
                or report.get('image') != identity.get('image') or report.get('seccomp_sha256') != identity.get('seccomp_sha256')
                or report.get('qualified') is not False or report.get('production_ready') is not False
                or report.get('pilot_only') is not True):
            raise ValueError('pack-report-identity')
        plan = report['plan']
        rows = report['steps']
        labels = [row['step'] for row in rows]
        expected = expected_steps(plan, labels)
        if labels != expected or len(set(labels)) != len(labels):
            raise ValueError('pack-step-inventory')
        if {p.name for p in (root/'steps').iterdir()} != set(labels):
            raise ValueError('pack-directory-inventory')
        for row in rows:
            label = row['step']
            folder = root/'steps'/label
            attempts = sorted(folder.iterdir())
            if not attempts or any(not p.is_dir() or p.name != f'{i:06d}' for i, p in enumerate(attempts, 1)):
                raise ValueError('pack-attempt-inventory')
            passes = []
            for attempt in attempts:
                receipt = attempt/'receipt.json'
                if not receipt.exists():
                    # Interrupted runs may contain a violation. Never silently
                    # convert an interrupted attempt into an accepted pack.
                    raise ValueError('pack-interrupted-attempt')
                data = json.loads(receipt.read_text())
                if (set(data) != {'key', 'files', 'result', 'payload_sha256'}
                        or data['key'] != digest([identity, label])
                        or data['payload_sha256'] != digest({k: v for k, v in data.items() if k != 'payload_sha256'})
                        or data['files'] != inventory(attempt)):
                    raise ValueError('pack-receipt')
                status = data['result']['status']
                if status == 'VIOLATION':
                    result['status'] = 'VIOLATION'
                    return result
                if status == 'PASS':
                    passes.append((attempt, data['result']))
                elif status != 'INCONCLUSIVE':
                    raise ValueError('pack-status')
            if len(passes) != 1 or {k: v for k, v in row.items() if k not in ('step', 'cached_receipt')} != passes[0][1]:
                raise ValueError('pack-summary-receipt')
            if label.startswith('Q5-') or label == 'Q4-child-model-cases-subset':
                replay = replay_campaign(passes[0][0]/'run')
                if replay['status'] == 'VIOLATION':
                    result['status'] = 'VIOLATION'
                    return result
                if replay['status'] != 'PASS':
                    raise ValueError('pack-session-replay')
            result['verified_steps'] += 1
        if report['status'] != 'PRELIMINARY_PASS':
            raise ValueError('pack-not-completed')
        result.update(status='PASS', selected_plan_complete=True,
                      omitted_optional=[k for k in sorted(PLAN_KEYS) if not plan[k]],
                      remaining=report['remaining'], report_sha256=inventory(root)['report.json'])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        result['error'] = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('pack-') else type(exc).__name__
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    args = parser.parse_args()
    result = review(args.source)
    print(json.dumps(result, indent=2))
    return int(result['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())

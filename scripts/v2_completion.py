"""Explicit completion inventory. Never turns preliminary evidence into a GO."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

from scripts.v2_boundary_probes import network_verdict
from scripts.v2_build_proof import validate as build_valid
from scripts.v2_offline_qualification import PINNED, junit_counts
from scripts.v2_pack_review import PLAN_KEYS, review

BLOCKERS = {
    'Q0': 'Locked Ruff/mypy and full suite on frozen source, no unexplained failures',
    'Q1': 'Real build manifest and full image scan, sensitive-name review',
    'Q2': 'Native Linux container attestation and positive kernel controls',
    'Q3': 'Historical negative controls reproduced on actual runtime',
    'Q4': 'Full hostile matrix including parent, dynamic race and output effects',
    'Q5': 'Real independent session acquisition and runtime failure outcomes',
    'Q6': 'External DNS and non-TCP egress boundary, not only private TCP',
    'Q7': 'Actual runtime crash, cancellation and authoritative budget recovery',
    'Q8': 'Operational parity, audits, PA/n8n, host controller, budget and costs',
    'Q9': 'Independent review of real evidence, V1 diff and written decision',
}


def full_plan_missing(plan: dict[str, Any]) -> list[str]:
    return sorted(k for k in PLAN_KEYS if plan.get(k) is not True)


def verify_quality(path: Path, source_sha: str) -> bool:
    try:
        report = json.loads((path/'report.json').read_text())
        rows = report['checks']
        if set(rows) != {'ruff', 'mypy', 'pytest'}:
            return False
        for tool, version in PINNED.items():
            row = rows[tool]
            if (row.get('version') != version or row.get('required_version') != version
                    or row.get('status') != 'PASS' or type(row.get('exit')) is not int or row['exit'] != 0
                    or not (path/(tool+'.log')).is_file()):
                return False
        observed = junit_counts(path/'pytest.xml', events=path/'pytest-events.json', log=path/'pytest.log')
        return (report.get('schema') == 'v2-offline-q0/1' and report.get('status') == 'PASS'
                and report.get('source_before') == report.get('source_after') == source_sha
                and report.get('source_unchanged') is True and report.get('environment_failures_waived') is False
                and rows['pytest'].get('counts') == observed and observed['passed'] > 0
                and observed['event_exit'] == 0 and observed['event_reconciled'] is True
                and observed['failed'] == observed['errors'] == 0 and rows['pytest'].get('exit') == 0
                and rows['pytest'].get('status') == 'PASS')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ParseError):
        return False


def pass_attempt(root: Path, label: str) -> Path:
    found = [p for p in (root/'steps'/label).iterdir()
             if json.loads((p/'receipt.json').read_text())['result']['status'] == 'PASS']
    if len(found) != 1:
        raise ValueError('completion-attempt')
    return found[0]


def inspect_available(root: Path) -> dict[str, Any]:
    try:
        report = json.loads((root/'report.json').read_text())
        missing = full_plan_missing(report['plan'])
        if missing:
            return {'status': 'INCONCLUSIVE', 'missing_probes': missing}
        q0 = pass_attempt(root, 'Q0-offline-quality')/'run'
        q1 = json.loads((pass_attempt(root, 'Q1-binary-manifest-only')/'report.json').read_text())
        q8 = pass_attempt(root, 'Q8-offline-rehearsals')/'run'
        faults = json.loads((q8/'Q5-Q7-local-faults'/'report.json').read_text())
        from scripts.v2_fault_rehearsal import MODES

        network = json.loads((pass_attempt(root, 'Q6-fixed-private-network')/'report.json').read_text())
        cases = faults['cases']
        expected = [(mode, phase) for phase in ('tdd', 'code-review') for mode in MODES] + [('local-process-crash', None)]
        checks = {
            'Q0_junit_and_tools': verify_quality(q0, report['identity']['source_sha256']),
            'Q1_build_manifest': q1.get('image') == report['image'] and build_valid(q1.get('observation')),
            'Q6_private_tcp_udp': (network.get('schema') == 'v2-private-network-pair/1'
                and network.get('status') == 'PASS' and all(network[k].get('protocol') == k
                    and network[k].get('status') == 'PASS' and not network[k].get('cleanup_failed')
                    and network_verdict(network[k]['positive'], network[k]['negative'],
                                        network[k]['witness_ip'], network[k]['witness_hits']) == 'PASS'
                    for k in ('tcp', 'udp'))),
            'Q5_Q7_local_fault_inventory': (faults.get('status') == 'PASS'
                and [(r['case'], r.get('phase')) for r in cases] == expected
                and all(r.get('status') == 'PASS' and r.get('checks')
                        and all(v is True for v in r['checks'].values()) for r in cases)),
        }
        return {'status': 'PASS' if all(checks.values()) else 'INCONCLUSIVE', 'checks': checks,
                'scope': 'selected-available-probes-only'}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ParseError):
        return {'status': 'INCONCLUSIVE', 'reason': 'missing-or-invalid-local-proof'}


def completion(root: Path) -> dict[str, Any]:
    integrity = review(root)
    # A preliminary pack is deliberately not a full qualification proof.
    return {'schema': 'v2-completion-inventory/1', 'status': 'NO-GO',
            'qualified': False, 'production_ready': False, 'pilot_only': True,
            'preliminary_integrity': integrity,
            'available_probes': inspect_available(root) if integrity['status'] == 'PASS' else {'status': 'INCONCLUSIVE'},
            'blocking_requirements': BLOCKERS,
            'note': 'No full Q0-Q9 attestation format implemented; independent review required.'}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(completion(args.source), indent=2))
    return 1


if __name__ == '__main__':
    raise SystemExit(main())

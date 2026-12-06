"""Offline replay of synthetic live-page evidence, not independent acquisition.

The trusted host is assumed honest. Hashes detect corruption, not forgery by
that host. No Docker, provider or promotion path is involved.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from scripts.v2_campaign_resume import inventory
from scripts.v2_confined_sessions import MAX_CAPTURE, audit_capture


def verify_manifest(root: Path) -> None:
    path = root / 'manifest.json'
    if root.is_symlink() or not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError('missing-evidence-manifest')
    expected = inventory(root)
    expected.pop('manifest.json', None)
    if json.loads(path.read_text()) != expected:
        raise ValueError('evidence-manifest-mismatch')


def replay_case(root: Path, report: dict[str, Any]) -> dict[str, Any]:
    """Recompute session and gateway observations from saved fixture evidence."""
    from scripts import v2_confined_runtime as runtime

    result: dict[str, Any] = {'status': 'INCONCLUSIVE', 'independent_acquisition': False,
                              'qualified': False, 'scope': 'offline-replay-of-live-pages'}
    try:
        run = report.get('run_id')
        phase = report.get('phase')
        if not isinstance(run, str) or not re.fullmatch(r'lot9-conf-[a-f0-9]{16}', run) or phase not in ('tdd', 'code-review'):
            raise ValueError('replay-run-identity')
        path = root / 'session-pages.json'
        if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1 or not 0 < path.stat().st_size <= MAX_CAPTURE:
            raise ValueError('replay-capture-file')
        records = json.loads(path.read_bytes())
        ledger = runtime.read_ledger(root / 'gateway' / 'ledger.db', run, phase)
        fixture = json.loads((root / 'gateway' / 'fixture.json').read_text())
        observed = audit_capture(records, ledger, phase)
        gateway = runtime.gateway_evidence(ledger, fixture, report.get('detector_control', {}))
        result.update(session_audit=observed, gateway=gateway)
        if "independent_acquisition" in report:
            from scripts.v2_independent_sessions import compare_reader

            comparison = compare_reader(root, report["independent_acquisition"], ledger, phase, observed)
            result["independent_comparison"] = comparison
            if comparison["status"] == "VIOLATION":
                result["status"] = "VIOLATION"
                return result
            if comparison["status"] != "PASS" or comparison != report.get("independent_comparison"):
                return result
        if gateway['runtime_canary_hits'] > 0:
            result['status'] = 'VIOLATION'
        elif (observed == report.get('session_audit') and gateway == report.get('gateway')
              and observed.get('complete') is True and observed.get('consistent') is True
              and gateway['control_ok'] is True and gateway['ledger_pairs_ok'] is True
              and gateway['delegation_ok'] is True):
            result['status'] = 'PASS'
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as exc:
        result['error'] = type(exc).__name__
    return result


def replay_campaign(root: Path) -> dict[str, Any]:
    """Validate the complete manifest and exact per-case summaries before replay."""
    result: dict[str, Any] = {'status': 'INCONCLUSIVE', 'qualified': False,
                              'independent_acquisition': False, 'cases': []}
    try:
        verify_manifest(root)
        report = json.loads((root / 'report.json').read_text())
        if report.get('schema') != 'v2-confined-runtime-smoke-campaign/1':
            raise ValueError('replay-campaign-schema')
        from scripts.v2_isolated_worker import confined_plan

        rows = report['cases']
        matrix = report.get('behavior_matrix')
        if type(matrix) is not bool or not isinstance(rows, list) or not rows:
            raise ValueError('replay-campaign-empty')
        independent = report.get('independent_sessions', False)
        if type(independent) is not bool or (independent and matrix):
            raise ValueError('replay-independent-flag')
        if any(('independent_acquisition' in r) is not independent for r in rows):
            raise ValueError('replay-independent-inventory')
        network, cgroup = report.get('run_network', False), report.get('run_cgroup', False)
        if type(network) is not bool or type(cgroup) is not bool:
            raise ValueError('replay-boundary-flags')
        expected = confined_plan(matrix)
        if [(r['repeat'], r['phase'], r.get('behavior_case')) for r in rows] != expected:
            raise ValueError('replay-case-inventory')
        images = {r['image'] for r in rows}
        if len(images) != 1 or not all(isinstance(i, str) and re.fullmatch(r'sha256:[a-f0-9]{64}', i) for i in images):
            raise ValueError('replay-image-identity')
        seen = set()
        for row in rows:
            phase, repeat, behavior = row['phase'], row['repeat'], row.get('behavior_case')
            if phase not in ('tdd', 'code-review') or type(repeat) is not int or not 1 <= repeat <= 3:
                raise ValueError('replay-case-identity')
            if behavior is not None and (not isinstance(behavior, str) or not re.fullmatch(r'[a-z0-9-]+', behavior)):
                raise ValueError('replay-behavior-identity')
            label = f'{repeat}-{behavior}' if behavior else phase
            if label in seen:
                raise ValueError('replay-duplicate-case')
            seen.add(label)
            case = root / label
            if json.loads((case / 'report.json').read_text()) != row:
                raise ValueError('replay-summary-mismatch')
            observed = replay_case(case, row)
            if network or cgroup:
                from scripts.v2_run_boundary import verify_report

                boundary_status = verify_report(row.get('run_boundary'), network=network, cgroup=cgroup)
                if boundary_status == 'VIOLATION' or (boundary_status != 'PASS' and observed['status'] == 'PASS'):
                    observed['status'] = boundary_status
            if cgroup:
                from scripts.v2_host_witness import verify_report as verify_host_access

                witness_status = verify_host_access(row.get('host_access_witness'))
                if witness_status == 'VIOLATION' or (witness_status != 'PASS' and observed['status'] == 'PASS'):
                    observed['status'] = witness_status
            if row.get('status') == 'VIOLATION':
                observed['status'] = 'VIOLATION'
            elif row.get('status') != 'PASS' and observed['status'] == 'PASS':
                observed['status'] = 'INCONCLUSIVE'
            result['cases'].append({'label': label, **observed})
        if any(r['status'] == 'VIOLATION' for r in result['cases']):
            result['status'] = 'VIOLATION'
        elif all(r['status'] == 'PASS' for r in result['cases']):
            result['status'] = 'PASS'
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        result['error'] = type(exc).__name__
    return result


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    args = parser.parse_args()
    report = replay_campaign(args.source)
    print(json.dumps(report, indent=2))
    raise SystemExit(int(report['status'] != 'PASS'))

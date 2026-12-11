#!/usr/bin/env python3
"""Q0 and Q8 offline qualification evidence; never authorizes V2 or promotion.

Run only in a reviewed source checkout, with local dependencies already installed.
The fixture rehearsals are not parity measurements or production integration.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from benchmarks import (
    audit_parallel_dry_run as audit,
)
from benchmarks import (
    cost_readiness,
    integration_readiness,
    qualification_readiness,
)
from benchmarks import (
    parity_dry_run as parity,
)
from opencode_pipeline.git_ops import UnsafeGitConfig
from scripts.safe_git import GitUnavailable
from scripts.v2_campaign_resume import inventory, write_json
from scripts.v2_fault_rehearsal import rehearsal as fault_rehearsal
from scripts.v2_integration_rehearsal import rehearsal

ROOT = Path(__file__).resolve().parents[1]
PINNED = {'ruff': '0.16.10', 'mypy': '1.11.2'}
CREDENTIALS = ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'OPENROUTER_API_KEY',
               'OMNIROUTE_API_KEY', 'PIPELINE_V2_GATEWAY_TOKEN', 'DOCKER_HOST', 'DOCKER_CONTEXT')


def junit_counts(path: Path, *, events: Path | None = None, log: Path | None = None) -> dict[str, Any]:
    """A malformed, missing or empty result cannot become a successful suite."""
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 32 * 1024 * 1024:
        raise ValueError('junit-file')
    raw = path.read_bytes()
    if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise ValueError('junit-dtd')
    root = ET.fromstring(raw)
    if root.tag not in ('testsuite', 'testsuites'):
        raise ValueError('junit-root')
    suites = [root] if root.tag == 'testsuite' else list(root)
    rows = list(root.iter('testcase'))
    if not suites or any(s.tag != 'testsuite' for s in suites) or not rows:
        raise ValueError('junit-empty')
    counts = dict.fromkeys(('passed', 'failed', 'errors', 'skipped'), 0)
    failing: list[str] = []
    seen: set[tuple[str, str]] = set()
    outcomes: dict[tuple[str, str], str] = {}
    for row in rows:
        identity = (row.get("classname", ""), row.get("name", ""))
        if not identity[1] or identity in seen:
            raise ValueError("junit-test-identity")
        seen.add(identity)
        bad = [key for key in ('failure', 'error', 'skipped') if row.find(key) is not None]
        if len(bad) > 1:
            raise ValueError('junit-ambiguous')
        status = {'failure': 'failed', 'error': 'errors', 'skipped': 'skipped'}.get(bad[0], 'passed') if bad else 'passed'
        outcomes[identity] = status
        counts[status] += 1
        if status in ('failed', 'errors'):
            failing.append(f'{row.get("classname", "")}::{row.get("name", "")}')
    reported = {k: sum(int(s.attrib[k]) for s in suites) for k in ('tests', 'failures', 'errors', 'skipped')}
    expected = {'tests': len(rows), 'failures': counts['failed'], 'errors': counts['errors'], 'skipped': counts['skipped']}
    result = {**counts, 'total': len(rows), 'failing': sorted(failing),
              'sha256': hashlib.sha256(raw).hexdigest()}
    if events is None:
        if reported != expected:
            raise ValueError('junit-counts')
        return result
    # Do not trust the aggregate XML counter. Require a complete independent
    # observation of collection and phase outcomes, matched to every XML row.
    from scripts.v2_pytest_reconcile import reconcile, terminal_counts

    observation = reconcile(events, outcomes)
    if any(reported[k] != expected[k] for k in ('failures', 'errors', 'skipped')):
        raise ValueError('junit-counts')
    # With explicit subtest evidence, only the exact observed surplus is valid.
    if 'event_subtests' in observation and reported['tests'] != len(rows) + observation['event_subtests']:
        raise ValueError('junit-subtest-counts')
    if reported['tests'] < len(rows):
        raise ValueError('junit-counts')
    if reported['tests'] != len(rows):
        if log is None:
            raise ValueError('junit-terminal-file')
        observation['terminal_sha256'] = terminal_counts(log, counts, subtests=observation.get('event_subtests'))
    return {**result, 'junit_reported_total': reported['tests'],
            'junit_total_matches': reported['tests'] == len(rows), **observation}


def run_module(module: str, args: list[str], log: Path, timeout: int) -> dict[str, Any]:
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if k in os.environ}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    # Keep pytest-asyncio if installed, since the existing suite uses it.
    if module == 'pytest':
        try:
            importlib.metadata.version('pytest-asyncio')
        except importlib.metadata.PackageNotFoundError:
            pass
        else:
            args = ['-p', 'pytest_asyncio.plugin', *args]
    try:
        with log.open('xb') as stream:
            proc = subprocess.run([sys.executable, '-m', module, *args], cwd=ROOT, env=env,
                                  stdout=stream, stderr=subprocess.STDOUT, timeout=timeout, check=False)
        return {'exit': proc.returncode, 'status': 'PASS' if proc.returncode == 0 else 'INCONCLUSIVE'}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'status': 'INCONCLUSIVE', 'error': type(exc).__name__}


def quality(out: Path, *, static_only: bool = False) -> dict[str, Any]:
    out.mkdir(mode=0o700)
    source_before = qualification_readiness.content_manifest(ROOT)
    checks: dict[str, Any] = {}
    for tool, expected in PINNED.items():
        try:
            observed = importlib.metadata.version(tool)
        except importlib.metadata.PackageNotFoundError:
            observed = None
        row: dict[str, Any] = {'required_version': expected, 'version': observed, 'status': 'INCONCLUSIVE'}
        if observed == expected:
            args = ['check', '.', '--no-cache'] if tool == 'ruff' else ['--no-incremental']
            row.update(run_module(tool, args, out / (tool + '.log'), 600))
        else:
            row['reason'] = 'missing-or-not-locked-version'
        checks[tool] = row
    if static_only:
        tests: dict[str, Any] = {'status': 'INCONCLUSIVE', 'reason': 'static-only-not-executed'}
    else:
        xml = out / 'pytest.xml'
        events = out / 'pytest-events.json'
        tests = run_module('pytest', ['-q', '--tb=short', '-p', 'scripts.v2_pytest_events',
                                     '--v2-events=' + str(events), '--junitxml=' + str(xml)],
                           out / 'pytest.log', 3600)
        try:
            result = junit_counts(xml, events=events, log=out/'pytest.log')
            tests['counts'] = result
            if tests.get('exit') != 0 or result['event_exit'] != tests.get('exit') or result['failed'] or result['errors'] or result['passed'] == 0:
                tests['status'] = 'INCONCLUSIVE'
        except (ValueError, KeyError, TypeError, OSError, ET.ParseError) as exc:
            # Preserve the rejection reason. Never treat inconsistent XML as a pass.
            tests['status'] = 'INCONCLUSIVE'
            tests['junit_error'] = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('junit-') else type(exc).__name__
    checks['pytest'] = tests
    source_after = qualification_readiness.content_manifest(ROOT)
    report = {'schema': 'v2-offline-q0/1', 'checks': checks,
              'source_before': source_before, 'source_after': source_after,
              'source_unchanged': source_before == source_after,
              'execution_platform': sys.platform, 'static_only': static_only,
              'status': 'PASS' if source_before == source_after and all(
        row['status'] == 'PASS' for row in checks.values()) else 'INCONCLUSIVE',
        'environment_failures_waived': False, 'qualified': False, 'production_ready': False}
    write_json(out / 'report.json', report)
    return report


def integrations(out: Path) -> dict[str, Any]:
    out.mkdir(mode=0o700)
    corpus = json.loads((ROOT / 'benchmarks/synthetic_corpus.json').read_text())
    plan = parity.plan(corpus, 42, 5)
    rows = parity.rehearsal(plan, corpus)
    result = parity.report(plan, corpus, rows)
    write_json(out / 'L10-parity.json', {'manifest': plan, 'results': rows, 'report': result})
    audits = []
    for slots in (1, 2, 3):
        ledger = audit.RootLedger(out / f'L11-{slots}.db', f'synthetic/root/{slots}', audit.Limits(3, 9, 2, 3))
        audits.append(audit.rehearse(ledger, f'batch-{slots}', b'synthetic fixture', slots))
    write_json(out / 'L11-audits.json', audits)
    integration = integration_readiness.report(ROOT)
    write_json(out / 'L12-L13-inventory.json', integration)
    costs = cost_readiness.load(ROOT / 'benchmarks/synthetic_cost_export.json')
    if not isinstance(costs, dict):
        raise ValueError('fixture-cost-schema')
    cost = cost_readiness.reconcile(costs)
    write_json(out / 'L14-cost.json', cost)
    cross = rehearsal(out/'L12-L14-cross-component')
    write_json(out/'L12-L14-cross-component.json', cross)
    faults = fault_rehearsal(out/'Q5-Q7-local-faults')
    final = qualification_readiness.inventory(ROOT, 'v2', {})
    write_json(out / 'L16-inventory.json', final)
    ok = (result['synthetic'] is True and result['production_ready'] is False
          and all(a['status'] == 'ok' and a['runtime_executed'] is False and a['ledger']['active_slots'] == 0 for a in audits)
          and integration['v2_l13']['concurrency_enabled'] is False
          and cost['financial_conclusion'] == 'not_conclusive' and final['decision'] == 'no-go'
          and cross['status'] == 'PASS' and cross['runtime_executed'] is False
          and faults['status'] == 'PASS')
    report = {'schema': 'v2-offline-q8/1', 'status': 'PASS' if ok else 'INCONCLUSIVE',
              'scope': 'synthetic-fixtures-and-inventories-only', 'qualified': False, 'production_ready': False,
              'parity_runs': len(rows), 'audit_batches': len(audits), 'cross_component': cross['status'],
              'local_faults': faults['status'], 'local_fault_cases': len(faults['cases']),
              'remaining': ['real parity', 'confined parallel audits', 'PA/n8n contract', 'host controller',
                            'authoritative budget and observed costs', 'L15 decision', 'L16 independent qualification']}
    write_json(out / 'report.json', report)
    return report


def integration_result(out: Path) -> dict[str, Any]:
    """Preserve the campaign report if the safe Git inventory refuses a checkout."""
    try:
        return integrations(out)
    except (GitUnavailable, UnsafeGitConfig) as exc:
        report = {'schema': 'v2-offline-q8/1', 'status': 'INCONCLUSIVE',
                  'reason': 'git-inventory-refused', 'error_type': type(exc).__name__,
                  'qualified': False, 'production_ready': False}
        # integrations creates the private output directory before running.
        # Keep any partial evidence; do not bypass the Git policy.
        write_json(out / 'report.json', report)
        return report


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--authorize-synthetic', action='store_true')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--integration-only', action='store_true', help='Q8 rehearsal only; does not satisfy Q0')
    mode.add_argument('--quality-only', action='store_true', help='Q0 only; does not satisfy Q8')
    mode.add_argument('--static-only', action='store_true', help='Ruff and mypy only; does not satisfy Q0 or Q8')
    args = p.parse_args()
    if not args.authorize_synthetic or any(os.getenv(k) for k in CREDENTIALS):
        p.error('explicit synthetic authorization and credential-free context required')
    if not (args.integration_only or args.static_only) and sys.platform != 'linux':
        p.error('full Q0 requires Linux; use --static-only for Ruff and mypy on macOS')
    out = args.out.resolve()
    if out == ROOT or ROOT in out.parents:
        p.error('evidence directory must be outside source tree')
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = qualification_readiness.content_manifest(ROOT)
    q0 = {'status': 'INCONCLUSIVE', 'reason': 'not-requested'} if args.integration_only else quality(out / 'Q0', static_only=args.static_only)
    q8 = ({'status': 'INCONCLUSIVE', 'reason': 'not-requested'}
          if args.quality_only or args.static_only else integration_result(out / 'Q8'))
    unchanged = before == qualification_readiness.content_manifest(ROOT)
    status = 'PASS' if q0['status'] == q8['status'] == 'PASS' and unchanged else 'INCONCLUSIVE'
    report = {'schema': 'v2-offline-campaign/1', 'status': status, 'source_sha256': before,
              'source_unchanged': unchanged, 'Q0': q0, 'Q8': q8, 'qualified': False, 'production_ready': False}
    write_json(out / 'report.json', report)
    write_json(out / 'manifest.json', inventory(out))
    print(json.dumps(report), flush=True)
    return int(status != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())

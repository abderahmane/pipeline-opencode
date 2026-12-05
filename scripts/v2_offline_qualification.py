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
    cost_readiness,
    integration_readiness,
    parity_dry_run as parity,
    qualification_readiness,
)
from scripts.v2_campaign_resume import inventory, write_json

ROOT = Path(__file__).resolve().parents[1]
PINNED = {'ruff': '0.16.10', 'mypy': '1.11.2'}
CREDENTIALS = ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'OPENROUTER_API_KEY',
               'OMNIROUTE_API_KEY', 'PIPELINE_V2_GATEWAY_TOKEN', 'DOCKER_HOST', 'DOCKER_CONTEXT')


def junit_counts(path: Path) -> dict[str, Any]:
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
    for row in rows:
        bad = [key for key in ('failure', 'error', 'skipped') if row.find(key) is not None]
        if len(bad) > 1:
            raise ValueError('junit-ambiguous')
        status = {'failure': 'failed', 'error': 'errors', 'skipped': 'skipped'}.get(bad[0], 'passed') if bad else 'passed'
        counts[status] += 1
        if status in ('failed', 'errors'):
            failing.append(f'{row.get("classname", "")}::{row.get("name", "")}')
    reported = {k: sum(int(s.attrib[k]) for s in suites) for k in ('tests', 'failures', 'errors', 'skipped')}
    if reported != {'tests': len(rows), 'failures': counts['failed'], 'errors': counts['errors'], 'skipped': counts['skipped']}:
        raise ValueError('junit-counts')
    return {**counts, 'total': len(rows), 'failing': sorted(failing),
            'sha256': hashlib.sha256(raw).hexdigest()}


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


def quality(out: Path) -> dict[str, Any]:
    out.mkdir(mode=0o700)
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
    xml = out / 'pytest.xml'
    tests = run_module('pytest', ['-q', '--tb=short', '--junitxml=' + str(xml)], out / 'pytest.log', 3600)
    try:
        result = junit_counts(xml)
        tests['counts'] = result
        if tests.get('exit') != 0 or result['failed'] or result['errors'] or result['passed'] == 0:
            tests['status'] = 'INCONCLUSIVE'
    except (ValueError, KeyError, OSError, ET.ParseError):
        tests['status'] = 'INCONCLUSIVE'
    checks['pytest'] = tests
    report = {'schema': 'v2-offline-q0/1', 'checks': checks, 'status': 'PASS' if all(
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
    final = qualification_readiness.inventory(ROOT, 'v2', {})
    write_json(out / 'L16-inventory.json', final)
    ok = (result['synthetic'] is True and result['production_ready'] is False
          and all(a['status'] == 'ok' and a['runtime_executed'] is False and a['ledger']['active_slots'] == 0 for a in audits)
          and integration['v2_l13']['concurrency_enabled'] is False
          and cost['financial_conclusion'] == 'not_conclusive' and final['decision'] == 'no-go')
    report = {'schema': 'v2-offline-q8/1', 'status': 'PASS' if ok else 'INCONCLUSIVE',
              'scope': 'synthetic-fixtures-and-inventories-only', 'qualified': False, 'production_ready': False,
              'parity_runs': len(rows), 'audit_batches': len(audits),
              'remaining': ['real parity', 'confined parallel audits', 'PA/n8n contract', 'host controller',
                            'authoritative budget and observed costs', 'L15 decision', 'L16 independent qualification']}
    write_json(out / 'report.json', report)
    return report


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--authorize-synthetic', action='store_true')
    p.add_argument('--integration-only', action='store_true', help='Q8 rehearsal only; does not satisfy Q0')
    args = p.parse_args()
    if not args.authorize_synthetic or any(os.getenv(k) for k in CREDENTIALS):
        p.error('explicit synthetic authorization and credential-free context required')
    out = args.out.resolve()
    if out == ROOT or ROOT in out.parents:
        p.error('evidence directory must be outside source tree')
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = qualification_readiness.content_manifest(ROOT)
    q0 = {'status': 'INCONCLUSIVE', 'reason': 'not-requested'} if args.integration_only else quality(out / 'Q0')
    q8 = integrations(out / 'Q8')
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

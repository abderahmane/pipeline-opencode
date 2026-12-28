"""Reconcile actual SQLite rows, not a caller's successful status string."""
from __future__ import annotations

import sqlite3

import pytest

from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
from scripts import v2_r13_private_evidence as evidence


@pytest.fixture
def proof(tmp_path):
    quota = ProbeQuota(tmp_path / 'quota', day=lambda: '2026-12-15')
    phases = []
    for i, child in enumerate(('developer', 'developer', 'developer', 'auditor')):
        roles = {}
        for j, role in enumerate(('orchestrator', child)):
            model = 'openai/gpt-oss-120b' if role == 'auditor' else 'openai/gpt-oss-20b'
            route = Route('freellmapi', 'groq', model, model, 3001, True)
            rid = f'{i*2+j:024x}'
            quota.start_native_run(rid, route, role)
            count = 2 if role == 'orchestrator' else 1
            for _ in range(count):
                slot = quota.reserve(route, native=True, run_id=rid, role=role)
                quota.finish(slot, {'status': 'SYNTHETIC_PASS', 'http': 200, 'usage': {'total_tokens': 3}}, native=True)
            roles[role] = quota.seal_native_run(rid, route, role, count)
        phases.append({'status': 'CANDIDATE_EVIDENCE_PASS', 'accounting': {
            'status': 'CANDIDATE_ACCOUNTING_PASS', 'calls': 3, 'roles': roles}})
    return quota.path, {'status': 'PASS', 'local_candidate': {
        'tdd': {'status': 'RED_GREEN_REFACTOR_OBSERVED', 'author': phases[0], 'refactor': phases[2]},
        'development': phases[1], 'qualification': {'review_reports': [
            {'kind': 'bounded-issue-review', 'proof': phases[3]}]}}}


def test_reconciles_actual_quota_without_claiming_billing(proof):
    path, receipt = proof
    report = evidence.reconcile(receipt, path)
    assert report['local_attempts'] == 12 and report['reported_tokens'] == 36
    assert not any(report[k] for k in ('free_proven', 'upstream_attempts_proven', 'production_ready'))


@pytest.mark.parametrize('change', ['status', 'model', 'tokens', 'missing', 'duplicate'])
def test_refuses_modified_ledger_or_receipt(proof, change):
    path, receipt = proof
    if change == 'duplicate':
        receipt['local_candidate']['development'] = receipt['local_candidate']['tdd']['author']
    else:
        with sqlite3.connect(path) as db:
            if change == 'status':
                db.execute("UPDATE native_runs SET status='OPEN'")
            elif change == 'model':
                db.execute("UPDATE attempts SET model='wrong'")
            elif change == 'tokens':
                db.execute('UPDATE attempts SET tokens=4')
            else:
                db.execute('DELETE FROM attempts')
    with pytest.raises(ValueError, match='private-evidence-'):
        evidence.reconcile(receipt, path)

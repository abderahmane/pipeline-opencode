"""Durable external pilot reservations and independent count reconciliation."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
from opencode_pipeline.v2_external_live import native_transport
from tests.test_v2_external_live import reply, transport

DAY = '2026-12-12'
RUN = 'a' * 24
OTHER = 'b' * 24


def route(model='openai/gpt-oss-20b'):
    return Route('freellmapi', 'groq', model, model, 3001)


def quota(tmp_path):
    return ProbeQuota(tmp_path / 'private', day=lambda: DAY)


def finish(q, slot):
    q.finish(slot, {'status': 'SYNTHETIC_PASS', 'http': 200, 'usage': {'total_tokens': 3}}, native=True)


def test_reopen_and_migrate_without_reset(tmp_path):
    root = tmp_path / 'private'
    root.mkdir(mode=0o700)
    path = root / 'gateway-quota.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE attempts (id TEXT PRIMARY KEY, day TEXT NOT NULL, gateway TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, request_model TEXT NOT NULL, status TEXT NOT NULL, http INTEGER, tokens INTEGER)')
        db.execute('INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?)', ('old', DAY, 'freellmapi', 'groq', 'old-model', 'old-model', 'PENDING', None, None))
    path.chmod(0o600)
    q = quota(tmp_path)
    q.start_native_run(RUN, route(), 'developer')
    finish(q, q.reserve(route(), native=True, run_id=RUN, role='developer'))
    q2 = quota(tmp_path)
    assert q2.summary(route())['attempts'] == 2
    assert q2.summary(route())['by_role'] == {'developer': 1, 'unattributed': 1}
    assert q2.summary(route())['by_model'] == {'old-model': 1, route().model: 1}
    with pytest.raises(ValueError, match='replay'):
        q2.start_native_run(RUN, route(), 'developer')


def test_cross_run_cap_and_failed_attempts(tmp_path):
    q = quota(tmp_path)
    q.start_native_run(RUN, route(), 'developer')
    for _ in range(3):
        q.reserve(route(), native=True, run_id=RUN, role='developer')
    q = quota(tmp_path)
    r = route('openai/gpt-oss-120b')
    q.start_native_run(OTHER, r, 'auditor')
    for _ in range(997):
        finish(q, q.reserve(r, native=True, run_id=OTHER, role='auditor'))
    with pytest.raises(ValueError, match='exhausted'):
        q.reserve(r, native=True, run_id=OTHER, role='auditor')
    assert q.summary(r)['by_role'] == {'auditor': 997, 'developer': 3}
    assert q.summary(r)['unreported_attempts'] == 3
    assert q.summary(r)['attempts'] == 1000
    assert q.seal_native_run(OTHER, r, 'auditor', 997)['attempts'] == 997
    q2 = ProbeQuota(tmp_path / 'private', day=lambda: '2026-12-13')
    assert q2.reserve(r, native=True).remaining == 999


@pytest.mark.parametrize('role,model', [('auditor', 'openai/gpt-oss-20b'), ('developer', 'openai/gpt-oss-120b')])
def test_binding_refuses_route_role_substitution(tmp_path, role, model):
    q = quota(tmp_path)
    q.start_native_run(RUN, route(), 'developer')
    with pytest.raises(ValueError, match='binding'):
        q.reserve(route(model), native=True, run_id=RUN, role=role)
    assert q.summary(route())['attempts'] == 0


def test_reconcile_and_seal_only_complete_run(tmp_path):
    q = quota(tmp_path)
    q.start_native_run(RUN, route(), 'developer')
    slot = q.reserve(route(), native=True, run_id=RUN, role='developer')
    with pytest.raises(ValueError, match='reconciliation'):
        q.seal_native_run(RUN, route(), 'developer', 1)
    finish(q, slot)
    with pytest.raises(ValueError, match='reconciliation'):
        q.seal_native_run(RUN, route(), 'developer', 2)
    sealed = q.seal_native_run(RUN, route(), 'developer', 1)
    assert sealed['status'] == 'SEALED' and sealed['reported_tokens'] == 3
    with pytest.raises(ValueError, match='binding'):
        quota(tmp_path).reserve(route(), native=True, run_id=RUN, role='developer')
    with pytest.raises(ValueError, match='binding'):
        q.seal_native_run(RUN, route(), 'developer', 1)


def test_duplicate_run_claim_atomic(tmp_path):
    q = quota(tmp_path)

    def start(_):
        try:
            q.start_native_run(RUN, route(), 'developer')
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(start, range(5))) == 1


def test_rollover_blocks_same_run(tmp_path):
    q = quota(tmp_path)
    q.start_native_run(RUN, route(), 'developer')
    q2 = ProbeQuota(tmp_path / 'private', day=lambda: '2026-12-13')
    with pytest.raises(ValueError, match='binding'):
        q2.reserve(route(), native=True, run_id=RUN, role='developer')


def test_native_transport_records_role_and_run(tmp_path):
    q = quota(tmp_path)
    r = route()
    q.start_native_run(RUN, r, 'developer')
    post = native_transport(r, q, confirmed=True, send=transport(r, reply(r)), run_id=RUN, role='developer')
    post({'model': r.model}, 'fixture-key', 20)
    assert q.seal_native_run(RUN, r, 'developer', 1)['reported_tokens'] == 3


def witnessed(r, role):
    return [{'event': 'request', 'id': 'request-1', 'alias': role, 'upstream_model': r.request_model},
            {'event': 'result', 'id': 'request-1', 'status': 'ok'}]


def budget_for(r, role):
    return {'active': 0, 'expired': False, 'cancelled': True, 'calls': 1,
            'by_model': {r.request_model: 1}, 'by_role': {role: 1}, 'ok_by_role': {role: 1}}


@pytest.mark.parametrize('role', ['developer', 'auditor', 'orchestrator'])
def test_controller_reconciles_budget_ledger_quota(tmp_path, role):
    from scripts.v2_external_live import reconcile_run_quota

    q = quota(tmp_path)
    r = route()
    q.start_native_run(RUN, r, role)
    finish(q, q.reserve(r, native=True, run_id=RUN, role=role))
    row = reconcile_run_quota(q, RUN, r, role, witnessed(r, role), budget_for(r, role))
    assert row['role'] == role and row['attempts'] == 1 and row['cross_runner_proven'] is False


@pytest.mark.parametrize('change', ['route', 'role', 'result', 'duplicate', 'count', 'expired', 'active', 'not-cancelled', 'missing'])
def test_reconcile_rejects_untrusted_or_incomplete_evidence(tmp_path, change):
    from scripts.v2_external_live import reconcile_run_quota

    q = quota(tmp_path)
    r = route()
    q.start_native_run(RUN, r, 'developer')
    finish(q, q.reserve(r, native=True, run_id=RUN, role='developer'))
    rows = witnessed(r, 'developer')
    budget = budget_for(r, 'developer')
    if change == 'route':
        rows[0]['upstream_model'] = 'other'
    elif change == 'role':
        rows[0]['alias'] = 'auditor'
    elif change == 'result':
        rows[1]['status'] = 'uncertain'
    elif change == 'duplicate':
        rows.append(rows[1])
    elif change == 'count':
        budget['calls'] = 2
    elif change == 'expired':
        budget['expired'] = True
    elif change == 'active':
        budget['active'] = 1
    elif change == 'not-cancelled':
        budget['cancelled'] = False
    else:
        rows.pop()
    with pytest.raises(ValueError, match='reconciliation'):
        reconcile_run_quota(q, RUN, r, 'developer', rows, budget)
    assert reconcile_run_quota(q, RUN, r, 'developer', witnessed(r, 'developer'), budget_for(r, 'developer'))['status'] == 'SEALED'


def test_groq_native_limit_concurrent_and_other_limits_unchanged(tmp_path):
    q = quota(tmp_path)
    r = route()
    for _ in range(995):
        q.reserve(r, native=True)

    def reserve(_):
        try:
            return quota(tmp_path).reserve(r, native=True).remaining
        except ValueError:
            return -1

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sorted(pool.map(reserve, range(8))) == [-1, -1, -1, 0, 1, 2, 3, 4]
    assert q.summary(r)['attempts'] == 1000
    other = Route('freellmapi', 'fixture-developer', 'model', 'model', 3001)
    for _ in range(6):
        q.reserve(other, native=True)
    with pytest.raises(ValueError, match='exhausted'):
        q.reserve(other, native=True)
    standalone = ProbeQuota(tmp_path / 'standalone', day=lambda: DAY)
    for _ in range(3):
        standalone.reserve(r)
    with pytest.raises(ValueError, match='exhausted'):
        standalone.reserve(r)

"""Recovery primitives: retain failed calls and sealed predecessors."""
import sqlite3

import pytest

from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
from opencode_pipeline.v2_live_cycle import Campaign, stage_spec
from opencode_pipeline.v2_worktree_guard import pack_tree

CID = 'a' * 24
PLAN = 'b' * 24
FAILED = 'c' * 24
NEXT = 'd' * 24
DAY = '2026-12-14'


def route(stage):
    model = stage_spec(stage).model
    return Route('freellmapi', 'groq', model, model, 3001, True)


def input_archive(tmp_path):
    src = tmp_path / 'source'
    src.mkdir()
    path = src / 'canary.txt'
    path.write_text(stage_spec('plan').before)
    path.chmod(0o644)
    return pack_tree(src)[0]


def record(quota, rid, stage, http):
    r = route(stage)
    slot = quota.reserve(r, native=True, run_id=rid, role=stage_spec(stage).role)
    quota.finish(slot, {'status': 'SYNTHETIC_PASS' if http == 200 else 'REFUSED',
                        'http': http, 'usage': {'total_tokens': 10} if http == 200 else None}, native=True)


@pytest.fixture
def interrupted(tmp_path):
    from opencode_pipeline.v2_ledger import digest

    q = ProbeQuota(tmp_path / 'quota', day=lambda: DAY)
    c = Campaign(q, CID)
    raw = input_archive(tmp_path)
    c.claim('plan', PLAN, route('plan'), raw)
    q.start_native_run(PLAN, route('plan'), 'orchestrator')
    record(q, PLAN, 'plan', 200)
    q.seal_native_run(PLAN, route('plan'), 'orchestrator', 1)
    c.complete('plan', PLAN, route('plan'), raw,
               session={'status': 'PASS', 'independent_reader': True, 'sessions': 1,
                        'cycle_stage': 'plan', 'tools': 1,
                        'model_result_sha256': digest(stage_spec('plan').expected)},
               evidence_sha256='e' * 64)
    c.claim('author', FAILED, route('author'), raw)
    q.start_native_run(FAILED, route('author'), 'developer')
    record(q, FAILED, 'author', 200)
    record(q, FAILED, 'author', 429)
    return q, c, raw


def test_abandon_preserves_attempts_and_predecessor(interrupted):
    q, c, raw = interrupted
    before = c.summary()['stages']['plan']
    abandoned = c.abandon_transient('author', FAILED, http=429, calls=2)
    assert abandoned['status'] == 'ABANDONED'
    assert c.summary()['stages']['plan'] == before
    assert q.summary(route('author'))['attempts'] == 3
    with pytest.raises(ValueError, match='gateway-run-binding'):
        q.reserve(route('author'), native=True, run_id=FAILED, role='developer')
    assert c.claim('author', NEXT, route('author'), raw) == raw
    with sqlite3.connect(q.path) as db:
        assert db.execute('SELECT status FROM native_runs WHERE id=?', (FAILED,)).fetchone() == ('ABANDONED',)
        assert db.execute('SELECT count(*) FROM live_cycle_abandoned WHERE rid=?', (FAILED,)).fetchone() == (1,)


@pytest.mark.parametrize('mutation', ['wrong-stage', 'wrong-run', 'wrong-http', 'wrong-count',
                                     'pending', 'other-error', 'sealed', 'day', 'pacing-active'])
def test_refuse_ambiguous_or_non_transient_attempt(interrupted, mutation):
    q, c, raw = interrupted
    stage, rid, http, calls = 'author', FAILED, 429, 2
    if mutation == 'wrong-stage':
        stage = 'implement'
    elif mutation == 'wrong-run':
        rid = NEXT
    elif mutation == 'wrong-http':
        http = 400
    elif mutation == 'wrong-count':
        calls = 3
    elif mutation == 'pending':
        q.reserve(route('author'), native=True, run_id=FAILED, role='developer')
    elif mutation == 'other-error':
        with sqlite3.connect(q.path) as db:
            db.execute('UPDATE attempts SET http=400 WHERE run_id=? AND status=?', (FAILED, 'REFUSED'))
    elif mutation == 'sealed':
        with sqlite3.connect(q.path) as db:
            db.execute('UPDATE native_runs SET status=? WHERE id=?', ('SEALED', FAILED))
    elif mutation == 'day':
        q.day = lambda: '2026-12-15'
    elif mutation == 'pacing-active':
        from opencode_pipeline.v2_external_live import GroqPacer

        GroqPacer(q.path).acquire('outstanding', 1, 1)
    with pytest.raises(ValueError, match='live-cycle-recovery'):
        c.abandon_transient(stage, rid, http=http, calls=calls)
    with pytest.raises(ValueError):
        c.claim('author', NEXT, route('author'), raw)


def test_same_stage_may_only_be_abandoned_once(interrupted):
    q, c, raw = interrupted
    c.abandon_transient('author', FAILED, http=429, calls=2)
    c.claim('author', NEXT, route('author'), raw)
    q.start_native_run(NEXT, route('author'), 'developer')
    record(q, NEXT, 'author', 503)
    with pytest.raises(ValueError, match='live-cycle-recovery-already-abandoned'):
        c.abandon_transient('author', NEXT, http=503, calls=1)
    assert q.summary(route('author'))['attempts'] == 4
    assert c.summary()['status'] == 'BLOCKED'

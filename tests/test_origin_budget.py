from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from opencode_pipeline.origin_budget import (
    Limits,
    Origin,
    OriginError,
    RootKey,
    Store,
    resolve_origin,
)

ROOT = RootKey('gitlab', 'https://gitlab.example', '7', 1)
LIMITS = Limits(8, 2, 6, 3000)


def correction(iid, generation, parent, nested=''):
    return {
        'iid': iid, 'project_id': 7, 'author': {'username': 'bot'},
        'labels': ['repo::videos-short'],
        'title': f'Correction {generation}/2 : retours code review — original',
        'description': (
            'Branche de départ : feat_test\n\n## Description\n\n'
            'Issue de correction automatique créée après le refus de la MR !9 dans `feat_test`. '
            f'Issue d’origine : #{parent}.\n\n## Prompt\n\n{nested}'
        ),
    }


class Reader:
    def __init__(self):
        one = correction(2, 1, 1)
        self.issues = {
            1: {'iid': 1, 'project_id': 7, 'author': {'username': 'human'},
                'labels': ['repo::videos-short', 'repo::videos-short-backend'],
                'title': 'original', 'description': 'normal'},
            2: one,
            3: correction(3, 2, 2, one['description']),
        }
        self.notes = {}
        self.events = {}

    def current_username(self):
        return 'pipeline'

    def get_issue(self, project, iid):
        assert project == 'group/tasks'
        return self.issues.get(iid)

    def list_system_notes(self, project, iid):
        return self.notes.get(iid, [])

    def list_label_events(self, project, iid):
        return self.events.get(iid, [])


def resolve(reader, iid=3):
    return resolve_origin(reader, ROOT.instance, 'group/tasks', iid, ('bot', 'human'))


@pytest.mark.parametrize('iid,chain', [(1, (1,)), (2, (1, 2)), (3, (1, 2, 3))])
def test_resolve_v14_nested_headers(iid, chain):
    assert resolve(Reader(), iid) == Origin(ROOT, chain)


@pytest.mark.parametrize('mutate', [
    lambda r: r.issues.pop(2),
    lambda r: r.issues[2].update(project_id=8),
    lambda r: r.issues[2].update(iid=3),
    lambda r: r.issues[2].update(author={'username': 'stranger'}),
    lambda r: r.issues[2].update(title='Correction 3/2 : retours code review — original'),
    lambda r: r.issues[2].update(title='ordinary'),
    lambda r: r.issues[2].update(labels=['repo::other']),
    lambda r: r.issues[2].update(description='Issue d’origine : #1.'),
    lambda r: r.issues[2].update(description=correction(2, 1, 3)['description']),
    lambda r: r.issues[3].update(description=correction(3, 2, 1)['description']),
    lambda r: r.notes.update({2: [{'system': True, 'body': 'changed the description',
                                  'author': {'username': 'stranger'}}]}),
    lambda r: r.events.update({2: [{'action': 'add', 'label': {'name': 'status::todo'},
                                    'user': {'username': 'stranger'}}]}),
])
def test_resolve_fails_closed(mutate):
    reader = Reader()
    mutate(reader)
    with pytest.raises(OriginError):
        resolve(reader)


@pytest.fixture
def store(tmp_path):
    ledger = Store(tmp_path)
    ledger.initialize()
    ledger.enroll(ROOT, 'operator-baseline-001')
    return ledger


def reserve(store, event='run1:1', kind='dev', duration=100, limits=LIMITS, mode='enforce', chain=(1,)):
    return store.reserve(Origin(ROOT, chain), event, kind, duration, limits, mode=mode)


def test_replay_and_restart(store):
    assert reserve(store).allowed
    assert Store(store.directory).usage(ROOT).pending == 1
    for _ in range(20):
        decision = reserve(Store(store.directory))
        assert decision.duplicate and not decision.allowed
    store.settle(ROOT, 'run1:1', 70)
    store.settle(ROOT, 'run1:1', 70)
    assert store.usage(ROOT).calls == 1
    assert store.usage(ROOT).ai_ms == 70
    assert store.usage(ROOT).pending == 0
    with pytest.raises(OriginError):
        store.settle(ROOT, 'run1:1', 71)


@pytest.mark.parametrize('kind,limit_name', [('test', 'internal'), ('review', 'internal'),
                                             ('acceptance', 'internal'), ('technical', 'technical'),
                                             ('dev', 'ai_ms')])
def test_limits_at_boundary(store, kind, limit_name):
    limits = replace(LIMITS, **{limit_name: 100 if limit_name == 'ai_ms' else 1})
    assert reserve(store, kind=kind, limits=limits).allowed
    decision = reserve(store, 'run1:2', kind=kind, limits=limits)
    assert not decision.allowed and decision.exceeded == (limit_name,)
    assert store.usage(ROOT).calls == 1
    assert reserve(store, 'run1:2', kind=kind, limits=limits, mode='log').allowed
    assert store.usage(ROOT).calls == 2


def test_external_distinct_and_shared_internal(store):
    assert reserve(store, kind='test', chain=(1, 2)).allowed
    assert reserve(store, 'run2:1', 'review', chain=(1, 2, 3)).allowed
    assert reserve(store, 'run3:1', 'acceptance', chain=(1, 2, 3)).allowed
    assert store.usage(ROOT).external == 2
    assert store.usage(ROOT).internal == 3
    decision = reserve(store, 'run4:1', chain=(1, 4))
    assert not decision.allowed and decision.exceeded == ('external',)


def test_atomic_competing_reservations(store):
    limits = replace(LIMITS, internal=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: reserve(Store(store.directory), f'run{i}:1', 'test', limits=limits), (1, 2)))
    assert sum(d.allowed for d in results) == 1
    assert store.usage(ROOT).internal == 1


def test_unknown_root_and_missing_store(store):
    with pytest.raises(OriginError):
        store.usage(replace(ROOT, iid=4))
    store.path.unlink()
    with pytest.raises(OriginError):
        reserve(store)
    assert not store.path.exists()


@pytest.mark.parametrize('payload', ['{', '{"schema":2,"roots":{}}', '{"schema":1,"schema":1,"roots":{}}',
                                     '{"schema":true,"roots":{}}', '{"schema":1,"roots":{"bad":{}}}'])
def test_corrupt_store_does_not_reset(store, payload):
    store.path.write_text(payload)
    with pytest.raises(OriginError):
        reserve(store)
    assert store.path.read_text() == payload


def test_store_symlink_refused(store, tmp_path):
    victim = tmp_path / 'victim'
    victim.write_text('sentinel')
    store.path.unlink()
    store.path.symlink_to(victim)
    with pytest.raises(OriginError):
        reserve(store)
    assert victim.read_text() == 'sentinel'


def test_crash_reservation_retained_and_overrun(store):
    assert reserve(store, duration=2000).allowed
    assert not reserve(Store(store.directory), 'run2:1', duration=1001).allowed
    store.settle(ROOT, 'run1:1', 3200)
    assert store.usage(ROOT).ai_ms == 3200
    assert not reserve(store, 'run2:1').allowed


def test_no_event_reassignment(store):
    assert reserve(store).allowed
    different = replace(ROOT, iid=8)
    store.enroll(different, 'baseline-8')
    with pytest.raises(OriginError):
        store.reserve(Origin(different, (8,)), 'run1:1', 'dev', 100, LIMITS, mode='log')
    with pytest.raises(OriginError):
        reserve(store, kind='test')


def test_explicit_init_only(store):
    with pytest.raises(OriginError):
        store.initialize()
    with pytest.raises(OriginError):
        store.enroll(ROOT, 'second-baseline')


def test_correction_never_reenrolled_as_root(store):
    assert reserve(store, chain=(1, 2)).allowed
    with pytest.raises(OriginError):
        store.enroll(replace(ROOT, iid=2), 'wrong-root')
    assert store.usage(ROOT).external == 1


def test_existing_root_never_reassigned_as_correction(store):
    store.enroll(replace(ROOT, iid=2), 'separate-root')
    with pytest.raises(OriginError):
        reserve(store, chain=(1, 2), mode='log')
    assert store.usage(ROOT).calls == 0


def test_sqlite_refuses_legacy_json(tmp_path):
    ledger = Store(tmp_path)
    ledger.legacy.write_text('old data')
    with pytest.raises(OriginError, match='ancien registre'):
        ledger.initialize()
    assert ledger.legacy.read_text() == 'old data'
    assert not ledger.path.exists()


def test_operator_reconciliation_and_reset_preserve_identities(store):
    assert reserve(store, duration=200).allowed
    assert store.pending(ROOT) == [('run1:1', 200)]
    with pytest.raises(OriginError):
        store.reset(ROOT, actor='alice', reason='decision')
    with pytest.raises(OriginError):
        store.reconcile(ROOT, 'run1:1', actor='alice', reason='incident', verified_stopped=lambda *_: False)
    assert store.usage(ROOT).pending == 1
    store.reconcile(ROOT, 'run1:1', actor='alice', reason='incident', verified_stopped=lambda *_: True)
    assert store.usage(ROOT).ai_ms == 200
    store.reset(ROOT, actor='alice', reason='decision')
    assert store.usage(ROOT).calls == 0
    assert reserve(store, duration=200).duplicate
    assert store.observation_usage(ROOT, 'run1').ai_ms == 200
    assert [row[0] for row in store.audit(ROOT)] == ['enroll', 'reconcile', 'reset']


def test_reconciliation_observed_duration(store):
    assert reserve(store).allowed
    store.reconcile(ROOT, 'run1:1', actor='alice', reason='observed', verified_stopped=lambda *_: True, observed_ms=250)
    assert store.usage(ROOT).ai_ms == 250
    with pytest.raises(OriginError):
        store.reconcile(ROOT, 'run1:1', actor='alice', reason='again', verified_stopped=lambda *_: True, observed_ms=0)

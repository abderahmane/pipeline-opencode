from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from benchmarks import audit_parallel_dry_run as a


def ledger(tmp_path, limits=None):
    return a.RootLedger(tmp_path / 'budget.db', 'synthetic/root/1', limits or a.Limits(3, 9, 2, 3))


@pytest.mark.parametrize('slots', [1, 2, 3])
def test_fixture_success(tmp_path, slots):
    r = a.rehearse(ledger(tmp_path), 'batch', b'fixture', slots)
    assert r['status'] == 'ok' and r['synthetic'] and not r['production_ready']
    assert r['ledger']['active_slots'] == 0 and len(r['evidence']) == 3
    assert r['cost'] is None and r['runtime_executed'] is False


def test_actual_overlap_of_trusted_workers(tmp_path, monkeypatch):
    barrier = Barrier(3, timeout=3)
    def check(phase, data):
        barrier.wait()
        return True
    monkeypatch.setattr(a, 'fixture_check', check)
    assert a.rehearse(ledger(tmp_path), 'batch', b'fixture', 3)['status'] == 'ok'


@pytest.mark.parametrize('marker', [b'QUALITY_FAIL', b'SECURITY_FAIL', b'TEST_FAIL'])
def test_failure_never_accepts(tmp_path, marker):
    r = a.rehearse(ledger(tmp_path), 'batch', marker, 3)
    assert r['status'] == 'failed' and len(r['evidence']) == 3
    assert r['ledger']['synthetic_operations'] == 3


def test_crash_of_fixture_is_charged(tmp_path, monkeypatch):
    def crash(*args):
        raise RuntimeError('fixture crash')
    monkeypatch.setattr(a, 'fixture_check', crash)
    r = a.rehearse(ledger(tmp_path), 'batch', b'fixture', 3)
    assert r['status'] == 'failed' and r['ledger']['active_slots'] == 0
    assert r['ledger']['synthetic_operations'] == 3


def test_root_persists_and_no_reset(tmp_path):
    root_ledger = ledger(tmp_path)
    root_ledger.reserve('batch1', 3)
    root_ledger.finish('batch1', 'failed')
    l2 = ledger(tmp_path)
    assert l2.summary()['batches'] == 1
    with pytest.raises(a.Denied):
        l2.reserve('batch1', 3)
    with pytest.raises(a.Denied):
        ledger(tmp_path, a.Limits(4, 12, 2, 3))
    l2.reserve('batch2', 3, correction=True)
    l2.finish('batch2', 'ok')
    assert root_ledger.summary()['corrections'] == 1


def test_uncertain_blocks_slots(tmp_path):
    root_ledger = ledger(tmp_path)
    root_ledger.reserve('batch1', 3)
    root_ledger.finish('batch1', 'uncertain')
    with pytest.raises(a.Denied):
        ledger(tmp_path).reserve('batch2', 1)
    assert root_ledger.summary()['active_slots'] == 3


def test_concurrent_atomic_reservations(tmp_path):
    root_ledger = ledger(tmp_path, a.Limits(100, 300, 4, 3))
    def attempt(i):
        try:
            root_ledger.reserve(f'batch{i}', 1)
            return True
        except a.Denied:
            return False
    with ThreadPoolExecutor(max_workers=12) as pool:
        assert sum(pool.map(attempt, range(40))) == 3
    assert root_ledger.summary()['active_slots'] == 3


def test_correction_cap(tmp_path):
    root_ledger = ledger(tmp_path, a.Limits(3, 9, 0, 3))
    with pytest.raises(a.Denied):
        root_ledger.reserve('correction', 1, correction=True)
    assert root_ledger.summary()['batches'] == 0


def test_operation_cap(tmp_path):
    root_ledger = ledger(tmp_path, a.Limits(3, 2, 2, 3))
    with pytest.raises(a.Denied):
        root_ledger.reserve('batch', 1)


def test_evidence_rejects_missing_duplicate_stale_wrong_batch_and_non_bool():
    d = b'fixture'
    e = [a.Evidence('batch', p, a.snapshot_id(d), True) for p in a.PHASES]
    assert a.verify_evidence('batch', d, e)
    for rows in (e[:2], [e[0],e[0],e[2]], [replace(e[0], batch='other'),*e[1:]],
                 [replace(e[0], passed=1),*e[1:]], [replace(e[0], passed=False),*e[1:]]):
        assert not a.verify_evidence('batch', d, rows)
    assert not a.verify_evidence('batch', b'changed', e)


@pytest.mark.parametrize('data', [b'', bytearray(b'fixture'), b'x'*(1024*1024+1)])
def test_snapshot_must_be_bounded_immutable(tmp_path, data):
    root_ledger = ledger(tmp_path)
    with pytest.raises(ValueError):
        a.rehearse(root_ledger, 'batch', data, 1)
    assert root_ledger.summary()['batches'] == 0


def test_cap_across_completed_batches(tmp_path):
    root_ledger = ledger(tmp_path)
    for i in range(3):
        root_ledger.reserve(f'batch{i}', 1, correction=i > 0)
        root_ledger.finish(f'batch{i}', 'failed')
    assert root_ledger.summary() == {'batches': 3, 'synthetic_operations': 9, 'corrections': 2, 'active_slots': 0}
    with pytest.raises(a.Denied):
        ledger(tmp_path).reserve('new', 1)


def test_interrupt_is_uncertain_and_keeps_reservation(tmp_path, monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt
    root_ledger = ledger(tmp_path)
    monkeypatch.setattr(a, 'fixture_check', interrupt)
    with pytest.raises(KeyboardInterrupt):
        a.rehearse(root_ledger, 'batch', b'fixture', 3)
    assert root_ledger.summary()['active_slots'] == 3

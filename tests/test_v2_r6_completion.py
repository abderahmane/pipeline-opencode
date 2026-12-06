from __future__ import annotations

import sys

import pytest

from scripts import v2_completion as completion
from scripts import v2_fault_rehearsal as faults
from scripts import v2_host_witness as host
from scripts.v2_confined_run import PROBE


@pytest.mark.parametrize('phase', ['tdd', 'code-review'])
@pytest.mark.parametrize('mode', faults.MODES)
def test_gateway_failures(tmp_path, mode, phase):
    result = faults.fault(tmp_path/'fault', mode, phase)
    assert result['status'] == 'PASS', result
    assert all(result['checks'].values())


def test_real_local_crash(tmp_path):
    result = faults.crash(tmp_path/'crash')
    assert result['status'] == 'PASS', result
    assert result['container_quiescence_proved'] is False


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux inotify')
@pytest.mark.parametrize('action,status', [('none','PASS'), ('read','VIOLATION'), ('write','VIOLATION')])
def test_host_witness(tmp_path, action, status):
    p = tmp_path/'witness'
    p.write_text('synthetic')
    witness = host.Witness(p)
    if action == 'read':
        p.read_bytes()
    elif action == 'write':
        p.write_text('changed')
    result = witness.finish()
    assert result['status'] == status
    assert host.verify_report(result) == status


@pytest.mark.parametrize('row,expected', [(None, 'INCONCLUSIVE'), ({'events': 0, 'lost': True, 'positive_control': True, 'status': 'PASS'}, 'INCONCLUSIVE'),
    ({'events': 1, 'lost': False, 'positive_control': True, 'status': 'PASS'}, 'VIOLATION')])
def test_witness_fails_closed(row, expected):
    assert host.verify_report(row) == expected


def test_full_plan_and_inventory(tmp_path):
    plan = dict.fromkeys(completion.PLAN_KEYS, True)
    assert completion.full_plan_missing(plan) == []
    for key in plan:
        assert completion.full_plan_missing({**plan, key: False}) == [key]
    result = completion.completion(tmp_path)
    assert result['status'] == 'NO-GO' and set(result['blocking_requirements']) == {f'Q{i}' for i in range(10)}
    assert result['qualified'] is result['production_ready'] is False


def test_probe_compiles():
    compile(PROBE, '<fixed-os-probe>', 'exec')
    assert 'rename_alias_blocked' in PROBE and 'dirfd_link_blocked' in PROBE


def test_quality_missing_refused(tmp_path):
    assert not completion.verify_quality(tmp_path, 'a'*64)


def test_udp_fixture_compiles():
    from scripts import v2_boundary_probes as network

    compile(network.UDP_SERVER, '<udp-server>', 'exec')
    compile(network.UDP_CLIENT, '<udp-client>', 'exec')
    assert 'SOCK_DGRAM' in network.UDP_SERVER and 'SOCK_DGRAM' in network.UDP_CLIENT
    with pytest.raises(ValueError, match='fixture-protocol'):
        network.network_case('unused', 'unused', 'unused', protocol='other')


@pytest.mark.parametrize('mode', ['pass', 'mismatch', 'violation'])
def test_worktree_preflight(tmp_path, monkeypatch, mode):
    import hashlib

    from scripts import v2_worktree_preflight as preflight

    data = b'archive'
    scan = {'status': 'PASS', 'archive_sha256': hashlib.sha256(data).hexdigest(), 'submitted_files': 1}
    if mode == 'mismatch':
        scan['archive_sha256'] = 'bad'
    evidence = {'content_scan': scan, 'staging_ready': True, 'status': 'VIOLATION' if mode == 'violation' else 'PASS'}
    monkeypatch.setattr(preflight, 'prepare_worktree', lambda *args: (None if mode == 'violation' else data, evidence))
    result = preflight.preflight(tmp_path, tmp_path/'scanner', 'a'*64)
    assert result['status'] == ('PASS' if mode == 'pass' else 'VIOLATION' if mode == 'violation' else 'INCONCLUSIVE')
    assert result['runtime_executed'] is result['admission_ok'] is result['qualified'] is False

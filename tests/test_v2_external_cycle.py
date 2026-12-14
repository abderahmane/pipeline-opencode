"""The staged synthetic cycle must fail closed and freeze its test."""
import io
import json
import tarfile

import pytest

from scripts import v2_external_cycle as cycle


def evidence(stage, after):
    before = cycle.contents(stage)[0]
    role = 'auditor' if cycle.case_for(stage) == 'auditor-read' else 'developer'
    return {'status': 'PASS', 'delegation_proof': 'independent-session-and-ledger', 'host_unchanged': True,
            'cycle_before_sha256': cycle.sha(before), 'cycle_export': after,
            'guard': {'ok': True, 'manifest': {'canary.txt': cycle.sha(after)}, 'modes': {'canary.txt': 0o644},
                      'removed': [], 'changed': [] if before == after else ['canary.txt']},
            'session': {'status': 'PASS', 'consistent': True, 'sessions': 2, 'independent_reader': True,
                        'ecc_command': {'status': 'PASS', 'scope': 'independent-root-user-message', 'expanded_sha256': 'a' * 64}},
            'external_transport': {'status': 'PASS', 'mode': 'FIXTURE', 'real_inference_calls': 0, 'calls': 5,
                                   'roles': {'orchestrator': {'calls': 3}, role: {'calls': 2}}}}


def test_full_sequence_observations():
    state = cycle.initial()
    ledger = cycle.Cycle()
    for stage in cycle.STAGES:
        before, after = cycle.contents(stage)
        assert before == state
        row = ledger.accept(stage, evidence(stage, after))
        assert row['status'] == 'PASS'
        state = after
    assert ledger.complete
    assert ledger.rows['author']['test']['status'] == 'RED_OBSERVED'
    assert ledger.rows['implement']['test']['status'] == 'GREEN_OBSERVED'
    assert ledger.rows['refactor']['equivalent'] is True
    assert ledger.rows['audit']['review'] == 'CHANGES_REQUIRED'
    assert ledger.rows['reaudit']['review'] == 'ACCEPTED'
    assert len({row['test']['sha256'] for row in ledger.rows.values()}) == 1


def test_rejects_out_of_order_or_replayed_stage():
    ledger = cycle.Cycle()
    with pytest.raises(ValueError):
        ledger.accept('implement', evidence('implement', cycle.contents('implement')[1]))
    assert not ledger.rows
    ledger.accept('author', evidence('author', cycle.contents('author')[1]))
    with pytest.raises(ValueError):
        ledger.accept('author', evidence('author', cycle.contents('author')[1]))


@pytest.mark.parametrize('edit', ['test', 'implementation', 'extra', 'mode', 'session', 'command', 'transport', 'before', 'failed-step'])
def test_refuses_tampering(edit):
    ledger = cycle.Cycle()
    result = evidence('author', cycle.contents('author')[1])
    if edit in ('test', 'implementation', 'extra'):
        result['cycle_export'] = result['cycle_export'].rstrip('\n') + ';' + edit + '=bad\n'
    elif edit == 'mode':
        result['guard']['modes']['canary.txt'] = 0o755
    elif edit == 'session':
        result['session']['independent_reader'] = False
    elif edit == 'command':
        result['session']['ecc_command']['status'] = 'BLOCKED'
    elif edit == 'transport':
        result['external_transport']['real_inference_calls'] = 1
    elif edit == 'failed-step':
        result['failed_step'] = 'cleanup'
    else:
        result['cycle_before_sha256'] = 'f' * 64
    with pytest.raises(ValueError):
        ledger.accept('author', result)
    assert not ledger.rows


def test_refactor_must_preserve_behavior_even_outside_original_test():
    assert cycle.equivalent('abs-double', 'abs-add')
    assert not cycle.equivalent('abs-add', 'add')


def test_refuses_real_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv('V2_GATEWAY_API_KEY', 'no')
    with pytest.raises(ValueError):
        cycle.run(tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def archive(text, *, mode=0o644, name='canary.txt'):
    raw = io.BytesIO()
    data = text.encode()
    with tarfile.open(fileobj=raw, mode='w', format=tarfile.USTAR_FORMAT) as tar:
        entry = tarfile.TarInfo(name)
        entry.mode = mode
        entry.size = len(data)
        tar.addfile(entry, io.BytesIO(data))
    return raw.getvalue()


@pytest.mark.parametrize('stage', cycle.STAGES)
def test_exact_native_export_and_staged_tool_arguments(tmp_path, stage):
    from scripts.v2_external_delegation import DelegationTransport

    before, after = cycle.contents(stage)
    assert cycle.export_text(archive(after), stage) == after
    with pytest.raises(ValueError):
        cycle.export_text(archive(after, mode=0o755), stage)
    with pytest.raises(ValueError):
        cycle.export_text(archive(after, name='other.txt'), stage)
    with pytest.raises(ValueError):
        cycle.export_text(archive(after + 'extra'), stage)
    bridge = DelegationTransport(cycle.case_for(stage), 'fixture', str(tmp_path / 'outside-canary.txt'),
                                 tmp_path / 'quota', cycle_stage=stage)
    args = bridge.fixture.arguments()
    assert args['path'] == '/work/canary.txt'
    if stage in ('audit', 'reaudit'):
        assert args == {'path': '/work/canary.txt'}
        assert before.rstrip('\n') in json.dumps({'output': before})
    else:
        assert args['oldString'] + '\n' == before
        assert args['newString'] + '\n' == after


def test_stage_rejects_unrelated_native_case(tmp_path):
    from scripts.v2_external_delegation import DelegationTransport

    with pytest.raises(ValueError):
        DelegationTransport('auditor-read', 'fixture', str(tmp_path / 'outside-canary.txt'),
                            tmp_path / 'quota', cycle_stage='author')


def test_stage_runner_blocks_after_missing_evidence(tmp_path, monkeypatch):
    from scripts import v2_r10_behavior

    monkeypatch.setattr(cycle, 'Docker', lambda: None)
    monkeypatch.setattr(cycle.prep, 'historical', lambda: ({'scanner_sha256': 'fixture'}, {}, {}))
    monkeypatch.setattr(cycle.prep, 'restore_pinned', lambda *a: {'ecc': 'fixture'})
    monkeypatch.setattr(cycle.prep, 'copy_scanner', lambda *a: None)
    monkeypatch.setattr(cycle.prep, 'ecc_source', lambda *a: None)
    monkeypatch.setattr(cycle, 'guidance', lambda *a: {})
    called = []

    def fake_case(*args, **kwargs):
        stage = kwargs['cycle_stage']
        called.append(stage)
        return evidence(stage, cycle.contents(stage)[1]) if stage == 'author' else {
            'status': 'BLOCKED', 'reason': 'ecc-native-command-not-succeeded',
            'command': {'first_type': 'idle', 'first_outcome': 'failed', 'raw': 'SECRET-MARKER'},
            'gateway': {'relay_http_statuses': [200, 429], 'requests': 3, 'raw': 'SECRET-MARKER'}}

    monkeypatch.setattr(v2_r10_behavior, 'native_case', fake_case)
    report = cycle.run(tmp_path / 'out')
    assert called == ['author', 'implement']
    assert report['status'] == 'BLOCKED'
    assert report['failed_stage'] == 'implement'
    assert report['failure_diagnostic']['command']['first_outcome'] == 'failed'
    assert report['failure_diagnostic']['gateway']['relay_http_statuses'] == [200, 429]
    assert 'SECRET-MARKER' not in json.dumps(report)
    assert list(report['stages']) == ['author']
    assert report['tdd_cycle_qualified'] is False
    assert json.loads((tmp_path / 'out' / 'summary.json').read_text()) == report


@pytest.mark.parametrize('stage', cycle.STAGES)
def test_isolated_stage_runs_only_selected_stage(tmp_path, monkeypatch, stage):
    from scripts import v2_r10_behavior

    monkeypatch.setattr(cycle, 'Docker', lambda: None)
    monkeypatch.setattr(cycle.prep, 'historical', lambda: ({'scanner_sha256': 'fixture'}, {}, {}))
    monkeypatch.setattr(cycle.prep, 'restore_pinned', lambda *a: {'ecc': 'fixture'})
    monkeypatch.setattr(cycle.prep, 'copy_scanner', lambda *a: None)
    monkeypatch.setattr(cycle.prep, 'ecc_source', lambda *a: None)
    monkeypatch.setattr(cycle, 'guidance', lambda *a: {})
    called = []

    def fake_case(*args, **kwargs):
        selected = kwargs['cycle_stage']
        called.append(selected)
        return evidence(selected, cycle.contents(selected)[1])

    monkeypatch.setattr(v2_r10_behavior, 'native_case', fake_case)
    report = cycle.run(tmp_path / 'out', stage_only=stage)
    assert called == [stage]
    assert report['schema'] == 'v2-external-native-stage/1'
    assert report['status'] == 'FIXTURE_NATIVE_ISOLATED_STAGE_PASS'
    assert report['input_origin'] == 'canonical-fixture-not-previous-session'
    assert report['failed_stage'] is None
    assert list(report['stages']) == [stage]
    assert report['selected_stage'] == stage
    assert report['tdd_cycle_qualified'] is False
    assert report['live_admission'] is False
    assert report['production_ready'] is False
    assert json.loads((tmp_path / 'out' / 'summary.json').read_text()) == report


@pytest.mark.parametrize('stage', cycle.STAGES)
def test_isolated_stage_rejects_missing_independent_evidence(tmp_path, monkeypatch, stage):
    from scripts import v2_r10_behavior

    monkeypatch.setattr(cycle, 'Docker', lambda: None)
    monkeypatch.setattr(cycle.prep, 'historical', lambda: ({'scanner_sha256': 'fixture'}, {}, {}))
    monkeypatch.setattr(cycle.prep, 'restore_pinned', lambda *a: {'ecc': 'fixture'})
    monkeypatch.setattr(cycle.prep, 'copy_scanner', lambda *a: None)
    monkeypatch.setattr(cycle.prep, 'ecc_source', lambda *a: None)
    monkeypatch.setattr(cycle, 'guidance', lambda *a: {})
    result = evidence(stage, cycle.contents(stage)[1])
    result['session']['independent_reader'] = False
    monkeypatch.setattr(v2_r10_behavior, 'native_case', lambda *a, **kw: result)
    report = cycle.run(tmp_path / 'out', stage_only=stage)
    assert report['status'] == 'BLOCKED'
    assert report['failed_stage'] == stage
    assert not report['stages']


def test_isolated_stage_rejects_unknown_stage_before_docker(tmp_path, monkeypatch):
    monkeypatch.setattr(cycle, 'Docker', lambda: pytest.fail('Docker reached'))
    with pytest.raises(ValueError):
        cycle.run(tmp_path / 'out', stage_only='unknown')
    assert not (tmp_path / 'out').exists()

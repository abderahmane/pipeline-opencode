import json
import tarfile

import pytest

from opencode_pipeline.v2_ledger import Ledger
from scripts import v2_confined_runtime as runtime
from scripts import v2_evidence_replay as replay
from scripts.v2_campaign_resume import inventory, write_json
from scripts.v2_confined_sessions import audit_capture
from tests.test_v2_confined_campaign import transcript
from tests.test_v2_confined_runtime import fixture
from tests.test_v2_consolidation_blocks import EVIDENCE


@pytest.fixture
def sample(tmp_path):
    with tarfile.open(EVIDENCE) as archive, archive.extractfile('./contract.json') as stream:
        records, rows = transcript(json.load(stream))
    for row in rows:
        if row['event'] == 'result' and row.get('status') == 'ok':
            row['http_status'] = 200
    root = tmp_path / 'case'
    root.mkdir()
    (root / 'gateway').mkdir()
    run = 'lot9-conf-' + 'a' * 16
    ledger = Ledger(root/'gateway'/'ledger.db', run, 'tdd')
    for row in rows:
        ledger.append(row['id'], row['event'], {k: v for k, v in row.items() if k not in ('id', 'event')})
    f = fixture()
    write_json(root/'gateway'/'fixture.json', f)
    write_json(root/'session-pages.json', records)
    report = {'run_id': run, 'phase': 'tdd', 'detector_control': {'http_status': 403},
              'session_audit': audit_capture(records, rows, 'tdd'),
              'gateway': runtime.gateway_evidence(rows, f, {'http_status': 403})}
    return root, report


@pytest.mark.parametrize('mutation', [None, 'page', 'missing', 'run', 'summary', 'gateway', 'control', 'link'])
def test_replay_case(sample, mutation):
    root, report = sample
    path = root/'session-pages.json'
    if mutation == 'page':
        records = json.loads(path.read_text())
        records.pop()
        write_json(path, records)
    elif mutation == 'missing':
        path.unlink()
    elif mutation == 'run':
        report['run_id'] = 'lot9-conf-' + 'b' * 16
    elif mutation == 'summary':
        report['session_audit']['complete'] = False
    elif mutation == 'gateway':
        report['gateway']['attempts'] += 1
    elif mutation == 'control':
        report['detector_control'] = {'http_status': 200}
    elif mutation == 'link':
        path.rename(root/'other')
        path.symlink_to(root/'other')
    result = replay.replay_case(root, report)
    assert result['status'] == ('PASS' if mutation is None else 'VIOLATION' if mutation == 'control' else 'INCONCLUSIVE'), result
    assert result['qualified'] is result['independent_acquisition'] is False


@pytest.mark.parametrize('mutation', [None, 'changed', 'extra', 'missing', 'hardlink', 'symlink'])
def test_manifest(tmp_path, mutation):
    path = tmp_path/'file'
    path.write_text('fixture')
    write_json(tmp_path/'manifest.json', inventory(tmp_path))
    if mutation == 'changed':
        path.write_text('different')
    elif mutation == 'extra':
        (tmp_path/'extra').touch()
    elif mutation == 'missing':
        path.unlink()
    elif mutation == 'hardlink':
        (tmp_path/'extra').hardlink_to(path)
    elif mutation == 'symlink':
        (tmp_path/'extra').symlink_to(path)
    if mutation:
        with pytest.raises(ValueError):
            replay.verify_manifest(tmp_path)
    else:
        replay.verify_manifest(tmp_path)


@pytest.mark.parametrize('mutation', [None, 'missing', 'wrong-report', 'violation', 'bad-manifest', 'bad-image'])
def test_campaign_inventory(tmp_path, monkeypatch, mutation):
    rows = [{'phase': p, 'repeat': 1, 'image': 'sha256:'+'a'*64, 'status': 'PASS'} for p in ('tdd', 'code-review')]
    if mutation == 'missing':
        rows.pop()
    elif mutation == 'violation':
        rows[0]['status'] = 'VIOLATION'
    elif mutation == 'bad-image':
        rows[0]['image'] = 'other'
    for row in rows:
        dest = tmp_path/row['phase']
        dest.mkdir()
        write_json(dest/'report.json', row)
    if mutation == 'wrong-report':
        write_json(tmp_path/'tdd'/'report.json', {})
    write_json(tmp_path/'report.json', {'schema': 'v2-confined-runtime-smoke-campaign/1', 'behavior_matrix': False, 'cases': rows})
    write_json(tmp_path/'manifest.json', inventory(tmp_path))
    if mutation == 'bad-manifest':
        (tmp_path/'extra').touch()
    monkeypatch.setattr(replay, 'replay_case', lambda *a: {'status': 'PASS'})
    result = replay.replay_campaign(tmp_path)
    assert result['status'] == ('PASS' if mutation is None else 'VIOLATION' if mutation == 'violation' else 'INCONCLUSIVE')
    assert result['qualified'] is False


@pytest.mark.parametrize('mutation', [None, 'missing-manifest', 'bad-check', 'not-stopped', 'cleanup', 'attestation'])
def test_os_summary_requires_evidence(tmp_path, monkeypatch, mutation):
    from subprocess import CompletedProcess

    from scripts import v2_qualify as campaign
    from scripts.v2_confined_run import EXPECTED_CHECKS

    image = 'sha256:' + 'a'*64
    row = {'schema': 'v2-os-smoke/1', 'image': image, 'status': 'PASS', 'docker_stopped': True,
           'attestation_findings': [], 'checks': dict.fromkeys(EXPECTED_CHECKS, True),
           'output': {'ok': True, 'changed': ['canary.txt'], 'removed': []}}
    if mutation == 'bad-check':
        row['checks']['cap_zero'] = False
    elif mutation == 'not-stopped':
        row['docker_stopped'] = False
    elif mutation == 'cleanup':
        row['cleanup_failed'] = True
    elif mutation == 'attestation':
        row['attestation_findings'] = ['untrusted']
    write_json(tmp_path/'report.json', row)
    if mutation != 'missing-manifest':
        write_json(tmp_path/'manifest.json', inventory(tmp_path))
    monkeypatch.setattr(campaign.subprocess, 'run', lambda *a, **k: CompletedProcess(a, 0, b'', b''))
    result = campaign.child('scripts.v2_confined_run', image, tmp_path, tmp_path/'profile')
    assert result['status'] == ('PASS' if mutation is None else 'VIOLATION' if mutation == 'bad-check' else 'INCONCLUSIVE')


@pytest.mark.parametrize('replay_status', ['PASS', 'VIOLATION', 'INCONCLUSIVE'])
def test_child_runtime_replay_gate(tmp_path, monkeypatch, replay_status):
    from subprocess import CompletedProcess

    from scripts import v2_qualify as campaign

    image = 'sha256:' + 'a'*64
    rows = [{'phase': phase, 'repeat': 1, 'status': 'PASS', 'image': image} for phase in ('tdd', 'code-review')]
    write_json(tmp_path/'report.json', {'schema': 'v2-confined-runtime-smoke-campaign/1', 'behavior_matrix': False, 'cases': rows})
    monkeypatch.setattr(campaign.subprocess, 'run', lambda *a, **k: CompletedProcess(a, 0, b'', b''))
    monkeypatch.setattr(replay, 'replay_campaign', lambda _: {'status': replay_status})
    assert campaign.child('scripts.v2_confined_runtime', image, tmp_path, tmp_path/'profile')['status'] == replay_status

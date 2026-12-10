from __future__ import annotations

import json
import zipfile

import pytest

from opencode_pipeline.v2_image_lock import sha
from scripts import v2_ecc_evidence, v2_operator, v2_real_git
from scripts.v2_ecc_pipeline_check import validate_joint
from tests.test_v2_ecc_pipeline_check import fixture


def package(tmp_path):
    out, lock, report = fixture(tmp_path)
    stages = validate_joint(out, lock, report)
    files = {
        '02-resources/agent-image.lock.json': json.dumps(lock).encode(),
        '03-check/report.json': (out/'report.json').read_bytes(),
        '03-check/pipeline-check.json': json.dumps({
            'schema': 'r108-ecc-pipeline-check/1', 'status': 'PASS', 'scope': 'synthetic-pipeline-native-change-hooks',
            'production_ready': False, 'lock': lock['content_key'], 'source_sha256': stages[0]['source_sha256'],
            'report_sha256': sha(out/'report.json'), 'test_codes': [1, 0], 'stages': stages,
            'commit_before': report['commit_before'], 'commit_after': report['commit_after'],
        }).encode(),
        '05-probes/probe.json': json.dumps(stages[1]).encode(),
    }
    for phase, stage in zip(('dev', 'fix'), stages, strict=True):
        files['05-probes/probe-'+phase+'.json'] = json.dumps(stage).encode()
        for name in ('evidence.json', 'checkpoint.json', 'run-state.json', 'verified-export.tar'):
            files['04-stages/'+phase+'/'+name] = (out/stage['run']/name).read_bytes()
    return lock, files


def write_package(tmp_path, files):
    path = tmp_path/'evidence.zip'
    with zipfile.ZipFile(path, 'w') as z:
        for key, raw in files.items():
            z.writestr(v2_ecc_evidence.PREFIX+key, raw)
    dest = tmp_path/'private'
    dest.mkdir(mode=0o700)
    return path, dest


def test_import_both_stages(tmp_path):
    lock, files = package(tmp_path)
    path, dest = write_package(tmp_path, files)
    proof = v2_ecc_evidence.import_proof(path, sha(path), lock, dest)
    assert proof == dest/'probe-fix.json'
    assert json.loads(proof.read_text())['run'] == 'd'*24
    assert proof.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('fault', ['sha', 'lock', 'missing', 'export', 'summary', 'probe', 'journal', 'public'])
def test_reject_invalid_package(tmp_path, fault):
    lock, files = package(tmp_path)
    if fault == 'missing':
        del files['04-stages/dev/evidence.json']
    elif fault == 'export':
        files['04-stages/fix/verified-export.tar'] = files['04-stages/dev/verified-export.tar']
    elif fault == 'summary':
        key = '03-check/pipeline-check.json'
        row = json.loads(files[key])
        row['status'] = 'FAIL'
        files[key] = json.dumps(row).encode()
    elif fault == 'probe':
        files['05-probes/probe.json'] = files['05-probes/probe-dev.json']
    elif fault == 'journal':
        key = '04-stages/fix/run-state.json'
        row = json.loads(files[key])
        row['state'] = 'FAILED_RETAINED'
        files[key] = json.dumps(row).encode()
    path, dest = write_package(tmp_path, files)
    if fault == 'public':
        dest.chmod(0o755)
    if fault == 'lock':
        lock['content_key'] = 'e'*64
    with pytest.raises((ValueError, KeyError)):
        v2_ecc_evidence.import_proof(path, '0'*64 if fault == 'sha' else sha(path), lock, dest)


@pytest.mark.parametrize('action', ['ecc-run', 'ecc-issue-run'])
def test_native_operator_route_requires_proof_and_never_grants_authority(monkeypatch, action):
    with pytest.raises(SystemExit):
        v2_operator.main([action])
    seen = []
    monkeypatch.setattr(v2_real_git, 'main', lambda args: seen.extend(args) or 0)
    assert v2_operator.main([action, '--ecc-joint-evidence', 'e.zip', '--ecc-evidence-sha256', 'a'*64]) == 0
    assert seen[0] == action.removeprefix('ecc-')
    assert '--authorize-real-provider' not in seen and '--authorize-draft-publication' not in seen
    assert seen[-2:] == ['--ecc-command', 'tdd']


@pytest.mark.parametrize('valid', [True, False])
def test_real_cli_imports_before_execute(tmp_path, monkeypatch, valid, capsys):
    from opencode_pipeline import v2_image_lock
    from scripts.ecc_v2_port import real_guidance
    lock, files = package(tmp_path)
    path, _ = write_package(tmp_path, files)
    monkeypatch.setattr(v2_image_lock, 'load_lock', lambda *a: lock)
    monkeypatch.setattr(real_guidance, 'guidance', lambda *a: {'mode': 'test'})
    seen = []
    def execute(a, ecc, progress):
        assert a.ecc_native_proof.is_file()
        assert ecc == {'mode': 'test'}
        seen.append(a.ecc_native_proof)
        return {'status': 'PASS'}
    monkeypatch.setattr(v2_real_git, 'execute', execute)
    args = ['ecc-run', '--source', str(tmp_path/'source'), '--commit', 'a'*40,
            '--out', str(tmp_path/'real'), '--scanner', 'scanner', '--scanner-sha256', 'a'*64,
            '--lock', 'lock', '--seccomp', 'seccomp', '--allow', 'app.py', '--task-file', 'task',
            '--key-file', 'key', '--model', 'model', '--egress-network', 'network',
            '--ecc-source', 'ecc.zip', '--ecc-joint-evidence', str(path), '--ecc-evidence-sha256',
            sha(path) if valid else '0'*64, '--authorize-real-provider']
    if valid:
        assert v2_operator.main(args) == 0
        assert len(seen) == 1 and not seen[0].exists()
    else:
        # Operator CLI returns a redacted failure report, rather than raising
        # raw evidence/credential errors. It must never call execute.
        assert v2_operator.main(args) == 1
        row = json.loads(capsys.readouterr().out)
        assert row['status'] == 'FAIL' and not row['published'] and not row['production_ready']
        assert row['error_type'] == 'ValueError' and row['error_location'].startswith('scripts/v2_ecc_evidence.py:')
        assert not seen

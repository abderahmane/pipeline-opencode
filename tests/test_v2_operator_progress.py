from __future__ import annotations

import json

import pytest

from opencode_pipeline.v2_progress import Progress, snapshot
from scripts import v2_operator, v2_real_git


def test_progress_is_private_and_redacted(tmp_path):
    path = tmp_path / 'monitor'
    progress = Progress(path)
    progress('ADMISSION')
    progress('DEVELOPMENT')
    progress('TESTS')
    progress('LOCAL_PASS')
    progress('DRAFT_PASS')  # terminal snapshots cannot be changed
    data = snapshot(path)
    assert path.stat().st_mode & 0o777 == 0o700
    assert (path / 'progress.json').stat().st_mode & 0o777 == 0o600
    assert [event['phase'] for event in data['history']] == ['STARTING', 'ADMISSION', 'DEVELOPMENT', 'TESTS', 'LOCAL_PASS']
    assert data['production_ready'] is False and data['ecc_mode'] == 'advisory_only'
    with pytest.raises(ValueError):
        Progress(path)


def test_snapshot_drops_unknown_fields(tmp_path):
    path = tmp_path / 'monitor'
    Progress(path)
    file = path / 'progress.json'
    row = json.loads(file.read_text())
    row['arbitrary'] = 'private-value'
    row['history'][0]['payload'] = 'private-value'
    file.write_text(json.dumps(row))
    assert 'private-value' not in json.dumps(snapshot(path))
    row['phase'] = 'arbitrary secret'
    file.write_text(json.dumps(row))
    with pytest.raises(ValueError):
        snapshot(path)


def test_snapshot_refuses_symlink_and_public_directory(tmp_path):
    path = tmp_path / 'monitor'
    Progress(path)
    file = path / 'progress.json'
    copy = tmp_path / 'copy.json'
    file.rename(copy)
    file.symlink_to(copy)
    with pytest.raises(OSError):
        snapshot(path)
    file.unlink()
    copy.rename(file)
    path.chmod(0o755)
    with pytest.raises(ValueError):
        snapshot(path)


def test_optional_monitor_does_not_promote_failed_write(tmp_path, monkeypatch):
    path = tmp_path / 'monitor'
    progress = Progress(path)
    def unavailable(*args):
        raise OSError('no space')
    monkeypatch.setattr(progress, '_write', unavailable)
    progress('LOCAL_PASS')
    assert snapshot(path)['phase'] == 'STARTING'


@pytest.mark.parametrize('action', ['run', 'issue-run'])
def test_operator_defaults_to_ecc_without_granting_authority(monkeypatch, action):
    seen = []
    monkeypatch.setattr(v2_real_git, 'main', lambda args: seen.extend(args) or 7)
    assert v2_operator.main([action, '--ecc-source', 'x.zip']) == 7
    assert seen == [action, '--ecc-source', 'x.zip', '--ecc-command', 'tdd']
    assert '--authorize-real-provider' not in seen
    assert '--authorize-draft-publication' not in seen


def test_operator_preserves_explicit_recipe(monkeypatch):
    seen = []
    monkeypatch.setattr(v2_real_git, 'main', lambda args: seen.extend(args) or 0)
    assert v2_operator.main(['run', '--ecc-command=plan', '--ecc-source', 'x.zip']) == 0
    assert seen.count('--ecc-command=plan') == 1 and '--ecc-command' not in seen


def test_status_prints_only_snapshot(tmp_path, capsys):
    path = tmp_path / 'monitor'
    Progress(path)
    assert v2_operator.main(['status', '--directory', str(path)]) == 0
    assert json.loads(capsys.readouterr().out)['phase'] == 'STARTING'


def test_preflight_reports_missing_image_without_pulling(tmp_path, monkeypatch):
    from opencode_pipeline import v2_docker, v2_image_lock
    from scripts.ecc_v2_port import real_guidance
    monkeypatch.setattr(real_guidance, 'guidance', lambda *a: {'mode': 'advisory_only_not_native_plugin'})
    monkeypatch.setattr(v2_image_lock, 'load_lock', lambda *a: {'images': {k: {'image_id': k} for k in ('agent', 'helper', 'test', 'gateway')}})
    class LocalDocker:
        def image(self, name):
            if name == 'gateway':
                raise v2_docker.DockerError('missing')
    monkeypatch.setattr(v2_docker, 'Docker', LocalDocker)
    data = v2_operator.preflight(tmp_path, tmp_path, tmp_path, 'a'*64, tmp_path)
    assert data['status'] == 'MISSING' and data['images']['gateway'] == 'MISSING_OR_MISMATCH'
    assert data['lock'] and data['ecc_guidance'] and not data['native_ecc_in_pipeline']


def test_operator_reports_exception_as_redacted_json(monkeypatch, capsys):
    def fail(args):
        raise ValueError('private-token-that-must-not-appear')
    monkeypatch.setattr(v2_real_git, 'main', fail)
    assert v2_operator.main(['issue-run', '--ecc-source', 'x.zip']) == 1
    raw = capsys.readouterr().out
    result = json.loads(raw)
    assert result['status'] == 'FAIL' and result['error_type'] == 'ValueError'
    assert result['error_location'].startswith('scripts/v2_operator.py:')
    assert 'private-token' not in raw
    assert result['published'] is False


def test_resume_admission_reports_only_fixed_reason(monkeypatch,capsys):
    def fail(args):
        raise ValueError('acceptance-resume-gates-required-criteria')
    monkeypatch.setattr(v2_real_git,'main',fail)
    assert v2_operator.main(['issue-run','--ecc-source','x.zip']) == 1
    result=json.loads(capsys.readouterr().out)
    assert result['failure_detail']['reason']=='acceptance-resume-gates-required-criteria'
    assert result['published'] is False and result['production_ready'] is False

"""Verify the qualification controller's fail-closed reporting; no Docker/IA."""
import json

import pytest

from scripts import v2_final_qualification as q


@pytest.fixture
def clean(monkeypatch):
    for key in q.FORBIDDEN:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(q, 'source_identity', lambda: {'commit': 'a'*40, 'tree': 'b'*40, 'policy_key': 'c'*64})


def report(out):
    result = json.loads((out / 'summary.json').read_text())
    assert result['production_ready'] is False
    assert result['full_native_live_qualified'] is False
    assert result['pilot_only'] is True
    assert result['provider_called'] is False and result['published'] is False
    return result


def test_absent_docker_reports_blocked(tmp_path, monkeypatch, clean):
    monkeypatch.setattr(q.shutil, 'which', lambda _: None)
    out = tmp_path/'out'
    assert q.run(out, 'python-unittest') == 2
    assert report(out)['reason'] == 'docker-executable-missing'
    assert report(out)['status'] == 'BLOCKED'


def test_secret_refused_without_value(tmp_path, monkeypatch, clean):
    monkeypatch.setenv('OPENCODE_API_KEY', 'private-example-credential')
    monkeypatch.setattr(q, 'Docker', lambda: pytest.fail('Docker reached'))
    out = tmp_path/'out'
    assert q.run(out, 'node') == 2
    assert report(out)['reason'] == 'ambient-credentials-or-proxy'
    assert 'private-example-credential' not in (out/'summary.json').read_text()


def test_no_overwrite_or_source_output(tmp_path):
    with pytest.raises(FileExistsError):
        q.run(tmp_path, 'node')
    with pytest.raises(ValueError, match='qualification-output-or-profile'):
        q.run(q.install.ROOT/'qual-out', 'node')


def test_failure_not_converted_to_pass(tmp_path, monkeypatch, clean):
    monkeypatch.setattr(q.shutil, 'which', lambda _: '/usr/bin/docker')
    monkeypatch.setattr(q, 'Docker', lambda: object())
    monkeypatch.setattr(q.install, 'host', lambda _: None)
    def fail(out, profile, provider, url, advance, **kwargs):
        assert kwargs['qualification'] is True
        advance('fresh-ecc-joint-proof')
        raise ValueError('private failure content')
    monkeypatch.setattr(q.prep, 'prepare', fail)
    out = tmp_path/'out'
    assert q.run(out, 'python-unittest') == 1
    row = report(out)
    assert row['status'] == 'FAIL' and row['failed_phase'] == 'fresh-ecc-joint-proof'
    assert 'private failure content' not in (out/'summary.json').read_text()


def test_refuses_missing_explicit_authorization(monkeypatch, tmp_path):
    monkeypatch.setattr('sys.argv', ['qualification', '--out', str(tmp_path/'out')])
    with pytest.raises(SystemExit) as exc:
        q.main()
    assert exc.value.code == 2
    assert not (tmp_path/'out').exists()


def test_catalog_rejects_unverified_source(tmp_path, monkeypatch):
    import hashlib
    import zipfile
    manifest = tmp_path/'catalog.json'
    manifest.write_text(json.dumps({'package.json': hashlib.sha256(b'original').hexdigest()}))
    monkeypatch.setattr(q.prep, 'ECC', manifest)
    source = tmp_path/'ecc.zip'
    with zipfile.ZipFile(source, 'w') as z:
        z.writestr('package.json', b'changed')
    monkeypatch.setattr(q.subprocess, 'run', lambda *a, **kw: pytest.fail('unverified data reached tests'))
    with pytest.raises(ValueError, match='ecc-catalog-digest'):
        q.ecc_catalog_tests(source, tmp_path)


def test_joint_failure_retains_safe_reason_from_packaging(tmp_path, monkeypatch, clean):
    monkeypatch.setattr(q.shutil, 'which', lambda _: '/usr/bin/docker')
    monkeypatch.setattr(q, 'Docker', lambda: object())
    monkeypatch.setattr(q.install, 'host', lambda _: None)
    def fail(out, profile, provider, url, advance, **kwargs):
        advance('fresh-ecc-joint-proof')
        q.prep.pack_joint(out/'proof', out/'lock', out/'proof.zip', {
            'status': 'FAIL', 'reason': 'ecc-pipeline-outcome',
            'pilot': {'red': 1, 'agent_exit': 125, 'private': 'private-source'},
            'runner_failures': {'dev': {'step': 'independent-session', 'reason': 'direct-ledger-mismatch',
                                       'raw': 'private-source'}}})
    monkeypatch.setattr(q.prep, 'prepare', fail)
    out = tmp_path/'out'
    assert q.run(out, 'python-unittest') == 1
    row = report(out)
    detail = row['failure_diagnostic']
    assert detail['reason'] == 'fresh-ecc-joint-check-failed'
    assert detail['joint']['reason'] == 'ecc-pipeline-outcome'
    assert detail['joint']['pilot'] == {'red': 1, 'agent_exit': 125}
    assert detail['joint']['runner_failures']['dev'] == {'step': 'independent-session', 'reason': 'direct-ledger-mismatch'}
    assert 'private-source' not in json.dumps(row)


def test_qualification_branch_runs_full_offline_workflows_only():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    branch = 'opencode-v2-qualification-r1271f'
    maintenance = (root/'.github/workflows/quality-v2-maintenance.yml').read_text()
    final = (root/'.github/workflows/qualification-v2-final.yml').read_text()
    offline, live = maintenance.split('  gateway-native-live:', 1)
    assert offline.count(f"|| github.ref_name == '{branch}'") == 5
    assert branch in offline.split('jobs:', 1)[0]
    assert branch not in live
    assert final.count(f"|| \"$GITHUB_REF_NAME\" == '{branch}'") == 2
    assert branch in final.split('jobs:', 1)[0]

"""Verify the qualification controller's fail-closed reporting; no Docker/IA."""
import json
from pathlib import Path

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

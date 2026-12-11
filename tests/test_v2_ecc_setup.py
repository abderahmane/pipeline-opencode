"""R11.4 local setup: real bundled evidence, mocked Docker and scanners."""
from __future__ import annotations

import json
import sys

import pytest

from scripts import v2_ecc_launch as launch
from scripts import v2_ecc_setup as setup


class FakeDocker:
    missing: set[str] = set()

    def image(self, image):
        if image in self.missing:
            raise RuntimeError('image missing')


@pytest.fixture
def config(tmp_path, monkeypatch):
    row = json.loads((setup.ROOT / 'docs/v2/r113-profile.example.json').read_text())
    for key in ('source', 'task_file', 'out', 'monitor_directory'):
        row[key] = str(tmp_path / key)
    row['commit'] = 'a' * 40
    # Positive discovery tests exercise the original matching-policy contract.
    # The real current-policy rejection is tested independently below.
    historical = setup.read_historical_lock(setup.QUALIFIED / 'agent-image.lock.json', setup.QUALIFIED / 'seccomp.json')
    monkeypatch.setattr(setup, 'policy_key', lambda: historical['policy_key'])
    monkeypatch.setattr(setup, 'Docker', FakeDocker)
    monkeypatch.setattr(setup, 'scanner_candidates', lambda *_: [])
    monkeypatch.setattr(setup.local, 'endpoint', lambda *_: pytest.fail('unconfigured provider inspected'))
    return row


def test_bundled_evidence():
    path, seccomp = setup.QUALIFIED / 'agent-image.lock.json', setup.QUALIFIED / 'seccomp.json'
    row = setup.read_historical_lock(path, seccomp)
    assert row['status'] == 'QUALIFIED'
    assert len(row['images']) == 4
    assert row['policy_key'] != setup.policy_key()
    with pytest.raises(ValueError, match='reference-lock-context-mismatch'):
        setup.read_lock(path, seccomp)


def test_auto_detect_does_not_grant(config, tmp_path):
    proposal, report = setup.discover(config, home=tmp_path)
    assert proposal['scanner_sha256'] != config['scanner_sha256']
    assert proposal['scanner'] == config['scanner']
    assert proposal['source'] == config['source']
    assert proposal['provider'] == config['provider']
    assert report['status'] == 'BLOCKED'
    assert report['provider_called'] is False
    assert set(report['observed']['images_present']) == {'agent', 'helper', 'test', 'gateway', 'ecc'}
    assert 'provider-profile-not-configured' in {r['code'] for r in report['blockers']}


def test_missing_gateway_reported(config, monkeypatch, tmp_path):
    lock = setup.read_lock(setup.QUALIFIED / 'agent-image.lock.json', setup.QUALIFIED / 'seccomp.json')
    monkeypatch.setattr(FakeDocker, 'missing', {lock['images']['gateway']['image_id']})
    _, report = setup.discover(config, home=tmp_path)
    assert {'code': 'exact-image-missing-or-invalid', 'role': 'gateway',
            'image_id': lock['images']['gateway']['image_id']} in report['blockers']


def test_mac_linux_pin_is_blocked(config, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    _, report = setup.discover(config, home=tmp_path)
    assert 'scanner-platform-incompatible' in {r['code'] for r in report['blockers']}


def test_wrong_scanner_never_accepted(config, tmp_path, monkeypatch):
    binary = tmp_path / 'gitleaks'
    binary.write_bytes(b'\x7fELFfake')
    binary.chmod(0o700)
    monkeypatch.setattr(setup, 'scanner_candidates', lambda *_: [binary])
    proposal, report = setup.discover(config, home=tmp_path)
    assert proposal['scanner'] == config['scanner']
    assert report['status'] == 'BLOCKED'


def test_explicit_pin_not_replaced(config, tmp_path):
    config['scanner_sha256'] = 'a' * 64
    proposal, report = setup.discover(config, home=tmp_path)
    assert proposal['scanner_sha256'] == 'a' * 64
    assert 'scanner-pin-conflicts-with-lock' in {r['code'] for r in report['blockers']}


def test_missing_explicit_lock_not_replaced(config, tmp_path):
    config['lock'] = str(tmp_path / 'lock.json')
    proposal, report = setup.discover(config, home=tmp_path)
    assert proposal['lock'] == config['lock']
    assert 'qualified-lock-or-seccomp-invalid' in {r['code'] for r in report['blockers']}


def test_dry_run_and_apply(config, tmp_path):
    path = tmp_path / 'profile.json'
    raw = json.dumps(config).encode()
    path.write_bytes(raw)
    report, rc = setup.setup(path)
    assert rc == 1 and not report['profile_updated'] and path.read_bytes() == raw
    report, rc = setup.setup(path, apply=True)
    assert rc == 1 and report['profile_updated']
    actual = json.loads(path.read_bytes())
    assert actual['lock'] == str(setup.QUALIFIED / 'agent-image.lock.json')
    assert actual['source'] == config['source'] and actual['allow'] == config['allow']
    assert path.stat().st_mode & 0o777 == 0o600
    report, _ = setup.setup(path, apply=True)
    assert not report['profile_updated']


def test_modified_lock_refused(tmp_path):
    path = tmp_path / 'lock.json'
    path.write_bytes((setup.QUALIFIED / 'agent-image.lock.json').read_bytes() + b' ')
    with pytest.raises(ValueError, match='unknown-auto-lock'):
        setup.read_lock(path, setup.QUALIFIED / 'seccomp.json')


def test_launch_reports_safe_reason(config, tmp_path, monkeypatch, capsys):
    path = tmp_path / 'profile.json'
    path.write_text(json.dumps(config))
    monkeypatch.setattr(sys, 'argv', ['launch', 'check', '--config', str(path)])
    def fail(_):
        raise ValueError('scanner-identity')
    monkeypatch.setattr(launch.local, 'preflight', fail)
    assert launch.main() == 1
    assert json.loads(capsys.readouterr().out)['reason'] == 'scanner-identity'
    def private(_):
        raise ValueError('some private string')
    monkeypatch.setattr(launch.local, 'preflight', private)
    assert launch.main() == 1
    assert json.loads(capsys.readouterr().out)['reason'] == 'preflight-failed'


def test_profile_symlink_refused(tmp_path):
    path = tmp_path / 'profile'
    path.symlink_to(tmp_path / 'target')
    with pytest.raises(ValueError, match='profile-file-required'):
        setup.setup(path, apply=True)


def test_stale_policy_discovery_does_not_admit(config, monkeypatch, tmp_path):
    from opencode_pipeline.v2_image_lock import policy_key
    monkeypatch.setattr(setup, 'policy_key', policy_key)
    proposal, report = setup.discover(config, home=tmp_path)
    assert proposal['lock'] == config['lock']
    assert proposal['scanner_sha256'] == config['scanner_sha256']
    assert report['status'] == 'BLOCKED'
    assert 'qualified-lock-or-seccomp-invalid' in {r['code'] for r in report['blockers']}
    assert report['provider_called'] is False and report['production_ready'] is False

"""Operational CLI dispatch is tested without any remote or model access."""
from __future__ import annotations

import json

import pytest

from scripts import v2_r13_private_issue as cli


@pytest.fixture
def local(tmp_path, monkeypatch):
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, cli)
    tmp_path.chmod(0o700)
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    qualification = tmp_path / 'qualification'
    qualification.mkdir(mode=0o700)
    monkeypatch.setenv('GITLAB_TOKEN', 'forge-secret')
    monkeypatch.setenv('V2_FREELLMAPI_ADMIN_PASSWORD', 'admin-secret')
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.setattr(cli, 'Docker', lambda: object())
    monkeypatch.setattr(cli.evidence, 'reconcile', lambda *a: {'status': 'LOCAL_ACCOUNTING_PASS', 'free_proven': False})
    monkeypatch.setattr(cli.qualified, 'load', lambda *a: None)
    monkeypatch.setattr(cli.actions, 'settings', lambda env: {'base': 'https://gitlab.com'})
    monkeypatch.setattr(cli, 'GitLab', lambda *a: object())
    proposal = {'new_tests': ['tests/test_fix.py'], 'commit': 'a'*40}
    monkeypatch.setattr(cli.candidate, 'preview', lambda *a, **kw: proposal)
    calls = []

    class Admin:
        def __init__(self, port):
            assert port == 3001

        def login(self, password):
            assert password == 'admin-secret'
            calls.append('login')

    def run(*a, **kw):
        calls.append('run')
        assert kw['authorized'] and kw['confirm_free_only'] and kw['exclusive_gateway']
        assert kw['approved_sha256'] == cli.candidate.fingerprint(proposal)
        out = a[3]
        out.mkdir(mode=0o700)
        result = {'status': 'PASS', 'production_ready': False, 'published': False}
        cli.durable(out / 'gitlab-candidate.json', cli.candidate.encoded(result))
        return result

    monkeypatch.setattr(cli, 'Admin', Admin)
    monkeypatch.setattr(cli.candidate, 'run_private_live', run)
    args = ['--state-dir', str(state), '--run-name', 'case', '--issue', '10',
            '--qualification-dir', str(qualification), '--qualification-sha256', 'b'*64]
    consent = ['--approve', cli.candidate.fingerprint(proposal), '--confirm-free-only',
               '--exclusive-gateway', '--authorize-external-processing']
    return args, consent, state, proposal, calls


def test_preview_no_provider_or_mutation(local, capsys):
    args, _, state, proposal, calls = local
    assert cli.main([*args, 'preview']) == 0
    assert json.loads(capsys.readouterr().out)['proposal'] == proposal
    assert not calls and not list(state.iterdir())


def test_run_and_no_replay(local, monkeypatch, capsys):
    args, consent, state, _, calls = local
    assert cli.main([*args, 'run', *consent]) == 0
    assert calls == ['login', 'run']
    assert (state / 'case/private-live-invocation.json').exists()
    assert 'secret' not in capsys.readouterr().out
    monkeypatch.setenv('GITLAB_TOKEN', 'forge-secret')
    monkeypatch.setenv('V2_FREELLMAPI_ADMIN_PASSWORD', 'admin-secret')
    second = ['other' if v == 'case' else v for v in args]
    assert cli.main([*second, 'run', *consent]) == 2
    assert calls == ['login', 'run']


def test_stale_consent_refused_before_login(local):
    args, consent, state, proposal, calls = local
    proposal['commit'] = 'c'*40
    assert cli.main([*args, 'run', *consent]) == 2
    assert not calls and not list(state.iterdir())


def test_requires_tdd(local):
    args, _, state, proposal, calls = local
    proposal['new_tests'] = []
    assert cli.main([*args, 'preview']) == 2
    assert not calls and not list(state.iterdir())


def test_hosted_refused(local, monkeypatch):
    args, _, state, _, calls = local
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    assert cli.main([*args, 'preview']) == 2
    assert not calls and not list(state.iterdir())


def test_draft_requires_real_invocation_receipt(local):
    args, _, state, _, calls = local
    (state / 'case').mkdir(mode=0o700)
    assert cli.main([*args, 'preview-draft']) == 2
    assert not calls


def test_separate_draft_consent_and_tamper(local, monkeypatch, capsys):
    args, consent, state, _, calls = local
    assert cli.main([*args, 'run', *consent]) == 0
    capsys.readouterr()
    draft = {'after': 'd'*40, 'action': 'create-only-draft'}
    monkeypatch.setattr(cli.candidate, 'preview_publication', lambda *a, **kw: draft)

    def publish(*a, **kw):
        calls.append('publish')
        return {'status': 'PASS', 'published': True, 'publication': {'mr_url': 'https://gitlab.com/example/app/-/merge_requests/1'}}

    monkeypatch.setattr(cli.candidate, 'publish', publish)
    monkeypatch.setenv('GITLAB_TOKEN', 'forge-secret')
    assert cli.main([*args, 'preview-draft']) == 0
    assert json.loads(capsys.readouterr().out)['approve_sha256'] == cli.candidate.fingerprint(draft)
    assert calls == ['login', 'run']
    monkeypatch.setenv('GITLAB_TOKEN', 'forge-secret')
    assert cli.main([*args, 'publish-draft', '--approve', 'f'*64, '--authorize-draft-publication']) == 2
    assert calls == ['login', 'run']
    monkeypatch.setenv('GITLAB_TOKEN', 'forge-secret')
    assert cli.main([*args, 'publish-draft', '--approve', cli.candidate.fingerprint(draft), '--authorize-draft-publication']) == 0
    assert calls == ['login', 'run', 'publish']
    receipt = state / 'case/gitlab-candidate.json'
    receipt.write_text('{"status":"PASS","changed":true}')
    monkeypatch.setenv('GITLAB_TOKEN', 'forge-secret')
    assert cli.main([*args, 'preview-draft']) == 2
    assert calls == ['login', 'run', 'publish']


def test_failed_invocation_cannot_reuse_consent(local, monkeypatch):
    args, consent, _, _, calls = local

    def fail(*a, **kw):
        calls.append('failure')
        raise OSError('credential-must-not-appear')

    monkeypatch.setattr(cli.candidate, 'run_private_live', fail)
    assert cli.main([*args, 'run', *consent]) == 2
    monkeypatch.setenv('GITLAB_TOKEN', 'forge-secret')
    monkeypatch.setenv('V2_FREELLMAPI_ADMIN_PASSWORD', 'admin-secret')
    assert cli.main([*args, 'run', *consent]) == 2
    assert calls == ['login', 'failure']

"""Offline workflow admission and orchestration; no secrets or Docker required."""
import json
import subprocess
from pathlib import Path

import pytest

from scripts import v2_actions as a

BASE = {'GITLAB_NAMESPACE': 'example', 'GITLAB_TASKS_PROJECT': 'tasks',
        'GITLAB_REPOS': 'app:python:main,site:node', 'ALLOWED_AUTHORS': 'operator',
        'ISSUE_INPUT': '10', 'SONDE_INPUT': 'false', 'DRY_RUN_INPUT': 'true',
        'PUBLISH_INPUT': 'false', 'ALLOW_INPUT': 'app.py'}
ROW = {'iid': 10, 'state': 'opened', 'author': {'username': 'operator'},
       'title': 'Test', 'description': '## Description\nTest\n\n## Prompt\nFix app.py\n',
       'updated_at': '2026-01-01', 'labels': ['status::todo', 'repo::app']}


@pytest.mark.parametrize('tasks', ['tasks', 'example/tasks'])
def test_configured_issue_project(tasks):
    assert a.settings(BASE | {'GITLAB_TASKS_PROJECT': tasks})['tasks'] == 'example/tasks'


@pytest.mark.parametrize('patch,reason', [
    ({'state': 'closed'}, 'issue-not-open'),
    ({'author': {'username': 'other'}}, 'issue-author-not-allowed'),
    ({'description': 'no prompt'}, 'issue-prompt-required'),
    ({'labels': ['repo::app']}, 'issue-status-todo-required'),
    ({'labels': ['status::todo', 'repo::unknown']}, 'issue-single-configured-repo-required'),
    ({'labels': ['status::todo', 'repo::app', 'repo::site']}, 'issue-single-configured-repo-required'),
    ({'labels': ['status::todo', 'repo::site']}, 'v2-only-python-unittest-supported'),
])
def test_issue_refusals(patch, reason):
    with pytest.raises(ValueError, match=reason):
        a.select_issue(ROW | patch, a.settings(BASE), 10)


def test_repo_selection():
    assert a.select_issue(ROW, a.settings(BASE), 10) == ('app', 'example/app', 'main')


@pytest.mark.parametrize('allow', ['', 'tests/test_app.py', '../app.py', 'app.py,app.py', '.env'])
def test_disallow_scope(allow):
    with pytest.raises(ValueError, match='explicit-existing-edit-paths-required'):
        a.allowed_paths(BASE | {'ALLOW_INPUT': allow}, 'app')


def test_operator_scope_from_variable():
    assert a.allowed_paths(BASE | {'ALLOW_INPUT': '', 'V2_ALLOWED_PATHS': '{"app":["app.py"]}'}, 'app') == ('app.py',)


def test_readme_only_rejected():
    with pytest.raises(ValueError, match='target-has-no-python-unittest-files'):
        a.check_inventory({'README.md': 0o644}, ('README.md',))


def test_existing_scope_required():
    with pytest.raises(ValueError, match='allowed-file-not-in-target-commit'):
        a.check_inventory({'tests/test_app.py': 0o644}, ('app.py',))


def test_old_or_missing_resources_fail_closed(tmp_path):
    with pytest.raises(ValueError, match='qualified-v2-resources-missing'):
        a.admitted_resources(tmp_path)
    for n in ('agent-image.lock.json', 'agent-image.json', 'helper-image.json', 'test-image.json', 'gateway-image.json',
              'seccomp.json', 'registry.json', 'provider.json', 'gitleaks', 'ecc-source.zip', 'ecc-joint-evidence.zip'):
        (tmp_path / n).write_text('{}')
    with pytest.raises(ValueError, match='qualified-lock-stale-rebuild-required'):
        a.admitted_resources(tmp_path)


class FakeAPI:
    def __init__(self, *_):
        pass
    def request(self, path, **kwargs):
        if '/issues?' in path:
            return [ROW]
        if '/issues/' in path:
            return ROW
        if '/repository/branches?' in path or '/merge_requests?' in path:
            return []
        if '/repository/branches/' in path:
            return {'name': 'main', 'commit': {'id': 'a' * 40}}
        raise AssertionError(path)


def test_sonde_never_clones_or_calls_model(monkeypatch, tmp_path):
    monkeypatch.setattr(a, 'GitLab', FakeAPI)
    monkeypatch.setattr(a, 'clone_pinned', lambda *args: pytest.fail('clone in sonde'))
    monkeypatch.setattr(a, 'admitted_resources', lambda *args: pytest.fail('resources in sonde'))
    result = {}
    a.run(BASE | {'SONDE_INPUT': 'true'}, tmp_path, result, 'token', '')
    assert result == {'status': 'PASS', 'mode': 'sonde', 'candidate_issues': [10]}


def dry_setup(monkeypatch):
    monkeypatch.setattr(a, 'GitLab', FakeAPI)
    monkeypatch.setattr(a, 'clone_pinned', lambda *args: None)
    monkeypatch.setattr(a, 'inventory', lambda *args: {'app.py': 0o644, 'tests/test_app.py': 0o644})


def test_dry_run_never_pulls_or_calls_model(monkeypatch, tmp_path):
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'admitted_resources', lambda *args: pytest.fail('resources in dry run'))
    result = {}
    a.run(BASE, tmp_path, result, 'token', '')
    assert result['status'] == 'PASS' and result['provider_called'] is False and result['published'] is False


def test_live_missing_key_stops(monkeypatch, tmp_path):
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'admitted_resources', lambda *args: pytest.fail('resources without key'))
    with pytest.raises(ValueError, match='separate-opencode-key-required'):
        a.run(BASE | {'DRY_RUN_INPUT': 'false'}, tmp_path, {}, 'token', '')


def test_previous_branch_blocks_replay():
    class API:
        def request(self, _):
            return [{'name': 'opencode-v2/issue-10-abcdef'}]
    assert a.prior_publication(API(), 'example/app', 10)


def test_previous_mr_blocks_replay():
    class API:
        def request(self, path, **kwargs):
            return [] if '/repository/' in path else [{'source_branch': 'opencode-v2/issue-10-abcdef'}]
    assert a.prior_publication(API(), 'example/app', 10)


def test_live_invokes_real_ecc_cli_with_private_keys(monkeypatch, tmp_path):
    from scripts.ecc_v2_port import real_guidance
    from scripts import v2_ecc_evidence
    dry_setup(monkeypatch)
    res = tmp_path / 'resources'
    res.mkdir()
    (res / 'ecc-joint-evidence.zip').write_bytes(b'evidence')
    monkeypatch.setattr(a, 'RESOURCES', res)
    provider = {'provider': 'opencode', 'base_url': 'https://opencode.ai/inference/openai/v1', 'proxy_image': 'sha256:' + 'a' * 64}
    monkeypatch.setattr(a, 'admitted_resources', lambda _: ({}, res / 'gitleaks', {}, provider))
    monkeypatch.setattr(a, 'restore_images', lambda *args: None)
    monkeypatch.setattr(real_guidance, 'guidance', lambda *args: {})
    monkeypatch.setattr(v2_ecc_evidence, 'import_proof', lambda *args: None)
    monkeypatch.setattr(a, 'command', lambda *args, **kw: 'linux/x86_64/2' if kw.get('capture') else '')
    called = []
    def execute(args, **kwargs):
        if args[0] == 'docker':
            return subprocess.CompletedProcess(args, 0)
        called.append(args)
        assert args[1:4] == ['-m', 'scripts.v2_operator', 'ecc-issue-run']
        assert '--authorize-real-provider' in args and '--authorize-draft-publication' in args
        assert args[args.index('--model') + 1] == 'opencode/big-pickle'
        assert args[args.index('--project') + 1] == 'example/app'
        for flag, secret in (('--key-file', 'oc-key-secret'), ('--gitlab-key-file', 'gl-key-secret')):
            p = Path(args[args.index(flag) + 1])
            assert p.read_text() == secret and p.stat().st_mode & 0o777 == 0o600
            assert secret not in str(args) and secret not in str(kwargs['env'])
        return subprocess.CompletedProcess(args, 0, json.dumps({'status': 'PASS', 'published': True, 'test_exit': 0,
            'publication': {'mr_url': 'https://gitlab.com/example/app/-/merge_requests/1'}}).encode())
    monkeypatch.setattr(a.subprocess, 'run', execute)
    result = {}
    a.run(BASE | {'DRY_RUN_INPUT': 'false', 'PUBLISH_INPUT': 'true',
                  'V2_ECC_EVIDENCE_SHA256': a.sha(res / 'ecc-joint-evidence.zip')}, tmp_path, result,
          'gl-key-secret', 'oc-key-secret')
    assert len(called) == 1 and result['status'] == 'PASS' and result['published'] is True

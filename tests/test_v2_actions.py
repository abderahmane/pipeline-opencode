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
    ({'labels': ['repo::app']}, 'issue-status-todo-required'),
    ({'labels': ['status::todo', 'repo::unknown']}, 'issue-single-configured-repo-required'),
    ({'labels': ['status::todo', 'repo::app', 'repo::site']}, 'issue-single-configured-repo-required'),
])
def test_issue_refusals(patch, reason):
    with pytest.raises(ValueError, match=reason):
        a.select_issue(ROW | patch, a.settings(BASE), 10)


def test_repo_selection():
    assert a.select_issue(ROW | {'labels': ['status::todo', 'repo::site']}, a.settings(BASE), 10) == ('site', 'example/site', 'main')
    assert a.select_issue(ROW, a.settings(BASE), 10) == ('app', 'example/app', 'main')


@pytest.mark.parametrize('allow', ['tests/test_app.py', '../app.py', '.env'])
def test_disallow_scope(allow):
    with pytest.raises(ValueError, match='invalid-edit-paths'):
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
        if path=='user':
            return {'username':'operator'}
        if '/notes?' in path or '/resource_label_events?' in path:
            return []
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


@pytest.mark.parametrize('key,timeout,reason', [('token', '120', ''), ('', '120', 'selected-provider-api-credential-missing'),
                                                ('token', '901', 'invalid-test-timeout')])
def test_strict_dry_run_prevalidates_live_config(monkeypatch, tmp_path, key, timeout, reason):
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'admitted_resources', lambda *args: pytest.fail('resources in dry run'))
    result = {}
    env = BASE | {'V2_PREFLIGHT_LIVE_CONFIG': 'true', 'V2_TEST_TIMEOUT': timeout}
    if reason:
        with pytest.raises(ValueError, match=reason):
            a.run(env, tmp_path, result, 'token', key)
    else:
        a.run(env, tmp_path, result, 'token', key)
        assert result['live_config_preflight'] == 'LOCAL_CHECKS_PASS'
        assert result['provider_called'] is False and result['published'] is False


@pytest.mark.parametrize('key', ['token', 'other-key'])
def test_live_adapter_defers_key_validation_to_native_pipeline(monkeypatch, tmp_path, key):
    dry_setup(monkeypatch)
    def stop_before_live_resources(*args):
        raise ValueError('qualified-v2-resources-missing')
    monkeypatch.setattr(a, 'admitted_resources', stop_before_live_resources)
    with pytest.raises(ValueError, match='qualified-v2-resources-missing'):
        a.run(BASE | {'DRY_RUN_INPUT': 'false'}, tmp_path, {}, 'token', key)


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
    from scripts import v2_ecc_evidence
    from scripts.ecc_v2_port import real_guidance
    dry_setup(monkeypatch)
    res = tmp_path / 'resources'
    res.mkdir()
    (res / 'ecc-joint-evidence.zip').write_bytes(b'evidence')
    monkeypatch.setattr(a, 'RESOURCES', res)
    issue_api = FeedbackAPI()
    class API(FakeAPI):
        def request(self,path,body=None,**kwargs):
            if '/issues/' in path:
                return issue_api.request(path,body,**kwargs)
            return super().request(path,**kwargs)
    monkeypatch.setattr(a,'GitLab',API)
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
        assert args[args.index('--test-profile') + 1] == 'python-unittest'
        assert args[args.index('--new-file') + 1] == 'tests/test_added.py'
        assert args.count('--allow') == 2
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
                  'V2_ECC_EVIDENCE_SHA256': a.sha(res / 'ecc-joint-evidence.zip'),
                  'NEW_INPUT': 'tests/test_added.py'}, tmp_path, result,
          'gl-key-secret', 'oc-key-secret')
    assert len(called) == 1 and result['status'] == 'PASS' and result['published'] is True


def test_selected_repo_uses_its_own_test_profile(monkeypatch, tmp_path):
    class API(FakeAPI):
        def request(self, path, **kwargs):
            result = super().request(path, **kwargs)
            if '/issues/' in path and isinstance(result,dict):
                return result | {'labels': ['status::todo', 'repo::site']}
            return result
    monkeypatch.setattr(a, 'GitLab', API)
    monkeypatch.setattr(a, 'clone_pinned', lambda *args: None)
    monkeypatch.setattr(a, 'inventory', lambda *args: {'app.js': 0o644, 'app.test.js': 0o644})
    report = {}
    a.run(BASE | {'ALLOW_INPUT': 'app.js', 'V2_TEST_PROFILES': '{"site":"node-native"}'}, tmp_path, report, 'token', '')
    assert report['project'] == 'example/site' and report['test_profile'] == 'node-native'
    assert report['status'] == 'PASS' and report['provider_called'] is False


def test_batch_stops_before_retry_or_next_issue(monkeypatch, tmp_path):
    monkeypatch.setattr(a, 'GitLab', FakeAPI)
    monkeypatch.setattr(a, 'eligible_issues', lambda *args: [10, 11, 12])
    calls = []
    def run(env, temp, row, *_):
        calls.append((env['ISSUE_INPUT'], temp.name))
        if env['ISSUE_INPUT'] == '11':
            raise ValueError('qualified-v2-resources-missing')
        row.update(status='PASS', published=True)
    monkeypatch.setattr(a, 'run', run)
    report = {}
    a.dispatch(BASE | {'BATCH_INPUT': 'true', 'BATCH_LIMIT_INPUT': '3', 'ISSUE_INPUT': '', 'ALLOW_INPUT': ''},
               tmp_path, report, 'token', 'key')
    assert calls == [('10', 'issue-10'), ('11', 'issue-11')]
    assert report['status'] == 'BLOCKED' and report['published'] and report['remaining_issues'] == [12]


@pytest.mark.parametrize('updates,reason', [({'ISSUE_INPUT': '10'}, 'batch-incompatible-inputs'),
    ({'SONDE_INPUT': 'true'}, 'batch-incompatible-inputs'), ({'ALLOW_INPUT': 'x'}, 'batch-requires-per-project-allowlist'),
    ({'BATCH_LIMIT_INPUT': '0'}, 'positive-batch-limit-required')])
def test_batch_refuses_ambiguous_dispatch(tmp_path, updates, reason):
    with pytest.raises(ValueError, match=reason):
        a.dispatch(BASE | {'BATCH_INPUT': 'true', 'ISSUE_INPUT': '', 'ALLOW_INPUT': ''} | updates, tmp_path, {}, 'token', 'key')


class FeedbackAPI(FakeAPI):
    def __init__(self, fail=False, changed=False):
        self.row = ROW.copy()
        self.calls = []
        self.fail, self.changed = fail, changed
        if changed:
            self.row['description'] = 'changed'
    def request(self, path, body=None, **kwargs):
        if body is None:
            if '/notes?' in path or '/resource_label_events?' in path:
                return []
            return self.row.copy()
        self.calls.append((path, body, kwargs))
        if self.fail:
            raise ValueError('uncertain')
        if kwargs.get('method') == 'PUT':
            self.row['labels'] = [body['add_labels']] + [x for x in self.row['labels'] if x != body['remove_labels']]
            self.row['updated_at'] += '-updated'
        return self.row.copy()


@pytest.mark.parametrize('fail,changed,expected,count', [(False,False,'PASS',2), (True,False,'FAILED_OR_UNCERTAIN',1),
                                                            (False,True,'ISSUE_CHANGED',0)])
def test_feedback_only_for_unchanged_issue_no_replay(fail, changed, expected, count):
    cfg = a.settings(BASE)
    before = a.issue_snapshot(FeedbackAPI(), cfg['tasks'], 10, cfg['authors'])
    api = FeedbackAPI(fail, changed)
    status = a.published_feedback(api, cfg, 10, before, 'https://gitlab.com/example/app/-/merge_requests/1')
    assert status == expected and len(api.calls) == count
    if count:
        assert api.calls[0][1] == {'add_labels': 'status::to_test', 'remove_labels': 'status::todo'}
        assert api.calls[0][2]['method'] == 'PUT'


def test_automatic_scope_dry_run_no_manual_paths(monkeypatch, tmp_path):
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'admitted_resources', lambda *_: pytest.fail('resources in dry run'))
    report = {}
    a.run(BASE | {'ALLOW_INPUT': '', 'NEW_INPUT': ''}, tmp_path, report, 'token', '')
    assert report['status'] == 'PASS' and report['scope_mode'] == 'automatic'
    assert report['editable_count'] == 1 and report['new_files'] == []


def test_issue_10_node_test_creation_no_manual_scope(monkeypatch, tmp_path):
    row = ROW | {'labels': ['status::todo', 'repo::site'],
                 'description': '## Prompt\nAjouter un test unitaire à une fonction pure existante.'}
    class API(FakeAPI):
        def request(self, path, **kwargs):
            if '/notes?' in path or '/resource_label_events?' in path:
                return []
            return row if '/issues/' in path else super().request(path, **kwargs)
    monkeypatch.setattr(a, 'GitLab', API)
    monkeypatch.setattr(a, 'clone_pinned', lambda *_: None)
    monkeypatch.setattr(a, 'inventory', lambda *_: {'package.json': 0o644, 'src/calc.js': 0o644,
                                                   'test/calc.test.js': 0o644})
    monkeypatch.setattr(a, 'admitted_resources', lambda *_: pytest.fail('resources in dry run'))
    report = {}
    a.run(BASE | {'ALLOW_INPUT': '', 'NEW_INPUT': ''}, tmp_path, report, 'token', '')
    assert report['status'] == 'PASS' and report['test_profile'] == 'node'
    assert report['scope_mode'] == 'automatic' and report['editable_count'] == 1
    assert report['new_files'] == ['test/issue_10.test.js']


def test_explicit_scope_still_authoritative(monkeypatch, tmp_path):
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'derive_scope', lambda *_: pytest.fail('explicit scope widened'))
    report = {}
    a.run(BASE, tmp_path, report, 'token', '')
    assert report['scope_mode'] == 'explicit' and report['editable_count'] == 1


def test_automatic_scope_excludes_protected_paths():
    from opencode_pipeline.v2_auto_scope import derive
    files = {p: 0o644 for p in ('src/calc.js', 'README.md', 'tests/calc.test.js', 'package.json',
             '.github/workflows/ci.yml', '.env', 'opencode.json', 'src/a*.js', 'vendor/lib.js',
             'node_modules/foo.js', 'src/conftest.py', 'src/sitecustomize.py', 'dist/out.js')}
    files['src/executable.js'] = 0o755
    paths, new = derive(files, 'node', 10, 'Fix calc')
    assert paths == ('README.md', 'src/calc.js') and new == ()


def test_automatic_scope_rejects_unsafe_new_path():
    from opencode_pipeline.v2_auto_scope import derive
    with pytest.raises(ValueError, match='v2-new-file-path-refused'):
        derive({'src/app.js': 0o644}, 'node', 10, 'Create `../escape.js`')


def test_automatic_named_new_source():
    from opencode_pipeline.v2_auto_scope import derive
    assert derive({'src/app.js': 0o644}, 'node', 10, 'Créer le fichier `src/helper.js`') == (
        ('src/app.js',), ('src/helper.js',))


def test_automatic_scope_respects_native_size_limit():
    from opencode_pipeline.v2_auto_scope import derive
    files = {f'src/{i:05d}_'+('x'*80)+'.js': 0o644 for i in range(200)}
    with pytest.raises(ValueError, match='automatic-edit-scope-too-large'):
        derive(files, 'node', 10, 'Fix source')


def test_automatic_scope_refuses_empty():
    from opencode_pipeline.v2_auto_scope import derive
    with pytest.raises(ValueError, match='automatic-edit-scope-empty'):
        derive({'package.json': 0o644}, 'node', 10, 'Fix source')


def test_issue_body_without_formal_prompt_heading():
    assert a.select_issue(ROW | {'description': 'Fix app.py'}, a.settings(BASE), 10) == ('app', 'example/app', 'main')


def test_optional_scope_and_duplicate_paths():
    assert a.allowed_paths(BASE | {'ALLOW_INPUT': ''}, 'app') == ()
    assert a.allowed_paths(BASE | {'ALLOW_INPUT': 'app.py,app.py'}, 'app') == ('app.py',)


def test_pagination_admits_more_than_one_hundred_issues():
    from urllib.parse import parse_qs, urlsplit
    class API:
        def request(self, path):
            if path=='user':
                return {'username':'operator'}
            if '/notes?' in path or '/resource_label_events?' in path:
                return []
            page = int(parse_qs(urlsplit(path).query)['page'][0])
            return [ROW | {'iid': n} for n in (range(1,101) if page == 1 else (101,102))]
    assert a.eligible_issues(API(), a.settings(BASE)) == list(range(1,103))


def test_prior_publication_on_second_page():
    class API:
        def request(self, path):
            if 'page=2' in path:
                return [{'name': 'opencode-v2/issue-10-abcdef'}]
            return [{'name': 'unrelated-' + str(i)} for i in range(100)]
    assert a.prior_publication(API(), 'example/app', 10)


def test_pagination_stops_if_server_repeats_page():
    class API:
        def request(self, path):
            return [{'iid': n} for n in range(100)]
    with pytest.raises(ValueError, match='gitlab-pagination-not-advancing'):
        list(a.paged_rows(API(), 'projects/example/issues', {}))


def test_operator_can_choose_batch_larger_than_three(monkeypatch, tmp_path):
    monkeypatch.setattr(a, 'GitLab', FakeAPI)
    monkeypatch.setattr(a, 'eligible_issues', lambda *_: [1,2,3,4,5,6])
    monkeypatch.setattr(a, 'run', lambda env, temp, row, *_: row.update(status='PASS', published=False))
    report = {}
    a.dispatch(BASE | {'BATCH_INPUT':'true','BATCH_LIMIT_INPUT':'5','ISSUE_INPUT':'','ALLOW_INPUT':''},
               tmp_path, report, 'token', 'key')
    assert report['selected_issues'] == [1,2,3,4,5]
    assert report['status'] == 'PASS' and len(report['results']) == 5


def test_unstructured_issue_uses_body_for_automatic_new_path(monkeypatch, tmp_path):
    row = ROW | {'description': 'Create `src/helper.py`'}
    class API(FakeAPI):
        def request(self, path, **kwargs):
            if '/notes?' in path or '/resource_label_events?' in path:
                return []
            return row if '/issues/' in path else super().request(path, **kwargs)
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'GitLab', API)
    report = {}
    a.run(BASE | {'ALLOW_INPUT': ''}, tmp_path, report, 'token', '')
    assert report['new_files'] == ['src/helper.py'] and report['status'] == 'PASS'


@pytest.mark.parametrize('issue_input', ['', '  '])
def test_automatic_issue_selects_oldest_admissible(monkeypatch, tmp_path, issue_input):
    class API(FakeAPI):
        def request(self, path, **kwargs):
            if '/issues?' in path:
                return [ROW | {'iid': 15}, ROW | {'iid': 7}, ROW | {'iid': 1, 'author': {'username': 'other'}},
                        ROW | {'iid': 2, 'labels': ['status::done', 'repo::app']}]
            if '/notes?' in path or '/resource_label_events?' in path:
                return []
            if '/issues/' in path:
                assert path.endswith('/7')
                return ROW | {'iid': 7}
            return super().request(path, **kwargs)
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'GitLab', API)
    report = {}
    a.dispatch(BASE | {'ISSUE_INPUT': issue_input}, tmp_path, report, 'token', '')
    assert report['issue'] == 7 and report['status'] == 'PASS'
    assert report['provider_called'] is False


def test_automatic_no_work_is_success_without_resources(monkeypatch, tmp_path):
    class API(FakeAPI):
        def request(self, path, **kwargs):
            assert '/issues?' in path
            return []
    monkeypatch.setattr(a, 'GitLab', API)
    monkeypatch.setattr(a, 'clone_pinned', lambda *_: pytest.fail('clone when queue empty'))
    report = {}
    a.dispatch(BASE | {'ISSUE_INPUT': '', 'DRY_RUN_INPUT': 'false'}, tmp_path, report, 'token', '')
    assert report == {'status': 'PASS', 'mode': 'no_work', 'provider_called': False, 'published': False}


def test_explicit_issue_still_overrides_automatic_selection(monkeypatch, tmp_path):
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'eligible_issues', lambda *_: pytest.fail('unexpected listing'))
    report = {}
    a.dispatch(BASE, tmp_path, report, 'token', '')
    assert report['issue'] == 10 and report['status'] == 'PASS'


def test_v1_auth_json_selected_provider_and_explicit_precedence():
    env = {'OPENCODE_AUTH_JSON': json.dumps({'opencode': {'type': 'api', 'key': 'zen-key'},
                                            'google': {'type': 'api', 'key': 'other-key'}})}
    assert a.provider_api_key(env, '', 'opencode/big-pickle') == 'zen-key'
    assert a.provider_api_key(env, '', 'google/gemini') == 'other-key'
    assert a.provider_api_key(env, 'explicit-key', 'opencode/big-pickle') == 'explicit-key'


@pytest.mark.parametrize('auth,reason', [('', 'selected-provider-api-credential-missing'),
    ('{"google":{"type":"api","key":"other"}}', 'selected-provider-api-credential-missing'),
    ('{"opencode":{"type":"oauth","access":"other"}}', 'selected-provider-api-credential-missing'),
    ('{invalid', 'opencode-auth-json-invalid')])
def test_missing_or_wrong_credential_does_not_trigger_preparation(monkeypatch, tmp_path, auth, reason):
    dry_setup(monkeypatch)
    from scripts import v2_actions_prepare
    monkeypatch.setattr(v2_actions_prepare, 'prepare', lambda *a, **kw: pytest.fail('preparation without key'))
    with pytest.raises(ValueError, match=reason):
        a.run(BASE | {'DRY_RUN_INPUT':'false', 'V2_AUTO_PREPARE':'true', 'OPENCODE_AUTH_JSON': auth},
              tmp_path, {}, 'gitlab-key', '')


def test_auto_prepare_receives_v1_api_key_in_private_file(monkeypatch, tmp_path):
    dry_setup(monkeypatch)
    from scripts import v2_actions_prepare
    def stop(*args, **kwargs):
        assert (tmp_path / 'provider.key').read_text() == 'zen-key'
        assert (tmp_path / 'provider.key').stat().st_mode & 0o777 == 0o600
        assert (tmp_path / 'gitlab.key').read_text() == 'gitlab-key'
        raise ValueError('test-stop-before-build')
    monkeypatch.setattr(v2_actions_prepare, 'prepare', stop)
    env = BASE | {'DRY_RUN_INPUT':'false', 'V2_AUTO_PREPARE':'true',
                  'OPENCODE_AUTH_JSON':'{"opencode":{"type":"api","key":"zen-key"}}'}
    with pytest.raises(ValueError, match='test-stop-before-build'):
        a.run(env, tmp_path, {}, 'gitlab-key', '')


def test_workflow_entrypoint_reads_existing_secret_without_inheriting_it(monkeypatch, tmp_path, capsys):
    auth = '{"opencode":{"type":"api","key":"dummy-zen-secret-1234"}}'
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GITLAB_TOKEN', 'dummy-gitlab-secret-1234')
    monkeypatch.setenv('OPENCODE_API_KEY', '')
    monkeypatch.setenv('OPENCODE_AUTH_JSON', auth)
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    def dispatch(env, temp, report, token, key):
        assert token == 'dummy-gitlab-secret-1234'
        assert a.provider_api_key(env, key, 'opencode/big-pickle') == 'dummy-zen-secret-1234'
        assert 'OPENCODE_AUTH_JSON' not in a.os.environ
        assert 'OPENCODE_AUTH_JSON' not in a.clean_env()
        report.update(status='PASS')
    monkeypatch.setattr(a, 'dispatch', dispatch)
    # main() intentionally tightens the runner's umask; restore it in pytest.
    previous_umask = a.os.umask(0o077)
    try:
        assert a.main() == 0
    finally:
        a.os.umask(previous_umask)
    assert 'dummy-zen-secret-1234' not in capsys.readouterr().out
    assert 'dummy-gitlab-secret-1234' not in (tmp_path / 'pipeline-v2-summary.json').read_text()


@pytest.mark.parametrize('feedback,publish,child_pass', [
    (None, True, True), ('false', True, True), ('true', True, True),
    ('true', False, True), ('false', True, False),
])
@pytest.mark.parametrize('image_policy', ['off', 'on', 'missing-proof'])
def test_automatic_live_without_qualification_calls_runtime_ecc(monkeypatch, tmp_path, feedback, publish, child_pass, image_policy):
    from scripts import v2_actions_cache, v2_actions_prepare, v2_ecc_evidence
    from scripts.ecc_v2_port import real_guidance
    dry_setup(monkeypatch)
    issue_api = FeedbackAPI()
    class API(FakeAPI):
        def request(self, path, body=None, **kwargs):
            if '/issues/' in path:
                return issue_api.request(path, body, **kwargs)
            assert body is None
            return super().request(path, **kwargs)
    monkeypatch.setattr(a, 'GitLab', API)
    provider = {'provider': 'opencode', 'base_url': 'https://opencode.ai/inference/openai/v1', 'proxy_image': 'sha256:'+'a'*64}
    def forbid(*args, **kwargs):
        pytest.fail('qualification gate in automatic live run')
    def prepare(resources, profile, provider_name, url, stage, **kw):
        assert kw['qualification'] is False
        assert kw['scan_runtime'] is (image_policy != 'off')
        resources.mkdir()
        proxy = resources/'build-contexts/proxy'
        proxy.mkdir(parents=True)
        (proxy/'allowlist.txt').write_text('opencode.ai\n')
        stage('runtime-resources-prepared')
        return {'lock': 'a'*64, 'qualification': 'IMAGES_ONLY' if image_policy == 'on' else 'NOT_PERFORMED'}
    monkeypatch.setattr(v2_actions_prepare, 'prepare', prepare)
    monkeypatch.setattr(a, 'runtime_resources', lambda r: ({'content_key': 'a'*64}, r/'gitleaks', {}, provider))
    monkeypatch.setattr(a, 'admitted_resources', forbid)
    monkeypatch.setattr(v2_ecc_evidence, 'import_proof', forbid)
    monkeypatch.setattr(v2_actions_cache, 'restore', forbid)
    monkeypatch.setattr(real_guidance, 'guidance', lambda *args: {})
    monkeypatch.setattr(a, 'restore_images', lambda *args, **kw: None)
    monkeypatch.setattr(a, 'command', lambda *args, **kw: 'linux/x86_64/2' if kw.get('capture') else '')
    called = []
    def execute(args, **kwargs):
        if args[0] == 'docker':
            return subprocess.CompletedProcess(args, 0)
        called.append(args)
        assert args[1:4] == ['-m', 'scripts.v2_operator', 'issue-run']
        assert '--runtime-unqualified' in args and '--ecc-source' in args
        assert '--ecc-joint-evidence' not in args and '--ecc-evidence-sha256' not in args
        assert '--authorize-real-provider' in args
        assert ('--authorize-draft-publication' in args) == publish
        result = {'status': 'PASS' if child_pass else 'FAIL',
                  'published': publish and child_pass, 'test_exit': 0 if child_pass else 1,
                  'native_ecc_hooks_requested': True}
        if result['published']:
            result['publication'] = {'mr_url': 'https://gitlab.com/example/app/-/merge_requests/1'}
        return subprocess.CompletedProcess(args, 0 if child_pass else 1, json.dumps(result).encode())
    monkeypatch.setattr(a.subprocess, 'run', execute)
    result = {}
    env = BASE | {'DRY_RUN_INPUT': 'false', 'V2_AUTO_PREPARE': 'true',
                  'PUBLISH_INPUT': str(publish).lower()}
    if feedback is not None:
        env['FEEDBACK_INPUT'] = feedback
    env['V2_REQUIRE_QUALIFIED_IMAGES'] = str(image_policy != 'off').lower()
    if image_policy == 'missing-proof':
        with pytest.raises(ValueError, match='runtime-image-qualification-required'):
            a.run(env, tmp_path, result, 'gl-key-secret', 'oc-key-secret')
        assert called == [] and issue_api.calls == []
        return
    if child_pass:
        a.run(env, tmp_path, result, 'gl-key-secret', 'oc-key-secret')
        assert result['status'] == 'PASS'
    else:
        with pytest.raises(ValueError, match='real-v2-run-failed'):
            a.run(env, tmp_path, result, 'gl-key-secret', 'oc-key-secret')
    assert len(called) == 1
    assert result['qualification']['status'] == ('IMAGES_ONLY' if image_policy == 'on' else 'NOT_PERFORMED')
    assert result['native_ecc_hooks_requested'] is True
    assert result['published'] is (publish and child_pass)
    if publish and child_pass:
        assert result['issue_feedback'] == 'PASS'
        assert issue_api.row['labels'] == ['status::to_test', 'repo::app']
        assert issue_api.row['state'] == 'opened'
        assert len(issue_api.calls) == 3
        assert issue_api.calls[0][1]['add_labels'] == 'status::in_progress'
        assert issue_api.calls[1][1]['add_labels'] == 'status::to_test'
        assert issue_api.calls[2][0].endswith('/notes')
    else:
        assert 'issue_feedback' not in result
        if publish:
            assert issue_api.row['labels'] == ['status::error','repo::app']
            assert issue_api.calls[0][1]['add_labels'] == 'status::in_progress'
            assert issue_api.calls[1][1]['add_labels'] == 'status::error'
        else:
            assert issue_api.row['labels'] == ROW['labels']
            assert issue_api.calls == []


def test_reports_after_status_transition(monkeypatch, tmp_path):
    from opencode_pipeline import v2_test_sandbox
    from scripts import v2_actions_prepare
    from scripts.ecc_v2_port import real_guidance
    dry_setup(monkeypatch)
    issue_api = FeedbackAPI()
    class API(FakeAPI):
        def request(self, path, body=None, **kwargs):
            if '/issues/' in path:
                return issue_api.request(path, body, **kwargs)
            return super().request(path, **kwargs)
    monkeypatch.setattr(a, 'GitLab', API)
    provider = {'provider':'opencode','base_url':'https://opencode.ai/inference/openai/v1','proxy_image':'sha256:'+'a'*64}
    def prepare(resources, profile, provider_name, url, stage, **kw):
        resources.mkdir()
        proxy = resources/'build-contexts/proxy'
        proxy.mkdir(parents=True)
        (proxy/'allowlist.txt').write_text('opencode.ai\n')
        return {'lock':'a'*64,'qualification':'NOT_PERFORMED'}
    monkeypatch.setattr(v2_actions_prepare,'prepare',prepare)
    monkeypatch.setattr(a,'runtime_resources',lambda r:({'content_key':'a'*64},r/'gitleaks',{},provider))
    monkeypatch.setattr(a,'restore_images',lambda *args,**kw:None)
    monkeypatch.setattr(real_guidance,'guidance',lambda *args:{})
    monkeypatch.setattr(a,'command',lambda *args,**kw:'linux/x86_64/2' if kw.get('capture') else '')
    monkeypatch.setattr(v2_test_sandbox,'scan_output',lambda *a,**k:None)
    def execute(args,**kwargs):
        if args[0]=='docker':
            return subprocess.CompletedProcess(args,0)
        assert json.loads(args[args.index('--review-options')+1])['review']
        result={'status':'PASS','published':True,'test_exit':0,
                'publication':{'mr_url':'https://gitlab.com/example/app/-/merge_requests/1'},
                'test_reports':[{'kind':'tests','status':'PASS','text':'actual tests'}],
                'review_reports':[{'kind':'review','status':'COMPLETED','text':'actual review'},
                                  {'kind':'security','status':'UNAVAILABLE','reason':'AgentExit'}]}
        return subprocess.CompletedProcess(args,0,json.dumps(result).encode())
    monkeypatch.setattr(a.subprocess,'run',execute)
    result={}
    a.run(BASE|{'DRY_RUN_INPUT':'false','V2_AUTO_PREPARE':'true','PUBLISH_INPUT':'true'},tmp_path,result,'gl-key-secret','oc-key-secret')
    assert result['status']=='PASS' and result['issue_feedback']=='PASS'
    assert result['reports_feedback']=={'posted':3,'expected':3}
    assert issue_api.calls[0][2]['method']=='PUT'
    assert 'actual tests' in issue_api.calls[3][1]['body']
    assert 'actual review' in issue_api.calls[4][1]['body']
    assert 'UNAVAILABLE' in issue_api.calls[5][1]['body']


@pytest.mark.parametrize('timeout', ['0', '301', '480'])
def test_live_invalid_test_timeout_rejected_before_forge(tmp_path, monkeypatch, timeout):
    monkeypatch.setattr(a, 'GitLab', lambda *args: pytest.fail('unexpected forge access'))
    with pytest.raises(ValueError, match='invalid-test-timeout'):
        a.run(BASE | {'DRY_RUN_INPUT': 'false', 'V2_TEST_TIMEOUT': timeout}, tmp_path, {}, 'token', 'key')


@pytest.mark.parametrize('env', [
    {'MODEL_DEV': 'freellmapi/model'},
    {'ECC_MODEL_REVIEW': 'omniroute/groq/model'},
    {'ECC_MODEL_SECURITY': 'freellmapi/model'},
    {'MODEL_FIX': 'omniroute/groq/model'},
])
def test_unqualified_gateway_refused_before_credentials_or_resources(monkeypatch, tmp_path, env):
    dry_setup(monkeypatch)
    monkeypatch.setattr(a, 'provider_api_key', lambda *args: pytest.fail('credential selection'))
    monkeypatch.setattr(a, 'admitted_resources', lambda *args: pytest.fail('resources'))
    with pytest.raises(ValueError, match='external-gateway-not-qualified'):
        a.run(BASE | {'DRY_RUN_INPUT': 'false'} | env, tmp_path, {}, 'token', 'fixture')

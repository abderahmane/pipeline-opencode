"""Remote admission contract with fake GitLab and real local Git/test runner."""
from __future__ import annotations

import json

import pytest

from opencode_pipeline import v2_real_git as real
from scripts import v2_qualified_runtime as qualified
from scripts import v2_r13_gitlab_candidate as candidate
from tests.test_v2_r13_issue_controller import context as context

ENV = {'GITLAB_NAMESPACE': 'example', 'GITLAB_TASKS_PROJECT': 'tasks',
       'GITLAB_REPOS': 'app:python:main,site:node', 'ALLOWED_AUTHORS': 'operator',
       'ALLOW_INPUT': 'app.py'}


class Forge:
    base = 'https://gitlab.com'

    def __init__(self, commit):
        self.commit = commit
        self.issue = {'iid': 10, 'state': 'opened', 'author': {'username': 'operator'},
                      'title': 'Fix value', 'description': '## Description\nTest\n\n## Prompt\nFix app.py\n',
                      'updated_at': '2026-01-01', 'labels': ['status::todo', 'repo::app']}
        self.notes = []
        self.label_events = []

    def request(self, path, body=None, **kwargs):
        assert body is None and kwargs in ({}, {'missing': False})
        if '/notes?' in path:
            return self.notes
        if '/resource_label_events?' in path:
            return self.label_events
        if path == 'user':
            return {'username': 'pipeline'}
        if path == 'projects/example%2Ftasks/issues/10':
            return self.issue.copy()
        if path in ('projects/example%2Fapp/repository/branches/main', 'projects/example%2Fsite/repository/branches/main'):
            return {'name': 'main', 'commit': {'id': self.commit}}
        raise AssertionError(path)


@pytest.fixture
def remote(context, monkeypatch):
    source, commit, out, options, events, state = context
    forge = Forge(commit)
    spec = qualified.Qualification(options['qualification'].directory, 'a' * 64)
    kwargs = dict(token='gitlab-credential', key=options['key'], send=options['send'], quota=None,
                  qualification=spec, authorized=True, confirm_free_only=True)
    out.parent.chmod(0o700)
    def clone(dest, temp, cfg, project, target, token, pinned):
        assert cfg == {'base': forge.base} and project == 'example/app' and target == 'main'
        assert token == 'gitlab-credential' and pinned == commit
        real.git(source, 'clone', '--bare', str(source), str(dest))
    monkeypatch.setattr(candidate.actions, 'clone_pinned', clone)
    admission = candidate.preview(forge, ENV, 10, qualification=spec)
    kwargs['approved_sha256'] = candidate.fingerprint(admission)
    return forge, out, kwargs, admission, events, state


def test_real_local_candidate_from_remote_issue(remote):
    forge, out, kwargs, admission, events, _ = remote
    result = candidate.run(forge, ENV, 10, out, **kwargs)
    assert result['status'] == 'PASS' and result['remote_current']
    assert events == ['developer', 'tests', 'auditor']
    assert result['commit_before'] == admission['commit']
    assert result['commit_after'] != admission['commit']
    assert not any(result[k] for k in ('published', 'production_ready', 'live_admission',
                                      'free_proven', 'gitlab_issue_qualified', 'tdd_cycle_qualified'))
    assert (out / 'review.bundle').is_file()
    assert json.loads((out / 'gitlab-admission.json').read_text()) == admission
    assert json.loads((out / 'gitlab-candidate.json').read_text()) == result
    assert 'gitlab-credential' not in (out / 'gitlab-candidate.json').read_text()
    assert (out / 'gitlab-candidate.json').stat().st_mode & 0o077 == 0
    assert forge.commit == admission['commit']


@pytest.mark.parametrize('override', [{'authorized': False}, {'confirm_free_only': False},
    {'approved_sha256': 'b' * 64}, {'calls': 13}, {'test_timeout': 121},
    {'key': 'gitlab-credential'}])
def test_refuses_changed_consent(remote, override):
    forge, out, kwargs, _, events, _ = remote
    with pytest.raises(ValueError, match='gitlab-candidate-'):
        candidate.run(forge, ENV, 10, out, **(kwargs | override))
    assert not events and not out.exists()


@pytest.mark.parametrize('change', ['commit', 'description', 'scope', 'author', 'label', 'provenance', 'new'])
def test_refuses_remote_or_scope_change(remote, change):
    forge, out, kwargs, _, events, _ = remote
    env = ENV.copy()
    if change == 'commit':
        forge.commit = 'b' * 40
    elif change == 'description':
        forge.issue['description'] += ' changed'
    elif change == 'scope':
        env['ALLOW_INPUT'] = 'other.py'
    elif change == 'author':
        forge.issue['author'] = {'username': 'untrusted'}
    elif change == 'label':
        forge.issue['labels'] = ['status::todo', 'repo::site']
    elif change == 'provenance':
        forge.notes = [{'system': True, 'body': 'changed the description', 'author': {'username': 'intruder'}}]
        env['ISSUE_PROVENANCE_CHECK'] = 'false'
    elif change == 'new':
        env['NEW_INPUT'] = 'other.py'
    with pytest.raises(ValueError):
        candidate.run(forge, env, 10, out, **kwargs)
    assert not events and not out.exists()


def test_target_moved_during_clone(remote, monkeypatch):
    forge, out, kwargs, _, events, _ = remote
    clone = candidate.actions.clone_pinned
    def moving(*args):
        clone(*args)
        forge.commit = 'b' * 40
    monkeypatch.setattr(candidate.actions, 'clone_pinned', moving)
    with pytest.raises(ValueError, match='remote-moved-before-model'):
        candidate.run(forge, ENV, 10, out, **kwargs)
    assert not events and not out.exists()


@pytest.mark.parametrize('change', ['commit', 'closed'])
def test_target_or_issue_moved_after_local_tests(remote, monkeypatch, change):
    forge, out, kwargs, _, events, _ = remote
    run = candidate.controller.run
    def moving(*args, **kw):
        result = run(*args, **kw)
        if change == 'closed':
            forge.issue['state'] = 'closed'
        else:
            forge.commit = 'b' * 40
        return result
    monkeypatch.setattr(candidate.controller, 'run', moving)
    result = candidate.run(forge, ENV, 10, out, **kwargs)
    assert events == ['developer', 'tests', 'auditor']
    assert result['status'] == 'BLOCKED' and not result['remote_current']
    assert not (out / 'review.bundle').exists()
    assert not result['published']


def test_hosted_pilot_never_admitted(remote, monkeypatch):
    forge, out, kwargs, _, events, _ = remote
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    with pytest.raises(ValueError, match='gitlab-candidate-authorization'):
        candidate.run(forge, ENV, 10, out, **kwargs)
    assert not events and not out.exists()


@pytest.fixture
def ready(remote, monkeypatch):
    from urllib.parse import unquote

    from opencode_pipeline import v2_real_publish

    forge, out, kwargs, admission, events, _ = remote
    result = candidate.run(forge, ENV, 10, out, **kwargs)
    writes = []
    branches = {'main': admission['commit']}
    original = forge.request
    def request(path, body=None, **kw):
        if '/repository/branches/' in path:
            name = unquote(path.split('/repository/branches/')[1])
            if name not in branches and kw.get('missing'):
                return None
            return {'name': name, 'commit': {'id': branches[name]}}
        if path.endswith('/merge_requests'):
            writes.append(('mr', body))
            return {'iid': 31}
        if path.endswith('/merge_requests/31'):
            body = writes[-1][1]
            return {'iid': 31, 'state': 'opened', 'draft': True,
                    'source_branch': body['source_branch'], 'target_branch': body['target_branch'],
                    'sha': result['commit_after'], 'web_url': 'https://gitlab.com/example/app/-/merge_requests/31'}
        return original(path, body, **kw)
    forge.request = request
    def push(repo, base, project, branch, commit, token):
        assert base == forge.base and project == 'example/app' and token == 'gitlab-credential'
        assert branch not in branches
        assert real.git(repo, 'rev-parse', 'HEAD').decode().strip() == commit
        writes.append(('push', commit))
        branches[branch] = commit
    monkeypatch.setattr(v2_real_publish, 'push_new', push)
    return forge, out, kwargs, result, writes, branches, events


def publication_args(ready):
    forge, out, kwargs, *_ = ready
    proposal = candidate.preview_publication(forge, ENV, 10, out, qualification=kwargs['qualification'])
    return dict(qualification=kwargs['qualification'], token=kwargs['token'], authorized=True,
                approved_sha256=candidate.fingerprint(proposal))


def test_explicit_draft_only_publication(ready):
    forge, out, _, result, writes, _, events = ready
    args = publication_args(ready)
    assert not writes
    published = candidate.publish(forge, ENV, 10, out, **args)
    assert published['status'] == 'PASS' and published['published'] is True
    assert published['production_ready'] is False and published['live_admission'] is False
    assert published['gitlab_issue_qualified'] is False and published['free_proven'] is False
    assert [entry[0] for entry in writes] == ['push', 'mr']
    assert writes[1][1]['title'].startswith('Draft:')
    assert published['publication']['after'] == result['commit_after']
    assert events == ['developer', 'tests', 'auditor']
    with pytest.raises(ValueError):
        candidate.publish(forge, ENV, 10, out, **args)
    assert len(writes) == 2


@pytest.mark.parametrize('fault', ['consent', 'authorization', 'issue', 'target', 'dirty', 'proof', 'bundle', 'branch', 'hosted'])
def test_publication_refuses_without_writes(ready, monkeypatch, fault):
    forge, out, _, result, writes, branches, _ = ready
    args = publication_args(ready)
    if fault == 'consent':
        args['approved_sha256'] = 'b' * 64
    elif fault == 'authorization':
        args['authorized'] = False
    elif fault == 'issue':
        forge.issue['description'] += 'changed'
    elif fault == 'target':
        branches['main'] = 'b' * 40
    elif fault == 'dirty':
        (out/'candidate/app.py').write_text('value = 99\n')
    elif fault == 'proof':
        path = out/'qualification.json'
        row = json.loads(path.read_text())
        row['review_reports'] = []
        path.write_text(json.dumps(row))
    elif fault == 'bundle':
        (out/'review.bundle').write_bytes(b'invalid')
    elif fault == 'branch':
        branches['opencode-v2/issue-10-' + result['commit_after'][:16]] = result['commit_after']
    else:
        monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    with pytest.raises((ValueError, OSError)):
        candidate.publish(forge, ENV, 10, out, **args)
    assert not writes
    assert not (out/'publication-intent.json').exists()


@pytest.mark.parametrize('fault', ['push-uncertain', 'target-moved', 'mr-uncertain', 'mr-mismatch'])
def test_publication_interruption_never_replays(ready, monkeypatch, fault):
    from opencode_pipeline import v2_real_publish

    forge, out, _, result, writes, branches, _ = ready
    args = publication_args(ready)
    push = v2_real_publish.push_new
    request = forge.request
    def interrupted_push(*a, **kw):
        push(*a, **kw)
        if fault == 'push-uncertain':
            raise ValueError('transport')
        if fault == 'target-moved':
            branches['main'] = 'b' * 40
    def interrupted_request(path, body=None, **kw):
        row = request(path, body, **kw)
        if fault == 'mr-uncertain' and path.endswith('/merge_requests'):
            raise ValueError('transport')
        if fault == 'mr-mismatch' and path.endswith('/merge_requests/31'):
            row['sha'] = 'b' * 40
        return row
    monkeypatch.setattr(v2_real_publish, 'push_new', interrupted_push)
    forge.request = interrupted_request
    report = candidate.publish(forge, ENV, 10, out, **args)
    assert report['status'] == 'FAIL' and report['published'] is False
    assert report['production_ready'] is False
    assert (out/'publication-intent.json').is_file()
    assert json.loads((out/'publication.json').read_text())['after'] == result['commit_after']
    expected = ['push'] if fault in ('push-uncertain', 'target-moved') else ['push', 'mr']
    assert [entry[0] for entry in writes] == expected
    with pytest.raises(ValueError, match='already-attempted'):
        candidate.publish(forge, ENV, 10, out, **args)
    assert [entry[0] for entry in writes] == expected


def test_private_live_wires_verified_transport(remote, monkeypatch):
    from tests.test_v2_r13_private_transport import KEY, AdminState

    forge, out, kwargs, _, events, _ = remote
    admin = AdminState()
    original = candidate.run
    seen = []

    def wired(*args, **kw):
        assert isinstance(kw['send'], candidate.private_transport.PrivateTransport)
        assert kw['key'] == KEY
        seen.append(True)
        return original(*args, **kw)

    monkeypatch.setattr(candidate, 'run', wired)
    options = {k: v for k, v in kwargs.items() if k not in ('send', 'key')}
    result = candidate.run_private_live(forge, ENV, 10, out, admin=admin,
                                        exclusive_gateway=True, **options)
    assert seen == [True] and events == ['developer', 'tests', 'auditor']
    assert result['status'] == 'PASS' and result['free_proven'] is False
    assert result['production_ready'] is False and result['published'] is False
    assert KEY not in (out / 'gitlab-candidate.json').read_text()


@pytest.mark.parametrize('fault', ['consent', 'exclusive', 'free', 'hosted'])
def test_private_live_refuses_before_admin(remote, monkeypatch, fault):
    from tests.test_v2_r13_private_transport import AdminState

    forge, out, kwargs, _, events, _ = remote
    admin = AdminState()
    options = {k: v for k, v in kwargs.items() if k not in ('send', 'key')}
    options['exclusive_gateway'] = True
    if fault == 'consent':
        options['approved_sha256'] = 'b' * 64
    elif fault == 'exclusive':
        options['exclusive_gateway'] = False
    elif fault == 'free':
        options['confirm_free_only'] = False
    else:
        monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    with pytest.raises(ValueError, match='gitlab-'):
        candidate.run_private_live(forge, ENV, 10, out, admin=admin, **options)
    assert not admin.calls and not events and not out.exists()


def test_tdd_path_is_bound_to_consent(remote):
    forge, out, kwargs, _, events, _ = remote
    env = ENV | {'NEW_INPUT': 'tests/test_issue.py'}
    proposal = candidate.preview(forge, env, 10, qualification=kwargs['qualification'])
    assert proposal['new_tests'] == ['tests/test_issue.py']
    with pytest.raises(ValueError, match='consent-mismatch'):
        candidate.run(forge, env, 10, out, **kwargs)
    assert not events and not out.exists()
    with pytest.raises(ValueError, match='tdd-budget'):
        candidate.preview(forge, env, 10, qualification=kwargs['qualification'], calls=13)

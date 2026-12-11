from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_real_flow as flow
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_real_publish as pub
from tests.test_v2_real_git import candidate, setup


class Forge:
    base = 'https://gitlab.example'

    def __init__(self, before, after):
        self.before, self.after = before, after
        self.issue = dict(iid=7, state='opened', author={'username':'trusted'}, title='Fix value', description='Fix app.py', updated_at='stamp')
        self.refs = {'main': before}
        self.posts = []
        self.mr = None
        self.branch = f'opencode-v2/issue-7-{after[:16]}'

    def request(self, path, body=None, *, missing=False):
        from urllib.parse import unquote
        if '/issues/' in path:
            return self.issue.copy()
        if '/repository/branches/' in path:
            name = unquote(path.split('/repository/branches/')[1])
            if name not in self.refs:
                assert missing
                return None
            return dict(name=name, commit={'id':self.refs[name]})
        if body:
            self.posts.append(body)
            self.mr = dict(iid=5, source_branch=self.branch, target_branch='main', sha=self.after,
                           state='opened', draft=True, web_url=self.base+'/team/code/-/merge_requests/5')
        return self.mr


@pytest.fixture
def qualified(tmp_path, monkeypatch):
    source, before, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out)
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=0))
    row = real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64)
    flow.review_bundle(out, row)
    result = dict(row, scope='REAL_EDIT_ONLY_PILOT', review_bundle='review.bundle')
    forge = Forge(before, row['commit_after'])
    monkeypatch.setattr(pub, 'push_new', lambda repo, base, project, branch, oid, token: forge.refs.update({branch:oid}))
    return source, out, result, forge


def publish(out, result, forge):
    issue = pub.issue_snapshot(forge, 'team/tasks', 7, ('trusted',))
    return pub.publish_draft(forge, 'dummy-secret', out, result, 'team/code', 'main', issue, ('trusted',))


def test_publishes_only_exact_verified_commit(qualified):
    source, out, result, forge = qualified
    row = publish(out, result, forge)
    assert row['status'] == 'PASS' and row['published'] and not row['production_ready']
    assert forge.refs['main'] == result['commit_before']
    assert forge.refs[forge.branch] == result['commit_after']
    assert forge.posts[0]['title'].startswith('Draft: ')
    assert 'Closes team/tasks#7' in forge.posts[0]['description']
    assert real.git(source, 'rev-parse', 'HEAD').decode().strip() == result['commit_before']
    assert json.loads((out/'publication.json').read_text()) == row['publication']
    assert 'dummy-secret' not in (out/'publication.json').read_text()


@pytest.mark.parametrize('change', ['test', 'head', 'tree', 'target', 'existing', 'author'])
def test_no_publication_on_untrusted_state(qualified, change):
    _, out, result, forge = qualified
    if change == 'test':
        result['test_exit'] = 1
    if change == 'head':
        result['commit_after'] = 'b'*40
    if change == 'tree':
        (out/'candidate/app.py').write_text('tampered')
    if change == 'target':
        forge.refs['main'] = 'b'*40
    if change == 'existing':
        forge.refs[forge.branch] = 'c'*40
    if change == 'author':
        forge.issue['author'] = {'username':'untrusted'}
    with pytest.raises(ValueError):
        publish(out, result, forge)
    assert not forge.posts and not (out/'publication-intent.json').exists()


def test_uncertain_push_is_not_replayed(qualified, monkeypatch):
    _, out, result, forge = qualified
    calls = []
    def broken(*a):
        calls.append(1)
        raise ValueError('secret must not leak')
    monkeypatch.setattr(pub, 'push_new', broken)
    row = publish(out, result, forge)
    assert not row['published'] and row['status'] == 'FAIL' and not forge.posts
    assert 'secret must not leak' not in (out/'publication.json').read_text()
    with pytest.raises(FileExistsError):
        publish(out, result, forge)
    assert calls == [1]


def test_target_moves_after_push(qualified, monkeypatch):
    _, out, result, forge = qualified
    def moved(repo, base, project, branch, oid, token):
        forge.refs.update({branch:oid, 'main':'c'*40})
    monkeypatch.setattr(pub, 'push_new', moved)
    row = publish(out, result, forge)
    assert not row['published'] and row['publication']['stage'] == 'verify-branch' and not forge.posts


def test_issue_edited_after_generation(qualified):
    _, out, result, forge = qualified
    issue = pub.issue_snapshot(forge, 'team/tasks', 7, ('trusted',))
    forge.issue['description'] = 'changed task'
    with pytest.raises(ValueError, match='issue-changed'):
        pub.publish_draft(forge, 'dummy', out, result, 'team/code', 'main', issue, ('trusted',))
    assert not forge.posts


def test_mr_not_draft_is_not_success(qualified, monkeypatch):
    _, out, result, forge = qualified
    old = forge.request
    def response(path, body=None, **kw):
        row = old(path, body, **kw)
        if '/merge_requests/' in path:
            row['draft'] = False
        return row
    monkeypatch.setattr(forge, 'request', response)
    row = publish(out, result, forge)
    assert not row['published'] and row['publication']['stage'] == 'verify-draft'


def test_push_has_create_only_ref_and_no_token_in_args(tmp_path, monkeypatch):
    def command(args, **kw):
        assert 'token-value' not in ' '.join(args)
        assert '--force-with-lease=refs/heads/opencode-v2/issue-7-abc:' in args
        assert args[-1] == 'a'*40 + ':refs/heads/opencode-v2/issue-7-abc'
        assert kw['env']['PL2_GIT_TOKEN'] == 'token-value'
        assert 'http.followRedirects=false' in args
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(pub.subprocess, 'run', command)
    pub.push_new(tmp_path, 'https://gitlab.example', 'team/code', 'opencode-v2/issue-7-abc', 'a'*40, 'token-value')


@pytest.mark.parametrize('project', ['../x', 'a/../b', 'a/b?x', 'a/%2fb', 'a/b\n'])
def test_project_path_rejects_injection(project):
    with pytest.raises(ValueError):
        pub.project_path(project)


def test_issue_run_no_authorization_no_io(tmp_path, monkeypatch):
    monkeypatch.setattr(pub, 'private_key', lambda *a: pytest.fail('credentials read'))
    with pytest.raises(ValueError, match='authorization'):
        pub.issue_run(tmp_path, 'a'*40, tmp_path/'out', ('app.py',), tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64,
                      base='https://gitlab.example', project='team/code', target='main', issue_project='team/tasks', iid=7,
                      authors=('trusted',), gitlab_key=tmp_path/'gitlab', publish=True, authorized=False, key_file=tmp_path/'key', model='x', egress='net')


@pytest.mark.parametrize('publish_flag', [False, True])
@pytest.mark.parametrize('ecc_context', [None, {'mode':'advisory_only_not_native_plugin','command':'plan'}])
def test_issue_run_reads_pinned_issue_and_requires_publish_flag(tmp_path, monkeypatch, publish_flag, ecc_context):
    source = tmp_path/'source'
    source.mkdir()
    out = tmp_path/'out'
    forge = Forge('a'*40, 'b'*40)
    monkeypatch.setattr(pub, 'GitLab', lambda *a: forge)
    monkeypatch.setattr(pub, 'private_key', lambda *a: 'dummy-token')
    def run(source, commit, out, task, *args, **kwargs):
        assert json.loads(task)['issue']['iid'] == 7 and commit == 'a'*40
        assert json.loads(task).get('ecc_guidance') == ecc_context
        return {'status':'PASS', 'published':False}
    monkeypatch.setattr(pub, 'run', run)
    monkeypatch.setattr(pub, 'publish_draft', lambda *a: {'status':'PASS', 'published':True})
    result = pub.issue_run(source, 'a'*40, out, ('app.py',), tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64,
                           base='https://gitlab.example', project='team/code', target='main', issue_project='team/tasks', iid=7,
                           authors=('trusted',), gitlab_key=tmp_path/'gitlab', publish=publish_flag, authorized=True, key_file=tmp_path/'key', model='x', egress='net', ecc_guidance=ecc_context)
    assert result['published'] is publish_flag

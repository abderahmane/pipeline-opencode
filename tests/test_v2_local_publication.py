"""Real Git candidate recovery, fake forge and Docker test transport."""
import json
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_local_publication as local
from opencode_pipeline import v2_real_publish as pub
from opencode_pipeline import v2_resume as resume
from scripts import v2_actions as actions
from tests.test_v2_real_publish import qualified as qualified


def prepare_case(qualified, tmp_path, monkeypatch):
    _, old, result, forge = qualified
    issue = pub.issue_snapshot(forge, 'team/tasks', 7, ('trusted',))
    local.save_checkpoint(old, result | {'image_qualification':'NOT_PERFORMED'}, forge.base, 'team/code', 'main', issue, forge.branch, 'python-unittest')
    monkeypatch.setattr(pub, 'GitLab', lambda *a: forge)
    monkeypatch.setattr(pub, 'run', lambda *a, **k: pytest.fail('provider must not run'))
    monkeypatch.setattr(actions, 'previous_work', lambda *a: None)
    monkeypatch.setattr(resume, 'load_runtime_manifest', lambda *a: {'images': {}})
    monkeypatch.setattr(resume, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(resume, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=0, stdout='fixture tests', stderr=''))
    key = tmp_path / 'gitlab-key'
    key.write_text('fixture-token')
    key.chmod(0o600)
    def recover(**kw):
        return local.recover(old, tmp_path/'recovered', tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64,
                             gitlab_key=key, authors=('trusted',), runtime_unqualified=True, **({'authorized':True,'base':forge.base}|kw))
    return old, result, forge, recover


def test_recover_pre_push_no_provider(qualified, tmp_path, monkeypatch):
    old, result, forge, recover = prepare_case(qualified, tmp_path, monkeypatch)
    row = recover()
    assert row['status'] == 'PASS' and row['published'] and row['provider_called'] is False
    assert forge.refs[forge.branch] == result['commit_after'] and len(forge.posts) == 1
    assert not row['production_ready']
    assert 'fixture-token' not in (old/local.CHECKPOINT).read_text()


@pytest.mark.parametrize('case', ['issue', 'target', 'remote', 'tamper', 'unauthorized', 'perms', 'symlink', 'url', 'downgrade'])
def test_recovery_blocks_changed_state(qualified, tmp_path, monkeypatch, case):
    old, result, forge, recover = prepare_case(qualified, tmp_path, monkeypatch)
    opts = {}
    if case == 'issue':
        forge.issue['description'] = 'new work'
    elif case == 'target':
        forge.refs['main'] = 'c'*40
    elif case == 'remote':
        forge.refs[forge.branch] = result['commit_after']
    elif case == 'tamper':
        (old/'candidate/app.py').write_text('tamper')
    elif case == 'unauthorized':
        opts['authorized'] = False
    elif case == 'downgrade':
        checkpoint = old/local.CHECKPOINT
        row = json.loads(checkpoint.read_text())
        row['runtime_unqualified'] = False
        checkpoint.write_text(json.dumps(row))
    elif case == 'url':
        opts['base'] = 'https://other.example'
    elif case == 'perms':
        (old/local.CHECKPOINT).chmod(0o644)
    elif case == 'symlink':
        checkpoint = old/local.CHECKPOINT
        checkpoint.rename(old/'other.json')
        checkpoint.symlink_to(old/'other.json')
    with pytest.raises((ValueError, OSError)):
        recover(**opts)
    assert not forge.posts and not (tmp_path/'recovered').exists()


def test_recovery_failed_retest_no_push(qualified, tmp_path, monkeypatch):
    _, _, forge, recover = prepare_case(qualified, tmp_path, monkeypatch)
    monkeypatch.setattr(resume, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=1, stdout='fail', stderr=''))
    row = recover()
    assert row['status']=='FAIL' and row['published'] is False and not forge.posts and forge.branch not in forge.refs


def test_normal_push_failure_leaves_checkpoint(qualified, monkeypatch):
    from tests.test_v2_real_publish import publish
    _, old, result, forge = qualified
    monkeypatch.setattr(pub, 'push_new', lambda *a, **k: (_ for _ in ()).throw(ValueError('fixture')))
    row = publish(old, result, forge)
    assert not row['published']
    checkpoint = json.loads((old/local.CHECKPOINT).read_text())
    assert checkpoint['result']['commit_after'] == result['commit_after']
    assert checkpoint['test_profile'] == 'python-unittest'

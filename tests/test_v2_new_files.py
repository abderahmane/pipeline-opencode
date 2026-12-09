"""Operator-scoped additions, original test isolation and baseline preservation."""
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_new_files as new
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_real_flow as flow
from opencode_pipeline.v2_output_guard import validate_archive, manifest
from opencode_pipeline.v2_worktree_guard import pack_tree
from tests.test_v2_real_git import setup
from scripts import v2_actions as actions


@pytest.mark.parametrize('path', ['../foo.py', '.env.py', 'app.py', 'APP.py', 'src.py/x.py', 'src/APP.py',
                                  'Src/other.py', 'tests/conftest.py', 'tests/__init__.py', 'pytest.py',
                                  'build.gradle', '.github/workflows/test.py', 'node_modules/x.js',
                                  'package.json', 'vendor/test_foo.py', 'setup.py', 'foo*.py'])
def test_new_files_denied(path):
    with pytest.raises(ValueError):
        new.validate_new_paths((path,), {'app.py', 'src.py', 'src/app.py'})


def test_seed_only_changes_admitted_tar_not_original(tmp_path):
    (tmp_path/'app.py').write_text('x=1\n')
    raw, baseline = pack_tree(tmp_path)
    seeded = new.seeded_archive(raw, ('tests/test_added.py', 'lib/new.py'))
    entries = {e.name:e for e in validate_archive(seeded)}
    assert entries['tests/test_added.py'].data == new.PLACEHOLDER
    assert entries['lib/new.py'].mode == 0o644
    assert manifest(validate_archive(raw)) == baseline['manifest']
    assert not (tmp_path/'tests').exists()
    old = manifest(validate_archive(new.without_new_tests(seeded, ('tests/test_added.py','lib/new.py'))))
    assert 'tests/test_added.py' not in old and 'lib/new.py' in old


def candidate_with_new(tmp_path, out, *, text='def test_new():\n    assert True\n', extra=False):
    import shutil
    root = tmp_path/'new-export'
    shutil.copytree(out/'candidate', root, ignore=shutil.ignore_patterns('.git'))
    (root/'tests/test_added.py').write_text(text)
    if extra:
        (root/'unauthorized.py').write_text('x=1')
    path = tmp_path/'new-export.tar'
    path.write_bytes(pack_tree(root)[0])
    return path


def test_qualify_addition_tests_original_suite_then_combined(tmp_path, monkeypatch):
    source, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate_with_new(tmp_path, out)
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    calls = []
    def test(repo, profile, *args, **kwargs):
        assert profile == 'python-unittest'
        calls.append(kwargs.get('omit_new_tests', ()))
        return SimpleNamespace(exit_code=0)
    monkeypatch.setattr(real, 'run_tests_v2', test)
    report = real.qualify(out, archive, ('tests/test_added.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64,
                          new_files=('tests/test_added.py',))
    assert report['status'] == 'PASS' and report['prior_suite_exits'] == [0]
    assert calls == [('tests/test_added.py',), ()]
    assert real.git(out/'candidate', 'diff', '--name-only', oid, 'HEAD').decode().strip() == 'tests/test_added.py'
    assert not (source/'tests/test_added.py').exists()
    assert real.git(source, 'rev-parse', 'HEAD').decode().strip() == oid


@pytest.mark.parametrize('text,extra', [(new.PLACEHOLDER.decode(),False), ('   ',False), ('test',True)])
def test_qualify_refuses_unfilled_or_unapproved_files(tmp_path, monkeypatch, text, extra):
    _, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate_with_new(tmp_path, out, text=text, extra=extra)
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: pytest.fail('unadmitted file tested'))
    with pytest.raises(ValueError):
        real.qualify(out, archive, ('tests/test_added.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64,
                     new_files=('tests/test_added.py',))
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid


def test_original_tests_failure_blocks_combined_and_commit(tmp_path, monkeypatch):
    _, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate_with_new(tmp_path, out)
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    calls = []
    def test(repo, profile, *args, **kwargs):
        calls.append(kwargs.get('omit_new_tests', ()))
        return SimpleNamespace(exit_code=1)
    monkeypatch.setattr(real, 'run_tests_v2', test)
    report = real.qualify(out, archive, ('tests/test_added.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64,
                          new_files=('tests/test_added.py',))
    assert calls == [('tests/test_added.py',)] and report['status'] == 'FAIL'
    assert report['commit_after'] is None and real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid


def test_first_test_admission_without_existing_edit_scope():
    files = {'app.py':0o644}
    actions.check_inventory(files, (), 'python-unittest', ('tests/test_app.py',))
    with pytest.raises(ValueError):
        actions.check_inventory(files, (), 'python-unittest', ('README.md',))
    assert actions.allowed_paths({'ALLOW_INPUT':''}, 'app') == ()
    assert actions.new_paths({'NEW_INPUT':'tests/test_app.py'}, 'app') == ('tests/test_app.py',)


def test_more_than_sixteen_valid_additions():
    paths = tuple(f'lib/new_{i}.py' for i in range(20))
    new.validate_new_paths(paths, {'app.py'})
    with pytest.raises(ValueError, match='v2-new-file-duplicate'):
        new.validate_new_paths(paths + paths[:1], {'app.py'})

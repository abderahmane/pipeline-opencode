from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_real_git as real
from opencode_pipeline.v2_worktree_guard import pack_tree


def setup(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    real.git(source, 'init')
    (source / 'app.py').write_text('value = 1\n')
    (source / 'tests').mkdir()
    (source / 'tests/test_app.py').write_text('import unittest\nclass T(unittest.TestCase):\n def test_value(self): self.assertEqual(1, 1)\n')
    real.git(source, 'add', '--', 'app.py', 'tests/test_app.py')
    real.git(source, 'commit', '-m', 'initial')
    oid = real.git(source, 'rev-parse', 'HEAD').decode().strip()
    monkeypatch.setattr(real, 'scan_archive', lambda *a: {'status': 'PASS'})
    out = tmp_path / 'run'
    real.prepare(source, oid, out, tmp_path/'scanner', 'a'*64)
    return source, oid, out


def candidate(tmp_path, out, name='app.py', content='value = 2\n'):
    root = tmp_path / 'export'
    root.mkdir()
    import shutil
    shutil.copytree(out/'candidate', root, dirs_exist_ok=True, ignore=shutil.ignore_patterns('.git'))
    (root/name).write_text(content)
    raw, _ = pack_tree(root, exclude_generated=True)
    path = tmp_path/'export.tar'
    path.write_bytes(raw)
    return path


def test_real_git_admission_and_local_commit(tmp_path, monkeypatch):
    source, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out)
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=0))
    result = real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64)
    assert result['status'] == 'PASS' and result['commit_before'] == oid != result['commit_after']
    assert real.git(out/'candidate', 'rev-parse', 'HEAD^').decode().strip() == oid
    assert real.git(source, 'rev-parse', 'HEAD').decode().strip() == oid
    assert (source/'app.py').read_text() == 'value = 1\n'
    assert not result['production_ready'] and not result['published']


def test_real_git_rejects_out_of_scope_edit(tmp_path, monkeypatch):
    _, _, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out, 'tests/test_app.py', 'pass\n')
    with pytest.raises(ValueError, match='real-git-change-scope'):
        real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64)
    assert (out/'candidate/app.py').read_text() == 'value = 1\n'


def test_real_git_does_not_commit_failed_tests(tmp_path, monkeypatch):
    _, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out)
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=1))
    result = real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64)
    assert result['status'] == 'FAIL' and result['commit_after'] is None
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid


def test_real_git_rejects_tracked_secret(tmp_path, monkeypatch):
    source, _, _ = setup(tmp_path, monkeypatch)
    (source/'.env').write_text('secret')
    real.git(source, 'add', '--', '.env')
    real.git(source, 'commit', '-m', 'forbidden')
    oid = real.git(source, 'rev-parse', 'HEAD').decode().strip()
    with pytest.raises(ValueError, match='real-git-unsupported-entry'):
        real.prepare(source, oid, tmp_path/'other', tmp_path/'scanner', 'a'*64)
    assert not (tmp_path/'other').exists()


def test_bounded_diagnostics_preserves_utf8_tail():
    short = 'échec test'
    assert real.bounded_diagnostics(short) == short
    long = 'début' + '界' * 5000 + '\nFINAL ERROR'
    bounded = real.bounded_diagnostics(long)
    assert len(bounded.encode('utf-8')) <= real.MAX_DIAGNOSTICS_BYTES
    assert bounded.startswith(real.DIAGNOSTICS_MARKER)
    assert bounded.endswith('FINAL ERROR') and 'début' not in bounded


def test_qualification_atomic_no_overwrite(tmp_path):
    target = tmp_path / 'qualification.json'
    real.write_qualification(target, {'status': 'PASS'})
    assert json.loads(target.read_text()) == {'status': 'PASS'}
    assert target.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        real.write_qualification(target, {'status': 'FAIL'})
    assert json.loads(target.read_text()) == {'status': 'PASS'}
    assert list(tmp_path.iterdir()) == [target]

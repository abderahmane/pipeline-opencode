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
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_archive', lambda *a: {'status': 'PASS'})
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


def test_real_git_checkout_under_actions_private_umask(tmp_path, monkeypatch):
    import os
    source = tmp_path / 'source'
    source.mkdir()
    real.git(source, 'init')
    (source / 'app.js').write_text('let x = 1;\n')
    (source / 'run.sh').write_text('#!/bin/sh\nexit 0\n')
    (source / 'run.sh').chmod(0o755)
    real.git(source, 'add', '--', 'app.js', 'run.sh')
    real.git(source, 'commit', '-m', 'initial')
    oid = real.git(source, 'rev-parse', 'HEAD').decode().strip()
    # Scanner unrelated to this regression; no scanner or Docker emulation
    # is claimed as a live qualification.
    monkeypatch.setattr(real, 'scan_archive', lambda *a: {'status': 'PASS'})
    previous = os.umask(0o077)
    try:
        out = tmp_path / 'run'
        result = real.prepare(source, oid, out, tmp_path/'scanner', 'a'*64)
        assert result['baseline']['modes'] == {'app.js': 0o644, 'run.sh': 0o755}
        assert out.stat().st_mode & 0o777 == 0o700
        assert (out/'candidate').stat().st_mode & 0o777 == 0o700
        assert (out/'baseline.tar').stat().st_mode & 0o777 == 0o600
        key = tmp_path/'secret'
        key.write_text('dummy-secret')
        assert key.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(previous)


def test_native_dynamic_additions_and_existing_scope(tmp_path, monkeypatch):
    _, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out, 'other.py', 'value = 3\n')
    (tmp_path/'export/tests/test_extra.py').write_text('import unittest\nclass T(unittest.TestCase):\n def test_extra(self): self.assertTrue(True)\n')
    archive.write_bytes(pack_tree(tmp_path/'export', exclude_generated=True)[0])
    monkeypatch.setattr(real, 'load_runtime_manifest', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    calls = []
    def run(*a, **kw):
        calls.append(kw)
        return SimpleNamespace(exit_code=0)
    monkeypatch.setattr(real, 'run_tests_v2', run)
    result = real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64,
                          runtime_unqualified=True, native_dynamic=True)
    assert result['status'] == 'PASS' and result['commit_before'] == oid
    assert result['new_files'] == ['other.py', 'tests/test_extra.py']
    assert calls[0]['omit_new_tests'] == calls[1]['required_new_tests'] == ('tests/test_extra.py',)
    assert real.git(out/'candidate', 'show', 'HEAD:other.py') == b'value = 3\n'


def test_native_dynamic_preserves_existing_tests(tmp_path, monkeypatch):
    _, _, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out, 'tests/test_app.py', 'pass\n')
    with pytest.raises(ValueError, match='native-candidate-scope'):
        real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64,
                     runtime_unqualified=True, native_dynamic=True)


@pytest.mark.parametrize('timeout', [0, -1, 301, 480, True, 1.5, '120'])
def test_qualification_rejects_timeout_before_io(tmp_path, timeout):
    with pytest.raises(ValueError, match='real-git-qualification-parameters'):
        real.qualify(tmp_path/'absent', tmp_path/'candidate.tar', ('app.py',),
                     tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64,
                     timeout=timeout)
    assert not (tmp_path/'absent').exists()

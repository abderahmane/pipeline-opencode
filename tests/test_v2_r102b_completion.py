from __future__ import annotations

import shutil
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_real_git as real
from opencode_pipeline.v2_direct_sessions import direct_reconcile
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts.v2_r10_behavior import sandbox_network_ok
from tests.test_v2_r10_integration import direct_fixture
from tests.test_v2_real_git import setup


def exports(tmp_path, out, *values):
    root = tmp_path / 'export'
    shutil.copytree(out / 'candidate', root, ignore=shutil.ignore_patterns('.git'))
    results = []
    for i, value in enumerate(values):
        (root / 'app.py').write_text(value)
        path = tmp_path / f'export-{i}.tar'
        path.write_bytes(pack_tree(root, exclude_generated=True)[0])
        results.append(path)
    return results


def sandbox(monkeypatch, codes):
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=next(codes), stdout='test result', stderr=''))
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_output', lambda *a: None)


def qualify(out, first, fix):
    return real.qualify(out, first, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64, fix=fix)


def test_real_red_green_one_fix_commit(tmp_path, monkeypatch):
    source, oid, out = setup(tmp_path, monkeypatch)
    first, second = exports(tmp_path, out, 'value = 2\n', 'value = 3\n')
    sandbox(monkeypatch, iter([1, 0]))
    def fix(snapshot, diagnostic):
        assert snapshot.read_bytes() == first.read_bytes()
        assert 'test result' in diagnostic
        assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid
        return second
    report = qualify(out, first, fix)
    assert report['status'] == 'PASS' and report['autocorrection_attempts'] == 1
    assert [r['exit'] for r in report['attempts']] == [1, 0]
    assert real.git(out/'candidate', 'rev-parse', 'HEAD^').decode().strip() == oid
    assert (source/'app.py').read_text() == 'value = 1\n'
    assert (out/'candidate/app.py').read_text() == 'value = 3\n'


@pytest.mark.parametrize('code', [124, 125, 2])
def test_infrastructure_never_triggers_fix(tmp_path, monkeypatch, code):
    _, oid, out = setup(tmp_path, monkeypatch)
    first, = exports(tmp_path, out, 'value = 2\n')
    sandbox(monkeypatch, iter([code]))
    report = qualify(out, first, lambda *a: pytest.fail('fix triggered'))
    assert report['status'] == 'FAIL' and report['autocorrection_attempts'] == 0
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid


def test_failed_second_test_no_commit(tmp_path, monkeypatch):
    _, oid, out = setup(tmp_path, monkeypatch)
    first, second = exports(tmp_path, out, 'value = 2\n', 'value = 3\n')
    sandbox(monkeypatch, iter([1, 1]))
    report = qualify(out, first, lambda *a: second)
    assert report['status'] == 'FAIL' and report['autocorrection_attempts'] == 1
    assert report['commit_after'] is None
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid


def test_correction_cannot_widen_scope(tmp_path, monkeypatch):
    _, oid, out = setup(tmp_path, monkeypatch)
    first, second = exports(tmp_path, out, 'value = 2\n', 'value = 3\n')
    root = tmp_path / 'export'
    (root/'tests/test_app.py').write_text('pass\n')
    second.write_bytes(pack_tree(root, exclude_generated=True)[0])
    sandbox(monkeypatch, iter([1]))
    with pytest.raises(ValueError, match='change-scope'):
        qualify(out, first, lambda *a: second)
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid


def test_unchanged_correction_refused(tmp_path, monkeypatch):
    _, _, out = setup(tmp_path, monkeypatch)
    first, = exports(tmp_path, out, 'value = 2\n')
    sandbox(monkeypatch, iter([1]))
    with pytest.raises(ValueError, match='unchanged-correction'):
        qualify(out, first, lambda *a: first)


def test_staged_unapproved_file_refused(tmp_path, monkeypatch):
    _, oid, out = setup(tmp_path, monkeypatch)
    first, second = exports(tmp_path, out, 'value = 2\n', 'value = 3\n')
    sandbox(monkeypatch, iter([1, 0]))
    def fix(*a):
        # The callback is a trusted host seam; even accidental staging of a
        # different blob must not become part of the qualified commit.
        repo = out/'candidate'
        path = repo/'tests/test_app.py'
        original = path.read_bytes()
        path.write_text('pass\n')
        real.git(repo, 'add', '--', 'tests/test_app.py')
        path.write_bytes(original)
        return second
    with pytest.raises(ValueError, match='index-scope-mismatch'):
        qualify(out, first, fix)
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == oid


def test_model_metadata_allowed_but_identity_still_exact():
    sessions, messages, active, evidence = direct_fixture()
    sessions[0]['model']['variant'] = 'default'
    assert direct_reconcile(sessions, messages, active, evidence)['status'] == 'PASS'
    sessions[0]['model']['providerID'] = 'other'
    with pytest.raises(ValueError, match='direct-session-identity'):
        direct_reconcile(sessions, messages, active, evidence)


@pytest.mark.parametrize('names,flags,ip4,ip6,r4,r6,ok', [
    (['lo'], {'lo': 9}, ['lo'], ['lo'], [], ['lo'], True),
    (['lo','tunl0','ip6tnl0'], {'lo':9,'tunl0':0x80,'ip6tnl0':0x80}, ['lo'], ['lo'], [], ['lo'], True),
    (['lo','eth0'], {'lo':9,'eth0':0}, ['lo'], ['lo'], [], [], False),
    (['lo','tunl0'], {'lo':9,'tunl0':1}, [], [], [], [], False),
    (['lo','tunl0'], {'lo':9}, [], [], [], [], False),
    (['lo','tunl0'], {'lo':9,'tunl0':0}, ['tunl0'], [], [], [], False),
    (['lo','tunl0'], {'lo':9,'tunl0':0}, [], ['tunl0'], [], [], False),
    (['lo','tunl0'], {'lo':9,'tunl0':0}, [], [], ['tunl0'], [], False),
    (['lo','tunl0'], {'lo':9,'tunl0':0}, [], [], [], ['tunl0'], False),
])
def test_network_boundary(names,flags,ip4,ip6,r4,r6,ok):
    assert sandbox_network_ok(names,flags,ip4,ip6,r4,r6) == ok


def test_full_diagnostics_scanned_before_bounded_correction(tmp_path, monkeypatch):
    _, _, out = setup(tmp_path, monkeypatch)
    first, second = exports(tmp_path, out, 'value = 2\n', 'value = 3\n')
    sandbox(monkeypatch, iter([1, 0]))
    full = 'START\n' + 'é' * 10000
    results = iter([SimpleNamespace(exit_code=1, stdout=full, stderr='FINAL ERROR'),
                    SimpleNamespace(exit_code=0)])
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: next(results))
    scanned = []
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_output', lambda raw, *a: scanned.append(raw))
    def fix(snapshot, diagnostic):
        assert snapshot.read_bytes() == first.read_bytes()
        assert scanned == [(full + '\nFINAL ERROR').encode()]
        assert len(diagnostic.encode()) <= real.MAX_DIAGNOSTICS_BYTES
        assert diagnostic.startswith(real.DIAGNOSTICS_MARKER)
        assert diagnostic.endswith('FINAL ERROR')
        return second
    assert qualify(out, first, fix)['status'] == 'PASS'

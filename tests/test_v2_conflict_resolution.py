"""Real Git: accept only explicit content resolutions bound to both current heads."""
import subprocess

import pytest

from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_resume as resume
from tests.test_v2_p0_p1_completion import commit, diverged


def resolution(tmp_path, *, extra=False, markers=False, stale=False, protected=False):
    if protected:
        repo = tmp_path/'git'
        repo.mkdir()
        real.git(repo, 'init')
        real.git(repo, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        commit(repo, 'test_app.py', 'value = 1\n')
        real.git(repo, 'checkout', '-b', 'feature')
        head = commit(repo, 'test_app.py', 'value = 2\n')
        real.git(repo, 'checkout', 'main')
        target = commit(repo, 'test_app.py', 'value = 3\n')
        filename = 'test_app.py'
    else:
        repo, _, head, target = diverged(tmp_path, True)
        filename = 'app.py'
    # Real manual resolution commit, with feature as first parent.
    real.git(repo, 'checkout', 'feature')
    completed = subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'merge', '--no-commit', target], capture_output=True)
    assert completed.returncode == 1
    if not markers:
        (repo/filename).write_text('value = 5\n')
    real.git(repo, 'add', '--', filename)
    if extra:
        (repo/'unrelated.py').write_text('unrelated = True\n')
        real.git(repo, 'add', '--', 'unrelated.py')
    real.git(repo, 'commit', '-m', 'Approved conflict resolution')
    resolved = real.git(repo, 'rev-parse', 'HEAD').decode().strip()
    if stale:
        real.git(repo, 'checkout', 'main')
        target = commit(repo, 'other.py', 'x = 1\n')
    return repo, head, target, resolved


def test_accept_exact_resolution(tmp_path):
    repo, head, target, resolved = resolution(tmp_path)
    assert resume.integrate(repo, head, target, resolution=resolved) == resolved
    assert real.git(repo, 'show', resolved+':app.py') == b'value = 5\n'
    assert real.git(repo, 'rev-parse', 'refs/heads/v2-local-integration').decode().strip() == resolved


@pytest.mark.parametrize('case,expected', [('extra','outside-conflicts'), ('markers','markers'), ('stale','parents'), ('protected','conflict-type')])
def test_reject_unsafe_resolution(tmp_path, case, expected):
    repo, head, target, resolved = resolution(tmp_path, **{case:True})
    with pytest.raises(ValueError, match=expected):
        resume.integrate(repo, head, target, resolution=resolved)
    with pytest.raises(ValueError):
        real.git(repo, 'rev-parse', 'refs/heads/v2-local-integration')


def test_reject_resolution_when_no_conflict(tmp_path):
    repo, _, head, target = diverged(tmp_path)
    with pytest.raises(ValueError, match='resolution-not-needed'):
        resume.integrate(repo, head, target, resolution=head)

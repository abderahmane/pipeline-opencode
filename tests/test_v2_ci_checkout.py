"""Reproduce checkout-specific metadata while preserving strict Git checks."""
from pathlib import Path
import subprocess

import pytest

from scripts.safe_git import GitUnavailable, read_git

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/v2_ci_checkout.sh'


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


@pytest.fixture
def source(tmp_path):
    original = tmp_path / 'original'
    original.mkdir()
    git(original, 'init', '-q')
    (original / 'tracked').write_text('exact source\n')
    git(original, 'add', 'tracked')
    git(original, '-c', 'user.name=Fixture', '-c', 'user.email=ci@example.invalid', 'commit', '-qm', 'initial')
    runner = tmp_path / 'runner checkout'
    git(original, 'clone', '--quiet', '--no-local', '--depth=1', str(original), str(runner))
    commit = git(runner, 'rev-parse', 'HEAD')
    git(runner, 'checkout', '--detach', commit)
    git(runner, 'config', '--local', 'extensions.worktreeConfig', 'true')
    git(runner, 'config', '--worktree', 'core.bare', 'false')
    (runner / '.git' / 'modules').mkdir()
    (runner / 'untracked').write_text('not part of the commit')
    return runner, commit


def test_actions_metadata_is_not_copied(source, tmp_path):
    runner, commit = source
    worktree = runner / '.git' / 'config.worktree'
    original_metadata = worktree.read_bytes()
    with pytest.raises(GitUnavailable, match='config.worktree'):
        read_git(runner, 'rev-parse', '--verify', 'HEAD')
    destination = tmp_path / 'reviewed clone'
    subprocess.run(['bash', str(SCRIPT), str(runner), str(destination), commit], check=True)
    assert read_git(destination, 'rev-parse', '--verify', 'HEAD').strip() == commit
    assert git(destination, 'rev-parse', 'HEAD^{tree}') == git(runner, 'rev-parse', 'HEAD^{tree}')
    assert not read_git(destination, 'status', '--porcelain', '--untracked-files=all')
    assert not (destination / '.git' / 'config.worktree').exists()
    assert not (destination / '.git' / 'objects/info/alternates').exists()
    assert not (destination / 'untracked').exists()
    assert worktree.read_bytes() == original_metadata
    assert (runner / 'untracked').exists()


def test_wrong_event_commit_is_refused(source, tmp_path):
    runner, _ = source
    destination = tmp_path / 'reviewed'
    result = subprocess.run(['bash', str(SCRIPT), str(runner), str(destination), 'f' * 40])
    assert result.returncode != 0
    assert not destination.exists()


def test_existing_destination_is_refused(source, tmp_path):
    runner, commit = source
    destination = tmp_path / 'reviewed'
    destination.mkdir()
    (destination / 'sentinel').write_text('untouched')
    result = subprocess.run(['bash', str(SCRIPT), str(runner), str(destination), commit])
    assert result.returncode != 0
    assert (destination / 'sentinel').read_text() == 'untouched'

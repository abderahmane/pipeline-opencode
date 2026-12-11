"""Git metadata compatibility without weakening submodule and substitution guards."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.safe_git import GitUnavailable, read_git


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    (repo / 'README').write_text('original')
    subprocess.run(['git', '-C', str(repo), 'add', 'README'], check=True)
    subprocess.run([
        'git', '-C', str(repo), '-c', 'user.name=Fixture',
        '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'initial',
    ], check=True)
    return repo


def test_empty_modules_directory_is_compatible(checkout: Path) -> None:
    # An empty modules directory carries no submodule repository or external
    # object store. Any entry remains refused; indexed gitlinks remain refused.
    (checkout / '.git' / 'modules').mkdir()
    assert read_git(checkout, 'rev-parse', '--verify', 'HEAD').strip()
    assert not read_git(checkout, 'status', '--porcelain', '--untracked-files=all')


def test_nonempty_modules_directory_is_refused(checkout: Path) -> None:
    module = checkout / '.git' / 'modules' / 'nested'
    module.mkdir(parents=True)
    with pytest.raises(GitUnavailable, match='Git submodule metadata: .git/modules'):
        read_git(checkout, 'rev-parse', '--verify', 'HEAD')


def test_indexed_gitlink_is_refused_even_with_empty_modules(checkout: Path) -> None:
    (checkout / '.git' / 'modules').mkdir()
    subprocess.run([
        'git', '-C', str(checkout), 'update-index', '--add', '--cacheinfo',
        '160000', 'a' * 40, 'nested',
    ], check=True)
    with pytest.raises(GitUnavailable, match='Submodules require separate reviewed checkouts'):
        read_git(checkout, 'status', '--porcelain', '--untracked-files=all')


@pytest.mark.parametrize('relative', [
    'commondir', 'gitdir', 'config.worktree', 'objects/info/alternates',
    'objects/info/http-alternates', 'info/grafts',
])
def test_external_or_substitution_metadata_is_refused(checkout: Path, relative: str) -> None:
    path = checkout / '.git' / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('fixture')
    with pytest.raises(GitUnavailable, match='Unsupported external or substitution Git metadata'):
        read_git(checkout, 'rev-parse', '--verify', 'HEAD')

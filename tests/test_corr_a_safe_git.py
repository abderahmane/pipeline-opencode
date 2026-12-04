"""Adversarial, offline Git tests on real disposable repositories."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.qualification_readiness import content_manifest, inventory
from opencode_pipeline.git_ops import UnsafeGitConfig
from scripts.safe_git import ArchiveWithoutGit, GitUnavailable, read_git


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / 'repo'
    repo.mkdir()
    _git(repo, 'init', '-q')
    (repo / 'README').write_text('original')
    _git(repo, 'add', 'README')
    _git(repo, 'commit', '-qm', 'initial')
    return repo


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(['git', '-C', str(repo), '-c', 'user.name=Fixture',
                                    '-c', 'user.email=fixture@example.invalid', *args],
                                   text=True, stderr=subprocess.DEVNULL).strip()


def _canary_script(tmp_path: Path) -> tuple[Path, Path]:
    canary = tmp_path / 'canary'
    script = tmp_path / 'canary.sh'
    script.write_text(f'#!/bin/sh\ntouch "{canary}"\nexit 0\n')
    script.chmod(0o700)
    return script, canary


def _status(repo: Path) -> str:
    return read_git(repo, 'status', '--porcelain', '--untracked-files=all')


def test_fsmonitor_is_neutralized(checkout: Path, tmp_path: Path) -> None:
    script, canary = _canary_script(tmp_path)
    _git(checkout, 'config', 'core.fsmonitor', str(script))
    assert not _status(checkout)
    assert not canary.exists()


def test_hooks_not_executed(checkout: Path, tmp_path: Path) -> None:
    script, canary = _canary_script(tmp_path)
    for name in ('pre-commit', 'post-checkout'):
        hook = checkout / '.git' / 'hooks' / name
        hook.write_bytes(script.read_bytes())
        hook.chmod(0o700)
    assert not _status(checkout)
    with pytest.raises(GitUnavailable, match='allowlist'):
        read_git(checkout, 'commit', '-am', 'forbidden')
    assert not canary.exists()


@pytest.mark.parametrize('key', ['include.path', 'core.sshCommand', 'diff.external'])
def test_config_refuses_execution_or_include(checkout: Path, tmp_path: Path, key: str) -> None:
    script, canary = _canary_script(tmp_path)
    if key == 'include.path':
        included = tmp_path / 'included.config'
        included.write_text(f'[core]\n\tfsmonitor = {script}\n')
        value = str(included)
    else:
        value = str(script)
    _git(checkout, 'config', key, value)
    with pytest.raises(UnsafeGitConfig, match='Unsafe local Git configuration'):
        _status(checkout)
    assert not canary.exists()


def test_replace_refs_do_not_substitute_original(checkout: Path) -> None:
    original = _git(checkout, 'rev-parse', 'HEAD')
    (checkout / 'README').write_text('replacement')
    _git(checkout, 'commit', '-qam', 'replacement')
    replacement = _git(checkout, 'rev-parse', 'HEAD')
    _git(checkout, 'reset', '--hard', original)
    _git(checkout, 'replace', original, replacement)
    # Actual Git changes its view of HEAD's tree with this replacement. The
    # hardened reader must see the original, unmodified checkout.
    assert _git(checkout, 'status', '--porcelain')
    assert not _status(checkout)
    assert read_git(checkout, 'rev-parse', 'HEAD').strip() == original


def test_git_symlink_refused(checkout: Path, tmp_path: Path) -> None:
    target = tmp_path / 'metadata'
    (checkout / '.git').rename(target)
    (checkout / '.git').symlink_to(target, target_is_directory=True)
    with pytest.raises(GitUnavailable, match='Symbolic .git'):
        _status(checkout)


def test_environment_overrides_cannot_reenable_fsmonitor(checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script, canary = _canary_script(tmp_path)
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    monkeypatch.setenv('GIT_CONFIG_KEY_0', 'core.fsmonitor')
    monkeypatch.setenv('GIT_CONFIG_VALUE_0', str(script))
    monkeypatch.setenv('GIT_DIR', str(tmp_path / 'absent'))
    monkeypatch.setenv('GIT_EXTERNAL_DIFF', str(script))
    assert not _status(checkout)
    assert not canary.exists()


def test_symlinked_config_refused(checkout: Path, tmp_path: Path) -> None:
    target = tmp_path / 'external-config'
    config = checkout / '.git' / 'config'
    config.rename(target)
    config.symlink_to(target)
    with pytest.raises(GitUnavailable, match='symbolic link'):
        _status(checkout)


def test_archive_manifest_deterministic(tmp_path: Path) -> None:
    archive = tmp_path / 'archive'
    archive.mkdir()
    (archive / 'b').write_bytes(b'b')
    (archive / 'a').touch()
    expected = hashlib.sha256()
    for name, data in [('a', b''), ('b', b'b')]:
        expected.update(name.encode() + b'\0' + hashlib.sha256(data).hexdigest().encode() + b'\0')
    report = inventory(archive, 'v2', {})
    assert report['revision'] is None and report['clean_worktree'] is None
    assert report['identity'] == 'archive-sans-git'
    assert report['provenance'] == 'non_verifiee'
    assert report['decision'] == 'no-go' and report['production_ready'] is False
    assert report['content_manifest_sha256'] == expected.hexdigest()
    (archive / '__pycache__').mkdir()
    (archive / '__pycache__' / 'ignored').write_text('ignored')
    (archive / 'other.pyc').touch()
    assert content_manifest(archive) == expected.hexdigest()
    (archive / 'a').write_text('changed')
    assert content_manifest(archive) != expected.hexdigest()
    with pytest.raises(ArchiveWithoutGit, match='No .git'):
        read_git(archive, 'rev-parse', 'HEAD')


def test_archive_symlinks_and_corrupt_git_refused(tmp_path: Path) -> None:
    archive = tmp_path / 'archive'
    archive.mkdir()
    (archive / 'symbolic').symlink_to(tmp_path)
    with pytest.raises(ValueError, match='Symbolic'):
        inventory(archive, 'v1', {})
    (archive / 'symbolic').unlink()
    (archive / '.git').mkdir()
    with pytest.raises(GitUnavailable, match='Git config'):
        inventory(archive, 'v1', {})


def test_manifest_nonregular_file_refused(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / 'fifo')
    with pytest.raises(ValueError, match='non-regular'):
        content_manifest(tmp_path)


def test_archive_cli_no_traceback(tmp_path: Path) -> None:
    archive = tmp_path / 'archive'
    archive.mkdir()
    out = tmp_path / 'report.json'
    result = subprocess.run([sys.executable, '-m', 'benchmarks.qualification_readiness',
                             '--repo', str(archive), '--runtime', 'v2', '--out', str(out)],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0 and out.is_file()
    assert 'Traceback' not in result.stderr
    (archive / '.git').mkdir()
    result = subprocess.run([sys.executable, '-m', 'benchmarks.qualification_readiness',
                             '--repo', str(archive), '--runtime', 'v2', '--out', str(tmp_path / 'bad.json')],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode != 0 and 'Qualification refused' in result.stderr
    assert 'Traceback' not in result.stderr


def test_recipe_and_capture_refuse_archive_without_git(tmp_path: Path) -> None:
    source = Path(__file__).resolve().parents[1]
    archive = tmp_path / 'archive'
    archive.mkdir()
    for folder in ('scripts', 'opencode_pipeline'):
        shutil.copytree(source / folder, archive / folder,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    recipe_out = tmp_path / 'recipe.json'
    result = subprocess.run([sys.executable, 'scripts/v2_recipe.py', '--image', 'v2',
                             '--base', 'v1', '--report', str(recipe_out)], cwd=archive,
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode != 0 and 'No .git' in result.stderr and 'Traceback' not in result.stderr
    assert '"production_ready": false' in recipe_out.read_text()
    capture_out = tmp_path / 'capture.json'
    result = subprocess.run([sys.executable, 'scripts/v2_runtime_capture.py', '--image', 'v2',
                             '--base', 'v1', '--recipe', str(recipe_out), '--out', str(capture_out)],
                            cwd=archive, capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode != 0 and 'No .git' in result.stderr and 'Traceback' not in result.stderr
    assert '"production_ready": false' in capture_out.read_text()

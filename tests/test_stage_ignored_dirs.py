"""git add du garde-fou : un dossier racine déjà ignoré (dist/, coverage/...) ne doit pas faire échouer l'indexation."""
from __future__ import annotations

import subprocess

from opencode_pipeline.git_ops import stage_changes


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


def _repo(tmp_path, gitignore):
    _git(tmp_path, "init", "-q", ".")
    _git(tmp_path, "config", "user.email", "t@t.t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / ".gitignore").write_text(gitignore, encoding="utf-8")
    _git(tmp_path, "add", ".gitignore")
    _git(tmp_path, "commit", "-qm", "init")


def _write(repo, rel, text="x"):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _staged(repo):
    return sorted(_git(repo, "diff", "--cached", "--name-only").split())


def test_root_dirs_already_ignored_do_not_break_git_add(tmp_path):
    _repo(tmp_path, "/dist\n/coverage\nnode_modules\n")
    for rel in ("dist/app/main.js", "coverage/lcov.info", "node_modules/x/i.js", "src/a.ts"):
        _write(tmp_path, rel)
    stage_changes(tmp_path)   # levait GitCommandError : « paths are ignored by one of your .gitignore files »
    assert _staged(tmp_path) == ["src/a.ts"]


def test_root_dirs_not_ignored_stay_excluded(tmp_path):
    _repo(tmp_path, "node_modules\n")   # .gitignore incomplet : dist/ et coverage/ ne sont pas ignorés
    for rel in ("dist/app/main.js", "coverage/lcov.info", "build/o.bin", "src/a.ts"):
        _write(tmp_path, rel)
    stage_changes(tmp_path)
    assert _staged(tmp_path) == ["src/a.ts"]


def test_mixed_ignored_and_unignored_root_dirs(tmp_path):
    _repo(tmp_path, "/dist\n")
    for rel in ("dist/a.js", "coverage/c.info", "src/a.ts"):
        _write(tmp_path, rel)
    stage_changes(tmp_path)
    assert _staged(tmp_path) == ["src/a.ts"]


def test_nothing_to_exclude(tmp_path):
    _repo(tmp_path, "node_modules\n")
    _write(tmp_path, "src/a.ts")
    stage_changes(tmp_path)
    assert _staged(tmp_path) == ["src/a.ts"]

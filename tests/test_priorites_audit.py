"""Priorités A, B et D de l'audit v28 : confinement des repos, verrou, installation npm.

Pas d'appel réel à GitLab/Telegram/OpenCode : clients simulés, dossiers temporaires."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from opencode_pipeline import tests_runner
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.lock import acquire_lock, release_lock
from opencode_pipeline.pipeline import _repo_dir_problem, _run_pipeline_locked

ROOT = Path(__file__).resolve().parents[1]
P = "opencode_pipeline.pipeline."


def _config(data: Path) -> Config:
    return Config(data_dir=data, repos=[RepoConfig("known", "node"), RepoConfig("other", "node")],
                  secret_scan_enabled=False)


def _issue(iid: int, repo: str, milestone: str | None = None) -> dict:
    return {"iid": iid, "labels": ["status::todo", f"repo::{repo}"], "title": f"tache {iid}",
            "description": "## Prompt\ntravail",
            "milestone": {"title": milestone} if milestone else None}


def _gitlab(*issues: dict) -> Mock:
    gl = Mock()
    gl.list_todo_issues.return_value = list(issues)
    gl.list_issues_by_label.return_value = []
    return gl


def _errored_rows(gl: Mock) -> set:
    return {c.args[1] for c in gl.set_status.call_args_list if "status::error" in c.args}


# ------------------------------------------------------------------ A. repos

@pytest.mark.parametrize("repo", ["../outside", "known/../../outside", ".git", "inconnu"])
def test_invalid_repo_is_rejected_before_any_ai_or_git_action(tmp_path, repo):
    data = tmp_path / "data"
    (data / "known").mkdir(parents=True)
    (data / "other").mkdir()
    gl = _gitlab(_issue(1, repo))
    with patch(P + "generate_local_branch_name") as gen, \
         patch(P + "create_or_checkout_branch") as branch, patch(P + "run_task") as ai:
        outcome = _run_pipeline_locked(_config(data), gl, Mock())
    assert outcome["outcome"] == "invalid_repos"
    gen.assert_not_called()
    branch.assert_not_called()
    ai.assert_not_called()
    assert _errored_rows(gl) == {1}


def test_valid_task_continues_when_another_task_of_the_batch_is_rejected(tmp_path):
    data = tmp_path / "data"
    (data / "known").mkdir(parents=True)
    (data / "other").mkdir()
    # même milestone : les deux tâches forment un seul lot
    gl = _gitlab(_issue(1, "known", "lot"), _issue(2, "../outside", "lot"))
    calls = []

    def fake_branch(repo_dir, *a, **k):
        calls.append(Path(repo_dir).resolve())
        return CmdResult(1, "", "arrêt du test avant git")

    with patch(P + "generate_local_branch_name", return_value="feat_x"), \
         patch(P + "create_or_checkout_branch", side_effect=fake_branch):
        _run_pipeline_locked(_config(data), gl, Mock())
    assert calls == [(data / "known").resolve()]
    assert 2 in _errored_rows(gl)


def test_repo_dir_checks(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (data / "known").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    cfg = _config(data)
    assert "lien" in _repo_dir_problem(cfg, "known")
    assert _repo_dir_problem(cfg, "other") is None  # absent mais confiné : échouera proprement
    for bad in ("", "..", "/etc", "a/b", "known\n", "x" * 101):
        assert _repo_dir_problem(cfg, bad), bad
    assert "GITLAB_REPOS" in _repo_dir_problem(cfg, "inconnu")


# ------------------------------------------------------------------ B. verrou

_HOLDER = textwrap.dedent("""
    import sys
    from pathlib import Path
    from opencode_pipeline.lock import acquire_lock
    ok, msg = acquire_lock(Path(sys.argv[1]))
    print("ok" if ok else "ko " + msg, flush=True)
    sys.stdin.read()
""")


def _holder(lock: Path) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(lock)], cwd=ROOT, text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert proc.stdout.readline().strip() == "ok"
    return proc


def test_live_lock_of_another_process_is_never_stolen_or_removed(tmp_path):
    lock = tmp_path / ".pipeline-lock"
    holder = _holder(lock)
    try:
        old = time.time() - 24 * 3600
        os.utime(lock, (old, old))  # run très long : l'âge ne compte plus
        ok, msg = acquire_lock(lock, stale_minutes=1)
        assert not ok and "déjà en cours" in msg
        release_lock(lock)  # pas propriétaire : ne doit rien supprimer
        assert lock.exists()
        assert acquire_lock(lock, stale_minutes=1)[0] is False
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)


def test_lock_of_killed_process_is_taken_over_immediately(tmp_path):
    lock = tmp_path / ".pipeline-lock"
    holder = _holder(lock)
    holder.kill()  # crash / OOM : le noyau libère le verrou
    holder.wait(timeout=10)
    ok, _ = acquire_lock(lock, stale_minutes=10_000)
    assert ok
    release_lock(lock)
    assert not lock.exists()


def test_lock_file_from_previous_version_is_respected_until_stale(tmp_path):
    lock = tmp_path / ".pipeline-lock"
    lock.write_text("2026-10-08T23:00:00Z")
    assert acquire_lock(lock, 120)[0] is False
    old = time.time() - 121 * 60
    os.utime(lock, (old, old))
    assert acquire_lock(lock, 120)[0] is True
    release_lock(lock)


def test_symlinked_lock_path_is_refused(tmp_path):
    target = tmp_path / "target"
    target.write_text("x")
    lock = tmp_path / ".pipeline-lock"
    lock.symlink_to(target)
    ok, msg = acquire_lock(lock)
    assert not ok and "inaccessible" in msg
    assert target.read_text() == "x"


# ------------------------------------------------------------------ D. npm

def _fake_run(monkeypatch, results):
    calls, it = [], iter(results)

    def fake(cmd, cwd, timeout, env=None):
        calls.append(cmd)
        return next(it)

    monkeypatch.setattr(tests_runner, "run", fake)
    return calls


@pytest.mark.parametrize("repo_type", ["node", "angular"])
def test_npm_install_failure_fails_before_running_tests(monkeypatch, tmp_path, repo_type):
    calls = _fake_run(monkeypatch, [CmdResult(1, "", "npm ERR! network")])
    result = tests_runner.run_tests(tmp_path, repo_type, 900)
    assert not result.ok
    assert calls == [["npm", "install"]]  # npm test jamais lancé
    assert "NON lancés" in result.stderr and "npm ERR! network" in result.stderr


def test_npm_ci_is_used_when_a_lockfile_exists(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text("{}")
    calls = _fake_run(monkeypatch, [CmdResult(0, "", ""), CmdResult(0, "ok", "")])
    assert tests_runner.run_tests(tmp_path, "node", 900).ok
    assert calls == [["npm", "ci"], ["npm", "test"]]


def test_dependencies_reinstalled_only_after_change_or_failure(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text("{}")
    ok, ko = CmdResult(0, "", ""), CmdResult(1, "", "boom")
    calls = _fake_run(monkeypatch, [ko, ok, ok, ok])
    install = tests_runner._npm_install_if_needed
    assert install(tmp_path) is ko          # échec : pas de marqueur écrit
    (tmp_path / "node_modules").mkdir()
    assert install(tmp_path) is None        # réessai après échec
    assert install(tmp_path) is None        # à jour : rien
    (tmp_path / "package-lock.json").write_text('{"x": 1}')
    assert install(tmp_path) is None        # lockfile modifié : réinstalle
    (tmp_path / "node_modules").rmdir()
    assert install(tmp_path) is None        # node_modules supprimé : réinstalle
    assert calls == [["npm", "ci"]] * 4

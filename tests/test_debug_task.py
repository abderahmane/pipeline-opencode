"""Tests de debug_task.py (exécution d'une tâche isolée, hors pipeline)."""
from __future__ import annotations

import subprocess

import pytest

import debug_task


class FakeGitLab:
    def __init__(self, issues):
        self._issues = issues

    def list_todo_issues(self, project):
        return self._issues


def _git(path, *args):
    subprocess.run(["git", *args], cwd=path, capture_output=True, text=True, check=True)


def _setup(monkeypatch, tmp_path, issues, *, git_repo=True):
    """Prépare DATA_DIR avec un repo todo-backend (git, un commit) et un faux GitLab.
    Retourne la liste des appels à run_task (vide si l'IA n'est jamais lancée)."""
    data_dir = tmp_path / "data"
    repo = data_dir / "todo-backend"
    repo.mkdir(parents=True)
    if git_repo:
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "T")
        (repo / "base.txt").write_text("base")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setattr(debug_task, "GitLabClient", lambda token, **kwargs: FakeGitLab(issues))
    calls: list[tuple] = []

    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kwargs):
        calls.append((repo_dir, prompt, log_file))
        return 0, "sortie de l'IA"

    monkeypatch.setattr(debug_task, "run_task", fake_run_task)
    # Ne jamais rendre le processus de test non dumpable pour de vrai.
    monkeypatch.setattr(debug_task, "deny_proc_inspection", lambda: calls.append(("deny",)) or True)
    return repo, calls


# --- arguments ---------------------------------------------------------------

def test_parse_args_accepts_flags_before_or_after_the_row_number():
    for argv in (["9", "--no-run"], ["--no-run", "9"]):
        args = debug_task.parse_args(argv)
        assert args.row_number == 9
        assert args.no_run is True
        assert args.force is False
    assert debug_task.parse_args(["9", "--force"]).force is True


def test_parse_args_rejects_a_non_numeric_row_number():
    """Avant : int(args[0]) levait un ValueError avec un traceback brut."""
    with pytest.raises(SystemExit) as excinfo:
        debug_task.parse_args(["abc"])
    assert excinfo.value.code == 2


def test_parse_args_requires_a_row_number():
    with pytest.raises(SystemExit):
        debug_task.parse_args([])


# --- exécution -----------------------------------------------------------------

def test_no_run_shows_the_prompt_without_calling_the_ai(monkeypatch, tmp_path, capsys, sample_issue):
    _, calls = _setup(monkeypatch, tmp_path, [sample_issue], git_repo=False)
    assert debug_task.main(["9", "--no-run"]) == 0
    out = capsys.readouterr().out
    assert "PROMPT BRUT" in out and "Ajoute GET /ping" in out
    assert [c for c in calls if c != ("deny",)] == []


def test_unknown_task_lists_available_rows(monkeypatch, tmp_path, capsys, sample_issue):
    _, calls = _setup(monkeypatch, tmp_path, [sample_issue])
    assert debug_task.main(["99"]) == 1
    out = capsys.readouterr().out
    assert "introuvable" in out and "[9]" in out
    assert [c for c in calls if c != ("deny",)] == []


def test_clean_repo_runs_the_ai_and_logs_in_the_pipeline_log_dir(monkeypatch, tmp_path, capsys, sample_issue):
    repo, calls = _setup(monkeypatch, tmp_path, [sample_issue])
    assert debug_task.main(["9"]) == 0

    runs = [c for c in calls if c != ("deny",)]
    assert len(runs) == 1
    repo_dir, prompt, log_file = runs[0]
    assert repo_dir == repo
    assert "Ajoute GET /ping" in prompt
    # Le log est dans le dossier lu par log-viewer.js, pas dans /tmp
    assert log_file.parent == tmp_path / "data" / ".pipeline-logs"
    assert log_file.name.startswith("run-") and "-debug_9-" in log_file.name
    assert log_file.suffix == ".log"
    out = capsys.readouterr().out
    assert "Branche courante : main" in out
    assert "sortie de l'IA" in out


def test_dirty_repo_is_refused_unless_forced(monkeypatch, tmp_path, capsys, sample_issue):
    """Le script ne fait pas de checkout : lancer l'IA sur un repo contenant du
    travail non commité mélangerait ses modifications aux vôtres."""
    repo, calls = _setup(monkeypatch, tmp_path, [sample_issue])
    (repo / "base.txt").write_text("modifié à la main")
    (repo / "brouillon.txt").write_text("non suivi")

    assert debug_task.main(["9"]) == 1
    out = capsys.readouterr().out
    assert "2 modification(s) non commitée(s)" in out
    assert "--force" in out
    assert [c for c in calls if c != ("deny",)] == []

    assert debug_task.main(["9", "--force"]) == 0
    assert len([c for c in calls if c != ("deny",)]) == 1


def test_missing_repo_directory_is_reported(monkeypatch, tmp_path, capsys, sample_issue):
    repo, calls = _setup(monkeypatch, tmp_path, [sample_issue], git_repo=False)
    repo.rmdir()
    assert debug_task.main(["9"]) == 1
    assert "Repo introuvable" in capsys.readouterr().out
    assert [c for c in calls if c != ("deny",)] == []


def test_directory_that_is_not_a_git_repo_is_refused_unless_forced(monkeypatch, tmp_path, capsys, sample_issue):
    _, calls = _setup(monkeypatch, tmp_path, [sample_issue], git_repo=False)
    assert debug_task.main(["9"]) == 1
    assert "pas un dépôt git" in capsys.readouterr().out
    assert [c for c in calls if c != ("deny",)] == []
    assert debug_task.main(["9", "--force"]) == 0


def test_secrets_are_protected_before_the_ai_is_launched(monkeypatch, tmp_path, sample_issue):
    _, calls = _setup(monkeypatch, tmp_path, [sample_issue])
    assert debug_task.main(["9"]) == 0
    kinds = [c[0] for c in calls]
    assert kinds == ["deny", kinds[1]] and kinds[1] != "deny"  # deny AVANT run_task


def test_debug_task_applies_the_same_ecc_directives_and_env_as_the_pipeline(monkeypatch, tmp_path, capsys, sample_issue):
    _setup(monkeypatch, tmp_path, [sample_issue])
    monkeypatch.setenv("ECC_ENABLED", "true")
    monkeypatch.setenv("ECC_HOOK_PROFILE", "standard")
    seen = {}

    def capturing_run_task(repo_dir, prompt, model, timeout, log_file, **kwargs):
        seen["prompt"], seen["kwargs"] = prompt, kwargs
        return 0, "ok"

    monkeypatch.setattr(debug_task, "run_task", capturing_run_task)
    assert debug_task.main(["9"]) == 0
    assert seen["prompt"].startswith("Avant de coder")
    assert "Ajoute GET /ping" in seen["prompt"]
    assert seen["kwargs"]["extra_env"] == {"ECC_HOOK_PROFILE": "standard"}
    assert "Directives ECC ajoutées" in capsys.readouterr().out


def test_debug_task_leaves_the_prompt_untouched_when_ecc_is_disabled(monkeypatch, tmp_path, sample_issue):
    _setup(monkeypatch, tmp_path, [sample_issue])
    monkeypatch.setenv("ECC_ENABLED", "false")
    seen = {}

    def capturing_run_task(repo_dir, prompt, model, timeout, log_file, **kwargs):
        seen["prompt"], seen["kwargs"] = prompt, kwargs
        return 0, "ok"

    monkeypatch.setattr(debug_task, "run_task", capturing_run_task)
    assert debug_task.main(["9"]) == 0
    assert not seen["prompt"].startswith("Avant de coder")
    assert "extra_env" not in seen["kwargs"]

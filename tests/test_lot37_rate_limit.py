"""Lot 37, point 4 : limite de débit — remise en status::todo avec délai anti-boucle.

- opencode_pipeline.rate_limit : compteur par issue, fenêtre glissante, backoff.
- pipeline : un échec de tâche classé « rate_limit » (classify_failure) est remis en
  status::todo (au lieu de status::error) et reporté au prochain run tant que le délai
  anti-boucle court ; au-delà du plafond, retour à status::error définitif.
- Sélection : les issues en backoff sont écartées du lot (mode normal), pas en mode ciblé."""
from __future__ import annotations

import json

import pytest

from opencode_pipeline import rate_limit
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.pipeline import (
    _requeue_rate_limited,
    _run_pipeline_locked,
    _run_tasks,
)


@pytest.fixture
def config(tmp_path):
    data = tmp_path / "data"
    (data / "todo-backend").mkdir(parents=True)
    cfg = Config(repos=[RepoConfig("todo-backend", "node")], data_dir=data,
                 gitlab_token="fake-token", telegram_bot_token="fake-token",
                 telegram_chat_id="1", tasks_project="fake/tasks",
                 secret_scan_enabled=False)
    cfg.rate_limit_requeue_max = 3
    cfg.rate_limit_backoff_sec = 600
    return cfg


# --- module rate_limit ------------------------------------------------------------------------

def test_record_requeue_then_exhausted(config):
    now = 1_000_000.0
    # Lot 83 (B007) : la boucle compte les requeues successives — la variable
    # de boucle n'est pas utilisée (le compteur vit dans rate_limit).
    for _ in (1, 2, 3):
        assert rate_limit.record_requeue(config, 9, now=now) == "requeue"
    assert rate_limit.record_requeue(config, 9, now=now) == "exhausted"
    state = json.loads(config.rate_limit_file.read_text(encoding="utf-8"))
    assert state["9"]["count"] == 4   # l'excès reste tracé


def test_window_reset_after_six_hours(config):
    now = 1_000_000.0
    for _ in range(3):
        rate_limit.record_requeue(config, 9, now=now)
    # Fenêtre dépassée : le compteur repart de zéro.
    assert rate_limit.record_requeue(config, 9, now=now + rate_limit.WINDOW_SEC + 1) == "requeue"
    state = json.loads(config.rate_limit_file.read_text(encoding="utf-8"))
    assert state["9"]["count"] == 1
    # Les vieilles entrées des AUTRES issues sont purgées.
    rate_limit.record_requeue(config, 10, now=now)
    rate_limit.record_requeue(config, 10, now=now + rate_limit.WINDOW_SEC + 1)
    state = json.loads(config.rate_limit_file.read_text(encoding="utf-8"))
    assert set(state) == {"9", "10"}


def test_backoff_active_only_within_delay(config):
    now = 1_000_000.0
    rate_limit.record_requeue(config, 9, now=now)
    assert rate_limit.backoff_active(config, 9, now=now + 1)
    assert rate_limit.backoff_active(config, 9, now=now + config.rate_limit_backoff_sec - 1)
    assert not rate_limit.backoff_active(config, 9, now=now + config.rate_limit_backoff_sec)
    assert not rate_limit.backoff_active(config, 404, now=now)


def test_corrupt_state_file_is_tolerated(config):
    config.rate_limit_file.parent.mkdir(parents=True, exist_ok=True)
    config.rate_limit_file.write_text("{not json", encoding="utf-8")
    assert rate_limit.load_state(config) == {}
    assert rate_limit.record_requeue(config, 9) == "requeue"
    # L'état corrompu a été écrasé par un état sain, lisible et actif.
    state = json.loads(config.rate_limit_file.read_text(encoding="utf-8"))
    assert state["9"]["count"] == 1
    assert rate_limit.backoff_active(config, 9)


# --- pipeline : reprise sur limite de débit ----------------------------------------------------

class FakeGitLab:
    def __init__(self, issues=None):
        self.issues = issues or []
        self.statuses, self.notes = [], []

    def list_todo_issues(self, project):
        return self.issues

    def list_issues_by_label(self, project, label, updated_before=None):
        return []

    def get_issue(self, project, iid):
        return next((i for i in self.issues if i["iid"] == iid), None)

    def set_status(self, project, iid, add, remove):
        self.statuses.append((iid, add, list(remove)))

    def set_status_confirmed(self, project, iid, add, remove, expected_text_fingerprint=None):
        self.set_status(project, iid, add, remove)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))


class FakeTelegram:
    def __init__(self):
        self.messages = []
        self.suppressed_count = 0

    def send_message(self, chat_id, body, **kwargs):
        self.messages.append(body)


def _task(row=9):
    """Issue GitLab brute (entrée de list_todo_issues)."""
    return {
        "iid": row,
        "labels": ["status::todo", "repo::todo-backend"],
        "title": f"Tâche {row}",
        "description": "## Description\nFaire la chose\n\n## Prompt\nFais la chose.",
        "milestone": None,
        "state": "opened",
        "author": {"username": "alice"},
    }


def _converted(row=9):
    """Tâche convertie par issue_to_task (entrée de _run_tasks)."""
    return {"row_number": row, "Repo": "todo-backend", "Groupe": "",
            "Description": "tâche", "Prompt": "prompt"}


def test_run_tasks_requeues_on_rate_limit(config, monkeypatch):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda *a, **k: (1, "Error: status 429 — too many requests, retry later"))
    _, results = _run_tasks(config, gitlab, telegram, [_converted()], ["todo-backend"], "feat_x")
    assert results[0]["success"] is False
    assert ("status::todo", ["status::in_progress"]) in [(s[1], s[2]) for s in gitlab.statuses]
    assert not any(add == "status::error" for _, add, _ in gitlab.statuses)
    note = next(body for iid, body in gitlab.notes if "Limite de débit" in body)
    assert "--issue 9 --resume" in note          # lot 32 : reprise de la même branche
    assert "600 s" in note                        # délai anti-boucle affiché
    assert rate_limit.backoff_active(config, 9)


def test_run_tasks_fails_definitively_for_other_errors(config, monkeypatch):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda *a, **k: (1, "AssertionError: expected 2 to equal 3"))
    _, results = _run_tasks(config, gitlab, telegram, [_converted()], ["todo-backend"], "feat_x")
    assert any(add == "status::error" for _, add, _ in gitlab.statuses)
    assert not rate_limit.backoff_active(config, 9)


def test_requeue_exhausted_falls_back_to_error(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    for _ in range(config.rate_limit_requeue_max):
        assert rate_limit.record_requeue(config, 9) == "requeue"
    _requeue_rate_limited(config, gitlab, telegram, 9, "status 429 too many requests", "feat_x")
    assert any(add == "status::error" for _, add, _ in gitlab.statuses)
    note = next(body for iid, body in gitlab.notes if "Limite de débit" in body)
    assert "remises en file" in note


def _locked_config(config):
    config.timeout_dev_sec = 10
    config.timeout_test_sec = 10
    config.test_fix_max_total_sec = 60
    return config


def test_selection_skips_issues_in_backoff(config, monkeypatch):
    _locked_config(config)
    rate_limit.record_requeue(config, 9)
    gitlab = FakeGitLab(issues=[_task(9)])
    monkeypatch.setattr("opencode_pipeline.pipeline.GitLabClient", lambda *a, **k: gitlab)
    picked = []

    def fake_select_batch(tasks, max_group):
        picked.extend(t["row_number"] for t in tasks)
        return list(tasks)

    monkeypatch.setattr("opencode_pipeline.pipeline.select_batch", fake_select_batch)
    import opencode_pipeline.pipeline as pipeline

    def fake_run_tasks(cfg, gl, tg, batch, repos, branch, **kwargs):
        raise AssertionError("aucune tâche ne doit être exécutée pendant le backoff")

    monkeypatch.setattr(pipeline, "_run_tasks", fake_run_tasks)
    outcome = _run_pipeline_locked(config, gitlab, FakeTelegram())
    assert outcome["outcome"] == "no_tasks"
    # L'issue en backoff a bien été vue puis écartée.
    assert picked == [9]


def test_selection_target_mode_overrides_backoff(config, monkeypatch):
    _locked_config(config)
    rate_limit.record_requeue(config, 9)
    gitlab = FakeGitLab(issues=[_task(9)])
    monkeypatch.setattr("opencode_pipeline.pipeline.GitLabClient", lambda *a, **k: gitlab)

    executed = []

    def fake_run_tasks(cfg, gl, tg, batch, repos, branch, **kwargs):
        executed.extend(t["row_number"] for t in batch)
        # touched_repos vide : aucun repo à tester, le run s'arrête proprement.
        return [], [{"row_number": 9, "success": False, "repos": ["todo-backend"]}]

    monkeypatch.setattr("opencode_pipeline.pipeline._run_tasks", fake_run_tasks)
    monkeypatch.setattr("opencode_pipeline.pipeline._create_branches", lambda *a, **k: list(a[2]))
    outcome = _run_pipeline_locked(config, gitlab, FakeTelegram(), target_issue=9)
    assert executed == [9]   # le mode ciblé prime sur le backoff
    assert outcome["outcome"] == "no_repos_to_test"

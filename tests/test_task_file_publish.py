"""`--task-file ... --publish` : push de la branche et ouverture de la MR/PR, retours d'issue dans report.md."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import main as cli
from opencode_pipeline.autocorrect import AutocorrectOutcome
from opencode_pipeline.config import Config
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.local_delivery import LocalDelivery
from opencode_pipeline.pipeline import run_pipeline
from opencode_pipeline.task_file import load_task_file

BODY = "---\nrepos: todo-backend\n---\n## Description\nAjouter /ping\n\n## Prompt\nAjoute GET /ping.\n"


def _git(path, *args):
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


class FakeTelegram:
    suppressed_count = 0

    def __init__(self):
        self.messages = []

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True


class FakeGitLab:
    """Remplace GitLabClient : enregistre les créations de MR (le code passe par la forge)."""
    instances: list = []

    def __init__(self, token, *a, **k):
        self.token, self.mrs, self.dry_run = token, [], False
        FakeGitLab.instances.append(self)

    def create_merge_request(self, project, source, target, title, description, draft):
        self.mrs.append((project, source, target, title))
        return {"web_url": "https://gitlab.example/ns/todo-backend/-/merge_requests/7", "iid": 7}

    def current_username(self):
        return "bot"

    def list_open_merge_requests(self, *a, **k):
        return []

    def __getattr__(self, name):   # tout appel de tracker vers GitLab serait un bug en mode publish
        raise AssertionError(f"appel GitLab inattendu : {name}")


def _prepare(config, tmp_path):
    config.default_branch = "main"
    config.tasks_dir = tmp_path / "taches"
    config.tasks_dir.mkdir(parents=True, exist_ok=True)
    repo = config.data_dir / "todo-backend"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("v1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "checkout", "-q", "-b", "feat_x_1")
    path = config.tasks_dir / "001.md"
    path.write_text(BODY, encoding="utf-8")
    return repo, load_task_file(config, path)


def _run(config, task, sink, pushes):
    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kw):
        (repo_dir / "src" / "app.py").write_text("v2\n")
        return 0, "ok"

    def fake_push(repo_dir, remote, branch, sha, *a, **k):
        pushes.append((branch, sha))
        return CmdResult(0, "", "")

    with patch("opencode_pipeline.pipeline.GitLabClient", new=FakeGitLab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=FakeTelegram()), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_x_1"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=CmdResult(0, "", "")), \
         patch("opencode_pipeline.pipeline.run_task", side_effect=fake_run_task), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect",
               return_value=AutocorrectOutcome(CmdResult(0, "tests ok", ""), 0)), \
         patch("opencode_pipeline.git_ops._push", side_effect=fake_push):
        return run_pipeline(config, local_task=task, local_sink=sink)


def test_publish_pousse_et_ouvre_la_mr(config, tmp_path):
    FakeGitLab.instances.clear()
    config.gitlab_token = "tok"
    _repo, task = _prepare(config, tmp_path)
    sink = LocalDelivery(config, task_id=task["row_number"], publish=True)
    pushes: list = []
    outcome = _run(config, task, sink, pushes)
    sink.finalize()

    result = outcome["repo_results"][0]
    assert outcome["tasks_ok"] == 1 and result["status"] == "mr_created"
    assert result["mr_url"].endswith("/merge_requests/7")
    assert len(pushes) == 1 and pushes[0][0] == "feat_x_1"
    assert FakeGitLab.instances[0].mrs[0][1:3] == ("feat_x_1", "main")
    report = (config.data_dir / "results" / task["row_number"] / "report.md").read_text(encoding="utf-8")
    assert "publication" in report and "aucun tracker contacté" in report
    assert "merge_requests/7" in report or "MR" in report


def test_sans_publish_rien_n_est_pousse(config, tmp_path):
    _repo, task = _prepare(config, tmp_path)
    sink = LocalDelivery(config, task_id=task["row_number"])
    pushes: list = []
    with patch("opencode_pipeline.pipeline.GitLabClient", side_effect=AssertionError("construit")):
        outcome = _run_local_only(config, task, sink, pushes)
    assert outcome["repo_results"][0]["status"] == "delivered_local" and pushes == []


def _run_local_only(config, task, sink, pushes):
    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kw):
        (repo_dir / "src" / "app.py").write_text("v2\n")
        return 0, "ok"
    with patch("opencode_pipeline.pipeline.TelegramClient", return_value=FakeTelegram()), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_x_1"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=CmdResult(0, "", "")), \
         patch("opencode_pipeline.pipeline.run_task", side_effect=fake_run_task), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect",
               return_value=AutocorrectOutcome(CmdResult(0, "tests ok", ""), 0)), \
         patch("opencode_pipeline.git_ops._push", side_effect=lambda *a, **k: pushes.append(1)):
        return run_pipeline(config, local_task=task, local_sink=sink)


def test_publish_exige_task_file(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["main.py", "--publish"])
    with pytest.raises(SystemExit):
        cli.parse_args()


def test_publish_accepte_avec_task_file(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["main.py", "--task-file", "t.md", "--publish"])
    assert cli.parse_args().publish is True


def test_makefile_run_agent_accepte_args():
    mk = (Path(__file__).resolve().parent.parent / "Makefile").read_text(encoding="utf-8")
    assert "ARGS ?=" in mk and "python3 main.py $(ARGS)" in mk
    assert "run-agent: agent-up" in mk

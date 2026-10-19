"""Lot 32 — reprise d'une issue (`--issue N --resume`).

Contrats testés :
- `resume_branch_name` : nom de branche DÉTERMINISTE par issue (pas de
  timestamp ni uuid) — deux reprises tombent sur la même branche ;
- `find_branch_for_issue` : la branche du run le plus récent de l'issue est
  retrouvée dans l'historique (runs ciblés ET runs de lot via `issues`) ;
- `branch_work_summary` : le travail déjà présent sur la branche (commits +
  diff --stat) est résumé pour le prompt, ou None si rien à résumer —
  testé avec de VRAIS dépôts git (même choix que test_git_ops.py) ;
- le flux `run_pipeline(resume=True)` réutilise la branche précédente,
  enrichit le prompt de l'IA, et enregistre `issues` dans l'historique ;
- le flux normal (sans --resume) est inchangé.
"""
from __future__ import annotations

import subprocess
import sys
from unittest.mock import patch

import pytest

import main
from opencode_pipeline import history
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.opencode_runner import resume_branch_name
from opencode_pipeline.pipeline import AutocorrectOutcome, run_pipeline

OK = CmdResult(0, "", "")


# ---------------------------------------------------------------------------
# Doubles de test (même principe que test_pipeline_flow.py)
# ---------------------------------------------------------------------------

class FakeGitLab:
    """Enregistre les appels au lieu de contacter GitLab."""

    def __init__(self, issues=None):
        self.issues = issues or []
        self.statuses: list[tuple] = []
        self.notes: list[tuple] = []
        self.mrs: list[dict] = []

    def list_todo_issues(self, project):
        return self.issues

    def get_issue(self, project, iid):
        return None

    def list_issues_by_label(self, project, label, updated_before=None):
        return []

    def list_label_events(self, project, iid):
        return []

    def list_system_notes(self, project, iid):
        return []

    def current_username(self):
        return "pipeline-bot"

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        self.set_status(project, iid, add_label, remove_labels)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def create_merge_request(self, project, source_branch, target_branch, title, description, draft):
        mr = {
            "project": project, "source": source_branch, "target": target_branch,
            "web_url": f"https://gitlab.example/{project}/-/merge_requests/{len(self.mrs) + 1}",
        }
        self.mrs.append(mr)
        return mr

    def statuses_of(self, iid):
        return [s[1] for s in self.statuses if s[0] == iid]


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []
        self.suppressed_count = 0

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True


def _run(config, gitlab, telegram, *, resume=False, target_issue=None, work_summary=None):
    """Lance run_pipeline avec les clients simulés et git/IA patchés.

    Retourne (checkout, run_task_mock, generate_mock, summary_mock) pour que
    chaque test affirme ce qu'il veut sur les appels réellement reçus.
    """
    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_genere_xyz") as gen, \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=OK) as checkout, \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")) as run_task_mock, \
         patch("opencode_pipeline.pipeline._test_with_autocorrect", return_value=AutocorrectOutcome(OK, 0)), \
         patch("opencode_pipeline.pipeline.has_changes", return_value=True), \
         patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]), \
         patch("opencode_pipeline.pipeline.commit_and_push", return_value=OK), \
         patch("opencode_pipeline.pipeline.branch_work_summary", return_value=work_summary) as summary:
        run_pipeline(config, target_issue=target_issue, resume=resume)
    return checkout, run_task_mock, gen, summary


def _last_record(config):
    records = history.read_records(config)
    assert records, "aucun enregistrement d'historique"
    return records[-1]


# ---------------------------------------------------------------------------
# resume_branch_name : déterminisme
# ---------------------------------------------------------------------------

def test_resume_branch_name_is_deterministic():
    assert resume_branch_name(12) == resume_branch_name(12)
    assert resume_branch_name(12) == "feat_resume_issue12"


def test_resume_branch_name_differs_per_issue():
    assert resume_branch_name(9) != resume_branch_name(10)


def test_resume_branch_name_has_no_timestamp_nor_uuid():
    # pas de suffixe horodaté : la branche doit rester stable entre deux reprises
    assert "_" not in resume_branch_name(7).removeprefix("feat_resume_issue")


# ---------------------------------------------------------------------------
# parse_args : --resume exige --issue
# ---------------------------------------------------------------------------

def test_parse_args_resume_requires_issue():
    with patch.object(sys, "argv", ["main.py", "--resume"]):
        with pytest.raises(SystemExit):
            main.parse_args()


def test_parse_args_resume_with_issue_is_accepted():
    with patch.object(sys, "argv", ["main.py", "--issue", "12", "--resume"]):
        args = main.parse_args()
    assert args.issue == 12 and args.resume is True


def test_parse_args_without_resume_keeps_default():
    with patch.object(sys, "argv", ["main.py", "--issue", "12"]):
        args = main.parse_args()
    assert args.resume is False


# ---------------------------------------------------------------------------
# find_branch_for_issue : la branche du dernier run de l'issue
# ---------------------------------------------------------------------------

def _seed(config, **record):
    base = {
        "run_id": "r", "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:01:00+00:00", "duration_sec": 60.0,
        "dry_run": False, "outcome": "completed", "branch_name": None,
        "tasks_total": 1, "tasks_ok": 1, "tasks_ko": 0, "repo_results": [], "error": None,
    }
    history.append_record(config, {**base, **record})


def test_find_branch_for_issue_via_targeted_record(config):
    _seed(config, target_issue=9, branch_name="feat_prev_1")
    assert history.find_branch_for_issue(config, 9) == "feat_prev_1"


def test_find_branch_for_issue_via_batch_issues_list(config):
    _seed(config, issues=[9, 10], branch_name="feat_lot_2")
    assert history.find_branch_for_issue(config, 9) == "feat_lot_2"
    assert history.find_branch_for_issue(config, 10) == "feat_lot_2"


def test_find_branch_for_issue_prefers_the_newest_record(config):
    _seed(config, target_issue=9, branch_name="feat_old_1")
    _seed(config, issues=[9], branch_name="feat_new_2")
    assert history.find_branch_for_issue(config, 9) == "feat_new_2"


def test_find_branch_for_issue_skips_records_without_branch(config):
    _seed(config, target_issue=9, branch_name=None, outcome="no_tasks")
    _seed(config, target_issue=9, branch_name="feat_older_3")
    assert history.find_branch_for_issue(config, 9) == "feat_older_3"


def test_find_branch_for_issue_returns_none_when_unknown(config):
    _seed(config, target_issue=4, branch_name="feat_other")
    assert history.find_branch_for_issue(config, 9) is None


def test_find_branch_for_issue_without_history_file(config):
    assert history.find_branch_for_issue(config, 9) is None


# ---------------------------------------------------------------------------
# branch_work_summary : résumé du travail existant (vrais dépôts git)
# ---------------------------------------------------------------------------

def _repo_with_branch(path, branch, subjects):
    """Dépôt git minimal : main + branche avec un commit par sujet."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "base.txt").write_text("base")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    if subjects:
        subprocess.run(["git", "checkout", "-q", "-b", branch], cwd=path, check=True)
        for i, subject in enumerate(subjects):
            (path / f"f{i}.txt").write_text(subject)
            subprocess.run(["git", "add", "-A"], cwd=path, check=True)
            subprocess.run(["git", "commit", "-q", "-m", subject], cwd=path, check=True)


def test_branch_work_summary_lists_commits_and_stat(tmp_path):
    _repo_with_branch(tmp_path, "feat_resume_issue9", ["ajoute GET /ping", "corrige le nommage"])
    summary = _branch_work_summary(tmp_path)
    assert summary is not None
    assert "## Reprise" in summary
    assert "feat_resume_issue9" in summary
    assert "ajoute GET /ping" in summary and "corrige le nommage" in summary
    assert "f0.txt" in summary  # le diff --stat mentionne les fichiers touchés


def test_branch_work_summary_is_none_when_branch_has_no_commit(tmp_path):
    _repo_with_branch(tmp_path, "feat_resume_issue9", [])
    assert _branch_work_summary(tmp_path) is None


def test_branch_work_summary_is_none_when_branch_does_not_exist(tmp_path):
    _repo_with_branch(tmp_path, "autre_branche", ["travail"])
    assert _branch_work_summary(tmp_path) is None


def test_branch_work_summary_respects_max_commits(tmp_path):
    _repo_with_branch(tmp_path, "feat_resume_issue9", ["c1", "c2", "c3"])
    summary = _branch_work_summary(tmp_path, max_commits=2)
    # Assertion par FIN DE LIGNE (« <hash> c3 ») et pas par sous-chaîne : un
    # hash court hexadécimal peut CONTENIR « c1 » (ex. 2c1ac5f) et faisait
    # échouer ce test une fois sur ~20 (flocon constaté à la validation du
    # lot 70) — le sujet en fin de ligne est stable, le hash est aléatoire.
    assert any(ligne.endswith(" c3") for ligne in summary.splitlines())   # les plus récents d'abord
    assert not any(ligne.endswith(" c1") for ligne in summary.splitlines())


def _branch_work_summary(path, **kw):
    from opencode_pipeline.git_ops import branch_work_summary
    return branch_work_summary(path, "main", "feat_resume_issue9", **kw)


# ---------------------------------------------------------------------------
# Flux complet : run_pipeline(resume=True)
# ---------------------------------------------------------------------------

def _issue(iid=9):
    return {
        "iid": iid,
        "labels": ["status::todo", "repo::todo-backend"],
        "description": "## Description\nAjouter un endpoint ping\n\n## Prompt\nAjoute GET /ping.",
        "title": "Endpoint ping", "milestone": None, "state": "opened",
    }


def test_resume_reuses_the_branch_from_history(config):
    _seed(config, target_issue=9, branch_name="feat_prev_1")
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    checkout, _, gen, _ = _run(config, gitlab, telegram, resume=True, target_issue=9)
    assert checkout.call_args.args[1] == "feat_prev_1"     # branche précédente réutilisée
    gen.assert_not_called()                                 # pas de nom unique régénéré
    assert _last_record(config)["branch_name"] == "feat_prev_1"


def test_resume_without_history_uses_deterministic_branch(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    checkout, _, gen, _ = _run(config, gitlab, telegram, resume=True, target_issue=9)
    assert checkout.call_args.args[1] == "feat_resume_issue9"
    gen.assert_not_called()


def test_resume_enriches_the_prompt_with_existing_work(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    _, run_task_mock, _, summary = _run(
        config, gitlab, telegram, resume=True, target_issue=9,
        work_summary="## Reprise (lot 32)\nCommits déjà présents sur la branche :",
    )
    summary.assert_called_once()
    assert "Reprise" in run_task_mock.call_args.args[1]


def test_resume_keeps_prompt_unchanged_when_branch_is_new(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    _, run_task_mock, _, summary = _run(
        config, gitlab, telegram, resume=True, target_issue=9, work_summary=None,
    )
    summary.assert_called_once()
    assert "Reprise" not in run_task_mock.call_args.args[1]
    assert run_task_mock.call_args.args[1] == "Ajoute GET /ping."


def test_without_resume_the_naming_is_unchanged(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    checkout, _, gen, summary = _run(config, gitlab, telegram, resume=False)
    assert checkout.call_args.args[1] == "feat_genere_xyz"
    gen.assert_called_once()
    summary.assert_not_called()      # pas de résumé de branche hors reprise


def test_completed_run_records_the_issues_of_the_batch(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    _run(config, gitlab, telegram, resume=False)
    record = _last_record(config)
    assert record["issues"] == [9]
    assert record["target_issue"] is None    # run de lot : la liste `issues` fait le lien


def test_resume_run_records_both_issue_links(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    _run(config, gitlab, telegram, resume=True, target_issue=9)
    record = _last_record(config)
    assert record["target_issue"] == 9
    assert record["issues"] == [9]

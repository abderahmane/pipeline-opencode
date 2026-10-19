"""Tests de opencode_pipeline.pipeline."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.gitlab_client import GitLabClient
from opencode_pipeline.pipeline import (
    _diagnose_target_issue,
    _safe,
    _send_run_summary,
    _test_with_autocorrect,
    _write_heartbeat,
    select_batch,
)
from opencode_pipeline.telegram_client import TelegramClient, markdown_unbalanced

# ---------------------------------------------------------------------------
# select_batch
# ---------------------------------------------------------------------------

def test_select_batch_empty_returns_empty():
    assert select_batch([], 5) == []


def test_select_batch_single_task_no_groupe():
    tasks = [{"row_number": 1, "Groupe": ""}]
    assert select_batch(tasks, 5) == tasks


def test_select_batch_groups_by_groupe():
    tasks = [
        {"row_number": 1, "Groupe": "A"},
        {"row_number": 2, "Groupe": "A"},
        {"row_number": 3, "Groupe": "B"},
    ]
    batch = select_batch(tasks, 5)
    assert [t["row_number"] for t in batch] == [1, 2]


def test_select_batch_respects_max_group_size():
    tasks = [{"row_number": i, "Groupe": "A"} for i in range(1, 8)]
    batch = select_batch(tasks, 3)
    assert len(batch) == 3


def test_select_batch_sorts_by_row_number():
    tasks = [
        {"row_number": 3, "Groupe": ""},
        {"row_number": 1, "Groupe": ""},
        {"row_number": 2, "Groupe": ""},
    ]
    batch = select_batch(tasks, 5)
    assert batch[0]["row_number"] == 1  # la plus ancienne (isolée) est prise


# ---------------------------------------------------------------------------
# _safe
# ---------------------------------------------------------------------------

def test_safe_absorbs_exception():
    def echoue():
        raise RuntimeError("boom")

    assert _safe("test", echoue) is None  # ne lève pas


def test_safe_returns_value_on_success():
    assert _safe("test", lambda: 42) == 42


# ---------------------------------------------------------------------------
# _diagnose_target_issue
# ---------------------------------------------------------------------------

def test_diagnose_target_issue_not_found(config):
    gitlab = GitLabClient("fake")
    with patch.object(GitLabClient, "get_issue", return_value=None):
        msg = _diagnose_target_issue(config, gitlab, 999, [])
    assert "n'existe pas" in msg


def test_diagnose_target_issue_wrong_status(config):
    gitlab = GitLabClient("fake")
    fake_issue = {"state": "opened", "labels": ["status::in_progress"]}
    with patch.object(GitLabClient, "get_issue", return_value=fake_issue):
        msg = _diagnose_target_issue(config, gitlab, 12, [])
    assert "status::in_progress" in msg
    assert "n'est pas status::todo" in msg


def test_diagnose_target_issue_closed(config):
    gitlab = GitLabClient("fake")
    fake_issue = {"state": "closed", "labels": ["status::to_test"]}
    with patch.object(GitLabClient, "get_issue", return_value=fake_issue):
        msg = _diagnose_target_issue(config, gitlab, 3, [])
    assert "FERMÉE" in msg


# ---------------------------------------------------------------------------
# _test_with_autocorrect
# ---------------------------------------------------------------------------

def test_autocorrect_succeeds_after_retries(config, tmp_path):
    config.test_fix_max_attempts = 3
    calls = {"tests": 0, "fix": 0}

    def fake_run_tests(repo_dir, repo_type, timeout):
        calls["tests"] += 1
        return CmdResult(0, "ok", "") if calls["tests"] > 2 else CmdResult(1, "", "erreur")

    def fake_run_task(repo_dir, prompt, model, timeout, log_file):
        calls["fix"] += 1
        assert model == config.model_fix
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("fix")
        return 0, "fix"

    with patch("opencode_pipeline.pipeline.run_tests", fake_run_tests), \
         patch("opencode_pipeline.pipeline.run_task", fake_run_task):
        result, attempts, _, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert result.ok
    assert attempts == 2


def test_autocorrect_gives_up_after_max_attempts(config, tmp_path):
    config.test_fix_max_attempts = 2

    def fake_run_tests(repo_dir, repo_type, timeout):
        return CmdResult(1, "", "toujours en échec")

    def fake_run_task(repo_dir, prompt, model, timeout, log_file):
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("fix")
        return 0, "fix"

    with patch("opencode_pipeline.pipeline.run_tests", fake_run_tests), \
         patch("opencode_pipeline.pipeline.run_task", fake_run_task):
        result, attempts, _, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert not result.ok
    assert attempts == 2


def test_autocorrect_disabled_when_max_attempts_zero(config, tmp_path):
    config.test_fix_max_attempts = 0
    fix_mock = MagicMock()

    with patch("opencode_pipeline.pipeline.run_tests", lambda *a, **k: CmdResult(1, "", "échec")), \
         patch("opencode_pipeline.pipeline.run_task", fix_mock):
        result, attempts, _, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert not result.ok
    assert attempts == 0
    fix_mock.assert_not_called()


def test_autocorrect_no_attempt_needed_when_tests_pass_first_try(config, tmp_path):
    with patch("opencode_pipeline.pipeline.run_tests", lambda *a, **k: CmdResult(0, "ok", "")), \
         patch("opencode_pipeline.pipeline.run_task") as fix_mock:
        result, attempts, _, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert result.ok
    assert attempts == 0
    fix_mock.assert_not_called()


def test_autocorrect_stops_on_global_time_budget(config, tmp_path):
    """Le budget cumulé doit arrêter la boucle même s'il reste des tentatives."""
    config.test_fix_max_attempts = 10
    config.test_fix_max_total_sec = 0  # budget déjà épuisé dès le départ

    fix_mock = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests", lambda *a, **k: CmdResult(1, "", "échec")), \
         patch("opencode_pipeline.pipeline.run_task", fix_mock):
        result, attempts, _, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert not result.ok
    assert attempts == 0
    fix_mock.assert_not_called()



def test_autocorrect_is_not_attempted_for_an_unknown_repo_type(config, tmp_path):
    """Un type inconnu est une erreur de config : demander à l'IA de « corriger » serait absurde."""
    fix_mock = MagicMock()
    with patch("opencode_pipeline.pipeline.run_task", fix_mock):
        result, attempts, _, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "nodejs")

    assert not result.ok and attempts == 0
    fix_mock.assert_not_called()


# ---------------------------------------------------------------------------
# _send_run_summary
# ---------------------------------------------------------------------------

def test_send_run_summary_full_success(config):
    telegram = TelegramClient("fake", dry_run=False)
    with patch.object(TelegramClient, "send_message") as mock_send:
        _send_run_summary(
            config, telegram, "feat_x", tasks_ok=1, tasks_ko=0,
            repo_results=[{"repo_name": "todo-backend", "status": "mr_created", "mr_url": "https://x/16"}],
        )
    text = mock_send.call_args[0][1]
    assert text.startswith("✅")
    # L'URL de MR part sous forme de lien Markdown (cible non scannée pour les entités).
    assert "[MR](https://x/16)" in text


def test_send_run_summary_with_gitlab_mr_url_stays_markdown_valid(config):
    """Cas réel du run #19 : une URL de MR GitLab contient toujours « merge_requests » —
    son underscore, injecté hors code span, ouvrait une entité italique jamais fermée et
    Telegram refusait tout le récap (HTTP 400, envoi dégradé sans mise en forme). Le
    récap complet (URL de MR, chemin de patch à underscores) doit rester équilibré."""
    url = "https://gitlab.com/abdasidi/todo-backend/-/merge_requests/23"
    telegram = TelegramClient("fake", dry_run=False)
    with patch.object(TelegramClient, "send_message") as mock_send:
        _send_run_summary(
            config, telegram, "feat_corrections_retour_securite_261017112103_2ec620c9",
            tasks_ok=1, tasks_ko=0,
            repo_results=[{"repo_name": "todo-backend", "status": "mr_created", "mr_url": url,
                           "patch": "data/patches/feat_corrections_retour_securite_261017112103_2ec620c9.patch"}],
        )
    text = mock_send.call_args[0][1]
    assert url in text
    assert "patch : `data/patches/feat_corrections_retour_securite_261017112103_2ec620c9.patch`" in text
    assert markdown_unbalanced(text) is False


def test_send_run_summary_with_failures_uses_warning_icon(config):
    telegram = TelegramClient("fake", dry_run=False)
    with patch.object(TelegramClient, "send_message") as mock_send:
        _send_run_summary(config, telegram, "feat_x", tasks_ok=0, tasks_ko=1, repo_results=[])
    text = mock_send.call_args[0][1]
    assert text.startswith("⚠️")


def test_send_run_summary_mentions_fix_attempts(config):
    telegram = TelegramClient("fake", dry_run=False)
    with patch.object(TelegramClient, "send_message") as mock_send:
        _send_run_summary(
            config, telegram, "feat_x", tasks_ok=1, tasks_ko=0,
            repo_results=[{"repo_name": "todo-backend", "status": "mr_created", "mr_url": None, "fix_attempts": 2}],
        )
    text = mock_send.call_args[0][1]
    assert "auto-correction" in text
    assert "2 tentative" in text


def test_send_run_summary_always_sends_even_with_empty_results(config):
    """Le point central de la demande : un message part même en cas de succès."""
    telegram = TelegramClient("fake", dry_run=False)
    with patch.object(TelegramClient, "send_message") as mock_send:
        _send_run_summary(config, telegram, "feat_x", tasks_ok=1, tasks_ko=0, repo_results=[])
    mock_send.assert_called_once()


# ---------------------------------------------------------------------------
# _write_heartbeat (dead man's switch)
# ---------------------------------------------------------------------------

def test_write_heartbeat_creates_file(config):
    assert not config.heartbeat_file.exists()
    _write_heartbeat(config)
    assert config.heartbeat_file.exists()


def test_write_heartbeat_content_is_parseable_iso_datetime(config):
    import datetime as dt

    _write_heartbeat(config)
    content = config.heartbeat_file.read_text()
    parsed = dt.datetime.fromisoformat(content)  # ne doit pas lever d'exception
    assert parsed.tzinfo is not None  # timezone-aware, pas naive


def test_write_heartbeat_does_not_raise_on_unwritable_path(config):
    """Un souci d'écriture du heartbeat ne doit jamais faire planter le pipeline."""
    config.data_dir = config.data_dir / "chemin" / "qui" / "n_existe" / "pas_du_tout"
    _write_heartbeat(config)  # ne doit jamais lever, quoi qu'il arrive (best-effort)

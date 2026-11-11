"""Tests de opencode_pipeline.config."""
from __future__ import annotations

import pytest

from opencode_pipeline.config import Config


def test_default_repos():
    c = Config()
    assert c.repo_names() == ["todo-backend", "todo-frontend"]
    assert c.repo_type("todo-frontend") == "angular"
    assert c.repo_type("todo-backend") == "node"


def test_repo_type_unknown_returns_none():
    c = Config()
    assert c.repo_type("inexistant") is None


def test_log_dir_and_lock_file_derived_from_data_dir(tmp_path):
    c = Config(data_dir=tmp_path)
    assert c.log_dir == tmp_path / ".pipeline-logs"
    assert c.lock_file == tmp_path / ".pipeline-lock"


@pytest.mark.parametrize(
    "env_var, attr, env_value, expected",
    [
        ("MODEL_DEV", "model_dev", "custom-model", "custom-model"),
        ("MODEL_BRANCHE", "model_branche", "custom-branche", "custom-branche"),
        ("MODEL_FIX", "model_fix", "custom-fix", "custom-fix"),
        ("DRY_RUN", "dry_run", "true", True),
        ("DRY_RUN", "dry_run", "false", False),
        ("DRY_RUN", "dry_run", "1", True),
        ("MR_DRAFT", "mr_draft", "false", False),
        ("MR_DRAFT_PREFIX", "mr_draft_prefix", "WIP: ", "WIP: "),
        ("TIMEOUT_DEV_SEC", "timeout_dev_sec", "60", 60),
        ("TIMEOUT_TEST_SEC", "timeout_test_sec", "30", 30),
        ("TEST_FIX_MAX_ATTEMPTS", "test_fix_max_attempts", "5", 5),
        ("TEST_FIX_MAX_TOTAL_SEC", "test_fix_max_total_sec", "120", 120),
        ("HEARTBEAT_MAX_AGE_SEC", "heartbeat_max_age_sec", "1800", 1800),
        ("WATCHDOG_ALERT_COOLDOWN_SEC", "watchdog_alert_cooldown_sec", "600", 600),
        ("LOCK_STALE_MINUTES", "lock_stale_minutes", "30", 30),
        ("OPENCODE_MAX_TRIES", "opencode_max_tries", "4", 4),
        ("OPENCODE_RETRY_WAIT_SEC", "opencode_retry_wait_sec", "2.5", 2.5),
    ],
)
def test_env_override(monkeypatch, env_var, attr, env_value, expected):
    monkeypatch.setenv(env_var, env_value)
    c = Config()
    assert getattr(c, attr) == expected


def test_env_override_absent_uses_default(monkeypatch):
    for var in ("MODEL_DEV", "DRY_RUN", "MR_DRAFT"):
        monkeypatch.delenv(var, raising=False)
    c = Config()
    assert c.model_dev == "glm-flash/glm-5.3-flash"
    assert c.dry_run is False
    assert c.mr_draft is True


def test_telegram_max_messages_per_run_default(monkeypatch):
    monkeypatch.delenv("TELEGRAM_MAX_MESSAGES_PER_RUN", raising=False)
    assert Config().telegram_max_messages_per_run == 5


def test_telegram_max_messages_per_run_zero_means_no_limit(monkeypatch):
    """Convention spécifique à cette variable : 0 = pas de limite (None),
    contrairement au comportement brut de TelegramClient(max_messages_per_run=0)
    qui, lui, bloque tout — voir tests/test_telegram_client.py."""
    monkeypatch.setenv("TELEGRAM_MAX_MESSAGES_PER_RUN", "0")
    assert Config().telegram_max_messages_per_run is None


def test_telegram_max_messages_per_run_explicit_value(monkeypatch):
    monkeypatch.setenv("TELEGRAM_MAX_MESSAGES_PER_RUN", "10")
    assert Config().telegram_max_messages_per_run == 10


def test_allowed_authors_defaults_to_empty_meaning_no_filter(monkeypatch):
    monkeypatch.delenv("ALLOWED_AUTHORS", raising=False)
    assert Config().allowed_authors == []


def test_allowed_authors_is_parsed_trimmed_and_lowercased(monkeypatch):
    monkeypatch.setenv("ALLOWED_AUTHORS", " Alice, BOB ,, carol ")
    assert Config().allowed_authors == ["alice", "bob", "carol"]


def test_namespace_and_tasks_project_can_be_overridden_by_env(monkeypatch):
    monkeypatch.setenv("GITLAB_NAMESPACE", "mon-groupe")
    monkeypatch.setenv("GITLAB_TASKS_PROJECT", "mon-groupe/mes-taches")
    config = Config()
    assert config.namespace == "mon-groupe"
    assert config.tasks_project == "mon-groupe/mes-taches"


def test_telegram_chat_id_has_no_hardcoded_default(monkeypatch):
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert Config().telegram_chat_id == ""


def test_rejected_issues_file_lives_in_data_dir(tmp_path):
    assert Config(data_dir=tmp_path).rejected_issues_file == tmp_path / ".pipeline-rejected-issues"


def test_ecc_settings_defaults_are_safe(monkeypatch):
    """Tout ECC est désactivé par défaut ; le profil de hooks par défaut est « strict »."""
    for name in ("ECC_ENABLED", "ECC_HOOK_PROFILE", "ECC_CODE_REVIEW_ENABLED", "ECC_SECURITY_REVIEW_ENABLED",
                 "ECC_SECURITY_REVIEW_BLOCKING", "ECC_COMMIT_MESSAGE_ENABLED", "ECC_SECONDARY_TIMEOUT_SEC"):
        monkeypatch.delenv(name, raising=False)
    config = Config()
    assert config.ecc_enabled is False
    assert config.ecc_hook_profile == "strict"
    assert config.ecc_code_review_enabled is False
    assert config.ecc_security_review_enabled is False
    assert config.ecc_security_review_blocking is False   # une revue LLM ne bloque jamais par défaut
    assert config.ecc_commit_message_enabled is False
    assert config.ecc_secondary_timeout_sec == 180


def test_ecc_settings_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("ECC_ENABLED", "true")
    monkeypatch.setenv("ECC_HOOK_PROFILE", "minimal")
    monkeypatch.setenv("ECC_CODE_REVIEW_ENABLED", "yes")
    monkeypatch.setenv("ECC_SECURITY_REVIEW_ENABLED", "1")
    monkeypatch.setenv("ECC_SECURITY_REVIEW_BLOCKING", "true")
    monkeypatch.setenv("ECC_COMMIT_MESSAGE_ENABLED", "true")
    monkeypatch.setenv("ECC_SECONDARY_TIMEOUT_SEC", "42")
    config = Config()
    assert config.ecc_enabled and config.ecc_code_review_enabled and config.ecc_security_review_enabled
    assert config.ecc_security_review_blocking and config.ecc_commit_message_enabled
    assert config.ecc_hook_profile == "minimal" and config.ecc_secondary_timeout_sec == 42


# ---------------------------------------------------------------------------
# Lot 6 : GITLAB_REPOS et branche cible configurables
# ---------------------------------------------------------------------------

def test_gitlab_repos_env_overrides_default_repos(monkeypatch):
    monkeypatch.delenv("GIT_DEFAULT_BRANCH", raising=False)
    monkeypatch.setenv("GITLAB_REPOS", "api:spring, web:angular:develop ,")
    c = Config()
    assert c.repo_names() == ["api", "web"]
    assert c.repo_type("api") == "spring"
    assert c.target_branch("web") == "develop"
    assert c.target_branch("api") == "main"


def test_git_default_branch_env(monkeypatch):
    monkeypatch.delenv("GITLAB_REPOS", raising=False)
    monkeypatch.setenv("GIT_DEFAULT_BRANCH", "master")
    c = Config()
    assert c.repo_names() == ["todo-backend", "todo-frontend"]
    assert c.default_branch == "master"
    assert c.target_branch("todo-backend") == "master"


@pytest.mark.parametrize("raw", ["api", "api:node:dev:x", "api:", ":node", "api:node,api:angular", ",,"])
def test_gitlab_repos_invalid_values_are_rejected(monkeypatch, raw):
    monkeypatch.setenv("GITLAB_REPOS", raw)
    with pytest.raises(ValueError):
        Config()


# --- REPOS (nom neutre) et GITLAB_REPOS (ancien nom, alias) ---------------------------------------------------------
def test_repos_est_lu_et_gitlab_repos_reste_un_alias(monkeypatch):
    from opencode_pipeline.config import Config

    monkeypatch.delenv("REPOS", raising=False)
    monkeypatch.setenv("GITLAB_REPOS", "ancien:node")
    assert Config().repo_names() == ["ancien"]
    monkeypatch.setenv("REPOS", "nouveau:spring,web:angular:develop")
    config = Config()
    assert config.repo_names() == ["nouveau", "web"]  # REPOS l'emporte
    assert config.repo_type("nouveau") == "spring" and config.target_branch("web") == "develop"


def test_repos_vide_retombe_sur_gitlab_repos_puis_sur_les_valeurs_par_defaut(monkeypatch):
    from opencode_pipeline.config import Config

    monkeypatch.setenv("REPOS", "  ")
    monkeypatch.setenv("GITLAB_REPOS", "ancien:node")
    assert Config().repo_names() == ["ancien"]
    monkeypatch.delenv("GITLAB_REPOS")
    assert Config().repo_names() == ["todo-backend", "todo-frontend"]


def test_repos_invalide_cite_les_deux_noms(monkeypatch):
    import pytest

    from opencode_pipeline.config import Config

    monkeypatch.setenv("REPOS", "sans-type")
    with pytest.raises(ValueError, match="REPOS/GITLAB_REPOS"):
        Config()

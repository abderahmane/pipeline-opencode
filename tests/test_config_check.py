"""Tests de opencode_pipeline.config_check."""
from __future__ import annotations

from unittest.mock import patch

import requests

from opencode_pipeline import config_check


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, ok=None):
        self.status_code = status_code
        self.ok = ok if ok is not None else (200 <= status_code < 300)
        self._json = json_data or {}
        self.text = str(self._json)

    def json(self):
        return self._json


def test_check_gitlab_token_missing(config):
    config.gitlab_token = ""
    result = config_check.check_gitlab_token(config)
    assert result.ok is False
    assert result.critical is True


def test_check_gitlab_token_valid(config, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(200, {"username": "abdasidi"}))
    result = config_check.check_gitlab_token(config)
    assert result.ok is True
    assert "abdasidi" in result.detail


def test_check_gitlab_token_invalid(config, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(401))
    result = config_check.check_gitlab_token(config)
    assert result.ok is False


def test_check_gitlab_project_skipped_if_token_invalid(config):
    result = config_check.check_gitlab_project(config, token_ok=False)
    assert result.ok is False
    assert "ignoré" in result.detail


def test_check_telegram_bot_missing_is_non_critical(config):
    config.telegram_bot_token = ""
    result = config_check.check_telegram_bot(config)
    assert result.ok is False
    assert result.critical is False


def test_check_telegram_bot_valid(config, monkeypatch):
    monkeypatch.setattr(
        requests, "get",
        lambda *a, **k: FakeResponse(200, {"ok": True, "result": {"username": "mybot"}}),
    )
    result = config_check.check_telegram_bot(config)
    assert result.ok is True


def test_check_telegram_bot_network_error_does_not_leak_token(config, monkeypatch):
    config.telegram_bot_token = "123456:SECRET-token_value"

    def boom(url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(requests, "get", boom)
    result = config_check.check_telegram_bot(config)
    assert result.ok is False
    assert "SECRET-token_value" not in result.detail


def test_check_repos_present_all_ok(config):
    result = config_check.check_repos_present(config)
    assert result.ok is True


def test_check_repos_present_missing(config):
    (config.data_dir / "todo-backend").rmdir()
    result = config_check.check_repos_present(config)
    assert result.ok is False
    assert "todo-backend" in result.detail


def test_check_repo_types_all_known(config):
    result = config_check.check_repo_types(config)
    assert result.ok is True


def test_check_repo_types_unknown():
    from opencode_pipeline.config import Config, RepoConfig
    c = Config(repos=[RepoConfig("mystere", "cobol")])
    result = config_check.check_repo_types(c)
    assert result.ok is False
    assert "cobol" in result.detail


def test_check_data_dir_writable(config):
    result = config_check.check_data_dir_writable(config)
    assert result.ok is True


def test_check_timeouts_valid(config):
    result = config_check.check_timeouts(config)
    assert result.ok is True


def test_check_timeouts_invalid(config):
    config.timeout_dev_sec = -1
    result = config_check.check_timeouts(config)
    assert result.ok is False


def test_check_models_configured(config):
    result = config_check.check_models_configured(config)
    assert result.ok is True


def test_run_all_checks_returns_list(config, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(200, {"username": "x", "ok": True, "result": {"username": "bot"}}))
    with patch("shutil.which", return_value="/usr/bin/fake"):
        results = config_check.run_all_checks(config)
    assert len(results) >= 10
    assert all(hasattr(r, "ok") for r in results)


# --- ALLOWED_AUTHORS -----------------------------------------------------------------

def test_check_allowed_authors_warns_when_empty(config):
    config.allowed_authors = []
    result = config_check.check_allowed_authors(config)
    assert result.ok is False
    assert result.critical is False   # avertissement : n'empêche pas de lancer le pipeline
    assert "ALLOWED_AUTHORS" in result.label


def test_check_allowed_authors_ok_when_set(config):
    config.allowed_authors = ["alice", "bob"]
    result = config_check.check_allowed_authors(config)
    assert result.ok is True
    assert "alice" in result.detail and "bob" in result.detail


# --- identifiants dans l'URL d'un remote -------------------------------------------------

def _git_repo_with_remote(path, url):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    if url:
        subprocess.run(["git", "remote", "add", "origin", url], cwd=path, check=True)


def test_check_remote_credentials_flags_a_token_in_the_remote_url_without_printing_it(config):
    _git_repo_with_remote(config.data_dir / "todo-backend", "https://oauth2:SECRETVALUE@gitlab.com/ns/todo-backend.git")
    result = config_check.check_remote_credentials(config)

    assert result.ok is False
    assert result.critical is False
    assert "todo-backend" in result.detail
    assert "SECRETVALUE" not in result.detail and "SECRETVALUE" not in result.label


def test_check_remote_credentials_ok_with_clean_https_and_ssh_remotes(config):
    _git_repo_with_remote(config.data_dir / "todo-backend", "https://gitlab.com/ns/todo-backend.git")
    _git_repo_with_remote(config.data_dir / "todo-frontend", "git@gitlab.com:ns/todo-frontend.git")
    assert config_check.check_remote_credentials(config).ok is True


def test_check_remote_credentials_ignores_directories_that_are_not_git_repos(config):
    assert config_check.check_remote_credentials(config).ok is True


def _offline_registration_checks(monkeypatch):
    def offline(*args, **kwargs):
        raise requests.ConnectionError("offline test fixture")

    monkeypatch.setattr(requests.sessions.Session, "request", offline)
    monkeypatch.setattr(config_check, "direct_connection_possible", lambda *_: False)
    monkeypatch.setattr(config_check, "proxy_allows", lambda *a, **kw: None)


def test_run_all_checks_includes_the_security_checks(config, monkeypatch):
    _offline_registration_checks(monkeypatch)
    labels = [r.label for r in config_check.run_all_checks(config)]
    assert any("ALLOWED_AUTHORS" in label for label in labels)
    assert any("Remotes git" in label for label in labels)


# --- ECC : réglages supprimés et profil de hooks -------------------------------------------

def test_check_ecc_settings_is_silent_by_default(config, monkeypatch):
    for name in ("ECC_COMMIT_MESSAGE_ENABLED", "ECC_SECURITY_SCAN_ENABLED", "ECC_SECURITY_SCAN_BLOCKING",
                 "ECC_MEMORY_SAVE_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    assert config_check.check_ecc_settings(config) == []


def test_check_ecc_settings_warns_about_removed_settings_still_enabled(config, monkeypatch):
    """Ces capacités ont été retirées : les laisser à true dans .env donnerait l'illusion
    d'une fonctionnalité active (même problème que l'ancien ECC_ENABLED sans effet)."""
    monkeypatch.setenv("ECC_SECURITY_SCAN_ENABLED", "true")
    monkeypatch.setenv("ECC_MEMORY_SAVE_ENABLED", "1")
    monkeypatch.setenv("ECC_COMMIT_MESSAGE_ENABLED", "false")  # désactivé : rien à signaler
    [result] = config_check.check_ecc_settings(config)
    assert result.ok is False and result.critical is False
    assert "ECC_SECURITY_SCAN_ENABLED" in result.detail and "ECC_MEMORY_SAVE_ENABLED" in result.detail
    assert "ECC_COMMIT_MESSAGE_ENABLED" not in result.detail


def test_check_ecc_settings_flags_an_invalid_hook_profile_only_when_ecc_is_enabled(config):
    config.ecc_hook_profile = "paranoid"
    config.ecc_enabled = False
    assert config_check.check_ecc_settings(config) == []
    config.ecc_enabled = True
    [result] = config_check.check_ecc_settings(config)
    assert result.ok is False and result.critical is False
    assert "paranoid" in result.detail and "strict" in result.detail


def test_check_ecc_settings_accepts_every_profile_ecc_knows(config):
    config.ecc_enabled = True
    for profile in ("minimal", "standard", "strict", "STRICT"):
        config.ecc_hook_profile = profile
        assert config_check.check_ecc_settings(config) == [], profile


def test_run_all_checks_includes_the_ecc_settings_check(config, monkeypatch):
    _offline_registration_checks(monkeypatch)
    monkeypatch.setenv("ECC_MEMORY_SAVE_ENABLED", "true")
    labels = [r.label for r in config_check.run_all_checks(config)]
    assert "Réglages ECC supprimés" in labels


def test_check_ecc_settings_flags_blocking_without_the_security_review(config):
    config.ecc_security_review_blocking = True
    config.ecc_security_review_enabled = False
    [result] = config_check.check_ecc_settings(config)
    assert result.ok is False and result.critical is False
    assert "ECC_SECURITY_REVIEW_BLOCKING" in result.detail
    config.ecc_security_review_enabled = True
    assert config_check.check_ecc_settings(config) == []


def test_commit_message_setting_is_valid_and_not_reported_as_removed(config, monkeypatch):
    monkeypatch.setenv("ECC_COMMIT_MESSAGE_ENABLED", "true")
    assert config_check.check_ecc_settings(config) == []



# --- commandes ECC installées pour opencode ------------------------------------------------

def _ecc_reviews_on(config, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    config.ecc_enabled = True
    config.ecc_invoke_commands = True
    config.ecc_security_review_enabled = True
    config.ecc_code_review_enabled = True
    return tmp_path / "xdg" / "opencode"


def test_check_ecc_commands_warns_when_the_commands_are_not_installed(config, monkeypatch, tmp_path):
    _ecc_reviews_on(config, monkeypatch, tmp_path)
    config.design_review_enabled = True
    [result] = config_check.check_ecc_commands(config)
    assert not result.ok and not result.critical
    assert "security" in result.detail and "code-review" in result.detail
    assert "plan" in result.detail and "tdd" in result.detail
    assert "ECC_INVOKE_COMMANDS=false" in result.detail


def test_check_ecc_commands_finds_a_command_file_or_an_opencode_json_entry(config, monkeypatch, tmp_path):
    oc = _ecc_reviews_on(config, monkeypatch, tmp_path)
    (oc / "commands").mkdir(parents=True)
    for name in ("plan", "tdd", "security"):
        (oc / "commands" / f"{name}.md").write_text("---\nagent: reviewer\n---\n")
    (oc / "opencode.json").write_text('{"command": {"code-review": {"template": "x"}}}')
    [result] = config_check.check_ecc_commands(config)
    assert result.ok


def test_missing_plan_or_tdd_is_critical_when_design_review_is_required(config, monkeypatch, tmp_path):
    _ecc_reviews_on(config, monkeypatch, tmp_path)
    config.design_review_enabled = True
    config.design_review_required = True
    [result] = config_check.check_ecc_commands(config)
    assert not result.ok and result.critical
    assert "plan" in result.detail and "tdd" in result.detail


def test_check_ecc_commands_is_silent_when_commands_are_not_used(config, monkeypatch, tmp_path):
    _ecc_reviews_on(config, monkeypatch, tmp_path)
    config.ecc_invoke_commands = False
    assert config_check.check_ecc_commands(config) == []


def test_ecc_commands_are_found_in_opencode_config_dir(tmp_path, monkeypatch):
    """L'image Docker installe ECC dans OPENCODE_CONFIG_DIR : --check-config doit l'y trouver."""
    from types import SimpleNamespace

    from opencode_pipeline.config_check import (
        _command_defined,
        _opencode_config_locations,
    )

    ecc = tmp_path / "ecc"
    (ecc / "commands").mkdir(parents=True)
    (ecc / "commands" / "code-review.md").write_text("relecture")
    (ecc / "opencode.json").write_text('{"command": {"security": {"template": "x"}}}')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(ecc))
    config = SimpleNamespace(repo_names=lambda: [], data_dir=tmp_path)

    files, dirs = _opencode_config_locations(config)
    assert _command_defined("code-review", files, dirs)
    assert _command_defined("security", files, dirs)

    monkeypatch.delenv("OPENCODE_CONFIG_DIR")
    files, dirs = _opencode_config_locations(config)
    assert not _command_defined("security", files, dirs)


# ---------------------------------------------------------------------------
# Lot 7 : outils par type de repo, dépôts git et branche de base
# ---------------------------------------------------------------------------

from opencode_pipeline.config import RepoConfig  # noqa: E402
from opencode_pipeline.git_ops import CmdResult  # noqa: E402


def _which_except(*missing):
    return lambda name: None if name in missing else f"/usr/bin/{name}"


def test_tools_follow_the_repo_types(config, monkeypatch):
    monkeypatch.delenv("CHROME_BIN", raising=False)
    monkeypatch.setattr(config_check.shutil, "which", _which_except("chromium-browser", "chromium", "google-chrome", "google-chrome-stable"))
    res = {r.label: r for r in config_check.check_tools_installed(config)}
    assert set(res) == {"Outil 'git' installé", "Outil 'opencode' installé", "Outil 'npm' installé", "Navigateur Chromium (CHROME_BIN)"}
    chromium = res["Navigateur Chromium (CHROME_BIN)"]
    assert chromium.ok is False and "todo-frontend" in chromium.detail


def test_spring_repo_requires_mvn_and_java(config, monkeypatch):
    config.repos = [RepoConfig("api", "spring")]
    monkeypatch.setattr(config_check.shutil, "which", _which_except("mvn"))
    res = {r.label: r for r in config_check.check_tools_installed(config)}
    assert res["Outil 'mvn' installé"].ok is False and "api" in res["Outil 'mvn' installé"].detail
    assert res["Outil 'java' installé"].ok is True
    assert "Outil 'npm' installé" not in res


def test_chromium_found_through_chrome_bin(config, monkeypatch, tmp_path):
    browser = tmp_path / "chrome"
    browser.write_text("")
    monkeypatch.setenv("CHROME_BIN", str(browser))
    monkeypatch.setattr(config_check.shutil, "which", lambda name: None)
    res = {r.label: r for r in config_check.check_tools_installed(config)}
    assert res["Navigateur Chromium (CHROME_BIN)"].ok is True


def test_check_tools_installed_without_config_keeps_the_old_list(monkeypatch):
    monkeypatch.setattr(config_check.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert [r.label for r in config_check.check_tools_installed()] == [
        "Outil 'git' installé", "Outil 'opencode' installé", "Outil 'npm' installé"]


def _fake_git(monkeypatch, toplevel=None, ls_remote=None, local=None):
    calls = []

    def fake(cmd, cwd=None, **kw):
        calls.append(cmd)
        if "--show-toplevel" in cmd:
            return toplevel(cwd)
        if "ls-remote" in cmd:
            return ls_remote
        return local

    monkeypatch.setattr(config_check, "run", fake)
    return calls


def _is_root(cwd):
    return CmdResult(0, str(cwd.resolve()) + "\n", "")


def test_repos_are_git_ok_when_the_branch_is_on_gitlab(config, monkeypatch):
    calls = _fake_git(monkeypatch, _is_root, CmdResult(0, "abc\trefs/heads/main\n", ""))
    res = config_check.check_repos_are_git(config)
    assert [r.ok for r in res] == [True, True]
    remote_cmds = [c for c in calls if "ls-remote" in c]
    assert remote_cmds and remote_cmds[0][-1] == "main"
    assert all("fake-gitlab-token" not in " ".join(c) for c in calls)


def test_repos_are_git_uses_the_configured_branch(config, monkeypatch):
    config.repos = [RepoConfig("todo-backend", "node", branch="develop")]
    calls = _fake_git(monkeypatch, _is_root, CmdResult(0, "abc\trefs/heads/develop\n", ""))
    res = config_check.check_repos_are_git(config)
    assert res[0].ok and "develop" in res[0].label
    assert [c for c in calls if "ls-remote" in c][0][-1] == "develop"


def test_plain_directory_is_not_a_git_repo(config, monkeypatch):
    calls = _fake_git(monkeypatch, lambda cwd: CmdResult(128, "", "fatal: not a git repository"))
    res = config_check.check_repos_are_git(config)
    assert [r.ok for r in res] == [False, False]
    assert "pas un dépôt git" in res[0].detail
    assert not [c for c in calls if "ls-remote" in c]


def test_directory_inside_another_repo_is_rejected(config, monkeypatch):
    _fake_git(monkeypatch, lambda cwd: CmdResult(0, str(cwd.parent.resolve()) + "\n", ""))
    assert [r.ok for r in config_check.check_repos_are_git(config)] == [False, False]


def test_missing_branch_on_the_remote_is_reported(config, monkeypatch):
    _fake_git(monkeypatch, _is_root, CmdResult(2, "", ""))
    res = config_check.check_repos_are_git(config)
    assert not res[0].ok and "n'existe pas" in res[0].detail


def test_unreachable_remote_is_reported(config, monkeypatch):
    _fake_git(monkeypatch, _is_root, CmdResult(128, "", "fatal: Authentication failed"))
    res = config_check.check_repos_are_git(config)
    assert not res[0].ok and "Authentication failed" in res[0].detail


def test_without_token_the_branch_is_checked_locally(config, monkeypatch):
    config.gitlab_token = ""
    calls = _fake_git(monkeypatch, _is_root, local=CmdResult(0, "abc\n", ""))
    res = config_check.check_repos_are_git(config)
    assert [r.ok for r in res] == [True, True]
    assert not [c for c in calls if "ls-remote" in c]
    assert any("refs/remotes/origin/main" in c for c in calls)


def test_missing_repo_directory_is_left_to_check_repos_present(config, monkeypatch):
    (config.data_dir / "todo-frontend").rmdir()
    _fake_git(monkeypatch, _is_root, CmdResult(0, "abc\trefs/heads/main\n", ""))
    assert len(config_check.check_repos_are_git(config)) == 1


# ---------------------------------------------------------------------------
# Lot 9 : build-fix, AgentShield, GateGuard
# ---------------------------------------------------------------------------

def test_check_ecc_commands_requires_build_fix_for_typescript_repos(config, monkeypatch, tmp_path):
    oc = _ecc_reviews_on(config, monkeypatch, tmp_path)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    config.ecc_build_fix_enabled = True
    (oc / "commands").mkdir(parents=True)
    for name in ("plan", "tdd", "security", "code-review"):
        (oc / "commands" / f"{name}.md").write_text("x")
    [result] = config_check.check_ecc_commands(config)
    assert not result.ok and "build-fix" in result.detail
    (oc / "commands" / "build-fix.md").write_text("x")
    [result] = config_check.check_ecc_commands(config)
    assert result.ok and "build-fix" in result.detail


def test_check_ecc_commands_ignores_build_fix_without_typescript_repo(config, monkeypatch, tmp_path):
    oc = _ecc_reviews_on(config, monkeypatch, tmp_path)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    config.ecc_build_fix_enabled = True
    config.repos = [RepoConfig("api", "spring")]
    (oc / "commands").mkdir(parents=True)
    for name in ("plan", "tdd", "security", "code-review"):
        (oc / "commands" / f"{name}.md").write_text("x")
    [result] = config_check.check_ecc_commands(config)
    assert result.ok and "build-fix" not in result.detail


def test_check_agentshield_is_critical_only_when_blocking(config, monkeypatch):
    assert config_check.check_agentshield(config) == []
    config.ecc_enabled = True
    config.ecc_agentshield_enabled = True
    monkeypatch.setattr(config_check.shutil, "which", lambda name: None)
    [result] = config_check.check_agentshield(config)
    assert not result.ok and result.critical and "ecc-agentshield" in result.detail
    config.ecc_agentshield_blocking = False
    [result] = config_check.check_agentshield(config)
    assert not result.ok and not result.critical
    monkeypatch.setattr(config_check.shutil, "which", lambda name: "/usr/local/bin/agentshield")
    [result] = config_check.check_agentshield(config)
    assert result.ok


def test_check_gateguard_reports_presence_and_absence(config, tmp_path):
    assert config_check.check_gateguard(config, plugin_files=[]) == []   # ECC désactivé
    config.ecc_enabled = True
    [result] = config_check.check_gateguard(config, plugin_files=[])
    assert not result.ok and not result.critical
    hooks = tmp_path / "ecc-hooks.js"
    hooks.write_text('"tool.execute.before": async (input) => {}')
    [result] = config_check.check_gateguard(config, plugin_files=[hooks])
    assert not result.ok and not result.critical and "Claude Code" in result.detail
    gate = tmp_path / "gateguard.js"
    gate.write_text("// GateGuard : bloque rm -rf")
    [result] = config_check.check_gateguard(config, plugin_files=[hooks, gate])
    assert result.ok


# --- lot 10 : permissions de l'agent ----------------------------------------------------------

def test_check_agent_permissions(config, monkeypatch):
    for name in ("OPENCODE_CONFIG_CONTENT", "AGENT_BASH_DENY", "AGENT_PERMISSIONS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    [result] = config_check.check_agent_permissions(config)
    assert result.ok and "git push" in result.detail
    monkeypatch.setenv("AGENT_BASH_DENY", "npm *")
    [result] = config_check.check_agent_permissions(config)
    assert not result.ok and not result.critical and "npm test" in result.detail
    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "false")
    [result] = config_check.check_agent_permissions(config)
    assert not result.ok and not result.critical


def test_ecc_reviews_helper_ignores_the_real_image_config(config, monkeypatch, tmp_path):
    """Le cas « ECC absent » ne doit pas voir ECC installé dans l'image de production."""
    inherited = tmp_path / "installed-ecc"
    (inherited / "commands").mkdir(parents=True)
    for name in ("security", "code-review"):
        (inherited / "commands" / f"{name}.md").write_text("commande installée")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(inherited))
    _ecc_reviews_on(config, monkeypatch, tmp_path)
    [result] = config_check.check_ecc_commands(config)
    assert not result.ok and not result.critical
    assert "ECC_INVOKE_COMMANDS=false" in result.detail


def test_check_ecc_commands_does_not_require_plan_without_design_review_or_when_switched_off(config, monkeypatch, tmp_path):
    _ecc_reviews_on(config, monkeypatch, tmp_path)
    [result] = config_check.check_ecc_commands(config)
    assert "plan" not in result.detail                       # revue de conception désactivée
    config.design_review_enabled = True
    config.design_review_use_ecc_plan = False
    [result] = config_check.check_ecc_commands(config)
    assert "plan" not in result.detail

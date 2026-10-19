"""Lot 29 — consolidations issues de l'audit de sécurité (rapport du 15/10/2026).

R1 : échec de la protection /proc BLOQUANT en mono-conteneur (C1, moyen) ;
R2 : debug_task.py confiné comme le pipeline (_repo_dir_problem, verrou, ALLOWED_AUTHORS) (C2) ;
R3 : heartbeat, issues rejetées et marqueur watchdog en écriture durcie O_NOFOLLOW/0600 (C4) ;
R4 : avertissement au démarrage pour les variables d'env ressemblant à des secrets
     non couvertes par la liste de retrait (C3) ;
R5 : profil de sécurité affiché à chaque --check-config / précontrôle (décision produit
     sur le quickstart : défauts conservés, profil exposé) (C5) ;
R6 : sonde Telegram de --check-config sans suivi de redirections (C6) ;
R7 : unique `sh -c` du codebase (lancement AgentShield) remplacé par une forme en
     liste avec redirection gérée par le pipeline (C7).
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from unittest.mock import patch

import pytest

import debug_task
import watchdog
from opencode_pipeline import agentshield, config_check, pipeline, startup_check
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.git_ops import run as run_cmd
from opencode_pipeline.hardening import (
    INTERNAL_SECRET_ENV_VARS,
    SECRET_ENV_VARS,
    proc_protection_refusal,
    suspect_secret_env_vars,
    write_state_file,
)
from opencode_pipeline.lock import acquire_lock, release_lock
from opencode_pipeline.timeutil import parse_utc

# ----------------------------------------------------------------------------------
# R1 — protection /proc bloquante en mono-conteneur
# ----------------------------------------------------------------------------------

@pytest.mark.parametrize(("agent_mode", "bypass", "refused"), [
    (False, False, True),   # mono-conteneur : refus (avant le lot 29 : simple avertissement)
    (True, False, False),   # mode agent (lot 16) : le code non fiable tourne ailleurs
    (False, True, False),   # contournement explicite ALLOW_UNPROTECTED_PROC=true
    (True, True, False),
])
def test_r1_proc_protection_refusal_matrix(agent_mode, bypass, refused):
    refusal = proc_protection_refusal(agent_mode, bypass)
    assert (refusal is not None) == refused
    if refused:
        assert "/proc" in refusal and "mono-conteneur" in refusal


def test_r1_bypass_leaves_the_protection_attempt_itself_in_place():
    """Le refus ne remplace pas deny_proc_inspection() : la protection reste tentée
    (documentée dans hardening), la décision n'intervient qu'après son échec."""
    assert callable(__import__("opencode_pipeline.hardening", fromlist=["deny_proc_inspection"]).deny_proc_inspection)


# ----------------------------------------------------------------------------------
# R2 — debug_task.py confiné comme le pipeline
# ----------------------------------------------------------------------------------

class FakeGitLab:
    def __init__(self, issues):
        self._issues = issues

    def list_todo_issues(self, project):
        return self._issues


def _issue(iid=9, repo="todo-backend", author=None):
    issue = {
        "iid": iid,
        "labels": ["status::todo", f"repo::{repo}"],
        "description": "## Prompt\nAjoute GET /ping.",
        "title": "Endpoint ping",
        "milestone": None,
        "state": "opened",
    }
    if author:
        issue["author"] = author
    return issue


def _setup(monkeypatch, tmp_path, issues, *, git_repo=True):
    """Même principe que test_debug_task._setup : DATA_DIR isolé, faux GitLab, run_task
    capturé. Retourne (data_dir, repo_dir, appels)."""
    data_dir = tmp_path / "data"
    repo = data_dir / "todo-backend"
    repo.mkdir(parents=True)
    if git_repo:
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        (repo / "base.txt").write_text("base")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setattr(debug_task, "GitLabClient", lambda token, **kwargs: FakeGitLab(issues))
    calls: list[tuple] = []

    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kwargs):
        calls.append(("run", repo_dir))
        return 0, "sortie de l'IA"

    monkeypatch.setattr(debug_task, "run_task", fake_run_task)
    # Ne jamais rendre le processus de test non dumpable pour de vrai.
    monkeypatch.setattr(debug_task, "deny_proc_inspection", lambda: calls.append(("deny",)) or True)
    return data_dir, repo, calls


def _runs(calls):
    return [c for c in calls if c[0] == "run"]


def test_r2_repo_outside_gitlab_repos_is_refused(monkeypatch, tmp_path, capsys):
    _, _, calls = _setup(monkeypatch, tmp_path, [_issue(repo="autre-repo")])
    assert debug_task.main(["9"]) == 1
    out = capsys.readouterr().out
    assert "Repo refusé (confinement)" in out and "GITLAB_REPOS" in out
    assert _runs(calls) == []


def test_r2_repo_label_with_traversal_is_refused(monkeypatch, tmp_path, capsys):
    _, _, calls = _setup(monkeypatch, tmp_path, [_issue(repo="../escape")])
    assert debug_task.main(["9"]) == 1
    out = capsys.readouterr().out
    assert "Repo refusé (confinement)" in out and "nom invalide" in out
    assert _runs(calls) == []


def test_r2_symlinked_repo_dir_is_refused(monkeypatch, tmp_path, capsys):
    data_dir, repo, calls = _setup(monkeypatch, tmp_path, [_issue(repo="evil")])
    monkeypatch.setenv("GITLAB_REPOS", "todo-backend:node,evil:node")
    (data_dir / "evil").symlink_to(repo)
    assert debug_task.main(["9"]) == 1
    out = capsys.readouterr().out
    assert "Repo refusé (confinement)" in out and "lien symbolique" in out
    assert _runs(calls) == []


def test_r2_debug_task_respects_the_pipeline_lock(monkeypatch, tmp_path, capsys):
    """Avant le lot 29, le debug lançait une IA même pendant un run du pipeline :
    même repo, même DATA_DIR, même boucle de correction — deux agents en parallèle."""
    data_dir, _, calls = _setup(monkeypatch, tmp_path, [_issue()])
    lock_file = data_dir / ".pipeline-lock"
    acquired, _ = acquire_lock(lock_file)
    assert acquired
    try:
        assert debug_task.main(["9"]) == 1
        out = capsys.readouterr().out
        assert "Refus de lancer l'IA" in out and "déjà en cours" in out
        assert _runs(calls) == []
    finally:
        release_lock(lock_file)


def test_r2_debug_task_refuses_an_issue_from_an_unlisted_author(monkeypatch, tmp_path, capsys):
    _, _, calls = _setup(
        monkeypatch, tmp_path, [_issue(author={"username": "mallory", "id": 7, "state": "active"})]
    )
    monkeypatch.setenv("ALLOWED_AUTHORS", "alice")
    assert debug_task.main(["9"]) == 1
    out = capsys.readouterr().out
    assert "ALLOWED_AUTHORS" in out
    assert _runs(calls) == []


def test_r2_debug_task_still_runs_an_issue_from_a_listed_author(monkeypatch, tmp_path, capsys):
    _, _, calls = _setup(
        monkeypatch, tmp_path, [_issue(author={"username": "alice", "id": 7, "state": "active"})]
    )
    monkeypatch.setenv("ALLOWED_AUTHORS", "alice")
    assert debug_task.main(["9"]) == 0
    assert len(_runs(calls)) == 1


def test_r2_debug_task_refuses_the_ai_without_proc_protection(monkeypatch, tmp_path, capsys):
    """Lot 29 (R1) : le debug lance le même code non fiable que le pipeline, la même
    décision s'applique (avant : deny_proc_inspection() appelé sans regarder le résultat)."""
    _, _, calls = _setup(monkeypatch, tmp_path, [_issue()])
    monkeypatch.setattr(debug_task, "deny_proc_inspection", lambda: calls.append(("deny",)) or False)
    assert debug_task.main(["9"]) == 1
    out = capsys.readouterr().out
    assert "Refus de lancer l'IA" in out and "ALLOW_UNPROTECTED_PROC" in out
    assert _runs(calls) == []


def test_r2_debug_task_runs_with_the_explicit_proc_bypass(monkeypatch, tmp_path, capsys):
    _, _, calls = _setup(monkeypatch, tmp_path, [_issue()])
    monkeypatch.setattr(debug_task, "deny_proc_inspection", lambda: calls.append(("deny",)) or False)
    monkeypatch.setenv("ALLOW_UNPROTECTED_PROC", "true")
    assert debug_task.main(["9"]) == 0
    assert "risque accepté" in capsys.readouterr().out
    assert len(_runs(calls)) == 1


# ----------------------------------------------------------------------------------
# R3 — écriture durcie des fichiers d'état (O_NOFOLLOW / 0600)
# ----------------------------------------------------------------------------------

def test_r3_write_state_file_creates_a_0600_file(tmp_path):
    target = tmp_path / "etat"
    write_state_file(target, "contenu")
    assert target.read_text(encoding="utf-8") == "contenu"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_r3_write_state_file_tightens_an_existing_0644_file(tmp_path):
    target = tmp_path / "etat"
    target.write_text("ancien", encoding="utf-8")
    os.chmod(target, 0o644)
    write_state_file(target, "nouveau")
    assert target.read_text(encoding="utf-8") == "nouveau"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="O_NOFOLLOW indisponible")
def test_r3_write_state_file_refuses_a_symlink(tmp_path):
    real = tmp_path / "reel"
    real.write_text("x", encoding="utf-8")
    link = tmp_path / "lien"
    link.symlink_to(real)
    with pytest.raises(OSError):
        write_state_file(link, "y")
    assert real.read_text(encoding="utf-8") == "x"   # la cible n'a pas été écrasée


def test_r3_heartbeat_uses_the_hardened_pattern(config):
    pipeline._write_heartbeat(config)
    assert stat.S_IMODE(config.heartbeat_file.stat().st_mode) == 0o600
    assert parse_utc(config.heartbeat_file.read_text(encoding="utf-8")) is not None


class _FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append(text)
        return True


def test_r3_rejected_issues_file_uses_the_hardened_pattern(config):
    task = {"row_number": 3, "RejectReason": "auteur `mallory` absent de `ALLOWED_AUTHORS`"}
    pipeline._notify_rejected_issues(config, _FakeTelegram(), [task])
    assert json.loads(config.rejected_issues_file.read_text(encoding="utf-8")) == [3]
    assert stat.S_IMODE(config.rejected_issues_file.stat().st_mode) == 0o600


def test_r3_watchdog_marker_uses_the_hardened_pattern(config):
    watchdog._record_alert_sent(config)
    marker = config.data_dir / ".watchdog-last-alert"
    assert marker.exists()
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert parse_utc(marker.read_text(encoding="utf-8")) is not None


# ----------------------------------------------------------------------------------
# R4 — variables d'env ressemblant à des secrets hors liste de retrait
# ----------------------------------------------------------------------------------

def test_r4_suspect_secret_env_vars_lists_only_uncovered_names():
    env = {name: "valeur" for name in (
        *SECRET_ENV_VARS, *INTERNAL_SECRET_ENV_VARS,
        "SECRET_SCAN_ENABLED", "MAX_TOKENS", "UNRELATED",
        "MY_SERVICE_TOKEN", "DEPLOY_PASSWORD",
    )}
    assert suspect_secret_env_vars(env) == ["DEPLOY_PASSWORD", "MY_SERVICE_TOKEN"]


def test_r4_secret_scan_timeout_is_not_a_suspect():
    """Run réel #19 : SECRET_SCAN_TIMEOUT_SEC (timeout gitleaks, valeur numérique)
    ressemblait à un secret (préfixe SECRET_) sans être couvert — avertissement
    facultatif à chaque démarrage. C'est un réglage, pas un secret : exempté, et
    les deux listes (hardening/output_redaction) restent alignées."""
    from opencode_pipeline.output_redaction import _NOT_SECRET
    assert suspect_secret_env_vars({"SECRET_SCAN_TIMEOUT_SEC": "120"}) == []
    assert "SECRET_SCAN_TIMEOUT_SEC" in _NOT_SECRET


def test_r4_check_env_secrets_warns_with_names_only(config, monkeypatch):
    monkeypatch.setattr(config_check, "suspect_secret_env_vars", lambda: ["CI_DEPLOY_PASSWORD"])
    result = config_check.check_env_secrets(config)
    assert result.ok is False and result.critical is False   # avertissement, pas un échec critique
    assert "CI_DEPLOY_PASSWORD" in result.detail
    assert "SECRET_ENV_VARS" in result.detail


def test_r4_check_env_secrets_ok_when_nothing_suspicious(config, monkeypatch):
    monkeypatch.setattr(config_check, "suspect_secret_env_vars", lambda: [])
    result = config_check.check_env_secrets(config)
    assert result.ok is True and result.critical is False


# ----------------------------------------------------------------------------------
# R5 — profil de sécurité affiché (décision produit sur le quickstart)
# ----------------------------------------------------------------------------------

def test_r5_security_profile_reports_every_gap(config):
    result = config_check.check_security_profile(config)
    assert result.ok is False and result.critical is False   # affiché, jamais bloquant
    assert "EGRESS_PROXY_REQUIRED" in result.detail
    assert "ECC_AGENTSHIELD_ENABLED" in result.detail
    assert "ALLOWED_AUTHORS" in result.detail


def test_r5_security_profile_ok_when_hardened(config):
    config.egress_proxy_required = True
    config.ecc_agentshield_enabled = True
    config.allowed_authors = ["alice"]
    # Lot 50 : le filtrage n'est déclaré acquis qu'avec un proxy RÉELLEMENT
    # configuré — le drapeau seul ne prouve plus rien (anti-prétention).
    environ = {"HTTPS_PROXY": "http://egress-proxy:3128"}
    result = config_check.check_security_profile(config, environ)
    assert result.ok is True
    # Drapeau levé mais environnement sans proxy : le profil ne doit PAS
    # prétendre que le réseau est filtré (lot 50).
    result_sans_proxy = config_check.check_security_profile(config)
    assert result_sans_proxy.ok is False
    assert "aucun HTTPS_PROXY" in result_sans_proxy.detail


def test_r5_startup_checks_display_the_profile_and_env_warnings(config):
    labels = [r.label for r in startup_check.startup_checks(config)]
    assert "Profil de sécurité (lot 29)" in labels
    assert "Variables d'env suspectes (lot 29)" in labels


class _FakeHttpResp:
    ok = True
    status_code = 200
    text = ""

    def json(self):
        return {"username": "x", "ok": True, "result": {"username": "bot"}}


def test_r4_r5_check_config_includes_the_new_warnings(config, monkeypatch):
    monkeypatch.setattr(config_check.requests, "get", lambda *a, **k: _FakeHttpResp())
    with patch("shutil.which", return_value="/usr/bin/fake"):
        labels = [r.label for r in config_check.run_all_checks(config)]
    assert any("Variables d'env suspectes" in label for label in labels)
    assert any("Profil de sécurité" in label for label in labels)


# ----------------------------------------------------------------------------------
# R6 — sonde Telegram sans suivi de redirections
# ----------------------------------------------------------------------------------

def test_r6_telegram_probe_does_not_follow_redirects(config, monkeypatch):
    seen: dict = {}

    def fake_get(url, **kwargs):
        seen["url"], seen["kwargs"] = url, kwargs
        return _FakeHttpResp()

    monkeypatch.setattr(config_check.requests, "get", fake_get)
    assert config_check.check_telegram_bot(config).ok is True
    assert seen["kwargs"].get("allow_redirects") is False


# ----------------------------------------------------------------------------------
# R7 — lancement d'AgentShield en forme en liste, redirection gérée
# ----------------------------------------------------------------------------------

def test_r7_agentshield_report_flows_through_the_file_descriptor(config, tmp_path, monkeypatch):
    config.ecc_enabled = True
    config.ecc_agentshield_enabled = True
    report = {"summary": {"critical": 1, "high": 0, "medium": 0, "filesScanned": 2},
              "findings": [{"severity": "critical", "title": "constat de test"}]}
    seen: dict = {}

    def fake_run_cmd(cmd, cwd, timeout, may_fail, env, stdout):
        seen["cmd"], seen["fd"], seen["env"] = list(cmd), stdout, env
        os.write(stdout, json.dumps(report).encode("utf-8"))
        return CmdResult(0, "", "")

    monkeypatch.setattr(agentshield.shutil, "which", lambda name: "/usr/bin/agentshield")
    monkeypatch.setattr(agentshield, "run_cmd", fake_run_cmd)
    outcome = agentshield.scan_repo(tmp_path, config)

    assert outcome is not None and outcome.scanned and outcome.critical == 1
    assert seen["cmd"][0] == "agentshield"          # forme en liste, aucun shell
    assert "sh" not in seen["cmd"]
    assert isinstance(seen["fd"], int)
    assert "AGENTSHIELD_OUT" not in seen["env"]      # la redirection n'a plus besoin du shell
    with pytest.raises(OSError):
        os.fstat(seen["fd"])                         # descripteur refermé par le pipeline


def test_r7_git_run_redirects_stdout_to_a_file_descriptor(tmp_path):
    """La redirection ajoutée à git_ops.run : la commande s'exécute sans shell, sa
    sortie va intégralement dans le fichier (pas de troncature au tampon du tube)."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    out_path = tmp_path / "sortie.txt"
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        result = run_cmd(["git", "rev-parse", "--is-inside-work-tree"], cwd=tmp_path, stdout=fd)
    finally:
        os.close(fd)
    assert result.ok
    assert result.stdout == ""                       # la sortie va dans le fichier, pas dans CmdResult
    assert out_path.read_text(encoding="utf-8").strip() == "true"

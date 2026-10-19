"""Tests du lot 31 : modèles IA dédiés aux actions ECC.

Chaque action ECC (revue de sécurité, relecture, message de commit, /build-fix)
peut avoir son propre modèle : priorité variable dédiée > ECC_MODEL > modèle
historique (model_dev, ou model_fix pour build_fix). Sans aucune variable, le
comportement doit rester strictement celui d'avant le lot 31."""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import ecc
from opencode_pipeline.config_check import check_ecc_models
from opencode_pipeline.ecc import ECC_MODEL_ACTIONS, ecc_model_for, run_ecc_checks
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import _test_with_autocorrect

DEV = "glm-flash/glm-5.3-flash"
FIX = "glm-flash/glm-5.3-flash"


# --- helpers ----------------------------------------------------------------------------------

def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def _repo(tmp_path) -> Path:
    """Repo git minimal (les appels ECC refusent de tourner sans état figeable)."""
    repo = tmp_path / "todo-backend"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "base.txt").write_text("base")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _fake_ai(monkeypatch, calls):
    def fake(repo_dir, prompt, model, timeout, log_file, **kwargs):
        calls.append({"model": model, "prompt": prompt, "kwargs": kwargs})
        return 0, "VERDICT: PASS\nfeat(api): ping"
    monkeypatch.setattr(ecc, "run_task", fake)


# --- sélection du modèle (ecc_model_for) ------------------------------------------------------

def test_without_any_variable_the_historical_models_are_kept(config):
    config.model_dev = DEV
    config.model_fix = FIX
    assert ecc_model_for(config, "security") == DEV
    assert ecc_model_for(config, "review") == DEV
    assert ecc_model_for(config, "commit_msg") == DEV
    assert ecc_model_for(config, "build_fix") == FIX


def test_a_dedicated_variable_only_changes_its_own_action(config):
    config.model_dev = DEV
    config.model_fix = FIX
    config.ecc_model_security = "raisonneur/sec"
    config.ecc_model_review = "rapide/review"
    assert ecc_model_for(config, "security") == "raisonneur/sec"
    assert ecc_model_for(config, "review") == "rapide/review"
    assert ecc_model_for(config, "commit_msg") == DEV     # inchangé
    assert ecc_model_for(config, "build_fix") == FIX      # inchangé


def test_ecc_model_applies_to_every_action(config):
    config.ecc_model = "commun/all"
    assert ecc_model_for(config, "security") == "commun/all"
    assert ecc_model_for(config, "review") == "commun/all"
    assert ecc_model_for(config, "commit_msg") == "commun/all"
    assert ecc_model_for(config, "build_fix") == "commun/all"


def test_dedicated_variable_wins_over_ecc_model(config):
    config.ecc_model = "commun/all"
    config.ecc_model_review = "rapide/review"
    assert ecc_model_for(config, "review") == "rapide/review"
    assert ecc_model_for(config, "security") == "commun/all"


def test_blank_and_whitespace_values_fall_back(config):
    config.model_dev = DEV
    config.ecc_model_security = "   "
    config.ecc_model_review = ""
    config.ecc_model = "\t"
    assert ecc_model_for(config, "security") == DEV
    assert ecc_model_for(config, "review") == DEV


def test_values_are_stripped(config):
    config.ecc_model_commit_message = "  commit/writer  "
    assert ecc_model_for(config, "commit_msg") == "commit/writer"


def test_unknown_action_is_rejected(config):
    with pytest.raises(ValueError, match="action ECC inconnue"):
        ecc_model_for(config, "code-review")   # clé interne : "review", pas le nom de commande ECC


def test_the_four_actions_are_the_documented_ones():
    assert ECC_MODEL_ACTIONS == ("security", "review", "commit_msg", "build_fix")


# --- les appels ECC réels utilisent le modèle de leur action ----------------------------------

def test_run_ecc_checks_uses_each_action_dedicated_model(config, tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    config.ecc_enabled = True
    config.ecc_security_review_enabled = True
    config.ecc_code_review_enabled = True
    config.ecc_commit_message_enabled = True
    config.model_dev = DEV
    config.ecc_model_security = "raisonneur/sec"
    config.ecc_model_review = "rapide/review"
    config.ecc_model_commit_message = "commit/writer"
    calls: list[dict] = []
    _fake_ai(monkeypatch, calls)

    outcome = run_ecc_checks(repo, config, tmp_path / "logs", "desc")

    assert outcome is not None and outcome.tree_clean
    assert [c["model"] for c in calls] == ["raisonneur/sec", "rapide/review", "commit/writer"]


def test_run_ecc_checks_without_variables_keeps_model_dev(config, tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    config.ecc_enabled = True
    config.ecc_security_review_enabled = True
    config.model_dev = DEV
    calls: list[dict] = []
    _fake_ai(monkeypatch, calls)

    run_ecc_checks(repo, config, tmp_path / "logs", "desc")

    assert [c["model"] for c in calls] == [DEV]


def test_ecc_model_is_used_when_no_dedicated_variable_exists(config, tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    config.ecc_enabled = True
    config.ecc_code_review_enabled = True
    config.ecc_model = "commun/all"
    calls: list[dict] = []
    _fake_ai(monkeypatch, calls)

    run_ecc_checks(repo, config, tmp_path / "logs", "desc")

    assert [c["model"] for c in calls] == ["commun/all"]


# --- la boucle d'auto-correction (/build-fix) utilise son modèle dédié ------------------------

def test_autocorrect_uses_the_dedicated_build_fix_model(config, tmp_path):
    config.test_fix_max_attempts = 1
    config.ecc_model_build_fix = "fort/buildfix"
    outcomes = iter([CmdResult(1, "", "boom"), CmdResult(0, "ok", "")])
    with patch("opencode_pipeline.pipeline.run_tests", side_effect=lambda *a, **k: next(outcomes)), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "corrigé")) as run_task:
        result, attempts, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert result.ok and attempts == 1
    assert run_task.call_args.args[2] == "fort/buildfix"


def test_autocorrect_falls_back_to_ecc_model_then_model_fix(config, tmp_path):
    config.test_fix_max_attempts = 1
    config.model_fix = FIX
    outcomes = iter([CmdResult(1, "", "boom"), CmdResult(0, "ok", "")])
    # 1) ECC_MODEL posé, pas de variable dédiée -> ECC_MODEL.
    config.ecc_model = "commun/all"
    with patch("opencode_pipeline.pipeline.run_tests", side_effect=lambda *a, **k: next(outcomes)), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "corrigé")) as run_task:
        result, attempts, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")
    assert result.ok and run_task.call_args.args[2] == "commun/all"

    # 2) Rien de posé -> MODEL_FIX, comme avant le lot 31.
    config.ecc_model = None
    outcomes = iter([CmdResult(1, "", "boom"), CmdResult(0, "ok", "")])
    with patch("opencode_pipeline.pipeline.run_tests", side_effect=lambda *a, **k: next(outcomes)), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "corrigé")) as run_task:
        result, attempts, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")
    assert result.ok and run_task.call_args.args[2] == FIX


# --- --check-config reflète le mapping effectif ----------------------------------------------

def test_check_config_reports_the_fallback_mapping_without_any_variable(config):
    config.model_dev = DEV
    config.model_fix = FIX
    check = check_ecc_models(config)
    assert check.ok and not check.critical
    assert f"security={DEV}" in check.detail and f"build_fix={FIX}" in check.detail
    assert "aucun modèle dédié" in check.detail


def test_check_config_lists_the_effective_models_when_dedicated(config):
    config.ecc_model_review = "rapide/review"
    check = check_ecc_models(config)
    assert check.ok
    assert "review=rapide/review" in check.detail
    assert "security" in check.detail and "commit_msg" in check.detail and "build_fix" in check.detail

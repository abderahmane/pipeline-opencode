"""Lot 37, points 5 et 6 : contrôles de démarrage optionnels, clés opencode.json,
liste blanche locale de secrets, intégrité du dossier ECC."""
from __future__ import annotations

import json

import pytest

import opencode_pipeline.secret_scan as secret_scan
import opencode_pipeline.startup_check as startup
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.config_check import check_ecc_integrity, check_secret_scan
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.task_e2e import chromium_probe_command


@pytest.fixture
def cfg(tmp_path):
    data = tmp_path / "data"
    (data / "todo-frontend").mkdir(parents=True)
    return Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=data,
                  state_dir=tmp_path / "state", gitlab_token="t", telegram_bot_token="t",
                  telegram_chat_id="1", secret_scan_enabled=True)


# --- point 5 : contrôles de démarrage ----------------------------------------------------------

def test_chromium_probe_command_shape():
    cmd = chromium_probe_command()
    assert cmd[0] == "node" and cmd[1] == "-e"
    assert "chromium.launch" in cmd[2] and "CHROMIUM_OK" in cmd[2]


def test_chromium_probe_disabled_by_default(cfg, monkeypatch):
    monkeypatch.delenv("CHROMIUM_PROBE_ENABLED", raising=False)
    results = startup.check_chromium_probe(cfg)
    assert results[0].ok and "désactivée" in results[0].detail


def test_chromium_probe_runs_per_angular_repo(cfg, monkeypatch):
    monkeypatch.setenv("CHROMIUM_PROBE_ENABLED", "true")
    calls = []

    def fake_run(cmd, cwd, **kwargs):
        calls.append(str(cwd))
        return CmdResult(0, "CHROMIUM_OK 141.0.7390.65", "")

    monkeypatch.setattr(startup, "run", fake_run)
    results = startup.check_chromium_probe(cfg)
    assert len(results) == 1 and results[0].ok
    assert "141.0.7390.65" in results[0].detail
    assert calls == [str(cfg.data_dir / "todo-frontend")]


def test_chromium_probe_failure_is_detailed_non_critical(cfg, monkeypatch):
    monkeypatch.setenv("CHROMIUM_PROBE_ENABLED", "true")
    monkeypatch.setattr(startup, "run",
                        lambda *a, **k: CmdResult(1, "", "CHROMIUM_KO Host system is missing dependencies"))
    results = startup.check_chromium_probe(cfg)
    assert results[0].ok is False
    assert results[0].critical is False
    assert "missing dependencies" in results[0].detail


def test_model_probe_disabled_by_default(cfg, monkeypatch):
    monkeypatch.delenv("MODEL_PROBE_ENABLED", raising=False)
    result = startup.check_model_probe(cfg)
    assert result.ok and "désactivée" in result.detail


def test_model_probe_calls_probe_model_when_enabled(cfg, monkeypatch):
    monkeypatch.setenv("MODEL_PROBE_ENABLED", "true")
    seen = {}
    monkeypatch.setattr(startup, "probe_model", lambda model, timeout: seen.update(
        model=model, timeout=timeout) or (False, "aucune réponse en 90s (timeout)"))
    result = startup.check_model_probe(cfg)
    assert result.ok is False and result.critical is False
    assert seen["model"] == cfg.model_dev and seen["timeout"] == 90


def test_opencode_version_non_applicable_without_opencode_model(cfg, monkeypatch):
    monkeypatch.setattr(startup.shutil, "which", lambda name: None)
    result = startup.check_opencode_version(cfg)
    assert result.ok and "non applicable" in result.detail


def test_opencode_version_reported_for_opencode_models(cfg, monkeypatch):
    cfg.model_dev = "opencode/glm-5.3"
    monkeypatch.setattr(startup.shutil, "which", lambda name: "/usr/bin/opencode" if name == "opencode" else None)
    monkeypatch.setattr(startup, "run", lambda *a, **k: CmdResult(0, "1.18.34\n", ""))
    result = startup.check_opencode_version(cfg)
    assert result.ok and "1.18.34" in result.detail and "opencode/glm-5.3" in result.detail


def test_opencode_version_failure_is_non_critical_warning(cfg, monkeypatch):
    cfg.model_fix = "opencode/other-model"
    monkeypatch.setattr(startup.shutil, "which", lambda name: "/usr/bin/opencode" if name == "opencode" else None)
    monkeypatch.setattr(startup, "run", lambda *a, **k: CmdResult(1, "", "crash"))
    result = startup.check_opencode_version(cfg)
    assert result.ok is False and result.critical is False


def test_optional_checks_appended_by_startup_checks(cfg, monkeypatch):
    # Les trois contrôles lot 37 figurent dans le précontrôle, jamais bloquants.
    monkeypatch.setattr(startup, "check_paths", lambda *a, **k: [])
    monkeypatch.setattr(startup, "check_execution", lambda *a, **k: [])
    monkeypatch.setattr(startup, "check_agentshield", lambda *a, **k: [])
    monkeypatch.setattr(startup, "check_secret_scan", lambda *a, **k: [])
    monkeypatch.setattr(startup, "check_task_e2e", lambda *a, **k: [])
    monkeypatch.setattr(startup, "check_git_repos", lambda *a, **k: [])
    monkeypatch.setattr(startup, "check_gitlab_readonly", lambda *a, **k: [])
    results = startup.startup_checks(cfg)
    labels = [r.label for r in results]
    assert "Version d'opencode" in labels
    assert "Sonde de modèle (MODEL_PROBE_ENABLED)" in labels
    assert "Sonde Chromium (Playwright)" in labels
    assert all(r.critical or r.ok for r in results[-3:])   # non bloquants


# --- point 6a : clés en clair dans opencode.json ------------------------------------------------

def test_scan_opencode_json_detects_plaintext_key(cfg):
    repo = cfg.data_dir / "todo-frontend"
    (repo / "opencode.json").write_text(json.dumps({
        "provider": {"openai": {"options": {"apiKey": "sk-super-secret-value"}}},
        "model": "openai/gpt",
    }), encoding="utf-8")
    outcome = secret_scan.scan_opencode_json(repo, cfg)
    assert outcome is not None and outcome.blocked
    assert "provider.openai.options.apiKey" in outcome.note
    assert "sk-super-secret-value" not in outcome.note   # jamais la valeur


def test_scan_opencode_json_tolerates_env_references_and_masks(cfg):
    repo = cfg.data_dir / "todo-frontend"
    (repo / ".opencode").mkdir(parents=True, exist_ok=True)
    (repo / ".opencode/opencode.jsonc").write_text(
        '{\n// commentaire jsonc\n"apiKey": "${OPENAI_API_KEY}",\n"token": "xxx",\n"bearerToken": "abc123real"\n}',
        encoding="utf-8")
    outcome = secret_scan.scan_opencode_json(repo, cfg)
    assert outcome is not None
    assert "bearerToken" in outcome.note
    assert "apiKey" not in outcome.note          # référence d'env → tolérée
    assert "xxx" not in outcome.note              # masque → toléré


def test_scan_opencode_json_clean_repo_returns_none(cfg):
    repo = cfg.data_dir / "todo-frontend"
    (repo / "opencode.json").write_text(json.dumps({"model": "x"}), encoding="utf-8")
    assert secret_scan.scan_opencode_json(repo, cfg) is None


def test_scan_opencode_json_respects_secret_scan_switch(cfg):
    cfg.secret_scan_enabled = False
    repo = cfg.data_dir / "todo-frontend"
    (repo / "opencode.json").write_text('{"apiKey": "sk-real"}', encoding="utf-8")
    assert secret_scan.scan_opencode_json(repo, cfg) is None


def test_scan_opencode_json_non_blocking_mode(cfg):
    cfg.secret_scan_blocking = False
    repo = cfg.data_dir / "todo-frontend"
    (repo / "opencode.json").write_text('{"apiKey": "sk-real"}', encoding="utf-8")
    outcome = secret_scan.scan_opencode_json(repo, cfg)
    assert outcome.blocked is None and outcome.note


# --- point 6b : liste blanche locale ------------------------------------------------------------

def test_allowlist_rules_parsing(cfg):
    path = cfg.secret_allowlist_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# faux positifs connus\ngeneric-api-key\naws-access-token  # clé AWS de fixture\n"
                    "bad rule id!\ngeneric-api-key\n", encoding="utf-8")
    assert secret_scan.allowlist_rules(cfg) == ["generic-api-key", "aws-access-token"]


def test_allowlist_missing_file_means_empty(cfg):
    assert secret_scan.allowlist_rules(cfg) == []


def test_gitleaks_config_embeds_allowlist():
    text = secret_scan._gitleaks_config(["generic-api-key"])
    assert "[allowlist]" in text and "generic\\-api\\-key" in text
    assert secret_scan._gitleaks_config([]) == secret_scan._DEFAULT_CONFIG


def test_check_secret_scan_mentions_allowlist(cfg, monkeypatch):
    monkeypatch.setattr(secret_scan.__name__ + ".allowlist_rules", lambda config: [])
    monkeypatch.setattr("opencode_pipeline.config_check.shutil.which", lambda name: "/usr/bin/gitleaks")
    cfg.secret_allowlist_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.secret_allowlist_file.write_text("generic-api-key\n", encoding="utf-8")
    result = check_secret_scan(cfg)[0]
    assert result.ok and "liste blanche locale : 1 règle(s)" in result.detail


# --- point 6c : intégrité du dossier ECC (optionnel) --------------------------------------------

@pytest.fixture
def ecc_folder(tmp_path, monkeypatch):
    folder = tmp_path / "opencode-config"
    (folder / "command").mkdir(parents=True)
    (folder / "command" / "security.md").write_text("revue de sécurité", encoding="utf-8")
    (folder / "plugin.js").write_text("console.log('hook')", encoding="utf-8")
    monkeypatch.setenv("ECC_INTEGRITY_CHECK", "true")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(folder))
    return folder


def test_ecc_integrity_disabled_by_default(cfg, monkeypatch):
    monkeypatch.delenv("ECC_INTEGRITY_CHECK", raising=False)
    assert check_ecc_integrity(cfg).ok
    assert "désactivée" in check_ecc_integrity(cfg).detail


def test_ecc_integrity_creates_initial_baseline(cfg, ecc_folder):
    result = check_ecc_integrity(cfg)
    assert result.ok and "baseline initiale créée (2 fichier(s))" in result.detail
    baseline = cfg.state_root / ".pipeline-ecc-baseline.json"
    saved = json.loads(baseline.read_text(encoding="utf-8"))
    assert "command/security.md" in saved


def test_ecc_integrity_detects_modification(cfg, ecc_folder):
    check_ecc_integrity(cfg)
    (ecc_folder / "command" / "security.md").write_text("PROMPT MODIFIÉ", encoding="utf-8")
    (ecc_folder / "extra.txt").write_text("nouveau", encoding="utf-8")
    result = check_ecc_integrity(cfg)
    assert not result.ok and result.critical is False
    assert "modifiés : command/security.md" in result.detail
    assert "ajoutés : extra.txt" in result.detail


def test_ecc_integrity_unchanged_second_pass(cfg, ecc_folder):
    check_ecc_integrity(cfg)
    assert "inchangé(s)" in check_ecc_integrity(cfg).detail


def test_ecc_integrity_enabled_without_dir(cfg, monkeypatch):
    monkeypatch.setenv("ECC_INTEGRITY_CHECK", "true")
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    result = check_ecc_integrity(cfg)
    assert not result.ok and "OPENCODE_CONFIG_DIR" in result.detail

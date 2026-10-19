"""Lot 37, point 2 : panne d'environnement — pas d'auto-correction.

Le classifieur (opencode_pipeline.env_failure) doit reconnaître les pannes
d'environnement dans la sortie des tests, et surtout distinguer un PAQUET manquant
(panne d'environnement) d'un IMPORT RELATIF manquant (bug du code, à corriger par l'IA).
Le pipeline (_test_with_autocorrect) ne doit JAMAIS lancer l'IA de correction sur une
panne d'environnement, comme pour l'OOM."""
from __future__ import annotations

import pytest

from opencode_pipeline.env_failure import (
    BROWSER,
    DISK_FULL,
    MAVEN_DEPS,
    MISSING_PACKAGE,
    NPM_REGISTRY,
    classify_env_failure,
)
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import AutocorrectOutcome, _test_with_autocorrect


def _failed(stdout: str = "", stderr: str = "") -> CmdResult:
    return CmdResult(1, stdout, stderr)


# --- classify_env_failure ---------------------------------------------------------------------

def test_success_is_never_an_env_failure():
    assert classify_env_failure(CmdResult(0, "npm ok", "")) is None


@pytest.mark.parametrize("output", [
    "npm error code ENOSPC\nnpm error write — No space left on device",
    "ERREUR: No space left on device",
])
def test_disk_full(output):
    env = classify_env_failure(_failed(output))
    assert env is not None and env.kind == DISK_FULL
    assert "disque" in env.reason


def test_npm_registry_network_code_then_registry_url():
    env = classify_env_failure(_failed(stderr="npm error code ETIMEDOUT\nnpm error network request to https://registry.npmjs.org/lodash failed"))
    assert env is not None and env.kind == NPM_REGISTRY


def test_npm_registry_plain_network_error():
    env = classify_env_failure(_failed(stderr="npm ERR! network\nnpm ERR! network This is a problem related to network connectivity."))
    assert env is not None and env.kind == NPM_REGISTRY


def test_install_failure_marker_with_registry_outage():
    # Le chemin réel : _install_failure préfixe la sortie de npm par ce marqueur.
    output = ("installation des dépendances npm en échec — tests NON lancés :\n"
              "npm error code ECONNREFUSED\nnpm error syscall connect\nnpm error registry.npmjs.org")
    env = classify_env_failure(_failed(stderr=output))
    assert env is not None and env.kind == NPM_REGISTRY


def test_lockfile_mismatch_is_a_code_bug_not_env():
    # EUSAGE (lockfile désynchronisé) : l'IA peut corriger package.json/lockfile — PAS une panne.
    output = ("installation des dépendances npm en échec — tests NON lancés :\n"
              "npm error code EUSAGE\nnpm error `npm ci` can only install packages when your package.json "
              "and package-lock.json are in sync")
    assert classify_env_failure(_failed(stderr=output)) is None


def test_chromium_sandbox():
    env = classify_env_failure(_failed(stderr="26 04 2026 10:00:00.000 [ERROR]: No usable sandbox! Update your kernel"))
    assert env is not None and env.kind == BROWSER


def test_playwright_launch_failure():
    env = classify_env_failure(_failed(stderr="browserType.launch: Failed to launch the browser process"))
    assert env is not None and env.kind == BROWSER


def test_maven_repository_unreachable():
    env = classify_env_failure(_failed(stderr="[ERROR] Failed to execute goal ...: Could not resolve dependencies for project"))
    assert env is not None and env.kind == MAVEN_DEPS


def test_missing_bare_package_is_env():
    env = classify_env_failure(_failed(stderr="Error: Cannot find module 'lodash'\n    at ..."))
    assert env is not None and env.kind == MISSING_PACKAGE
    assert "lodash" in env.reason


def test_missing_scoped_package_is_env():
    env = classify_env_failure(_failed(stderr="Error: Cannot find package '@scope/widget' imported from app.ts"))
    assert env is not None and env.kind == MISSING_PACKAGE


def test_missing_relative_import_is_a_code_bug():
    # Un import relatif manquant = bug du code → None (l'IA doit corriger).
    assert classify_env_failure(_failed(stderr="Error: Cannot find module './utils'")) is None
    assert classify_env_failure(_failed(stderr="Error: Cannot find module '../config/index'")) is None
    assert classify_env_failure(_failed(stderr="Cannot find module '@/components/Header'")) is None


def test_relative_import_wins_over_bare_package():
    # Les deux présents : l'IA a au moins un vrai bug à corriger → pas de classement env.
    output = "Error: Cannot find module 'lodash'\nError: Cannot find module './helpers'"
    assert classify_env_failure(_failed(stderr=output)) is None


def test_unknown_failure_is_none():
    assert classify_env_failure(_failed(stderr="AssertionError: expected 2 to equal 3")) is None


# --- _test_with_autocorrect : pas d'IA sur une panne d'environnement ---------------------------

@pytest.fixture
def node_repo(tmp_path):
    repo = tmp_path / "repo-node"
    repo.mkdir()
    return repo


def _config_for(config, tmp_path):
    config.test_fix_max_attempts = 3
    config.test_fix_max_total_sec = 600
    config.timeout_test_sec = 60
    config.timeout_dev_sec = 60
    # log_dir est une propriété dérivée de data_dir (tmp_path/data/.pipeline-logs).
    return config


def test_autocorrect_skipped_on_env_failure(config, tmp_path, node_repo, monkeypatch):
    _config_for(config, tmp_path)
    env_output = CmdResult(1, "", "npm error code ETIMEDOUT\nnpm error registry.npmjs.org")
    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests", lambda *a, **k: env_output)
    called = False

    def _guard(*args, **kwargs):  # ne doit JAMAIS être atteint
        nonlocal called
        called = True
        raise AssertionError("l'IA de correction a été lancée sur une panne d'environnement")

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", _guard)
    out = _test_with_autocorrect(config, "todo-backend", node_repo, "node")
    assert isinstance(out, AutocorrectOutcome)
    assert out.attempts == 0
    assert out.env_failure is not None and "registre npm" in out.env_failure
    assert out.oom is None
    assert not called


def test_autocorrect_skipped_on_missing_package(config, tmp_path, node_repo, monkeypatch):
    _config_for(config, tmp_path)
    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests",
                        lambda *a, **k: CmdResult(1, "", "Error: Cannot find module 'left-pad'"))
    out = _test_with_autocorrect(config, "todo-backend", node_repo, "node")
    assert out.attempts == 0
    assert out.env_failure is not None and "left-pad" in out.env_failure


def test_autocorrect_runs_on_relative_import_bug(config, tmp_path, node_repo, monkeypatch):
    # Un import relatif manquant reste un bug de code : l'auto-correction DOIT tourner.
    _config_for(config, tmp_path)
    calls = {"fix": 0, "tests": 0}

    def fake_run_tests(repo_dir, repo_type, timeout):
        calls["tests"] += 1
        if calls["tests"] == 1:
            return CmdResult(1, "", "Error: Cannot find module './utils'")
        return CmdResult(0, "tests ok", "")

    def fake_fix(*args, **kwargs):
        calls["fix"] += 1
        return 0, "corrigé"

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests", fake_run_tests)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_fix)
    out = _test_with_autocorrect(config, "todo-backend", node_repo, "node")
    assert out.result.ok and out.attempts == 1 and out.env_failure is None
    assert calls["fix"] == 1
    # Le prompt de correction porte la distinction paquet/import relatif.
    # (vérifiée indirectement : la correction a bien été appelée)


def test_fix_prompt_carries_package_vs_relative_distinction(config, tmp_path, node_repo, monkeypatch):
    _config_for(config, tmp_path)
    captured: dict = {}
    calls = {"n": 0}

    def fake_run_tests(*a, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return CmdResult(1, "", "Error: Cannot find module './x'")
        return CmdResult(0, "ok", "")

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests", fake_run_tests)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda repo_dir, prompt, *a, **k: captured.update(prompt=prompt) or (0, "ok"))
    _test_with_autocorrect(config, "todo-backend", node_repo, "node")
    assert "IMPORT RELATIF" in captured["prompt"]
    assert "NOM DE PAQUET" in captured["prompt"]


def test_env_failure_detected_after_retest_stops_the_loop(config, tmp_path, node_repo, monkeypatch):
    _config_for(config, tmp_path)
    runs = {"tests": 0}

    def fake_run_tests(repo_dir, repo_type, timeout):
        runs["tests"] += 1
        if runs["tests"] == 1:
            return CmdResult(1, "", "AssertionError: expected 2 to equal 3")
        return CmdResult(1, "", "npm error code ECONNREFUSED\nnpm error registry.npmjs.org")

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests", fake_run_tests)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", lambda *a, **k: (0, "ok"))
    out = _test_with_autocorrect(config, "todo-backend", node_repo, "node")
    assert out.attempts == 1
    assert out.env_failure is not None and "registre npm" in out.env_failure
    assert runs["tests"] == 2   # test initial + revérification ; pas de 2e tentative

"""Tests de opencode_pipeline.hardening : les secrets du pipeline ne doivent pas
être lisibles par l'IA ni par les tests qu'elle exécute."""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path

import pytest

from opencode_pipeline.hardening import (
    SECRET_ENV_VARS,
    deny_proc_inspection,
    untrusted_env,
)

# --- untrusted_env -------------------------------------------------------------

def test_untrusted_env_removes_pipeline_secrets_and_keeps_the_rest(monkeypatch):
    # Lot 73 : contrat LISTE BLANCHE — les clés de fournisseurs (préfixes connus) et
    # les noms système passent ; une variable inconnue est coupée ; les secrets jamais.
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("LOG_VIEWER_PASSWORD", "motdepasse")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "clé-du-fournisseur-de-modèle")
    monkeypatch.setenv("MY_PROVIDER_API_KEY", "clé-hors-liste")

    env = untrusted_env()

    for name in ("GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "LOG_VIEWER_PASSWORD"):
        assert name not in env
    # Préfixe fournisseur conservé ; PATH/HOME système conservés.
    assert env["ANTHROPIC_API_KEY"] == "clé-du-fournisseur-de-modèle"
    assert "PATH" in env and "HOME" in env
    # Hors liste blanche (ni nom connu, ni préfixe, ni ALLOW_EXTRA) : coupé.
    assert "MY_PROVIDER_API_KEY" not in env


def test_untrusted_env_does_not_modify_the_real_environment(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    untrusted_env()
    assert os.environ["GITLAB_TOKEN"] == "glpat-secret"  # le pipeline, lui, en a toujours besoin


def test_untrusted_env_accepts_an_explicit_mapping():
    env = untrusted_env({"GITLAB_TOKEN": "x", "PATH": "/bin", "HOME": "/root"})
    assert "GITLAB_TOKEN" not in env
    assert env["PATH"] == "/bin" and env["HOME"] == "/root"


def test_secret_env_vars_cover_the_pipeline_tokens():
    assert {"GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN"} <= set(SECRET_ENV_VARS)


# --- deny_proc_inspection ---------------------------------------------------------

_PARENT_SCRIPT = """
import subprocess, sys
sys.path.insert(0, __ROOT__)
from opencode_pipeline.hardening import deny_proc_inspection
if sys.argv[1] == "protected":
    assert deny_proc_inspection()
# Simule l'IA : un sous-processus qui tente de lire l'environnement de son parent.
out = subprocess.run(
    ["sh", "-c", "grep -a -c PROBE_SECRET_VALUE /proc/$PPID/environ 2>/dev/null || true"],
    capture_output=True, text=True,
)
print(out.stdout.strip() or "0")
"""


def _parent_sees_secret(tmp_path: Path, mode: str) -> bool:
    root = Path(__file__).resolve().parents[1]
    script = tmp_path / f"parent_{mode}.py"
    script.write_text(_PARENT_SCRIPT.replace("__ROOT__", repr(str(root))))
    env = {**os.environ, "PROBE_SECRET": "PROBE_SECRET_VALUE"}
    result = subprocess.run([sys.executable, str(script), mode], capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr
    return int(result.stdout.strip() or "0") > 0


def test_deny_proc_inspection_marks_the_process_non_dumpable():
    if not sys.platform.startswith("linux"):
        pytest.skip("PR_SET_DUMPABLE : Linux uniquement")
    libc = ctypes.CDLL(None)
    try:
        assert deny_proc_inspection() is True
        assert libc.prctl(3, 0, 0, 0, 0) == 0  # PR_GET_DUMPABLE == 0
    finally:
        libc.prctl(4, 1, 0, 0, 0)  # on remet le processus de test dans son état normal


def test_a_child_process_cannot_read_the_parent_environment_once_protected(tmp_path):
    """Preuve de bout en bout : sans protection, un sous-processus lit les secrets de
    son parent via /proc/<ppid>/environ, même avec un environnement enfant nettoyé ;
    avec deny_proc_inspection() ce n'est plus possible."""
    if not sys.platform.startswith("linux"):
        pytest.skip("/proc : Linux uniquement")
    if os.geteuid() == 0:
        pytest.skip("root contourne cette protection : test sans objet (lancer en utilisateur normal)")

    assert _parent_sees_secret(tmp_path, "open") is True, "le témoin doit voir le secret, sinon le test ne prouve rien"
    assert _parent_sees_secret(tmp_path, "protected") is False


def test_untrusted_env_allows_only_explicit_omniroute_api_key():
    env = untrusted_env({
        "PIPELINE_AGENT_ENV_ALLOW_EXTRA": "OMNIROUTE_API_KEY",
        "OMNIROUTE_API_KEY": "oma_live_test",
        "OMNIROUTE_OTHER_SECRET": "must-not-pass",
        "PATH": "/usr/bin",
    })
    assert env["OMNIROUTE_API_KEY"] == "oma_live_test"
    assert "OMNIROUTE_OTHER_SECRET" not in env

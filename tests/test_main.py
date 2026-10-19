"""Tests de main.py (point d'entrée)."""
from __future__ import annotations

import signal
import sys

import pytest

import main


def test_sigterm_handler_turns_the_signal_into_a_clean_exit():
    """`docker stop` envoie SIGTERM : sans handler, Python s'arrête SANS exécuter
    les `finally` (verrou jamais libéré, run absent de l'historique). Avec le
    handler, le signal devient un SystemExit(143) qui laisse le pipeline nettoyer.

    On appelle le handler installé directement plutôt que d'envoyer un vrai
    SIGTERM : si le handler manquait, un vrai signal tuerait le processus pytest."""
    previous = signal.getsignal(signal.SIGTERM)
    try:
        main._install_sigterm_handler()
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler), "aucun handler SIGTERM installé"
        with pytest.raises(SystemExit) as excinfo:
            handler(signal.SIGTERM, None)
        assert excinfo.value.code == 128 + signal.SIGTERM
    finally:
        signal.signal(signal.SIGTERM, previous)


# --- le pipeline protège ses secrets avant de lancer l'IA ----------------------------------

def _patch_main_for_a_run(monkeypatch, tmp_path, events, deny_result):
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-fake")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "run_startup_checks", lambda config, **kwargs: True)
    monkeypatch.setattr(main, "configure_logging", lambda *a, **k: "INFO")
    monkeypatch.setattr(main, "_install_sigterm_handler", lambda: events.append("sigterm"))
    monkeypatch.setattr(main, "deny_proc_inspection", lambda: events.append("deny") or deny_result)
    monkeypatch.setattr(main, "run_pipeline",
                        lambda config, target_issue=None, resume=False, **kwargs: events.append("run"))


def test_main_denies_proc_inspection_before_running_the_pipeline(monkeypatch, tmp_path):
    events: list[str] = []
    _patch_main_for_a_run(monkeypatch, tmp_path, events, deny_result=True)
    assert main.main() == 0
    assert events == ["sigterm", "deny", "run"]


def test_main_refuses_to_run_without_the_proc_protection_in_mono_container(monkeypatch, tmp_path, caplog):
    """Lot 29 (R1) : en mono-conteneur, une protection /proc indisponible REFUSE le run —
    avant le lot 29, un simple avertissement laissait tourner le pipeline avec ses
    secrets lisibles via /proc/<pid>/environ."""
    events: list[str] = []
    _patch_main_for_a_run(monkeypatch, tmp_path, events, deny_result=False)
    assert main.main() == 4
    assert events == ["sigterm", "deny"]   # run_pipeline jamais appelé
    assert "Run refusé" in caplog.text and "ALLOW_UNPROTECTED_PROC" in caplog.text


def test_main_warns_but_runs_without_the_protection_in_agent_mode(monkeypatch, tmp_path, caplog):
    """Lot 29 (R1) : en mode agent (lot 16), le code non fiable tourne dans l'autre
    conteneur — /proc local n'est plus la frontière, l'échec reste un avertissement."""
    events: list[str] = []
    _patch_main_for_a_run(monkeypatch, tmp_path, events, deny_result=False)
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://agent:8765")
    assert main.main() == 0
    assert events[-1] == "run"
    assert "risque accepté" in caplog.text


def test_main_warns_but_runs_when_the_risk_is_explicitly_accepted(monkeypatch, tmp_path, caplog):
    """Lot 29 (R1) : ALLOW_UNPROTECTED_PROC=true contourne EXPLICITEMENT le refus
    (développement hors Linux, noyau restreint) — même avertissement qu'avant le lot 29."""
    events: list[str] = []
    _patch_main_for_a_run(monkeypatch, tmp_path, events, deny_result=False)
    monkeypatch.setenv("ALLOW_UNPROTECTED_PROC", "true")
    assert main.main() == 0
    assert events[-1] == "run"
    assert "risque accepté" in caplog.text

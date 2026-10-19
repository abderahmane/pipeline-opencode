"""Lot 30 : affichage paramétrable des commandes exécutées (SHOW_COMMANDS).

- désactivé par défaut : aucun changement de comportement en exploitation ;
- activé : chaque commande passée par git_ops.run() est loggée en INFO, redigée ;
- la commande opencode (prompt long) est redigée PUIS tronquée pour l'affichage.
"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from opencode_pipeline.git_ops import run
from opencode_pipeline.hardening import commandes_affichees
from opencode_pipeline.opencode_runner import _commande_affichable


def _messages(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records]


def test_desactive_par_defaut(monkeypatch, caplog, tmp_path: Path):
    monkeypatch.delenv("SHOW_COMMANDS", raising=False)
    assert commandes_affichees() is False
    caplog.set_level(logging.INFO)
    run(["git", "--version"], cwd=tmp_path)
    assert not any("[cmd]" in message for message in _messages(caplog))


def test_active_affiche_la_commande(monkeypatch, caplog, tmp_path: Path):
    monkeypatch.setenv("SHOW_COMMANDS", "true")
    assert commandes_affichees() is True
    caplog.set_level(logging.INFO)
    run(["git", "--version"], cwd=tmp_path)
    lignes = [message for message in _messages(caplog) if "[cmd]" in message]
    assert len(lignes) == 1
    assert "--version" in lignes[0]
    assert str(tmp_path) in lignes[0]


def test_token_dans_argv_est_redige(monkeypatch, caplog, tmp_path: Path):
    monkeypatch.setenv("SHOW_COMMANDS", "1")
    caplog.set_level(logging.INFO)
    run(["echo", "GITLAB_TOKEN=glpat-abcdefgh12345678"], cwd=tmp_path)
    ligne = next(message for message in _messages(caplog) if "[cmd]" in message)
    assert "glpat-abcdefgh12345678" not in ligne
    assert "GITLAB_TOKEN=***" in ligne


def test_valeurs_acceptees_et_refusees(monkeypatch):
    # Lot 68 : la lecture passe au parseur strict env_flags.env_bool —
    # « on » reste vrai, absent/vide/faux restent faux, mais une valeur
    # malformée REFUSE (ValueError) au lieu d'être ignorée en silence ;
    # Config() valide en plus la variable au démarrage (second rempart).
    for valeur in ("1", "true", "True", "YES", "on", " true "):
        monkeypatch.setenv("SHOW_COMMANDS", valeur)
        assert commandes_affichees() is True, valeur
    for valeur in ("", "0", "false", "off"):
        monkeypatch.setenv("SHOW_COMMANDS", valeur)
        assert commandes_affichees() is False, valeur
    with pytest.raises(ValueError) as excinfo:
        monkeypatch.setenv("SHOW_COMMANDS", "peut-être")
        commandes_affichees()
    message = str(excinfo.value)
    assert "SHOW_COMMANDS" in message
    assert "peut-être" not in message


def test_commande_ia_tronquee_et_redigee():
    long_prompt = "x" * 500
    affichee = _commande_affichable(["opencode", "run", long_prompt, "--model", "m/test"])
    assert "…(500 car.)" in affichee
    assert affichee.count("x") < 500          # tronquée, pas de prompt entier
    assert "--model" in affichee and "m/test" in affichee

    avec_token = _commande_affichable(["echo", "GITLAB_TOKEN=glpat-abcdefgh12345678"])
    assert "glpat-abcdefgh12345678" not in avec_token
    assert "GITLAB_TOKEN=***" in avec_token


def test_commande_ia_courte_intacte():
    cmd = ["opencode", "run", "petit prompt", "--model", "m/test", "--command", "security"]
    assert _commande_affichable(cmd) == " ".join(cmd)

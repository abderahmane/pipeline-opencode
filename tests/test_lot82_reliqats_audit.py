"""Lot 82 — reliquats audit : IA-07, IA-08, CFG-05, IA-04.

Quatre constats de l'audit « jusqu'au lot 69 » laissés ouverts (ou partiels) par
les lots 70-81, fermés ici :

  - IA-07 : le prompt passe EN DERNIER à `opencode run`, après « -- » — aucun
    contenu commençant par « - » ne peut plus être interprété comme une option
    (les trois sites : _build_cmd, sonde de disponibilité, nommage de branche).
  - IA-08 : verdict ECC échec fermé — un seul `VERDICT: FAIL` valide dans la
    sortie rend le verdict FAIL, même suivi d'un `VERDICT: PASS`.
  - CFG-05 : MODEL_FIX hérite de la VALEUR EFFECTIVE de MODEL_DEV (la doc le
    promettait, le code posait un littéral identique au seul défaut).
  - IA-04 : les docstrings affirment la nuance exacte (seul le fallback
    OPTIONNEL change de modèle) — plus aucune phrase absolue « jamais / nulle
    part », verrouillé par un garde de lecture des sources.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from opencode_pipeline import opencode_runner
from opencode_pipeline.config import Config
from opencode_pipeline.ecc import _parse_verdict

RACINE = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# IA-07 — le prompt est un argument positionnel APRÈS « -- », en dernière position
# ---------------------------------------------------------------------------

def test_le_prompt_passe_en_dernier_apres_le_separateur(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "")  # commande déterministe
    cmd = opencode_runner._build_cmd("prompt de test", "m/test", None)
    assert cmd[0:4] == ["opencode", "run", "--model", "m/test"]
    assert cmd[-2] == "--" and cmd[-1] == "prompt de test"
    assert "--" in cmd and cmd.index("--") < len(cmd) - 1


def test_prompt_hostile_commencant_par_tiret_n_est_plus_parseable(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "")
    hostile = "-oRegistryFile=/tmp/pwn"
    cmd = opencode_runner._build_cmd(hostile, "m/test", None)
    # l'élément juste après « run » est une OPTION connue, jamais le prompt
    assert cmd[2] == "--model"
    assert cmd.index("--") < cmd.index(hostile) and cmd[-1] == hostile


def test_command_est_posee_avant_le_separateur(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "")
    cmd = opencode_runner._build_cmd("prompt", "m/test", "security")
    assert cmd.index("--command") < cmd.index("--")
    assert cmd[-2:] == ["--", "prompt"]


def test_sonde_et_nommage_passent_le_prompt_en_dernier(monkeypatch, tmp_path):
    import subprocess

    cmds: list[list[str]] = []

    def faux_run_ai(cmd, **k):
        cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "OK", "")

    monkeypatch.setattr(opencode_runner, "_run_ai", faux_run_ai)
    ok, _cause = opencode_runner.probe_model("m/test", timeout=5)
    assert ok is True and cmds and cmds[0][-2] == "--"
    assert cmds[0][2] == "--model"  # jamais le prompt en position 2

    cmds.clear()
    monkeypatch.setattr(opencode_runner, "_run_ai", faux_run_ai)
    opencode_runner.generate_branch_name(tmp_path, "résumé de la tâche", "m/test", timeout=5)
    assert cmds and cmds[0][-2] == "--"
    assert "résumé de la tâche" in cmds[0][-1]
    assert cmds[0][2] == "--model"


# ---------------------------------------------------------------------------
# IA-08 — verdict ECC : échec fermé sur contradiction
# ---------------------------------------------------------------------------

def test_verdict_ambigu_est_toujours_fail():
    # FAIL puis PASS (l'ancien « dernier gagne » acceptait PASS) — lot 82.
    assert _parse_verdict("VERDICT: FAIL\nproblèmes critiques\n**VERDICT: PASS**") == "FAIL"
    # PASS puis FAIL : inchangé (déjà FAIL avant).
    assert _parse_verdict("RAS\nVERDICT: PASS\nVERDICT: FAIL") == "FAIL"
    # FAIL qui cite la consigne recopiée ne suffit pas (aucun verdict valide).
    assert _parse_verdict("`VERDICT: PASS` (…) ou `VERDICT: FAIL` (…)") is None


def test_verdict_pass_unique_et_multi_pass_inchanges():
    assert _parse_verdict("RAS\nVERDICT: PASS") == "PASS"
    assert _parse_verdict("VERDICT: PASS\nRAS\n## VERDICT: PASS") == "PASS"
    assert _parse_verdict("aucun verdict ici") is None


# ---------------------------------------------------------------------------
# CFG-05 — MODEL_FIX hérite de la valeur EFFECTIVE de MODEL_DEV
# ---------------------------------------------------------------------------

def test_model_fix_herite_de_model_dev(monkeypatch):
    monkeypatch.setenv("MODEL_DEV", "zzz/modele-operateur")
    monkeypatch.delenv("MODEL_FIX", raising=False)
    assert Config().model_fix == "zzz/modele-operateur"


def test_model_fix_explicite_est_prioritaire(monkeypatch):
    monkeypatch.setenv("MODEL_DEV", "zzz/dev")
    monkeypatch.setenv("MODEL_FIX", "fix/modele")
    assert Config().model_fix == "fix/modele"


def test_model_fix_vide_herite_comme_absent(monkeypatch):
    monkeypatch.setenv("MODEL_DEV", "zzz/dev")
    monkeypatch.setenv("MODEL_FIX", "")
    assert Config().model_fix == "zzz/dev"


def test_sans_env_le_defaut_litteral_est_inchange(monkeypatch):
    monkeypatch.delenv("MODEL_DEV", raising=False)
    monkeypatch.delenv("MODEL_FIX", raising=False)
    assert Config().model_fix == "glm-flash/glm-5.3-flash"
    assert Config().model_dev == "glm-flash/glm-5.3-flash"


def test_la_doc_env_example_decrit_l_heritage():
    exemple = (RACINE / ".env.example").read_text("utf-8")
    assert "hérite de la VALEUR EFFECTIVE" in exemple
    # l'ancienne affirmation (fausse côté code) a disparu
    assert "Par défaut MODEL_FIX = MODEL_DEV" not in exemple


# ---------------------------------------------------------------------------
# IA-04 — docstrings exactes : le fallback optionnel est la SEULE bascule
# ---------------------------------------------------------------------------

_PHRASES_ABSOLUES = (
    "Changement de modèle : AUCUN, nulle part",
    "Jamais de changement de modèle automatique",
    "Aucun changement automatique de modèle, jamais",
    "Aucun changement de modèle n'est effectué automatiquement",
)


@pytest.mark.parametrize("fichier", ["budgets.py", "config.py", "pipeline.py"])
def test_plus_aucune_phrase_absolue_sur_le_changement_de_modele(fichier):
    texte = (RACINE / "opencode_pipeline" / fichier).read_text("utf-8")
    for phrase in _PHRASES_ABSOLUES:
        assert phrase not in texte, f"{fichier} : {phrase!r} doit disparaître (lot 82, audit IA-04)"


@pytest.mark.parametrize("fichier", ["budgets.py", "config.py", "pipeline.py"])
def test_les_docstrings_citent_le_fallback_optionnel(fichier):
    texte = (RACINE / "opencode_pipeline" / fichier).read_text("utf-8")
    assert "MODEL_FALLBACK_ENABLED" in texte, f"{fichier} : la nuance fallback doit être écrite"

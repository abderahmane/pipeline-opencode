#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 82, reliquats audit) — état « jusqu'au lot 81 ».

Prouve les 4 défauts côté Python avant tout correctif :
  1. IA-07 — le prompt est passé en argument positionnel NU (sans « -- ») à
     `opencode run` : un prompt commençant par « - » est parseable comme OPTION.
  2. IA-08 — verdict ECC ambigu : un « VERDICT: FAIL » suivi d'un
     « VERDICT: PASS » dans la même sortie est accepté comme succès.
  3. CFG-05 — MODEL_FIX n'hérite pas de MODEL_DEV alors que la doc (.env.example,
     README) affirme « Par défaut MODEL_FIX = MODEL_DEV ».
  4. IA-04 — docstrings affirmant « aucun changement de modèle, jamais / nulle
     part » alors que le fallback optionnel (lot 69) existe.

Exécution : python3 scripts/repro_lot82_reliqats_audit.py  (DEPUIS la racine du dépôt,
            ou REPRO_ROOT=/chemin/du/dépôt)
Sortie :    N/4 défauts prouvés — attendu 4/4 AVANT correctif, 0/4 APRÈS.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

RACINE = Path(os.environ.get("REPRO_ROOT", os.getcwd())).resolve()
sys.path.insert(0, str(RACINE))

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


# ---------------------------------------------------------------- 1. IA-07
def repro_ia07() -> None:
    from opencode_pipeline.opencode_runner import _build_cmd

    prompt_hostile = "-oRegistryFile=/tmp/pwn"
    cmd = _build_cmd(prompt_hostile, "m/test", None)
    sans_separateur = "--" not in cmd
    position_option = cmd.index(prompt_hostile) < cmd.index("--model") if prompt_hostile in cmd else False
    constat(
        "IA-07",
        sans_separateur and position_option and prompt_hostile.startswith("-"),
        f"_build_cmd({prompt_hostile!r}) = {cmd} — le prompt hostile précède "
        f"--model sans séparateur « -- » (parseable comme option)",
    )
    # Les deux autres sites (sonde de disponibilité, nommage de branche).
    import inspect

    source = inspect.getsource(sys.modules["opencode_pipeline.opencode_runner"])
    occurrences = source.count('["opencode", "run", prompt, "--model", ')
    constat(
        "IA-07b",
        occurrences > 0,
        f"{occurrences} site(s) construisent encore ['opencode','run',prompt,'--model',…] sans « -- »",
    )


# ---------------------------------------------------------------- 2. IA-08
def repro_ia08() -> None:
    from opencode_pipeline.ecc import _parse_verdict

    sortie = "VERDICT: FAIL\nproblèmes critiques trouvés\n**VERDICT: PASS**"
    verdict = _parse_verdict(sortie)
    constat(
        "IA-08",
        verdict == "PASS",
        f"_parse_verdict({sortie!r}) = {verdict!r} — un FAIL explicite suivi d'un "
        "PASS est accepté comme succès (le dernier gagne)",
    )


# ---------------------------------------------------------------- 3. CFG-05
def repro_cfg05() -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("MODEL_DEV", "MODEL_FIX", "MODEL_BRANCHE")}
    env["MODEL_DEV"] = "zzz/modele-operateur"
    code = (
        "import os, sys; sys.path.insert(0, r'" + str(RACINE) + "');"
        "from opencode_pipeline.config import Config;"
        "print(Config().model_fix)"
    )
    import subprocess

    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        print("[erreur] Config() a échoué :", proc.stderr.strip()[-300:])
        DEFAUTS.append("CFG-05 (erreur)")
        return
    model_fix = proc.stdout.strip()
    constat(
        "CFG-05",
        model_fix != "zzz/modele-operateur",
        f"MODEL_DEV=zzz/modele-operateur, MODEL_FIX absent → model_fix = {model_fix!r} "
        "(l'héritage promis par .env.example « Par défaut MODEL_FIX = MODEL_DEV » n'existe pas)",
    )


# ---------------------------------------------------------------- 4. IA-04
def repro_ia04() -> None:
    cibles = {
        "budgets.py": "Changement de modèle : AUCUN, nulle part",
        "config.py": "Jamais de changement de modèle automatique",
        "pipeline.py": "Aucun changement automatique de modèle, jamais",
        "pipeline.py (message Telegram)": "Aucun changement de modèle ",
    }
    for cible, phrase in cibles.items():
        fichier = cible.split(" ")[0]
        texte = (RACINE / "opencode_pipeline" / fichier).read_text("utf-8")
        present = phrase in texte
        preuve = (
            f"{phrase!r} encore présente (le fallback optionnel du lot 69 existe)"
            if present else f"{phrase!r} absente du code"
        )
        constat(f"IA-04 ({cible})", present, preuve)


def main() -> int:
    repro_ia07()
    repro_ia08()
    repro_cfg05()
    repro_ia04()
    print(f"\n{len(DEFAUTS)}/4 défauts prouvés : {', '.join(DEFAUTS) if DEFAUTS else 'aucun'}")
    return 0


if __name__ == "__main__":
    main()

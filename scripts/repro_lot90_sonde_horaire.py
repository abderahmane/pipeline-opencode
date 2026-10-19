#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 90, cron horaire + sonde GitLab) — état lot 89.

Prouve les 3 manques du workflow livré au lot 89 quand l'opérateur veut un
déclenchement chaque début d'heure :
  1. CRON-2H — cadence « toutes les 2 heures à minute 17 » : pas le début de
     chaque heure demandé (13 h, 14 h, 15 h…) — une issue posée à 13 h 05
     attend 15 h 17.
  2. SONDE — aucune sonde en tête de job : à chaque heure (720 runs/mois),
     le run paie la construction froide de l'image (~10-15 min de runner,
     aucun cache de couches sur un runner Actions) MÊME sans aucune issue
     status::todo à faire — le quota Free d'un dépôt privé (2 000 min/mois)
     fondrait en une semaine sans rien produire.
  3. TELE-HEURE — la notification de fin de run n'est pas conditionnée à un
     travail effectif : à cadence horaire, chaque heure vide enverrait un
     message « succès » au chat (spam qui noierait les vrais signaux).

Exécution : python3 scripts/repro_lot90_sonde_horaire.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


def _workflow() -> Path:
    return RACINE / ".github" / "workflows" / "pipeline.yml"


# -------------------------------------------------------------- 1. CRON-2H
def repro_cron2h() -> None:
    workflow = _workflow()
    if not workflow.is_file():
        constat("CRON-2H", True, f"{workflow} absent : pas de polling du tout")
        return
    texte = workflow.read_text("utf-8")
    if re.search(r'cron:\s*"0 \* \* \* \*"', texte):
        constat("CRON-2H", False, "cron chaque début d'heure (0 * * * *)")
    elif re.search(r'cron:\s*"17 \*/2', texte):
        constat(
            "CRON-2H",
            True,
            "cron toutes les 2 heures à minute 17 : une issue posée à 13 h 05 "
            "attend 15 h 17 — pas le début de chaque heure demandé",
        )
    else:
        constat("CRON-2H", True, "cron présent mais sans cadence horaire attendue")


# ---------------------------------------------------------------- 2. SONDE
def repro_sonde() -> None:
    workflow = _workflow()
    if not workflow.is_file():
        constat("SONDE", True, "workflow absent : pas de sonde possible")
        return
    texte = workflow.read_text("utf-8")
    if "id: sonde" not in texte or "Sonde GitLab" not in texte:
        constat(
            "SONDE",
            True,
            "aucune sonde en tête de job : chaque run horaire paie la "
            "construction froide de l'image (~10-15 min) même sans aucune "
            "issue à faire — 720 runs/mois fondent le quota Free (2 000 min) "
            "en une semaine sans rien produire",
        )
    else:
        gated = texte.count("steps.sonde.outputs.todo != 'false'")
        if gated < 8:
            constat("SONDE", True, f"sonde présente mais seulement {gated} étapes conditionnées")
        else:
            constat(
                "SONDE",
                False,
                "sonde en tête de job + étapes lourdes sautées sans issue à faire",
            )


# ------------------------------------------------------------ 3. TELE-HEURE
def repro_tele_heure() -> None:
    workflow = _workflow()
    if not workflow.is_file():
        constat("TELE-HEURE", True, "workflow absent : pas de notification du tout")
        return
    texte = workflow.read_text("utf-8")
    position = texte.find("Notification Telegram de fin de run")
    if position == -1:
        constat("TELE-HEURE", True, "notification de fin de run absente")
        return
    bloc = texte[position:]
    if "always() && steps.sonde.outputs.todo != 'false'" in bloc:
        constat(
            "TELE-HEURE",
            False,
            "notification silencieuse sur un run sauté par la sonde (pas de spam)",
        )
    else:
        constat(
            "TELE-HEURE",
            True,
            "notification non conditionnée à un travail effectif : à cadence "
            "horaire, chaque heure vide enverrait un message « succès » (spam)",
        )


def main() -> int:
    print(f"Repro lot 90 sur : {RACINE}")
    repro_cron2h()
    repro_sonde()
    repro_tele_heure()
    total = len(DEFAUTS)
    print(f"\n{total}/3 défauts prouvés (attendu : 3/3 AVANT lot 90, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())

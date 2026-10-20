#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 89, cron + notification Telegram) — état lot 88.

Prouve les 3 manques du workflow GitHub livré au lot 88 :
  1. CRON-30 — cadence du cron à 30 minutes (`*/30`) : chaque run reconstruit
     l'image (~2,5 Go) et le pipeline traite TOUTES les issues status::todo à
     chaque passage — sur un dépôt privé le quota de minutes runner n'est pas
     illimité ; de plus GitHub concentre la congestion des schedules à l'heure
     pleine (minute pleine ou demie).
  2. TELE-FIN — aucune notification de fin de run : un run cron qui échoue
     n'est visible nulle part (l'onglet Actions n'est pas une supervision) ;
     il faut ouvrir GitHub pour le découvrir.
  3. TELE-CHAT — TELEGRAM_CHAT_ID absent du .env généré : les notifications
     internes du pipeline (début, MR, fin — telegram_client) étaient
     silencieusement ignorées même avec le jeton de bot bien posé
     (« TELEGRAM_CHAT_ID absent — notification ignorée »).

Exécution : python3 scripts/repro_lot89_cron_telegram.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.

Lot 99 — garde réalignée sur l'état lot 90 (l'oubli de ce réalignement au
lot 90 rendait la garde faussement rouge) : CRON-30 accepte la cadence
horaire `0 * * * *` (le lot 90 a remplacé `17 */2` en ajoutant la sonde
GitLab — l'important, l'abandon des */30, reste la preuve), et TELE-FIN
recherche `always()` (la condition réelle est
`if: ${{ always() && steps.sonde.outputs.todo != 'false' }}`, le motif
littéral `if: always()` du lot 89 ne peut plus être trouvé).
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


# -------------------------------------------------------------- 1. CRON-30
def repro_cron30() -> None:
    workflow = RACINE / ".github" / "workflows" / "pipeline.yml"
    if not workflow.is_file():
        constat("CRON-30", True, f"{workflow} absent : pas de polling du tout")
        return
    texte = workflow.read_text("utf-8")
    if re.search(r'cron:\s*"\*/30', texte):
        constat(
            "CRON-30",
            True,
            "cron toutes les 30 minutes : chaque run reconstruit l'image "
            "(~2,5 Go) pour un poller qui traite déjà TOUTES les issues "
            "status::todo — quota de minutes runner d'un dépôt privé gaspillé, "
            "congestion GitHub à l'heure pleine",
        )
    elif re.search(r'cron:\s*"17 \*/2 \* \* \*"', texte):
        constat("CRON-30", False, "cron ajusté toutes les 2 heures à minute 17")
    elif re.search(r'cron:\s*"0 \* \* \* \*"', texte):
        # lot 90 : cadence horaire assumée avec sonde GitLab (le run ne
        # construit rien si aucune issue status::todo) — même cadence lot 89,
        # l'important est l'abandon des */30 (lot 99 : garde réalignée)
        constat(
            "CRON-30",
            False,
            "cron chaque début d'heure avec sonde GitLab (lot 90) : plus de "
            "*/30, le build lourd ne tourne que s'il y a du travail",
        )
    else:
        constat("CRON-30", True, "cron présent mais sans cadence attendue (17 */2)")


# -------------------------------------------------------------- 2. TELE-FIN
def repro_tele_fin() -> None:
    workflow = RACINE / ".github" / "workflows" / "pipeline.yml"
    if not workflow.is_file():
        constat("TELE-FIN", True, "workflow absent : aucune notification possible")
        return
    texte = workflow.read_text("utf-8")
    if "Notification Telegram de fin de run" not in texte:
        constat(
            "TELE-FIN",
            True,
            "aucune notification de fin de run : un run cron échoué n'est "
            "visible que dans l'onglet Actions (aucune supervision)",
        )
    else:
        bloc = texte[texte.index("Notification Telegram de fin de run"):]
        manques = [
            nom
            for nom, motif in (
                ("always()", "always()"),
                ("continue-on-error", "continue-on-error: true"),
            )
            if motif not in bloc
        ]
        if manques:
            constat("TELE-FIN", True, "notification incomplète : " + " ; ".join(manques))
        else:
            constat(
                "TELE-FIN",
                False,
                "notification de fin de run présente (always() + non bloquante)",
            )


# -------------------------------------------------------------- 3. TELE-CHAT
def repro_tele_chat() -> None:
    workflow = RACINE / ".github" / "workflows" / "pipeline.yml"
    if not workflow.is_file():
        constat("TELE-CHAT", True, "workflow absent : pas de .env généré du tout")
        return
    texte = workflow.read_text("utf-8")
    # Lot 101 : l'écriture passe par ecrire() (une valeur vide n'écrit plus de
    # ligne) — le contrat reste « TELEGRAM_CHAT_ID atteint le .env ».
    if 'ecrire TELEGRAM_CHAT_ID "$TELEGRAM_CHAT_ID"' in texte:
        constat(
            "TELE-CHAT",
            False,
            "TELEGRAM_CHAT_ID passé au .env : les notifications internes du "
            "pipeline fonctionnent dès que le bot et le chat sont configurés",
        )
    else:
        constat(
            "TELE-CHAT",
            True,
            "TELEGRAM_CHAT_ID ABSENT du .env généré : les notifications internes "
            "du pipeline (début, MR, fin) sont silencieusement ignorées même "
            "avec TELEGRAM_BOT_TOKEN bien posé",
        )


def main() -> int:
    print(f"Repro lot 89 sur : {RACINE}")
    repro_cron30()
    repro_tele_fin()
    repro_tele_chat()
    total = len(DEFAUTS)
    print(f"\n{total}/3 défauts prouvés (attendu : 3/3 AVANT lot 89, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())

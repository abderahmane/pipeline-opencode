#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 88, automatisation GitHub Actions) — état lot 87.

Prouve les 3 manques du dépôt au moment de sa migration sur GitHub
(abderahmane/pipeline-opencode, privé) :
  1. GA-01 — aucun `.github/workflows/pipeline.yml` : le lancement des issues
     GitLab status::todo ne peut pas être automatisé depuis GitHub (ni cron,
     ni dispatch) — il faut un serveur qui tourne `python3 main.py` en boucle.
  2. GA-02 — aucun `.github/workflows/ci.yml` : le .gitlab-ci.yml (pytest +
     smoke) n'a aucun équivalent GitHub ; un push sur GitHub ne lance AUCUNE
     vérification.
  3. GA-03 — Dockerfile.test ne copie pas `.github/workflows/` : dès que des
     workflows seraient lus par la suite pytest, la garde anti-dérive du
     lot 54 ferait échouer l'image de test (fichier lu absent de l'image).

Exécution : python3 scripts/repro_lot88_github_actions.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.
"""
from __future__ import annotations

import os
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


# ---------------------------------------------------------------- 1. GA-01
def repro_ga01() -> None:
    workflow = RACINE / ".github" / "workflows" / "pipeline.yml"
    if not workflow.is_file():
        constat(
            "GA-01",
            True,
            f"{workflow} absent : ni cron ni dispatch — les issues status::todo "
            "ne peuvent pas être lancées depuis GitHub Actions",
        )
        return
    texte = workflow.read_text("utf-8")
    manques = [
        (m, d)
        for m, d in (
            ("workflow_dispatch:", "lancement manuel absent"),
            ("schedule:", "polling cron absent"),
        )
        if m not in texte
    ]
    if manques:
        constat("GA-01", True, "pipeline.yml incomplet : " + " ; ".join(d for _, d in manques))
    else:
        constat("GA-01", False, "pipeline.yml présent avec workflow_dispatch + schedule (cron)")


# ---------------------------------------------------------------- 2. GA-02
def repro_ga02() -> None:
    workflow = RACINE / ".github" / "workflows" / "ci.yml"
    gitlab_ci = RACINE / ".gitlab-ci.yml"
    if not workflow.is_file():
        detail = (
            f" ({gitlab_ci.name} présent : aucune CI GitHub équivalente)"
            if gitlab_ci.is_file()
            else ""
        )
        constat("GA-02", True, f"{workflow} absent : un push GitHub ne lance aucune CI{detail}")
        return
    texte = workflow.read_text("utf-8")
    if "pytest" not in texte or "smoke" not in texte:
        constat("GA-02", True, "ci.yml présent mais sans pytest/smoke (miroir .gitlab-ci.yml incomplet)")
    else:
        constat("GA-02", False, "ci.yml présent : pytest (--require-hashes) + smoke sur push/PR")


# ---------------------------------------------------------------- 3. GA-03
def repro_ga03() -> None:
    dockerfile_test = RACINE / "Dockerfile.test"
    if not dockerfile_test.is_file():
        constat("GA-03", True, "Dockerfile.test absent : la garde lot 54 ne peut pas être satisfaite")
        return
    texte = dockerfile_test.read_text("utf-8")
    if ".github/workflows" not in texte:
        constat(
            "GA-03",
            True,
            "Dockerfile.test ne copie pas .github/workflows/ : dès que la suite pytest "
            "lira les workflows, la garde anti-dérive lot 54 fera échouer l'image de test",
        )
    else:
        constat("GA-03", False, "Dockerfile.test copie .github/workflows/ dans l'image de test")


def main() -> int:
    print(f"Repro lot 88 sur : {RACINE}")
    repro_ga01()
    repro_ga02()
    repro_ga03()
    total = len(DEFAUTS)
    print(f"\n{total}/3 défauts prouvés (attendu : 3/3 AVANT lot 88, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())

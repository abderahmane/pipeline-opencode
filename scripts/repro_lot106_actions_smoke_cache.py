#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 106, cache GHA + diagnostic du job Actions smoke)
— état lot 105.

Constat (chantier ouvert depuis les lots 90-99, constat « job Actions
smoke ») : le runner GitHub Actions ne garde AUCUN cache de couches Docker —
le job `smoke` de .github/workflows/ci.yml reconstruit l'image ~2,5 Go à
CHAQUE push/PR (~10-15 min) en rejaouant TOUS les téléchargements froids
(apk, npm ci des 81 archives, pip, ECC, gitleaks). Un accident réseau d'une
seconde rend le job rouge (classe exacte fermée côté local par le lot 92 :
« wget: bad address 'github.com' » tuait le build à la première tentative) et
le re-run repart de zéro. Et un job rouge ne dit RIEN de sa cause — le
classique « no space left on device » ne se lisait nulle part.

Prouve les 5 manques de l'état lot 105 :
  1. BUILD-FIGE — la recette `build:` du Makefile fige la commande
     (`DOCKER_BUILDKIT=1 docker build ...`) : le job CI ne peut pas y brancher
     un builder ni un cache, tout appelant devrait réécrire la recette.
  2. CI-SANS-CACHE — l'étape de build du job smoke est un `make smoke` nu :
     aucun cache type=gha, le runner reconstruit tout à chaque push/PR.
  3. CI-SANS-BUILDER — aucun builder buildx docker-container n'est préparé :
     le driver docker par défaut ne sait NI lire NI exporter le cache
     type=gha, le mécanisme est inaccessible même en le voulant.
  4. CI-SANS-DIAGNOSTIC — aucune étape `if: always()` après le build : un job
     rouge ne nomme ni la saturation disque ni l'état du builder.
  5. GESTE-RERUN-MUET — le GUIDE ne dit pas qu'un re-run (`gh run rerun
     --failed`) rejoue le COMMIT du run d'origine : re-runer un vieux run ne
     porte jamais les lots publiés depuis (le piège de « ça reste rouge »).

Exécution : python3 scripts/repro_lot106_actions_smoke_cache.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot 105),
            0/5 APRÈS.

Contrôles en lecture seule (aucun réseau, aucun docker, aucune exécution de
workflow) : motifs de texte précis, pattern lot 88.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def lire(chemin: str) -> str:
    return (RACINE / chemin).read_text(encoding="utf-8")


def main() -> int:
    if not (RACINE / "Makefile").exists():
        print(f"racine invalide (Makefile absent) : {RACINE}")
        return 2

    # --- 1. BUILD-FIGE -----------------------------------------------------
    makefile = lire("Makefile")
    m = re.search(r"^build:\n\t(.*)$", makefile, re.MULTILINE)
    recette = m.group(1) if m else ""
    figee = bool(m) and "BUILD_COMMAND" not in recette and "docker build" in recette
    constat(
        "BUILD-FIGE",
        figee,
        "la recette build: fige la commande ("
        + recette[:60]
        + "…) — aucun branchement possible d'un builder ou d'un cache",
    )

    # --- 2. CI-SANS-CACHE --------------------------------------------------
    ci = lire(".github/workflows/ci.yml")
    job_smoke = ci.split("  smoke:", 1)[1] if "  smoke:" in ci else ""
    cache_ci = "type=gha" in job_smoke
    constat(
        "CI-SANS-CACHE",
        not cache_ci,
        "l'étape de build du job smoke est un make smoke nu — chaque run "
        "reconstruit l'image ~2,5 Go sans cache (chantier lot 90 resté ouvert)",
    )

    # --- 3. CI-SANS-BUILDER ------------------------------------------------
    builder_ci = "docker buildx create --name opencode-ci --driver docker-container" in job_smoke
    constat(
        "CI-SANS-BUILDER",
        not builder_ci,
        "aucun builder buildx docker-container préparé — le driver docker par "
        "défaut ne sait ni lire ni exporter le cache type=gha",
    )

    # --- 4. CI-SANS-DIAGNOSTIC ---------------------------------------------
    m_diag = re.search(r"if: always\(\)\n        run: \|\n((?:          [^\n]*\n?)+)", job_smoke)
    corps_diag = m_diag.group(1) if m_diag else ""
    diagnostic = bool(corps_diag) and "df -h /" in corps_diag and "docker system df" in corps_diag
    constat(
        "CI-SANS-DIAGNOSTIC",
        not diagnostic,
        "aucune étape if: always() après le build — un job rouge ne nomme ni "
        "« no space left on device » ni l'état du builder",
    )

    # --- 5. GESTE-RERUN-MUET -----------------------------------------------
    guide = lire("GUIDE_EXPLOITATION.md")
    geste = "COMMIT" in guide and "type=gha" in guide
    constat(
        "GESTE-RERUN-MUET",
        not geste,
        "le GUIDE § 7 ne dit pas qu'un re-run rejoue le COMMIT du run "
        "d'origine (re-runer un vieux run ne porte jamais les lots récents)",
    )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés sur {RACINE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

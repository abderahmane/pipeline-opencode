#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 101, workflow pipeline : les paramètres passent).

Constat (défaut 3, bloquant — revue du workflow .github/workflows/pipeline.yml)
: le job n'exposait que GITLAB_*, TELEGRAM_*, ALLOWED_AUTHORS, SECURITY_
PROFILE, GIT_DEFAULT_BRANCH, OPENCODE_AUTH_JSON. Sans MODEL_DEV /
MODEL_BRANCHE / MODEL_FIX le pipeline retombait sur le littéral local de
config.py (fournisseur de l'opérateur, absent du runner) : chaque tâche
partait en status::error — invisible de --check-config (MODEL_PROBE_ENABLED=
false par défaut). De plus RUN_BUDGET_TOTAL_SEC valait 0 alors que le job
porte timeout-minutes: 240 : GitHub tuait le runner en pleine tâche (issue
laissée en in_progress).

Prouve les 5 manques de l'état lot 100, en lisant l'arbre sondé (aucune
exécution de workflow, aucun réseau, aucun sudo, aucun docker) :
  1. MODELES — `env:` du job n'expose ni MODEL_DEV ni MODEL_BRANCHE ni
     MODEL_FIX : le littéral local de config.py est le seul repli.
  2. BUDGET — aucun RUN_BUDGET_TOTAL_SEC sous le timeout-minutes: 240 du
     job : coupure du runner en pleine tâche possible.
  3. ECRITURE — l'étape « Génère le .env » écrit des lignes vides `NOM=`
     (printf inconditionnel) : int("") lèverait une exception sur les
     budgets, env_bool sur vide rend le défaut au lieu du choix.
  4. GARDIEN — ALLOWED_AUTHORS n'est pas exigé au premier pas : le job
     peut lancer du code d'IA sur un runner sans liste d'auteurs.
  5. DOC — le GUIDE ne documente ni les variables de dépôt du workflow ni
     la règle « MODEL_DEV obligatoire en pratique ».

Exécution : python3 scripts/repro_lot101_workflow_pipeline_env.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot 100),
            0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

WORKFLOW = ".github/workflows/pipeline.yml"


def _defauts(racine: Path) -> list[str]:
    source = (racine / WORKFLOW).read_text(encoding="utf-8")
    guide = (racine / "GUIDE_EXPLOITATION.md").read_text(encoding="utf-8")

    constats: list[str] = []

    # 1. MODELES — les modèles atteignent-ils l'environnement du job ?
    if "MODEL_DEV: ${{ vars.MODEL_DEV" not in source:
        constats.append(
            "MODELES — le job n'expose ni MODEL_DEV ni MODEL_BRANCHE ni "
            "MODEL_FIX : le littéral local de config.py reste le seul repli, "
            "chaque tâche partirait en status::error (fournisseur absent du "
            "runner), sans que --check-config le voie"
        )

    # 2. BUDGET — un budget sous le timeout du runner ?
    if "RUN_BUDGET_TOTAL_SEC: ${{ vars.RUN_BUDGET_TOTAL_SEC || '12000' }}" not in source:
        constats.append(
            "BUDGET — aucun RUN_BUDGET_TOTAL_SEC sous le timeout-minutes: 240 "
            "du job : GitHub tuerait le runner en pleine tâche (issue laissée "
            "en in_progress, log perdu)"
        )

    # 3. ECRITURE — l'étape .env saute-t-elle les valeurs vides ?
    if "ecrire() { if [ -n \"$2\" ]; then printf '%s=%s\\n' \"$1\" \"$2\"; fi; }" not in source:
        constats.append(
            "ECRITURE — l'étape « Génère le .env » écrit des lignes vides "
            "`NOM=` (printf inconditionnel) : int(\"\") lèverait une exception "
            "sur les budgets, env_bool sur vide rend le défaut au lieu du choix"
        )

    # 4. GARDIEN — ALLOWED_AUTHORS exigé au premier pas ?
    if "::error::ALLOWED_AUTHORS est OBLIGATOIRE" not in source:
        constats.append(
            "GARDIEN — ALLOWED_AUTHORS n'est pas exigé au premier pas : le "
            "job peut lancer du code d'IA sur un runner sans liste d'auteurs "
            "autorisés"
        )

    # 5. DOC — variables de dépôt + règle MODEL_DEV documentées ?
    if "Variables de dépôt du workflow" not in guide or \
            "obligatoire en pratique" not in guide:
        constats.append(
            "DOC — le GUIDE ne documente ni les variables de dépôt du "
            "workflow ni la règle « MODEL_DEV obligatoire en pratique »"
        )

    return constats


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else (
        os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent
    )
    racine = Path(arg).resolve()
    if not (racine / "pyproject.toml").is_file():
        print(f"racine invalide (pyproject.toml absent) : {racine}", file=sys.stderr)
        return 2
    constats = _defauts(racine)
    if constats:
        print(f"{len(constats)}/5 défauts prouvés sur {racine} :")
        for c in constats:
            print(f"  - {c}")
        return 1
    print(f"0/5 défauts sur {racine} : les paramètres du pipeline atteignent "
          "le workflow (MODELES, BUDGET, ECRITURE, GARDIEN, DOC)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

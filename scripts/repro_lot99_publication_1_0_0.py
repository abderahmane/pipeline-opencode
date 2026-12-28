#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 99, publication 1.0.0) — état lot 98.

Constat : la règle posée au lot 88 — « tag 1.0.0 après validation sur vraies
issues » — est remplie : le run opérateur en mode agent est allé au bout du
traitement tests/commit/push/MR (rendu possible par les lots 97-98 : filet
cgroup vérifié avant le premier run, raison du service agent rendue au log,
résolution des commandes rétablie). L'état lot 98 ne peut pourtant pas être
publié : la version reste rc.1, les douze lots 87-98 ne sont portés par
aucune version, et le re-run du job Actions smoke (build+test) — le geste qui
prouvera que ses trois causes corrigées (91-93) ne reviennent pas — n'est
documenté nulle part.

Prouve les 5 manques de l'état lot 98, en lisant l'arbre sondé (aucune
exécution de recette, aucun réseau, aucun sudo, aucun docker) :
  1. SOURCE — pyproject.toml porte encore 1.0.0-rc.1 : la publication
     stable n'existe pas.
  2. CHANGELOG — aucune entrée [1.0.0] en tête : les douze lots 87-98
     (fichiers de release, GitHub Actions, build/fumée, mode agent) ne sont
     portés par aucune version ; l'intro cite en outre un compte de lots
     qui vieillit (« 86 lignes »).
  3. VERSION — le fichier dérivé reste 1.0.0-rc.1.
  4. GARDE — test_lot85 verrouille encore la constante rc.1 : la garde de
     version ne suit pas la version courante.
  5. RERUN — le GUIDE ne décrit ni le re-run du job Actions smoke ni les
     vérifications préalables (aucun `gh run rerun`, aucune commande).

Exécution : python3 scripts/repro_lot99_publication_1_0_0.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT promotion (état lot 98),
            0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

VERSION = "1.0.0"

FICHIER_VERSION = "1.0.0-rc.1"
FICHIER_CHANGELINTRO_VIEILLE = "86 lignes"


def _premiere_entree(changelog: str) -> str:
    for ligne in changelog.splitlines():
        if ligne.strip().startswith("## ["):
            return ligne.strip()
    return ""


def _defauts(racine: Path) -> list[str]:
    pyproject = (racine / "pyproject.toml").read_text(encoding="utf-8")
    changelog = (racine / "CHANGELOG.md").read_text(encoding="utf-8")
    version = (racine / "VERSION").read_text(encoding="utf-8").strip()
    garde85 = (racine / "tests" / "test_lot85_publication_1_0_0_rc1.py").read_text(
        encoding="utf-8"
    )
    guide = (racine / "GUIDE_EXPLOITATION.md").read_text(encoding="utf-8")

    constats: list[str] = []

    # 1. SOURCE — la source unique de version porte la publication ?
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    current = m.group(1) if m else ""
    stable = bool(re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", current))
    if not stable or tuple(map(int, current.split("."))) < (1, 0, 0):
        constats.append(
            f"SOURCE — pyproject porte {current or '?'} au lieu d’une version stable >= {VERSION}"
        )

    # 2. CHANGELOG — entrée [1.0.0] en tête + intro sans compte périmé
    entete = _premiere_entree(changelog)
    problemes = []
    if (not entete.startswith(f"## [{current}]")
            or not any(line.startswith(f"## [{VERSION}]") for line in changelog.splitlines())):
        problemes.append(
            f"première entrée « {entete} » : les douze lots 87-98 ne sont "
            "portés par aucune version"
        )
    if FICHIER_CHANGELINTRO_VIEILLE in changelog.split("## [", 1)[0]:
        problemes.append("l'intro cite un compte de lignes périmé (« 86 lignes »)")
    if problemes:
        constats.append("CHANGELOG — " + " ; ".join(problemes))

    # 3. VERSION — le fichier dérivé suit la source unique ?
    if version != current:
        constats.append(
            f"VERSION — le fichier dérivé reste {version} (régénérez : make version)"
        )

    # 4. GARDE — la garde du lot 85 suit la version courante ?
    if f'VERSION = "{FICHIER_VERSION}"' in garde85:
        constats.append(
            f"GARDE — test_lot85 verrouille encore la constante {FICHIER_VERSION} : "
            "la garde de version ne suit pas la version courante"
        )

    # 5. RERUN — le re-run du job Actions smoke est décrit ?
    if "gh run rerun" not in guide:
        constats.append(
            "RERUN — le GUIDE ne décrit ni le re-run du job Actions smoke "
            "(gh run list / gh run rerun) ni les vérifications préalables : "
            "l'échec du job reste un impasse non outillée"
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
    print(f"0/5 défauts sur {racine} : garde historique {VERSION} cohérente "
          "(SOURCE, CHANGELOG, VERSION, GARDE, RERUN)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

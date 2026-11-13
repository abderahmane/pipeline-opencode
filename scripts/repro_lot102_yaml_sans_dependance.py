#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 102 : la suite lit les workflows sans PyYAML).

Constat (make test sur l'image de test, opérateur) : `docker run --rm
opencode-pipeline-test` mourait À LA COLLECTE — ImportError collectant
tests/test_lot101_workflow_pipeline_env.py : « ModuleNotFoundError: No
module named 'yaml' » — 1 error, la suite entière interrompue AVANT le
premier test. Le lot 101 avait fait importer PyYAML à son test : module
tiers ABSENT de requirements*.txt/lock (installation de l'image épinglée
--require-hashes). L'atelier ne voyait rien parce que son interpréteur
avait PyYAML « par hasard » — l'inverse exact du défaut lot 100 (un test
ne présuppose ni l'ABSENCE d'un binaire que le projet installe, ni la
PRÉSENCE d'un module que le projet n'installe pas).

Prouve les 5 manques de l'état lot 101, en lisant l'arbre sondé (aucune
exécution, aucun réseau, aucun sudo, aucun docker) :
  1. IMPORT-YAML — un module de tests/ importe yaml (import/from/
     __import__) : la collecte meurt là où PyYAML manque.
  2. IMPORT-ORPHELIN — un module tiers importé par tests/ n'est déclaré
     dans aucun requirements*.txt/lock : le hasard de l'atelier masque
     la dérive.
  3. PARSER-TIERS — les tests emploient yaml.safe_load au lieu d'un
     lecteur minimal embarqué (pattern lot 88 : lecture texte, échec
     bruyant hors sous-ensemble).
  4. LOTS — la ligne 102 manque à LOTS.md.
  5. README — la section du lot 102 manque au README.

Exécution : python3 scripts/repro_lot102_yaml_sans_dependance.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot 101),
            0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_IMPORT_RE = re.compile(
    r"^\s*(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE
)

MANIFESTS = (
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-audit.txt",
    "requirements.lock",
    "requirements-dev.lock",
    "requirements-audit.lock",
)

FICHIERS_PROJET = {
    "opencode_pipeline",
    "main",
    "debug_task",
    "watchdog",
    "smoke_test",
    "check_env",
    "check_docker_coherence",
}

# Formes légitimes que le balayage ne devine pas seul : l'espace de noms
# local tests/ et le nom d'IMPORT du paquet python-dotenv (déclaré —
# nom de distribution ≠ nom de module).
NAMESPACE_LOCAL = {"tests"}
ALIAS_IMPORT = {"dotenv": "python_dotenv"}


def _import_yaml_present(tests: list[Path]) -> bool:
    for chemin in tests:
        texte = chemin.read_text(encoding="utf-8")
        if re.search(r"^\s*(?:import\s+yaml|from\s+yaml)\b", texte, re.MULTILINE):
            return True
        if re.search(r"__import__\(\s*[\"']yaml[\"']", texte):
            return True
    return False


def _orphelins(racine: Path, tests: list[Path]) -> list[str]:
    declares: set[str] = set()
    for nom in MANIFESTS:
        chemin = racine / nom
        if not chemin.is_file():
            continue
        for ligne in chemin.read_text(encoding="utf-8").splitlines():
            candidat = ligne.strip()
            if not candidat or candidat.startswith(("-", "#")):
                continue
            declares.add(
                re.split(r"[=\[>< !]", candidat, maxsplit=1)[0].lower().replace("-", "_")
            )
    import sys

    admis = set(sys.stdlib_module_names) | FICHIERS_PROJET | NAMESPACE_LOCAL
    orphelins: list[str] = []
    for chemin in tests:
        for module in _IMPORT_RE.findall(chemin.read_text(encoding="utf-8")):
            if module in admis or module.startswith("test_"):
                continue
            if ALIAS_IMPORT.get(module, module.lower().replace("-", "_")) not in declares:
                orphelins.append(f"{chemin.name} : {module}")
    return orphelins


def _defauts(racine: Path) -> list[str]:
    tests = sorted((racine / "tests").glob("*.py"))
    test_lot101 = racine / "tests" / "test_lot101_workflow_pipeline_env.py"
    lots = racine / "LOTS.md"
    readme = racine / "GUIDE_COMPLET.md"

    constats: list[str] = []

    # 1. IMPORT-YAML — un test importe-t-il yaml ?
    if _import_yaml_present(tests):
        constats.append(
            "IMPORT-YAML — un module de tests/ importe yaml (import/from/"
            "__import__) : la collecte pytest meurt là où PyYAML manque "
            "(image de test, installation épinglée --require-hashes)"
        )

    # 2. IMPORT-ORPHELIN — un import tiers non déclaré ?
    orphelins = _orphelins(racine, tests)
    if orphelins:
        constats.append(
            "IMPORT-ORPHELIN — un module tiers importé par tests/ n'est "
            "déclaré dans aucun requirements*.txt/lock (le hasard de "
            "l'atelier masque la dérive) : " + ", ".join(orphelins)
        )

    # 3. PARSER-TIERS — safe_load au lieu du lecteur embarqué ?
    if test_lot101.is_file():
        source = test_lot101.read_text(encoding="utf-8")
        if "yaml.safe_load" in source or "_lire_workflow" not in source:
            constats.append(
                "PARSER-TIERS — les tests emploient yaml.safe_load au lieu "
                "d'un lecteur minimal embarqué du sous-ensemble YAML "
                "(pattern lot 88 : lecture texte, échec bruyant)"
            )
    else:
        constats.append(
            "PARSER-TIERS — tests/test_lot101_workflow_pipeline_env.py "
            "absent de l'arbre sondé"
        )

    # 4. LOTS — la ligne 102 raconte-t-elle l'incident ?
    if lots.is_file() and not any(
        ligne.startswith("| 102 ")
        for ligne in lots.read_text(encoding="utf-8").splitlines()
    ):
        constats.append(
            "LOTS — la ligne 102 manque à LOTS.md (incident de collecte "
            "non consigné)"
        )

    # 5. README — la section du lot 102 existe-t-elle ?
    if readme.is_file():
        texte = readme.read_text(encoding="utf-8")
        if not re.search(r"^## .+\(lot 102\)", texte, re.MULTILINE):
            constats.append(
                "README — la section « (lot 102) » manque au README "
                "(l'incident PyYAML n'est raconté nulle part)"
            )
    else:
        constats.append("README — README.md absent de l'arbre sondé")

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
    print(f"0/5 défauts sur {racine} : la suite lit les workflows sans "
          "dépendance YAML tierce (IMPORT-YAML, IMPORT-ORPHELIN, "
          "PARSER-TIERS, LOTS, README)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

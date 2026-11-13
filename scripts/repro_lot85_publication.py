#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 85, préparation publication 1.0.0-rc.1) — état lot 84.

Prouve les 3 défauts de mise en publication relevés par l'audit externe de
l'état lot 84, avant tout correctif :
  1. PKG-01 — aucune source unique de version : pas de pyproject.toml avec
     [project].version, pas de CHANGELOG.md. Impossible de publier une 1.0.0
     traçable (numéro, historique, tag).
  2. PKG-02 — un script cité par la documentation n'existe pas : tout
     `scripts/<fichier>` référencé par README.md, LOTS.md ou AGENTS.md doit
     exister dans l'arbre (à l'état lot 84, scripts/repro_lot84_bloquants_securite.py
     est cité sans être livré).
  3. ROB-01 — git_ops.run ne rattrape que FileNotFoundError (127) : une
     PermissionError (commande présente mais non exécutable) remonte en
     traceback et interrompt le pipeline au lieu d'un CmdResult 126.

Exécution : python3 scripts/repro_lot85_publication.py [racine]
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


# ---------------------------------------------------------------- 1. PKG-01
def repro_pkg01() -> None:
    pyproject = RACINE / "pyproject.toml"
    changelog = RACINE / "CHANGELOG.md"
    version: str | None = None
    if pyproject.is_file():
        try:
            import tomllib

            version = tomllib.loads(pyproject.read_text("utf-8")).get("project", {}).get("version")
        except (OSError, ValueError):
            version = None
    absent = version is None or not changelog.is_file()
    preuve = (
        f"pyproject.toml {'sans [project].version' if pyproject.is_file() else 'absent'}"
        + ("" if changelog.is_file() else ", CHANGELOG.md absent")
        if absent
        else f"version {version!r} déclarée et CHANGELOG.md présent"
    )
    constat("PKG-01", absent, preuve)


# ---------------------------------------------------------------- 2. PKG-02
_SCRIPTS_RE = re.compile(r"scripts/[A-Za-z0-9_][A-Za-z0-9_.\-]*")


def repro_pkg02() -> None:
    manquants: list[str] = []
    for doc in ("README.md",
        "GUIDE_COMPLET.md", "LOTS.md", "AGENTS.md", "GUIDE_EXPLOITATION.md"):
        chemin = RACINE / doc
        if not chemin.is_file():
            continue  # document absent d'un arbre ancien (GUIDE_EXPLOITATION est un ajout lot 85)
        texte = chemin.read_text("utf-8")
        for cite in sorted(set(_SCRIPTS_RE.findall(texte))):
            cible = cite[len("scripts/") :]
            if "..." in cible or (RACINE / cite).is_file():
                continue  # placeholder générique ou fichier réellement présent
            manquants.append(f"{doc} cite {cite}")
    constat(
        "PKG-02",
        bool(manquants),
        "; ".join(manquants[:3]) + (f" (+{len(manquants) - 3})" if len(manquants) > 3 else "")
        if manquants
        else "tout script cité par la documentation existe dans l'arbre",
    )


# ---------------------------------------------------------------- 3. ROB-01
def repro_rob01() -> None:
    source = (RACINE / "opencode_pipeline" / "git_ops.py").read_text("utf-8")
    gère_permission = "except PermissionError" in source
    constat(
        "ROB-01",
        not gère_permission,
        "git_ops.run rattrape PermissionError → CmdResult 126"
        if gère_permission
        else "git_ops.run ne rattrape que FileNotFoundError (127) : une "
        "PermissionError (commande non exécutable) remonte en traceback",
    )


def main() -> int:
    repro_pkg01()
    repro_pkg02()
    repro_rob01()
    print(f"\n{len(DEFAUTS)}/3 défauts prouvés : {', '.join(DEFAUTS) if DEFAUTS else 'aucun'}")
    return 0


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 87, fichiers de release) — état lot 86.

Prouve les 3 manques de mise en publication relevés sur l'état lot 86 :
  1. PKG-04a — aucun LICENSE à la racine : l'archive livrée ne dit sous
     quelle licence son contenu peut être réutilisé.
  2. PKG-04b — aucun fichier VERSION : la version ne vit que dans
     pyproject.toml, invisible en tête d'archive ; et `make version` ne
     produit aucun fichier (vérifié sur une COPIE du Makefile, jamais sur
     l'arbre cible).
  3. PKG-04c — `make version-check` ne vérifie pas le fichier VERSION :
     une VERSION périmée passe inaperçue (vérifié sur une copie temporaire :
     pyproject 1.2.3 + CHANGELOG [1.2.3] + VERSION 9.9.9 sont déclarés
     « cohérents » par la recette d'avant le lot).

Exécution : python3 scripts/repro_lot87_fichiers_release.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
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


def _make_disponible() -> bool:
    return shutil.which("make") is not None


# ---------------------------------------------------------------- 1. PKG-04a
def repro_pkg04a() -> None:
    licence = RACINE / "LICENSE"
    present = licence.is_file() and bool(licence.read_text("utf-8").strip())
    constat(
        "PKG-04a",
        not present,
        "LICENSE présent et non vide (licence déclarée dans l'archive)"
        if present
        else "aucun LICENSE à la racine : l'archive livrée ne porte aucune licence",
    )


# ---------------------------------------------------------------- 2. PKG-04b
def repro_pkg04b() -> None:
    fichier = RACINE / "VERSION"
    present = fichier.is_file() and bool(fichier.read_text("utf-8").strip())
    produit: bool | None = None   # None = make indisponible (constat limité)
    if _make_disponible():
        with tempfile.TemporaryDirectory(prefix="repro87-version-") as d:
            tmp = Path(d)
            shutil.copy2(RACINE / "Makefile", tmp / "Makefile")
            shutil.copy2(RACINE / "pyproject.toml", tmp / "pyproject.toml")
            subprocess.run(["make", "-s", "version"], cwd=tmp, capture_output=True, text=True)
            produit = (tmp / "VERSION").is_file()
    if produit is None:
        constat(
            "PKG-04b",
            not present,
            "VERSION présent (make indisponible : constat limité à l'existence)"
            if present
            else "aucun fichier VERSION dans l'arbre (make indisponible : constat "
            "limité à l'existence)",
        )
        return
    constat(
        "PKG-04b",
        not (present and produit),
        "VERSION présent et régénéré par make version (fichier maintenu, pas un"
        " vestige)"
        if present and produit
        else "aucun fichier VERSION dans l'arbre (la version n'est visible que dans"
        " pyproject.toml)"
        if not present
        else "VERSION existe mais make version ne le produit pas : fichier non"
        " maintenu par la recette (vestige qui dérivera)",
    )


# ---------------------------------------------------------------- 3. PKG-04c
def repro_pkg04c() -> None:
    if not _make_disponible():
        constat("PKG-04c", True, "make indisponible : divergence VERSION invérifiable")
        return
    with tempfile.TemporaryDirectory(prefix="repro87-check-") as d:
        tmp = Path(d)
        shutil.copy2(RACINE / "Makefile", tmp / "Makefile")
        (tmp / "pyproject.toml").write_text(
            '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
        )
        (tmp / "CHANGELOG.md").write_text("## [1.2.3] - 2026-01-01\n\nx\n", encoding="utf-8")
        (tmp / "VERSION").write_text("9.9.9\n", encoding="utf-8")
        proc = subprocess.run(
            ["make", "-s", "version-check"], cwd=tmp, capture_output=True, text=True
        )
    detecte = proc.returncode != 0
    constat(
        "PKG-04c",
        not detecte,
        "version-check refuse une VERSION périmée (lecture seule : pyproject ↔"
        " CHANGELOG ↔ VERSION)"
        if detecte
        else "version-check déclare « cohérent » un triplet pyproject 1.2.3 /"
        " VERSION 9.9.9 : le contrôle ignore le fichier VERSION",
    )


def main() -> int:
    repro_pkg04a()
    repro_pkg04b()
    repro_pkg04c()
    print(f"\n{len(DEFAUTS)}/3 défauts prouvés : {', '.join(DEFAUTS) if DEFAUTS else 'aucun'}")
    return 0


if __name__ == "__main__":
    main()

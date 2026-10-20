"""Lot 87 — fichiers de release : LICENSE, fichier VERSION dérivé et
version-check étendu (PKG-04).

La mise en publication complète les manques restants signalés sur l'état
livré : un dépôt sans licence, la version invisible en tête d'archive (elle ne
vivant que dans pyproject.toml) et un contrôle de cohérence qui ne verrait pas
un fichier VERSION périmé.

1. PKG-04a — LICENSE (MIT, texte canonique) présent, non vide, avec sa ligne
   de copyright.
2. PKG-04b — VERSION : fichier dérivé de pyproject.toml, régénéré par
   `make version`, jamais édité à la main ; `make version-check` vérifie
   EN LECTURE SEULE pyproject ↔ CHANGELOG ↔ VERSION. Il ne dépend plus de
   `make version` : un contrôle qui régénère le fichier qu'il vérifie ne
   détecterait jamais de divergence.
3. PKG-04c — gardes : fichiers de release non vides, repro lot 87 vert.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parent.parent


def _version_pyproject() -> str:
    donnees = tomllib.loads((RACINE / "pyproject.toml").read_text("utf-8"))
    return str(donnees["project"]["version"])


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def _make_disponible() -> None:
    if shutil.which("make") is None:
        pytest.skip("make absent de l'environnement (présent dans l'image de test)")


# --------------------------------------------------------------------- PKG-04a


def test_license_presente_et_canonique() -> None:
    """LICENSE existe, texte MIT canonique avec sa ligne de copyright."""
    licence = RACINE / "LICENSE"
    assert licence.is_file(), "LICENSE absent de la racine"
    texte = licence.read_text("utf-8")
    assert texte.strip(), "LICENSE vide"
    assert texte.startswith("MIT License"), "LICENSE n'est pas le texte MIT canonique"
    assert "Permission is hereby granted" in texte
    assert "Copyright (c)" in texte, "ligne de copyright absente"


# --------------------------------------------------------------------- PKG-04b


def test_version_fichier_present_et_coherent() -> None:
    """VERSION existe et porte exactement la version de pyproject.toml."""
    fichier = RACINE / "VERSION"
    assert fichier.is_file(), "VERSION absent de la racine"
    assert fichier.read_text("utf-8").strip() == _version_pyproject()


def test_make_version_regenere_version() -> None:
    """`make version` affiche la version ET régénère le fichier VERSION."""
    _make_disponible()
    proc = _run(["make", "-s", "version"], RACINE)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == _version_pyproject(), "sortie de make version altérée"
    assert (RACINE / "VERSION").read_text("utf-8").strip() == _version_pyproject()


def _mini_arbre(tmp: Path, version: str, version_fichier: str | None) -> Path:
    """Mini-arbre autonome : Makefile réel + pyproject/CHANGELOG/VERSION factices.

    Permet de tester la recette version-check sans toucher au dépôt (aucune
    écriture hors du répertoire temporaire)."""
    shutil.copy2(RACINE / "Makefile", tmp / "Makefile")
    (tmp / "pyproject.toml").write_text(
        f'[project]\nname = "x"\nversion = "{version}"\n', encoding="utf-8"
    )
    (tmp / "CHANGELOG.md").write_text(f"## [{version}] - 2026-01-01\n\nx\n", encoding="utf-8")
    if version_fichier is not None:
        (tmp / "VERSION").write_text(version_fichier + "\n", encoding="utf-8")
    return tmp


def test_version_check_detecte_divergence_et_absence() -> None:
    """version-check (lecture seule) refuse une VERSION périmée ou absente et
    accepte un triplet cohérent — sur mini-arbre, jamais sur le dépôt."""
    _make_disponible()
    with tempfile.TemporaryDirectory(prefix="lot87-perime-") as d:
        proc = _run(["make", "-s", "version-check"], _mini_arbre(Path(d), "1.2.3", "9.9.9"))
        assert proc.returncode != 0, "divergence VERSION non détectée"
        assert "VERSION" in proc.stderr, proc.stderr
    with tempfile.TemporaryDirectory(prefix="lot87-absent-") as d:
        proc = _run(["make", "-s", "version-check"], _mini_arbre(Path(d), "1.2.3", None))
        assert proc.returncode != 0, "VERSION absente non détectée"
        assert "VERSION" in proc.stderr, proc.stderr
    with tempfile.TemporaryDirectory(prefix="lot87-coherent-") as d:
        proc = _run(["make", "-s", "version-check"], _mini_arbre(Path(d), "1.2.3", "1.2.3"))
        assert proc.returncode == 0, proc.stderr
        assert "cohérente" in proc.stdout


def test_version_check_ne_regenere_pas_version() -> None:
    """Garde du design : version-check ne dépend plus de `make version` — une
    divergence dans le mini-arbre reste divergente APRÈS le check (le contrôle
    ne corrige pas en silence)."""
    _make_disponible()
    with tempfile.TemporaryDirectory(prefix="lot87-lecteure-") as d:
        arbre = _mini_arbre(Path(d), "1.2.3", "9.9.9")
        _run(["make", "-s", "version-check"], arbre)
        assert (arbre / "VERSION").read_text("utf-8").strip() == "9.9.9", (
            "version-check a régénéré le fichier qu'il devait contrôler"
        )


# --------------------------------------------------------------------- PKG-04c

_FICHIERS_RELEASE = ["LICENSE", "VERSION", "CHANGELOG.md", "pyproject.toml"]


@pytest.mark.parametrize("nom", _FICHIERS_RELEASE)
def test_fichiers_release_non_vides(nom: str) -> None:
    """Garde anti-récidive : les fichiers de release existent et sont non vides."""
    chemin = RACINE / nom
    assert chemin.is_file(), f"{nom} absent de la racine"
    assert chemin.read_text("utf-8").strip(), f"{nom} vide"


def test_repro_lot87_vert_sur_etat_courant() -> None:
    """Le repro lot 87 confirme 0/3 défaut sur l'état livré.

    Lot 107 — la garde `_make_disponible()`, même contrat que les trois tests
    ci-dessus (pattern lot 85) : le job CI « pytest (logique métier) » tourne
    dans python:3.12-slim SANS make (seul git y est installé) et le repro
    fail-close volontairement sur make absent (pour un audit, « invérifiable »
    n'est pas un blanc d'excuse : PKG-04c y compte comme défaut prouvé). Sans
    la garde, le test tombait rouge sur le CI (« 1/3 défauts prouvés :
    PKG-04c ») ; la suite COMPLÈTE, make compris, tourne dans l'image de test
    (lots 93/104) que le job smoke exécute — c'est là que cette garde tourne
    pour de vrai."""
    _make_disponible()
    proc = _run([sys.executable, "scripts/repro_lot87_fichiers_release.py", str(RACINE)], RACINE)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "0/3" in proc.stdout

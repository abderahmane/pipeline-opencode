"""Lot 99 — publication 1.0.0 : la rc est promue après la validation de bout
en bout, et le re-run du CI devient un geste documenté.

Constat : la règle posée au lot 88 (« tag 1.0.0 après validation sur vraies
issues ») est remplie — le run opérateur en mode agent est allé au bout du
traitement tests/commit/push/MR (rendu possible par les lots 97-98 : filet
cgroup vérifié avant le premier run, raison du service agent rendue au log,
résolution des commandes rétablie). Le job Actions `smoke` (build+test) a ses
trois causes historiques corrigées (lots 91-93) mais son re-run n'était
documenté nulle part.

Gardes tenues ici :
  - la version courante suit GUIDE § 8 : pyproject, tête du CHANGELOG,
    fichier VERSION dérivé, make version-check vert ; les entrées historiques
    [1.0.0] puis [1.0.0-rc.1] restent présentes dans leur ordre d'origine ;
  - l'intro du CHANGELOG ne cite plus un compte de lots qui vieillit
    (« 86 lignes ») ;
  - la garde du lot 85 lit la version courante depuis pyproject ;
  - GUIDE § 7 décrit le re-run du job Actions smoke : causes corrigées,
    vérifications locales préalables sans docker, commandes gh exactes,
    rappel « un re-run ne répare rien » ;
  - GUIDE § 8 généralise l'exemple de tag (v<version>) ;
  - les tags historiques v1.0.0 (annoté) et v1.0.0-rc.1 (léger) sont présents (sauté sur un arbre
    sans .git — le tag vit dans le dépôt de développement).

Les tests n'appellent JAMAIS le réseau ni GitHub : tout est lu dans l'arbre
et, pour les recettes make, exécuté localement (make présent dans l'image de
test, sauté sinon).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parent.parent
PYPROJECT = (RACINE / "pyproject.toml").read_text(encoding="utf-8")
CHANGELOG = (RACINE / "CHANGELOG.md").read_text(encoding="utf-8")
GUIDE = (RACINE / "GUIDE_EXPLOITATION.md").read_text(encoding="utf-8")
README = (RACINE / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
GARDE85 = (RACINE / "tests" / "test_lot85_publication_1_0_0_rc1.py").read_text(
    encoding="utf-8"
)

VERSION = tomllib.loads(PYPROJECT)["project"]["version"]


# ------------------------------------------------------------ source de version


def test_pyproject_porte_version_stable_courante() -> None:
    """Source unique de version stable, sans revenir à la RC historique."""
    ligne = [x for x in PYPROJECT.splitlines() if x.startswith("version = ")]
    assert ligne == [f'version = "{VERSION}"'], ligne
    assert re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", VERSION)
    assert tuple(map(int, VERSION.split("."))) >= (1, 0, 0)
    assert "1.0.0-rc.1" not in PYPROJECT


def test_changelog_version_courante_et_historique_conserve() -> None:
    """Version courante en tête ; ancien historique conservé dans l'ordre."""
    entrees = [x.strip() for x in CHANGELOG.splitlines() if x.startswith("## [")]
    assert entrees[0].startswith(f"## [{VERSION}]"), entrees[0]
    historique = [i for i, ligne in enumerate(entrees) if ligne == "## [1.0.0] - 2026-11-14"]
    rc = [i for i, ligne in enumerate(entrees) if ligne == "## [1.0.0-rc.1] - 2026-10-19"]
    assert len(historique) == len(rc) == 1
    assert historique[0] < rc[0]
    # la promotion dit la condition de publication et renvoie au journal
    bloc = CHANGELOG.split("## [1.0.0] - 2026-11-14", 1)[1].split("## [1.0.0-rc.1]", 1)[0]
    assert "tests/commit/push/MR" in bloc
    assert "LOTS.md" in bloc
    # familles de lots livrées depuis la rc
    assert "(87-98)" in bloc


def test_changelog_intro_generique() -> None:
    """L'intro ne cite plus un compte de lignes périmé (« 86 lignes »)."""
    intro = CHANGELOG.split("## [", 1)[0]
    assert "86 lignes" not in intro
    assert "verdicts et preuves" in intro


def test_version_fichier_derive_courante() -> None:
    """Le fichier VERSION (dérivé) porte la version courante."""
    assert (RACINE / "VERSION").read_text("utf-8").strip() == VERSION


def test_make_version_et_version_check_verts() -> None:
    """Les recettes make restent vertes après la promotion."""
    if shutil.which("make") is None:
        pytest.skip("make absent de l'environnement (présent dans l'image de test)")
    proc = subprocess.run(["make", "-s", "version"], cwd=RACINE, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == VERSION
    check = subprocess.run(["make", "-s", "version-check"], cwd=RACINE, capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    assert "cohérente" in check.stdout


# ------------------------------------------------------------------- garde 85


def test_garde_lot85_suit_la_version_courante() -> None:
    """La garde historique ne contient plus un numéro de release figé."""
    assert 'VERSION = tomllib.loads((RACINE / "pyproject.toml")' in GARDE85
    assert 'VERSION = "1.0.0"' not in GARDE85
    assert 'VERSION = "1.0.0-rc.1"' not in GARDE85
    assert "Lot 99" in GARDE85


# ---------------------------------------------------------------- GUIDE 7 / 8


def test_guide_rerun_documente() -> None:
    """GUIDE § 7 décrit le re-run du job Actions smoke : causes corrigées,
    vérifications préalables sans docker, commandes gh, rappel honnête."""
    entree = GUIDE.split("Le job Actions `smoke` (build+test) reste rouge", 1)[1].split("## 8.", 1)[0]
    # les trois causes historiques corrigées dans la lignée
    assert "lot 91" in entree and "lot 92" in entree and "lot 93" in entree
    # vérifications préalables exécutables sans docker
    assert "python -m pytest" in entree
    assert "py_compile" in entree
    assert "check_docker_coherence.py" in entree
    # commandes exactes de re-déclenchement
    assert "gh run list --workflow ci --limit 5" in entree
    assert "gh run rerun" in entree and "--failed" in entree
    assert "Re-run failed" in entree
    # un re-run ne répare rien
    assert "ne répare rien" in entree


def test_guide_procedure_tag_generique() -> None:
    """GUIDE § 8 généralise l'exemple de tag (v<version>) : la procédure ne
    vieillit plus, l'exemple daté rc.1 est parti du § 8."""
    section8 = GUIDE.split("## 8. Publier une version", 1)[1]
    assert "git tag -a v<version>" in section8
    assert "1.0.0-rc.1" not in section8


# --------------------------------------------------------------------- README


def test_readme_section_lot99_et_mecanique_a_jour() -> None:
    """Le README documente la promotion (section dédiée) et sa mécanique de
    version cite la version courante et conserve les deux tags historiques."""
    assert "## Publication 1.0.0 : la rc est promue après validation de bout en bout (lot 99)" in README
    assert f"(actuellement `{VERSION}`)" in README
    assert "entrées historiques\n`[1.0.0]` puis `[1.0.0-rc.1]`" in README
    assert "`v1.0.0-rc.1` puis\n`v1.0.0` sont posés sur leurs commits de publication" in README
    assert "scripts/repro_lot99_publication_1_0_0.py" in README


# ----------------------------------------------------------------------- tags


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=RACINE, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_tags_1_0_0_et_rc1_preservent_les_objets_historiques() -> None:
    """Préserver les objets historiques publiés, sans réécrire le tag RC léger.
    Identités observées sur origin par l’opérateur le 12 décembre 2026.
    Sauté sur un arbre livré sans .git (zip décompressé, état appliqué)."""
    if not (RACINE / ".git").exists():
        pytest.skip("arbre sans .git (état appliqué / zip) : les tags vivent dans le dépôt de développement")
    tags = _git("tag", "-l").split()
    assert "v1.0.0" in tags
    assert "v1.0.0-rc.1" in tags
    assert _git("cat-file", "-t", "v1.0.0") == "tag"  # annoté, pas léger
    assert _git("cat-file", "-t", "v1.0.0-rc.1") == "commit"
    assert _git("rev-parse", "refs/tags/v1.0.0") == "89e39250d42ca3f2e677c1a5d9b9ec6c97319ace"
    assert _git("rev-parse", "refs/tags/v1.0.0^{commit}") == "520470dbfea41364a46745562422d7f3032c7ed7"
    assert _git("rev-parse", "refs/tags/v1.0.0-rc.1") == "fd812769761daff028a7fffbe3f076cd771d3c4d"

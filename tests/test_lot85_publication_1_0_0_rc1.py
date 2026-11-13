"""Lot 85 — préparation de la publication 1.0.0-rc.1 (l'audit externe de l'état
lot 84 ne relevait aucun défaut bloquant de code, mais trois manques de mise en
publication, corrigés ici et reproduits par scripts/repro_lot85_publication.py).

Lot 99 : la constante VERSION suit la version courante (promotion 1.0.0) — la
garde reste celle du lot 85, pointée sur la version à publier (comme la garde
sha256 du lot 15 suit la release officielle) ; le nom du fichier reste celui
du lot qui a écrit la garde.

1. PKG-01 — source unique de version : pyproject.toml ([project].version),
   CHANGELOG.md cohérent (première entrée = version), recettes make version /
   version-check exécutables (garde make -n : chaque recette reste parseable —
   l'atelier de travail s'était retrouvé indenté par espaces, make refusait
   toute recette ; les livrables étaient déjà tabulés), tag
   git annoté v<version> présent dans le dépôt de développement (test sauté
   sur un arbre appliqué sans .git — le tag est une propriété du dépôt).
2. PKG-02 — tout script cité par la documentation existe : les repros
   lot 81/82/84 restés hors dépôt sont commités, et une garde balise
   README.md, LOTS.md, AGENTS.md, GUIDE_EXPLOITATION.md et
   SECURITE_ADVERSARIALE.md pour garantir qu'aucune référence ne pend.
3. ROB-01 — git_ops.run rattrape PermissionError → CmdResult 126 (convention
   Unix « trouvé mais non exécutable ») au lieu d'un traceback ; le rappel
   FileNotFoundError → 127 est maintenu.
4. DOC — GUIDE_EXPLOITATION.md présent, ses variables citées existent dans
   .env.example, et l'outillage (pytest.ini, ruff.toml, mypy.ini) n'est pas
   dérangé par le pyproject.toml.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parent.parent
VERSION = "1.0.0"  # lot 99 : suit la version courante (garde lot 85, promotion)

# --------------------------------------------------------------------- PKG-01


def test_pyproject_source_unique_de_version() -> None:
    """pyproject.toml déclare la version rc.1 (source unique, lue par make)."""
    assert (RACINE / "pyproject.toml").is_file()
    donnees = tomllib.loads((RACINE / "pyproject.toml").read_text("utf-8"))
    projet = donnees["project"]
    assert projet["version"] == VERSION
    assert projet["name"] == "opencode-pipeline"
    assert projet["requires-python"] == ">=3.11"
    # Pas d'installation pip volontaire : le déploiement est l'image Docker.
    assert "build-system" not in donnees


def test_changelog_premiere_entree_coherente() -> None:
    """La première entrée du CHANGELOG porte exactement la version pyproject."""
    texte = (RACINE / "CHANGELOG.md").read_text("utf-8")
    entrees = [ligne.strip() for ligne in texte.splitlines() if ligne.startswith("## [")]
    assert entrees, "aucune entrée ## [x.y.z] dans CHANGELOG.md"
    assert entrees[0].startswith(f"## [{VERSION}]")
    assert "Keep a Changelog" in texte


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def test_make_version_et_version_check() -> None:
    """Les recettes make renvoient la version et valident la cohérence CHANGELOG."""
    if shutil.which("make") is None:
        pytest.skip("make absent de l'environnement (présent dans l'image de test)")
    proc = _run(["make", "-s", "version"], RACINE)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == VERSION
    check = _run(["make", "-s", "version-check"], RACINE)
    assert check.returncode == 0, check.stderr
    assert "cohérente" in check.stdout


def test_recettes_make_exécutables() -> None:
    """Garde : chaque recette reste parseable par make — le fichier ENTIER est
    passé à `make -n` (l'atelier de travail s'était retrouvé indenté par
    espaces et make refusait chaque recette, « missing separator » : un tel
    retour en arrière échoue désormais ici)."""
    if shutil.which("make") is None:
        pytest.skip("make absent de l'environnement (présent dans l'image de test)")
    proc = _run(["make", "-n", "--dry-run", "build", "test", "check-env", "version", "version-check", "viewer-test"], RACINE)
    assert proc.returncode == 0, proc.stderr


def test_tag_git_version_present() -> None:
    """Le tag annoté v<version> existe dans le dépôt de développement. Sauté
    sur un arbre livré sans .git (zip décompressé, état appliqué)."""
    if not (RACINE / ".git").exists():
        pytest.skip("arbre sans .git (état appliqué / zip) : le tag vit dans le dépôt de développement")
    proc = subprocess.run(["git", "tag", "-l", f"v{VERSION}"], cwd=RACINE, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"v{VERSION}"
    # annoté, pas léger
    detail = subprocess.run(["git", "cat-file", "-t", f"v{VERSION}"], cwd=RACINE, capture_output=True, text=True)
    assert detail.stdout.strip() == "tag"


# --------------------------------------------------------------------- PKG-02

_REPROS_COMMITES = [
    "scripts/repro_lot81_fumee_outils.py",
    "scripts/repro_lot82_reliqats_audit.py",
    "scripts/repro_lot82_viewer.cjs",
    "scripts/repro_lot84_bloquants_securite.py",
    "scripts/repro_lot85_publication.py",
]


@pytest.mark.parametrize("repro", _REPROS_COMMITES)
def test_repros_cites_presentes(repro: str) -> None:
    """Les repros opérateur cités par la documentation vivent dans le dépôt
    (à l'état lot 84, quatre d'entre eux n'étaient livrés nulle part)."""
    chemin = RACINE / repro
    assert chemin.is_file(), f"{repro} absent"
    assert chemin.stat().st_mode & 0o111, f"{repro} non exécutable"


def test_repro_lot84_vert_sur_etat_courant() -> None:
    """Le repro lot 84 committé s'exécute et confirme 0/5 défaut sur l'état
    lot 85 (les cinq bloquants restent corrigés)."""
    proc = _run([sys.executable, "scripts/repro_lot84_bloquants_securite.py", str(RACINE)], RACINE)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "0/5" in proc.stdout


def test_repro_lot85_vert_sur_etat_courant() -> None:
    """Le repro lot 85 confirme 0/3 défaut sur l'état livré."""
    proc = _run([sys.executable, "scripts/repro_lot85_publication.py", str(RACINE)], RACINE)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "0/3" in proc.stdout


def test_garde_tout_script_cite_existe() -> None:
    """Garde anti-récidive (PKG-02) : chaque `scripts/<fichier>` cité par la
    documentation existe réellement dans l'arbre. Placeholders (« scripts/... »)
    exclus ; la liste ne doit pas être vide (garde sur la garde)."""
    import re

    motif = re.compile(r"scripts/[A-Za-z0-9_][A-Za-z0-9_.\-]*")
    cites: set[str] = set()
    for doc in (
        "README.md",
        "GUIDE_COMPLET.md",
        "LOTS.md",
        "AGENTS.md",
        "GUIDE_EXPLOITATION.md",
        "SECURITE_ADVERSARIALE.md",
    ):
        texte = (RACINE / doc).read_text("utf-8")
        cites.update(motif.findall(texte))
    assert cites, "aucune référence scripts/ trouvée : la garde ne garantirait rien"
    manquants = sorted(
        cite
        for cite in cites
        if "..." not in cite[len("scripts/") :] and not (RACINE / cite).is_file()
    )
    assert manquants == [], f"scripts cités mais absents : {manquants}"


# --------------------------------------------------------------------- ROB-01


def test_run_permission_error_renvoie_126(monkeypatch: pytest.MonkeyPatch) -> None:
    """PermissionError (commande présente, non exécutable) → CmdResult 126,
    pas de traceback — c'est l'échec qui faisait planter 3 tests de l'audit
    externe sur l'état lot 84."""
    from opencode_pipeline import git_ops

    def lève_permission(*args: object, **kwargs: object) -> None:
        raise PermissionError("[Errno 13] Permission denied: '/usr/bin/opencode'")

    monkeypatch.setattr(git_ops, "run_in_process_group", lève_permission)
    resultat = git_ops.run(["opencode", "--version"], cwd=RACINE)
    assert resultat.exit_code == 126
    assert not resultat.ok
    assert "Permission denied" in resultat.stderr


def test_run_file_not_found_renvoie_127_rappel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rappel : commande introuvable → 127 (comportement historique maintenu)."""
    from opencode_pipeline import git_ops

    def lève_absent(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("[Errno 2] No such file or directory: 'opencode'")

    monkeypatch.setattr(git_ops, "run_in_process_group", lève_absent)
    resultat = git_ops.run(["opencode", "--version"], cwd=RACINE)
    assert resultat.exit_code == 127
    assert not resultat.ok


def test_run_commande_reellement_non_executable(tmp_path: Path) -> None:
    """Sur un vrai système de fichiers : binaire présent, sans droit x → 126
    (PermissionError réelle levée par Popen, pas un simulateur)."""
    binaire = tmp_path / "sans-droit-x"
    binaire.write_bytes(b"#!/bin/sh\nexit 0\n")
    binaire.chmod(0o644)
    from opencode_pipeline import git_ops

    if shutil.which("git") is None:  # improbable : la suite en dépend déjà
        pytest.skip("git absent")
    resultat = git_ops.run([str(binaire)], cwd=tmp_path)
    assert resultat.exit_code == 126
    assert not resultat.ok


# --------------------------------------------------------------------- DOC


def test_guide_exploitation_present_et_exact() -> None:
    """GUIDE_EXPLOITATION.md cite des variables réelles de .env.example et
    documente la publication."""
    guide = (RACINE / "GUIDE_EXPLOITATION.md").read_text("utf-8")
    env_example = (RACINE / ".env.example").read_text("utf-8")
    for variable in (
        "GITLAB_TOKEN",
        "GITLAB_URL",
        "ALLOWED_AUTHORS",
        "DATA_DIR",
        "SECURITY_PROFILE",
        "PIPELINE_CGROUP_REQUIRED",
        "CGROUP_DELEGUE",
        "LOG_VIEWER_PUBLISH_PORT",
    ):
        assert variable in guide, f"{variable} non documentée dans le guide"
        assert variable in env_example, f"{variable} citée par le guide mais absente de .env.example"
    for section in ("Installation", "Profil de production", "Dépannage", "Publier une version"):
        assert section in guide, f"section « {section} » absente du guide"


def test_pyproject_ne_derange_pas_l_outillage() -> None:
    """pytest.ini, ruff.toml et mypy.ini restent en place et prioritaires :
    le pyproject ne porte aucune section [tool.*] (commentaire pyproject)."""
    for nom in ("pytest.ini", "ruff.toml", "mypy.ini"):
        assert (RACINE / nom).is_file(), f"{nom} a disparu"
    donnees = tomllib.loads((RACINE / "pyproject.toml").read_text("utf-8"))
    assert "tool" not in donnees

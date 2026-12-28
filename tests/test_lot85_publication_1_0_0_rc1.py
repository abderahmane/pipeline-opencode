"""Lot 85 — préparation de la publication 1.0.0-rc.1 (l'audit externe de l'état
lot 84 ne relevait aucun défaut bloquant de code, mais trois manques de mise en
publication, corrigés ici et reproduits par scripts/repro_lot85_publication.py).

Lot 99 : garde adaptée à la promotion 1.0.0. Depuis 1.1.0, la version
courante provient de pyproject.toml ; le CHANGELOG et VERSION doivent rester
cohérents. Le nom du fichier reste celui du lot qui a écrit la garde.

1. PKG-01 — source unique de version : pyproject.toml ([project].version),
   CHANGELOG.md cohérent (première entrée = version), recettes make version /
   version-check exécutables (garde make -n : chaque recette reste parseable —
   l'atelier de travail s'était retrouvé indenté par espaces, make refusait
   toute recette ; les livrables étaient déjà tabulés), tag
   git historique annoté conservé ; le nouveau tag, s'il existe déjà, doit
   être annoté et contenir les métadonnées cohérentes de la publication.
   Le commit candidat est vérifié avant création du nouveau tag.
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

import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parent.parent
VERSION = tomllib.loads((RACINE / "pyproject.toml").read_text("utf-8"))["project"]["version"]

# --------------------------------------------------------------------- PKG-01


def test_pyproject_source_unique_de_version() -> None:
    """pyproject.toml déclare une version stable SemVer (source unique)."""
    assert (RACINE / "pyproject.toml").is_file()
    donnees = tomllib.loads((RACINE / "pyproject.toml").read_text("utf-8"))
    projet = donnees["project"]
    assert re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", projet["version"])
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
    """Garder le tag historique ; contrôler le nouveau dès sa publication."""
    if not (RACINE / ".git").exists():
        pytest.skip("arbre sans .git : les tags vivent dans le dépôt de développement")

    historique = _run(["git", "cat-file", "-t", "refs/tags/v1.0.0"], RACINE)
    assert historique.returncode == 0, historique.stderr
    assert historique.stdout.strip() == "tag"

    _check_current_release_tag(RACINE, VERSION)


def _check_current_release_tag(repo: Path, current: str) -> bool:
    """Sans tag : candidat. Avec tag : métadonnées exactes et objet annoté."""
    ref = f"refs/tags/v{current}"
    present = _run(["git", "tag", "-l", f"v{current}"], repo)
    assert present.returncode == 0, present.stderr
    if not present.stdout.strip():
        return False

    detail = _run(["git", "cat-file", "-t", ref], repo)
    assert detail.returncode == 0, detail.stderr
    assert detail.stdout.strip() == "tag"
    version = _run(["git", "show", f"{ref}^{{commit}}:VERSION"], repo)
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip() == current
    config = _run(["git", "show", f"{ref}^{{commit}}:pyproject.toml"], repo)
    assert config.returncode == 0, config.stderr
    assert tomllib.loads(config.stdout)["project"]["version"] == current
    changelog = _run(["git", "show", f"{ref}^{{commit}}:CHANGELOG.md"], repo)
    assert changelog.returncode == 0, changelog.stderr
    entries = [line for line in changelog.stdout.splitlines() if line.startswith("## [")]
    assert entries and entries[0].startswith(f"## [{current}]")
    return True


def test_release_tag_candidate_and_published(tmp_path: Path) -> None:
    """Dépôt jetable : candidat sans tag, tag léger refusé, tag annoté vérifié."""
    current = "9.8.7"  # Donnée de test, indépendante du numéro de release réel.

    def git(*args: str) -> None:
        result = _run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                       "-c", "commit.gpgsign=false", "-c", "tag.gpgSign=false", *args], tmp_path)
        assert result.returncode == 0, result.stderr

    git("init", "-q")
    (tmp_path / "VERSION").write_text(current + "\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{current}"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(f"## [{current}] - 2000-01-01\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "candidate")
    assert not _check_current_release_tag(tmp_path, current)
    git("tag", f"v{current}")
    with pytest.raises(AssertionError):
        _check_current_release_tag(tmp_path, current)
    git("tag", "-d", f"v{current}")
    git("tag", "-a", f"v{current}", "-m", "release")
    assert _check_current_release_tag(tmp_path, current)
    git("tag", "-d", f"v{current}")
    (tmp_path / "VERSION").write_text("0.0.1\n", encoding="utf-8")
    git("add", "VERSION")
    git("commit", "-qm", "wrong metadata")
    git("tag", "-a", f"v{current}", "-m", "bad release")
    with pytest.raises(AssertionError):
        _check_current_release_tag(tmp_path, current)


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

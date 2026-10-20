"""Lot 95 : le .gitignore que opencode maintient dans son répertoire de config doit
exister dans l'image — sans lui, le conteneur durci tue opencode au premier appel.

Constat réel (make smoke : --read-only + tmpfs /home/node) : les deux sondes de
permissions échouent « non vérifiable — `opencode debug config` a échoué (code 1)
— stderr : Error: Unexpected error / Unknown: FileSystem.writeFile
(/opt/ecc/opencode/.gitignore) ». Mécanisme (opencode 1.18.34,
packages/opencode/src/config/config.ts, confirmé par repro avec le binaire réel) :
Config.ensureGitignore(dir) écrit « node_modules / package.json / package-lock.json
/ bun.lock / .gitignore » dans chaque répertoire de config — dont $OPENCODE_CONFIG_DIR
— SI le fichier est ABSENT ; l'appel est `ensureGitignore(dir).pipe(Effect.orDie)` et
seule l'erreur « PermissionDenied » est avalée : au build (dossier root sur FS
inscriptible) l'écriture échoue EACCES, avalée — build vert ; au runtime durci
(--read-only, make smoke, job CI, compose agent) elle échoue EROFS, FATALE — opencode
meurt. Correctifs : l'image crée le fichier que opencode veut maintenir (il ne
réécrit JAMAIS un .gitignore existant : plus aucune écriture n'est tentée, quel que
soit le système de fichiers) et le smoke test échoue fermé si un volume hôte monté
sur /opt/ecc/opencode masque ce fichier.

Les tests n'appellent JAMAIS le vrai opencode : la logique ensureGitignore est
répliquée FIDÈLEMENT (source citée ci-dessus) et exécutée pour de vrai sur un
répertoire de config réel — sans .gitignore sur un dossier non inscriptible elle
survit (EACCES avalé : pourquoi le build passait), sur un FS read-only simulé elle
meurt (le constat du user), avec le .gitignore fourni par l'image elle ne tente
AUCUNE écriture. La ligne printf du Dockerfile est rejouée telle quelle.
"""
from __future__ import annotations

import errno
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# Contenu canonique écrit par opencode 1.18.34 dans un répertoire de config quand
# <dir>/.gitignore est absent (constaté au repro avec le binaire réel : 63 octets,
# sans saut de ligne final — join("\n") des cinq entrées de ensureGitignore).
GITIGNORE_OPENCODE = "node_modules\npackage.json\npackage-lock.json\nbun.lock\n.gitignore"

PRINTF = "printf 'node_modules\\npackage.json\\npackage-lock.json\\nbun.lock\\n.gitignore' > \"$OPENCODE_CONFIG_DIR/.gitignore\""


def _dockerfile() -> str:
    return (REPO / "Dockerfile").read_text(encoding="utf-8")


def _ensure_gitignore_opencode(dir_path: Path, ecrire) -> str:
    """Réplique fidèle de Config.ensureGitignore (opencode 1.18.34,
    packages/opencode/src/config/config.ts) :

        ensureDir(dir) ; si <dir>/.gitignore est ABSENT, l'écrire — les erreurs
        « PermissionDenied » (EACCES, EPERM) sont avalées, toute autre propage
        (l'appelant enchaîne `.pipe(Effect.orDie)` : erreur propagée = mort).

    `ecrire` est la primitive d'écriture du système de fichiers vu par opencode :
    Path.write_text réel (cas build) ou écriture refusée par le montage (cas durci).
    Retourne "present" (aucune écriture tentée) ou "written" (fichier créé)."""
    gitignore = dir_path / ".gitignore"
    if gitignore.exists():
        return "present"
    try:
        ecrire(gitignore)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return "written"  # avalé comme PermissionDenied — opencode survit
        raise  # EROFS et tout le reste : propage vers Effect.orDie — opencode meurt
    return "written"


def _ecrire_erofs(_cible: Path) -> None:
    """Primitive d'écriture du conteneur durci : TOUTE écriture vers le montage
    échoue EROFS (simulation assumée de --read-only / volume :ro — un FS réellement
    read-only ne peut pas être monté sans privilèges). Le compteur d'appels des
    tests prouve que le fix supprime la TENTATIVE, pas sa réussite."""
    raise OSError(errno.EROFS, "Read-only file system")


def _rejouer_printf_dockerfile(cible_dir: Path, tmp_path: Path) -> None:
    """Extrait la ligne printf du Dockerfile et l'exécute pour de vrai (sh),
    $OPENCODE_CONFIG_DIR pointant vers le répertoire de config simulé — même
    démarche que le repro 92 pour le bloc RUN : ce qui est testé est la ligne
    réelle de l'image, pas une copie."""
    ligne = next((x for x in _dockerfile().splitlines() if PRINTF in x and not x.lstrip().startswith("#")), None)
    assert ligne is not None, "Dockerfile : la ligne printf du .gitignore (lot 95) a disparu"
    cmd = ligne.strip()
    if cmd.startswith("&& "):
        cmd = cmd[3:]  # rejouée seule : l'enchaînement && du RUN n'a pas de sens isolé
    cmd = cmd.replace('"$OPENCODE_CONFIG_DIR/.gitignore"', f'"{cible_dir}/.gitignore"')
    subprocess.run(["sh", "-c", cmd], check=True, capture_output=True, cwd=tmp_path)


# --- Le Dockerfile crée le .gitignore que opencode veut maintenir -------------------------


def test_dockerfile_cree_le_gitignore_attendu_par_opencode():
    """La création existe, au contenu canonique, en root (durcissement) et HORS du
    if ECC_VERSION : une image sans ECC garde un OPENCODE_CONFIG_DIR (mkdir) que
    opencode charge quand même — le fichier est requis dans les deux cas."""
    lignes = _dockerfile().splitlines()
    ligne_printf = next(i for i, x in enumerate(lignes) if PRINTF in x and not x.lstrip().startswith("#"))
    ligne_ecc = next(i for i, x in enumerate(lignes) if "ecc-install --target opencode" in x)
    ligne_user = next(i for i, x in enumerate(lignes) if x.startswith("USER node"))  # instruction, pas commentaire
    assert ligne_ecc < ligne_printf, "le .gitignore doit être créé APRÈS le déploiement ECC (ecc-install peut réécrire le dossier)"
    assert ligne_printf < ligne_user, "la création doit rester en USER root : l'agent ne doit pas pouvoir altérer ce fichier"
    d = _dockerfile()
    assert PRINTF in d, "la ligne printf du .gitignore (lot 95) est absente du Dockerfile"
    assert "    fi \\\n" + " && printf" in d, \
        "le printf doit suivre le fi (toujours exécuté, y compris image sans ECC)"


def test_contenu_canonique_gitignore():
    """Le contenu pose la garde exacte : les cinq entrées de ensureGitignore dans
    l'ordre du code source, sans saut final (63 octets, mesuré au repro)."""
    assert len(GITIGNORE_OPENCODE.encode()) == 63
    assert GITIGNORE_OPENCODE == "\n".join(
        ["node_modules", "package.json", "package-lock.json", "bun.lock", ".gitignore"])


# --- Le mécanisme opencode, répliqué et exécuté pour de vrai ------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root contourne chmod 555 : test sans objet (lancer en utilisateur normal)")
def test_replique_absorbe_eaccs_comme_au_build(tmp_path: Path):
    """CAS BUILD : dossier root-like non inscriptible, sans .gitignore. L'écriture
    échoue EACCES — avalée (PermissionDenied) : opencode survit. C'est pourquoi le
    build a toujours été vert alors que le fichier manquait."""
    cfg_dir = tmp_path / "ecc-opencode"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")  # déployé AVANT : ecc-install tourne en root
    cfg_dir.chmod(cfg_dir.stat().st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)

    def ecrire(cible: Path) -> None:  # écriture RÉELLE : échoue sur le dossier 555
        cible.write_text(GITIGNORE_OPENCODE, encoding="utf-8")

    assert _ensure_gitignore_opencode(cfg_dir, ecrire) == "written"
    assert not (cfg_dir / ".gitignore").exists(), "sur FS inscriptible + dossier root, l'écriture est REFUSÉE, pas silencieuse"


def test_replique_meurt_en_read_only_sans_gitignore(tmp_path: Path):
    """CAS RUNTIME DURCI (constat du user) : FS read-only, .gitignore absent —
    l'écriture échoue EROFS : non avalée, l'erreur propage (Effect.orDie) et
    opencode meurt de « Unknown: FileSystem.writeFile (/opt/ecc/opencode/.gitignore) »."""
    cfg_dir = tmp_path / "ecc-opencode"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")
    with pytest.raises(OSError) as excinfo:
        _ensure_gitignore_opencode(cfg_dir, _ecrire_erofs)
    assert excinfo.value.errno == errno.EROFS
    # Rendu côté opencode réel (constat du user) : « Error: Unexpected error
    # / Unknown: FileSystem.writeFile (/opt/ecc/opencode/.gitignore) », code 1.


def test_gitignore_de_l_image_supprime_la_tentative(tmp_path: Path):
    """CAS APRÈS FIX : le printf du Dockerfile est rejoué pour de vrai — le fichier
    existe, la réplique ne tente AUCUNE écriture (compteur à 0) : le conteneur durci
    ne peut plus tuer opencode, quel que soit le système de fichiers."""
    cfg_dir = tmp_path / "ecc-opencode"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")
    _rejouer_printf_dockerfile(cfg_dir, tmp_path)
    assert (cfg_dir / ".gitignore").read_text(encoding="utf-8") == GITIGNORE_OPENCODE

    appels = {"n": 0}

    def ecrire_espion(_cible: Path) -> None:
        appels["n"] += 1
        _ecrire_erofs(_cible)

    assert _ensure_gitignore_opencode(cfg_dir, ecrire_espion) == "present"
    assert appels["n"] == 0, "opencode ne réécrit JAMAIS un .gitignore existant : aucune écriture ne doit être tentée"


# --- Le smoke test ferme le cas volume hôte ----------------------------------------------


@pytest.fixture()
def fumee_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Conteneur durci simulé : faux opencode en tête de PATH (les checks outils et
    les sondes s'exécutent sans réseau ni vrai binaire), OPENCODE_CONFIG_DIR
    paramétrable. Le VRAI smoke_test.main est appelé."""
    faux = tmp_path / "opencode"  # nom EXACT : résolution via PATH
    faux.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    faux.chmod(faux.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return tmp_path


def _main_smoke(capsys: pytest.CaptureFixture[str]) -> str:
    import smoke_test

    smoke_test.main([])
    return capsys.readouterr().out


def test_smoke_echec_ferme_config_ecc_sans_gitignore(fumee_smoke: Path, monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str]):
    """Un volume hôte monté sur /opt/ecc/opencode masque l'image : s'il n'a pas le
    .gitignore, le run réel mourrait cryptiquement — le smoke l'échoue fermé."""
    cfg_dir = fumee_smoke / "ecc"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(cfg_dir))
    sortie = _main_smoke(capsys)
    assert "❌ config ECC : .gitignore attendu par opencode présent (conteneur durci)" in sortie


def test_smoke_vert_avec_gitignore(fumee_smoke: Path, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]):
    cfg_dir = fumee_smoke / "ecc"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")
    _rejouer_printf_dockerfile(cfg_dir, fumee_smoke)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(cfg_dir))
    sortie = _main_smoke(capsys)
    assert "✅ config ECC : .gitignore attendu par opencode présent (conteneur durci)" in sortie


def test_smoke_silencieux_sans_config_ecc_ni_dir(fumee_smoke: Path, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]):
    """Image sans ECC (dossier vide) et hors image : pas de check — la garde ne
    doit pas jouer sur un répertoire qui ne porte pas de config ECC."""
    cfg_dir = fumee_smoke / "ecc-vide"
    cfg_dir.mkdir()  # sans opencode.json : pas une config ECC
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(cfg_dir))
    assert "config ECC : .gitignore" not in _main_smoke(capsys)

    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    assert "config ECC : .gitignore" not in _main_smoke(capsys)

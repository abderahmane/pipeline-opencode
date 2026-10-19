"""Lot 92 : le téléchargement de gitleaks survit aux pannes réseau du builder.

Constat réel (build de l'image durcie, étape 9/17) : « wget: bad address
'github.com' » à ~5 s — le DNS du builder n'a pas résolu github.com et le bloc
d'origine mourait à la PREMIÈRE tentative de wget, silencieux (-q), sans
réessai ni piste d'action : un build de ~15 min jeté pour un aléa transitoire
(le build précédent avait franchi cette même étape). Le téléchargement vit
désormais dans docker/install_gitleaks.sh : réessais bornés espacés d'une
attente croissante, diagnostic complet (tentatives, piste DNS, échappatoire
GITLEAKS_VERSION=), échec fermé, garde sha256 de la release officielle
inchangée.

Les tests n'appellent JAMAIS github.com : un faux `wget` placé en tête de PATH
piloté par compteur d'appels sur fichier simule la panne (par nombre d'appels
via FAUX_ECHECS, ou par corruption via FAUX_CORROMPU) et fournit une archive
factice dont la somme sha256 est calculée puis injectée dans
GITLEAKS_SHA256_AMD64 — le script la vérifie pour de vrai, exactement comme en
build réel.
"""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

RACINE = Path(__file__).resolve().parent.parent
SCRIPT = RACINE / "docker" / "install_gitleaks.sh"

FAUX_WGET = "\n".join([
    "#!/usr/bin/env python3",
    "import os, shutil, sys",
    'compteur = os.environ["FAUX_COMPTEUR"]',
    'n = int(open(compteur).read() or "0") + 1',
    'open(compteur, "w").write(str(n))',
    'if n <= int(os.environ.get("FAUX_ECHECS", "0")):',
    '    sys.stderr.write("wget: bad address \'github.com\'\\n")',
    "    sys.exit(4)",
    'cible = sys.argv[sys.argv.index("-O") + 1]',
    'if os.environ.get("FAUX_CORROMPU"):',
    '    open(cible, "w").write("ceci n\'est pas une archive tar")',
    "    sys.exit(0)",
    'shutil.copyfile(os.environ["FAUX_ARCHIVE"], cible)',
])


@pytest.fixture()
def environnement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Archive factice (somme sha256 réelle), faux wget en tête de PATH, env complet."""
    assert SCRIPT.is_file(), f"script absent : {SCRIPT}"
    dest = tmp_path / "dest"
    dest.mkdir()

    binaire = tmp_path / "gitleaks"
    binaire.write_text("#!/bin/sh\necho 'gitleaks 8.30.1-factice'\n", encoding="utf-8")
    binaire.chmod(binaire.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    # Sous-dossier « amont » : l'archive ne doit PAS vivre dans TMPDIR — le script y
    # écrit l'archive téléchargée sous le même nom, et shutil.copyfile refuserait
    # de copier un fichier sur lui-même (SameFileError).
    amont = tmp_path / "amont"
    amont.mkdir()
    archive = amont / "gitleaks_8.30.1_linux_x64.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(binaire, arcname="gitleaks")
    somme = hashlib.sha256(archive.read_bytes()).hexdigest()

    repertoire = tmp_path / "bin"
    repertoire.mkdir()
    wget = repertoire / "wget"
    wget.write_text(FAUX_WGET, encoding="utf-8")
    wget.chmod(wget.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    compteur = tmp_path / "appels"
    compteur.write_text("0", encoding="utf-8")

    monkeypatch.setenv("PATH", str(repertoire) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAUX_COMPTEUR", str(compteur))
    monkeypatch.setenv("FAUX_ARCHIVE", str(archive))
    monkeypatch.setenv("GITLEAKS_VERSION", "8.30.1")
    monkeypatch.setenv("TARGETARCH", "amd64")
    monkeypatch.setenv("GITLEAKS_SHA256_AMD64", somme)
    monkeypatch.setenv("GITLEAKS_TENTATIVES", "3")
    monkeypatch.setenv("GITLEAKS_PAUSE", "0")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    return SimpleNamespace(dest=dest, compteur=compteur, tmp=tmp_path)


def _executer(env: SimpleNamespace, **surcharges: str) -> subprocess.CompletedProcess[str]:
    variables = {**os.environ, **surcharges}
    return subprocess.run(
        ["sh", str(SCRIPT), str(env.dest)],
        env=variables, capture_output=True, text=True, timeout=120, check=False,
    )


def _appels(env: SimpleNamespace) -> int:
    return int(env.compteur.read_text(encoding="utf-8") or "0")


def test_reseau_retabli_apres_un_echec(environnement, monkeypatch):
    """Le cas du build réel : tentative 1 morte sur le DNS, réseau revenu ensuite
    → le script réessaie et installe au lieu de tuer le build."""
    monkeypatch.setenv("FAUX_ECHECS", "1")
    proc = _executer(environnement)
    assert proc.returncode == 0, proc.stderr
    assert _appels(environnement) == 2          # tentative 1 en échec, tentative 2 réussie
    assert "tentative 1/3" in proc.stdout
    assert "tentative 2/3" in proc.stdout
    installe = environnement.dest / "gitleaks"
    assert installe.is_file()
    assert "8.30.1-factice" in subprocess.run([str(installe)], capture_output=True,
                                              text=True, check=False).stdout


def test_panne_persistante_echec_ferme_avec_diagnostic(environnement, monkeypatch):
    """Panne qui persiste : réessais BORNÉS puis échec fermé, avec les pistes
    d'action (tentatives, DNS, échappatoire) — pas un mort silencieuse."""
    monkeypatch.setenv("FAUX_ECHECS", "99")
    proc = _executer(environnement)
    assert proc.returncode == 1
    assert _appels(environnement) == 3          # GITLEAKS_TENTATIVES=3, pas une boucle infinie
    assert "tentative 3/3" in proc.stderr
    assert "après 3 tentatives" in proc.stderr
    assert "bad address" in proc.stderr         # la piste DNS est nommée
    assert "GITLEAKS_VERSION=" in proc.stderr   # l'échappatoire est rappelée
    assert not (environnement.dest / "gitleaks").exists()


def test_archive_corrompue_refusee_somme_invalide(environnement, monkeypatch):
    """Garde d'intégrité inchangée (lot 15) : une archive dont la somme ne
    correspond pas n'est jamais extraite — échec fermé."""
    monkeypatch.setenv("FAUX_CORROMPU", "1")
    proc = _executer(environnement)
    assert proc.returncode == 1
    assert _appels(environnement) == 1          # une somme invalide n'est pas un aléa transitoire
    assert "sha256" in proc.stderr
    assert not (environnement.dest / "gitleaks").exists()


def test_version_vide_saut_explicite(environnement, monkeypatch):
    """Échappatoire préservée : GITLEAKS_VERSION vide ne télécharge rien et
    l'explique au lieu de rester muet."""
    proc = _executer(environnement, GITLEAKS_VERSION="")
    assert proc.returncode == 0
    assert _appels(environnement) == 0
    assert "sautée" in proc.stderr
    assert not (environnement.dest / "gitleaks").exists()


def test_architecture_non_geree(environnement, monkeypatch):
    proc = _executer(environnement, TARGETARCH="s390x")
    assert proc.returncode == 1
    assert _appels(environnement) == 0
    assert "architecture non gérée" in proc.stderr


def test_dockerfile_delegue_au_script_et_garde_sha256():
    """Le Dockerfile délègue au script (plus aucun wget inline) et la garde
    sha256 du lot 15 vit dans le script — adaptation assumée de l'assertion
    lot 15, qui vérifiait « sha256sum -c » dans le Dockerfile."""
    dockerfile = RACINE / "Dockerfile"
    if not dockerfile.is_file():  # image de test : le Dockerfile y est copié, garde par sûreté
        return
    texte = dockerfile.read_text("utf-8")
    assert "COPY docker/install_gitleaks.sh" in texte
    assert "RUN sh /tmp/install_gitleaks.sh" in texte
    assert "ARG GITLEAKS_VERSION=" in texte
    # plus aucun téléchargement inline : ni appel wget, ni URL de release dans le Dockerfile
    assert "wget -q" not in texte
    assert "github.com/gitleaks/releases" not in texte
    script = SCRIPT.read_text("utf-8")
    assert "sha256sum -c" in script             # la garde reste effective
    assert "GITLEAKS_TENTATIVES:-4" in script   # réessais bornés par défaut

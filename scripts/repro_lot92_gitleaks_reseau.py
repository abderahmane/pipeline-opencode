#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 92, téléchargement de gitleaks résilient) — état lot 91.

Constat réel : le build de l'image durcie a échoué à l'étape 9/17 —
« wget: bad address 'github.com' » à ~5 s : le DNS du builder n'a pas résolu
github.com et le bloc d'origine mourait à la PREMIÈRE tentative de wget
(`-q`, une seule tentative, aucune piste d'action). Le build précédent avait
franchi cette même étape : la panne était transitoire, le build de ~15 min a
été jeté pour rien. Même famille que le lot 91 : un aléa d'infrastructure ne
doit pas condamner un build ; un échec réel, lui, doit être fermé ET expliqué.

Prouve les 3 manques de l'état lot 91 :
  1. REESSAI — le bloc d'origine rend son verdict à la première tentative de
     wget : un aléa d'UN appel (réseau revenu juste après) tue le build, alors
     que le script du lot 92 réessaie et installe.
  2. DIAG — l'échec du bloc d'origine n'apporte aucune piste d'action : ni le
     nombre de tentatives, ni la piste DNS, ni l'échappatoire
     GITLEAKS_VERSION= ; le script du lot 92 trace chaque tentative et explique
     l'échec final.
  3. FENETRE — une panne TEMPORAIRE de quelques secondes est mortelle pour le
     bloc d'origine (fenêtre de tolérance nulle : une tentative à t=0) ; le
     script du lot 92, avec ses attentes croissantes, franchit une fenêtre de
     plusieurs secondes.

Méthode : le bloc AVANT est extrait du Dockerfile de la racine sondée (celui
de l'état lot 91, un RUN multi-lignes de « RUN if [ -n "$GITLEAKS_VERSION" ] »
au « fi » terminal) puis exécuté pour de vrai avec un faux wget — les constats
sont mesurés sur les codes de retour, les compteurs d'appels et les sorties,
pas devinés. Le faux wget ne dort pas : une panne temporelle de 4 s est
simulée par horloge monotone, et les attentes du script (3 s, 6 s) la font
franchir en ~9 s réels — le rapport de force du build réel sans en payer la
durée complète. Aucun appel réseau, aucun besoin de root (le bloc AVANT meurt
toujours au wget, jamais à l'extraction).

Exécution : python3 scripts/repro_lot92_gitleaks_reseau.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.
"""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

# Le script « nouveau » est celui livré À CÔTÉ du repro (même arbre que lui) : lancé
# sur l'état AVANT (prev), la racine sondée ne contient pas encore docker/install_gitleaks.sh.
SCRIPT = Path(__file__).resolve().parent.parent / "docker" / "install_gitleaks.sh"

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


# --- faux wget (panne par nombre d'appels ou par fenêtre temporelle) -----------

FAUX_WGET = "\n".join([
    "#!/usr/bin/env python3",
    "import os, shutil, sys, time",
    'compteur = os.environ["FAUX_COMPTEUR"]',
    'n = int(open(compteur).read() or "0") + 1',
    'open(compteur, "w").write(str(n))',
    't0_chemin = compteur + ".t0"',
    "if n == 1:",
    '    open(t0_chemin, "w").write(str(time.monotonic()))',
    "t0 = float(open(t0_chemin).read())",
    'fenetre = float(os.environ.get("FAUX_FENETRE", "0"))',
    'echecs = int(os.environ.get("FAUX_ECHECS", "0"))',
    "if n <= echecs or (time.monotonic() - t0) < fenetre:",
    '    sys.stderr.write("wget: bad address \'github.com\'\\n")',
    "    sys.exit(4)",
    'cible = sys.argv[sys.argv.index("-O") + 1]',
    'shutil.copyfile(os.environ["FAUX_ARCHIVE"], cible)',
])


# --- extraction du bloc gitleaks du Dockerfile de l'état sondé -----------------

def _bloc_ancien(racine: Path) -> str | None:
    """Le RUN multi-lignes du téléchargement gitleaks, joint en un script sh."""
    dockerfile = racine / "Dockerfile"
    if not dockerfile.is_file():
        return None
    lignes = dockerfile.read_text(encoding="utf-8").splitlines()
    debut = next((i for i, ligne in enumerate(lignes)
                  if ligne.startswith('RUN if [ -n "$GITLEAKS_VERSION" ]; then')), None)
    if debut is None:
        return None
    morceaux: list[str] = []
    for ligne in lignes[debut:]:
        morceaux.append(ligne[4:] if ligne.startswith("RUN ") else ligne)
        if not ligne.rstrip().endswith("\\"):
            break
    return " ".join(m.strip() for m in morceaux).replace(" \\ ", " ").strip()


# --- outillage commun -----------------------------------------------------------

def _fabrique_archive(dossier: Path) -> tuple[Path, str]:
    """Archive tar.gz factice contenant un exécutable gitleaks ; (chemin, sha256).

    L'archive est posée dans un sous-dossier « amont » : le script écrit l'archive
    téléchargée dans TMPDIR sous le même nom — un même chemin ferait échouer la
    copie du faux wget (SameFileError)."""
    amont = dossier / "amont"
    amont.mkdir(parents=True, exist_ok=True)
    binaire = amont / "gitleaks"
    binaire.write_text("#!/bin/sh\necho 'gitleaks 8.30.1-factice'\n", encoding="utf-8")
    binaire.chmod(binaire.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    archive = amont / "gitleaks_8.30.1_linux_x64.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(binaire, arcname="gitleaks")
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def _environnement(dossier: Path, archive: Path, somme: str, **surcharges: str) -> dict[str, str]:
    bin_dir = dossier / "bin"
    bin_dir.mkdir(exist_ok=True)
    wget = bin_dir / "wget"
    wget.write_text(FAUX_WGET, encoding="utf-8")
    wget.chmod(wget.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    compteur = dossier / "appels"
    compteur.write_text("0", encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "FAUX_COMPTEUR": str(compteur),
        "FAUX_ARCHIVE": str(archive),
        "GITLEAKS_VERSION": "8.30.1",
        "TARGETARCH": "amd64",
        "GITLEAKS_SHA256_AMD64": somme,
        "GITLEAKS_TENTATIVES": "4",
        "TMPDIR": str(dossier),
    }
    env.update(surcharges)
    return env


def _appels(env: dict[str, str]) -> int:
    return int(Path(env["FAUX_COMPTEUR"]).read_text(encoding="utf-8") or "0")


def _reinitialiser_compteur(env: dict[str, str]) -> None:
    """Compteur remis à zéro entre l'exécution ancienne et la nouvelle : chaque
    côté est mesuré pour son propre compte, jamais additionnés."""
    Path(env["FAUX_COMPTEUR"]).write_text("0", encoding="utf-8")


def _nouveau_script(env: dict[str, str], dest: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", str(SCRIPT), str(dest)],
                          env=env, capture_output=True, text=True, timeout=300, check=False)


def _ancien_bloc(env: dict[str, str], bloc: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", "-c", bloc],
                          env=env, capture_output=True, text=True, timeout=300, check=False)


# ---------------------------------------------------------------- 1. REESSAI
def repro_reessai(bloc: str | None, dossier: Path) -> None:
    """Première tentative en échec, réseau revenu ensuite : verdict immédiat."""
    if bloc is None:
        constat("REESSAI", False, "bloc inline absent du Dockerfile — téléchargement délégué au script (lot 92)")
        return
    archive, somme = _fabrique_archive(dossier / "c1")
    env = _environnement(dossier / "c1", archive, somme, GITLEAKS_TENTATIVES="3",
                         GITLEAKS_PAUSE="0", FAUX_ECHECS="1")
    ancien = _ancien_bloc(env, bloc)
    appels_ancien = _appels(env)
    _reinitialiser_compteur(env)
    nouveau = _nouveau_script(env, dossier / "c1" / "dest")
    if ancien.returncode != 0 and appels_ancien == 1 and nouveau.returncode == 0 \
            and _appels(env) == 2 and (dossier / "c1" / "dest" / "gitleaks").is_file():
        constat(
            "REESSAI",
            True,
            f"bloc d'origine mort à la première tentative de wget (rc={ancien.returncode}, "
            "1 appel) alors que le réseau revenait juste après — le script du lot 92 "
            f"réessaie et installe (rc={nouveau.returncode}, 2 appels)",
        )
    elif ancien.returncode != 0 and nouveau.returncode == 0:
        constat(
            "REESSAI",
            False,
            "bloc d'origine en échec mais sans le profil « 1 appel puis verdict » attendu, "
            f"script du lot 92 vert (ancien rc={ancien.returncode}, nouveau rc={nouveau.returncode})",
        )
    else:
        constat("REESSAI", True, f"profil inattendu : ancien rc={ancien.returncode}, "
                                 f"nouveau rc={nouveau.returncode}, {_appels(env)} appels")


# ---------------------------------------------------------------- 2. DIAG
def repro_diagnostic(bloc: str | None, dossier: Path) -> None:
    """Panne persistante : aucune piste d'action dans l'échec d'origine."""
    if bloc is None:
        constat("DIAG", False, "bloc inline absent du Dockerfile — téléchargement délégué au script (lot 92)")
        return
    archive, somme = _fabrique_archive(dossier / "c2")
    env = _environnement(dossier / "c2", archive, somme, GITLEAKS_TENTATIVES="3",
                         GITLEAKS_PAUSE="0", FAUX_ECHECS="99")
    ancien = _ancien_bloc(env, bloc)
    nouveau = _nouveau_script(env, dossier / "c2" / "dest")
    pistes = ("tentative", "bad address", "GITLEAKS_VERSION=")
    ancien_informé = all(p in ancien.stderr for p in pistes)
    nouveau_informé = all(p in nouveau.stderr for p in pistes)
    if not ancien_informé and nouveau_informé:
        constat(
            "DIAG",
            True,
            f"échec d'origine muet (rc={ancien.returncode}, stderr : « {ancien.stderr.strip()} ») "
            "— ni tentatives, ni piste DNS, ni échappatoire ; le script du lot 92 trace chaque "
            "tentative et explique l'échec final (DNS, --build-arg GITLEAKS_VERSION=)",
        )
    elif ancien_informé and nouveau_informé:
        constat("DIAG", False, "les deux échecs portent les pistes d'action complètes")
    else:
        constat("DIAG", True, f"profil inattendu : ancien informé={ancien_informé}, "
                              f"nouveau informé={nouveau_informé}")


# ---------------------------------------------------------------- 3. FENETRE
def repro_fenetre(bloc: str | None, dossier: Path) -> None:
    """Panne TEMPORAIRE de 4 s : fenêtre de tolérance nulle contre attentes croissantes."""
    if bloc is None:
        constat("FENETRE", False, "bloc inline absent du Dockerfile — téléchargement délégué au script (lot 92)")
        return
    archive, somme = _fabrique_archive(dossier / "c3")
    env = _environnement(dossier / "c3", archive, somme, FAUX_FENETRE="4")
    ancien = _ancien_bloc(env, bloc)
    _reinitialiser_compteur(env)
    nouveau = _nouveau_script(env, dossier / "c3" / "dest")
    if ancien.returncode != 0 and nouveau.returncode == 0 and (dossier / "c3" / "dest" / "gitleaks").is_file():
        constat(
            "FENETRE",
            True,
            "panne temporelle de 4 s : le bloc d'origine (une tentative à t=0, fenêtre de "
            f"tolérance nulle) meurt (rc={ancien.returncode}) ; le script du lot 92 franchit "
            f"la fenêtre avec ses attentes croissantes 3 s, 6 s… et installe (rc={nouveau.returncode}, "
            f"{_appels(env)} appels)",
        )
    elif ancien.returncode != 0 and nouveau.returncode != 0:
        constat("FENETRE", True, f"même une panne temporaire n'est pas absorbée (nouveau rc={nouveau.returncode})")
    else:
        constat("FENETRE", False, "la fenêtre de panne est franchie des deux côtés")


def main() -> int:
    print(f"Repro lot 92 sur : {RACINE}")
    bloc = _bloc_ancien(RACINE)
    if bloc is None:
        print("bloc gitleaks inline absent du Dockerfile sondé : les 3 constats passent par la délégation")
    with tempfile.TemporaryDirectory(prefix="repro-lot92-") as tmp:
        dossier = Path(tmp)
        repro_reessai(bloc, dossier)
        repro_diagnostic(bloc, dossier)
        repro_fenetre(bloc, dossier)
    total = len(DEFAUTS)
    print(f"\n{total}/3 défauts prouvés (attendu : 3/3 AVANT lot 92, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())

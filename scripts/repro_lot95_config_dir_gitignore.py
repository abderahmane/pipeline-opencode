#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 95, le .gitignore de config que opencode maintient) — état lot 94.

Constat réel (`make smoke` : docker run --read-only --cap-drop=ALL …
--tmpfs /home/node … python3 smoke_test.py) : les deux sondes de permissions
échouent « non vérifiable — `opencode debug config` a échoué (code 1) — stderr :
Error: Unexpected error / Unknown: FileSystem.writeFile
(/opt/ecc/opencode/.gitignore) ». Mécanisme (opencode 1.18.34,
packages/opencode/src/config/config.ts, confirmé par repro avec le binaire réel
npm ci du lockfile du projet) : Config.ensureGitignore(dir) écrit
« node_modules / package.json / package-lock.json / bun.lock / .gitignore » dans
chaque répertoire de config — dont $OPENCODE_CONFIG_DIR — SI le fichier est
ABSENT ; l'appel est `ensureGitignore(dir).pipe(Effect.orDie)` et seule l'erreur
« PermissionDenied » est avalée : au build (dossier root sur FS inscriptible)
l'écriture échoue EACCES, avalée — build vert ; au runtime durci (--read-only,
compose agent) elle échoue EROFS, FATALE — opencode meurt au premier appel.

Prouve les 3 manques de l'état lot 94 :
  1. GITIGNORE-DF — le Dockerfile crée $OPENCODE_CONFIG_DIR, y déploie la config
     ECC et ne crée JAMAIS le .gitignore que opencode maintient : l'image porte
     l'amorce du crash (le fichier ne peut pas naître au build : l'écriture en
     USER node est refusée — dossier root — et avalée).
  2. MORT-RO — la réplique fidèle de ensureGitignore, exécutée pour de vrai sur
     un répertoire de config réel sans .gitignore, meurt sur un FS read-only
     simulé (EROFS non avalé) : le constat exact du user, y compris le chemin.
  3. VOLUME-HOTE — le smoke test ne vérifie pas la présence de ce fichier : un
     volume hôte monté sur /opt/ecc/opencode (compose agent :
     ${OPENCODE_ECC_DIR:-~/.opencode-ecc-config} monté :ro) qui n'en a pas
     passerait le smoke puis tuerait chaque run réel d'un crash cryptique.

Exécution : python3 scripts/repro_lot95_config_dir_gitignore.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.

La réplique d'ensureGitignore ne lance jamais le vrai opencode ; l'écriture
« conteneur durci » est simulée (EROFS levé par la primitive d'écriture — un FS
réellement read-only ne se monte pas sans privilèges), ce qui est exactement ce
que fait le montage : TOUTE écriture vers le chemin échoue.
"""
from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


GITIGNORE_OPENCODE = "node_modules\npackage.json\npackage-lock.json\nbun.lock\n.gitignore"


def _replique_ensure_gitignore(dir_path: Path, ecrire) -> str:
    """Réplique fidèle de Config.ensureGitignore (opencode 1.18.34) : si
    <dir>/.gitignore est ABSENT, l'écrire — seules les erreurs PermissionDenied
    (EACCES, EPERM) sont avalées, toute autre propage (l'appelant est
    Effect.orDie : erreur propagée = mort du processus)."""
    gitignore = dir_path / ".gitignore"
    if gitignore.exists():
        return "present"
    try:
        ecrire(gitignore)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return "written"
        raise
    return "written"


def _ecrire_erofs(_cible: Path) -> None:
    """Primitive d'écriture du conteneur durci : TOUTE écriture échoue EROFS."""
    raise OSError(errno.EROFS, "Read-only file system")


def _rejouer_printf(racine: Path, cfg_dir: Path, travail: Path) -> bool:
    """Rejoue la ligne printf du Dockerfile de la racine sondée (si elle existe),
    $OPENCODE_CONFIG_DIR pointé vers le répertoire de config simulé. True si la
    ligne a été trouvée et exécutée."""
    ligne = next(
        (x for x in (racine / "Dockerfile").read_text("utf-8").splitlines()
         if "printf" in x and ".gitignore" in x and not x.lstrip().startswith("#")),
        None,
    )
    if ligne is None:
        return False
    cmd = ligne.strip()
    if cmd.startswith("&& "):
        cmd = cmd[3:]
    cmd = cmd.replace('"$OPENCODE_CONFIG_DIR/.gitignore"', f'"{cfg_dir}/.gitignore"')
    subprocess.run(["sh", "-c", cmd], check=True, capture_output=True, cwd=travail)
    return True


# ------------------------------------------------------------- GITIGNORE-DF
def repro_dockerfile() -> None:
    """Le Dockerfile ne crée pas le .gitignore que opencode maintient dans son
    répertoire de config : l'image embarque l'amorce du crash durci."""
    dockerfile = RACINE / "Dockerfile"
    if not dockerfile.is_file():
        constat("GITIGNORE-DF", True, f"{dockerfile} absent : état incomplet")
        return
    df = dockerfile.read_text("utf-8")
    cfg_dir_pose = 'ENV OPENCODE_CONFIG_DIR=' in df and 'mkdir -p "$OPENCODE_CONFIG_DIR"' in df
    printf = "printf 'node_modules\\npackage.json\\npackage-lock.json\\nbun.lock\\n.gitignore'" in df
    if cfg_dir_pose and not printf:
        constat(
            "GITIGNORE-DF",
            True,
            "le Dockerfile crée $OPENCODE_CONFIG_DIR et y déploie la config ECC, "
            "mais ne crée jamais le .gitignore que opencode maintient à chaque "
            "démarrage (ensureGitignore, « si absent ») : au build, l'écriture en "
            "USER node sur le dossier root est REFUSÉE (EACCES) et AVALÉE — le "
            "fichier ne naît pas, l'image embarque l'amorce du crash durci",
        )
    elif cfg_dir_pose and printf:
        constat(
            "GITIGNORE-DF",
            False,
            "le Dockerfile crée le .gitignore canonique (5 entrées de "
            "ensureGitignore) dans $OPENCODE_CONFIG_DIR après le déploiement ECC : "
            "opencode ne réécrit JAMAIS un .gitignore existant, plus aucune "
            "écriture n'est tentée quel que soit le système de fichiers",
        )
    else:
        constat("GITIGNORE-DF", True, f"état inattendu : OPENCODE_CONFIG_DIR posé={cfg_dir_pose}")


# ----------------------------------------------------------------- MORT-RO
def repro_mort_read_only(racine: Path, travail: Path) -> None:
    """La réplique d'ensureGitignore exécutée pour de vrai : sans .gitignore sur
    un FS read-only, l'erreur EROFS propage — le constat exact du user."""
    cfg_dir = travail / "ecc-opencode"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")
    _rejouer_printf(racine, cfg_dir, travail)  # APRÈS : crée le fichier ; AVANT : no-op
    try:
        _replique_ensure_gitignore(cfg_dir, _ecrire_erofs)
    except OSError as exc:
        if exc.errno == errno.EROFS:
            constat(
                "MORT-RO",
                True,
                "réplique ensureGitignore sur un répertoire de config sans "
                ".gitignore sous un FS read-only (EROFS) : l'erreur n'est PAS "
                "avalée (seul PermissionDenied l'est) et propage vers "
                "Effect.orDie — opencode meurt de « Unknown: FileSystem.writeFile "
                "(…/opt/ecc/opencode/.gitignore) », le constat exact du user",
            )
            return
        constat("MORT-RO", True, f"erreur inattendue : {exc}")
        return
    constat(
        "MORT-RO",
        False,
        "la réplique survit au FS read-only : le .gitignore que opencode "
        "maintient existe dans le répertoire de config — aucune écriture tentée "
        "(ensureGitignore ne réécrit jamais un fichier présent)",
    )


# ------------------------------------------------------------- VOLUME-HOTE
def repro_volume_hote(racine: Path, travail: Path) -> None:
    """Le smoke test laisse passer un volume hôte sans .gitignore : le run réel
    mourrait cryptiquement au premier `opencode run`."""
    bin_dir = travail / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "opencode"  # nom EXACT : résolution via shutil.which(PATH)
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    cfg_dir = travail / "ecc-volume"
    cfg_dir.mkdir()
    (cfg_dir / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["OPENCODE_CONFIG_DIR"] = str(cfg_dir)  # volume hôte simulé : opencode.json SANS .gitignore
    r = subprocess.run([sys.executable, "smoke_test.py"], cwd=str(racine), env=env,
                       capture_output=True, text=True, timeout=180)
    sortie = r.stdout + r.stderr
    garde = ".gitignore attendu par opencode" in sortie
    if garde and "❌ config ECC : .gitignore attendu par opencode présent" in sortie:
        constat(
            "VOLUME-HOTE",
            False,
            "le smoke test échoue FERMÉ quand une config ECC (opencode.json) "
            "n'a pas le .gitignore attendu par opencode : le volume hôte monté "
            "sur /opt/ecc/opencode (compose agent, :ro) qui en manquerait est "
            "attrapé ici plutôt qu'en run réel",
        )
    elif not garde:
        constat(
            "VOLUME-HOTE",
            True,
            "le smoke test ne vérifie pas le .gitignore attendu par opencode "
            "dans $OPENCODE_CONFIG_DIR : un volume hôte monté sur "
            "/opt/ecc/opencode sans ce fichier passe le smoke (simulé ici avec "
            "une config ECC réelle : aucune ligne ❌ sur le sujet) puis tuerait "
            "chaque run réel d'un crash cryptique",
        )
    else:
        constat("VOLUME-HOTE", True, f"garde présente mais silencieuse ? sortie : {sortie[:200]}")


def main() -> int:
    print(f"Repro lot 95 sur : {RACINE}")
    travail = Path(tempfile.mkdtemp(prefix="repro-lot95-"))
    try:
        repro_dockerfile()
        repro_mort_read_only(RACINE, travail)
        repro_volume_hote(RACINE, travail)
    finally:
        subprocess.run(["rm", "-rf", str(travail)], check=False)
    total = len(DEFAUTS)
    print(f"\n{total}/3 défauts prouvés (attendu : 3/3 AVANT lot 95, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())

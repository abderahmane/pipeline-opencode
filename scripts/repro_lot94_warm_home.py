#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 94, échauffement masqué par le tmpfs durci) — état lot 93.

Constat réel (`make smoke` : docker run --read-only --cap-drop=ALL …
--tmpfs /home/node … python3 smoke_test.py) : les deux sondes de permissions
échouent « non vérifiable — `opencode debug config` a échoué (code 1) » dès le
premier run. Cause : le tmpfs /home/node (vide, jetable à chaque run) masque
la couche d'image — l'échauffement du lot 91, écrit en USER node dans
/home/node, DISPARAÎT au runtime ; opencode repart froid à chaque smoke et son
premier `opencode debug config` échoue (le smoke test est sans réseau par
conception, et le run durci de production lui-même ne garde rien hors volumes).

Prouve les 3 manques de l'état lot 93 :
  1. MASQUE-DF — l'échauffement du build vit dans /home/node (USER node avant
     le RUN) alors que la commande durcie canonique (Makefile, HARDEN) monte un
     tmpfs sur /home/node : rien n'archive ni ne restaure cet échauffement, il
     est perdu au runtime.
  2. FROID-RUN — smoke_test.py --permissions dans un conteneur au HOME vide
     (tmpfs) échoue sur les deux sondes « non vérifiable » : aucune
     restauration de l'échauffement avant de mesurer.
  3. DIAG — un échec rapide (code 1) ne cite RIEN : le stderr capturé en
     fichier (lot 91) n'était relu que sur timeout, ce que opencode a écrit
     avant de mourir était jeté exactement quand il devenait utile.

Exécution : python3 scripts/repro_lot94_warm_home.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.

Le faux opencode échoue code 1 tant que le HOME qu'il voit est froid
(initialisation impossible sans réseau — sémantique du froid observée en build
réel, lot 91) et renvoie la config inline réelle du pipeline une fois réchauffé.
"""
from __future__ import annotations

import json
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


# --- faux opencode : froid → stderr + exit 1 ; chaud → config inline réelle --

FAUX_OPENCODE = "\n".join([
    "#!/usr/bin/env python3",
    "import os, sys",
    'n = int(open(os.environ["FAUX94_COMPTEUR"]).read() or "0") + 1',
    'open(os.environ["FAUX94_COMPTEUR"], "w").write(str(n))',
    'home = os.environ.get("HOME", "")',
    'chaud = os.path.isdir(os.path.join(home, ".local", "share", "opencode"))',
    'if not chaud or os.environ.get("FAUX94_ECHEC_CHAUD") == "1":',
    '    e = int(open(os.environ["FAUX94_ECHECS"]).read() or "0") + 1',
    '    open(os.environ["FAUX94_ECHECS"], "w").write(str(e))',
    '    sys.stderr.write("fatal: initialisation impossible (plugin ECC, reseau indisponible)\\n")',
    "    sys.exit(1)",
    'print(os.environ["FAUX94_CONFIG"])',
])


def _fabrique_environnement(racine: Path) -> tuple[Path, Path, Path]:
    """HOME vide (tmpfs simulé), archive factice, faux opencode en tête de PATH.
    Renvoie (dossier de travail, fichier de sortie du smoke test)."""
    sys.path.insert(0, str(racine))
    import opencode_pipeline.agent_permissions as ap  # module de la racine sondée

    cfg = json.loads(ap.agent_permission_env({})[ap.OPENCODE_INLINE_CONFIG])
    rules_file = ap.agent_rules_path({})
    if rules_file is not None:
        cfg["instructions"] = [str(rules_file)]
    travail = Path(tempfile.mkdtemp(prefix="repro-lot94-"))
    (travail / "home").mkdir()
    warm = travail / "warm"
    (warm / ".local" / "share" / "opencode").mkdir(parents=True)
    (warm / ".local" / "share" / "opencode" / "initialise").write_text("chaud", encoding="utf-8")
    bin_dir = travail / "bin"
    bin_dir.mkdir()
    (travail / "appels").write_text("0", encoding="utf-8")  # compteurs du faux
    (travail / "echecs").write_text("0", encoding="utf-8")  # opencode (créés)
    script = bin_dir / "opencode"  # nom EXACT : résolution via shutil.which(PATH)
    script.write_text(FAUX_OPENCODE, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.environ["FAUX94_COMPTEUR"] = str(travail / "appels")
    os.environ["FAUX94_ECHECS"] = str(travail / "echecs")
    os.environ["FAUX94_CONFIG"] = json.dumps(cfg)
    os.environ.pop("FAUX94_ECHEC_CHAUD", None)
    return travail, warm, bin_dir


def _smoke_permissions(racine: Path, travail: Path, warm: Path, bin_dir: Path) -> str:
    """Lance le VRAI smoke_test.py --permissions de la racine sondée dans un
    environnement de conteneur durci simulé (HOME tmpfs vide, faux opencode en
    tête de PATH, archive d'échauffement posée via OPENCODE_WARM_HOME —
    l'AVANT l'ignore, l'APRÈS la lit : la distinction vient du code sondé)."""
    env = dict(os.environ)
    env["HOME"] = str(travail / "home")
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["OPENCODE_WARM_HOME"] = str(warm)
    r = subprocess.run([sys.executable, "smoke_test.py", "--permissions"],
                       cwd=str(racine), env=env, capture_output=True, text=True, timeout=120)
    return r.stdout + r.stderr


# ---------------------------------------------------------------- MASQUE-DF
def repro_masquage_dockerfile() -> None:
    """L'échauffement vit dans /home/node, le conteneur durci monte un tmpfs
    dessus, et rien n'archive ni ne restaure : perdu au runtime."""
    dockerfile = RACINE / "Dockerfile"
    makefile = RACINE / "Makefile"
    smoke = RACINE / "smoke_test.py"
    if not dockerfile.is_file() or not makefile.is_file():
        constat("MASQUE-DF", True, f"{dockerfile} ou {makefile} absent : état incomplet")
        return
    df = dockerfile.read_text("utf-8")
    mk = makefile.read_text("utf-8")
    st = smoke.read_text("utf-8") if smoke.is_file() else ""
    echauffement = 'RUN python3 smoke_test.py --warmup "$OPENCODE_WARMUP_SECONDS"'
    tmpfs = "--tmpfs /home/node"
    archive = "/opt/opencode-warm"
    echauffe_present = echauffement in df and df.index("USER node") < df.index(echauffement)
    durci_present = tmpfs in mk
    archive_geree = archive in df and "restore_warm_home" in st
    if echauffe_present and durci_present and not archive_geree:
        constat(
            "MASQUE-DF",
            True,
            "l'échauffement du build (USER node) écrit dans /home/node — que la "
            "commande durcie canonique (Makefile HARDEN) monte en tmpfs VIDE : la "
            "couche est masquée au runtime, ni le Dockerfile ni smoke_test.py "
            "n'archivent ni ne restaurent l'échauffement → opencode froid à chaque "
            "smoke, contre le lot 91 qui ne couvrait que le build",
        )
    elif archive_geree:
        constat(
            "MASQUE-DF",
            False,
            "l'échauffement est archivé hors de /home/node (/opt/opencode-warm, "
            "non masqué) au build et le smoke test le restaure quand le dossier "
            "de données manque : le tmpfs durci ne le perd plus",
        )
    else:
        constat("MASQUE-DF", True, f"état inattendu : échauffement={echauffe_present}, durci={durci_present}")


# --------------------------------------------------------------- FROID-RUN
def repro_froid_runtime(racine: Path, travail: Path, warm: Path, bin_dir: Path) -> str:
    """smoke test au HOME vide : les sondes échouent faute de restauration."""
    sortie = _smoke_permissions(racine, travail, warm, bin_dir)
    froid = "non vérifiable" in sortie and "a échoué (code 1)" in sortie
    if froid:
        constat(
            "FROID-RUN",
            True,
            "smoke_test.py --permissions dans le conteneur durci (HOME tmpfs "
            "vide) : les deux sondes tombent sur un opencode froid — "
            "« non vérifiable — `opencode debug config` a échoué (code 1) », "
            "exactement le constat réel du make smoke",
        )
    else:
        constat(
            "FROID-RUN",
            False,
            "les sondes passent malgré le HOME vide : l'échauffement est "
            "restauré avant la mesure (le faux opencode voit un HOME chauffé)",
        )
    return sortie


# -------------------------------------------------------------------- DIAG
def repro_diagnostic(racine: Path, travail: Path, warm: Path, bin_dir: Path) -> None:
    """Un échec rapide (code 1) ne citait rien : le stderr capturé était jeté.
    Exécution dédiée : le faux opencode échoue MÊME réchauffé (opencode
    défaillant pour de bon) — l'échec fermé reste, seul le diagnostic change."""
    env = dict(os.environ)
    env["HOME"] = str(travail / "home")
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["OPENCODE_WARM_HOME"] = str(warm)
    env["FAUX94_ECHEC_CHAUD"] = "1"
    r = subprocess.run([sys.executable, "smoke_test.py", "--permissions"],
                       cwd=str(racine), env=env, capture_output=True, text=True, timeout=120)
    sortie = r.stdout + r.stderr
    if "a échoué (code 1)" in sortie and "stderr :" not in sortie:
        constat(
            "DIAG",
            True,
            "le détail d'échec se réduit à « a échoué (code 1) » : ce que "
            "opencode a écrit sur stderr avant de mourir (fichier, lot 91) est "
            "relu seulement sur timeout — sur un échec rapide il est jeté, "
            "exactement quand il devenait utile",
        )
    elif "stderr : fatal: initialisation impossible" in sortie:
        constat(
            "DIAG",
            False,
            "le détail d'échec cite le stderr de opencode (plugin, réseau, "
            "écriture ?) : diagnostic complet aussi pour les échecs rapides, "
            "même esprit que les lots 21/91 — et l'échec fermé reste (le faux "
            "échouait même réchauffé, les sondes ne passent pas)",
        )
    else:
        constat("DIAG", True, f"sortie sans échec code 1 à diagnostiquer : {sortie[:200]}")


def main() -> int:
    print(f"Repro lot 94 sur : {RACINE}")
    travail, warm, bin_dir = _fabrique_environnement(RACINE)
    try:
        repro_masquage_dockerfile()
        repro_froid_runtime(RACINE, travail, warm, bin_dir)
        repro_diagnostic(RACINE, travail, warm, bin_dir)
    finally:
        subprocess.run(["rm", "-rf", str(travail)], check=False)
    total = len(DEFAUTS)
    print(f"\n{total}/3 défauts prouvés (attendu : 3/3 AVANT lot 94, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())

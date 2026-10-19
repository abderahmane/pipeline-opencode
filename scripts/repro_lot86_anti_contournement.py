#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 86, anti-contournement) — état lot 85.

Prouve les 3 contournements relevés par l'audit externe de l'état lot 85,
avant tout correctif :
  1. SEC-01 — les commandes git du pipeline n'imposent pas GIT_NO_REPLACE_OBJECTS=1
     et aucun détecteur de substitution n'existe : des refs `refs/replace/*`
     (ou .git/info/grafts, .git/info/attributes) posées par l'agent font lire le
     FAUX aux contrôles pendant que le push transmet le VRAI.
  2. SEC-02 — l'extraction du scan recopie les noms d'origine : la allowlist
     d'extensions de la config gitleaks par défaut (.png, .bin…) fait taire le
     scan d'un secret caché dans un tel fichier.
  3. SEC-03 — un fichier publié non scanné (> 8 Mo) ne fait l'objet que d'un
     log : un artefact à octet nul passe hors du diff (binaire) et hors du
     scan dir (taille) sans bloquer la publication.

Exécution : python3 scripts/repro_lot86_anti_contournement.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

sys.path.insert(0, str(RACINE))

from opencode_pipeline import git_ops  # noqa: E402 (chargé depuis RACINE)
from opencode_pipeline import secret_scan as ss  # noqa: E402

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


# ---------------------------------------------------------------- outils git
def _git(path: Path, *args: str) -> str:
    resultat = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    assert resultat.returncode == 0, f"git {args} : {resultat.stderr}"
    return resultat.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "repro@example.com")
    _git(path, "config", "user.name", "Repro")
    (path / "README.md").write_text("initial\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


class CfgSimple:
    """Substitut minimal des champs de Config utilisés par le scan."""

    def __init__(self, tmp: Path) -> None:
        self.secret_scan_timeout_sec = 120
        self.secret_allowlist_file = tmp / "allowlist-absente"
        self.scan_exceptions_file = tmp / "exceptions-absentes"


# ---------------------------------------------------------------- 1. SEC-01
def repro_sec01() -> None:
    env = git_ops._git_child_env(["git", "status"], None)
    variable = env is not None and env.get("GIT_NO_REPLACE_OBJECTS") == "1"
    detecteur = hasattr(git_ops, "substitution_git_detectee")
    constat(
        "SEC-01",
        not (variable and detecteur),
        "GIT_NO_REPLACE_OBJECTS=1 imposé aux commandes git et substitution_git_detectee présent"
        if variable and detecteur
        else "les commandes git du pipeline ignorent les refs/replace (variable absente)"
        if not variable
        else "aucun détecteur de substitution (refs/replace, grafts, attributes) : "
        "les contrôles liraient le contenu substitué",
    )


# ---------------------------------------------------------------- 2. SEC-02
def repro_sec02() -> None:
    depot = _init_repo(Path(tempfile.mkdtemp(prefix="repro86-ext-")) / "depot")
    (depot / "assets").mkdir()
    (depot / "assets" / "logo.png").write_text("jeton = SUPERSECRET-REPRO-86\n")
    _git(depot, "add", "-A")
    dest = Path(tempfile.mkdtemp(prefix="repro86-dest-"))
    ss.extract_publication_blobs(depot, ["assets/logo.png"], dest)
    noms = sorted(p.name for p in dest.rglob("*") if p.is_file())
    neutres = bool(noms) and all(len(n) == 6 and n.startswith("b") and n[1:].isdigit() for n in noms)
    constat(
        "SEC-02",
        not neutres,
        "extraction sous NOMS NEUTRES sans extension (la allowlist d'extensions de "
        "gitleaks ne peut plus faire taire le scan)"
        if neutres
        else f"l'extraction recopie le(s) nom(s) d'origine {noms} : un secret dans un "
        ".png/.bin échappe à la config gitleaks par défaut",
    )


# ---------------------------------------------------------------- 3. SEC-03
def repro_sec03() -> None:
    depot = _init_repo(Path(tempfile.mkdtemp(prefix="repro86-gros-")) / "depot")
    _git(depot, "checkout", "-q", "-b", "travail")
    (depot / "gros.bin").write_bytes(b"secret\x00" + b"x" * 100)
    _git(depot, "add", "-A")
    vrai_run, vrai_which, plafond = git_ops.run, ss.shutil.which, ss._MAX_BLOB_BYTES
    ss._MAX_BLOB_BYTES = 50   # comme le test : un blob « trop grand » sans écrire 9 Mo
    ss.shutil.which = lambda name: "/usr/bin/gitleaks" if name == ss.GITLEAKS_BIN else None

    def faux_run(cmd, cwd=None, **kwargs):
        if cmd and cmd[0] == ss.GITLEAKS_BIN:
            Path(cmd[cmd.index("--report-path") + 1]).write_text("[]", encoding="utf-8")
            from opencode_pipeline.git_ops import CmdResult

            return CmdResult(0, "", "")   # gitleaks : aucun constat
        return vrai_run(cmd, cwd=cwd, **kwargs)

    ss.run_cmd = faux_run
    try:
        outcome = ss.scan_publication_bytes(
            depot, CfgSimple(Path(tempfile.mkdtemp(prefix="repro86-cfg-"))),
            "main", "repro86", blocking=True)
    finally:
        ss.run_cmd, ss.shutil.which, ss._MAX_BLOB_BYTES = vrai_run, vrai_which, plafond
    bloque = outcome is not None and outcome.blocked is not None
    constat(
        "SEC-03",
        not bloque,
        "un fichier publié non scanné (> 8 Mo) REFUSE la publication (le doute bloque)"
        if bloque
        else "un fichier publié non scanné (> 8 Mo) n'est que tracé : la publication "
        "passe sans que son contenu ait été analysé",
    )


def main() -> int:
    repro_sec01()
    repro_sec02()
    repro_sec03()
    print(f"\n{len(DEFAUTS)}/3 défauts prouvés : {', '.join(DEFAUTS) if DEFAUTS else 'aucun'}")
    return 0


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 107, garde make du job CI pytest) — état lot 106.

Constat opérateur (run GitHub Actions) : job « pytest (logique métier) » ROUGE
— tests/test_lot87_fichiers_release.py::test_repro_lot87_vert_sur_etat_courant
échoue sur « assert "0/3" in proc.stdout » avec, dans la sortie du repro :
« [corrigé] PKG-04a : LICENSE présent et non vide », « [corrigé] PKG-04b :
VERSION présent », « DÉFAUT PKG-04c : make indisponible : divergence VERSION
invérifiable », « 1/3 défauts prouvés : PKG-04c » (1 failed, 2659 passed,
20 skipped) — ALORS QUE le job « smoke (image réelle durcie) » est VERT.
Cause : le job CI tourne dans python:3.12-slim où SEUL git est installé (PAS
make — doctrine du workflow : logique métier mockée sur le job test, outils
réels garantis dans l'image de test lots 93/104 que le job smoke exécute).
Les trois tests make-dépendants du module lot 87 portaient la garde
`_make_disponible()` (skip documenté, pattern lot 85) ; le quatrième —
dépendant de make INDIRECTEMENT par le repro qu'il lance (fail-close sans
make) — l'avait oubliée.

Prouve les 5 manques de l'état lot 106 :
  1. GARDE-REPRO-ABSENTE — le test repro lot 87 lance le script d'audit sans
     la garde `_make_disponible()` (ses trois sœurs l'ont).
  2. CI-REPRODUIT — dans un PATH sans make (le contrat exact du job slim),
     le test repro tombe en « 1 failed » sur « assert "0/3" » : la trace
     rouge de l'opérateur, reproduite localement.
  3. BALAYAGE-CLASSE — aucun balayage du module : une dépendance make
     INDIRECTE (via un sous-processus fail-close) passe inaperçue.
  4. VERROU-FAILCLOSE — rien ne verrouille la sémantique de l'audit : sans
     garde de test, la « réparation » tentée aurait pu adoucir l'OUTIL
     (fail-open : « invérifiable » ne compterait plus comme défaut prouvé).
  5. DOC-MUETTE — ni LOTS.md ni README ne racontent le contrat « make est
     garanti dans l'image de test, pas sur le job CI logique métier ».

Exécution : python3 scripts/repro_lot107_garde_make_job_ci.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot 106),
            0/5 APRÈS.

Contrôles : lecture seule + deux exécutions pytest locales (-k, un seul test)
dans un banc PATH hermétique — aucun réseau, aucun docker.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []

_MODULE_LOT87 = "tests/test_lot87_fichiers_release.py"
_REPRO_LOT87 = "scripts/repro_lot87_fichiers_release.py"
_MODULE_LOT107 = "tests/test_lot107_garde_make_job_ci.py"


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def _banc_sans_make(racine_banc: Path) -> Path:
    """PATH hermétique : tout /usr/bin + /bin SAUF make/gmake — le contrat
    exact du job CI slim (où make n'existe pas)."""
    banc = racine_banc / "banc"
    banc.mkdir()
    for repertoire in ("/usr/bin", "/bin"):
        source = Path(repertoire)
        if not source.is_dir():
            continue
        for entree in source.iterdir():
            if entree.name in ("make", "gmake"):
                continue
            lien = banc / entree.name
            if not lien.exists():
                try:
                    lien.symlink_to(entree)
                except OSError:
                    pass
    return banc


def _gardes_ok() -> tuple[bool, str]:
    """Constats 1 + 3 : la garde est-elle posée sur le test repro, et tout
    test make-dépendant (direct ou via repro_lot87) du module est-il gardé ?"""
    source = (RACINE / _MODULE_LOT87).read_text(encoding="utf-8")
    corps_repro = source.split("def test_repro_lot87_vert_sur_etat_courant", 1)[1].split("\ndef ", 1)[0]
    garde_repro = "_make_disponible()" in corps_repro and corps_repro.index("_make_disponible()") < corps_repro.index("_run(")
    manquants: list[str] = []
    for noeud in ast.walk(ast.parse(source)):
        if not (isinstance(noeud, ast.FunctionDef) and noeud.name.startswith("test_")):
            continue
        dependances = [
            s.value
            for s in ast.walk(noeud)
            if isinstance(s, ast.Constant) and isinstance(s.value, str)
            and ("make" in s.value or "repro_lot87" in s.value)
        ]
        if not dependances:
            continue
        instructions = [i for i in noeud.body if not (isinstance(i, ast.Expr) and isinstance(i.value, ast.Constant))]
        premier = instructions[0] if instructions else None
        garde = (
            isinstance(premier, ast.Expr)
            and isinstance(premier.value, ast.Call)
            and isinstance(premier.value.func, ast.Name)
            and premier.value.func.id == "_make_disponible"
        )
        if not garde:
            manquants.append(noeud.name)
    return garde_repro, ", ".join(manquants) if manquants else ""


def main() -> int:
    if not (RACINE / "Makefile").exists():
        print(f"racine invalide (Makefile absent) : {RACINE}")
        return 2

    with tempfile.TemporaryDirectory(prefix="repro107-") as d:
        banc = _banc_sans_make(Path(d))
        env = dict(os.environ, PATH=str(banc))

        # --- 1 + 3. GARDE-REPRO-ABSENTE et BALAYAGE-CLASSE ------------------
        garde_repro, manquants = _gardes_ok()
        constat(
            "GARDE-REPRO-ABSENTE",
            not garde_repro,
            "test_repro_lot87_vert_sur_etat_courant lance le repro SANS la "
            "garde _make_disponible() (ses trois sœurs make-dépendantes l'ont, "
            "pattern lot 85)",
        )
        constat(
            "BALAYAGE-CLASSE",
            bool(manquants),
            f"aucun balayage du module : dépendance make INDIRECTE non gardée "
            f"({manquants or 'test repro lot 87'}) — le sous-processus "
            f"fail-close n'a déclenché aucune garde",
        )

        # --- 2. CI-REPRODUIT -------------------------------------------------
        proc = subprocess.run(
            [
                sys.executable, "-m", "pytest",
                f"{_MODULE_LOT87}::test_repro_lot87_vert_sur_etat_courant",
                "-q", "--tb=short",
            ],
            cwd=str(RACINE), capture_output=True, text=True, env=env, timeout=300,
        )
        sortie = proc.stdout + proc.stderr
        rouge_ci = "1 failed" in sortie and "1 skipped" not in sortie
        constat(
            "CI-REPRODUIT",
            rouge_ci,
            "PATH sans make (contrat du job slim) : le test repro tombe en "
            "« 1 failed » sur « assert \"0/3\" » — la trace rouge « pytest "
            "(logique métier) » de l'opérateur (repro : « 1/3 défauts "
            "prouvés : PKG-04c »)",
        )

        # --- 4. VERROU-FAILCLOSE ---------------------------------------------
        verrou_structure = (RACINE / _MODULE_LOT107).is_file()
        verrou_comportement = False
        if verrou_structure:
            audit = subprocess.run(
                [sys.executable, _REPRO_LOT87, str(RACINE)],
                cwd=str(RACINE), capture_output=True, text=True, env=env, timeout=120,
            )
            verrou_comportement = (
                audit.returncode == 0
                and "make indisponible : divergence VERSION invérifiable" in audit.stdout
                and "1/3 défauts prouvés : PKG-04c" in audit.stdout
            )
        constat(
            "VERROU-FAILCLOSE",
            not (verrou_structure and verrou_comportement),
            "rien ne verrouille la sémantique de l'audit lot 87 (sans make, "
            "« invérifiable » reste un défaut prouvé) — la tentation de "
            "« réparer » l'outil en fail-open pour faire passer un "
            "environnement pauvre n'est bloquée par aucun test",
        )

    # --- 5. DOC-MUETTE -------------------------------------------------------
    lots = (RACINE / "LOTS.md").read_text(encoding="utf-8")
    readme = (RACINE / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
    doc = "| 107 |" in lots and "(lot 107)" in readme
    constat(
        "DOC-MUETTE",
        not doc,
        "ni LOTS.md ni README ne portent le contrat « make est garanti dans "
        "l'image de test, pas sur le job CI logique métier » (garde "
        "_make_disponible, pattern lot 85)",
    )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés sur {RACINE}")
    return 0


if __name__ == "__main__":
    main()

"""Lot 107 — le job CI « pytest (logique métier) » ne présuppose plus make.

Constat opérateur (run GitHub Actions, job `pytest (logique métier)` rouge,
job `smoke (image réelle durcie)` vert) : le test
`tests/test_lot87_fichiers_release.py::test_repro_lot87_vert_sur_etat_courant`
échouait avec « assert "0/3" in proc.stdout » — le repro lot 87 imprimait
« DÉFAUT PKG-04c : make indisponible : divergence VERSION invérifiable » puis
« 1/3 défauts prouvés : PKG-04c ». Cause : le job CI tourne dans
python:3.12-slim (digest pinné) où SEUL git est installé — PAS make (doctrine
du workflow : le job test valide la logique métier avec mocks, make est
garanti dans l'image de test, lot 93/104, que le job smoke exécute). Les
trois autres tests make-dépendants du module lot 87 appellent la garde
`_make_disponible()` (skip documenté, pattern lot 85) ; le quatrième, qui
dépend de make INDIRECTEMENT (le repro qu'il lance fail-close sans make),
l'avait oubliée — le lot 107 l'aligne.

Leçon lots 100/102/104 étendue au CI : un test ne présuppose ni l'absence
d'un binaire que le projet installe, ni la présence d'un binaire que le
contrat de l'environnement n'assure pas — direct OU indirect (via un
sous-processus qui fail-close). L'outil d'audit lot 87 reste lui INTACT :
sans make, « invérifiable » demeure un défaut prouvé (échec fermé, moule
lot 81) — le lot 107 verrouille cette sémantique au lieu de l'adoucir.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
_MODULE_LOT87 = "tests/test_lot87_fichiers_release.py"
_REPRO_LOT87 = "scripts/repro_lot87_fichiers_release.py"

# Les binaires que le contrat du job CI (python:3.12-slim, git seul) n'assure
# pas et que la suite ne doit jamais présupposer hors image de test.
_BINAIRES_HORS_CONTRAT = ("make", "gmake")


def _banc_sans_make(tmp: Path) -> Path:
    """PATH hermétique : tout /usr/bin + /bin SAUF make/gmake — simulateur
    fidèle du job CI slim (où make n'existe pas), utilisable même à
    l'atelier où make existe."""
    banc = tmp / "banc"
    banc.mkdir()
    for repertoire in ("/usr/bin", "/bin"):
        source = Path(repertoire)
        if not source.is_dir():
            continue
        for entree in source.iterdir():
            if entree.name in _BINAIRES_HORS_CONTRAT:
                continue
            lien = banc / entree.name
            if not lien.exists():
                try:
                    lien.symlink_to(entree)
                except OSError:
                    pass  # lien brisé ou duplicata : sans importance pour which()
    return banc


def _corps_test(source_module: str, nom: str) -> str:
    """Corps source d'une fonction de test (définition suivante exclus)."""
    suite = source_module.split(f"def {nom}(", 1)[1]
    return suite.split("\ndef ", 1)[0]


# ------------------------------------------------------------ 1. la garde


def test_garde_presente_sur_le_test_repro() -> None:
    """Le test repro lot 87 appelle `_make_disponible()` AVANT de lancer quoi
    que ce soit — même garde que ses trois sœurs make-dépendantes (pattern
    lot 85, message documenté « présent dans l'image de test »)."""
    corps = _corps_test(
        (RACINE / _MODULE_LOT87).read_text(encoding="utf-8"),
        "test_repro_lot87_vert_sur_etat_courant",
    )
    assert "_make_disponible()" in corps, "garde _make_disponible absente du test repro"
    assert corps.index("_make_disponible()") < corps.index("_run("), (
        "la garde doit précéder le lancement du repro (sinon le fil échoue "
        "avant le skip sur un environnement sans make)"
    )


def test_balayage_gardes_make_module_lot87() -> None:
    """Balayage AST anti-récidive : tout test du module lot 87 dont le corps
    dépend de make — DIRECTEMENT (appel `make …`) ou INDIRECTEMENT (lancement
    du repro lot 87, qui fail-close sans make) — doit appeler la garde en
    première instruction. C'est l'oubli exact du constat CI : la dépendance
    indirecte n'avait déclenché aucune garde."""
    source = (RACINE / _MODULE_LOT87).read_text(encoding="utf-8")
    arbre = ast.parse(source)
    manquants: list[str] = []
    for noeud in ast.walk(arbre):
        if not (isinstance(noeud, ast.FunctionDef) and noeud.name.startswith("test_")):
            continue
        dependances = [
            s.value
            for s in ast.walk(noeud)
            if isinstance(s, ast.Constant)
            and isinstance(s.value, str)
            and ("make" in s.value or "repro_lot87" in s.value)
        ]
        if not dependances:
            continue
        instructions = [i for i in noeud.body if not (isinstance(i, ast.Expr) and isinstance(i.value, ast.Constant))]
        if not instructions:
            manquants.append(noeud.name)
            continue
        premier = instructions[0]
        garde = (
            isinstance(premier, ast.Expr)
            and isinstance(premier.value, ast.Call)
            and isinstance(premier.value.func, ast.Name)
            and premier.value.func.id == "_make_disponible"
        )
        if not garde:
            manquants.append(noeud.name)
    assert not manquants, (
        f"tests make-dépendants (direct ou via repro lot 87) sans garde "
        f"_make_disponible() en tête : {', '.join(manquants)}"
    )


# --------------------------------------------- 2. comportement sans make


def test_audit_lot87_restera_fail_closed_sans_make(tmp_path: Path) -> None:
    """VERROU de sémantique : SANS make, le repro lot 87 déclare PKG-04c
    « invérifiable » et le COMPTE parmi les défauts prouvés (« 1/3 défauts
    prouvés : PKG-04c ») — un outil d'audit qui ne peut pas vérifier ne dit
    jamais « 0 défaut » (échec fermé, moule lot 81). Le lot 107 a corrigé le
    TEST, jamais l'outil : ce verrou interdit de le « réparer » en fail-open
    pour faire passer un environnement pauvre."""
    banc = _banc_sans_make(tmp_path)
    env = dict(os.environ, PATH=str(banc))
    proc = subprocess.run(
        [sys.executable, _REPRO_LOT87, str(RACINE)],
        cwd=str(RACINE),
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "make indisponible : divergence VERSION invérifiable" in proc.stdout
    assert "1/3 défauts prouvés : PKG-04c" in proc.stdout


def test_test_repro_saute_sans_make(tmp_path: Path) -> None:
    """Preuve PAR COMPORTEMENT du constat CI corrigé : dans un PATH sans make
    (l'environnement exact du job slim), le test repro lot 87 SAUTE avec le
    motif documenté — AVANT le lot 107 il échouait (« 1 failed » sur
    « assert "0/3" », « 1/3 défauts prouvés ») : c'est la trace rouge
    « pytest (logique métier) » de l'opérateur, reproduite puis fermée."""
    banc = _banc_sans_make(tmp_path)
    env = dict(os.environ, PATH=str(banc))
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"{_MODULE_LOT87}::test_repro_lot87_vert_sur_etat_courant",
            "-q",
            "-ra",
            "--tb=short",
        ],
        cwd=str(RACINE),
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )
    sortie = proc.stdout + proc.stderr
    assert "1 skipped" in sortie, f"le test devrait sauter sans make : {sortie[-800:]}"
    assert "make absent" in sortie, f"motif du skip attendu : {sortie[-800:]}"
    assert "1 failed" not in sortie, f"le constat CI reparaît : {sortie[-800:]}"

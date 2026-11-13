#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 111 : la capture des sommeils du lot 69 ne
condamne plus le contrat avec un sommeil étranger au projet) — état lot 110.

DÉFAUT (constat opérateur — run GitHub Actions, job « pytest (logique
métier) » : « FAILED tests/test_lot69_fallback_modeles.py::
test_12_sans_fallback_comportement_strictement_inchange — At index 0 diff:
0.001 != 5.0 == 1 failed, 2708 passed, 21 skipped, 37 subtests passed ») :
`sans_sommeils` remplace `time.sleep` (attribut de module GLOBAL) par
`sommeils.append` — la capture enregistre donc les sommeils de TOUT le
process, y compris ceux d'un thread tertiaire (dépendance, infrastructure)
qui passerait par là pendant la fenêtre du test. Sur le runner CI, un sommeil
parasite de 0.001 s s'est intercalé AVANT l'attente attendue (5.0, le
retry_wait historique du chemin sans fallback) et le test_12 a condamné le
contrat du lot 69 alors qu'aucun code du projet n'avait changé : code,
dépendances épinglées (requirements-dev.lock : pytest 9.0.3, pluggy, requests,
urllib3... — aucun `time.sleep` dedans, aucun 0.001 nulle part) et suite
complète locale (2727 passed en pytest 9.0.2 comme en 9.0.3) prouvés propres,
défaut non reproductible hors CI. La même fragilité frappe `sommeils2 == []`
(test_12 (b)) et les autres captures exactes du module.

Aggravant : en cas de pollution, la capture est MUETTE — rien ne dit dans les
logs CI QUEL appelant a dormi : l'opérateur ne peut pas identifier le
parasite (« At index 0 diff » ne nomme pas la pile).

Fermeture (lot 111) : `sans_sommeils` filtre par pile d'appel — seuls les
sommeils demandés par le code du paquet opencode_pipeline sont comptés (le
contrat reste armé : test_12 vérifie toujours [5.0]) ; chaque sommeil ignoré
est imprimé avec sa pile (pytest n'affiche la sortie que du test en échec :
silence en vert, diagnostic complet en rouge). Le lot corrige aussi la
fenêtre trop serrée du flaky CI connu test_agent_limits (0.08 s → 0.5 s,
prouvé sur l'état lot 109 pur — worklog Task 115) : même classe « la suite
CI trébuche sans défaut du code ».

Prouve les 5 manques de l'état lot 110 (le mécanisme testé est TOUJOURS
importé POUR DE VRAI du module de test du dépôt — aucune copie) :
  1. CAPTURE-POLLUABLE — avec le parasite reproductible du constat CI (un
     thread tertiaire qui dort 0.001 s, joint pour un intercalage
     déterministe pendant la fenêtre), la capture enregistre 0.001 en premier
     : le test_12 échouerait avec le message exact « At index 0 diff: 0.001
     != 5.0 ».
  2. DIAGNOSTIC-MUET — le sommeil parasite ignoré (ou compté) ne produit
     AUCUN nommage de son appelant : impossible de savoir QUI a dormi.
  3. TEST-13-ABSENT — aucun test ne fige le mécanisme de capture (le contrat
     « un sommeil hors paquet ne condamne pas le contrat / le sommeil du
     paquet reste compté » est implicitement garanti par capture globale).
  4. FLAKY-FENETRE — test_agent_limits::test_real_child_timeout_then_
     another_command exige que fork+exec+import de python tienne en 0.08 s :
     sur un runner chargé, l'enfant est tué avant d'avoir écrit « partial »
     (flaky prouvé, worklog Task 115).
  5. DOC-MUETTE — LOTS.md, README et GUIDE_EXPLOITATION.md § 7 ne nomment ni
     le constat CI ni le lot 111.

Exécution : python3 scripts/repro_lot111_capture_sommeils_ci.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot
            110), 0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule + exécution réelle du chemin run_task SANS fallback
(exécuteur simulé, aucun réseau, aucun sous-processus) avec un mini-monkeypatch
qui reproduit la sémantique de pytest pour les cibles pointées. Aucun docker,
aucun sudo.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def lire(chemin: str) -> str:
    return (RACINE / chemin).read_text(encoding="utf-8")


# --- mini-monkeypatch : sémantique pytest pour les cibles pointées ------------


def _resoudre(cible: str) -> tuple[object, str]:
    """Importe le plus long préfixe importable, puis getattr la suite
    (« a.b.time.sleep » → module a.b, attribut time.sleep) — comme
    pytest.monkeypatch.setattr sur une chaîne."""
    chemin, _, nom = cible.rpartition(".")
    while chemin:
        try:
            module = importlib.import_module(chemin)
            break
        except ModuleNotFoundError:
            chemin, _, queue = chemin.rpartition(".")
            nom = f"{queue}.{nom}"
    else:
        raise ImportError(f"cible introuvable : {cible}")
    objet = module
    parties = nom.split(".")
    for partie in parties[:-1]:
        objet = getattr(objet, partie)
    return objet, parties[-1]


class MiniMonkey:
    """Le strict nécessaire de monkeypatch.setattr (+ undo) pour appeler
    sans_sommeils et executer HORS pytest."""

    def __init__(self) -> None:
        self._undo: list[tuple[object, str, object]] = []

    def setattr(self, cible: str, valeur) -> None:
        objet, nom = _resoudre(cible)
        ancien = getattr(objet, nom)
        setattr(objet, nom, valeur)
        self._undo.append((objet, nom, ancien))

    def undo(self) -> None:
        for objet, nom, ancien in reversed(self._undo):
            setattr(objet, nom, ancien)
        self._undo.clear()


# --- import POUR DE VRAI du mécanisme du module de test ----------------------

sys.path.insert(0, str(RACINE))

_spec = importlib.util.spec_from_file_location(
    "lot69_module_test_repro", RACINE / "tests" / "test_lot69_fallback_modeles.py"
)
lot69 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("lot69_module_test_repro", lot69)
_spec.loader.exec_module(lot69)


class _ParasitePuisEchec:
    """Exécuteur simulé (même motif qu'ExecuteurSimule) dont le PREMIER appel
    lance un thread tertiaire qui dort 0.001 s (le constat CI exact) et le
    JOINT — intercalage DÉTERMINISTE de la capture : le sommeil du parasite
    atterrit dans la fenêtre du test, AVANT l'attente retry_wait du paquet."""

    def __init__(self) -> None:
        self.modeles: list[str] = []

    def __call__(self, cmd: list[str], **kwargs):
        self.modeles.append(cmd[cmd.index("--model") + 1])
        parasite = threading.Thread(target=lambda: time.sleep(0.001), daemon=True)
        parasite.start()
        parasite.join(5)
        if len(self.modeles) == 1:
            kwargs["stdout"].write("Unexpected server error")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def scénario_avec_parasite() -> tuple[list[float], str]:
    """Le scénario test_12 (a) complet AVEC le parasite : retourne
    (sommeils, sortie imprimée pendant la fenêtre)."""
    exe = _ParasitePuisEchec()
    patch = MiniMonkey()
    patch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    capture_sortie = io.StringIO()
    try:
        sommeils = lot69.sans_sommeils(patch)
        with contextlib.redirect_stdout(capture_sortie):
            with tempfile.TemporaryDirectory() as tmp:
                code, _rapport, _log = lot69.executer(
                    patch, exe, None, tmp=Path(tmp), max_tries=2
                )
        assert code == 0, f"run_task devait réussir (code={code})"
        assert exe.modeles == [
            lot69.PRINCIPAL,
            lot69.PRINCIPAL,
        ], f"deux essais du même modèle attendus : {exe.modeles}"
    finally:
        patch.undo()
    return sommeils, capture_sortie.getvalue()


# -------------------------------------------------------------- les 5 constats

def main() -> None:
    print(f"Racine : {RACINE}\n")

    # 1. CAPTURE-POLLUABLE ----------------------------------------------------
    sommeils, _sortie = scénario_avec_parasite()
    pollué = bool(sommeils) and sommeils[0] == 0.001
    constat(
        "CAPTURE-POLLUABLE",
        pollué,
        "un sommeil tertiaire de 0.001 s (thread joint pendant la fenêtre) est "
        f"enregistré en premier : {sommeils} — le test_12 échouerait avec le "
        "message CI exact « At index 0 diff: 0.001 != 5.0 »",
    )

    # 2. DIAGNOSTIC-MUET ------------------------------------------------------
    muet = "sommeil ignoré" not in _sortie
    constat(
        "DIAGNOSTIC-MUET",
        muet,
        "aucun nommage de l'appelant du sommeil parasite sur la sortie du test "
        "(impossible d'identifier QUI a dormi dans les logs CI)",
    )

    # 3. TEST-13-ABSENT -------------------------------------------------------
    texte_lot69 = lire("tests/test_lot69_fallback_modeles.py")
    absent_13 = "test_13_sommeils_hors_paquet_ignores_contrat_reste_arme" not in texte_lot69
    constat(
        "TEST-13-ABSENT",
        absent_13,
        "aucun test ne fige le mécanisme de capture : un sommeil hors paquet "
        "peut condamner le contrat sans qu'aucune garde ne proteste",
    )

    # 4. FLAKY-FENETRE --------------------------------------------------------
    texte_limits = lire("tests/test_agent_limits.py")
    ancienne_fenêtre = ", .08, {}, True" in texte_limits
    contrat_intact = all(
        marqueur in texte_limits
        for marqueur in ("timed_out", '"partial"', "KILL_GRACE_SEC", "print('next')")
    )
    if not contrat_intact:
        print("[STOP]  le contrat du test_agent_limits a disparu — repro inopérant")
        return 1
    constat(
        "FLAKY-FENETRE",
        ancienne_fenêtre,
        "test_real_child_timeout_then_another_command exige fork+exec+import "
        "de python en 0.08 s : sur un runner CI chargé, l'enfant est tué avant "
        "d'avoir écrit « partial » (flaky prouvé — worklog Task 115)",
    )

    # 5. DOC-MUETTE -----------------------------------------------------------
    lots = lire("LOTS.md")
    readme = lire("GUIDE_COMPLET.md")
    guide = lire("GUIDE_EXPLOITATION.md")
    # marqueurs tolérants au reflow des docs (le message complet peut être
    # coupé par un saut de ligne : on cherche son extrait significatif)
    doc_muette = not (
        "lot 111" in lots.lower()
        and "0.001 != 5.0" in readme
        and "lot 111" in guide.lower()
    )
    constat(
        "DOC-MUETTE",
        doc_muette,
        "LOTS.md, README et GUIDE_EXPLOITATION.md § 7 ne nomment pas le lot 111 "
        "ni le constat CI (l'opérateur ne trouve pas son cas)",
    )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())

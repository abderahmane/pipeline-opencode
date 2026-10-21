#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 108 : env du cache GHA + sonde gros corps)
— état lot 107.

DÉFAUT 1 (cache GHA inopérant) : l'étape de build du job `smoke` de
.github/workflows/ci.yml lance `docker buildx build --cache-from type=gha
--cache-to type=gha,...` DANS une étape `run`. Le backend gha lit son jeton
et son URL dans ACTIONS_RUNTIME_TOKEN et ACTIONS_RESULTS_URL (repli
ACTIONS_CACHE_URL) — des variables que le runner GitHub n'expose qu'aux
actions JavaScript, jamais aux étapes `run` (doc Docker : « If you invoke
the docker buildx command manually from an inline step, then the variables
must be manually exposed »). Sans elles le cache est inopérant et
`ignore-error=true` masque l'échec d'écriture : job vert, zéro gain. Les
tests du lot 106 ne lisent que le TEXTE de la commande : ils ne voient pas
ce défaut.

DÉFAUT 2 (sonde et gros corps) : l'étape « Sonde GitLab » (id: sonde) de
.github/workflows/pipeline.yml passait son corps au filtre python par
VARIABLE D'ENVIRONNEMENT — plafonnée à 131 072 octets à l'exec. Au-delà :
« python3: Argument list too long », l'étape meurt sous bash -e, le job
horaire devient rouge et ne lance rien (mesures : 85 Ko → true, 155 Ko →
ÉCHEC, 305 Ko → ÉCHEC — 100 issues avec descriptions complètes,
per_page=100).

Prouve les 5 manques de l'état lot 107 :
  1. CACHE-ENV-ABSENT — aucune étape du job smoke n'exporte les trois
     variables du backend gha vers GITHUB_ENV avant le build.
  2. JETON-NON-MASQUE — aucun masquage (setSecret) du jeton de cache, et
     a fortiori aucun masquage AVANT l'export : le jour où le jeton est
     exporté, rien ne garantit qu'il soit biffé des logs.
  3. DIAGNOSTIC-MUET — l'étape « Diagnostic final » (if: always()) ne dit
     ni « présent » ni « absent » pour les variables du cache : un job
     dont l'export manque ne se distingue pas d'un job sain.
  4. GROS-CORPS-150K — exécution réelle de l'étape sonde (faux curl,
     ~150 Ko, auteur autorisé) : l'étape meurt (bash -e) au lieu de
     répondre true.
  5. GROS-CORPS-300K — idem ~300 Ko (100 issues complètes) : l'étape meurt
     au lieu de répondre true.

Exécution : python3 scripts/repro_lot108_cache_gha_env_sonde_gros_corps.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot
            107), 0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule + deux exécutions réelles de l'étape sonde (faux
curl local, aucun réseau, aucun docker, aucun sudo).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []

VARIABLES = ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_RESULTS_URL", "ACTIONS_CACHE_URL")
JETON = "glpat-sonde-jeton-de-preuve"

FAUX_CURL = """#!/bin/sh
printf '%s\\n' "$@" >> "$FAUX_CURL_JOURNAL"
cat "$FAUX_CURL_CORPS"
"""


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def lire(chemin: str) -> str:
    return (RACINE / chemin).read_text(encoding="utf-8")


def _lecteur_de(racine: Path):
    """Le lecteur `_lire_workflow` EMBARQUÉ DANS L'ARBRE SONDÉ (le lot 102
    l'a placé dans tests/test_lot101_workflow_pipeline_env.py) : le repro
    n'impose rien à l'arbre, il lit avec le lecteur de l'arbre."""
    module = racine / "tests" / "test_lot101_workflow_pipeline_env.py"
    if not module.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_lecteur_lot108", module)
    if spec is None or spec.loader is None:
        return None
    vo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vo)
    return vo._lire_workflow


def _etape_sonde(racine: Path) -> str:
    lire_wf = _lecteur_de(racine)
    if lire_wf is None:
        raise RuntimeError("lecteur lot 102 introuvable dans l'arbre sondé")
    workflow = lire_wf(racine / ".github" / "workflows" / "pipeline.yml")
    sonde = [s for s in workflow["jobs"]["pipeline"]["steps"] if s.get("id") == "sonde"]
    if not sonde:
        raise RuntimeError("étape id: sonde introuvable dans pipeline.yml")
    return sonde[0]["run"]


def _corps_gros(cible: int, auteur: str, n_issues: int) -> str:
    """Corps GitLab simulé d'au moins `cible` octets : n_issues avec des
    descriptions complètes (la mesure opérateur : 100 issues complètes =
    ~305 Ko, per_page=100)."""
    enveloppe = [
        {"number": i, "author": {"username": auteur}, "title": f"tache #{i}", "description": ""}
        for i in range(1, n_issues + 1)
    ]
    remplissage = max(0, (cible - len(json.dumps(enveloppe))) // n_issues)
    for issue in enveloppe:
        issue["description"] = "x" * remplissage
    corps = json.dumps(enveloppe)
    while len(corps) < cible:  # ajustement fin (descriptif, pas contractuel)
        enveloppe[0]["description"] += "x"
        corps = json.dumps(enveloppe)
    return corps


def _executer_etape(tmp: Path, run: str, corps: str, allowed: str) -> tuple[str, bool, list[str]]:
    """Exécute POUR DE VRAI le script de l'étape sonde de l'arbre sondé
    (moule repro lot 103) : faux curl en tête de PATH (journal des
    arguments + corps servi depuis un fichier), bash -e, GITHUB_OUTPUT
    temporaire, TMPDIR isolé (pour prouver que mktemp+trap ne laissent
    RIEN). Rend (ligne todo=, étape vivante, résidus du TMPDIR)."""
    fakebin = tmp / "bin"
    fakebin.mkdir(parents=True, exist_ok=True)
    curl = fakebin / "curl"
    curl.write_text(FAUX_CURL, encoding="utf-8")
    curl.chmod(0o755)
    corps_fichier = tmp / "corps.txt"
    corps_fichier.write_text(corps, encoding="utf-8")
    journal = tmp / "curl_journal.log"
    sortie = tmp / "github_output.txt"
    sortie.touch()
    tmpdir = tmp / "tmp"
    tmpdir.mkdir()
    env = {
        "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp),
        "TMPDIR": str(tmpdir),
        "GITLAB_TOKEN": JETON,
        "GITLAB_URL": "https://gitlab.example",
        "GITLAB_NAMESPACE": "groupe",
        "GITLAB_TASKS_PROJECT": "taches",
        "ALLOWED_AUTHORS": allowed,
        "GITHUB_OUTPUT": str(sortie),
        "FAUX_CURL_JOURNAL": str(journal),
        "FAUX_CURL_CORPS": str(corps_fichier),
    }
    script = tmp / "step.sh"
    script.write_text(run, encoding="utf-8")
    proc = subprocess.run(
        ["bash", "-e", str(script)], cwd=tmp, env=env,
        capture_output=True, text=True, timeout=60,
    )
    vivante = proc.returncode == 0
    todo = ""
    if vivante:
        for ligne in sortie.read_text(encoding="utf-8").splitlines():
            if ligne.startswith("todo="):
                todo = ligne.removeprefix("todo=")
    residus = [p.name for p in tmpdir.iterdir()]
    return todo, vivante, residus


def main() -> int:
    if not (RACINE / "pyproject.toml").is_file():
        print(f"racine invalide (pyproject.toml absent) : {RACINE}", file=sys.stderr)
        return 2

    # --- 1 + 2 + 3. Le texte du job smoke : export, masquage, diagnostic ----
    ci = lire(".github/workflows/ci.yml")
    job_smoke = ci.split("\n  smoke:", 1)[1] if "\n  smoke:" in ci else ""
    idx_build = job_smoke.find("make smoke BUILD_COMMAND=")

    idx_export = job_smoke.find("core.exportVariable")
    exporte = (
        idx_export != -1
        and "actions/github-script" in job_smoke
        and all(nom in job_smoke for nom in VARIABLES)
        and job_smoke.find("actions/github-script") < idx_build
        and job_smoke.find("actions/github-script") < idx_export
    )
    constat(
        "CACHE-ENV-ABSENT",
        not exporte,
        "aucune étape du job smoke n'exporte les variables du backend gha "
        "vers GITHUB_ENV avant le build — le runner ne les expose qu'aux "
        "actions JavaScript, le buildx des étapes `run` ne les voit jamais : "
        "--cache-from/--cache-to type=gha est inopérant et ignore-error=true "
        "masque l'échec d'écriture",
    )

    idx_secret = job_smoke.find("core.setSecret")
    masque = idx_secret != -1 and idx_secret < idx_export
    constat(
        "JETON-NON-MASQUE",
        not masque,
        "aucun masquage du jeton de cache avant son export — le jour où le "
        "jeton est exporté vers GITHUB_ENV, rien ne garantit qu'il soit "
        "biffé des logs (le setSecret doit PRÉCÉDER l'exportVariable)",
    )

    m_diag = re.search(r"if: always\(\)\n        run: \|\n((?:          [^\n]*\n?)+)", job_smoke)
    corps_diag = m_diag.group(1) if m_diag else ""
    fuite = bool(re.search(r'echo "\$ACTIONS_(RUNTIME_TOKEN|RESULTS_URL)"', corps_diag))
    diagnostic = (
        bool(corps_diag)
        and not fuite
        and "présent" in corps_diag
        and "absent" in corps_diag
        and "ACTIONS_RUNTIME_TOKEN" in corps_diag
        and "ACTIONS_RESULTS_URL" in corps_diag
    )
    constat(
        "DIAGNOSTIC-MUET",
        not diagnostic,
        "l'étape « Diagnostic final » (if: always()) ne dit ni « présent » "
        "ni « absent » pour les variables du cache (ou imprimerait leur "
        "valeur) : un job dont l'export manque ne se distingue pas d'un job "
        "sain dans le log",
    )

    # --- 4 + 5. GROS-CORPS : l'étape sonde exécutée POUR DE VRAI -----------
    try:
        run = _etape_sonde(RACINE)
    except Exception as exc:  # structure de l'arbre : le défaut est là
        DEFAUTS.append("GROS-CORPS-STRUCTURE")
        print(f"[DÉFAUT] GROS-CORPS-STRUCTURE : étape sonde illisible : {exc}")
    else:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            corps_150 = _corps_gros(150 * 1024, "bob", 50)
            todo, vivante, residus = _executer_etape(tmp / "G150", run, corps_150, "bob")
            constat(
                "GROS-CORPS-150K",
                not (vivante and todo == "true" and not residus),
                f"corps ~150 Ko, auteur autorisé : étape vivante={vivante}, "
                f"todo={todo!r} (true attendu), résidus temporaire={residus} — "
                "la réponse passée par variable d'environnement dépasse le "
                "plafond exec de 131 072 octets : « python3: Argument list "
                "too long », l'étape meurt sous bash -e (job rouge chaque "
                "heure, rien lancé)",
            )
            corps_300 = _corps_gros(300 * 1024, "bob", 100)
            todo, vivante, residus = _executer_etape(tmp / "G300", run, corps_300, "bob")
            constat(
                "GROS-CORPS-300K",
                not (vivante and todo == "true" and not residus),
                f"corps ~300 Ko (100 issues complètes, per_page=100), auteur "
                f"autorisé : étape vivante={vivante}, todo={todo!r} (true "
                f"attendu), résidus temporaire={residus} — même plafond "
                "exec dépassé",
            )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés sur {RACINE}")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())

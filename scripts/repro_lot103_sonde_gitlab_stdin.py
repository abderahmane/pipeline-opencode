#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 103 : la sonde GitLab lit la réponse POUR DE VRAI).

Constat (opérateur — exécution de l'étape avec un faux curl renvoyant
[{"author":{"username":"bob"}}] → todo=false) : l'étape « Sonde GitLab »
(id: sonde) de .github/workflows/pipeline.yml alimentait son filtre python
par LE TUBE ET LE HEREDOC À LA FOIS —

    todo=$(printf '%s' "$reponse" | ALLOWED_AUTHORS="$ALLOWED_AUTHORS" python3 - << 'PYSONDE'

Les deux visent l'entrée standard de python3 et le HEREDOC GAGNE (il porte
le script) : json.load(sys.stdin) relisait une entrée déjà consommée (EOF
immédiat) → « réponse GitLab illisible » → print("false") → todo=false
TOUJOURS → le cron horaire ne lançait JAMAIS le pipeline (~1 min facturée
par heure, zéro issue traitée). Le test du lot 90 ne vérifiait que le
TEXTE de l'étape (chaînes présentes) — d'où le défaut passé inaperçu à
chaque validation. Correctif (deux lignes, rien d'autre) : la réponse
passe par l'ENVIRONNEMENT du filtre (`todo=$(REPONSE="$reponse"
ALLOWED_AUTHORS="$ALLOWED_AUTHORS" python3 - << 'PYSONDE'`) et le filtre
lit le corps depuis cette variable d'environnement — le jeton reste en
en-tête PRIVATE-TOKEN, jamais dans l'URL ni dans un argument.
(Lot 108 : le corps transite désormais par un FICHIER TEMPORAIRE dont seul
le chemin atteint le filtre — la variable d'environnement était plafonnée
à 131 072 octets à l'exec ; cf. .github/workflows/pipeline.yml.)

Exécute POUR DE VRAI l'étape sonde de l'ARBRE SONDÉ (faux curl en tête de
PATH : journal des arguments + corps servi depuis un fichier — aucun
réseau, aucun sudo, aucun docker) et compare la ligne `todo=` écrite dans
GITHUB_OUTPUT à l'attendu pour les huit cas du contrat :
  1. SONDE-AUTORISE    issue d'un auteur autorisé         → true attendu
  2. SONDE-ETRANGER    auteur non autorisé                → false attendu
  3. SONDE-SANS-FILTRE ALLOWED_AUTHORS vide + une issue   → true attendu
  4. SONDE-LISTE-VIDE  liste []                           → false attendu
  5. SONDE-401         {"message":"401 Unauthorized"}     → false attendu
  6. SONDE-ILLISIBLE   corps illisible                    → false attendu
  7. SONDE-VIDE        corps vide                         → false attendu
  8. SONDE-JETON       le jeton ne va jamais dans l'URL,  → en-tête
                       uniquement PRIVATE-TOKEN

Sortie : N/8 défauts prouvés — attendu 2/8 AVANT correctif (état lot 102 :
les deux cas « true attendu » répondent false — le heredoc gagne l'entrée
standard du filtre), 0/8 APRÈS. Exit 1 tant qu'un défaut subsiste.

Exécution : python3 scripts/repro_lot103_sonde_gitlab_stdin.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

JETON = "glpat-sonde-jeton-de-preuve"

FAUX_CURL = """#!/bin/sh
printf '%s\\n' "$@" >> "$FAUX_CURL_JOURNAL"
cat "$FAUX_CURL_CORPS"
"""

CAS = [
    ("SONDE-AUTORISE", '[{"author": {"username": "bob"}}]', "bob", "true"),
    ("SONDE-ETRANGER", '[{"author": {"username": "eve"}}]', "bob", "false"),
    ("SONDE-SANS-FILTRE", '[{"author": {"username": "bob"}}]', "", "true"),
    ("SONDE-LISTE-VIDE", "[]", "bob", "false"),
    ("SONDE-401", '{"message": "401 Unauthorized"}', "bob", "false"),
    ("SONDE-ILLISIBLE", "<html>504 Gateway Time-out</html>", "bob", "false"),
    ("SONDE-VIDE", "", "bob", "false"),
]


def _lecteur_de(racine: Path):
    """Le lecteur `_lire_workflow` EMBARQUÉ DANS L'ARBRE SONDÉ (le lot 102
    l'a placé dans tests/test_lot101_workflow_pipeline_env.py) : le repro
    n'impose rien à l'arbre, il lit avec le lecteur de l'arbre."""
    module = racine / "tests" / "test_lot101_workflow_pipeline_env.py"
    if not module.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_lecteur_lot103", module)
    if spec is None or spec.loader is None:
        return None
    vo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vo)
    return vo._lire_workflow


def _etape_sonde(racine: Path) -> str:
    lire = _lecteur_de(racine)
    if lire is None:
        raise RuntimeError("lecteur lot 102 introuvable dans l'arbre sondé")
    workflow = lire(racine / ".github" / "workflows" / "pipeline.yml")
    sonde = [s for s in workflow["jobs"]["pipeline"]["steps"] if s.get("id") == "sonde"]
    if not sonde:
        raise RuntimeError("étape id: sonde introuvable dans pipeline.yml")
    return sonde[0]["run"]


def _executer_etape(tmp: Path, run: str, corps: str, allowed: str) -> tuple[str, list[str]]:
    fakebin = tmp / "bin"
    fakebin.mkdir(parents=True, exist_ok=True)
    curl = fakebin / "curl"
    curl.write_text(FAUX_CURL, encoding="utf-8")
    curl.chmod(0o755)
    if not isinstance(corps, str):
        corps = json.dumps(corps)
    corps_fichier = tmp / "corps.txt"
    corps_fichier.write_text(corps, encoding="utf-8")
    journal = tmp / "curl_journal.log"
    sortie = tmp / "github_output.txt"
    sortie.touch()
    env = {
        "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp),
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
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0:
        return f"<étape morte : {proc.returncode}>", []
    todo = ""
    for ligne in sortie.read_text(encoding="utf-8").splitlines():
        if ligne.startswith("todo="):
            todo = ligne.removeprefix("todo=")
    args = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
    return todo, args


def _defauts(racine: Path) -> list[str]:
    constats: list[str] = []
    try:
        run = _etape_sonde(racine)
    except Exception as exc:  # structure de l'arbre : le défaut est là
        return [f"SONDE-STRUCTURE — l'étape sonde de l'arbre sondé est "
                f"illisible : {exc}"]
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        for nom, corps, allowed, attendu in CAS:
            # Un dossier par cas : le journal des arguments est propre à
            # chaque exécution (comme tmp_path chez les tests).
            todo, _args = _executer_etape(tmp / nom, run, corps, allowed)
            if todo != attendu:
                constats.append(
                    f"{nom} — todo={todo!r} obtenu, {attendu!r} attendu "
                    "(le filtre n'a jamais vu la réponse : le heredoc gagne "
                    "l'entrée standard)"
                )
        # Cas 8 : le jeton ne transite que par l'en-tête PRIVATE-TOKEN.
        _todo, args = _executer_etape(
            tmp / "SONDE-JETON", run, '[{"author": {"username": "bob"}}]', "bob"
        )
        urls = [a for a in args if "/api/v4/projects/" in a]
        en_tetes = [a for a in args if a.startswith("PRIVATE-TOKEN:")]
        hors_en_tete = [a for a in args if not a.startswith("PRIVATE-TOKEN:")]
        if not args or not urls:
            constats.append(
                "SONDE-JETON — le faux curl n'a pas vu l'appel attendu "
                "(journal ou URL absent)"
            )
        elif (any(JETON in u for u in urls)
              or en_tetes != [f"PRIVATE-TOKEN: {JETON}"]
              or any(JETON in a for a in hors_en_tete)):
            constats.append(
                "SONDE-JETON — le jeton atteint l'URL (ou un argument hors "
                "en-tête PRIVATE-TOKEN)"
            )
    return constats


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else (
        os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent
    )
    racine = Path(arg).resolve()
    if not (racine / "pyproject.toml").is_file():
        print(f"racine invalide (pyproject.toml absent) : {racine}", file=sys.stderr)
        return 2
    constats = _defauts(racine)
    if constats:
        print(f"{len(constats)}/8 défauts prouvés sur {racine} :")
        for c in constats:
            print(f"  - {c}")
        return 1
    print(f"0/8 défauts sur {racine} : la sonde GitLab lit la réponse de "
          "l'API (autorise/étranger/sans-filtre/liste-vide/401/illisible/"
          "vide/jeton) — le cron horaire lance bien le pipeline")
    return 0


if __name__ == "__main__":
    sys.exit(main())

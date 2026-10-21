#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 109 : passe d'audit — le filtre d'auteurs de
la sonde applique la sémantique du pipeline) — état lot 108.

DÉFAUT (passe d'audit) : l'étape « Sonde GitLab » (id: sonde) de
.github/workflows/pipeline.yml applique ALLOWED_AUTHORS avec SA PROPRE
sémantique, plus restrictive que celle du pipeline — l'autorité aval que le
lot 90 promettait pourtant (« filtre auteurs appliqué comme en aval ») :

  - issue_trust.parse_allowlist + is_allowed_user (le code que le pipeline
    applique vraiment, pipeline.py filter_allowed_tasks) : entrées mises en
    MINUSCULES (les noms d'utilisateur GitLab ne sont pas sensibles à la
    casse), préfixe @ toléré, entrées id:<n> appariées sur l'ID numérique
    de l'auteur ;
  - le filtre inline de la sonde : comparaison EXACTE de la chaîne, sans
    minuscules, sans @, sans id:<n> — l'auteur renvoyé par GitLab doit être
    ÉGAL octet pour octet à une entrée de la variable.

Trois sous-cas rendent la sonde STRICTEMENT plus restrictive que le
pipeline : avec un tel écart, todo=false à CHAQUE heure — le run horaire
est sauté en permanence (job vert, ~1 min facturée, Telegram silencieux par
design sur run sauté) et la propriété de poller « l'heure suivante
rattrape » est FAUSSE : une divergence permanente ne se rattrape jamais.
C'est la famille exacte du défaut lot 103 (la sonde ne lançait jamais le
pipeline), passée inaperçue pour les mêmes raisons : les tests lot 90/103
n'ont jamais exercé que la forme minuscule-sans-@-sans-id.

Prouve les 5 manques de l'état lot 108 :
  1. FILTRE-CASSE — exécution réelle de l'étape (faux curl) avec
     ALLOWED_AUTHORS « Bob » et l'auteur GitLab « bob » : todo=false alors
     que le pipeline (issue_trust) accepterait l'issue.
  2. FILTRE-AROBASE — idem avec l'entrée « @alice » (forme tolérée en aval
     par parse_allowlist, qui retire le @) et l'auteur « alice » : todo=false
     au lieu de true.
  3. FILTRE-ID — idem avec l'entrée « id:7 » (forme lot 17 : l'ID numérique
     ne change pas au renommage du compte) et un auteur d'ID 7 : todo=false
     au lieu de true.
  4. GARDE-PARITE-ABSENTE — aucun test n'exécute la sonde ET l'autorité
     issue_trust sur les mêmes cas pour verrouiller leur parité.
  5. CARTE-108-ABSENTE — les cartes .github/workflows/ de AGENTS.md sont
     restées au lot 107 : le lot 108 (export GITHUB_ENV du cache + sonde
     gros corps) n'y est mentionné nulle part (convention des lots
     précédents : chaque lot met à jour la carte des fichiers qu'il touche).

Exécution : python3 scripts/repro_lot109_sonde_filtre_auteurs.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot
            108), 0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule + trois exécutions réelles de l'étape sonde (faux
curl local, aucun réseau, aucun docker, aucun sudo).
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []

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


def _module_de(racine: Path, chemin: str, nom: str):
    """Charge un module DEPUIS L'ARBRE SONDÉ (le repro n'impose rien à
    l'environnement : lecteur lot 102 et autorité issue_trust sont lus dans
    l'arbre, pas dans le dépôt du repro)."""
    module = racine / chemin
    if not module.is_file():
        return None
    spec = importlib.util.spec_from_file_location(nom, module)
    if spec is None or spec.loader is None:
        return None
    vo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vo)
    return vo


def _etape_sonde(racine: Path) -> str:
    lecteur = _module_de(racine, "tests/test_lot101_workflow_pipeline_env.py", "_lecteur_lot109")
    if lecteur is None:
        raise RuntimeError("lecteur lot 102 introuvable dans l'arbre sondé")
    workflow = lecteur._lire_workflow(racine / ".github" / "workflows" / "pipeline.yml")
    sonde = [s for s in workflow["jobs"]["pipeline"]["steps"] if s.get("id") == "sonde"]
    if not sonde:
        raise RuntimeError("étape id: sonde introuvable dans pipeline.yml")
    return sonde[0]["run"]


def _autorite_pipeline(racine: Path):
    """Le verdict AVAL (l'autorité que le pipeline applique) : la chaîne
    exacte de pipeline.py filter_allowed_tasks — config._parse_csv (la
    variable brute devient la liste de l'allowlist) puis issue_trust
    parse_allowlist + is_allowed_user, le module de l'arbre sondé."""
    issue_trust = _module_de(racine, "opencode_pipeline/issue_trust.py", "_issue_trust_lot109")
    if issue_trust is None:
        raise RuntimeError("issue_trust introuvable dans l'arbre sondé")

    def verdict(allowed: str, auteur: dict) -> bool:
        # config.py _parse_csv : strip + minuscules + entrées vides dehors.
        entrees = [p.strip().lower() for p in (allowed or "").split(",") if p.strip()]
        noms, ids = issue_trust.parse_allowlist(entrees)
        return issue_trust.is_allowed_user(auteur, noms, ids)

    return verdict


def _executer_etape(tmp: Path, run: str, corps: str, allowed: str) -> tuple[str, bool]:
    """Exécute POUR DE VRAI le script de l'étape sonde de l'arbre sondé
    (moule repro lot 103/108) : faux curl en tête de PATH (journal des
    arguments + corps servi depuis un fichier), bash -e, GITHUB_OUTPUT
    temporaire. Rend (ligne todo=, étape vivante)."""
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
    proc = subprocess.run(
        ["bash", "-e", "-c", run], cwd=tmp, env=env,
        capture_output=True, text=True, timeout=30,
    )
    vivante = proc.returncode == 0
    todo = ""
    if sortie.exists():
        for ligne in sortie.read_text(encoding="utf-8").splitlines():
            if ligne.startswith("todo="):
                todo = ligne.removeprefix("todo=")
    return todo, vivante


def _cas(id_: str, allowed: str, auteur: dict) -> None:
    """Un sous-cas de divergence : l'étape réelle doit répondre comme
    l'autorité aval (issue_trust) sur le MÊME cas — sinon la sonde est plus
    restrictive que le pipeline et des heures entières sont sautées pour
    toujours."""
    verdict_aval = _AUTORITE(allowed, auteur)
    attendu = "true" if verdict_aval else "false"
    corps = json.dumps([{"author": auteur}])
    with tempfile.TemporaryDirectory() as tmp_str:
        todo, vivante = _executer_etape(Path(tmp_str) / id_, _RUN, corps, allowed)
    constat(
        id_,
        not (vivante and todo == attendu),
        f"étape réelle : vivante={vivante}, todo={todo!r}, attendu (sémantique "
        f"aval issue_trust) {attendu!r} pour ALLOWED_AUTHORS={allowed!r} et "
        f"auteur {auteur!r} — la sonde est plus restrictive que le pipeline : "
        "todo=false à chaque heure, le run horaire est sauté en permanence "
        "(job vert, Telegram silencieux sur run sauté), la propriété de "
        "poller « l'heure suivante rattrape » est fausse",
    )


def main() -> int:
    global _RUN, _AUTORITE

    # --- 1 à 3. Les trois sous-cas de divergence, exécutés pour de vrai ----
    try:
        _RUN = _etape_sonde(RACINE)
        _AUTORITE = _autorite_pipeline(RACINE)
    except Exception as exc:  # structure de l'arbre : le défaut est là
        DEFAUTS.append("SONDE-STRUCTURE")
        print(f"[DÉFAUT] SONDE-STRUCTURE : étape sonde ou autorité illisible : {exc}")
    else:
        # « Bob » vs l'auteur GitLab « bob » — la casse ne doit pas décider.
        _cas("FILTRE-CASSE", "Bob", {"username": "bob", "id": 1})
        # « @alice » — forme tolérée en aval (parse_allowlist retire le @).
        _cas("FILTRE-AROBASE", "@alice", {"username": "alice", "id": 2})
        # « id:7 » — forme lot 17 : l'ID numérique survit au renommage.
        _cas("FILTRE-ID", "id:7", {"username": "renomme", "id": 7})

    # --- 4. GARDE-PARITE-ABSENTE -------------------------------------------
    garde = False
    dossier_tests = RACINE / "tests"
    if dossier_tests.is_dir():
        for probe in sorted(dossier_tests.glob("test_*.py")):
            texte = probe.read_text(encoding="utf-8")
            # Les DEUX bouts de la parité : l'étape sonde du workflow
            # (« id: sonde » / extraction / heredoc PYSONDE — pas la « sonde
            # d'écriture » du précontrôle, homonyme sans rapport) ET
            # l'autorité issue_trust. Un seul des deux ne verrouille rien.
            etape = (
                'get("id") == "sonde"' in texte
                or "id: sonde" in texte
                or "PYSONDE" in texte
            )
            autorite = "is_allowed_user" in texte or "parse_allowlist" in texte
            if etape and autorite:
                garde = True
                break
    constat(
        "GARDE-PARITE-ABSENTE",
        not garde,
        "aucun test n'exécute la sonde ET l'autorité issue_trust sur les "
        "mêmes cas : la parité des sémantiques n'est verrouillée nulle part, "
        "une divergence future repassera inaperçue (la ligne figée par le "
        "test lot 90 vérifie la PRÉSENCE du filtre, pas sa sémantique)",
    )

    # --- 5. CARTE-108-ABSENTE ----------------------------------------------
    cartes = ""
    agents = RACINE / "AGENTS.md"
    if agents.is_file():
        cartes = agents.read_text(encoding="utf-8")
    constat(
        "CARTE-108-ABSENTE",
        "lot 108" not in cartes,
        "les cartes .github/workflows/ de AGENTS.md s'arrêtent au lot 107 : "
        "le lot 108 (export GITHUB_ENV des variables du cache GHA + sonde "
        "gros corps via fichier temporaire) n'y est mentionné nulle part — "
        "la convention des lots précédents tient la carte à jour du fichier "
        "qu'elle décrit",
    )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés sur {RACINE}")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())

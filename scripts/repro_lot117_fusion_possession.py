#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 117 : fusion du pipeline.yml GitHub corrigé
avec l'état lot 115 de l'opérateur).

CONSTAT OPÉRATEUR : le lot 115 (possession cgroup) est appliqué chez lui et
.github/workflows/pipeline.yml a été corrigé directement sur GitHub (avec
Copilot, validé sur un run réel — « les configs sont bons »). La fusion prend
le zip lot 115 comme RÉFÉRENCE et intègre le fichier GitHub, dont la version
porte SIX manques que le lot 117 referme (les quatre régressions Copilot
étaient déjà connues du lot 116 ; les deux autres sont les garanties lot 115
que le fichier GitHub ne porte pas — il dérive d'un état antérieur) :

  - ÉTAT OPÉRATEUR (le fichier GitHub, posé sur un arbre par le script de
    packaging) : 6/6 attendus ;
  - ÉTAT BASE (zip lot 115 de l'opérateur) : 0/6 attendus (le filtre sonde y
    est correct, la porte y est juste, le remède complet, l'auth sans argv,
    la possession et le gardien y sont) ;
  - FUSION (l'arbre courant) : 0/6 attendu.

Prouve les 6 manques (le mécanisme testé est TOUJOURS lu ou exécuté POUR DE
VRAI de l'arbre pointé — le heredoc PYSONDE y est extrait puis EXÉCUTÉ) :
  1. SONDE-FILTRE-BOUCLE — def autorise/filtre DANS la boucle for du heredoc
     PYSONDE : sur une allowlist « alice, id:7 » et une issue dont l'auteur
     est id:7, la sonde exécutée répond false alors que l'autorité aval dit
     true — l'heure est sautée POUR TOUJOURS.
  2. GATE-RESOLVE — « Lance le pipeline » porte `todo != 'resolve'` (toujours
     vrai → job rouge chaque heure, sans rien à faire).
  3. REMÈDE-TRONQUÉ — « la preuve app[...] » (artefact de copier-coller).
  4. SECRET-ARGV — le secret OPENCODE_AUTH_JSON interpolé dans un
     `sudo sh -c` (visible dans /proc/<pid>/cmdline).
  5. POSSESSION-SONDE-ABSENTE — la sonde conteneur n'appelle PAS
     possession_montage() et ne sort JAMAIS en exit 4 : un montage non
     possédé n'est REFUSÉ nulle part (garantie lot 115 perdue).
  6. GARDIEN-VÉRIFICATION-ABSENTS — la préparation n'a NI gardien
     (matérialisation durable systemd-run --slice) NI vérification fail-closed
     du chown (stat lu en retour, ::error:: + exit 1) : un chown perdu pendant
     le build n'est constaté qu'à la toute fin, en exit 1 indistinct
     (garanties lot 115 perdues).

Contrôles : lecture seule + exécutions subprocess locales (heredoc extrait
puis exécuté) — AUCUNE dépendance à root, docker, sudo ni réseau.
Usage : repro_lot117_fusion_possession.py [racine_arbre] (défaut : l'arbre
du dépôt contenant ce script).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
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


def hors_commentaires(texte: str) -> str:
    return "\n".join(li for li in texte.splitlines() if not li.strip().startswith("#"))


def bloc_heredoc(workflow: str, nom: str) -> str:
    marqueur = f"<< '{nom}'"
    debut = workflow.index(marqueur)
    debut = workflow.index("\n", debut) + 1
    fin = workflow.index(f"\n          {nom}\n", debut)
    return textwrap.dedent(workflow[debut:fin])


def blocs_python_c(pas: str) -> list[str]:
    """Les corps python embarqués en `python3 -c "..."` d'un pas (forme lot
    115 : blocs multi-lignes en double guillemets, déséchappés comme bash)."""
    blocs: list[str] = []
    lignes = pas.splitlines()
    i = 0
    while i < len(lignes):
        if lignes[i].strip().startswith("#") or 'python3 -c "' not in lignes[i]:
            i += 1
            continue
        corps: list[str] = []
        j = i + 1
        while j < len(lignes):
            contenu = lignes[j].strip()
            if contenu.startswith('"') or contenu.endswith('"; then') or contenu == '"':
                break
            corps.append(lignes[j])
            j += 1
        blocs.append(textwrap.dedent("\n".join(corps).replace('\\"', '"')))
        i = j + 1 if j < len(lignes) else j
    return blocs


def bloc_sonde_biforme(workflow: str) -> str:
    """Le source de la sonde conteneur, en forme hérédoc (PYPREUVE, lot 116+)
    OU en forme `python3 -c` (lot 115) — le repro reste fidèle aux DEUX
    arbres."""
    pas_debut = workflow.index("Preuve de l'attach cgroup réel")
    pas_fin = workflow.find("\n      - name:", pas_debut)
    pas = workflow[pas_debut: pas_fin if pas_fin != -1 else len(workflow)]
    if "<< 'PYPREUVE'" in pas:
        return bloc_heredoc(pas, "PYPREUVE")
    return blocs_python_c(pas)[1]


def exec_filtre(corps: str, issues: list, allowed: str) -> str:
    """Exécute le corps PYSONDE sur un fichier réponse (contrat du run réel :
    REPONSE_FICHIER + ALLOWED_AUTHORS, verdict sur stdout)."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fichier:
        json.dump(issues, fichier)
        chemin = fichier.name
    try:
        r = subprocess.run(
            [sys.executable, "-"],
            input=corps,
            capture_output=True,
            text=True,
            timeout=30,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "REPONSE_FICHIER": chemin, "ALLOWED_AUTHORS": allowed},
        )
        return r.stdout.strip() if r.returncode == 0 else f"<échec {r.returncode}>"
    finally:
        os.unlink(chemin)


def _fin_de_boucle(lignes: list[str], debut: int) -> int:
    """La première ligne APRÈS le corps de la boucle for (indentation <=)."""
    niveau = len(lignes[debut]) - len(lignes[debut].lstrip())
    for j in range(debut + 1, len(lignes)):
        if not lignes[j].strip():
            continue
        if len(lignes[j]) - len(lignes[j].lstrip()) <= niveau:
            return j
    return len(lignes)


def pas_par_prefixe(workflow: str, prefixe: str) -> str:
    debut = workflow.index(f"- name: {prefixe}")
    fin = workflow.find("\n      - name:", debut)
    return workflow[debut: fin if fin != -1 else len(workflow)]


def main() -> int:
    workflow = lire(".github/workflows/pipeline.yml")
    operations = hors_commentaires(workflow)

    # 1. SONDE-FILTRE-BOUCLE ----------------------------------------------------
    try:
        corps = bloc_heredoc(workflow, "PYSONDE")
        lignes = corps.splitlines()
        boucle = next(i for i, li in enumerate(lignes) if li.strip().startswith("for entree in entrees:"))
        definition = next(i for i, li in enumerate(lignes) if li.strip().startswith("def autorise("))
        niveau_def = len(lignes[definition]) - len(lignes[definition].lstrip())
        niveau_boucle = len(lignes[boucle]) - len(lignes[boucle].lstrip())
        dans_boucle = definition < _fin_de_boucle(lignes, boucle) or niveau_def > niveau_boucle
        verdict = exec_filtre(corps, [{"author": {"username": "eve", "id": 7}}], "alice, id:7")
        autorite = "true"  # issue_trust : ids={7} complets avant filtrage → eve gardée
        constat(
            "SONDE-FILTRE-BOUCLE",
            dans_boucle or verdict != autorite,
            f"def autorise/filtre dans la boucle (niveau {niveau_def} > {niveau_boucle}) "
            f"et/ou la sonde exécutée répond {verdict!r} là où l'autorité aval dit "
            f"{autorite!r} (allowlist « alice, id:7 », auteur id:7) — l'heure est "
            "sautée POUR TOUJOURS (filtrage cumulatif sur ensembles partiels)",
        )
    except (ValueError, StopIteration) as err:
        constat("SONDE-FILTRE-BOUCLE", True, f"heredoc PYSONDE inexploitable : {err}")

    # 2. GATE-RESOLVE -----------------------------------------------------------
    porte = "steps.sonde.outputs.todo != 'resolve'" in operations
    constat(
        "GATE-RESOLVE",
        porte,
        "l'étape « Lance le pipeline » porte `todo != 'resolve'` — TOUJOURS vrai : "
        "elle partirait MÊME quand la sonde saute le run (checkout sauté → "
        "docker-compose.egress.yml absent) → job rouge chaque heure, sans rien à faire",
    )

    # 3. REMÈDE-TRONQUÉ ---------------------------------------------------------
    tronque = "la preuve app[...]" in workflow
    complet = "le service a peut-être été renommé" in workflow
    constat(
        "REMÈDE-TRONQUÉ",
        tronque or not complet,
        "le message « service 'pipeline' ABSENT … » est tronqué (« la preuve "
        "app[...] », artefact de copier-coller) ou son remède complet est absent "
        "— un diagnostic destiné à l'opérateur doit se lire",
    )

    # 4. SECRET-ARGV ------------------------------------------------------------
    auth_run = hors_commentaires(pas_par_prefixe(workflow, "Auth opencode"))
    argv_secret = "sudo sh -c" in auth_run
    constat(
        "SECRET-ARGV",
        argv_secret,
        "l'étape auth interpole le secret dans un `sudo sh -c \"printf '%s' "
        "\\\"$OPENCODE_AUTH_JSON\\\" …\"` : la valeur apparaît dans "
        "/proc/<pid>/cmdline (lisible par tous), contre la règle d'en-tête du "
        "workflow — l'écriture passe par un builtin (printf) + RUNNER_TEMP "
        "(hors workspace) + `sudo install` (hors argv)",
    )

    # 5. POSSESSION-SONDE-ABSENTE ----------------------------------------------
    try:
        sonde = bloc_sonde_biforme(workflow)
        possede = "possession_montage(" in sonde and "SystemExit(4)" in sonde
        constat(
            "POSSESSION-SONDE-ABSENTE",
            not possede,
            "la sonde conteneur n'appelle PAS cgroups.possession_montage() (ou "
            "n'a pas d'exit 4) : un montage non possédé n'est REFUSÉ nulle part "
            "avant l'attach — garantie lot 115 perdue (le chown perdu pendant le "
            "build n'apparaît qu'en EACCES indistinct)",
        )
    except (ValueError, IndexError) as err:
        constat("POSSESSION-SONDE-ABSENTE", True, f"sonde conteneur inexploitable : {err}")

    # 6. GARDIEN-VÉRIFICATION-ABSENTS -------------------------------------------
    prep = hors_commentaires(pas_par_prefixe(workflow, "Prépare le sous-arbre cgroup délégué"))
    gardien = "systemd-run --unit=opencode-agent-keeper" in prep
    verification = "uid_procs=$(sudo stat -c %u" in prep and "La préparation n'a pas pu donner le sous-arbre" in prep
    constat(
        "GARDIEN-VÉRIFICATION-ABSENTS",
        not (gardien and verification),
        "la préparation n'a NI gardien (systemd-run --slice, matérialisation "
        "DURABLE — « systemctl start » sur une slice n'est pas fiable, systemd "
        "recycle une slice redevenue vide) NI vérification fail-closed du chown "
        "(stat lu en retour, ::error:: + exit 1) — garanties lot 115 perdues",
    )

    print(f"\n{len(DEFAUTS)}/6 défauts prouvés")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())

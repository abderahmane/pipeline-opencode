#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 110 : le job pipeline clone les repos avant le
précontrôle) — état lot 109.

DÉFAUT (constat opérateur « Précontrôle (--check-config dans le réseau
filtré) : KO sur github ») : l'étape « Précontrôle » du job `pipeline` de
.github/workflows/pipeline.yml échoue sur GitHub. Sur un runner neuf, ./data
(monté sur /data) est VIDE après le checkout — et le pipeline NE CLONE JAMAIS
les repos lui-même (contrat README : « il ne réécrit pas .git/config et ne
reclone pas vos repos » ; au run, repos absents = issue missing_repos, échec
fermé). Le check CRITIQUE « Repos présents dans DATA_DIR » de --check-config
échoue donc TOUJOURS : `❌ Repos présents dans DATA_DIR — manquant(s) : [...]`
+ exit 1. Le commentaire SÉCURITÉ du workflow affirmait « Les repos GitLab
gérés sont clonés par le pipeline lui-même » — prémisse fausse dormie depuis
le lot 88, masquée par la sonde morte sur les gros corps (le run
n'atteignait plus le précontrôle ; le lot 108 l'a réparée et le défaut est
apparu). Aggravant : sans mkdir préalable, docker aurait créé data/ en
root:root au montage et le conteneur (USER node, uid 1000) n'aurait pu RIEN
écrire (sonde du check-config comprise).

Prouve les 5 manques de l'état lot 109 :
  1. PREMISE-CLONE-MENTEUR — le commentaire SÉCURITÉ du workflow affirme que
     les repos « sont clonés par le pipeline lui-même » alors qu'aucun
     `git clone` n'existe dans le code du pipeline (balayage) et qu'aucune
     étape du workflow ne peuple data/.
  2. PRECONTRÔLE-KO-RUNNER-NEUF — exécution réelle de `python3 main.py
     --check-config` sur l'environnement d'un runner neuf (data/ vide,
     hermétique, hors réseau) : « ❌ Repos présents dans DATA_DIR » + exit 1 —
     ET le workflow ne fournit AUCUN geste pour peupler data/ avant le
     précontrôle. (La cure est démontrée : avec le résultat du geste de
     clonage, la même ligne passe verte.)
  3. DATADIR-ROOT — rien ne crée data/ avant le premier `docker compose` ni
     ne l'aligne sur l'uid du conteneur : docker créerait data/ en root:root
     et le conteneur (USER node, uid 1000 — lu du Dockerfile) ne pourrait
     rien écrire (sonde mkstemp du check-config comprise).
  4. RUN-AVAL-MISSING-REPOS — même en franchissant le précontrôle, le run
     aval refuse de lancer quoi que ce soit sans repos (pipeline.py :
     _blank_outcome("missing_repos"), échec fermé) — et le workflow n'a
     aucun geste de clonage pour l'éviter.
  5. DOC-GUIDE-MUETTE — GUIDE_EXPLOITATION.md § 7 ne nomme ni la ligne
     « Repos présents dans DATA_DIR » ni le lot 110 : un opérateur qui lit
     le précontrôle rouge ne trouve pas son cas.

Exécution : python3 scripts/repro_lot110_clone_repos_runner.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot
            109), 0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule + deux exécutions réelles de main.py
--check-config (hermétiques, hors réseau : token vide → le check GitLab
échoue court sans appel ; proxy absent → le filtrage est neutralisé hors du
réseau egress, comme le veut l'honnêteté du constat) + création d'un dépôt
git local d'amorce (git disponible). Aucun docker, aucun sudo.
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

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def lire(chemin: str) -> str:
    return (RACINE / chemin).read_text(encoding="utf-8")


def _workflow() -> str:
    return lire(".github/workflows/pipeline.yml")


def _etape_clone(texte_workflow: str) -> str | None:
    """Le corps `run:` de l'étape « Clone les repos » si elle existe (extraction
    par lignes : le nom de l'étape, puis le bloc run: jusqu'à la prochaine
    étape au même niveau)."""
    lignes = texte_workflow.splitlines()
    debut = None
    for i, ligne in enumerate(lignes):
        if ligne.strip().startswith("- name: Clone les repos dans data/"):
            debut = i
            break
    if debut is None:
        return None
    corps: list[str] = []
    lance = False
    for ligne in lignes[debut + 1:]:
        if ligne.strip().startswith("- name:") and lance:
            break
        if ligne.strip() == "run: |":
            lance = True
            continue
        if lance:
            corps.append(ligne)
    if not lance:
        return None
    return "\n".join(corps)


def _check_config(tmp: Path, data: Path) -> subprocess.CompletedProcess[str]:
    """Exécute POUR DE VRAI le précontrôle de l'ARBRE SONDÉ, sur l'environnement
    d'un runner neuf : DATA_DIR sur data/ (vide ou peuplé par le geste de
    clonage simulé), token vide (échec court, sans réseau), proxy absent
    (neutralisation honnête hors du réseau egress)."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp / "home"),
        "TMPDIR": str(tmp),
        "DATA_DIR": str(data),
        "GITLAB_REPOS": "repo-demo:node",
        "GITLAB_TOKEN": "",
        "GITLAB_URL": "https://gitlab.com",
        "GITLAB_NAMESPACE": "groupe",
        "GITLAB_TASKS_PROJECT": "taches",
        "ALLOWED_AUTHORS": "bob",
        "MODEL_DEV": "modele-test",
        "MODEL_FIX": "modele-test",
        "GIT_DEFAULT_BRANCH": "main",
    }
    (tmp / "home").mkdir(exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "main.py", "--check-config"], cwd=RACINE, env=env,
        capture_output=True, text=True, timeout=180,
    )


def _peuple(data: Path) -> None:
    """Le RÉSULTAT du geste de clonage (aucun réseau) : un dépôt git à la
    racine de data/repo-demo, avec refs/remotes/origin/main présente — le
    check-config sans token vérifie la branche en local."""
    repo = data / "repo-demo"
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-q", "-b", "main", str(repo)],
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "--allow-empty", "-q", "-m", "amorce"],
        ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, timeout=30)


def main() -> int:
    if not (RACINE / "pyproject.toml").is_file():
        print(f"racine invalide (pyproject.toml absent) : {RACINE}", file=sys.stderr)
        return 2

    workflow = _workflow()
    etape_clone = _etape_clone(workflow)

    # --- 1. La prémisse menteuse -------------------------------------------------
    code_clone_jamais = any(
        "git clone" not in (RACINE / "opencode_pipeline" / src.name).read_text(encoding="utf-8")
        for src in sorted((RACINE / "opencode_pipeline").glob("*.py"))
    )
    premise = (
        "sont clonés par le" in workflow
        and code_clone_jamais
        and etape_clone is None
    )
    constat(
        "PREMISE-CLONE-MENTEUR",
        premise,
        "le commentaire SÉCURITÉ du workflow affirme « Les repos GitLab gérés "
        "sont clonés par le pipeline lui-même » alors qu'AUCUN git clone "
        "n'existe dans opencode_pipeline/*.py et qu'aucune étape du workflow "
        "ne peuple data/ — le job pipeline est né avec une prémisse fausse "
        "(dormie depuis le lot 88, masquée par la sonde morte sur les gros "
        "corps : le run n'atteignait plus le précontrôle)",
    )

    # --- 2. Le précontrôle KO sur un runner neuf (exécution réelle) --------------
    symptome = cure = None
    if (RACINE / "main.py").is_file():
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            data = tmp / "data"
            avant = _check_config(tmp, data)
            symptome = (
                avant.returncode == 1
                and "❌ Repos présents dans DATA_DIR" in avant.stdout
                and "Au moins un check CRITIQUE a échoué" in avant.stdout
            )
            _peuple(data)  # le résultat du geste de clonage
            apres = _check_config(tmp, data)
            cure = (
                "✅ Repos présents dans DATA_DIR" in apres.stdout
                and "✅ Dépôt git 'repo-demo'" in apres.stdout
            )
    constat(
        "PRECONTRÔLE-KO-RUNNER-NEUF",
        bool(symptome and not cure or symptome and etape_clone is None),
        f"exécution réelle du précontrôle sur un runner neuf : symptome="
        f"{symptome} (« ❌ Repos présents dans DATA_DIR » + exit 1 — le constat "
        f"opérateur), la même ligne passe verte avec le résultat du geste de "
        f"clonage (cure={cure}) — c'est bien la SEULE chose qui manquait au "
        f"runner ; et le workflow ne fournit AUCUNE étape pour la faire "
        f"(etape_clone={'absente' if etape_clone is None else 'présente'})",
    )

    # --- 3. data/ root:root — l'uid du conteneur ne peut rien écrire -------------
    dockerfile = lire("Dockerfile") if (RACINE / "Dockerfile").is_file() else ""
    datadir = etape_clone is None or (
        "mkdir -p data" not in etape_clone or "chown -R 1000:1000 data" not in etape_clone
    )
    constat(
        "DATADIR-ROOT",
        datadir,
        "rien ne crée data/ avant le premier docker compose ni ne l'aligne "
        "sur l'uid du conteneur — docker créerait data/ en root:root au "
        "montage et le conteneur (USER node, uid 1000 — lu du Dockerfile : "
        f"{'USER node' in dockerfile}) ne pourrait RIEN écrire : sonde "
        "mkstemp du check-config, verrou, logs, clones",
    )

    # --- 4. Le run aval refuserait de toute façon --------------------------------
    pipeline_py = lire("opencode_pipeline/pipeline.py")
    refus = '_blank_outcome("missing_repos")' in pipeline_py
    constat(
        "RUN-AVAL-MISSING-REPOS",
        refus and etape_clone is None,
        "le run aval refuse les repos absents (pipeline.py : "
        "_blank_outcome(\"missing_repos\"), échec fermé — INVARIANT intouché) "
        "et le workflow n'a AUCUN geste de clonage pour le nourrir : même "
        "sans le précontrôle, le job ne lancerait rien",
    )

    # --- 5. Le GUIDE ne nomme pas le cas ------------------------------------------
    guide = lire("GUIDE_EXPLOITATION.md") if (RACINE / "GUIDE_EXPLOITATION.md").is_file() else ""
    constat(
        "DOC-GUIDE-MUETTE",
        not ("lot 110" in guide and "Repos présents dans DATA_DIR" in guide),
        "GUIDE_EXPLOITATION.md § 7 ne nomme ni la ligne exacte du "
        "précontrôle (« Repos présents dans DATA_DIR ») ni le lot 110 : "
        "l'opérateur qui lit l'étape rouge ne trouve pas son cas ni son geste",
    )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés sur {RACINE}")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Debug : reproduit l'appel OpenCode fait par le pipeline pour une tâche donnée
(même code, même prompt réel), avec sortie complète non tronquée.

Usage :
  python3 debug_task.py <row_number>             # exécute la tâche
  python3 debug_task.py <row_number> --no-run    # affiche juste le prompt avant/après nettoyage
  python3 debug_task.py <row_number> --force     # lance même si le repo a des modifications non commitées

Exemple : python3 debug_task.py 9

ATTENTION — contrairement au pipeline, ce script ne fait NI checkout de la
branche de la tâche NI merge de main : l'IA travaille directement sur la
branche COURANTE du repo (affichée avant le lancement). Pour ne pas mélanger
ses modifications avec un travail en cours, il refuse de tourner si le repo a
des changements non commités (sauf --force). Le log est écrit dans le dossier
des logs du pipeline (visible dans log-viewer.js, sous un nom unique run-<id>-debug_<N>-....log).

Lot 29 : ce script applique désormais les mêmes garde-fous que le pipeline —
respect de ALLOWED_AUTHORS (le prompt d'un auteur non autorisé ne doit pas
 devenir une exécution IA sous prétexte de debug), confinement du dépôt via
_repo_dir_problem(), verrou anti-exécution concurrente (aucune IA pendant un
run du pipeline) et refus en mono-conteneur si la protection /proc est
indisponible (contournement explicite : ALLOW_UNPROTECTED_PROC=true).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from opencode_pipeline import agent_runner
from opencode_pipeline.config import Config
from opencode_pipeline.config_check import check_profile_enforcement
from opencode_pipeline.ecc import augment_prompt_with_ecc, run_task_kwargs
from opencode_pipeline.git_ops import (
    GitCommandError,
    UnsafeGitConfig,
    assert_safe_git_config,
    redact_text,
    run,
)
from opencode_pipeline.gitlab_client import GitLabClient, issue_to_task
from opencode_pipeline.hardening import (
    deny_proc_inspection,
    proc_protection_refusal,
    untrusted_env,
)
from opencode_pipeline.lock import acquire_lock, release_lock
from opencode_pipeline.opencode_runner import run_task, sanitize_prompt
from opencode_pipeline.pipeline import _repo_dir_problem, filter_allowed_tasks
from opencode_pipeline.run_logs import allocate_log


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Exécute une tâche du pipeline isolément, hors pipeline, avec sortie complète.",
    )
    parser.add_argument("row_number", type=int, help="numéro de l'issue GitLab (status::todo) à exécuter")
    parser.add_argument(
        "--no-run", action="store_true",
        help="affiche le prompt avant/après nettoyage sans appeler OpenCode",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="lance l'IA même si le repo a des modifications non commitées",
    )
    return parser.parse_args(argv)


def _current_branch(repo_dir: Path) -> str:
    result = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, may_fail=True)
    return result.stdout.strip() if result.ok else "?"


def _uncommitted_changes(repo_dir: Path) -> list[str] | None:
    """Lignes de `git status --porcelain` ; None si l'état n'a pas pu être lu
    (par exemple parce que ce n'est pas un dépôt git).
    Lot 74 : `git status` peut lancer les filtres clean d'un fichier modifié —
    sur un dépôt laissé par un run antérieur interrompu, un `filter.*` posé par
    l'IA est REFUSÉ avant (état illisible : l'opérateur voit le refus, rien n'est
    exécuté) et la commande reçoit un environnement sans secrets."""
    try:
        assert_safe_git_config(repo_dir)   # lot 74 : status peut lancer un filtre clean
    except (UnsafeGitConfig, GitCommandError) as exc:
        print(f".git/config suspect dans {repo_dir} — état git non lu, rien n'est exécuté : "
              f"{redact_text(str(exc))}")
        return None
    result = run(["git", "status", "--porcelain"], cwd=repo_dir, may_fail=True, env=untrusted_env())
    if not result.ok:
        return None
    return [line for line in result.stdout.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    row_number: int = args.row_number

    config = Config()
    # Lot 50 : le profil de sécurité est appliqué ICI, avant TOUT accès GitLab —
    # debug_task (lecture des issues, lancement IA) ne doit pas devenir le chemin
    # qui contourne le précontrôle du pipeline. Un manquement critique refuse.
    refus_profil = [r for r in check_profile_enforcement(config) if not r.ok and r.critical]
    if refus_profil:
        print(f"Refus (SECURITY_PROFILE={config.security_profile}) — protections obligatoires manquantes :")
        for r in refus_profil:
            print(f"  - {r.label} : {r.detail}")
        return 1
    gitlab = GitLabClient(config.gitlab_token, base_url=config.gitlab_base_url)

    issues = gitlab.list_todo_issues(config.tasks_project)
    tasks = [t for t in (issue_to_task(i) for i in issues) if t]
    # Lot 29 (R2) : même contrôle d'auteurs que le pipeline (filter_allowed_tasks).
    # Liste vide = pas de filtre, comme le pipeline.
    tasks, _rejected = filter_allowed_tasks(tasks, config.allowed_authors)
    task = next((t for t in tasks if t["row_number"] == row_number), None)

    if task is None:
        filtered = " (contrôle ALLOWED_AUTHORS appliqué)" if config.allowed_authors else ""
        print(f"Tâche ligne {row_number} introuvable parmi les issues status::todo actuelles{filtered}.")
        print("Lignes disponibles :", [t["row_number"] for t in tasks])
        return 1

    print("=" * 70)
    print(f"Repo(s)      : {task['Repo']}")
    print(f"Groupe       : {task['Groupe']!r}")
    print(f"Description  : {task['Description']!r}")
    print(f"Longueur du prompt : {len(task['Prompt'])} caractères")
    print("=" * 70)
    print("--- PROMPT BRUT (tel que reçu de GitLab) ---")
    print(repr(task["Prompt"]))
    print()

    prompt_nettoye = sanitize_prompt(task["Prompt"])
    if prompt_nettoye == task["Prompt"]:
        print("--- NETTOYAGE : aucun changement (prompt déjà propre) ---")
    else:
        print("--- PROMPT APRÈS sanitize_prompt() ---")
        print(repr(prompt_nettoye))
        print()
        print("--- CARACTÈRES RETIRÉS/REMPLACÉS ---")
        avant, apres = set(task["Prompt"]), set(prompt_nettoye)
        for c in sorted(avant - apres):
            print(f"  {c!r} (U+{ord(c):04X})")
    print("=" * 70)

    if args.no_run:
        print("(--no-run : OpenCode non appelé)")
        return 0

    repo_name = task["Repo"].split(",")[0].strip()
    # Lot 29 (R2) : même confinement que le pipeline (_repo_dir_problem) — nom simple,
    # présent dans GITLAB_REPOS, dossier direct de DATA_DIR, pas un lien symbolique.
    # Avant le lot 29, le chemin était reconstruit par concaténation du label issue.
    problem = _repo_dir_problem(config, repo_name)
    if problem:
        print(f"Repo refusé (confinement) : {repo_name!r} — {problem}")
        return 1
    repo_dir = config.data_dir / repo_name
    if not repo_dir.is_dir():
        print(f"Repo introuvable : {repo_dir}")
        return 1

    changes = _uncommitted_changes(repo_dir)
    if changes is None and not args.force:
        print(f"Impossible de lire l'état git de {repo_dir} (ce n'est pas un dépôt git ?). Utilise --force pour passer outre.")
        return 1
    print(f"Branche courante : {_current_branch(repo_dir)} (aucun checkout ni merge de main n'est fait par ce script)")
    if changes and not args.force:
        print(f"⚠️  {len(changes)} modification(s) non commitée(s) dans {repo_dir} :")
        for line in changes[:10]:
            print(f"    {line}")
        if len(changes) > 10:
            print(f"    ... et {len(changes) - 10} autre(s)")
        print("Refus de lancer l'IA par-dessus : elle y mêlerait ses modifications aux vôtres.")
        print("Commite ou stashe d'abord, ou relance avec --force.")
        return 1

    # Lot 29 (R2) : le debug partage le verrou du pipeline — aucune IA lancée en
    # parallèle d'un run (même repo, même DATA_DIR, même boucle de correction).
    acquired, lock_msg = acquire_lock(config.lock_file, stale_minutes=config.lock_stale_minutes)
    if not acquired:
        print(f"Refus de lancer l'IA : {lock_msg}. Un run du pipeline (ou un autre debug) est en cours.")
        return 1
    try:
        log_file = allocate_log(config.log_dir, f"debug_{row_number}", issue=row_number, repo=repo_name, phase="debug")
        if not deny_proc_inspection():
            # Lot 29 (R1) : même décision que main.py — refus en mono-conteneur.
            refusal = proc_protection_refusal(
                agent_mode=bool(agent_runner.agent_url()),
                allow_unprotected=config.allow_unprotected_proc,
            )
            if refusal is None:
                print("⚠️  Protection /proc indisponible : risque accepté (mode agent ou ALLOW_UNPROTECTED_PROC=true).")
            else:
                print(f"Refus de lancer l'IA : {refusal} (service agent lot 16, ou "
                      "ALLOW_UNPROTECTED_PROC=true pour accepter explicitement le risque).")
                return 1
        print(f"Exécution dans {repo_dir} avec le modèle {config.model_dev}...")
        print(f"Log en direct : {log_file}")
        prompt = augment_prompt_with_ecc(task["Prompt"], config)  # comme le pipeline (no-op si ECC désactivé)
        if prompt != task["Prompt"]:
            print("Directives ECC ajoutées au prompt (ECC_ENABLED=true).")
        exit_code, output = run_task(
            repo_dir, prompt, config.model_dev, config.timeout_dev_sec, log_file, **run_task_kwargs(config),
        )

        print("=" * 70)
        print(f"EXIT CODE : {exit_code}")
        print("--- SORTIE COMPLÈTE ---")
        print(output)
        return 0
    finally:
        release_lock(config.lock_file)


if __name__ == "__main__":
    sys.exit(main())

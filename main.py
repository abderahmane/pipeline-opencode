#!/usr/bin/env python3
"""Point d'entrée : `python main.py` (ou via cron/systemd).

Usage :
  python3 main.py                # traitement normal (sélection automatique du lot)
  python3 main.py --issue 12     # force le traitement de la tâche #12 uniquement
  python3 main.py --issue 12 --resume
                                 # REPRISE de la tâche #12 (lot 32) : même branche
                                 # que le run précédent, prompt enrichi du travail
                                 # déjà fait, tests, commit, MR réutilisée si ouverte
  python3 main.py --task-file CHEMIN
                                 # exécute UNE tâche depuis un fichier (lot interne 49,
                                 # L41-0) en LIVRAISON LOCALE : aucun push, aucune MR,
                                 # aucun appel au client GitLab ; résultats dans
                                 # results/<id>/ (rapport + patch). GITLAB_TOKEN n'est
                                 # pas exigé si les dépôts sont déjà clonés.
  python3 main.py --task-file CHEMIN --publish
                                 # même tâche fichier, mais la branche est POUSSÉE et la MR
                                 # (GitLab) ou la PR (GitHub) OUVERTE ; notes et statuts
                                 # restent dans results/<id>/report.md (aucun tracker contacté)
  python3 main.py --task-file CHEMIN --repo NOM
                                 # mêmes règles ; fournit le(s) repo(s) quand l'en-tête
                                 # du fichier n'en indique pas (répétable)
  python3 main.py --check-config # valide la config (tokens, GitLab, Telegram,
                                  # repos, outils) sans rien exécuter ni modifier
  python3 main.py --history      # affiche les 10 derniers runs et quitte
  python3 main.py --history 30   # affiche les 30 derniers runs et quitte
  python3 main.py --stats        # statistiques agrégées sur les 7 derniers jours
  python3 main.py --stats 30     # statistiques agrégées sur les 30 derniers jours

Codes de sortie : 0 succès (ou rien à faire) · 1 config invalide / erreur
inattendue · 2 proxy egress requis absent · 3 run non réussi · 4 précontrôle
critique ou protection /proc (lot 29) · 5 tâche fichier refusée (validation
--task-file, lot interne 49).
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import signal
import sys

try:
    from dotenv import load_dotenv  # optionnel : pip install python-dotenv
    load_dotenv()
except ImportError:
    pass

from opencode_pipeline import agent_runner, history
from opencode_pipeline.config import Config
from opencode_pipeline.config_check import run_all_checks
from opencode_pipeline.egress import proxy_url
from opencode_pipeline.hardening import deny_proc_inspection, proc_protection_refusal
from opencode_pipeline.local_delivery import LocalDelivery
from opencode_pipeline.logging_setup import configure_logging
from opencode_pipeline.output_redaction import redact_known
from opencode_pipeline.pipeline import run_pipeline
from opencode_pipeline.resources import format_bytes
from opencode_pipeline.runtime_guard import require_v1
from opencode_pipeline.startup_check import run_startup_checks
from opencode_pipeline.task_file import TaskFileError, load_task_file
from opencode_pipeline.timeutil import parse_utc


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pipeline OpenCode : issues GitLab → merge requests testées.")
    parser.add_argument(
        "--issue", type=int, default=None, metavar="N",
        help="Traite uniquement la tâche (issue GitLab) numéro N, en ignorant son Groupe éventuel.",
    )
    parser.add_argument(
        "--resume", action="store_true",
        help="Avec --issue N : REPRISE de la tâche N (lot 32). Réutilise la branche du run "
             "précédent (historique, sinon branche déterministe feat_resume_issueN), envoie à l'IA "
             "le travail déjà présent sur la branche (commits + diff), puis tests, commit, push — "
             "la MR ouverte existante est réutilisée au lieu d'en créer un doublon.",
    )
    parser.add_argument(
        "--task-file", default=None, metavar="CHEMIN",
        help="Exécute UNE tâche depuis un fichier (en-tête repos/groupe entre deux ---, "
             "puis ## Description et ## Prompt) en livraison locale : aucun push, aucune "
             "MR, aucun appel GitLab. Validation stricte AVANT tout démarrage (fichier "
             "régulier non vide, UTF-8, plafond TASK_FILE_MAX_BYTES, chemin sous le "
             "répertoire courant ou TASKS_DIR, repos configurés et clonés). Lot interne 49.",
    )
    parser.add_argument(
        "--publish", action="store_true",
        help="Avec --task-file : au lieu de la livraison locale, pousse la branche et ouvre la MR (GitLab) ou la PR "
             "(GitHub, repos de GITHUB_REPOS). Les notes et statuts restent dans results/<id>/report.md "
             "(aucun tracker d'issues contacté). Exige GITLAB_TOKEN / GITHUB_TOKEN selon les repos de la tâche.",
    )
    parser.add_argument(
        "--repo", action="append", default=None, metavar="NOM",
        help="Avec --task-file : repo visé quand l'en-tête du fichier n'en indique pas "
             "(répétable : --repo a --repo b).",
    )
    parser.add_argument(
        "--check-config", action="store_true",
        help="Valide la configuration (tokens, accès GitLab/Telegram, repos, outils) et quitte, "
             "sans exécuter le pipeline ni rien modifier.",
    )
    parser.add_argument(
        "--history", type=int, nargs="?", const=10, default=None, metavar="N",
        help="Affiche les N derniers runs (défaut 10) et quitte, sans rien exécuter.",
    )
    parser.add_argument(
        "--stats", type=int, nargs="?", const=7, default=None, metavar="DAYS",
        help="Affiche des statistiques agrégées sur les DAYS derniers jours (défaut 7) et quitte.",
    )
    args = parser.parse_args()
    if args.resume and args.issue is None:
        parser.error("--resume nécessite --issue N (l'issue à reprendre)")
    if args.publish and args.task_file is None:
        parser.error("--publish nécessite --task-file (tâche décrite par un fichier)")
    if args.task_file is not None:
        conflits = [nom for nom, actif in (
            ("--issue", args.issue is not None),
            ("--resume", args.resume),
            ("--check-config", args.check_config),
            ("--history", args.history is not None),
            ("--stats", args.stats is not None),
        ) if actif]
        if conflits:
            parser.error(f"--task-file est incompatible avec : {', '.join(conflits)}")
    return args


def run_check_config(config: Config) -> int:
    print("=" * 70)
    print("VALIDATION DE LA CONFIGURATION")
    print("=" * 70)

    results = run_all_checks(config)
    critical_failed = False

    for r in results:
        # Lot 50 : les détails affichés passent par la redaction — un secret mal
        # classé (ex. collé dans une variable de réglage) ne doit jamais finir
        # dans la sortie de --check-config.
        detail = redact_known(r.detail, os.environ)
        icon = "✅" if r.ok else ("⚠️ " if not r.critical else "❌")
        print(f"{icon} {r.label}" + (f" — {detail}" if detail else ""))
        if not r.ok and r.critical:
            critical_failed = True

    print("=" * 70)
    if critical_failed:
        print("💥 Au moins un check CRITIQUE a échoué — corrige avant de lancer un run réel.")
        return 1
    warnings = [r for r in results if not r.ok and not r.critical]
    if warnings:
        print(f"✅ Tous les checks critiques passent ({len(warnings)} avertissement(s) non bloquant(s) ci-dessus).")
    else:
        print("🎉 Tous les checks passent — la configuration est prête pour un run réel.")
    return 0


_OUTCOME_ICONS = {
    "completed": "✅",
    "no_repos_to_test": "⚠️",
    "no_tasks": "➖",
    "locked": "🔒",
    "missing_repos": "❌",
    "no_valid_branches": "❌",
    "invalid_repos": "❌",
    "target_not_found": "❌",
    "interrupted": "⏸️",
    "error": "💥",
}


def _mem(r: dict) -> str:
    peak = r.get("memory_peak_bytes")
    return f" mém={format_bytes(peak)}" if isinstance(peak, int) and peak > 0 else ""


def _shield(r: dict) -> str:
    s = r.get("agentshield")
    if not isinstance(s, dict):
        return ""
    blocked = f" ⛔{s['blocked']}" if s.get("blocked") else ""
    return f" shield={s.get('critical', 0)}C/{s.get('high', 0)}H{blocked}"


def run_history(config: Config, limit: int) -> int:
    records = history.read_records(config, limit=limit)
    if not records:
        print("Aucun run enregistré pour l'instant.")
        return 0

    print(f"=== {len(records)} dernier(s) run(s) (du plus ancien au plus récent) ===\n")
    for r in records:
        icon = _OUTCOME_ICONS.get(r.get("outcome", ""), "?")
        started = r.get("started_at", "?")[:19].replace("T", " ")
        target = f" [--issue {r['target_issue']}]" if r.get("target_issue") else ""
        dry = " [DRY-RUN]" if r.get("dry_run") else ""
        print(
            f"{icon} {started} — {r.get('outcome', '?'):<18} "
            f"({r.get('duration_sec', 0):>6.1f}s) "
            f"tâches={r.get('tasks_ok', 0)}✓/{r.get('tasks_ko', 0)}✗{target}{dry}{_mem(r)}{_shield(r)}"
        )
        for rr in r.get("repo_results", []):
            mr = f" → {rr['mr_url']}" if rr.get("mr_url") else ""
            print(f"      · {rr.get('repo_name', '?')} : {rr.get('status', '?')}{mr}"
                  f"{' ⚠️ tests modifiés (auto-correction)' if rr.get('modified_tests') else ''}")
        if r.get("error"):
            print(f"      ⚠ {r['error'][:150]}")
    return 0


def run_stats(config: Config, days: int) -> int:
    all_records = history.read_records(config)
    cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    records = []
    unreadable = 0
    for r in all_records:
        started = parse_utc(r.get("started_at"))
        if started is None:
            unreadable += 1  # date absente, sans fuseau mal formée, ou corrompue : on l'ignore
        elif started >= cutoff:
            records.append(r)

    stats = history.compute_stats(records)
    print(f"=== Statistiques sur les {days} derniers jours ===\n")
    if unreadable:
        print(f"({unreadable} run(s) ignoré(s) : date de début absente ou illisible)\n")
    print(f"Runs total          : {stats['total_runs']}")
    print(f"Runs 'completed'    : {stats['completed_runs']}")
    if stats["success_rate"] is not None:
        print(f"Taux de succès      : {stats['success_rate']:.0f}% (sur les runs 'completed')")
    else:
        print("Taux de succès      : n/a (aucun run 'completed' sur la période)")
    if stats["avg_duration_sec"] is not None:
        print(f"Durée moyenne       : {stats['avg_duration_sec']:.1f}s")
    else:
        print("Durée moyenne       : n/a")
    print(f"Tâches réussies     : {stats['total_tasks_ok']}")
    print(f"Tâches échouées     : {stats['total_tasks_ko']}")
    print(f"MR créées           : {stats['total_mr_created']}")
    if stats["max_memory_peak_bytes"] is not None:
        print(f"Pic mémoire max     : {format_bytes(stats['max_memory_peak_bytes'])} "
              f"(moyenne {format_bytes(stats['avg_memory_peak_bytes'])})")
    print(f"Tests tués (OOM)    : {stats['total_tests_oom']}")
    if stats["shield_runs"]:
        print(f"AgentShield         : {stats['shield_runs']} run(s) scanné(s), "
              f"{stats['total_shield_critical']} critique(s), {stats['total_shield_high']} élevé(s), "
              f"{stats['total_shield_blocked']} repo(s) bloqué(s)")
    return 0


def _install_sigterm_handler() -> None:
    """`docker stop` / `kill` envoie SIGTERM : par défaut Python s'arrête net,
    SANS exécuter les `finally` (verrou jamais libéré, issue restée en
    in_progress, run absent de l'historique). On convertit le signal en
    SystemExit pour que le pipeline nettoie proprement avant de quitter."""
    def _handler(signum: int, frame: object) -> None:
        logging.getLogger(__name__).warning("Signal %s reçu — arrêt propre en cours...", signum)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handler)


def main() -> int:
    try:
        require_v1()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    args = parse_args()

    # LOG_LEVEL=DEBUG dans .env pour voir le détail complet (prompts envoyés à
    # l'IA, sortie brute des commandes git, etc.) — INFO par défaut pour un
    # suivi étape par étape sans être noyé sous le détail.
    # LOG_FORMAT=json pour des logs structurés (ingestion dans un outil
    # d'agrégation externe) au lieu du format texte lisible par défaut.
    log_level = configure_logging()
    logger = logging.getLogger(__name__)

    try:
        config = Config()
    except ValueError as exc:
        logger.error("Configuration invalide : %s", exc)
        return 1

    if args.check_config:
        return run_check_config(config)
    if args.history is not None:
        return run_history(config, args.history)
    if args.stats is not None:
        return run_stats(config, args.stats)

    # Lot interne 49 (L41-0) : tâche fichier en livraison locale. La validation
    # COMPLÈTE du fichier (régularité, taille, encodage, chemin autorisé, repos
    # configurés et clonés) se fait ICI, avant tout démarrage d'agent et toute
    # opération git — un refus sort en code 5, agent non démarré.
    local_task: dict | None = None
    local_sink: LocalDelivery | None = None
    if args.task_file is not None:
        try:
            local_task = load_task_file(config, args.task_file, extra_repos=args.repo)
        except TaskFileError as exc:
            logger.error("Tâche fichier refusée (validation avant tout démarrage) : %s", exc)
            return 5
        if args.publish:
            missing_tokens = sorted({
                ("BITBUCKET_TOKEN" if config.is_bitbucket(r) else
                 "GITHUB_TOKEN" if config.is_github(r) else "GITLAB_TOKEN")
                for r in (x.strip() for x in local_task["Repo"].split(",")) if r and not config.code_remote(r)[1]
            })
            if missing_tokens:
                logger.error("--publish : %s manquant (variable d'environnement) pour les repos de la tâche.",
                             " et ".join(missing_tokens))
                return 1
        local_sink = LocalDelivery(config, task_id=str(local_task["row_number"]), publish=args.publish)
        logger.info(
            "Tâche fichier acceptée : id=%s, repos=%s — %s",
            local_task["row_number"], local_task["Repo"],
            "publication : push de la branche et ouverture de la MR/PR (notes dans le rapport local)" if args.publish
            else "livraison locale (aucun push, aucune MR, aucun appel GitLab)",
        )

    logger.info(
        "Config chargée : repos=%s, model_dev=%s, model_branche=%s, namespace=%s, "
        "tasks_project=%s, dry_run=%s, data_dir=%s, log_level=%s, target_issue=%s, gitlab_url=%s, "
        "security_profile=%s",
        config.repo_names(), config.model_dev, config.model_branche, config.namespace,
        config.tasks_project, config.dry_run, config.data_dir, log_level, args.issue, config.gitlab_base_url,
        config.security_profile,
    )

    # GITLAB_TOKEN n'est exigé que pour le chemin GitLab (collecte d'issues, push,
    # MR) — la livraison locale d'une tâche fichier n'en a pas (dépôts déjà clonés).
    if not config.gitlab_token and local_task is None and config.needs_gitlab:
        logger.error("GITLAB_TOKEN manquant (variable d'environnement).")
        return 1

    if not run_startup_checks(config, gitlab_checks=local_task is None):
        logger.error("Précontrôle critique en échec : aucune tâche démarrée.")
        return 4

    _install_sigterm_handler()
    if config.egress_proxy_required and not proxy_url():   # lot 15
        print("EGRESS_PROXY_REQUIRED=true mais aucun HTTPS_PROXY : run refusé "
              "(README « Réseau sortant filtré »).", flush=True)
        return 2
    if not deny_proc_inspection():
        # Lot 29 (R1) : en mono-conteneur, un échec de la protection /proc REFUSE le run
        # (avant : simple avertissement, le pipeline tournait avec ses secrets lisibles).
        refusal = proc_protection_refusal(
            agent_mode=bool(agent_runner.agent_url()),
            allow_unprotected=config.allow_unprotected_proc,
        )
        if refusal is None:
            logger.warning(
                "Protection /proc indisponible sur cette plateforme : risque accepté "
                "(mode agent ou ALLOW_UNPROTECTED_PROC=true — voir README, section Sécurité)."
            )
        else:
            logger.error("Run refusé : %s (lancer le service agent lot 16, ou poser "
                         "ALLOW_UNPROTECTED_PROC=true pour accepter explicitement le risque).", refusal)
            return 4

    try:
        outcome = run_pipeline(config, target_issue=args.issue, resume=args.resume,
                               local_task=local_task, local_sink=local_sink)
    except Exception:  # noqa: BLE001 — on log la stack complète avant de sortir en erreur
        logger.exception("Le pipeline a échoué de façon inattendue.")
        return 1
    finally:
        # Lot interne 49 : le rapport local est écrit même si le run a échoué —
        # les retours déjà enregistrés (notes, transitions, captures) restent lisibles.
        if local_sink is not None:
            try:
                paths = local_sink.finalize()
                print(f"Résultats locaux : {paths['report']}", flush=True)
            except Exception:  # noqa: BLE001 — best-effort : le log fait foi
                logger.exception("Écriture du rapport de livraison locale impossible.")
    if outcome is None:  # compatibilité des appelants/doubles historiques
        return 0
    if outcome.get("outcome") in ("locked", "no_tasks"):
        return 0
    ok_statuses = ("mr_created", "no_changes") + (("delivered_local",) if local_task is not None and not args.publish else ())
    if (outcome.get("outcome") != "completed" or outcome.get("error")
            or outcome.get("tasks_ko", 0) > 0
            or any(r.get("status") not in ok_statuses for r in outcome.get("repo_results", []))):
        logger.error("Run non réussi : outcome=%s, tâches KO=%s", outcome.get("outcome"), outcome.get("tasks_ko", 0))
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
Orchestration du pipeline — équivalent fonctionnel complet du workflow n8n
"OpenCode - DÉMO todo".

Contrairement à n8n, l'état intermédiaire (repos touchés, descriptions de
tâches, nom de branche) se passe simplement en variables Python locales —
pas besoin du hack `$getWorkflowStaticData('global')`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from opencode_pipeline.operational_limits import setting

from . import (
    acceptance,
    admission,
    autocorrect,
    budgets,
    costs,
    design_review,
    devmode,
    history,
    host_slots,
    model_fallback,
    origin_runtime,
    rate_limit,
    repo_scope,
    repository_contract,
    review_fix,
    run_logs,
    run_state,
    security_scan,
    statuses,
)
from .agentshield import (
    ShieldOutcome,
    scan_repo,
    shield_history,
    shield_summary_line,
    unavailable_scan,
)
from .autocorrect import AutocorrectOutcome
from .autocorrect_guard import (
    modified_tests_issue_note,
    modified_tests_mr_section,
    snapshot_tree,
)
from .azure_repos_client import AzureReposClient
from .bitbucket_client import BitbucketClient
from .config import Config
from .ecc import (
    ECC_TDD_COMMAND,
    augment_prompt_with_ecc,
    run_ecc_checks,
    run_task_kwargs,
)
from .forge import ForgeRouter
from .git_ops import (
    CmdResult,
    GitCommandError,
    PublicationMismatch,
    UnsafeGitConfig,
    branch_work_summary,
    classify_push_failure,
    commit_and_push,
    commits_beyond,
    create_or_checkout_branch,
    excluded_untracked_files,
    git_position,
    has_changes,
    merge_base_tree,
    redact_text,
    undo_agent_git_writes,
    validate_branch_name,
    write_local_patch,
)
from .gitea_client import GiteaClient
from .github_client import GitHubClient
from .github_issues import GitHubIssues
from .gitlab_client import GitLabClient, IssueTextChangedError, issue_to_task
from .hardening import write_state_file
from .issue_trust import author_rejection, filter_issue_provenance, parse_allowlist
from .jira_client import JiraClient
from .local_delivery import LocalDelivery
from .lock import acquire_lock, release_lock
from .notification_client import NotificationFanout
from .opencode_runner import (
    classify_failure,
    classify_provider_failure,
    generate_local_branch_name,
    resume_branch_name,
    run_task,
)
from .origin_budget import Reader as OriginReader
from .output_redaction import redact_known
from .publish_gate import (
    evaluate_publication,
    publication_blocked_issue_note,
    publication_invalidated_issue_note,
)

# Lot 46 (Partie C) : les rapports/notes formatés vivent dans reports.py —
# une responsabilité extraite à la fois, sans changement de comportement.
# Les noms restent importables d'ici : l'interface publique est inchangée.
from .reports import (
    _env_failure_issue_note,
    _excluded_files_mr_section,
    _excluded_files_note,
    _mr_review_notes,
    _oom_issue_note,
    merge_request_title,
    mr_review_summary_section,
)

# Lot 46 (Partie C) : les rapports/notes formatés vivent dans reports.py —
# une responsabilité extraite à la fois, sans changement de comportement.
# Les noms restent importables d'ici : l'interface publique est inchangée.
from .resources import memory_summary_line, read_memory_peak
from .secret_scan import scan_opencode_json, scan_staged_secrets
from .task_e2e import (
    augment_task_prompt,
    e2e_cause,
    e2e_status,
    enabled_for,
    run_task_e2e,
    seal_specs,
)
from .task_e2e_evidence import publish_e2e_note
from .task_trackers import make_tracker
from .telegram_client import TelegramClient
from .tests_runner import run_tests
from .tests_summary import summarize_tests

logger = logging.getLogger(__name__)

# Lot interne 49 (L41-0) : en livraison locale, un adaptateur LocalDelivery se
# substitue au client GitLab (même surface de méthodes, retours enregistrés
# localement, aucun appel distant). L'alias documente cette injection : le chemin
# GitLab pur (défaut) ne voit QUE GitLabClient, à l'identique d'avant.
GitlabSink = GitLabClient | LocalDelivery | ForgeRouter


def _safe(action_label: str, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Exécute un appel qui a `continueOnFail: true` côté n8n (Statut → *,
    Poster note *) : logue l'échec (après épuisement des retries) sans jamais
    interrompre le pipeline. Sans ce garde-fou, une panne GitLab passagère sur
    une simple mise à jour de statut/note ferait planter tout le traitement
    des tâches restantes — ce que n8n, lui, ne fait pas sur ces nodes précis."""
    try:
        return func(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.error("%s a échoué (après tentatives de retry) : %s", action_label, exc)
        return None


def select_batch(tasks: list[dict], max_group_size: int) -> list[dict]:
    """Une seule tâche si elle n'a pas de Groupe, sinon toutes les tâches todo
    partageant le même Groupe (plafonné à max_group_size)."""
    if not tasks:
        return []
    tasks = sorted(tasks, key=lambda t: t["row_number"])
    groupe = (tasks[0].get("Groupe") or "").strip()
    if not groupe:
        return [tasks[0]]
    return [t for t in tasks if (t.get("Groupe") or "").strip() == groupe][:max_group_size]


def filter_allowed_tasks(tasks: list[dict], allowed_authors: list[str]) -> tuple[list[dict], list[dict]]:
    """Sépare les tâches dont l'auteur est autorisé de celles à ignorer.

    Liste vide = pas de filtre. Sinon, une tâche sans auteur connu est rejetée
    (« fail closed ») : mieux vaut ignorer une issue légitime que d'exécuter
    celle d'un inconnu."""
    if not allowed_authors:
        return tasks, []
    names, ids = parse_allowlist(allowed_authors)   # lot 17 : entrées id:<n>, comptes bloqués
    kept: list[dict] = []
    rejected: list[dict] = []
    for task in tasks:
        reason = author_rejection(task, names, ids)
        if reason is None:
            kept.append(task)
        else:
            rejected.append({**task, "RejectReason": reason})
    return kept, rejected


def _reject_line(task: dict) -> str:
    reason = task.get("RejectReason") or f"auteur `{task.get('Author') or 'inconnu'}` absent de `ALLOWED_AUTHORS`"
    return f"• #{task['row_number']} — {reason}"


def _notify_rejected_issues(config: Config, telegram: TelegramClient | NotificationFanout, rejected: list[dict]) -> None:
    """Journalise chaque run les issues rejetées, mais ne prévient sur Telegram
    qu'UNE fois par issue (sinon un message toutes les 10 minutes tant que l'issue
    reste status::todo)."""
    for task in rejected:
        logger.warning(
            "[SÉCURITÉ] Issue #%s ignorée : %s", task["row_number"],
            task.get("RejectReason") or f"auteur {task.get('Author') or '(inconnu)'!r} absent de ALLOWED_AUTHORS",
        )

    current = {task["row_number"] for task in rejected}
    try:
        previous = set(json.loads(config.rejected_issues_file.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        previous = set()

    new = [task for task in rejected if task["row_number"] not in previous]
    if new:
        lines = "\n".join(_reject_line(t) for t in new)
        _safe("Notification Telegram", telegram.send_message,
            config.telegram_chat_id,
            f"🛡️ *{len(new)} issue(s) ignorée(s)* (contrôle `ALLOWED_AUTHORS`)\n{lines}",
        )
    try:
        config.rejected_issues_file.parent.mkdir(parents=True, exist_ok=True)
        # Lot 29 (R3) : motif d'écriture durci (O_NOFOLLOW/0600) partagé avec le
        # heartbeat et le marqueur watchdog — l'IA travaille dans DATA_DIR et a pu écrire.
        write_state_file(config.rejected_issues_file, json.dumps(sorted(current)))
    except OSError:
        pass  # best-effort : au pire on renotifie au prochain run


def check_repos_present(config: Config, repos: list[str] | None = None) -> list[str]:
    """Repos attendus et absents de DATA_DIR. repos=None (défaut) : tous les repos
    configurés — comportement historique. Une liste explicite (lot interne 49,
    livraison locale) borne le contrôle aux repos de LA tâche : un dépôt configuré
    mais non cloné, hors du périmètre de la tâche, ne doit pas bloquer un
    --task-file ciblé."""
    return [name for name in (repos if repos is not None else config.repo_names())
            if not (config.data_dir / name).is_dir()]


def purge_old_logs(config: Config) -> None:
    """Purge best-effort, sans suivre les liens du volume non fiable.
    Les opérations utilisent le descripteur de la racine ouverte O_NOFOLLOW :
    remplacer .pipeline-logs par un lien pendant la purge ne change pas la cible.
    """
    if not hasattr(os, "O_NOFOLLOW") or not shutil.rmtree.avoids_symlink_attacks:
        logger.warning("Purge ignorée : suppression anti-symlink indisponible sur cette plateforme")
        return
    cutoff = time.time() - config.log_retention_days * 86400
    purged = 0
    try:
        fd = os.open(config.log_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        for name in os.listdir(fd):
            if not (name.endswith(".log") or name.startswith("task-e2e-")):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if info.st_mtime >= cutoff:
                    continue
                if name.endswith(".log") and stat.S_ISREG(info.st_mode):
                    os.unlink(name, dir_fd=fd)
                elif name.startswith("task-e2e-") and stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(name, dir_fd=fd)
                else:
                    continue
                purged += 1
            except OSError as exc:
                logger.warning("Purge ignorée pour %r : %s", name, exc)
    except OSError as exc:
        logger.warning("Purge interrompue : %s", exc)
    finally:
        os.close(fd)
    if purged:
        logger.info("[ÉTAPE] Purge des logs/traces : %d entrée(s) supprimée(s)", purged)


def run_pipeline(config: Config, target_issue: int | None = None, resume: bool = False,
                 *, local_task: dict | None = None, local_sink: LocalDelivery | None = None) -> dict:
    """local_task + local_sink (lot interne 49, L41-0) : exécution d'UNE tâche
    fichier en livraison locale — aucun client GitLab construit, aucun push, aucune
    MR, retours enregistrés dans results/<id>/. Incompatible avec --issue/--resume
    (validé dès parse_args ; garde défensive ici pour les appelants directs)."""
    if (local_task is None) != (local_sink is None):
        raise ValueError("local_task et local_sink doivent être fournis ensemble (livraison locale)")
    if local_task is not None and (target_issue is not None or resume):
        raise ValueError("--task-file (livraison locale) est incompatible avec --issue/--resume")
    token = run_logs.begin_run()
    gate = host_slots.current()
    log_state = run_logs.current_run()
    origin_runtime.begin(config.origin_budget if local_task is None and not config.dry_run else "off",
                         observation_id=gate.lease.run_id if gate is not None else (log_state.run_id if log_state else None),
                         trusted_replay=gate is not None)
    budgets.begin_ledger()   # lot 43 : registre de consommation IA du run
    costs.begin()            # lot 46 : registre des coûts des contrôles de sécurité
    try:
        result = _run_pipeline(config, target_issue, resume,
                               local_task=local_task, local_sink=local_sink)
        state = run_logs.current_run()
        if state:
            result.update(run_id=state.run_id, logs=run_logs.log_manifest())
        return result
    finally:
        run_logs.end_run(token)
        origin_runtime.end()
        budgets.end_ledger()   # lot 48 : le registre IA ne survit JAMAIS au run
        costs.end()            # (idem coûts sécurité) — y compris sur KeyboardInterrupt


def _run_pipeline(config: Config, target_issue: int | None = None, resume: bool = False,
                  *, local_task: dict | None = None, local_sink: LocalDelivery | None = None) -> dict:
    run_started_at = time.monotonic()
    started_at_dt = datetime.now(UTC)
    # Lot 43 : échéance globale du run (RUN_BUDGET_TOTAL_SEC, 0 = pas de plafond).
    # Contrôlée entre tâches et entre repos : au-delà, arrêt propre — aucune
    # nouvelle tâche ni nouveau repo n'est démarré, ce qui est déjà fait va au
    # bout de son cycle (tests/push) et tout reste traçable.
    run_deadline = (
        run_started_at + config.run_budget_total_sec if config.run_budget_total_sec > 0 else None
    )
    mode_txt = f", cible=#{target_issue}" if target_issue is not None else ""
    if resume and target_issue is not None:
        mode_txt += " (reprise)"
    if local_task is not None:
        mode_txt += (f" (tâche fichier {local_task['row_number']!r}, "
                     + ("publication push + MR/PR)" if getattr(local_sink, "publish", False) else "livraison locale)"))
    local = local_task is not None
    publish = local and bool(getattr(local_sink, "publish", False))
    logger.info("========== DÉBUT DU RUN (dry_run=%s%s) ==========", config.dry_run, mode_txt)
    logger.info("[logs] Dossier des logs : %s", run_logs.describe_log(config.log_dir, base_url=config.log_base_url))
    if devmode.enabled():
        logger.info(
            "[DEV] DEV_MODE actif : niveau de log %s, commandes et prompts complets (masqués) dans les logs, "
            "agent=%s, modèle dev=%s, correction=%s, timeouts dev/test=%ss/%ss",
            logging.getLevelName(logging.getLogger().level),
            "oui" if os.environ.get("AGENT_RUNNER_URL") else "non (exécution locale)",
            config.model_dev, config.model_fix, config.timeout_dev_sec, config.timeout_test_sec,
        )

    gitlab: GitlabSink
    if local and not publish:
        # Lot interne 49 (L41-0) : livraison locale — le client GitLab n'est JAMAIS
        # construit (aucun appel distant) ; l'adaptateur enregistre les retours.
        assert local_sink is not None  # garde run_pipeline (local_task/local_sink ensemble)
        gitlab = local_sink
    elif local:
        # `--task-file ... --publish` : le CODE (push, branche, MR/PR) passe par la forge du repo ; les retours d'issue
        # (notes, statuts, captures) restent enregistrés dans report.md — aucun tracker contacté.
        assert local_task is not None and local_sink is not None
        task_repos = [r.strip() for r in local_task["Repo"].split(",") if r.strip()]
        needs_gitlab = any(not (config.is_github(r) or config.is_bitbucket(r) or config.is_gitea(r)
                                or config.is_azure(r)) for r in task_repos)
        gitlab = ForgeRouter(
            GitLabClient(config.gitlab_token, dry_run=config.dry_run, base_url=config.gitlab_base_url)
            if needs_gitlab else None,
            GitHubClient(config.github_token, dry_run=config.dry_run) if config.github_repos else None,
            config.github_project_map(), issues=local_sink,
            bitbucket=BitbucketClient(config.bitbucket_token, dry_run=config.dry_run) if config.bitbucket_repos else None,
            bitbucket_projects=config.bitbucket_project_map(),
            gitea=GiteaClient(config.gitea_token, config.gitea_url, dry_run=config.dry_run) if config.gitea_repos else None,
            gitea_projects=config.gitea_project_map(),
            azure=AzureReposClient(config.azure_token, config.azure_organization, config.azure_project,
                                   dry_run=config.dry_run) if config.azure_repos else None,
            azure_projects=config.azure_project_map())
    else:
        code_gitlab = (GitLabClient(config.gitlab_token, dry_run=config.dry_run, base_url=config.gitlab_base_url)
                       if config.needs_gitlab else None)
        if config.issue_tracker not in ("gitlab", "github", "jira", "linear", "azure_boards",
                                        "trello", "asana", "clickup"):
            raise ValueError("ISSUE_TRACKER non pris en charge")
        if (config.github_repos or config.bitbucket_repos or config.gitea_repos
                or config.azure_repos or config.issue_tracker != "gitlab"):
            tracker: Any = None
            if config.issue_tracker == "jira":
                tracker = JiraClient(config.jira_url, config.jira_project, config.jira_token, config.jira_email,
                                     dry_run=config.dry_run)
            elif config.issue_tracker == "github":
                tracker = GitHubIssues(config.github_token, config.github_issues_repo, dry_run=config.dry_run)
            elif config.issue_tracker in ("linear", "azure_boards", "trello", "asana", "clickup"):
                tracker = make_tracker(config)
            gitlab = ForgeRouter(
                code_gitlab, GitHubClient(config.github_token, dry_run=config.dry_run) if config.github_repos else None,
                config.github_project_map(), issues=tracker,
                bitbucket=BitbucketClient(config.bitbucket_token, dry_run=config.dry_run) if config.bitbucket_repos else None,
                bitbucket_projects=config.bitbucket_project_map(),
                gitea=GiteaClient(config.gitea_token, config.gitea_url, dry_run=config.dry_run) if config.gitea_repos else None,
                gitea_projects=config.gitea_project_map(),
                azure=AzureReposClient(config.azure_token, config.azure_organization, config.azure_project,
                                       dry_run=config.dry_run) if config.azure_repos else None,
                azure_projects=config.azure_project_map())
        else:
            assert code_gitlab is not None   # needs_gitlab est vrai quand les issues sont sur GitLab
            gitlab = code_gitlab
    telegram = NotificationFanout(
        TelegramClient(
            config.telegram_bot_token, dry_run=config.dry_run,
            max_messages_per_run=config.telegram_max_messages_per_run,
        ),
        slack_webhook_url=config.slack_webhook_url,
        resend_api_key=config.resend_api_key,
        email_from=config.email_from,
        email_to=config.email_to,
        dry_run=config.dry_run,
        max_messages_per_run=config.telegram_max_messages_per_run,
    )

    if config.dry_run:
        logger.warning("=== MODE DRY-RUN ACTIF : aucune action distante mutante ne sera réellement exécutée ===")

    logger.info("[ÉTAPE] Acquisition du verrou (%s)", config.lock_file)
    acquired, lock_msg = acquire_lock(config.lock_file, stale_minutes=config.lock_stale_minutes)
    if not acquired:
        logger.warning("Run ignoré : %s", lock_msg)
        _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id, f"⚠️ *Run ignoré* — {lock_msg}")
        _record_history(config, started_at_dt, time.monotonic() - run_started_at, target_issue, _blank_outcome("locked"))
        return _blank_outcome("locked")
    logger.info("[ÉTAPE] Verrou acquis")

    # Lot 41 : récupération locale d'un éventuel run précédent tué (archive +
    # explication dans l'historique), AVANT d'ouvrir le nouvel état de run. Un run
    # refusé par le verrou ne passe jamais ici : la récupération reste sous le verrou,
    # donc ne peut pas entrer en concurrence avec un autre run.
    attempt_no = _init_run_state(config, gitlab, telegram, target_issue, local=local and not publish)

    outcome = _blank_outcome("error")
    stop: dict = {}
    state_record: dict | None = None
    try:
        # Un run refusé ne doit pas rafraîchir artificiellement la santé.
        _write_heartbeat(config)
        outcome = _run_pipeline_locked(config, gitlab, telegram, target_issue, resume,
                                       run_deadline=run_deadline, stop_out=stop,
                                       local_task=local_task)
    except BaseException as exc:  # noqa: BLE001 — enregistré dans l'historique avant d'être relancé
        # BaseException et pas Exception : un SIGTERM (SystemExit) ou un Ctrl-C
        # (KeyboardInterrupt) doit aussi laisser une trace dans l'historique.
        detail = str(exc) if isinstance(exc, Exception) else f"interrompu ({type(exc).__name__} {exc})"
        # Lot 41 : le fichier d'état est CONSERVÉ (outcome « interrupted ») — le run
        # suivant l'archivera avec la dernière étape confirmée, au lieu d'un silence total.
        run_state.mark_interrupted(config, detail)
        outcome = _blank_outcome("error", error=detail)
        raise
    else:
        # Fin propre : le fichier d'état disparaît — sa présence au démarrage suivant
        # reste la preuve sans ambiguïté d'un run tué. Lot 45 : l'enregistrement est
        # récupéré AVANT que le contexte ne disparaisse (phases horodatées,
        # attempt_id) pour être consigné dans l'historique.
        state_record = run_state.finish(config)
    finally:
        release_lock(config.lock_file)
        logger.info("[ÉTAPE] Verrou libéré")
        duration = time.monotonic() - run_started_at
        if attempt_no is not None:
            outcome.setdefault("attempt_no", attempt_no)   # l'historique des tentatives reste lisible
        if stop.get("reason"):
            outcome.setdefault("stopped_reason", stop["reason"])   # lot 43 : arrêt anticipé traçable
        # Lot 45 : sur le chemin interrupted (exception/kill doux) le contexte
        # d'état est encore vivant — les phases horodatées sont sauvées aussi.
        _record_history(config, started_at_dt, duration, target_issue, outcome,
                        state_record=state_record if state_record is not None else run_state.state_snapshot())
        logger.info("========== FIN DU RUN (durée totale : %.1fs) ==========", duration)

    return outcome


def _init_run_state(config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout,
                    target_issue: int | None, local: bool = False) -> int | None:
    """Lot 41 : archive l'état d'un run précédent tué, calcule le numéro de tentative
    puis ouvre l'état du run courant. Retourne le numéro de tentative (None si l'état
    n'a pas pu être tenu). Best-effort : un échec disque est logué, le run continue
    sans état durable (comportement identique à avant le lot 41).

    local=True (lot interne 49) : pas de réconciliation distante — en livraison locale
    les pushes n'ont jamais quitté la machine."""
    try:
        run_state.recover_interrupted_run(config, gitlab, telegram, reconcile_remote=not local)
        attempt_no = run_state.next_attempt_no(config, target_issue)
        log_state = run_logs.current_run()
        run_state.begin(
            config,
            run_id=log_state.run_id if log_state else uuid.uuid4().hex,
            target_issue=target_issue,
            attempt_no=attempt_no,
        )
        return attempt_no
    except Exception as exc:  # noqa: BLE001 — jamais bloquant
        logger.error("Initialisation de l'état de run impossible : %s", exc)
        return None


def _blank_outcome(outcome: str, *, branch_name: str | None = None, error: str | None = None) -> dict:
    """Forme minimale et cohérente d'un résultat de run, pour les sorties
    anticipées (verrou pris, pas de tâches, etc.) où la plupart des champs
    n'ont simplement pas encore de valeur."""
    return {
        "outcome": outcome,
        "branch_name": branch_name,
        "tasks_total": 0,
        "tasks_ok": 0,
        "tasks_ko": 0,
        "repo_results": [],
        "error": error,
    }


def _redact_free_text(text: str) -> str:
    """Masque les valeurs secrètes connues de l'environnement AVANT écriture en
    historique (lot 45, défense en profondeur pour l'affichage). Discipline du
    SecretLogFilter : un filtre indisponible remplace le texte, il ne le laisse
    jamais passer tel quel."""
    try:
        return redact_known(text, os.environ)
    except (ValueError, UnicodeError):
        return "[message supprimé : filtre de secrets indisponible]"


def _record_exceeds_limit(record: dict, config: Config) -> bool:
    try:
        encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, ValueError):
        return True
    return len(encoded) > config.history_record_max_bytes


def _record_history(
    config: Config, started_at_dt: datetime, duration_sec: float, target_issue: int | None, outcome: dict,
    state_record: dict | None = None,
) -> None:
    log_state = run_logs.current_run()
    record = {
        "run_id": log_state.run_id if log_state else uuid.uuid4().hex,
        "started_at": started_at_dt.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "duration_sec": round(duration_sec, 1),
        "dry_run": config.dry_run,
        "target_issue": target_issue,
        "memory_peak_bytes": read_memory_peak(),
        **outcome,
        "logs": run_logs.log_manifest(),
    }
    # Lot 43 : consommation observable des appels IA du run (durées mesurées,
    # appels, échecs, timeouts, modèles). Aucun coût : le fournisseur n'en expose pas.
    ai = budgets.ledger_summary()
    if ai is not None:
        record["ai"] = ai
    # Lot 46 : coûts mesurés des contrôles de sécurité du run (agentshield,
    # gitleaks, opencode.json) — les tests et l'IA sont déjà couverts par les
    # phases horodatées (lot 45) et le registre `ai` (lot 43). Additif : les
    # anciens lecteurs ignorent ce champ ; None si rien n'a été mesuré.
    origin = origin_runtime.summary()
    if origin is not None:
        record["origin"] = origin
    sec = costs.scans_summary()
    if sec is not None:
        record["sec"] = sec
    # Lot 45 : corrélation des événements — l'identifiant de TENTATIVE relie les
    # événements d'une même tentative, et les phases horodatées (horodatages
    # RÉELS, déjà bornées côté run_state) donnent au viewer les changements
    # d'étape et les durées par étape. Écriture ADDITIVE : les anciens
    # enregistrements restent lisibles, les anciens lecteurs ignorent ces champs.
    if isinstance(state_record, dict):
        attempt_id = state_record.get("attempt_id")
        if isinstance(attempt_id, str) and attempt_id:
            record["attempt_id"] = attempt_id
        phases = state_record.get("phases")
        if isinstance(phases, list) and phases:
            record["phases"] = [p for p in phases[-run_state.MAX_PHASES:] if isinstance(p, dict)]
            for entry in record["phases"]:
                detail = entry.get("detail")
                if isinstance(detail, str) and detail:
                    entry["detail"] = _redact_free_text(detail)
    error = record.get("error")
    if isinstance(error, str) and error:
        record["error"] = _redact_free_text(error)
    # Les phases ne doivent jamais coûter l'enregistrement : au-delà du plafond
    # de taille, elles sont retirées et l'enregistrement part quand même.
    if "phases" in record and _record_exceeds_limit(record, config):
        record.pop("phases", None)
    history.append_record(config, record)


def _write_heartbeat(config: Config) -> None:
    """Écrit l'horodatage actuel dans le fichier heartbeat. Ne lève jamais
    d'exception (un souci d'écriture du heartbeat ne doit pas empêcher le
    pipeline de tourner) — juste un log d'erreur si ça échoue.

    Lot 29 (R3) : écriture durcie (O_NOFOLLOW/0600), même motif que les autres
    fichiers d'état — un lien symbolique posé sur le heartbeat n'est pas suivi."""
    try:
        config.heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
        write_state_file(config.heartbeat_file, datetime.now(UTC).isoformat())
    except OSError as exc:
        logger.error("Impossible d'écrire le heartbeat (%s) : %s", config.heartbeat_file, exc)


def _admission_context(config: Config, gitlab: GitLabClient | ForgeRouter) -> admission.AdmissionContext:
    try:
        supported = repository_contract.supported_repositories()
    except (OSError, ValueError):
        logger.warning("[ADMISSION] Contrat de dépôts illisible : aucun dépôt PA admis")
        supported = frozenset()
    return admission.AdmissionContext(gitlab, config.tasks_project, tuple(config.allowed_authors),
                                      tuple(config.admission_release_authors), config.admission_one_active_per_repo,
                                      config.admission_legacy_policy, supported, config.admission_dependency_check)


def _run_pipeline_locked(
    config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout, target_issue: int | None = None,
    resume: bool = False, *, run_deadline: float | None = None, stop_out: dict | None = None,
    local_task: dict | None = None,
) -> dict:
    logger.info("[ÉTAPE] Purge des vieux logs")
    purge_old_logs(config)

    if local_task is not None:
        logger.info("[ÉTAPE] Livraison locale : pas de récupération d'orphelins GitLab (source fichier)")
    else:
        logger.info("[ÉTAPE] Récupération des tâches orphelines (status::in_progress périmé)")
        _safe("Récupération des tâches orphelines", _recover_orphaned_tasks, config, gitlab, telegram)

    logger.info("[ÉTAPE] Vérification de la présence des repos (%s)", config.repo_names())
    # Lot interne 49 : en livraison locale, seuls les repos de LA tâche doivent
    # être clonés — un autre dépôt configuré mais absent ne la concerne pas.
    expected_repos = (config.repo_names() if local_task is None
                      else [r for r in local_task["Repo"].split(",") if r.strip()])
    missing = check_repos_present(config, expected_repos)
    if missing:
        msg = f"Repos manquants dans {config.data_dir} : {', '.join(missing)}"
        logger.error(msg)
        _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id, f"⚠️ *Repos manquants*\n{msg}")
        return _blank_outcome("missing_repos")
    logger.info("[ÉTAPE] Tous les repos sont présents")

    if local_task is not None:
        # Lot interne 49 (L41-0) : la tâche vient du fichier validé par main.py —
        # pas de lecture GitLab, pas de filtre d'auteurs (la confiance repose sur
        # les droits du dossier, décision de la spécification).
        tasks = [local_task]
        rejected: list[dict] = []
        logger.info("[ÉTAPE] Livraison locale : 1 tâche fichier (%s → repos %s)",
                    local_task["row_number"], local_task["Repo"])
    else:
        logger.info("[ÉTAPE] Lecture des issues GitLab")
        issues = gitlab.list_todo_issues(config.tasks_project)
        if config.scoped_issue_recovery:
            # Before provenance/rejection notifications: no side effects for foreign,
            # missing or ambiguous repo labels. Legacy behavior remains the default.
            repo = config.repo_names()[0]
            issues = [i for i in issues if repo_scope.owns(i, repo, statuses.TODO)]
        tasks = [t for t in (issue_to_task(i) for i in issues) if t]
        logger.info("[ÉTAPE] %d tâche(s) exploitable(s) après conversion", len(tasks))
        tasks, rejected = filter_allowed_tasks(tasks, config.allowed_authors)
        if config.allowed_authors and getattr(config, "issue_provenance_check", True):
            # lot 17 : qui a posé status::todo, qui a modifié en dernier la description et le titre
            tasks, suspicious = filter_issue_provenance(gitlab, config.tasks_project, tasks, config.allowed_authors)
            rejected = rejected + suspicious
        if config.allowed_authors:
            _safe("Notification des issues rejetées", _notify_rejected_issues, config, telegram, rejected)
            logger.info("[ÉTAPE] %d tâche(s) après filtre ALLOWED_AUTHORS (%d rejetée(s))", len(tasks), len(rejected))

    out_of_scope: list[dict] = []
    if local_task is None and config.repo_scope_skip:
        tasks, out_of_scope = _split_by_repo_scope(config, tasks)
        if out_of_scope:
            logger.info("[PÉRIMÈTRE] %d tâche(s) hors des repos de ce run (GITLAB_REPOS=%s) laissée(s) status::todo : %s",
                        len(out_of_scope), ",".join(config.repo_names()), [t["row_number"] for t in out_of_scope])

    # Do not notify on issues belonging to another worker's repository scope.
    if local_task is None and config.admission_guard != "off" and not isinstance(gitlab, LocalDelivery):
        tasks, admission_rejected = admission.filter_tasks(
            tasks, _admission_context(config, gitlab), config.admission_guard)
        rejected += admission_rejected

    if local_task is not None:
        batch = list(tasks)
        logger.info("[ÉTAPE] Lot sélectionné : 1 tâche fichier (repos %s)", local_task["Repo"])
    elif target_issue is not None:
        # Mode ciblé (--issue N) : on traite UNIQUEMENT cette tâche, même si
        # elle appartient à un Groupe — le regroupement normal de select_batch
        # est volontairement court-circuité pour un debug précis et isolé.
        batch = [t for t in tasks if t["row_number"] == target_issue]
        if not batch:
            if config.scoped_issue_recovery:
                # Unowned or unverified targeted issues must not trigger cross-repo alerts.
                logger.warning("[PÉRIMÈTRE] Issue ciblée indisponible #%s : aucune notification", target_issue)
                return _blank_outcome("target_not_found")
            message = _diagnose_target_issue(config, gitlab, target_issue, tasks, rejected)
            if any(t["row_number"] == target_issue for t in out_of_scope):
                message = (f"L'issue #{target_issue} concerne des repos hors de ce run "
                           f"(GITLAB_REPOS={','.join(config.repo_names())}, REPO_SCOPE_SKIP=true) : "
                           "lancer le workflow dont GITLAB_REPOS contient ses repos.")
            logger.error(message)
            _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id, f"⚠️ *Tâche ciblée indisponible*\n{message}")
            return _blank_outcome("target_not_found")
        logger.info("[ÉTAPE] Mode ciblé : tâche #%d uniquement (Groupe ignoré)", target_issue)
    else:
        batch = select_batch(tasks, config.max_group_size)
        # Lot 37 : anti-boucle — une issue remise en file pour limite de débit n'est
        # reprise au plus tôt qu'après le délai. En mode ciblé (--issue N), la demande
        # explicite de l'opérateur prime : pas de report.
        deferred = [t["row_number"] for t in batch if rate_limit.backoff_active(config, t["row_number"])]
        if deferred:
            logger.info("[DÉBIT] %d tâche(s) reportée(s) (délai anti-boucle %ds) : %s",
                        len(deferred), config.rate_limit_backoff_sec, deferred)
            batch = [t for t in batch if t["row_number"] not in deferred]
        if not batch:
            logger.info("Aucune tâche à traiter.")
            return _blank_outcome("no_tasks")
        blocked = _autonomous_block_reason(config, gitlab, batch)
        if blocked is not None:
            outcome_name, why, numbers = blocked
            logger.warning("[AUTONOME] Run suspendu : %s", why)
            _notify_blocked_once(config, telegram, outcome_name, why, numbers)
            return _blank_outcome(outcome_name, error=why)
        _clear_blocked_marker(config)
    logger.info(
        "[ÉTAPE] Lot sélectionné : %d tâche(s) — lignes %s",
        len(batch), [t["row_number"] for t in batch],
    )

    # Priorité A : refuser les repos non configurés ou hors DATA_DIR AVANT le nom de
    # branche (OpenCode lancé dans le repo) et avant tout checkout/reset/clean.
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[t["row_number"] for t in batch])
    selected_total = len(batch)
    batch = _reject_invalid_repo_tasks(config, gitlab, telegram, batch)
    rejected_total = selected_total - len(batch)
    if not batch:
        logger.warning("Aucune tâche avec des repos valides — arrêt avant toute opération Git.")
        outcome = _blank_outcome("invalid_repos")
        outcome.update(tasks_total=selected_total, tasks_ko=rejected_total)
        return outcome

    before_start = len(batch)
    batch = _reject_invalid_start_branches(config, gitlab, telegram, batch)
    rejected_total += before_start - len(batch)
    if not batch:
        logger.warning("Aucune tâche avec une branche de départ valide — arrêt avant toute opération Git.")
        outcome = _blank_outcome("invalid_start_branch")
        outcome.update(tasks_total=selected_total, tasks_ko=rejected_total)
        return outcome
    if config.origin_budget == "log" and local_task is None and not config.dry_run:
        origin_runtime.configure(config, cast(OriginReader, gitlab), batch, resume=resume)
    start_branch = (batch[0].get("StartBranch") or "").strip() if len(batch) == 1 else ""

    resume_text = " | ".join((t["Description"] or t["Prompt"])[:150] for t in batch) or "mise a jour"
    touched_repos = sorted({r.strip() for t in batch for r in (t["Repo"] or "").split(",") if r.strip()})
    logger.info("[ÉTAPE] Repos concernés par le lot : %s", touched_repos)

    # Lot 32 (mode reprise) : la branche du run précédent de cette issue est
    # réutilisée (historique), sinon un nom DÉTERMINISTE par issue est utilisé
    # pour que deux reprises successives tombent sur la même branche. Le nom
    # ne dépend PAS de la description : l'utilisateur peut la modifier entre
    # deux reprises pour préciser ce qu'il attend, la branche reste la même.
    if start_branch:
        # Branche de départ explicite (issue de correction après une MR refusée) : le travail repart des commits
        # déjà poussés sur cette branche ; la MR refusée était fermée, une nouvelle MR s'ouvre sur la même branche.
        branch_name = start_branch
        logger.info("[DÉPART] Issue #%s : le travail repart de la branche '%s' du remote",
                    batch[0]["row_number"], branch_name)
    elif resume and target_issue is not None:
        previous = history.find_branch_for_issue(config, target_issue)
        branch_name = previous or resume_branch_name(target_issue)
        logger.info(
            "[REPRISE] Issue #%s : branche '%s' (%s)", target_issue, branch_name,
            "reprise de l'historique" if previous else "aucun run précédent avec branche — nom déterministe",
        )
    else:
        logger.info("[ÉTAPE] Génération locale du nom de branche (sans IA)")
        branch_name = generate_local_branch_name(resume_text)
    logger.info("Branche de travail : %s (repos concernés : %s)", branch_name, ", ".join(touched_repos))

    task_descriptions = [
        {
            "row_number": t["row_number"],
            "repos": [r.strip() for r in (t["Repo"] or "").split(",") if r.strip()],
            "description": (t["Description"] or t["Prompt"])[:300],
            "criteres": list(t.get("Criteres") or []),
        }
        for t in batch
    ]

    logger.info("[ÉTAPE] Création/checkout des branches sur %s", touched_repos)
    requested_repos = list(touched_repos)
    touched_repos = _create_branches(config, telegram, touched_repos, branch_name,
                                     **({"start_from_remote": True} if start_branch else {}))
    branch_failures = [
        {"repo_name": r, "status": "branch_failed", "mr_url": None}
        for r in requested_repos if r not in touched_repos
    ]
    if not touched_repos:
        logger.warning("Aucun repo n'a de branche valide — arrêt du pipeline.")
        outcome = _blank_outcome("no_valid_branches", branch_name=branch_name)
        outcome.update(tasks_total=selected_total, tasks_ko=selected_total,
                       repo_results=branch_failures, issues=[t["row_number"] for t in batch])
        return outcome
    logger.info("[ÉTAPE] Branches prêtes sur %s", touched_repos)

    # Lot 40 : photo de l'état de chaque repo JUSTE après la préparation de branche,
    # avant toute IA — normalise l'index (staging) et sert de REPLI au classement.
    # Lot 84 (bloquant sécurité n°5) : la POLITIQUE de publication ne classe plus le
    # diff depuis cette photo — prise APRÈS la réutilisation de la branche, elle
    # rendait invisibles les commits déjà sur la branche avant une interruption
    # (une modification de .gitlab-ci.yml commitée avant l'arrivée n'était plus
    # contrôlée alors qu'elle apparaît dans la MR). Voir _baselines_publication.
    baselines = _baselines_publication(config, touched_repos, branch_name)
    run_state.mark(
        config, run_state.PHASE_BRANCHES_READY, branch=branch_name,
        detail="repos=" + (",".join(touched_repos) or "(aucun)"),
    )

    logger.info("[ÉTAPE] Exécution des %d tâche(s) via OpenCode", len(batch))
    # scans AgentShield du run, pour le récap Telegram et l'historique
    shield_scans: dict[str, ShieldOutcome | None] = {}
    # Lot 43 : budgets par tâche (durée totale, compteurs) partagés avec la
    # phase tests/corrections ; stop_out reçoit la raison d'un arrêt anticipé.
    task_budgets: dict[int, budgets.TaskBudget] = {}
    touched_repos, task_results = _run_tasks(
        config, gitlab, telegram, batch, touched_repos, branch_name,
        shield_out=shield_scans, resume=resume,
        budgets_out=task_budgets, run_deadline=run_deadline, stop_out=stop_out,
        **({"admission_remote": True} if local_task is None and config.admission_guard == "enforce" else {}),
    )
    tasks_ok = sum(1 for r in task_results if r["success"])
    tasks_ko = len(task_results) - tasks_ok + rejected_total
    if not touched_repos:
        logger.warning("Aucun repo à tester après la boucle de tâches.")
        _send_run_summary(config, telegram, branch_name, tasks_ok, tasks_ko, branch_failures, shield=shield_scans)
        return {
            "outcome": "no_repos_to_test", "branch_name": branch_name,
            "tasks_total": selected_total, "tasks_ok": tasks_ok, "tasks_ko": tasks_ko,
            "repo_results": branch_failures, "error": None,
            "issues": [t["row_number"] for t in batch],
            "agentshield": shield_history(shield_scans),
        }
    logger.info("[ÉTAPE] Tâches terminées — repos restant à tester/pousser : %s", touched_repos)

    logger.info("[ÉTAPE] Tests, commit, push et création de MR sur %s", touched_repos)
    successful_rows = {r["row_number"] for r in task_results if r["success"]}
    task_descriptions = [d for d in task_descriptions if d["row_number"] in successful_rows]
    repo_results = branch_failures + _test_commit_push(
        config, gitlab, telegram, touched_repos, branch_name, task_descriptions,
        baselines=baselines, task_budgets=task_budgets, run_deadline=run_deadline, stop_out=stop_out,
    )
    logger.info("[ÉTAPE] Fin du traitement tests/commit/push/MR")
    # Lot 71 : status::to_test est posé ICI — après la publication (MR ouverte ou
    # livraison locale) — et plus dès le succès de l'IA. Une issue to_test signifie
    # désormais toujours « publié, à tester » ; une interruption pendant les tests
    # ou le push laisse l'issue en in_progress, traitée par la récupération d'orphelines.
    _safe("Confirmation to_test après publication", _confirm_to_test_after_publish,
          config, gitlab, telegram, task_results, repo_results)
    logger.info(
        "[RÉCAP] Lot de %d tâche(s) traité — branche=%s, repos concernés initialement=%s",
        len(batch), branch_name, touched_repos,
    )
    _send_run_summary(config, telegram, branch_name, tasks_ok, tasks_ko, repo_results, shield=shield_scans)
    return {
        "outcome": "completed", "branch_name": branch_name,
        "tasks_total": selected_total, "tasks_ok": tasks_ok, "tasks_ko": tasks_ko,
        "repo_results": repo_results, "error": None,
        "issues": [t["row_number"] for t in batch],
        "agentshield": shield_history(shield_scans),
    }


def _send_run_summary(
    config: Config,
    telegram: TelegramClient | NotificationFanout,
    branch_name: str,
    tasks_ok: int,
    tasks_ko: int,
    repo_results: list[dict],
    shield: dict[str, ShieldOutcome | None] | None = None,
) -> None:
    """Envoie un récapitulatif Telegram à la fin de CHAQUE run traité (succès
    complet, partiel, ou tout en échec) — pas seulement sur les échecs, pour
    confirmer que le pipeline tourne bien et savoir où en sont les MR sans
    avoir à aller consulter les logs."""
    is_local = any(r["status"] == "delivered_local" for r in repo_results)
    ok_statuses = ("mr_created", "no_changes", "delivered_local")
    all_ok = tasks_ko == 0 and all(r["status"] in ok_statuses for r in repo_results)
    icon = "✅" if all_ok else "⚠️"

    # Lot interne 49 (L41-0) : en livraison locale, le texte Telegram annonce la
    # livraison locale (branche conservée + patch) au lieu des MR.
    lines = [
        (f"📦 *Livraison locale* — branche `{branch_name}` (sans push, sans MR)" if is_local
         else f"{icon} *Run terminé* — branche `{branch_name}`"),
        f"Tâches : {tasks_ok} réussie(s), {tasks_ko} échouée(s)",
    ]

    status_labels = {
        "mr_created": "✅ MR créée",
        "no_changes": "➖ aucun changement",
        "tests_failed": "❌ tests échoués",
        "tests_env_failed": "🧩 panne d'environnement (tests non exécutés, pas d'auto-correction)",
        "acceptance_failed": "❌ Critères d'acceptation non validés",
        "security_failed": "❌ Contrôles de sécurité non validés",
        "task_e2e_failed": "❌ E2E de tâche : test(s) en échec",
        "task_e2e_unavailable": "⚠️ E2E de tâche non exécuté",
        "tests_oom": "🧠 tests tués faute de mémoire (OOM)",
        "push_failed": "❌ échec du push",
        "git_error": "❌ erreur git (rien poussé)",
        "branch_failed": "❌ préparation de branche échouée",
        "mr_failed": "❌ échec création MR",
        "review_dirty": "❌ ECC : dépôt non restauré (non poussé)",
        "review_blocked": "🛡️ push bloqué par la revue de sécurité ou la relecture ECC",
        "secret_detected": "🔑 push bloqué : secret détecté dans le diff",
        "publication_blocked": "⛔ push bloqué : tests/validation ou config d'agent modifiés (politique de publication, lot 40)",
        "run_budget_exhausted": "⏸️ arrêté : budget du run épuisé (lot 43)",
        "publication_invalidated": "♻️ publication invalidée : contenu changé après la validation (lot 40)",
        "delivered_local": "📦 livraison locale (branche conservée, patch écrit)",
        "local_delivery_failed": "❌ livraison locale : patch impossible (commit conservé)",
    }
    for r in repo_results:
        line = f"`{r['repo_name']}` : {status_labels.get(r['status'], r['status'])}"
        if r.get("fix_attempts"):
            line += f" (auto-correction : {r['fix_attempts']} tentative(s))"
        if r.get("modified_tests"):
            line += f"\n  ⚠️ {len(r['modified_tests'])} fichier(s) de test modifié(s) par l'auto-correction — à relire"
        if r.get("patch"):
            # Chemin en code span : un chemin de patch contient presque toujours des
            # underscores (nom de branche) — hors code span, le Markdown legacy de
            # Telegram y verrait une entité italique non fermée et refuserait le message.
            line += f"\n  patch : `{r['patch']}`"
        if r["mr_url"]:
            # Lien Markdown : la cible entre parenthèses n'est pas scannée pour les
            # entités — l'underscore de « merge_requests » (présent dans toute URL de MR
            # GitLab) ne peut plus ouvrir une entité italique. L'URL reste cliquable.
            line += f"\n  [MR]({r['mr_url']})"
        lines.append(line)

    log_state = run_logs.current_run()
    if log_state and log_state.entries:
        viewer = run_logs.viewer_url(config.log_base_url, run_id=log_state.run_id)
        lines.append("\nLogs du run : [logs](" + viewer + ")")

    shield_line = shield_summary_line(shield)
    if shield_line:
        lines.append(shield_line)

    mem_line = memory_summary_line()
    if mem_line:
        lines.append(mem_line)

    if telegram.suppressed_count:
        lines.append(f"\nℹ️ {telegram.suppressed_count} notification(s) supplémentaire(s) supprimée(s) par rate-limit ce run.")

    # bypass_rate_limit=True : ce récap doit TOUJOURS partir, même si le quota
    # de messages du run est déjà épuisé — c'est justement lui qui résume tout
    # ce qui a été supprimé.
    _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id, "\n".join(lines), bypass_rate_limit=True)


def _create_branches(
    config: Config, telegram: TelegramClient | NotificationFanout, touched_repos: list[str], branch_name: str,
    *, start_from_remote: bool = False,
) -> list[str]:
    """Crée/checkout la branche de travail sur chaque repo touché. Retourne la
    liste des repos pour lesquels ça a réussi."""
    ok_repos: list[str] = []
    for repo_name in touched_repos:
        problem = _repo_dir_problem(config, repo_name)
        if problem:  # défense en profondeur : normalement déjà refusé en amont
            logger.error("Branche non préparée sur %r : %s", repo_name[:80], problem)
            continue
        repo_dir = config.data_dir / repo_name
        remote_ns, remote_token, remote_url = config.code_remote(repo_name)
        result = create_or_checkout_branch(
            repo_dir, branch_name, remote_ns, repo_name, remote_token,
            base_branch=config.target_branch(repo_name), timeout=config.git_timeout_sec, gitlab_url=remote_url,
            **({"start_from_remote": True} if start_from_remote else {}),
        )
        if result.ok:
            ok_repos.append(repo_name)
            continue

        message = result.stderr.strip() or result.stdout.strip() or "erreur inconnue lors de la création de branche"
        logger.error("Échec création branche sur %s : %s", repo_name, message)
        _safe("Notification Telegram", telegram.send_message,
            config.telegram_chat_id,
            f"❌ *Création de branche échouée* sur `{repo_name}`\n"
            f"Branche visée : `{branch_name}`\nDétail : {message}",
        )
    return ok_repos


def _diagnose_target_issue(
    config: Config, gitlab: GitlabSink, target_issue: int, available_tasks: list[dict],
    rejected_tasks: list[dict] | None = None,
) -> str:
    """Construit un message d'erreur précis pour --issue N quand la tâche
    n'apparaît pas dans les issues status::todo : distingue "n'existe pas",
    "mauvais statut" (avec le statut réel) et "pas dans ce projet"."""
    rejected = next((t for t in rejected_tasks or [] if t["row_number"] == target_issue), None)
    if rejected is not None:
        reason = rejected.get("RejectReason") or (
            f"auteur `{rejected.get('Author') or 'inconnu'}` absent de `ALLOWED_AUTHORS`")
        return f"L'issue #{target_issue} est ignorée par mesure de sécurité : {reason}."

    available = [t["row_number"] for t in available_tasks]
    issue = gitlab.get_issue(config.tasks_project, target_issue)

    if issue is None:
        return (
            f"L'issue #{target_issue} n'existe pas dans {config.tasks_project} "
            f"(lignes {statuses.TODO} disponibles : {available})"
        )

    labels = issue.get("labels") or []
    status_labels = [label for label in labels if statuses.LABELS.is_status(label)]
    current_status = status_labels[0] if status_labels else f"(aucun label de statut, ex. {statuses.TODO})"

    if issue.get("state") == "closed":
        return f"L'issue #{target_issue} existe mais est FERMÉE (statut : {current_status})."

    return (
        f"L'issue #{target_issue} existe mais n'est pas {statuses.TODO} "
        f"(statut actuel : {current_status}) — seules les tâches {statuses.TODO} peuvent être lancées "
        f"(lignes disponibles : {available})."
    )


def _scan_before_ai(repo_dir: Path, config: Config) -> ShieldOutcome | None:
    strict = config.ecc_enabled and config.ecc_agentshield_enabled and config.ecc_agentshield_blocking
    try:
        outcome = scan_repo(repo_dir, config)
    except Exception as exc:  # un scanner défaillant ne vaut jamais autorisation
        return unavailable_scan(repo_dir.name, redact_text(f"{type(exc).__name__}: {exc}"), strict)
    if strict and (outcome is None or not outcome.scanned) and not (outcome and outcome.blocked):
        return unavailable_scan(repo_dir.name, "aucun rapport de scan valide", True)
    return outcome


def _run_tasks(
    config: Config,
    gitlab: GitlabSink,
    telegram: TelegramClient | NotificationFanout,
    batch: list[dict],
    touched_repos: list[str],
    branch_name: str,
    shield_out: dict[str, ShieldOutcome | None] | None = None,
    resume: bool = False,
    *,
    budgets_out: dict[int, budgets.TaskBudget] | None = None,
    run_deadline: float | None = None,
    stop_out: dict | None = None,
    admission_remote: bool = False,
) -> tuple[list[str], list[dict]]:
    """Avant toute IA d'une tâche : tous ses repos prêts, tous ses scans vérifiés,
    transition in_progress confirmée. Aucun sous-ensemble de tâche n'est livré.

    Un refus avant modification laisse les tâches indépendantes continuer.
    Un échec après modification écarte les repos concernés et, transitivement,
    les tâches précédentes dont un des repos ne peut plus être livré.

    Lot 43 (budgets) : chaque tâche reçoit un TaskBudget (durée totale
    TASK_BUDGET_TOTAL_SEC contrôlée avant CHAQUE appel IA ; corrections et
    reprises techniques comptabilisées) ; les reprises (--resume) d'une issue
    dépassant TASK_RESUME_MAX_ATTEMPTS tentatives antérieures sont refusées ;
    en cas d'indisponibilité répétée du fournisseur IA (PROVIDER_FAILURES_STOP
    tâches consécutives en timeout/429/5xx/auth amont) ou d'épuisement du budget
    du run (RUN_BUDGET_TOTAL_SEC), l'arrêt est PROPRE : les tâches restantes ne
    sont pas démarrées (elles restent status::todo) et la raison est journalisée
    + notifiée. Aucun changement automatique de modèle ICI : seule la chaîne de
    fallback OPTIONNELLE (MODEL_FALLBACK_ENABLED, false par défaut) peut le faire.
    """
    touched_repos = list(touched_repos)
    known_repos = config.repo_names()
    task_results: list[dict] = []
    dropped: dict[str, str] = {
        r: "la préparation de la branche a échoué sur ce repo"
        for task in batch for r in _split_repos(task["Repo"])
        if r in known_repos and r not in touched_repos
    }

    def drop(repo_names: list[str], row: int) -> None:
        nonlocal touched_repos
        for repo in repo_names:
            dropped.setdefault(repo, f"la tâche #{row} du même lot a échoué sur ce repo")
        touched_repos = [r for r in touched_repos if r not in repo_names]
        # Une ancienne tâche multi-repo devenue partielle invalide TOUS ses repos.
        changed = True
        while changed:
            changed = False
            for prior in task_results:
                if prior["success"] and not all(r in touched_repos for r in prior["repos"]):
                    prior["success"] = False
                    for r in prior["repos"]:
                        dropped.setdefault(r, f"la tâche multi-repo #{prior['row_number']} est devenue partielle")
                    touched_repos = [r for r in touched_repos if r not in prior["repos"]]
                    reason = next((dropped[r] for r in prior["repos"] if r in dropped),
                                  "un repo de la tâche a été écarté")
                    _discard_task(config, gitlab, prior["row_number"], reason)
                    changed = True

    def stop_early(reason: str, remaining_rows: list[int], message: str) -> None:
        """Arrêt PROPRE du lot : les tâches restantes ne sont pas démarrées (elles
        restent status::todo, comme avant le run) ; la raison est journalisée,
        notifiée, et remontée à l'issue du run via stop_out."""
        logger.warning("[ARRÊT] %s — tâche(s) restante(s) non démarrée(s) : %s", reason, remaining_rows)
        _safe("Notification arrêt budgets", telegram.send_message, config.telegram_chat_id, message)
        if stop_out is not None:
            stop_out.setdefault("reason", reason)
            stop_out.setdefault("remaining_rows", remaining_rows)

    provider_failures = 0   # lot 43 : tâches consécutives échouées sur le fournisseur IA
    stop_requested = False  # lot 43 : arrêt propre demandé (dégradation / budget du run)
    task_budgets = budgets_out if budgets_out is not None else {}

    for i, task in enumerate(batch, start=1):
        row = task["row_number"]
        if run_deadline is not None and budgets.now() >= run_deadline:
            remaining = [t["row_number"] for t in batch[i - 1:]]
            stop_early(
                "run_budget_exhausted", remaining,
                f"⏸️ *Budget du run épuisé* (RUN_BUDGET_TOTAL_SEC) : {len(remaining)} tâche(s) restante(s) "
                f"non démarrée(s), laissée(s) en status::todo — lignes {remaining}.",
            )
            break
        logger.info("[TÂCHE %d/%d] ligne=%s, repo(s)=%s", i, len(batch), row, task["Repo"])
        repo_names = list(dict.fromkeys(_split_repos(task["Repo"])))
        result = {"row_number": row, "success": False, "repos": repo_names}
        unknown = [r for r in repo_names if r not in known_repos]
        if not repo_names or unknown:
            _fail_task(config, gitlab, telegram, row,
                       f"Repo(s) invalide(s) dans Config ({task['Repo']!r})", branch_name)
            task_results.append(result)
            continue

        unavailable = [r for r in repo_names if r not in touched_repos]
        if unavailable:
            reason = "; ".join(f"{r} : {dropped.get(r, 'repo écarté')}" for r in unavailable)
            _discard_task(config, gitlab, row, f"tous les repos doivent être prêts — {reason}")
            task_results.append(result)
            continue

        # Lot 43 : budget de reprises — le mode --resume est refusé au-delà de
        # TASK_RESUME_MAX_ATTEMPTS tentatives antérieures pour cette issue
        # (lues dans l'historique ; les archives « interrupted » comptent).
        if resume:
            prior_runs = history.count_runs_for_issue(config, row)
            if prior_runs >= config.resume_max_attempts:
                logger.warning(
                    "[TÂCHE] #%s : budget de reprises épuisé (%d tentative(s) antérieure(s), "
                    "TASK_RESUME_MAX_ATTEMPTS=%d) — refus", row, prior_runs, config.resume_max_attempts,
                )
                _fail_task(
                    config, gitlab, telegram, row,
                    f"Budget de reprises épuisé : {prior_runs} tentative(s) antérieure(s) enregistrée(s) "
                    f"(TASK_RESUME_MAX_ATTEMPTS={config.resume_max_attempts}). Un humain doit vérifier le "
                    "travail déjà présent sur la branche et arbitrer : augmenter la limite, corriger, "
                    "ou abandonner la tâche.", branch_name,
                )
                drop(repo_names, row)
                task_results.append(result)
                continue
            logger.info("[TÂCHE] #%s : reprise n°%d (budget TASK_RESUME_MAX_ATTEMPTS=%d)",
                        row, prior_runs + 1, config.resume_max_attempts)

        # Scanner TOUS les repos avant le premier appel IA de la tâche.
        # Rescanner pour chaque tâche, car la tâche précédente peut avoir changé la config.
        # Lot 46 : chaque scan est un contrôle de sécurité — sa durée réelle est
        # mesurée pour l'enregistrement `sec` de l'historique (coûts séparés).
        blocked: list[str] = []
        for repo in repo_names:
            scan_debut = time.monotonic()
            shield = _scan_before_ai(config.data_dir / repo, config)
            costs.record_scan("agentshield", (time.monotonic() - scan_debut) * 1000)
            if shield_out is not None:
                shield_out[repo] = shield
            if shield and shield.note:
                _safe("Poster note AgentShield", gitlab.post_note, config.tasks_project, row, shield.note)
            if shield and shield.blocked:
                blocked.append(shield.blocked)
        if blocked:
            _fail_task(config, gitlab, telegram, row, "\n".join(blocked), branch_name)
            task_results.append(result)
            continue

        if admission_remote and config.admission_guard == "enforce" and not isinstance(gitlab, LocalDelivery):
            context = _admission_context(config, gitlab)
            decision = admission.decision_for_task(task, context)
            if decision.outcome == "rejected":
                logger.warning("[ADMISSION] #%s refusée avant IA : %s", row, decision.reason)
                admission.notify_rejected(context, row, decision)
                drop(repo_names, row)
                task_results.append(result)
                continue

        try:
            # Lot 73 : l'empreinte du texte approuvé est revérifiée sur l'issue RELUE —
            # le texte exécuté doit être celui que la provenance (lot 17) a approuvé.
            gitlab.set_status_confirmed(
                config.tasks_project, row, statuses.IN_PROGRESS,
                [statuses.TODO, statuses.TO_TEST, statuses.ERROR],
                expected_text_fingerprint=task.get("TextFingerprint"),
            )
            empreinte = task.get("TextFingerprint")
            # Lot 41 : l'IA va démarrer — à partir d'ici, un crash laisse un travail
            # partiel possible dans le repo (ambiguïté documentée dans run_state.py).
            # Lot 73 : trace de l'empreinte exécutée (traçabilité de l'approbation).
            run_state.mark(config, run_state.PHASE_AGENT_STARTED, issue=row,
                           detail=f"empreinte texte {empreinte[:12]}" if empreinte else None)
        except IssueTextChangedError as exc:
            # Lot 73 : un utilisateur autorisé a corrigé l'issue depuis le chargement —
            # le texte resté en mémoire n'est PLUS celui approuvé. Aucun code n'a été
            # exécuté : on remet status::todo pour que la version CORRIGÉE parte au
            # prochain run (rester en in_progress priverait la correction d'exécution).
            message = redact_text(str(exc))
            logger.error("Tâche #%s : %s", row, message)
            _safe("Retour en todo (texte modifié)", gitlab.set_status, config.tasks_project,
                  row, statuses.TODO, [statuses.IN_PROGRESS])
            _safe("Poster note texte modifié", gitlab.post_note, config.tasks_project, row,
                  f"{message}\n\nRemettez la tâche en `status::todo` : la version corrigée "
                  "du texte sera exécutée au prochain run.")
            _safe("Notifier texte modifié", telegram.send_message, config.telegram_chat_id, message)
            task_results.append(result)
            continue
        except Exception as exc:
            # Aucun code exécuté : ne pas écraser un statut distant devenu ambigu.
            message = redact_text(f"Statut in_progress non confirmé : {type(exc).__name__}: {exc}. IA non lancée.")
            logger.error("Tâche #%s : %s", row, message)
            _safe("Poster note statut non confirmé", gitlab.post_note, config.tasks_project, row, message)
            _safe("Notifier statut non confirmé", telegram.send_message, config.telegram_chat_id, message)
            task_results.append(result)
            continue

        # Lot 43 : budget de durée TOTALE de la tâche (0 = pas de plafond).
        task_budget = budgets.TaskBudget.from_config(config, row)
        task_budgets[row] = task_budget

        multi = len(repo_names) > 1
        exit_code, output, failed_repo = 0, "", None
        for repo_name in repo_names:
            if task_budget.exhausted():
                # Le budget de durée de la tâche est épuisé : ne PAS lancer l'IA —
                # chaque appel supplémentaire coûterait sans nouvelle décision.
                reason = task_budget.exhausted_reason() or "budget épuisé"
                logger.error("Tâche #%s : budget IA épuisé avant %s — %s", row, repo_name, reason)
                exit_code = 1
                output = f"Budget IA de la tâche épuisé ({reason}) — appels suivants non lancés."
                failed_repo = repo_name
                break
            repo_dir = config.data_dir / repo_name
            log_file = run_logs.allocate_log(config.log_dir, f"issue-{row}-{repo_name}",
                                             repo=repo_name, issue=row, phase="task")
            prompt = _repo_scoped_prompt(task["Prompt"], repo_name, repo_names) if multi else task["Prompt"]
            prompt = augment_task_prompt(prompt, config, config.repo_type(repo_name), row)
            if config.acceptance_enabled:
                prompt += acceptance.prompt_block(task.get("Criteres"))
            if design_review.needed(config, task):
                # Revue de conception AVANT tout code : plan (lecture seule) relu par des reviewers à session neuve ;
                # un finding critique/élevé restant refuse la tâche, sinon le plan guide le développement.
                design = design_review.run_design_review(
                    config, repo_name, repo_dir, task, run_agent=_run_task_guarded, snapshot_tree=snapshot_tree,
                    task_budgets=[task_budget], row=row)
                _safe("Poster note conception", gitlab.post_note, config.tasks_project, row,
                      design_review.report(repo_name, design))
                if not design.ok:
                    exit_code, failed_repo = 1, repo_name
                    output = f"Conception non validée sur {repo_name} : {design.reason}"
                    break
                prompt += design_review.plan_block(design.plan)
            if resume or task.get("StartBranch"):
                # Lot 32 : en mode reprise, l'IA reçoit le travail déjà présent
                # sur la branche (commits + diff résumé) pour CONTINUER, pas
                # recommencer. Rien à résumer (branche neuve) → prompt inchangé. Même enrichissement pour une
                # « Branche de départ » (issue de correction après une MR refusée) : continuer, pas refaire.
                work = branch_work_summary(repo_dir, config.target_branch(repo_name), branch_name)
                if work:
                    prompt = f"{prompt}\n\n{work}"
                    logger.info("[REPRISE] Prompt de la tâche #%s enrichi du travail existant sur %s", row, repo_name)

            def _on_dev_attempt(attempt_no: int, _max_tries: int, code: int, duration: float,
                                modele: str, _budget: budgets.TaskBudget = task_budget,
                                _ligne: int = row, _repo: str = repo_name) -> None:
                # Lot 83 (B023) : les valeurs de CETTE itération sont figées dans
                # les défauts d'argument (évalués à la définition). Sans liaison
                # explicite, la fermeture lirait task_budget/row/repo_name au
                # moment de l'appel — piège de late-binding Python : correct
                # aujourd'hui (appel synchrone dans l'itération), faux dès que
                # la fermeture survit à l'itération ou est réordonnée.
                # Lot 43 : chaque TENTATIVE technique est consignée (le retry
                # rejoue le MÊME appel : c'est une reprise technique, distincte
                # des corrections après échec de tests qui, elles, comptent
                # comme corrections). Aucune décision ici — seulement la trace.
                # Lot 70 (écart 2) : run_task transmet le MODÈLE RÉELLEMENT
                # UTILISÉ de la tentative — avec le fallback actif, la
                # tentative N peut tourner sur un modèle de secours et le
                # registre ne doit plus supposer config.model_dev (la
                # traçabilité lot 43 devenait fausse dès la première bascule).
                if attempt_no > 1:
                    _budget.record_call(duration, technical_retry=True)
                else:
                    _budget.record_call(duration)
                budgets.record_ai_call(
                    budgets.ACTION_DEV, modele, duration, code,
                    attempt=attempt_no, issue=_ligne, repo=_repo,
                )

            try:
                # Lot 69 : fallback de modèles — None (désactivé) quand
                # MODEL_FALLBACK_ENABLED=false : appel STRICTEMENT inchangé.
                politique_fb = model_fallback.policy_from_config(config)
                rapport_fb = (model_fallback.new_report(config.model_dev, politique_fb)
                              if politique_fb is not None else None)
                # Lot 70 (écart 1) : les budgets de temps encadrent AUSSI les
                # tentatives INTERNES de run_task (reprises techniques et
                # bascules de fallback) — échéance = la plus proche du budget
                # de la tâche (TASK_BUDGET_TOTAL_SEC) et du run
                # (RUN_BUDGET_TOTAL_SEC). Sans elle, 3 modèles × 2 essais ×
                # TIMEOUT_DEV_SEC pouvaient tenir ~3 h dans UN appel contre un
                # budget de tâche d'1 h. La première tentative reste sous la
                # garde existante (budget vérifié avant chaque appel).
                echeance_tentatives: float | None = None
                if task_budget.total_sec is not None:
                    echeance_tentatives = task_budget.started + task_budget.total_sec
                if run_deadline is not None:
                    echeance_tentatives = (min(echeance_tentatives, run_deadline)
                                           if echeance_tentatives is not None
                                           else run_deadline)
                exit_code, output = origin_runtime.tagged("dev", _run_task_guarded,
                    repo_dir, augment_prompt_with_ecc(prompt, config), config.model_dev,
                    config.timeout_dev_sec, log_file,
                    max_tries=config.opencode_max_tries, retry_wait=config.opencode_retry_wait_sec,
                    on_attempt=_on_dev_attempt,
                    fallback=politique_fb, fallback_report=rapport_fb,
                    deadline_monotonic=echeance_tentatives,
                    command=(ECC_TDD_COMMAND if config.ecc_enabled and config.ecc_use_tdd_workflow
                             and config.ecc_invoke_commands else None),
                    **run_task_kwargs(config),
                )
                if rapport_fb is not None:
                    model_fallback.log_summary(rapport_fb, f"tâche #{row}/{repo_name}")
            except (KeyboardInterrupt, SystemExit):
                run_state.mark(config, run_state.PHASE_AGENT_FINISHED, issue=row,
                               detail="interrompu par un signal (travail partiel possible)")
                _safe("Statut → todo (interruption)", gitlab.set_status, config.tasks_project,
                      row, statuses.TODO, [statuses.IN_PROGRESS])
                raise
            except Exception as exc:
                logger.exception("Tâche #%s : exception IA sur %s", row, repo_name)
                exit_code, output = 1, redact_text(f"{type(exc).__name__}: {exc}")
            if exit_code != 0:
                failed_repo = repo_name
                break

        if exit_code == 0:
            # Lot 71 : le label status::to_test n'est PLUS posé ici. Posé dès le
            # succès de l'IA, AVANT les tests et le push, il restait en place si le
            # run était interrompu ensuite — et la récupération des orphelines ne
            # traite que status::in_progress : l'issue restait bloquée en to_test
            # sans MR. Le label est désormais posé APRÈS la publication (voir
            # _confirm_to_test_after_publish), quand la MR existe ou que le travail
            # est livré : en cas d'interruption, l'issue reste en in_progress et
            # passe par la récupération d'orphelines.
            run_state.mark(config, run_state.PHASE_AGENT_FINISHED, issue=row)
            result["success"] = True
            provider_failures = 0   # le fournisseur répond : la série d'échecs est rompue
            logger.info("Tâche #%s : IA terminée (%s) — publication à suivre.", row, ", ".join(repo_names))
        else:
            run_state.mark(config, run_state.PHASE_AGENT_FINISHED, issue=row, detail="échec de l'IA")
            message = redact_text((output[-3000:] or "erreur inconnue").strip())
            if failed_repo and multi:
                message = f"Échec dans le repo `{failed_repo}` :\n{message}"
            if classify_failure(output) == "rate_limit":
                # Lot 37 : limite de débit du provider IA (429/quota) — remise en file
                # anti-boucle au lieu d'un échec définitif.
                _requeue_rate_limited(config, gitlab, telegram, row, message, branch_name)
            else:
                _fail_task(config, gitlab, telegram, row, message, branch_name)
            drop(repo_names, row)
            # Lot 43 : dégradation contrôlée — une indisponibilité du fournisseur
            # (timeout, 429, 5xx, auth amont) répétée sur N tâches consécutives
            # arrête le lot PROPREMENT au lieu d'échouer chaque tâche restante
            # contre un service mort. Les erreurs de config (401/403/modèle
            # inconnu) ne comptent PAS : elles exigent un humain, pas une pause.
            if classify_provider_failure(exit_code, output):
                provider_failures += 1
                if config.provider_failures_stop > 0 and provider_failures >= config.provider_failures_stop:
                    remaining = [t["row_number"] for t in batch[i:]]
                    stop_early(
                        "provider_unavailable", remaining,
                        f"🤖 *Fournisseur IA indisponible* : {provider_failures} tâche(s) consécutive(s) en échec "
                        "(timeout, 429 ou erreur serveur). Run arrêté proprement — les tâches restantes "
                        f"sont laissées en status::todo (lignes {remaining}). La dégradation contrôlée ne "
                        "change pas de modèle ; seul le fallback optionnel "
                        "(MODEL_FALLBACK_ENABLED, false par défaut) peut le faire.",
                    )
                    stop_requested = True
            elif exit_code != 0:
                provider_failures = 0
        task_results.append(result)
        if stop_requested:
            # La tâche courante figure dans les résultats ; les suivantes ne sont pas démarrées.
            break

    used = {r for result in task_results if result["success"] for r in result["repos"]}
    return [r for r in touched_repos if r in used], task_results


def _repo_scoped_prompt(prompt: str, repo_name: str, repos: list[str]) -> str:
    """Prompt d'une tâche multi-repo, pour l'exécution dans l'un de ses repos."""
    others = ", ".join(r for r in repos if r != repo_name)
    return (
        f"Cette tâche concerne plusieurs repos ({', '.join(repos)}). Tu travailles ici dans "
        f"« {repo_name} » : ne fais que la partie de la tâche qui concerne ce repo. "
        f"La partie {others} est traitée séparément, dans son propre repo.\n\n{prompt}"
    )


def _run_task_guarded(repo_dir: Path, *args: Any, **kwargs: Any) -> tuple[int, str]:
    """run_task(), puis annulation de tout commit ou changement de branche fait par l'IA (lot 20).
    Le pipeline commite lui-même après le scan de secrets : un commit de l'IA y échapperait."""
    before = git_position(repo_dir)
    exit_code, output = run_task(repo_dir, *args, **kwargs)
    undone = undo_agent_git_writes(repo_dir, before)
    if undone:
        logger.warning("[git] %s : %s", repo_dir, undone)
        output = f"{output or ''}\n\n⚠️ {undone}".lstrip()
        if undone.startswith("ÉCHEC") and exit_code == 0:
            exit_code = 1
    return exit_code, output


def _split_repos(value: str | None) -> list[str]:
    return [r.strip() for r in (value or "").split(",") if r.strip()]


def _autonomous_block_reason(config: Config, gitlab: Any, batch: list[dict]) -> tuple[str, str, list[int]] | None:
    """Lot 122 : garde-fous du mode autonome. Retourne (outcome, message, numéros) si le lot ne doit PAS démarrer,
    None sinon. Lecture seule ; une lecture impossible bloque (échec fermé : mieux vaut sauter un tour que
    d'empiler du travail sur un état inconnu). N'agit que si STOP_IF_OPEN_MR / STOP_IF_ERROR sont activés."""
    if not (config.stop_if_open_mr or config.stop_if_error):
        return None
    repos = sorted({r for t in batch for r in _split_repos(t.get("Repo"))})
    if not repos:
        return None

    if config.stop_if_error:
        try:
            errored = gitlab.list_issues_by_label(config.tasks_project, statuses.ERROR)
        except Exception as exc:  # noqa: BLE001
            return ("blocked_unknown", f"lecture des issues status::error impossible ({redact_text(str(exc))[:200]})", [])
        blocking = sorted(
            issue["iid"] for issue in errored
            if isinstance(issue, dict) and isinstance(issue.get("iid"), int)
            and set(repos) & {label[len("repo::"):] for label in (issue.get("labels") or []) if label.startswith("repo::")}
        )
        if blocking:
            return ("blocked_error",
                    "issue(s) status::error à traiter par l'opérateur sur " + ", ".join(repos) + " : "
                    + ", ".join(f"#{n}" for n in blocking), blocking)

    if config.stop_if_open_mr:
        try:
            author = gitlab.current_username() or None
        except Exception:  # noqa: BLE001
            author = None   # sans filtre d'auteur : bloque davantage, jamais moins
        for repo in repos:
            open_mrs = gitlab.list_open_merge_requests(
                f"{config.namespace}/{repo}", config.target_branch(repo), author)
            if open_mrs is None:
                return ("blocked_unknown", f"lecture des MR ouvertes impossible sur {repo}", [])
            if open_mrs:
                iids = sorted(mr["iid"] for mr in open_mrs if isinstance(mr.get("iid"), int))
                return ("blocked_open_mr",
                        f"MR ouverte sur {repo} en attente de merge : " + ", ".join(f"!{n}" for n in iids), iids)
    return None


def _notify_blocked_once(config: Config, telegram: Any, outcome: str, message: str, numbers: list[int]) -> None:
    """Lot 122 : un blocage « status::error » ou « inconnu » demande l'opérateur — une notification Telegram quand
    l'ensemble bloquant CHANGE (marqueur dans STATE_DIR), pas toutes les 45 minutes. Une MR en attente de merge est
    l'état normal du mode autonome : journal seulement."""
    if outcome == "blocked_open_mr":
        return
    marker = config.state_root / "autonomous-block.json"
    signature = json.dumps([outcome, numbers], sort_keys=True)
    try:
        if marker.exists() and marker.read_text(encoding="utf-8") == signature:
            return
    except OSError:
        pass
    _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id,
          f"⏸️ *Run autonome suspendu* — {message}")
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(signature, encoding="utf-8")
    except OSError:
        logger.warning("[AUTONOME] marqueur de notification non écrit (%s)", marker)


def _clear_blocked_marker(config: Config) -> None:
    try:
        (config.state_root / "autonomous-block.json").unlink(missing_ok=True)
    except OSError:
        pass


def _split_by_repo_scope(config: Config, tasks: list[dict]) -> tuple[list[dict], list[dict]]:
    """REPO_SCOPE_SKIP : sépare les tâches dont TOUS les repos sont dans GITLAB_REPOS de celles dont au moins un
    repo n'y est pas (laissées status::todo pour l'autre run). Une tâche sans label repo:: reste dans le lot : la
    validation habituelle la refuse avec un message précis. Une tâche mixte (repos de deux périmètres) n'est
    traitée par aucun run : avertissement explicite."""
    known = set(config.repo_names())
    inside: list[dict] = []
    outside: list[dict] = []
    for task in tasks:
        repos = _split_repos(task.get("Repo"))
        if not repos or all(r in known for r in repos):
            inside.append(task)
            continue
        outside.append(task)
        if any(r in known for r in repos):
            logger.warning("[PÉRIMÈTRE] La tâche #%s mélange des repos de ce run et d'autres (%s) : aucun run séparé ne "
                           "peut la traiter — scinder l'issue", task["row_number"], ", ".join(repos))
    return inside, outside


_REPO_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _repo_dir_problem(config: Config, name: str) -> str | None:
    """Raison de refuser un repo issu d'un label (None : utilisable).

    Nom simple, présent dans GITLAB_REPOS, dossier direct de DATA_DIR et pas un lien
    symbolique. Un dossier absent reste accepté : il est confiné et échoue proprement
    à la préparation de branche."""
    if not _REPO_NAME_RE.fullmatch(name):
        return "nom invalide (nom simple attendu, sans / ni ..)"
    if name not in config.repo_names():
        return "absent de REPOS (GITLAB_REPOS)"
    root = config.data_dir.resolve()
    candidate = root / name
    if candidate.is_symlink() or candidate.resolve() != candidate:
        return "lien symbolique ou chemin hors de DATA_DIR"
    return None


_START_BRANCH_PREFIX = "feat_"


def _start_branch_problem(task: dict, batch_size: int) -> str | None:
    """Raison du refus de la « Branche de départ » d'une tâche, ou None si elle est utilisable.

    Refus explicite (jamais de repli silencieux sur la branche principale : tout le travail serait refait de
    zéro) : tâche dans un lot de plusieurs tâches (une branche de départ ne vaut que pour une tâche seule) ;
    nom invalide pour git ; branche qui n'est pas une branche du pipeline (préfixe `feat_`) — l'issue ne peut
    donc pas faire partir le travail d'une branche protégée ou d'un autre auteur."""
    name = (task.get("StartBranch") or "").strip()
    if not name:
        return None
    if batch_size > 1:
        return ("« Branche de départ » refusée : la tâche est dans un lot de plusieurs tâches (Groupe) ; une "
                "branche de départ ne s'applique qu'à une tâche seule — retire le Groupe ou la ligne")
    try:
        validate_branch_name(name)
    except GitCommandError as exc:
        return f"« Branche de départ » refusée : {exc}"
    if not name.startswith(_START_BRANCH_PREFIX):
        return (f"« Branche de départ » refusée : {name[:80]!r} n'est pas une branche du pipeline "
                f"(le nom doit commencer par `{_START_BRANCH_PREFIX}`)")
    return None


def _reject_invalid_start_branches(
    config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout, batch: list[dict]
) -> list[dict]:
    """Passe en status::error les tâches dont la « Branche de départ » est refusée ; retourne les autres."""
    valid: list[dict] = []
    for task in batch:
        problem = _start_branch_problem(task, len(batch))
        if problem is None:
            valid.append(task)
            continue
        message = f"Tâche ligne {task['row_number']} : {problem}"
        logger.error(message)
        _fail_task(config, gitlab, telegram, task["row_number"], message, "(non créée)")
    return valid


def _reject_invalid_repo_tasks(
    config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout, batch: list[dict]
) -> list[dict]:
    """Passe en status::error les tâches dont un repo est refusé ; retourne les autres."""
    valid: list[dict] = []
    for task in batch:
        repos = _split_repos(task["Repo"])
        problems = [f"{r[:80]!r} : {p}" for r in repos if (p := _repo_dir_problem(config, r))]
        if repos and not problems:
            valid.append(task)
            continue
        detail = "; ".join(problems) or "aucun repo indiqué"
        message = f"Tâche ligne {task['row_number']} : repo(s) refusé(s) avant toute action IA/Git — {detail}"
        logger.error(message)
        _fail_task(config, gitlab, telegram, task["row_number"], message, "(non créée)")
    return valid


_ERROR_FROM_LABELS = statuses.ERROR_FROM


def _mark_task_error(config: Config, gitlab: GitlabSink, row: int, note: str | None) -> None:
    """Passe l'issue en status::error (et poste `note` si fournie)."""
    _safe("Statut → error", gitlab.set_status, config.tasks_project, row, statuses.ERROR, _ERROR_FROM_LABELS)
    if note:
        _safe("Poster note erreur", gitlab.post_note, config.tasks_project, row,
              note + "\n\n" + run_logs.task_log_links(config.log_base_url, row))


def _discard_task(config: Config, gitlab: GitlabSink, row: int, reason: str) -> None:
    logger.warning("Tâche ligne %s écartée : %s", row, reason)
    _mark_task_error(
        config, gitlab, row,
        f"⚠️ **Tâche écartée** : {reason}.\n\n"
        "Rien n'a été testé ni poussé pour cette tâche. Remets `status::todo` pour la relancer.",
    )


# Lot 71 : statuts de publication autorisant le passage en status::to_test —
# l'issue n'est « à tester » que quand le travail est publié (MR ouverte, patch
# local écrit) ou qu'il n'y a objectivement rien à publier (no_changes).
_PUBLISH_TERMINAL_OK = frozenset({"mr_created", "delivered_local", "no_changes"})


def _to_test_candidates(task_results: list[dict], repo_results: list[dict]) -> list[tuple[int, list[str]]]:
    """Lot 71 : (row, lignes de statut) des tâches dont TOUS les repos ont atteint
    un état terminal de publication. Un repo absent des résultats ou en échec
    interdit le label : l'issue reste en status::in_progress (la récupération des
    orphelines la traitera) plutôt qu'un to_test sans MR."""
    par_repo = {r["repo_name"]: r for r in repo_results}
    candidats: list[tuple[int, list[str]]] = []
    for resultat in task_results:
        if not resultat.get("success"):
            continue
        lignes: list[str] = []
        complet = True
        for repo in resultat["repos"]:
            r = par_repo.get(repo)
            if r is None or r.get("status") not in _PUBLISH_TERMINAL_OK:
                complet = False
                break
            if r.get("mr_url"):
                lignes.append(f"- `{repo}` : MR — {r['mr_url']}")
            elif r.get("status") == "delivered_local":
                lignes.append(f"- `{repo}` : livraison locale (patch, aucun push)")
            else:
                lignes.append(f"- `{repo}` : aucun changement à publier")
        if complet:
            candidats.append((resultat["row_number"], lignes))
    return candidats


def _confirm_to_test_after_publish(
    config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout,
    task_results: list[dict], repo_results: list[dict],
) -> int:
    """Lot 71 : pose status::to_test APRÈS la publication, pour les tâches dont
    tous les repos sont publiés (MR ouverte) ou livrés localement.

    Le label posé avant les tests (comportement antérieur) restait en place si le
    run était interrompu pendant les tests ou le push : la récupération des
    orphelines ne regarde que status::in_progress, l'issue restait bloquée en
    to_test sans MR. Désormais, une issue to_test SIGNIFIE toujours « MR ouverte,
    à tester » ; toute interruption antérieure laisse l'issue en in_progress et
    passe par la récupération. Un échec de transition (GitLab indisponible) est
    tracé et notifié sans faire échouer le run : le travail est publié, seule la
    trace du label est en retard (l'issue reste en in_progress, récupérable)."""
    confirmees = 0
    for row, lignes in _to_test_candidates(task_results, repo_results):
        note = ("✅ **Publication terminée** — la tâche est à tester :\n\n"
                + ("\n".join(lignes) if lignes else "- (aucun changement à publier)"))
        try:
            gitlab.set_status_confirmed(
                config.tasks_project, row, statuses.TO_TEST, [statuses.IN_PROGRESS],
            )
            _safe("Poster note publication", gitlab.post_note, config.tasks_project, row, note)
            confirmees += 1
        except Exception as exc:  # noqa: BLE001 — le travail est publié, la transition ne doit pas casser le run
            detail = redact_text(f"{type(exc).__name__}: {exc}")
            logger.error("Tâche #%s : statut to_test non confirmé après publication : %s", row, detail)
            _safe("Notifier to_test non confirmé", telegram.send_message, config.telegram_chat_id,
                  f"⚠️ *Statut to_test non confirmé* pour la tâche #{row} alors que la publication a abouti.\n"
                  f"{detail[:400]}")
    if confirmees:
        run_state.mark(config, run_state.PHASE_STATUS_TO_TEST, detail=f"tâches={confirmees}")
    return confirmees


def _recover_orphaned_tasks(config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout) -> int:
    """Sort de status::in_progress les issues orphelines d'un run précédent
    interrompu brutalement (kill -9, panne machine, crash du process).

    Appelée une fois le verrou acquis : aucun autre run n'est en cours, donc
    une issue encore en in_progress est forcément orpheline. Seules celles non
    modifiées depuis `lock_stale_minutes` sont traitées, pour ne pas toucher à
    une issue qu'un humain vient de labelliser à la main. Elles passent en
    status::error (et pas todo) : si c'est la tâche elle-même qui fait planter
    le process, la relancer automatiquement bouclerait indéfiniment.
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=config.lock_stale_minutes)
    issues = gitlab.list_issues_by_label(
        config.tasks_project, statuses.IN_PROGRESS, updated_before=cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    if config.scoped_issue_recovery:
        repo = config.repo_names()[0]
        candidates = [i["iid"] for i in issues if repo_scope.owns(i, repo, statuses.IN_PROGRESS)]
        rows = []
        for iid in dict.fromkeys(candidates):
            # Refresh immediately before this mutation. GET/PUT is not atomic:
            # exclusive ownership of the repo is still required.
            try:
                fresh = gitlab.get_issue(config.tasks_project, iid)
                if (not isinstance(fresh, dict) or fresh.get("iid") != iid
                        or not repo_scope.owns(fresh, repo, statuses.IN_PROGRESS)):
                    continue
                updated = datetime.fromisoformat(fresh["updated_at"])
                if updated.tzinfo is None or updated >= cutoff:
                    continue
            except Exception:
                logger.warning("[PÉRIMÈTRE] Orphelin non vérifiable #%s : aucune mutation", iid)
                continue
            _mark_task_error(config, gitlab, iid, "⚠️ **Run précédent interrompu** : issue du dépôt local restée en cours. Vérifie le log avant toute relance.")
            rows.append(iid)
    else:
        rows = [i["iid"] for i in issues]
        for row in rows:
            _mark_task_error(
                config, gitlab, row,
                "⚠️ **Run précédent interrompu** : cette tâche est restée en `status::in_progress` "
                "(processus tué ou planté). Vérifie le log, puis remets `status::todo` pour la relancer.",
            )
    if not rows:
        return 0
    logger.warning("%d tâche(s) orpheline(s) en status::in_progress : %s", len(rows), rows)
    _safe("Notification Telegram", telegram.send_message,
        config.telegram_chat_id,
        f"⚠️ *{len(rows)} tâche(s) orpheline(s)* trouvée(s) en `status::in_progress` "
        f"(run précédent interrompu) → passée(s) en `status::error` : lignes {rows}",
    )
    return len(rows)


def _fail_task(
    config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout, row: int, message: str, branch_name: str
) -> None:
    _safe(
        "Statut → error",
        gitlab.set_status, config.tasks_project, row, statuses.ERROR,
        statuses.ERROR_FROM,
    )
    log_links = run_logs.task_log_links(config.log_base_url, row)
    _safe(
        "Poster note erreur",
        gitlab.post_note, config.tasks_project, row,
        f"❌ **Erreur** : {message[:3000]}\n\n{log_links}",
    )
    _safe(
        "Notifier erreur tâche", telegram.send_message, config.telegram_chat_id,
        f"❌ *Tâche en erreur* (ligne {row})\nBranche : `{branch_name}`\n{log_links}\nDétail : {message[:500]}",
    )


def _requeue_rate_limited(
    config: Config, gitlab: GitlabSink, telegram: TelegramClient | NotificationFanout, row: int, detail: str, branch_name: str,
) -> None:
    """Lot 37 : limite de débit (provider IA ou API GitLab) → remise en `status::todo`
    au lieu de `status::error`. La tâche sera reprise par un run ultérieur ; le travail
    déjà fait reste sur la branche (reprise possible avec `--issue N --resume`, lot 32).
    Anti-boucle : délai minimum avant reprise (TASK_RATE_LIMIT_BACKOFF_SEC) et plafond de
    remises par issue et par fenêtre (TASK_RATE_LIMIT_REQUEUE_MAX) — au-delà, retour à
    `status::error` définitif : un humain doit intervenir."""
    verdict = rate_limit.record_requeue(config, row)
    if verdict == "exhausted":
        logger.error(
            "Tâche #%s : limite de débit répétée (%d remises en file sur la fenêtre anti-boucle) "
            "— status::error définitif", row, config.rate_limit_requeue_max,
        )
        _fail_task(
            config, gitlab, telegram, row,
            f"Limite de débit répétée ({config.rate_limit_requeue_max} remises en file sur la fenêtre "
            f"anti-boucle) : {detail}", branch_name,
        )
        return
    logger.warning("Tâche #%s : limite de débit — remise en status::todo (reprise au plus tôt dans %ds)",
                   row, config.rate_limit_backoff_sec)
    _safe(
        "Statut → todo (limite de débit)", gitlab.set_status, config.tasks_project,
        row, statuses.TODO, [statuses.IN_PROGRESS],
    )
    log_links = run_logs.task_log_links(config.log_base_url, row)
    _safe(
        "Poster note limite de débit", gitlab.post_note, config.tasks_project, row,
        f"⏳ **Limite de débit** (IA ou API GitLab) : la tâche est remise en `status::todo` au lieu de "
        f"`status::error` — ce n'est pas un bug.\n\nElle sera reprise automatiquement par un run ultérieur "
        f"(au plus tôt dans {config.rate_limit_backoff_sec} s — délai anti-boucle). Pour reprendre le travail "
        f"déjà présent sur la branche `{branch_name}` : `python3 main.py --issue {row} --resume` (lot 32).\n\n"
        f"{log_links}\n\nDétail : {detail[:800]}",
    )
    _safe(
        "Notifier limite de débit", telegram.send_message, config.telegram_chat_id,
        f"⏳ *Limite de débit* (ligne {row}) : remise en `status::todo` — reprise au plus tôt dans "
        f"{config.rate_limit_backoff_sec} s (anti-boucle).",
    )


def _test_with_autocorrect(
    config: Config, repo_name: str, repo_dir: Path, repo_type: str | None,
    *, task_budgets: list[budgets.TaskBudget] | None = None,
    run_tests_exec: Callable[[Path, str | None, int], CmdResult] | None = None,
) -> AutocorrectOutcome:
    """Lot 48 : la boucle de test + correction vit dans `autocorrect.py` (interface inchangée).

    Pipeline fournit ses coutures À L'APPEL — `run_tests` (ré-export de tests_runner),
    `_run_task_guarded` (appel IA gardé, lot 20) et `snapshot_tree` (ré-export
    d'autocorrect_guard) — résolues dans cet espace de noms au moment de l'appel :
    les patchs des tests sur `pipeline.run_tests`, `pipeline.run_task`,
    `pipeline._run_task_guarded` et `pipeline.snapshot_tree` continuent de
    s'appliquer, et la caractérisation lot 48 reste verte sans modification.

    run_tests_exec (lot 71) : exécuteur de tests de substitution passé par
    _test_commit_push (l'empaquetage capture l'empreinte JUSTE AVANT chaque run
    de tests) ; None : le ré-export historique, comportement inchangé."""
    return autocorrect.test_with_autocorrect(
        config, repo_name, repo_dir, repo_type,
        task_budgets=task_budgets,
        run_tests=run_tests_exec or run_tests, run_agent=_run_task_guarded, snapshot_tree=snapshot_tree,
    )


def _reconcile_push_failure(
    config: Config, gitlab: GitlabSink, repo_name: str, branch_name: str,
    push_result: CmdResult, repo_dir: Path,
) -> tuple[str, str]:
    """Lot 42 (point 3) : un push en échec n'est PAS automatiquement un push qui
    n'a pas eu lieu — le serveur peut l'avoir appliqué alors que la réponse
    locale a été perdue. Avant toute conclusion (et toute réécriture) : classer
    l'erreur, puis vérifier EN LECTURE SEULE la branche distante et comparer son
    SHA au HEAD local.

    Retourne (verdict, explication) :
    - "confirmed"  : branche distante au SHA local — le push a eu lieu ;
    - "absent"     : branche distante absente — le push n'a pas eu lieu ;
    - "diverged"   : branche distante à un autre SHA — le push courant n'est
      pas arrivé (contenu antérieur présent) ;
    - "unresolved" : réconciliation impossible — décision laissée à l'opérateur ;
    - "auth" / "conflict" / "permanent" : échec certain côté git, aucune
      réconciliation utile, aucune relance automatique."""
    kind = classify_push_failure(push_result.stderr or push_result.stdout or "")
    if kind in ("auth", "conflict", "permanent"):
        explanations = {
            "auth": "erreur d'authentification : une répétition ne corrigera pas un jeton expiré",
            "conflict": "push rejeté par GitLab (non fast-forward, branche protégée ou hook) : "
                        "décision humaine requise sur la branche",
            "permanent": "erreur permanente : vérifier le dépôt distant avant de relancer",
        }
        return kind, explanations.get(kind, "échec certain, pas de réconciliation")
    position = git_position(repo_dir)
    local_sha = position[1] if position else None
    project = f"{config.namespace}/{repo_name}"
    op = f"push:{project}:{branch_name}"
    try:
        state, remote_sha = gitlab.branch_head(project, branch_name)
    except Exception as exc:  # noqa: BLE001 — une réconciliation défaillante vaut « indécis »
        logger.warning("[GitLab] %s : vérification de la branche distante impossible : %s", op, exc)
        state, remote_sha = "unknown", None
    if state == "present" and local_sha and remote_sha == local_sha:
        return "confirmed", (
            f"branche distante présente au SHA local {local_sha[:12]} : le push a eu lieu, "
            "la réponse a été perdue — suite normale (recherche de MR), aucune réécriture"
        )
    if state == "present":
        remote_txt = (remote_sha or "SHA inconnu")[:12]
        local_txt = (local_sha or "?")[:12]
        return "diverged", (
            f"branche distante présente à un autre SHA ({remote_txt} ≠ local {local_txt}) : "
            "le push courant n'a pas abouti — vérifier la branche avant de relancer"
        )
    if state == "absent":
        return "absent", "branche distante absente : le push n'a pas eu lieu"
    return "unresolved", (
        "réconciliation impossible (API GitLab) : on ignore si le push a eu lieu — "
        "vérifier la branche et la MR sur GitLab avant toute relance"
    )



# Lot 37 : la sortie COMPLÈTE des tests part dans un fichier de log (lién vers le viewer) ;
# la note GitLab garde seulement l'extrait de fin. Borne de sécurité au cas où une suite
# pathologique produirait un flux gigantesque (le viewer lit les logs bornés de toute façon).
_MAX_TEST_LOG_BYTES = setting('pipeline.max_test_log_bytes', 64 * 1024 * 1024)


def _write_test_log(config: Config, repo_name: str, combined: str) -> str | None:
    """Lot 37 : écrit la sortie complète des tests dans un log 0600 du run (best-effort :
    un échec d'écriture ne bloque jamais le run). Retourne le nom du fichier, ou None."""
    try:
        log = run_logs.allocate_log(config.log_dir, f"tests-{repo_name}", repo=repo_name, phase="tests")
        if len(combined) > _MAX_TEST_LOG_BYTES:
            combined = combined[:_MAX_TEST_LOG_BYTES] + f"\n[TRONQUÉ] sortie limitée à {_MAX_TEST_LOG_BYTES} octets\n"
        log.write_text(combined, encoding="utf-8")
        log.chmod(0o600)
        return log.name
    except OSError as exc:
        logger.warning("[tests] sortie complète non écrite pour %s : %s", repo_name, exc)
        return None


def _baselines_publication(
    config: Config, touched_repos: list[str], branch_name: str,
) -> dict[str, str | None]:
    """Lot 84 (bloquant sécurité n°5) : baseline de la politique de publication par
    repo — l'arbre du POINT DE DÉPART de la branche (merge-base avec la branche
    cible), pour que le diff classé couvre TOUT ce que la MR montrera, y compris
    les commits déjà sur la branche avant une reprise (une modification de
    .gitlab-ci.yml commitée avant une interruption échappait au classement quand
    la baseline était la photo post-préparation). La photo (snapshot_tree) reste
    calculée : elle normalise l'index avant l'IA et sert de REPLI quand la
    merge-base est incalculable — repli TRACÉ (warning), jamais silencieux : le
    classement est alors réduit au diff du run, l'angle mort d'origine en averti."""
    baselines: dict[str, str | None] = {r: snapshot_tree(config.data_dir / r) for r in touched_repos}
    for repo in touched_repos:
        depart = merge_base_tree(config.data_dir / repo, config.target_branch(repo), branch_name)
        if depart is not None:
            baselines[repo] = depart
        else:
            logger.warning(
                "[publication] %s : point de départ de la branche `%s` incalculable — classement "
                "réduit au diff du run (repli photo post-préparation) : vérifiez la branche cible locale",
                repo, branch_name,
            )
    return baselines


def _test_commit_push(
    config: Config,
    gitlab: GitlabSink,
    telegram: TelegramClient | NotificationFanout,
    touched_repos: list[str],
    branch_name: str,
    task_descriptions: list[dict],
    baselines: dict[str, str | None] | None = None,
    *,
    task_budgets: dict[int, budgets.TaskBudget] | None = None,
    run_deadline: float | None = None,
    stop_out: dict | None = None,
    review_fix_left: int | None = None,
) -> list[dict]:
    """Teste, commit/push et crée la MR pour chaque repo touché.

    `review_fix_left` : corrections IA encore permises après un VERDICT: FAIL d'une revue ECC
    (None = ECC_REVIEW_FIX_MAX_ATTEMPTS). Une correction relance cette fonction pour le repo (toute la chaîne de
    contrôles est refaite sur le nouveau contenu) avec un crédit de moins.
 Retourne le
    détail par repo (statut + lien MR le cas échéant) pour le récapitulatif final.

    baselines (lot 40, affiné lot 84) : état de départ de chaque repo pour le
    classement du diff publié — l'arbre du POINT DE DÉPART de la branche
    (merge-base avec la branche cible) quand il est calculable : les commits déjà
    sur la branche avant une reprise sont classés comme le reste (une modification
    de .gitlab-ci.yml commitée avant une interruption apparaît dans la MR et est
    désormais contrôlée) ; en repli (merge-base incalculable), la photo juste
    après la préparation de branche, avec warning (classement réduit au diff du
    run). Présent : le push peut être bloqué (tests/validation modifiés...).
    Absent (appel direct hors pipeline) : la politique de contenu n'est pas
    évaluée, l'empreinte du contenu reste active.

    Lot 43 : `task_budgets` transmet les budgets des tâches liées à chaque repo
    (la boucle de correction s'arrête quand ils sont épuisés) ; `run_deadline`
    (RUN_BUDGET_TOTAL_SEC) arrête PROPREMENT le traitement des repos restants.

    NOTE — divergence assumée par rapport au workflow n8n : côté n8n, "Commit
    et push projet" et "Créer la MR" n'ont pas `continueOnFail`, donc un échec
    (après les 3 retries) y stoppe tout le workflow, même si d'autres repos
    étaient encore en attente. Ici, un échec sur un repo est isolé (logué +
    notifié) et n'empêche pas le traitement des repos suivants — choix
    délibéré, confirmé par l'utilisateur du pipeline.
    """
    repo_results: list[dict] = []

    for i, repo_name in enumerate(touched_repos, start=1):
        logger.info("[REPO %d/%d] %s", i, len(touched_repos), repo_name)
        if run_deadline is not None and budgets.now() >= run_deadline:
            # Lot 43 : le budget du run est épuisé — les repos restants ne sont
            # ni testés ni poussés ; leurs tâches repassent en error avec une
            # note explicite (le travail IA reste sur les branches locales).
            for skipped in touched_repos[i - 1:]:
                logger.warning("[REPO] %s : budget du run épuisé — tests/push non lancés", skipped)
                for match in (d for d in task_descriptions if skipped in d["repos"]):
                    _mark_task_error(
                        config, gitlab, match["row_number"],
                        f"⏸️ **Budget du run épuisé** (RUN_BUDGET_TOTAL_SEC) : `{skipped}` n'a été ni testé ni "
                        "poussé. Le travail de l'IA reste sur la branche locale ; remets `status::todo` pour "
                        "relancer (ou `--issue N --resume`).",
                    )
                repo_results.append({"repo_name": skipped, "status": "run_budget_exhausted", "mr_url": None,
                                     "fix_attempts": 0, "modified_tests": []})
            if stop_out is not None:
                stop_out.setdefault("reason", "run_budget_exhausted")
            break
        repo_dir = config.data_dir / repo_name
        repo_type = config.repo_type(repo_name)
        matches = [d for d in task_descriptions if repo_name in d["repos"]]
        sealed: dict[str, str] = {}
        e2e_problem = ""
        e2e_result: CmdResult | None = None
        if enabled_for(config, repo_type):
            try:
                # Avant l'auto-correction unitaire : celle-ci ne peut pas changer
                # les specs de tâche puis présenter les nouvelles attentes comme validées.
                sealed = seal_specs(repo_dir, [m["row_number"] for m in matches])
            except (OSError, ValueError) as exc:
                e2e_problem = redact_text(str(exc))
        # Lot 41 : à partir d'ici, les tests (et l'auto-correction éventuelle) tournent.
        run_state.mark(
            config, run_state.PHASE_TESTS_ATTEMPTED, repo=repo_name,
            detail="issues=" + (",".join(str(m["row_number"]) for m in matches) or "(aucune)"),
        )
        # Lot 71 : l'empreinte du contenu VALIDÉ est photographiée JUSTE AVANT chaque
        # run de tests (la dernière avant le run qui réussit fait foi). L'empreinte
        # lot 40 seule était calculée après les tests : un fichier modifié pendant
        # leur exécution (test récalcitrant, processus résiduel) était indexé,
        # photographié APRÈS coup et publié comme s'il avait été validé. Là, la
        # publication exige que l'arbre actuel égale encore la photo d'avant tests
        # (evaluate_publication, paramètre validated_tree) : contenu testé = contenu
        # publié, octets compris (vérification par octets du publish_gate).
        empreintes_pre_tests: list[str | None] = []

        def _run_tests_capturant(repo: Path, rt: str | None, timeout: int,
                                 _empreintes: list[str | None] = empreintes_pre_tests) -> CmdResult:
            # Lot 83 (B023) : la liste de CETTE itération est figée dans le défaut
            # d'argument (évalué à la définition) — la fermeture et la lecture
            # aval (validated_tree) partagent exactement le même objet, même si
            # le nom empreintes_pre_tests est recréé à l'itération suivante.
            _empreintes.clear()
            _empreintes.append(snapshot_tree(repo))
            return run_tests(repo, rt, timeout)

        repo_task_budgets = [task_budgets[m["row_number"]] for m in matches
                             if task_budgets and m["row_number"] in task_budgets] or None

        def _lancer_tests_et_corrections(_budgets: list[budgets.TaskBudget] | None = repo_task_budgets,
                                         _rn: str = repo_name, _rd: Path = repo_dir, _rt: str | None = repo_type,
                                         _exec: Callable[..., CmdResult] = _run_tests_capturant) -> AutocorrectOutcome:
            return _test_with_autocorrect(config, _rn, _rd, _rt, task_budgets=_budgets, run_tests_exec=_exec)

        autocorrect = _lancer_tests_et_corrections()
        result = autocorrect.result
        fix_attempts = autocorrect.attempts
        modified_tests = autocorrect.modified_tests
        oom = autocorrect.oom
        env_failure = autocorrect.env_failure
        stop_reason = autocorrect.stop_reason
        if stop_reason:
            logger.warning(
                "[REPO] %s : corrections arrêtées après %d tentative(s) — %s",
                repo_name, fix_attempts, budgets.stop_reason_label(stop_reason),
            )
        if result.ok:
            run_state.mark(config, run_state.PHASE_TESTS_VALIDATED, repo=repo_name,
                           detail=f"{fix_attempts} tentative(s) de correction")
        else:
            run_state.mark(config, run_state.PHASE_TESTS_FINISHED, repo=repo_name, detail="tests en échec")

        status_txt = ("✅ pass" if result.ok
                      else ("🧠 tués faute de mémoire" if oom
                            else ("🧩 panne d'environnement" if env_failure else "❌ fail")))
        fix_note = f" (après {fix_attempts} tentative(s) d'auto-correction)" if fix_attempts else ""
        # stdout ET stderr : Jest, Karma et Maven écrivent leur bilan sur stderr, et npm met seulement sa bannière
        # sur stdout. On garde la FIN de la sortie (bilan et échecs), pas le début (bannière).
        combined = "\n".join(part for part in (result.stdout, result.stderr) if part)
        excerpt = combined[-1500:]
        summary = summarize_tests(combined)
        summary_line = f"\n{summary}" if summary else ""
        # Lot 37 : la sortie COMPLÈTE part dans un fichier (lien viewer) — la note ne garde
        # que l'extrait de fin, lisible, et renvoie vers l'intégralité.
        test_log_link = ""
        test_log_name = _write_test_log(config, repo_name, combined)
        if test_log_name:
            try:
                test_log_link = run_logs.viewer_url(config.log_base_url, name=test_log_name)
            except ValueError:
                test_log_link = ""
        full_output_line = f"\n\nSortie complète : {test_log_link}" if test_log_link else ""
        for match in matches:
            _safe(
                "Poster note test",
                gitlab.post_note, config.tasks_project, match["row_number"],
                f"**Test {repo_name}** : {status_txt}{fix_note}{summary_line}\n\n```\n{excerpt}\n```{full_output_line}",
            )

        if not result.ok and oom:
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"🧠 *Mémoire insuffisante* sur `{repo_name}` : tests tués, pas d'auto-correction\n"
                f"Branche : `{branch_name}`\nCause : {oom}",
            )
            for match in matches:
                _mark_task_error(config, gitlab, match["row_number"], _oom_issue_note(repo_name, oom))
            repo_results.append({"repo_name": repo_name, "status": "tests_oom", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": []})
            continue

        if not result.ok and env_failure:
            # Lot 37 : panne d'environnement (registre npm, disque plein, sandbox Chromium,
            # paquet manquant) — pas d'auto-correction, note explicite, pas de push.
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"🧩 *Panne d'environnement* sur `{repo_name}` : tests non exécutés, pas d'auto-correction\n"
                f"Branche : `{branch_name}`\nCause : {env_failure}",
            )
            for match in matches:
                _mark_task_error(config, gitlab, match["row_number"], _env_failure_issue_note(repo_name, env_failure))
            repo_results.append({"repo_name": repo_name, "status": "tests_env_failed", "mr_url": None,
                                 "fix_attempts": fix_attempts, "modified_tests": []})
            continue

        if not result.ok:
            stop_txt = (
                f" Corrections arrêtées après {fix_attempts} tentative(s) : "
                f"{budgets.stop_reason_label(stop_reason)}." if stop_reason else ""
            )
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"⚠️ *Tests échoués* sur `{repo_name}`{fix_note}\nBranche : `{branch_name}`\n"
                f"Extrait : {excerpt[:500]}" + (f"\nSortie complète : {test_log_link}" if test_log_link else ""),
            )
            for match in matches:
                _mark_task_error(
                    config, gitlab, match["row_number"],
                    f"❌ **Tests en échec** sur `{repo_name}` : rien n'a été poussé.{stop_txt} "
                    "Remets `status::todo` pour relancer.",
                )
            repo_results.append({"repo_name": repo_name, "status": "tests_failed", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
            continue

        # Critères d'acceptation : tests verts -> passe IA en lecture seule (corrections bornées) AVANT e2e et commit.
        criteria = acceptance.criteria_of(matches) if config.acceptance_enabled else []
        if criteria:
            gate = acceptance.run_gate(
                config, repo_name, repo_dir, criteria,
                run_agent=_run_task_guarded, snapshot_tree=snapshot_tree,
                base_tree=(baselines or {}).get(repo_name),
                tests_summary=acceptance.summary_for_prompt(result.stdout, result.stderr),
                retest=_lancer_tests_et_corrections, task_budgets=repo_task_budgets,
            )
            if gate.outcome is not None:
                result = gate.outcome.result
                fix_attempts += gate.outcome.attempts
                modified_tests = gate.outcome.modified_tests or modified_tests
            for match in matches:
                if not match.get("criteres"):
                    continue
                report = acceptance.report_for_row(match["row_number"], repo_name, gate)
                if gate.ok:
                    _safe("Poster note critères", gitlab.post_note, config.tasks_project, match["row_number"], report)
                else:
                    _mark_task_error(config, gitlab, match["row_number"],
                                     report + "\n\nRien n'a été poussé. Corrige l'issue ou le code puis remets `status::todo`.")
            if not gate.ok:
                for match in matches:
                    if not match.get("criteres"):
                        _mark_task_error(config, gitlab, match["row_number"],
                                         f"❌ **Non poussé** : les critères d'acceptation d'une autre issue du lot "
                                         f"bloquent `{repo_name}`. Remets `status::todo` pour relancer.")
                _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id,
                      f"❌ *Critères d'acceptation non validés* sur `{repo_name}` — rien n'a été poussé.\n"
                      f"Branche : `{branch_name}`\n{gate.reason}")
                repo_results.append({"repo_name": repo_name, "status": "acceptance_failed", "mr_url": None,
                                     "fix_attempts": fix_attempts,
                                     "modified_tests": [c.path for c in modified_tests]})
                continue

        # Sécurité : Semgrep + Trivy (service scanner) après tests et critères, avant e2e et commit.
        if security_scan.enabled(config):
            sec = security_scan.run_gate(
                config, repo_name, repo_dir,
                run_agent=_run_task_guarded, snapshot_tree=snapshot_tree,
                base_tree=(baselines or {}).get(repo_name),
                retest=_lancer_tests_et_corrections, task_budgets=repo_task_budgets,
            )
            if sec.outcome is not None:
                result = sec.outcome.result
                fix_attempts += sec.outcome.attempts
                modified_tests = sec.outcome.modified_tests or modified_tests
            note = security_scan.report_note(repo_name, sec)
            if sec.ok:
                if sec.attempts or sec.report.findings or sec.report.errors:
                    for match in matches:
                        _safe("Poster note sécurité", gitlab.post_note, config.tasks_project, match["row_number"], note)
            else:
                for match in matches:
                    _mark_task_error(config, gitlab, match["row_number"],
                                     note + "\n\nRien n'a été poussé. Corrige le code ou la dépendance puis remets `status::todo`.")
                _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id,
                      f"❌ *Contrôles de sécurité non validés* sur `{repo_name}` — rien n'a été poussé.\n"
                      f"Branche : `{branch_name}`\n{sec.reason}")
                repo_results.append({"repo_name": repo_name, "status": "security_failed", "mr_url": None,
                                     "fix_attempts": fix_attempts,
                                     "modified_tests": [c.path for c in modified_tests]})
                continue

        if enabled_for(config, repo_type):
            e2e_result = (CmdResult(2, "", e2e_problem) if e2e_problem
                          else run_task_e2e(config, repo_dir, sealed))
            # Lot 37 : « un test échoue » (le run a eu lieu) distinct de « n'a pas pu
            # s'exécuter » (setup, navigateur, rapport) — et la cause va dans Telegram.
            e2e_kind = e2e_status(e2e_result)
            note = f"**E2E de tâche — {repo_name}** : " + (e2e_result.stdout if e2e_result.ok else e2e_result.stderr)
            for match in matches:
                _safe("Poster note E2E", publish_e2e_note, config, gitlab,
                      match["row_number"], note, e2e_result)
            if e2e_kind != "passed":
                cause = e2e_cause(e2e_result)
                if e2e_kind == "failed":
                    for match in matches:
                        _mark_task_error(config, gitlab, match["row_number"],
                                         "❌ **E2E de tâche : test(s) en échec** : rien n'a été poussé. "
                                         "Corrige le test ou l'application puis remets status::todo.")
                    _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id,
                          f"❌ *E2E : test(s) en échec* sur `{repo_name}` — rien n'a été poussé.\nCause : {cause}")
                    e2e_status_name = "task_e2e_failed"
                else:
                    for match in matches:
                        _mark_task_error(config, gitlab, match["row_number"],
                                         "⚠️ **E2E de tâche non exécuté** : rien n'a été poussé. Vérifie "
                                         "l'environnement (navigateur, application, spec) puis remets status::todo.")
                    _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id,
                          f"⚠️ *E2E non exécuté* sur `{repo_name}` — rien n'a été poussé.\nCause : {cause}")
                    e2e_status_name = "task_e2e_unavailable"
                repo_results.append({"repo_name": repo_name, "status": e2e_status_name, "mr_url": None,
                                     "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
                continue

        try:
            changed = has_changes(repo_dir)
        except (GitCommandError, UnsafeGitConfig) as exc:
            # Lot 1 (F) : une erreur git n'est ni « des changements » ni « rien à pousser ».
            git_error = redact_text(str(exc))
            logger.error("%s : indexation git impossible — %s", repo_name, git_error)
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"❌ *Erreur git* sur `{repo_name}` : rien n'a été poussé.\n{git_error[:500]}",
            )
            for match in matches:
                _mark_task_error(
                    config, gitlab, match["row_number"],
                    f"❌ **Erreur git** sur `{repo_name}` : rien n'a été poussé. Vérifie le dépôt "
                    f"(index, droits, .git/config) puis remets status::todo.\n\nDétail : {git_error[:1500]}",
                )
            repo_results.append({"repo_name": repo_name, "status": "git_error", "mr_url": None,
                                 "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
            continue
        if not changed:
            # Lot 71 : « arbre de travail propre » ne veut PAS dire « rien à publier ».
            # En reprise d'un run interrompu entre le commit et le push/MR, la branche
            # porte des commits non publiés : le flux continue vers le push (idempotent)
            # et la création de MR (idempotente, lot 42). Sans ça, le résultat était un
            # faux succès no_changes : rien n'était poussé ni ouvert.
            ahead = commits_beyond(repo_dir, config.target_branch(repo_name), branch_name)
            if not ahead:   # 0 commit au-dessus de la base, ou incalculable (échec fermé)
                if ahead is None:
                    logger.warning("[REPO] %s : comptage des commits de `%s` impossible — statut no_changes", repo_name, branch_name)
                logger.info("%s : aucun changement à pousser.", repo_name)
                repo_results.append({"repo_name": repo_name, "status": "no_changes", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
                continue
            logger.info("[REPO] %s : %d commit(s) déjà sur `%s`, non publiés — poursuite du push/MR (reprise, lot 71)",
                        repo_name, ahead, branch_name)

        # .gitignore incomplet : build/secrets restés hors de l'index par has_changes() (signalés après le push)
        excluded = excluded_untracked_files(repo_dir)
        # Secrets dans le CONTENU du diff indexé (lot 15) : avant les relectures IA et le push.
        # Lot 46 : durée réelle du contrôle consignée dans le registre `sec`.
        # Lot 71 : base_branch transmise — second passage sur les OCTETS BRUTS de tout ce
        # qui sera poussé (diff indexé + commits base...HEAD) : les fichiers à octet nul
        # ou classés `binary` et les commits créés pendant le run n'échappent plus au scan.
        secrets_debut = time.monotonic()
        secrets = scan_staged_secrets(repo_dir, config, base_branch=config.target_branch(repo_name))
        costs.record_scan("gitleaks", (time.monotonic() - secrets_debut) * 1000)
        if secrets is not None and secrets.blocked:
            logger.error("%s : push bloqué — %s", repo_name, secrets.blocked)
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"🔑 *Push bloqué* sur `{repo_name}` : {secrets.blocked}\nBranche : `{branch_name}`",
            )
            for match in matches:
                _mark_task_error(config, gitlab, match["row_number"], secrets.note)
            repo_results.append({"repo_name": repo_name, "status": "secret_detected", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
            continue
        if secrets is not None and secrets.note:
            for match in matches:
                _safe("Poster note secrets", gitlab.post_note, config.tasks_project, match["row_number"], secrets.note)
        # Lot 37 : clés en clair dans la config opencode du repo (opencode.json) — gitleaks
        # ne voit que le diff, ce scan lit le fichier courant ; même blocage que les secrets.
        # Lot 46 : durée réelle du contrôle consignée dans le registre `sec`.
        opencode_debut = time.monotonic()
        opencode_json = scan_opencode_json(repo_dir, config)
        costs.record_scan("opencode_json", (time.monotonic() - opencode_debut) * 1000)
        if opencode_json is not None and opencode_json.blocked:
            logger.error("%s : push bloqué — %s", repo_name, opencode_json.blocked)
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"🔑 *Push bloqué* sur `{repo_name}` : {opencode_json.blocked}\nBranche : `{branch_name}`",
            )
            for match in matches:
                _mark_task_error(config, gitlab, match["row_number"], opencode_json.note)
            repo_results.append({"repo_name": repo_name, "status": "secret_detected", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
            continue
        if opencode_json is not None and opencode_json.note:
            for match in matches:
                _safe("Poster note secrets", gitlab.post_note, config.tasks_project, match["row_number"], opencode_json.note)
        commit_desc = next((m["description"] for m in matches), repo_name)
        conventional_commit = False  # True si le message vient d'ECC (déjà Conventional Commits)
        ecc = run_ecc_checks(repo_dir, config, config.log_dir, commit_desc)
        if ecc is not None:
            for note in ecc.notes:
                for match in matches:
                    _safe("Poster note ECC", gitlab.post_note, config.tasks_project, match["row_number"], note)
            if not ecc.tree_clean:
                # Un appel IA censé être en lecture seule a modifié le dépôt et l'état d'avant n'a pas
                # pu être restauré : ces modifications n'ont pas été testées, on ne commit pas.
                logger.error("%s : dépôt modifié par un appel ECC et non restauré — rien n'est poussé.", repo_name)
                _safe("Notification Telegram", telegram.send_message,
                    config.telegram_chat_id,
                    f"❌ *ECC* : `{repo_name}` modifié et non restauré — rien n'a été poussé.",
                )
                for match in matches:
                    _mark_task_error(
                        config, gitlab, match["row_number"],
                        f"❌ **ECC** : le dépôt `{repo_name}` a été modifié par un appel IA de relecture et n'a pas "
                        "pu être restauré. Rien n'a été poussé. Remets `status::todo` pour relancer.",
                    )
                repo_results.append({"repo_name": repo_name, "status": "review_dirty", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
                continue
            if ecc.blocked and ecc.fixable:
                fix_left = config.ecc_review_fix_max_attempts if review_fix_left is None else review_fix_left
                if fix_left > 0:
                    done, why = review_fix.apply_fix(
                        config, repo_name, repo_dir, ecc, run_agent=_run_task_guarded,
                        task_budgets=repo_task_budgets, attempt=config.ecc_review_fix_max_attempts - fix_left + 1)
                    if done:
                        logger.info("%s : correction après une revue ECC en FAIL — contrôles relancés", repo_name)
                        repo_results.extend(_test_commit_push(
                            config, gitlab, telegram, [repo_name], branch_name, task_descriptions, baselines,
                            task_budgets=task_budgets, run_deadline=run_deadline, stop_out=stop_out,
                            review_fix_left=fix_left - 1))
                        continue
                    ecc.blocked = f"{ecc.blocked} ; correction automatique impossible : {why}"
            if ecc.blocked:
                logger.error("%s : push bloqué — %s", repo_name, ecc.blocked)
                _safe("Notification Telegram", telegram.send_message,
                    config.telegram_chat_id,
                    f"🛡️ *Push bloqué* sur `{repo_name}` : {ecc.blocked}\nBranche : `{branch_name}`",
                )
                for match in matches:
                    _mark_task_error(
                        config, gitlab, match["row_number"],
                        f"🛡️ **Push bloqué** sur `{repo_name}` : {ecc.blocked} (voir la note de revue ci-dessus). "
                        "Rien n'a été poussé. Corrige puis remets `status::todo`.",
                    )
                repo_results.append({"repo_name": repo_name, "status": "review_blocked", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
                continue
            if ecc.commit_message:
                commit_desc = ecc.commit_message
                conventional_commit = True

        # Lot 40 : barrière de publication — classification du diff publié (politique de
        # contenu) + empreinte du contenu validé. Échec fermé : arbre incalculable,
        # état de départ manquant ou tests obligatoires non passés → rien n'est poussé.
        # Lot 71 : validated_tree = empreinte photographiée JUSTE AVANT le run de tests
        # qui a réussi — l'arbre actuel doit encore l'égaler, sinon la validation
        # portait sur un autre contenu (fichier modifié pendant les tests) et le
        # push est refusé.
        baseline = baselines.get(repo_name) if baselines is not None else None
        validated_tree = (empreintes_pre_tests[-1]
                          if (empreintes_pre_tests and result.ok) else None)
        pub = evaluate_publication(
            config, repo_dir, repo_name, branch_name, baseline,
            policy_active=baselines is not None,
            tests_ok=result.ok,
            modified_tests=modified_tests,
            secrets=secrets,
            opencode_json=opencode_json,
            ecc=ecc,
            validated_tree=validated_tree,
        )
        if pub.blocked:
            blocked_reason = pub.reason or ", ".join(pub.reasons[:3])
            logger.error("%s : push bloqué — %s", repo_name, blocked_reason)
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"⛔ *Push bloqué* sur `{repo_name}` (politique de publication) : {blocked_reason}\n"
                f"Branche : `{branch_name}`",
            )
            for match in matches:
                _mark_task_error(
                    config, gitlab, match["row_number"],
                    publication_blocked_issue_note(repo_name, branch_name, pub.reasons, pub.report_name),
                )
            repo_results.append({"repo_name": repo_name, "status": "publication_blocked", "mr_url": None,
                                 "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
            continue

        expected_tree = pub.staged_tree if (config.publish_integrity_check and pub.active and pub.staged_tree) else None
        # Lot 71 : chaîne d'empreintes complète — contenu d'AVANT les tests (= arbre
        # actuel, vérifié dans evaluate_publication) = expected_tree, revérifié au
        # moment du commit, qui est construit sur CET arbre (commit-tree + update-ref
        # atomique dans git_ops). La fenêtre lot 41 reste encadrée : si le run est tué
        # entre push_attempted et pushed, run_state porte la trace pour la réconciliation.
        run_state.mark(
            config, run_state.PHASE_PUSH_ATTEMPTED, repo=repo_name,
            detail="issues=" + (",".join(str(m["row_number"]) for m in matches) or "(aucune)"),
        )
        try:
            remote_ns, remote_token, remote_url = config.code_remote(repo_name)
            push_result = commit_and_push(
                repo_dir, branch_name, commit_desc, remote_ns, repo_name, remote_token,
                dry_run=config.dry_run, conventional=conventional_commit, timeout=config.git_timeout_sec,
                gitlab_url=remote_url, expected_tree=expected_tree,
                push=not isinstance(gitlab, LocalDelivery),
            )
        except PublicationMismatch as exc:
            # Lot 40 : le contenu a changé entre la validation (tests) et le push —
            # validation invalidée, rien n'est commité ni poussé.
            mismatch = redact_text(str(exc))
            logger.error("%s : publication invalidée — %s", repo_name, mismatch)
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"♻️ *Publication invalidée* sur `{repo_name}` : contenu changé après la validation\n"
                f"Branche : `{branch_name}`\n{mismatch[:400]}",
            )
            for match in matches:
                _mark_task_error(
                    config, gitlab, match["row_number"],
                    publication_invalidated_issue_note(repo_name, branch_name, mismatch),
                )
            repo_results.append({"repo_name": repo_name, "status": "publication_invalidated", "mr_url": None,
                                 "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
            continue
        if not push_result.ok:
            # Lot 42 : avant de déclarer l'échec, réconcilier — la réponse locale
            # peut manquer alors que GitLab a appliqué le push. Décision expliquée
            # (note d'issue distincte par verdict), jamais de relance à l'aveugle.
            verdict, explanation = _reconcile_push_failure(
                config, gitlab, repo_name, branch_name, push_result, repo_dir,
            )
            if verdict == "confirmed":
                logger.warning("[REPO] %s : push confirmé par réconciliation — %s", repo_name, explanation)
                run_state.mark(config, run_state.PHASE_PUSHED, repo=repo_name,
                               detail="confirmé par réconciliation (réponse locale perdue)")
            else:
                push_error = redact_text(push_result.stderr)
                logger.error("Échec du push sur %s (verdict %s) : %s", repo_name, verdict, push_error)
                _safe("Notification Telegram", telegram.send_message,
                    config.telegram_chat_id,
                    f"❌ *Échec du push* sur `{repo_name}`\n{push_error[:500]}",
                )
                if verdict == "absent":
                    issue_note = (
                        f"❌ **Push échoué** sur `{repo_name}` : le code n'a pas été poussé "
                        f"(vérifié : branche distante absente, branche `{branch_name}`).\n\n"
                        f"```\n{push_error[:1500]}\n```\nRemets `status::todo` pour relancer."
                    )
                elif verdict == "permanent":
                    issue_note = (
                        f"❌ **Push échoué** sur `{repo_name}` (branche `{branch_name}`) : erreur "
                        "permanente — vérifie le dépôt distant avant de relancer. "
                        "Remets `status::todo` après correction."
                    )
                elif verdict == "conflict":
                    issue_note = (
                        f"❌ **Push rejeté** sur `{repo_name}` (branche `{branch_name}`) : "
                        "non fast-forward, branche protégée ou hook GitLab — une relance donnerait "
                        "le même résultat. Arbitre la branche (merge de la cible, droits) puis "
                        "remets `status::todo`."
                    )
                elif verdict == "auth":
                    issue_note = (
                        f"❌ **Push refusé (authentification)** sur `{repo_name}` : une répétition "
                        "ne corrigera pas un jeton expiré ou des droits insuffisants. Vérifie le "
                        "token et les droits puis remets `status::todo`."
                    )
                elif verdict == "diverged":
                    issue_note = (
                        f"❌ **Push non abouti** sur `{repo_name}` (branche `{branch_name}`) : la "
                        f"branche distante est à un autre SHA que le dépôt local. {explanation}. "
                        "Vérifie la branche sur GitLab puis remets `status::todo`."
                    )
                else:  # unresolved
                    issue_note = (
                        f"❌ **Push indécis** sur `{repo_name}` (branche `{branch_name}`) : "
                        f"{explanation}. Ne relance pas sans vérifier : une MR a pu être déjà créée."
                    )
                for match in matches:
                    _mark_task_error(config, gitlab, match["row_number"], issue_note)
                repo_results.append({"repo_name": repo_name, "status": "push_failed", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
                continue

        run_state.mark(config, run_state.PHASE_PUSHED, repo=repo_name)

        if excluded:
            excluded_note = _excluded_files_note(repo_name, excluded, branch_name)
            for match in matches:
                _safe(
                    "Poster note fichiers exclus",
                    gitlab.post_note, config.tasks_project, match["row_number"], excluded_note,
                )
            _safe("Notification Telegram", telegram.send_message,
                config.telegram_chat_id,
                f"⚠️ `{repo_name}` : {len(excluded)} fichier(s) laissé(s) hors du commit (build/secrets) — complète le .gitignore",
            )

        if modified_tests:
            # Choix assumé : on ne bloque PAS (corriger un test réellement faux est légitime),
            # mais on le rend visible là où un humain relira avant de merger.
            tests_note = modified_tests_issue_note(repo_name, modified_tests, fix_attempts, branch_name)
            for match in matches:
                _safe(
                    "Poster note tests modifiés",
                    gitlab.post_note, config.tasks_project, match["row_number"], tests_note,
                )

        # Lot interne 49 (L41-0) : livraison locale — le commit existe (push=False),
        # on s'arrête AVANT toute création de MR : patch `format-patch base..branche`
        # écrit dans results/<id>/, retours déjà enregistrés par l'adaptateur.
        if isinstance(gitlab, LocalDelivery):
            try:
                patch = write_local_patch(repo_dir, branch_name, config.target_branch(repo_name))
            except Exception as exc:  # noqa: BLE001 — même discipline que la création de MR
                local_error = redact_text(str(exc))
                logger.error("%s : patch de livraison locale impossible — %s", repo_name, local_error)
                for match in matches:
                    _mark_task_error(
                        config, gitlab, match["row_number"],
                        f"❌ **Livraison locale** : génération du patch impossible sur `{repo_name}` "
                        f"(branche `{branch_name}`, commit conservé).\n\nDétail : {local_error[:1200]}",
                    )
                repo_results.append({"repo_name": repo_name, "status": "local_delivery_failed", "mr_url": None,
                                     "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
                continue
            patch_name = gitlab.record_patch(repo_name, branch_name, patch) if patch is not None else None
            if patch_name is None:
                # Défensif : has_changes() a garanti des changements, un commit existe —
                # un patch vide signifierait une branche sans commit au-dessus de la base.
                logger.warning("%s : aucun commit au-dessus de la base — pas de patch", repo_name)
            delivery_note = (
                f"📦 **Livraison locale** sur `{repo_name}` : branche `{branch_name}` conservée "
                + (f"— patch `{patch_name}`" if patch_name else "— aucun commit au-dessus de la base")
                + ". Aucun push, aucune MR, aucun appel GitLab."
            )
            for match in matches:
                _safe("Note livraison locale", gitlab.post_note, config.tasks_project,
                      match["row_number"], delivery_note)
            repo_results.append({"repo_name": repo_name, "status": "delivered_local", "mr_url": None,
                                 "patch": patch_name, "fix_attempts": fix_attempts,
                                 "modified_tests": [c.path for c in modified_tests]})
            continue

        mr_description = "\n".join(f"- {m['description']}" for m in matches) or "Tâche automatisée OpenCode"
        if e2e_result is not None:
            mr_description += "\n\n### E2E de tâche\n" + e2e_result.stdout
        if modified_tests:
            mr_description += "\n\n" + modified_tests_mr_section(modified_tests)
        if excluded:
            mr_description += "\n\n" + _excluded_files_mr_section(excluded)
        secrets_note = secrets.note if secrets is not None else None
        review_section = mr_review_summary_section(ecc, secrets_note, matches, config)
        if review_section:
            mr_description += "\n\n" + review_section
        mr_prefix = config.mr_draft_prefix if config.mr_draft else ""
        mr_title = merge_request_title(commit_desc, conventional_commit, repo_name, branch_name, mr_prefix)
        try:
            mr = gitlab.create_merge_request(
                f"{config.namespace}/{repo_name}", branch_name, config.target_branch(repo_name),
                mr_title, mr_description, config.mr_draft,
            )
            logger.info("MR créée pour %s : %s", repo_name, mr.get("web_url"))
            run_state.mark(config, run_state.PHASE_MR_CREATED, repo=repo_name,
                           detail=str(mr.get("web_url") or ""))
            # Lot 33 : les rapports de relecture/sécurité accompagnent la MR (notes de
            # discussion), là où le relecteur décide du merge — l'issue les reçoit déjà.
            # iid absent (doubles de test anciens) ou -1 (dry-run) : rien à poster.
            mr_iid = mr.get("iid") if isinstance(mr, dict) else None
            if isinstance(mr_iid, int) and mr_iid >= 0:
                for review_note in _mr_review_notes(ecc, secrets_note):
                    _safe("Poster note MR", gitlab.post_merge_request_note,
                          f"{config.namespace}/{repo_name}", mr_iid, review_note)
            repo_results.append({"repo_name": repo_name, "status": "mr_created", "mr_url": mr.get("web_url"), "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})
        except Exception as exc:  # noqa: BLE001 — on notifie plutôt que de crasher le run entier
            mr_error = redact_text(str(exc))
            logger.error("Échec création MR sur %s : %s", repo_name, mr_error)
            _safe("Notification Telegram", telegram.send_message, config.telegram_chat_id, f"❌ *Échec création MR* sur `{repo_name}`\n{mr_error}")
            for match in matches:
                _mark_task_error(
                    config, gitlab, match["row_number"],
                    f"❌ **Création de la MR échouée** sur `{repo_name}` : la branche `{branch_name}` "
                    f"a bien été poussée, crée la MR à la main.\n\nDétail : {mr_error[:1500]}",
                )
            repo_results.append({"repo_name": repo_name, "status": "mr_failed", "mr_url": None, "fix_attempts": fix_attempts, "modified_tests": [c.path for c in modified_tests]})

    return repo_results

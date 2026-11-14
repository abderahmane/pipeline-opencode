"""État durable du run courant — détection et explication des exécutions interrompues (lot 41).

Un seul fichier : `.pipeline-run-state.json` dans STATE_DIR (ou DATA_DIR à défaut),
écrit ATOMIQUEMENT (fichier temporaire + fsync + os.replace) à chaque transition
importante du run. Il n'existe que PENDANT un run : supprimé à la fin propre ; trouvé
au démarrage du run suivant, il prouve que le run précédent a été tué (SIGKILL, panne
machine, OOM) et décrit précisément où il s'est arrêté.

Pourquoi ce fichier alors que l'historique JSONL existe déjà ? L'historique n'est
écrit qu'à la FIN d'un run (best-effort, dans un finally) : un run tué brutalement
n'y laisse AUCUNE trace. Ce fichier, lui, est écrit AVANT chaque action risquée
(lancement de l'IA, tests, commit/push, création de MR), ce qui permet au run suivant
d'archiver un enregistrement `outcome="interrupted"` expliquant la dernière étape
confirmée — l'historique des tentatives est préservé (une entrée par tentative),
jamais écrasé.

Invariants :
- le fichier n'existe que sous le verrou principal (flock, lock.py) : s'il est présent
  au démarrage, aucun autre run n'est actif sur ce STATE_DIR — c'est forcément le reste
  d'un run mort. Deux reprises simultanées d'une même tâche sont donc impossibles :
  la seconde est refusée par le verrou avant de toucher au moindre état ;
- les transitions sont atomiques : un lecteur voit l'ancien contenu complet ou le
  nouveau, jamais un fichier à moitié écrit ; le remplacement ne suit pas les liens
  symboliques (os.replace remplace le lien lui-même) ;
- une action distante n'est JAMAIS supposée échouée parce que la réponse locale manque :
  `push_attempted` sans `pushed` au moment du crash déclenche une VÉRIFICATION en
  lecture seule (existence de la branche via l'API GitLab), pas une relance.

Politique des états ambigus (chaque décision est loguée, archivée dans l'historique,
et testée — aucune reprise aveugle) :
- `agent_started` sans `agent_finished` : travail partiel possible dans le repo.
  Aucune relance automatique de l'IA : les issues restées en `status::in_progress`
  passent en `status::error` par la récupération d'orphelines existante (un humain
  relance avec `--issue N --resume`, lot 32, s'il le souhaite) ;
- `push_attempted` sans `pushed` : la branche existe sur GitLab → « le push a
  probablement eu lieu, vérifier la MR » ; la branche est absente → « le push n'a pas
  eu lieu » ; la vérification échoue → « indécis, décision laissée à l'opérateur ».
  Dans les trois cas, le constat est archivé et rien n'est relancé automatiquement ;
- fichier illisible (tronqué, corrompu, non JSON) : archivé comme interrupted/malformed,
  puis le run repart propre — un état inexploitable ne bloque jamais le pipeline ;
- fichier résiduel déjà marqué terminé (fenêtre microseconde entre la fin du run et la
  suppression) : archivé comme simple résidu, sans aucun constat d'interruption.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import history
from .config import Config

logger = logging.getLogger(__name__)

SCHEMA = 1
_MAX_PHASES = 200
# Alias public (lot 45) : bornage défensif des phases consignées dans l'historique.
MAX_PHASES = _MAX_PHASES

# Phases confirmées, dans l'ordre approximatif d'un run (noms de code en anglais,
# messages de log en français). Chaque phase est horodatée avec son contexte
# (issue, repo, détail) : la dernière entrée du fichier EST la dernière étape confirmée.
PHASE_STARTED = "started"
PHASE_TASKS_SELECTED = "tasks_selected"
PHASE_BRANCHES_READY = "branches_ready"
PHASE_AGENT_STARTED = "agent_started"
PHASE_AGENT_FINISHED = "agent_finished"
PHASE_STATUS_TO_TEST = "status_to_test_confirmed"
PHASE_TESTS_ATTEMPTED = "tests_attempted"
PHASE_TESTS_FINISHED = "tests_finished"
PHASE_TESTS_VALIDATED = "tests_validated"
PHASE_PUSH_ATTEMPTED = "push_attempted"
PHASE_PUSHED = "pushed"
PHASE_MR_CREATED = "mr_created"

PHASE_INTERRUPTED = "interrupted"
OUTCOME_INTERRUPTED = "interrupted"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _entry(phase: str, *, issue: int | None = None, repo: str | None = None,
           detail: str | None = None) -> dict[str, Any]:
    return {"phase": phase, "at": _now(), "issue": issue, "repo": repo, "detail": detail}


class _RunState:
    """État du run courant (en mémoire) et son fichier sur disque."""

    def __init__(self, config: Config, record: dict[str, Any]) -> None:
        self.config = config
        self.record = record

    @property
    def path(self) -> Path:
        return self.config.run_state_file


_CURRENT: ContextVar[_RunState | None] = ContextVar("pipeline_run_state", default=None)


def _write_atomic(path: Path, text: str) -> None:
    """Écriture ATOMIQUE dans le même dossier : temporaire + fsync + os.replace.

    Un lecteur (ou un crash à n'importe quel instant) voit l'ancien contenu complet
    ou le nouveau — jamais un fichier à moitié écrit. os.replace remplace un éventuel
    lien symbolique POSÉ SUR le fichier cible sans le suivre : l'attaque par lien ne
    détourne pas l'écriture (motif différent de write_state_file, qui ne tronque pas
    un fichier déjà présent).

    Lot 75 : le DOSSIER est synchronisé après le remplacement — os.replace est
    durable côté fichier (fsync du temporaire avant le remplacement) mais l'entrée
    du répertoire elle-même peut ne pas l'être : après une coupure de courant, le
    fichier pouvait réapparaître dans son état d'AVANT le remplacement (ou ne pas
    réapparaître du tout), et un fichier d'état périmé ferait archiver une
    interruption fausse au run suivant. Best-effort : un système de fichiers qui
    refuse le fsync de répertoire est logué, l'écriture reste un succès."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".run-state-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _sync_directory(dossier: Path) -> None:
    """fsync du répertoire : rend durable le remplacement (os.replace) et la
    suppression d'une entrée. Best-effort : OSError logué, jamais levé — un
    filesystem sans support (ou un test sur tmpfs exotique) ne doit pas casser
    l'écriture d'état, qui reste atomique côté contenu."""
    try:
        fd = os.open(dossier, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        logger.debug("fsync du dossier %s impossible (ouverture) : %s", dossier, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.warning("fsync du dossier %s impossible : %s", dossier, exc)
    finally:
        os.close(fd)


def _save(state: _RunState) -> bool:
    """Écrit l'état courant ; un échec disque est logué sans jamais interrompre le run
    (même discipline best-effort que le heartbeat et l'historique). Retourne True si
    l'écriture a réussi : sans fichier fiable, le contexte n'est pas ouvert et les
    marks suivants restent des no-op (un état à moitié tenu vaut mieux pas d'état)."""
    try:
        _write_atomic(state.path, json.dumps(state.record, ensure_ascii=False))
        return True
    except OSError as exc:
        logger.error("État du run non écrit (%s) : %s", state.path, exc)
        return False


def begin(config: Config, *, run_id: str, target_issue: int | None, attempt_no: int) -> None:
    """Ouvre l'état du run courant (fichier écrit, contexte posé).

    `run_id` : identifiant stable de l'exécution (le même que les logs et
    l'historique). `attempt_no` : numéro de TENTATIVE pour la tâche ciblée
    (1 + nombre d'archives « interrupted » précédentes pour la même cible) ;
    `attempt_id` : identifiant distinct de CETTE tentative."""
    record: dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": run_id,
        "attempt_id": uuid.uuid4().hex[:12],
        "attempt_no": attempt_no,
        "pid": os.getpid(),
        "started_at": _now(),
        "updated_at": _now(),
        "target_issue": target_issue,
        "issues": [],
        "branch_name": None,
        "phases": [_entry(PHASE_STARTED)],
        "outcome": None,
    }
    state = _RunState(config, record)
    if _save(state):
        _CURRENT.set(state)


def mark(
    config: Config, phase: str, *, issue: int | None = None, repo: str | None = None,
    detail: str | None = None, branch: str | None = None, issues: list[int] | None = None,
) -> None:
    """Confirme une étape du run (no-op hors d'un run ouvert : les tests unitaires
    qui appellent les fonctions du pipeline directement n'écrivent rien)."""
    state = _CURRENT.get()
    if state is None:
        return
    record = state.record
    record["phases"].append(_entry(phase, issue=issue, repo=repo, detail=detail))
    if len(record["phases"]) > _MAX_PHASES:
        # Borne défensive : on garde les phases les plus récentes (la dernière
        # confirmée est la seule dont la récupération a besoin).
        del record["phases"][: len(record["phases"]) - _MAX_PHASES]
    record["updated_at"] = _now()
    if branch:
        record["branch_name"] = branch
    if issues:
        record["issues"] = sorted({*record["issues"], *issues})
    if issue is not None and issue not in record["issues"]:
        record["issues"].append(issue)
    _save(state)


def mark_interrupted(config: Config, detail: str) -> None:
    """Marque le run comme interrompu (SIGTERM, Ctrl-C, exception fatale) et CONSERVE
    le fichier : le run suivant l'archivera sous outcome="interrupted" avec la
    dernière étape confirmée. Ne remplace jamais un historique : il le complète."""
    state = _CURRENT.get()
    if state is None:
        return
    state.record["outcome"] = OUTCOME_INTERRUPTED
    state.record["updated_at"] = _now()
    state.record["phases"].append(_entry(PHASE_INTERRUPTED, detail=detail[:500]))
    _save(state)


def finish(config: Config) -> dict[str, Any] | None:
    """Fin propre du run : le fichier d'état disparaît. Sa présence au démarrage
    suivant reste donc la preuve d'un run tué (aucun faux positif possible).

    Lot 45 : retourne l'enregistrement d'état (None hors d'un run ouvert) pour que
    l'historique conserve les phases horodatées et l'identifiant de tentative —
    le fichier disparaît, la traçabilité des étapes reste."""
    state = _CURRENT.get()
    if state is None:
        return None
    _CURRENT.set(None)
    try:
        state.path.unlink(missing_ok=True)
    except OSError as exc:
        logger.error("Fichier d'état de run non supprimé (%s) : %s", state.path, exc)
    return dict(state.record)


def state_snapshot() -> dict[str, Any] | None:
    """Instantané léger {attempt_id, phases} du run courant, lecture seule et
    copie défensive — None hors d'un run ouvert. Lot 45 : la même matière que
    finish() retourne, pour le chemin où le run meurt AVANT sa fin propre
    (marqueur interrupted compris). Ne lève jamais et n'altère jamais l'état."""
    state = _CURRENT.get()
    if state is None:
        return None
    return {"attempt_id": state.record.get("attempt_id"),
            "phases": [dict(p) for p in state.record.get("phases") or []]}


def next_attempt_no(config: Config, target_issue: int | None) -> int:
    """Numéro de la tentative courante : 1 + nombre d'archives « interrupted » déjà
    enregistrées pour la même cible. L'historique des tentatives est ainsi préservé
    et lisible (tentative 1, 2, 3...) sans jamais écraser les entrées précédentes."""
    previous = [
        r for r in history.read_records(config)
        if r.get("outcome") == OUTCOME_INTERRUPTED and r.get("target_issue") == target_issue
    ]
    return len(previous) + 1


def _load_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Lit le fichier d'état d'un run précédent. Retourne (enregistrement, None) ou
    (None, raison) — jamais d'exception : un état inexploitable est un cas normal.
    Lot 75 : un encodage invalide (octets non UTF-8) est une raison normalisée —
    avant, l'UnicodeDecodeError remontait jusqu'à la récupération qui abandonnait,
    laissant le fichier en place pour être écrasé par le run suivant sans archive."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"illisible ({exc.strerror or exc})"
    except UnicodeDecodeError as exc:
        return None, f"encodage invalide (UTF-8 attendu) : {exc}"
    if not raw.strip():
        return None, "vide"
    try:
        record = json.loads(raw)
    except ValueError:
        return None, "non JSON (tronqué ou corrompu)"
    if not isinstance(record, dict):
        return None, "structure inattendue"
    return record, None


def _confirmed(phases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [p for p in phases if isinstance(p, dict) and isinstance(p.get("phase"), str)]


def _pending_keys(phases: list[dict[str, Any]], started_phase: str, finished_phase: str) -> list[Any]:
    """Entités (issues ou repos) dont l'étape « started » est confirmée mais pas
    l'étape « finished » : exactement ce qui reste AMBIGU après un crash."""
    started: list[Any] = []
    for p in phases:
        key = p.get("issue") if started_phase in (PHASE_AGENT_STARTED,) else p.get("repo")
        if p.get("phase") == started_phase and key is not None and key not in started:
            started.append(key)
    for p in phases:
        key = p.get("issue") if started_phase in (PHASE_AGENT_STARTED,) else p.get("repo")
        if p.get("phase") == finished_phase and key in started:
            started.remove(key)
    return started


def _reconcile_push(config: Config, gitlab: Any, repo: str, branch: str | None) -> dict[str, str]:
    """Vérifie en LECTURE SEULE si la branche est arrivée sur GitLab. Ne relance
    jamais rien : produit un constat expliqué, archivé tel quel."""
    verdict = {"repo": repo, "branch": branch or "", "remote": "unverified", "decision": ""}
    if not branch:
        verdict["decision"] = "branche inconnue : vérification impossible, décision laissée à l'opérateur"
        return verdict
    try:
        exists = gitlab.branch_exists(f"{config.namespace}/{repo}", branch)
    except Exception as exc:  # noqa: BLE001 — un client défaillant vaut « indécis », pas un plantage
        logger.warning("[REPRISE] vérification de la branche %s/%s impossible : %s", config.namespace, repo, exc)
        exists = None
    if exists is True:
        verdict["remote"] = "present"
        verdict["decision"] = (
            "branche présente sur GitLab : le push a probablement eu lieu — vérifier la MR ; "
            "aucune relance automatique"
        )
    elif exists is False:
        verdict["remote"] = "absent"
        verdict["decision"] = "branche absente : le push n'a pas eu lieu — la reprise normale recréera la branche"
    else:
        verdict["decision"] = "vérification impossible (API GitLab) : décision laissée à l'opérateur"
    return verdict


def _archive(config: Config, record: dict[str, Any] | None, problem: str | None,
             reconciliation: list[dict[str, str]], archived_file: str | None = None) -> dict[str, Any]:
    """Construit l'enregistrement d'historique outcome="interrupted" (ou résidu).
    archived_file (lot 75) : nom du fichier d'archive sur disque quand l'état
    était inexploitable (encodage invalide, non JSON...) — les octets bruts
    restent inspectables, l'historique n'en cite que le nom."""
    if record is None:
        return {
            "run_id": None,
            "started_at": None,
            "finished_at": _now(),
            "duration_sec": None,
            "dry_run": config.dry_run,
            "target_issue": None,
            "outcome": OUTCOME_INTERRUPTED,
            "branch_name": None,
            "tasks_total": 0,
            "tasks_ok": 0,
            "tasks_ko": 0,
            "repo_results": [],
            "error": f"run précédent interrompu : état de run {problem}",
            "interrupted": {
                "reason": f"état de run {problem}", "malformed": True,
                "last_confirmed_phase": None, "pending": {}, "reconciliation": [],
                "archived_file": archived_file,
            },
        }
    phases = _confirmed(record.get("phases") or [])
    # Le marqueur « interrupted » dit OÙ le run est mort, pas ce qui est confirmé :
    # la dernière étape CONFIRMÉE est la dernière phase utile avant lui.
    confirmed_phases = [p for p in phases if p.get("phase") != PHASE_INTERRUPTED]
    last = confirmed_phases[-1] if confirmed_phases else None
    last_phase = last.get("phase") if last else None
    pending_agents = _pending_keys(confirmed_phases, PHASE_AGENT_STARTED, PHASE_AGENT_FINISHED)
    pending_pushes = _pending_keys(confirmed_phases, PHASE_PUSH_ATTEMPTED, PHASE_PUSHED)
    pending: dict[str, list[Any]] = {}
    if pending_agents:
        pending["agent_started"] = pending_agents
    if pending_pushes:
        pending["push_attempted"] = pending_pushes
    reason = "fichier d'état présent au démarrage (run précédent tué avant sa fin)"
    outcome = OUTCOME_INTERRUPTED
    if record.get("outcome") not in (None, OUTCOME_INTERRUPTED):
        # Fenêtre microseconde entre la fin du run et la suppression du fichier.
        reason = f"fichier résiduel d'un run déjà terminé (outcome={record.get('outcome')})"
        outcome = str(record.get("outcome"))
    error = (
        f"run précédent interrompu (tentative n°{record.get('attempt_no')}) : "
        f"dernière étape confirmée = {last_phase or '(aucune)'}"
    )
    return {
        "run_id": record.get("run_id"),
        "attempt_id": record.get("attempt_id"),
        "attempt_no": record.get("attempt_no"),
        "started_at": record.get("started_at"),
        "finished_at": _now(),
        "duration_sec": None,
        "dry_run": config.dry_run,
        "target_issue": record.get("target_issue"),
        "outcome": outcome,
        "branch_name": record.get("branch_name"),
        "issues": record.get("issues") or [],
        "tasks_total": 0,
        "tasks_ok": 0,
        "tasks_ko": 0,
        "repo_results": [],
        "error": error,
        "interrupted": {
            "reason": reason,
            "malformed": False,
            "last_confirmed_phase": last_phase,
            "pending": pending,
            "reconciliation": reconciliation,
        },
    }


# Lot 75 : archives d'états inexploitables conservées dans le STATE_DIR — au-delà,
# les plus anciennes sont supprimées (l'historique JSONL garde la trace de chaque
# archive ; le plafond ne porte que les octets bruts inspectables).
_MALFORMED_KEEP = 5


def _archive_malformed_bytes(path: Path) -> str | None:
    """Lot 75 : garde une copie des OCTETS BRUTS d'un état de run inexploitable
    avant de l'effacer — un fichier tronqué ou mal encodé est une preuve (bug,
    disque plein, écriture interrompue) : l'écraser sans garder les octets
    détruisait l'élément dont l'opérateur aurait besoin. Retourne le NOM du fichier
    d'archive (None si la copie a échoué : le run continue, le log fait foi).
    Nom unique (horodatage + suffixe aléatoire) : deux états inexploitables dans
    la même seconde ne se disputent pas le même fichier d'archive. Plafonné :
    seules les _MALFORMED_KEEP archives les plus récentes restent."""
    horodatage = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    cible = path.with_name(f"{path.name}.corrupt-{horodatage}-{uuid.uuid4().hex[:6]}")
    try:
        octets = path.read_bytes()
        fd = os.open(cible, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(octets)
            f.flush()
            os.fsync(f.fileno())
        _sync_directory(path.parent)
    except OSError as exc:
        logger.warning("Archive de l'état de run inexploitable impossible (%s) : %s", cible.name, exc)
        return None
    anciennes = sorted(path.parent.glob(path.name + ".corrupt-*"))
    for vieille in anciennes[:-_MALFORMED_KEEP]:
        try:
            vieille.unlink(missing_ok=True)
        except OSError:
            pass
    return cible.name


def recover_interrupted_run(config: Config, gitlab: Any, telegram: Any,
                            reconcile_remote: bool = True) -> int:
    """Archive puis efface l'état d'un run précédent tué. Appelée SOUS le verrou,
    avant d'ouvrir le nouvel état : la présence du fichier prouve qu'aucun autre
    run n'est actif, donc que son propriétaire est mort. Retourne 1 si un état
    abandonné a été archivé, 0 sinon. Ne lève jamais : une récupération impossible
    ne doit pas empêcher le run de démarrer (le log fait foi).

    reconcile_remote=False (lot interne 49, L41-0) : livraison locale — les pushes
    précédents n'ont jamais quitté la machine, il n'existe aucune branche distante
    à réconcilier ; l'archive note simplement l'absence de réconciliation."""
    path = config.run_state_file
    if not path.exists():
        return 0
    archived_file: str | None = None
    try:
        record, problem = _load_file(path)
        if record is None:
            # Lot 75 : état inexploitable (encodage invalide, non JSON, vide,
            # structure inattendue) — les octets bruts sont ARCHIVÉS sur disque
            # avant que le fichier ne soit effacé : écraser sans garder la preuve
            # détruisait l'élément dont le diagnostic aurait besoin.
            archived_file = _archive_malformed_bytes(path)
        reconciliation: list[dict[str, str]] = []
        if record is not None and reconcile_remote:
            phases = _confirmed(record.get("phases") or [])
            branch = record.get("branch_name")
            for repo in _pending_keys(phases, PHASE_PUSH_ATTEMPTED, PHASE_PUSHED):
                reconciliation.append(_reconcile_push(config, gitlab, str(repo), branch))
        archive = _archive(config, record, problem, reconciliation, archived_file=archived_file)
        history.append_record(config, archive)
        summary = archive["error"] or "état de run résiduel archivé"
        if archived_file:
            summary += f" — octets bruts archivés dans {archived_file}"
        for verdict in reconciliation:
            logger.warning("[REPRISE] %s : %s", verdict["repo"], verdict["decision"])
        logger.warning(
            "[REPRISE] Run précédent interrompu archivé (outcome=%s) : %s — le fichier d'état est effacé.",
            archive.get("outcome"), summary,
        )
        _notify(config, telegram, archive)
    except Exception as exc:  # noqa: BLE001 — ne jamais bloquer le run pour une récupération
        logger.error("Récupération de l'état de run interrompu impossible : %s", exc)
        return 0
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.error("Fichier d'état interrompu non supprimé (%s) : %s", path, exc)
    return 1


def _notify(config: Config, telegram: Any, archive: dict[str, Any]) -> None:
    """Avertissement Telegram best-effort (jamais bloquant, jamais en double du
    récap du run : un seul message court au démarrage)."""
    if not (config.telegram_chat_id or config.slack_webhook_url or
            (config.resend_api_key and config.email_from and config.email_to)):
        return
    interrupted = archive.get("interrupted") or {}
    pending = interrupted.get("pending") or {}
    lines = [f"⏸️ *Run précédent interrompu* — archivé (tentative n°{archive.get('attempt_no') or '?'})",
             f"Dernière étape confirmée : `{interrupted.get('last_confirmed_phase') or '(aucune)'}`"]
    if pending.get("agent_started"):
        lines.append(f"Tâche(s) avec IA en cours au moment du crash : {pending['agent_started']} "
                     "(travail partiel possible ; reprise possible avec `--issue N --resume`)")
    for verdict in interrupted.get("reconciliation") or []:
        lines.append(f"Push en suspens sur `{verdict['repo']}` : {verdict['decision']}")
    try:
        telegram.send_message(config.telegram_chat_id, "\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Avertissement Telegram de reprise non envoyé : %s", exc)

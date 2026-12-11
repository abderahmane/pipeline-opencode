"""V2-L12: read-only PA admission, separate from the existing issue trust gate.

PA is the release authority; closure is an optional diagnostic, not proof.
No cross-worker reservation is implied by a GitLab GET or label PUT.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from . import repo_scope, statuses
from .gitlab_client import issue_text_fingerprint
from .issue_trust import is_allowed_user, parse_allowlist, provenance_problem

logger = logging.getLogger(__name__)
_PROJECT = r"PRJ-[A-Za-z0-9][A-Za-z0-9_-]{0,95}"
_REVISION = r"REV-[A-Za-z0-9][A-Za-z0-9_-]{0,95}"
_STABLE = r"ISS-[A-Za-z0-9][A-Za-z0-9_-]{0,95}"
_NUMERIC = r"ISS-[0-9]{3,6}"
_REPO = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
_MARKER = "<!-- project-architect:"
_LEGACY = re.compile(
    rf"{_MARKER} project=({_PROJECT}) issue=({_STABLE}) revision=({_REVISION}) hash=sha256:([0-9a-f]{{64}}) -->"
)
_V2 = re.compile(
    rf"{_MARKER} project=({_PROJECT}) issue=({_NUMERIC}) revision=({_REVISION}) "
    rf"contract=2(?: depends=({_NUMERIC}(?:,{_NUMERIC})*))? hash=sha256:([0-9a-f]{{64}}) -->"
)
_EDIT = re.compile(r"^\s*(?:changed the description\b|changed title\b)", re.I)
_NOTE_MARKER = "<!-- opencode-admission-v2-l12 -->"


class AdmissionError(ValueError):
    """Fixed diagnostic, safe to log without remote text."""


class AdmissionReader(Protocol):
    def current_username(self) -> str: ...
    def get_issue(self, project: str, iid: int) -> dict | None: ...
    def list_label_events(self, project: str, iid: int) -> list[dict]: ...
    def list_system_notes(self, project: str, iid: int) -> list[dict]: ...
    def search_pa_issues(self, project: str, stable_id: str) -> list[dict]: ...
    def list_issues_by_label(self, project: str, label: str, updated_before: str | None = None) -> list[dict]: ...
    def list_issue_notes(self, project: str, iid: int) -> list[dict]: ...
    def post_note(self, project: str, iid: int, body: str) -> None: ...


@dataclass(frozen=True)
class PAAnnotation:
    project: str
    issue: str
    revision: str
    dependencies: tuple[str, ...]
    contract: int
    repo: str


@dataclass(frozen=True)
class Decision:
    outcome: str  # admitted | rejected | unrelated
    reason: str


@dataclass(frozen=True)
class AdmissionContext:
    reader: AdmissionReader
    tracker_project: str
    allowed_authors: tuple[str, ...]
    release_authors: tuple[str, ...]
    one_active_per_repo: bool = True
    legacy_policy: str = "allow"
    supported_repos: frozenset[str] | None = None
    dependency_check: str = "log"


def _labels(issue: Mapping) -> set[str]:
    labels = issue.get("labels")
    if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
        raise AdmissionError("labels illisibles")
    return set(labels)


def _iid(issue: Mapping) -> int:
    iid = issue.get("iid")
    if not isinstance(iid, int) or isinstance(iid, bool) or iid <= 0:
        raise AdmissionError("identité GitLab invalide")
    return iid


def _pa_candidate(issue: Mapping, labels: set[str]) -> bool:
    # Do not turn a PA issue into a legacy issue merely by stripping its labels.
    body = issue.get("description")
    title = issue.get("title")
    return (any(label.startswith("pa::") for label in labels)
            or (isinstance(body, str) and _MARKER in body)
            or (isinstance(title, str) and re.match(rf"^\[{_STABLE}\]\[", title) is not None))


def parse_annotation(issue: Mapping) -> PAAnnotation:
    """Strict canonical marker, preserving the old hash-last suffix used by PA."""
    description = issue.get("description")
    title = issue.get("title")
    if not isinstance(description, str) or not isinstance(title, str) or len(description) > 2_000_000:
        raise AdmissionError("texte PA illisible")
    text = description.replace("\r\n", "\n").replace("\r", "\n")
    header, separator, body = text.partition("\n\n")
    if not separator or _MARKER in body or len(header) > 2048:
        raise AdmissionError("annotation PA invalide")
    old = _LEGACY.fullmatch(header)
    new = _V2.fullmatch(header)
    if new:
        project, stable, revision, raw, digest = new.groups()
        dependencies = tuple(raw.split(",")) if raw else ()
        if (len(dependencies) > 20 or stable in dependencies
                or dependencies != tuple(sorted(set(dependencies)))):
            raise AdmissionError("dépendances PA invalides")
        version = 2
    elif old:
        project, stable, revision, digest = old.groups()
        dependencies = ()
        version = 1
    else:
        raise AdmissionError("annotation PA invalide")
    if hashlib.sha256(body.strip().encode("utf-8")).hexdigest() != digest:
        raise AdmissionError("empreinte du corps PA invalide")
    repos = [label.removeprefix("repo::") for label in _labels(issue) if label.startswith("repo::")]
    if (len(repos) != 1 or not re.fullmatch(_REPO, repos[0])
            or not title.startswith(f"[{stable}][{repos[0]}] ")):
        raise AdmissionError("identité de dépôt PA incohérente")
    return PAAnnotation(project, stable, revision, dependencies, version, repos[0])


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise AdmissionError("horodatage GitLab manquant")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        raise AdmissionError("horodatage GitLab sans fuseau")
    return result


def _release_event(events: list[dict]) -> dict:
    relevant = []
    for event in events:
        if not isinstance(event, dict):
            raise AdmissionError("historique GitLab illisible")
        label = event.get("label")
        if label is None:
            continue
        if not isinstance(label, dict):
            raise AdmissionError("historique GitLab illisible")
        if label.get("name") == "pa::released":
            ident = event.get("id")
            if (not isinstance(ident, int) or isinstance(ident, bool) or ident <= 0
                    or event.get("action") not in {"add", "remove"}):
                raise AdmissionError("historique de libération illisible")
            relevant.append((_timestamp(event.get("created_at")), ident, event))
    if not relevant or len({row[1] for row in relevant}) != len(relevant):
        raise AdmissionError("preuve de libération absente ou ambiguë")
    latest = max(relevant, key=lambda row: (row[0], row[1]))[2]
    if latest.get("action") != "add":
        raise AdmissionError("libération PA retirée")
    return latest


def _trust_sets(context: AdmissionContext) -> tuple[frozenset[str], frozenset[int]]:
    names, ids = parse_allowlist(context.allowed_authors)
    token = context.reader.current_username()
    if isinstance(token, str) and token.strip():
        names = names | {token.strip().lower()}
    return names, ids


def _check_provenance(issue: Mapping, context: AdmissionContext,
                      names: frozenset[str], ids: frozenset[int], *, require_release: bool) -> None:
    author = issue.get("author")
    if (not isinstance(author, dict) or not is_allowed_user(author, names, ids)
            or author.get("state") not in (None, "active")):
        raise AdmissionError("auteur PA non autorisé")
    iid = _iid(issue)
    events = context.reader.list_label_events(context.tracker_project, iid)
    notes = context.reader.list_system_notes(context.tracker_project, iid)
    if (not isinstance(events, list) or not isinstance(notes, list)
            or any(not isinstance(row, dict) for row in events + notes)):
        raise AdmissionError("historique GitLab illisible")
    if provenance_problem(events, notes, names, ids):
        raise AdmissionError("provenance du texte ou de todo refusée")
    if not require_release:
        return
    release = _release_event(events)
    user = release.get("user")
    release_names, release_ids = parse_allowlist(context.release_authors)
    if (not isinstance(user, dict) or not is_allowed_user(user, names, ids)
            or not is_allowed_user(user, release_names, release_ids)
            or user.get("state") not in (None, "active")):
        raise AdmissionError("compte de libération PA non autorisé")
    released_at = _timestamp(release.get("created_at"))
    # A trusted editor can edit ordinary issues, but must not change a PA
    # issue after its G6 release. An equally timed edit is ambiguous.
    for note in notes:
        if note.get("system") and _EDIT.match(str(note.get("body") or "")):
            if _timestamp(note.get("created_at")) >= released_at:
                raise AdmissionError("texte PA modifié après libération")


def _dependency(annot: PAAnnotation, stable: str, context: AdmissionContext,
                names: frozenset[str], ids: frozenset[int]) -> bool:
    candidates = context.reader.search_pa_issues(context.tracker_project, stable)
    if not isinstance(candidates, list):
        raise AdmissionError("recherche de dépendance illisible")
    matches = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("title"), str):
            raise AdmissionError("recherche de dépendance illisible")
        if not candidate["title"].startswith(f"[{stable}]["):
            continue
        # Ignore a *valid* candidate from a distinct PA project. A matching
        # title with an unreadable marker remains ambiguous, never a proof.
        parsed = parse_annotation(candidate)
        if parsed.project == annot.project and parsed.issue == stable:
            matches.append(candidate)
    if len(matches) != 1:
        return False
    dependency = matches[0]
    if dependency.get("state") != "closed":
        return False
    _check_provenance(dependency, context, names, ids, require_release=False)
    return True


def repo_available(context: AdmissionContext, repo: str) -> bool:
    """Single WIP rule for PA and candidate workers, including review."""
    for status in (statuses.IN_PROGRESS, statuses.TO_TEST):
        rows = context.reader.list_issues_by_label(context.tracker_project, status)
        if not isinstance(rows, list):
            return False
        for row in rows:
            if not isinstance(row, dict):
                return False
            owner = repo_scope.repo_label(row)
            if owner is None or not repo_scope.owns(row, owner, status):
                return False
            if owner == repo:
                return False
    return True


def admission_decision(task_issue: Mapping, context: AdmissionContext) -> Decision:
    """Read only. All malformed data and unavailable proof reject PA issues."""
    try:
        labels = _labels(task_issue)
        iid = _iid(task_issue)
        if not _pa_candidate(task_issue, labels):
            if context.legacy_policy == "allow":
                return Decision("unrelated", "issue hors PA")
            return Decision("rejected", "politique legacy : refus")
        if "pa::draft" in labels or "pa::released" not in labels:
            return Decision("rejected", "libération PA absente ou brouillon")
        if (task_issue.get("state") != "opened" or statuses.TODO not in labels
                or {statuses.ERROR, statuses.IN_PROGRESS, statuses.TO_TEST} & labels):
            return Decision("rejected", "statut incompatible avec admission PA")
        # PA promises one issue per candidate MR; legacy grouping is unchanged.
        if task_issue.get("milestone") is not None:
            return Decision("rejected", "groupement PA non autorisé")
        annotation = parse_annotation(task_issue)
        if context.supported_repos is not None and annotation.repo not in context.supported_repos:
            return Decision("rejected", "dépôt hors contrat PA/n8n")
        names, ids = _trust_sets(context)
        _check_provenance(task_issue, context, names, ids, require_release=True)
        if context.dependency_check not in {"off", "log"}:
            raise AdmissionError("mode de dépendance invalide")
        if context.dependency_check == "log":
            for stable in annotation.dependencies:
                try:
                    observed = _dependency(annotation, stable, context, names, ids)
                except Exception:
                    observed = False
                if not observed:
                    logger.warning("[ADMISSION] #%s dépendance %s non confirmée ; vérifier la chaîne PA/MR", iid, stable)
        if context.one_active_per_repo and not repo_available(context, annotation.repo):
            return Decision("rejected", "autre issue active dans le dépôt ou WIP illisible")
        return Decision("admitted", "libération PA et contrôles lisibles")
    except AdmissionError as exc:
        return Decision("rejected", str(exc))
    except ValueError:
        return Decision("rejected", "preuve PA invalide ou incomplète")
    except Exception:  # API errors are uncertainty, not permission.
        return Decision("rejected", "lecture GitLab impossible")


def decision_for_task(task: Mapping, context: AdmissionContext) -> Decision:
    """Re-read the issue rather than trust a possibly stale selection snapshot."""
    try:
        iid = task.get("row_number")
        if not isinstance(iid, int) or isinstance(iid, bool) or iid <= 0:
            return Decision("rejected", "identité de tâche invalide")
        issue = context.reader.get_issue(context.tracker_project, iid)
        if not isinstance(issue, dict) or _iid(issue) != iid:
            return Decision("rejected", "issue non retrouvée")
        if issue_text_fingerprint(issue) != task.get("TextFingerprint"):
            return Decision("rejected", "texte modifié depuis sélection")
        repos = {label.removeprefix("repo::") for label in _labels(issue) if label.startswith("repo::")}
        raw_repos = task.get("Repo")
        if not isinstance(raw_repos, str) or repos != {part for part in raw_repos.split(",") if part}:
            return Decision("rejected", "dépôts modifiés depuis sélection")
        return admission_decision(issue, context)
    except Exception:
        return Decision("rejected", "lecture GitLab impossible")


def notify_rejected(context: AdmissionContext, iid: int, decision: Decision) -> None:
    """One trusted marker per issue. Never change status; no raw issue text in notes."""
    if decision.reason == "autre issue active dans le dépôt ou WIP illisible":
        return  # temporary wait is not a permanent rejection note
    try:
        username = context.reader.current_username()
        if not username:
            return
        notes = context.reader.list_issue_notes(context.tracker_project, iid)
        if not isinstance(notes, list):
            return
        for note in notes:
            if not isinstance(note, dict):
                return
            author = note.get("author")
            if (isinstance(author, dict) and str(author.get("username") or "").casefold() == username.casefold()
                    and isinstance(note.get("body"), str) and note["body"].startswith(_NOTE_MARKER)):
                return
        context.reader.post_note(context.tracker_project, iid,
                                 f"{_NOTE_MARKER}\nAdmission PA : issue ignorée. {decision.reason}.")
    except Exception:
        logger.warning("[ADMISSION] Notification non confirmée pour #%s", iid)


def filter_tasks(tasks: list[dict], context: AdmissionContext, mode: str) -> tuple[list[dict], list[dict]]:
    if mode == "off":
        return tasks, []
    if mode not in {"log", "enforce"}:
        raise AdmissionError("mode d'admission invalide")
    kept, rejected = [], []
    for task in tasks:
        decision = decision_for_task(task, context)
        logger.info("[ADMISSION:%s] #%s %s : %s", mode, task["row_number"], decision.outcome, decision.reason)
        if decision.outcome == "rejected" and mode == "enforce":
            rejected.append({**task, "RejectReason": decision.reason})
            notify_rejected(context, task["row_number"], decision)
        else:
            kept.append(task)
    return kept, rejected

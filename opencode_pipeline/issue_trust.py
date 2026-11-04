"""Lot 17 : provenance des issues (README « Sécurité », point 1).

ALLOWED_AUTHORS ne contrôlait que l'AUTEUR de l'issue. Or un membre du projet de tâches
(rôle Reporter ou plus) peut réécrire la description ou le titre d'une issue d'un auteur
autorisé, ou reposer `status::todo` sur une ancienne issue : son texte devenait le prompt
de l'IA. On lit donc l'historique GitLab de chaque issue :
- le dernier ajout de `status::todo` (resource_label_events) ;
- la dernière modification de la description, puis du titre (notes système
  « changed the description » / « changed title ») ;
chacun doit venir d'un compte autorisé (ou du compte du token du pipeline).
Historique illisible : l'issue est ignorée pour ce run (« fail closed »).
Entrées `id:<n>` : ID numérique GitLab, qui ne change pas si le compte est renommé.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from . import statuses

logger = logging.getLogger(__name__)

TODO_LABEL = statuses.TODO
ID_PREFIX = "id:"
_EDIT_NOTES = (
    (re.compile(r"^\s*changed the description\b", re.I), "description modifiée"),
    (re.compile(r"^\s*changed title\b", re.I), "titre modifié"),
)


class IssueHistory(Protocol):
    def list_label_events(self, project: str, iid: int) -> list[dict]: ...
    def list_system_notes(self, project: str, iid: int) -> list[dict]: ...
    def current_username(self) -> str: ...


def parse_allowlist(entries: Iterable[str]) -> tuple[frozenset[str], frozenset[int]]:
    names: set[str] = set()
    ids: set[int] = set()
    for raw in entries:
        entry = (raw or "").strip().lower()
        if not entry:
            continue
        num = entry[len(ID_PREFIX):].strip() if entry.startswith(ID_PREFIX) else ""
        if num.isdigit():
            ids.add(int(num))
        else:
            names.add(entry.lstrip("@"))
    return frozenset(names), frozenset(ids)


def _name(user: Mapping[str, Any] | None) -> str:
    return str((user or {}).get("username") or "inconnu")


def is_allowed_user(user: Mapping[str, Any] | None, names: frozenset[str], ids: frozenset[int]) -> bool:
    if not user:
        return False
    uid = user.get("id")
    if isinstance(uid, int) and not isinstance(uid, bool) and uid in ids:
        return True
    name = str(user.get("username") or "").lower()
    return bool(name) and name in names


def author_rejection(task: Mapping[str, Any], names: frozenset[str], ids: frozenset[int]) -> str | None:
    """Raison du refus de l'auteur de la tâche, ou None s'il est autorisé."""
    author = task.get("Author") or "inconnu"
    if not is_allowed_user({"id": task.get("AuthorId"), "username": task.get("Author")}, names, ids):
        return f"auteur `{author}` absent de `ALLOWED_AUTHORS`"
    state = task.get("AuthorState")
    if state and state != "active":
        return f"compte auteur `{author}` {state} sur GitLab"
    return None


def _ordered(items: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    def key(item: Mapping[str, Any]) -> tuple[str, int]:
        ident = item.get("id")
        return str(item.get("created_at") or ""), ident if isinstance(ident, int) else 0
    return sorted(items, key=key)


def last_todo_adder(events: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Compte qui a posé `status::todo` en dernier (None : pas d'événement connu)."""
    user: Mapping[str, Any] | None = None
    for ev in _ordered(events):
        if ev.get("action") == "add" and (ev.get("label") or {}).get("name") == TODO_LABEL:
            user = ev.get("user") or {}
    return user


def last_editor(notes: Iterable[Mapping[str, Any]], pattern: re.Pattern[str]) -> Mapping[str, Any] | None:
    user: Mapping[str, Any] | None = None
    for note in _ordered(notes):
        if note.get("system") and pattern.match(str(note.get("body") or "")):
            user = note.get("author") or {}
    return user


def provenance_problem(
    events: Iterable[Mapping[str, Any]], notes: Iterable[Mapping[str, Any]],
    names: frozenset[str], ids: frozenset[int],
) -> str | None:
    adder = last_todo_adder(events)
    if adder is not None and not is_allowed_user(adder, names, ids):
        return f"label `{TODO_LABEL}` posé par `{_name(adder)}`, absent de `ALLOWED_AUTHORS`"
    notes = list(notes)
    for pattern, what in _EDIT_NOTES:
        editor = last_editor(notes, pattern)
        if editor is not None and not is_allowed_user(editor, names, ids):
            return f"{what} en dernier par `{_name(editor)}`, absent de `ALLOWED_AUTHORS`"
    return None


def filter_issue_provenance(
    gitlab: IssueHistory, project: str, tasks: list[dict], allowed_authors: list[str],
) -> tuple[list[dict], list[dict]]:
    names, ids = parse_allowlist(allowed_authors)
    try:
        me = (gitlab.current_username() or "").lower()
    except Exception as exc:  # noqa: BLE001 — sans lui, on fait juste moins confiance
        logger.warning("[SÉCURITÉ] Compte du token GitLab inconnu : %s", exc)
        me = ""
    if me:
        names = names | {me}
    kept: list[dict] = []
    rejected: list[dict] = []
    for task in tasks:
        iid = task["row_number"]
        try:
            reason = provenance_problem(gitlab.list_label_events(project, iid),
                                        gitlab.list_system_notes(project, iid), names, ids)
        except Exception as exc:  # noqa: BLE001 — fail closed
            reason = f"historique de l'issue illisible (`{type(exc).__name__}`) : ignorée par prudence"
        if reason:
            rejected.append({**task, "RejectReason": reason})
        else:
            kept.append(task)
    return kept, rejected

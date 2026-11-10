"""Client des ISSUES GitHub : même contrat que les méthodes « issues » de GitLabClient (et de JiraClient).

ISSUE_TRACKER=github, GITHUB_ISSUES_REPO=propriétaire/repo. Les statuts restent des LABELS (`status::todo`, etc. : mêmes
libellés, paramétrables) ; GitHub crée un label inconnu au premier ajout. Les issues sont renvoyées au format GitLab
(iid = numéro, title, description, labels, state, author{username,id}). Les Pull Requests, que l'API « issues » mélange aux
issues, sont ignorées.

Provenance (README « Sécurité ») : l'historique GitHub est traduit en « événements de labels » (REST `/issues/N/events`) et
en « notes système » : renommages (REST) et modifications du corps (GraphQL `userContentEdits`). Tout historique illisible
ou incomplet lève une exception : l'issue est ignorée (échec fermé).

Limites : pas de jalon (groupe vide) ; GitHub n'a pas d'API de dépôt d'image dans une issue, donc les captures E2E ne sont
pas jointes (la note l'indique) ; GitHub.com uniquement.
"""
from __future__ import annotations

import logging
from typing import Any, cast
from urllib.parse import quote

import requests

from . import statuses
from .git_ops import redact_text
from .github_client import GitHubClient, GitHubError, _obj, valid_project
from .gitlab_client import (
    IssueTextChangedError,
    is_transient_http_error,
    issue_text_fingerprint,
)
from .output_redaction import redact_known
from .retry import retry

logger = logging.getLogger(__name__)

_MAX_COMMENT = 60000          # plafond GitHub : 65 536 caractères
_MAX_EDITS = 100              # modifications du corps lues d'un coup ; au-delà, provenance non vérifiable

_EDITS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){issue(number:$number){"
    "lastEditedAt editor{login ... on User{databaseId}} "
    f"userContentEdits(first:{_MAX_EDITS}){{totalCount nodes{{createdAt editor{{login ... on User{{databaseId}}}}}}}}"
    "}}}"
)


def _user(raw: object) -> dict:
    """Compte au format du pipeline : {"username", "id"} ({} si absent : compte supprimé, jamais de confiance)."""
    u = _obj(raw)
    login = u.get("login")
    if not isinstance(login, str) or not login:
        return {}
    ident = u.get("id", u.get("databaseId"))
    return {"username": login, **({"id": ident} if isinstance(ident, int) and not isinstance(ident, bool) else {})}


class GitHubIssues:
    def __init__(self, token: str, repo: str, timeout: int = 30, dry_run: bool = False) -> None:
        if not valid_project(repo or ""):
            raise ValueError("GITHUB_ISSUES_REPO invalide : « propriétaire/repo » attendu.")
        self.repo = repo
        self.token = token
        self.dry_run = dry_run
        self._gh = GitHubClient(token, timeout=timeout, dry_run=dry_run)
        self._base = GitHubClient._repo(repo)

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """Appel de l'API GitHub (chemin relatif à l'API, ex. « /user »)."""
        return self._gh._request(method, path, **kwargs)

    def _number(self, iid: int) -> int:
        if isinstance(iid, bool) or not isinstance(iid, int) or iid < 1:
            raise GitHubError("Numéro d'issue invalide.")
        return iid

    def _issue_path(self, iid: int) -> str:
        return f"{self._base}/issues/{self._number(iid)}"

    @staticmethod
    def _as_issue(raw: dict) -> dict:
        labels = [str(_obj(label).get("name") or "") for label in (raw.get("labels") or []) if isinstance(label, dict)]
        author = _user(raw.get("user"))
        return {
            "iid": int(raw.get("number") or 0),
            "title": str(raw.get("title") or ""),
            "description": str(raw.get("body") or ""),
            "labels": [label for label in labels if label],
            "state": "opened" if raw.get("state") == "open" else "closed",
            "author": {**author, "state": "active"} if author else {"username": "", "state": "blocked"},
            "web_url": raw.get("html_url"),
            "updated_at": raw.get("updated_at"),
            "milestone": None,
        }

    # --- lecture ------------------------------------------------------------------------------------------------
    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_issues_by_label(self, project: str, label: str, updated_before: str | None = None) -> list[dict]:
        raw = self._gh._get_all(f"{self._base}/issues",
                                {"state": "open", "labels": label, "sort": "created", "direction": "asc"})
        issues = [self._as_issue(i) for i in raw if "pull_request" not in i]
        if updated_before:
            issues = [i for i in issues if str(i.get("updated_at") or "") < updated_before]
        logger.info("[GitHub] %d issue(s) %s trouvée(s) sur %s", len(issues), label, self.repo)
        return issues

    def list_todo_issues(self, project: str) -> list[dict]:
        logger.info("[GitHub] Lecture des issues %s sur %s", statuses.TODO, self.repo)
        return self.list_issues_by_label(project, statuses.TODO)

    def get_issue(self, project: str, iid: int) -> dict | None:
        try:
            resp = self._request("get", self._issue_path(iid))
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            raw = cast("dict", resp.json())
            return None if "pull_request" in raw else self._as_issue(raw)
        except (requests.RequestException, GitHubError, ValueError) as exc:
            logger.warning("[GitHub] Impossible de vérifier l'issue #%s : %s", iid, redact_text(str(exc)))
            return None

    def current_username(self) -> str:
        return self._gh.current_username()

    def _events(self, iid: int) -> list[dict]:
        return self._gh._get_all(f"{self._issue_path(iid)}/events", {})

    @staticmethod
    def _meta(event: dict) -> dict:
        ident = event.get("id")
        return {"id": ident if isinstance(ident, int) else 0, "created_at": str(event.get("created_at") or ""),
                "user": _user(event.get("actor"))}

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_label_events(self, project: str, iid: int) -> list[dict]:
        events: list[dict] = []
        for ev in self._events(iid):
            action = {"labeled": "add", "unlabeled": "remove"}.get(str(ev.get("event")))
            name = _obj(ev.get("label")).get("name")
            if action and isinstance(name, str):
                events.append({**self._meta(ev), "action": action, "label": {"name": name}})
        return events

    def _body_edits(self, iid: int) -> list[dict]:
        owner, name = self.repo.split("/")
        resp = self._request("post", "/graphql", json={
            "query": _EDITS_QUERY, "variables": {"owner": owner, "name": name, "number": self._number(iid)}})
        resp.raise_for_status()
        payload = _obj(resp.json())
        if payload.get("errors"):
            raise GitHubError("Historique GitHub illisible (GraphQL) : provenance non vérifiable.")
        issue = _obj(_obj(_obj(payload.get("data")).get("repository")).get("issue"))
        if not issue:
            raise GitHubError("Historique GitHub introuvable : provenance non vérifiable.")
        edits = _obj(issue.get("userContentEdits"))
        nodes = [n for n in (edits.get("nodes") or []) if isinstance(n, dict)]
        total = edits.get("totalCount")
        if (issue.get("lastEditedAt") and not nodes) or (isinstance(total, int) and total > len(nodes)):
            raise GitHubError("Historique des modifications incomplet : provenance non vérifiable.")
        return nodes

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_system_notes(self, project: str, iid: int) -> list[dict]:
        notes: list[dict] = []
        for ev in self._events(iid):
            if ev.get("event") == "renamed":
                meta = self._meta(ev)
                notes.append({"id": meta["id"], "created_at": meta["created_at"], "system": True,
                              "body": "changed title", "author": meta["user"]})
        for i, edit in enumerate(self._body_edits(iid), start=1):
            notes.append({"id": i, "created_at": str(edit.get("createdAt") or ""), "system": True,
                          "body": "changed the description", "author": _user(edit.get("editor"))})
        return notes

    # --- écriture -----------------------------------------------------------------------------------------------
    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def set_status(self, project: str, iid: int, add_label: str, remove_labels: list[str]) -> None:
        if self.dry_run:
            logger.info("[DRY RUN] set_status(issue=%s, +%s, -%s)", iid, add_label, remove_labels)
            return
        logger.info("[GitHub] Statut issue #%s → +%s -%s", iid, add_label, remove_labels)
        path = self._issue_path(iid)
        resp = self._request("post", f"{path}/labels", json={"labels": [add_label]})
        resp.raise_for_status()
        for label in remove_labels:
            if label == add_label:
                continue
            gone = self._request("delete", f"{path}/labels/{quote(label, safe='')}")
            if gone.status_code != 404:   # 404 : le label n'était pas posé
                gone.raise_for_status()

    def set_status_confirmed(self, project: str, iid: int, add_label: str, remove_labels: list[str],
                             expected_text_fingerprint: str | None = None) -> None:
        self.set_status(project, iid, add_label, remove_labels)
        if self.dry_run:
            return
        issue = self.get_issue(project, iid)
        if issue is None:
            raise GitHubError(f"Confirmation de statut : issue #{iid} illisible")
        if expected_text_fingerprint is not None and issue_text_fingerprint(issue) != expected_text_fingerprint:
            raise IssueTextChangedError(
                f"Texte de l'issue #{iid} modifié depuis le chargement approuvé (empreinte "
                "différente) : l'approbation de provenance ne couvre pas ce texte. IA non lancée.")
        labels = issue["labels"]
        if (issue["state"] != "opened" or add_label not in labels
                or any(label in labels for label in remove_labels if label != add_label)):
            raise GitHubError(f"Statut {add_label} non confirmé sur l'issue #{iid}")

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def post_note(self, project: str, iid: int, body: str) -> None:
        body = redact_text(redact_known(statuses.localize(body), {"GITHUB_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] post_note(issue=%s): %s", iid, body[:200].replace("\n", " "))
            return
        if len(body) > _MAX_COMMENT:
            body = body[:_MAX_COMMENT - 40] + "\n\n_(commentaire tronqué)_"
        logger.info("[GitHub] Commentaire posté sur l'issue #%s (%d car.)", iid, len(body))
        resp = self._request("post", f"{self._issue_path(iid)}/comments", json={"body": body})
        resp.raise_for_status()

    def upload_png(self, project: str, filename: str, data: bytes) -> str:
        """GitHub n'offre aucune API de dépôt d'image dans une issue : la capture n'est pas jointe (l'appelant le
        signale dans la note, le verdict du test reste inchangé)."""
        if self.dry_run:
            return ""
        raise GitHubError("captures non prises en charge sur les issues GitHub")

"""Task sources distinct from code forges: Linear, Azure Boards, Trello, Asana, ClickUp.

Translate native issues/cards to the GitLab issue contract without weakening the
existing approval gate. Unavailable provenance histories deliberately fail closed.
"""
from __future__ import annotations

import base64
import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import requests

from opencode_pipeline.operational_limits import setting

from . import statuses
from .git_ops import redact_text
from .gitlab_client import IssueTextChangedError, issue_text_fingerprint
from .output_redaction import redact_known

logger = logging.getLogger(__name__)
_MAX_TASKS = setting('task_trackers.max_tasks', 500)
_MAX_NOTE = setting('task_trackers.max_note', 4000)
_HEX24 = re.compile(r"[a-fA-F0-9]{24}\Z")
_DIGITS = re.compile(r"[0-9]+\Z")
_TEAM = re.compile(r"[A-Z][A-Z0-9]{0,15}\Z")
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


class TaskTrackerError(RuntimeError):
    """No degraded fallback: never launch AI after an ambiguous response."""


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise TaskTrackerError("Liste de tâches invalide ; lecture refusée")
    return value


def _author(value: Any, *keys: str) -> dict:
    info = _obj(value)
    name = next((str(info[key]) for key in keys if isinstance(info.get(key), str) and info[key]), "")
    return {"username": name, "state": "active" if name else "blocked"}


def _iso(value: Any) -> str:
    """Normalise une date d'API en ISO 8601 UTC (ClickUp renvoie des millisecondes epoch)."""
    text = str(value or "")
    if text.isdigit():
        try:
            return datetime.fromtimestamp(int(text) / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return ""
    return text


def _issue(iid: int, title: Any, description: Any, labels: list[str], author: dict,
           url: Any, updated: Any, *, closed: bool = False) -> dict:
    if iid <= 0:
        raise TaskTrackerError("Identifiant de tâche invalide")
    return {"iid": iid, "title": str(title or ""), "description": str(description or ""),
            "labels": labels, "state": "closed" if closed else "opened", "author": author,
            "web_url": str(url or ""), "updated_at": str(updated or ""), "milestone": None}


class TaskTracker:
    """Common API surface used by ForgeRouter/pipeline; endpoint host is fixed."""
    label = "external"
    base_url: str = ""

    def __init__(self, token: str, *, dry_run: bool = False) -> None:
        if not token:
            raise ValueError(f"Jeton {self.label} absent")
        self.token = token
        self.dry_run = dry_run
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "User-Agent": "opencode-pipeline"})

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        if not path.startswith("/") or ".." in path.split("/") or "?" in path or "#" in path:
            raise TaskTrackerError("Chemin API refusé")
        response = self.session.request(method, self.base_url + path, timeout=(3, 15),
                                        allow_redirects=False, **kwargs)
        if 300 <= response.status_code < 400:
            raise TaskTrackerError("Redirection API refusée (identifiants non transférés)")
        response.raise_for_status()
        return response

    def _all_issues(self, label: str = statuses.TODO) -> list[dict]:
        raise NotImplementedError

    def _get_issue(self, iid: int) -> dict:
        raise NotImplementedError

    def _replace_labels(self, iid: int, old: dict, labels: list[str]) -> None:
        raise NotImplementedError

    def _post_note(self, iid: int, body: str) -> None:
        raise NotImplementedError

    def list_todo_issues(self, project: str) -> list[dict]:
        return self.list_issues_by_label(project, statuses.TODO)

    def list_issues_by_label(self, project: str, label: str,
                             updated_before: str | None = None) -> list[dict]:
        issues = self._all_issues(label)
        return [issue for issue in issues if issue["state"] == "opened" and label in issue["labels"]
                and (not updated_before or issue["updated_at"] < updated_before)]

    def get_issue(self, project: str, iid: int) -> dict | None:
        try:
            return self._get_issue(iid)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise

    def set_status(self, project: str, iid: int, add_label: str, remove_labels: list[str]) -> None:
        if add_label not in statuses.LABELS.all:
            raise TaskTrackerError("Statut non reconnu")
        if self.dry_run:
            return
        old = self.get_issue(project, iid)
        if old is None or old["state"] != "opened":
            raise TaskTrackerError("Tâche introuvable ou fermée")
        desired = [name for name in old["labels"] if name not in remove_labels and name != add_label]
        desired.append(add_label)
        self._replace_labels(iid, old, desired)

    def set_status_confirmed(self, project: str, iid: int, add_label: str, remove_labels: list[str],
                             expected_text_fingerprint: str | None = None) -> None:
        # Compare BEFORE any mutation; also re-check after to detect concurrent editing.
        if not self.dry_run and expected_text_fingerprint is not None:
            before = self.get_issue(project, iid)
            if before is None or issue_text_fingerprint(before) != expected_text_fingerprint:
                raise IssueTextChangedError("Texte modifié avant validation : tâche refusée")
        self.set_status(project, iid, add_label, remove_labels)
        if self.dry_run:
            return
        after = self.get_issue(project, iid)
        if after is None or after["state"] != "opened":
            raise TaskTrackerError("Confirmation de statut impossible")
        if expected_text_fingerprint is not None and issue_text_fingerprint(after) != expected_text_fingerprint:
            raise IssueTextChangedError("Texte modifié pendant la validation : tâche refusée")
        if add_label not in after["labels"] or any(
                name in after["labels"] for name in remove_labels if name != add_label):
            raise TaskTrackerError("Statut non confirmé : tâche refusée")

    def post_note(self, project: str, iid: int, body: str) -> None:
        safe = redact_text(redact_known(statuses.localize(body), {"TRACKER_TOKEN": self.token}))[:_MAX_NOTE]
        if not self.dry_run:
            self._post_note(iid, safe)

    def upload_png(self, project: str, filename: str, data: bytes) -> str:
        # Avoid silently claiming the evidence has been attached.
        raise TaskTrackerError("Pièces jointes de preuves non prises en charge sur ce tracker")

    def list_label_events(self, project: str, iid: int) -> list[dict]:
        raise TaskTrackerError(f"Historique des labels {self.label} non vérifiable : provenance refusée")

    def list_system_notes(self, project: str, iid: int) -> list[dict]:
        raise TaskTrackerError(f"Historique des modifications {self.label} non vérifiable : provenance refusée")

    def current_username(self) -> str:
        raise TaskTrackerError("Compte du tracker indisponible")


class LinearTracker(TaskTracker):
    label = "Linear"
    base_url = "https://api.linear.app"

    def __init__(self, token: str, team_key: str, team_id: str, **kwargs: Any) -> None:
        super().__init__(token, **kwargs)
        if not _TEAM.fullmatch(team_key) or not _ID.fullmatch(team_id):
            raise ValueError("LINEAR_TEAM_KEY et LINEAR_TEAM_ID requis")
        self.team_key, self.team_id = team_key, team_id
        self.session.headers["Authorization"] = token  # personal Linear API key (not Bearer)

    def _graphql(self, query: str, variables: dict) -> dict:
        resp = self._request("POST", "/graphql", json={"query": query, "variables": variables})
        payload = _obj(resp.json())
        data = payload.get("data")
        if payload.get("errors") or not isinstance(data, dict):
            raise TaskTrackerError("Réponse GraphQL Linear invalide ; opération refusée")
        return data

    def _from_raw(self, raw: dict) -> dict:
        if str(_obj(raw.get("team")).get("id") or "") != self.team_id:
            raise TaskTrackerError("Issue Linear hors équipe configurée")
        ident = str(raw.get("identifier") or "")
        prefix = f"{self.team_key}-"
        if not ident.startswith(prefix) or not _DIGITS.fullmatch(ident[len(prefix):]):
            raise TaskTrackerError("Issue Linear hors équipe configurée")
        labels = [str(node.get("name") or "") for node in _list(_obj(raw.get("labels")).get("nodes"))]
        return _issue(int(ident[len(prefix):]), raw.get("title"), raw.get("description"), labels,
                      _author(raw.get("creator"), "name", "displayName"), raw.get("url"),
                      raw.get("updatedAt"), closed=str(_obj(raw.get("state")).get("type")) in ("completed", "canceled"))

    def _all_issues(self, label: str = statuses.TODO) -> list[dict]:
        out: list[dict] = []
        cursor: str | None = None
        # Les issues terminées/annulées sont exclues : sinon l'historique complet dépasse vite la limite de 500.
        query = ("query($team:String!,$after:String){issues(first:100,after:$after,"
                 "filter:{team:{id:{eq:$team}},state:{type:{nin:[\"completed\",\"canceled\"]}}}){nodes{identifier title description url updatedAt "
                 "creator{name} team{id} state{type} labels{nodes{name}}} pageInfo{hasNextPage endCursor}}}")
        for _ in range(5):
            result = _obj(self._graphql(query, {"team": self.team_id, "after": cursor}).get("issues"))
            raw = _list(result.get("nodes"))
            out.extend(self._from_raw(item) for item in raw)
            page = _obj(result.get("pageInfo"))
            if not page.get("hasNextPage"):
                return out
            cursor = page.get("endCursor")
            if not isinstance(cursor, str) or not cursor:
                raise TaskTrackerError("Pagination Linear incomplète")
        raise TaskTrackerError("Plus de 500 tâches Linear : limiter le périmètre")

    def _get_issue(self, iid: int) -> dict:
        data = self._graphql("query($id:String!){issue(id:$id){identifier title description url updatedAt "
                             "creator{name} team{id} state{type} labels{nodes{name}}}}",
                             {"id": f"{self.team_key}-{iid}"})
        raw = data.get("issue")
        if not isinstance(raw, dict):
            raise TaskTrackerError("Issue Linear introuvable")
        return self._from_raw(raw)

    def _label_map(self) -> dict[str, str]:
        data = self._graphql("query{issueLabels(first:250){nodes{id name} pageInfo{hasNextPage}}}", {})
        connection = _obj(data.get("issueLabels"))
        if _obj(connection.get("pageInfo")).get("hasNextPage"):
            raise TaskTrackerError("Trop de labels Linear : résolution ambiguë")
        labels: dict[str, str] = {}
        for row in _list(connection.get("nodes")):
            name, ident = str(row.get("name") or ""), str(row.get("id") or "")
            if name in labels:
                raise TaskTrackerError("Label Linear dupliqué")
            labels[name] = ident
        return labels

    def _replace_labels(self, iid: int, old: dict, labels: list[str]) -> None:
        names = self._label_map()
        if any(label not in names for label in labels):
            raise TaskTrackerError("Label Linear non défini : créer les labels avant le run")
        result = self._graphql("mutation($id:String!,$labels:[String!]!){issueUpdate(id:$id,"
                               "input:{labelIds:$labels}){success}}",
                               {"id": f"{self.team_key}-{iid}", "labels": [names[name] for name in labels]})
        if not _obj(result.get("issueUpdate")).get("success"):
            raise TaskTrackerError("Changement de statut Linear non confirmé")

    def _post_note(self, iid: int, body: str) -> None:
        issue = self._graphql("query($id:String!){issue(id:$id){id}}",
                              {"id": f"{self.team_key}-{iid}"}).get("issue")
        ident = _obj(issue).get("id")
        if not isinstance(ident, str) or not ident:
            raise TaskTrackerError("Identifiant UUID Linear introuvable")
        result = self._graphql("mutation($id:String!,$body:String!){commentCreate(input:{issueId:$id,"
                               "body:$body}){success}}", {"id": ident, "body": body})
        if not _obj(result.get("commentCreate")).get("success"):
            raise TaskTrackerError("Commentaire Linear refusé")

    def current_username(self) -> str:
        return str(_obj(self._graphql("query{viewer{name}}", {}).get("viewer")).get("name") or "")


class AzureBoardsTracker(TaskTracker):
    label = "Azure Boards"

    def __init__(self, token: str, organization: str, project: str, **kwargs: Any) -> None:
        super().__init__(token, **kwargs)
        from .azure_repos_client import valid_project_name, valid_segment
        if not valid_segment(organization) or not valid_project_name(project):
            raise ValueError("AZURE_ORGANIZATION/AZURE_PROJECT invalides")
        self.base_url = f"https://dev.azure.com/{quote(organization)}/{quote(project)}"
        self.project = project
        basic = base64.b64encode(f":{token}".encode()).decode()
        self.session.headers["Authorization"] = f"Basic {basic}"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        params = dict(kwargs.pop("params", {}))
        params.setdefault("api-version", "7.1")
        return super()._request(method, path, params=params, **kwargs)

    def _from_raw(self, raw: dict) -> dict:
        fields = _obj(raw.get("fields"))
        tags = [part.strip() for part in str(fields.get("System.Tags") or "").split(";") if part.strip()]
        created = fields.get("System.CreatedBy")
        url = str(raw.get("_links", {}).get("html", {}).get("href", "")) if isinstance(raw.get("_links"), dict) else ""
        return _issue(int(raw.get("id") or 0), fields.get("System.Title"), fields.get("System.Description"), tags,
                      _author(created, "uniqueName", "displayName") if isinstance(created, dict)
                      else {"username": str(created or ""), "state": "active" if created else "blocked"},
                      url, fields.get("System.ChangedDate"),
                      closed=str(fields.get("System.State") or "").lower() in ("closed", "removed", "done"))

    def _all_issues(self, label: str = statuses.TODO) -> list[dict]:
        wiql = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
                "AND [System.Tags] CONTAINS '" + label.replace("'", "''") + "' ORDER BY [System.CreatedDate]")
        response = self._request("POST", "/_apis/wit/wiql", json={"query": wiql}, params={"$top": _MAX_TASKS + 1})
        ids = [str(row["id"]) for row in _list(_obj(response.json()).get("workItems"))]
        if len(ids) > _MAX_TASKS:
            raise TaskTrackerError("Trop de Work Items Azure")
        all_items: list[dict] = []
        for begin in range(0, len(ids), 200):
            resp = self._request("GET", "/_apis/wit/workitems", params={"ids": ",".join(ids[begin:begin + 200])})
            all_items.extend(self._from_raw(row) for row in _list(_obj(resp.json()).get("value")))
        if len(all_items) != len(ids):
            raise TaskTrackerError("Liste Azure incomplète")
        return all_items

    def _get_issue(self, iid: int) -> dict:
        resp = self._request("GET", f"/_apis/wit/workitems/{self._number(iid)}")
        return self._from_raw(_obj(resp.json()))

    @staticmethod
    def _number(iid: int) -> int:
        if type(iid) is not int or iid <= 0:
            raise TaskTrackerError("Work Item ID invalide")
        return iid

    def _replace_labels(self, iid: int, old: dict, labels: list[str]) -> None:
        response = self._request("GET", f"/_apis/wit/workitems/{self._number(iid)}")
        rev = _obj(response.json()).get("rev")
        if type(rev) is not int:
            raise TaskTrackerError("Révision Azure indisponible")
        self._request("PATCH", f"/_apis/wit/workitems/{iid}",
                      headers={"Content-Type": "application/json-patch+json"},
                      json=[{"op": "test", "path": "/rev", "value": rev},
                            {"op": "add", "path": "/fields/System.Tags", "value": "; ".join(labels)}])

    def _post_note(self, iid: int, body: str) -> None:
        self._request("POST", f"/_apis/wit/workitems/{self._number(iid)}/comments",
                      params={"api-version": "7.1-preview.4"}, json={"text": body})

    def current_username(self) -> str:
        data = _obj(self._request("GET", "/_apis/connectionData").json())
        return str(_obj(data.get("authenticatedUser")).get("uniqueName") or "")


class TrelloTracker(TaskTracker):
    label = "Trello"
    base_url = "https://api.trello.com"

    def __init__(self, token: str, key: str, board_id: str, **kwargs: Any) -> None:
        super().__init__(token, **kwargs)
        if not _ID.fullmatch(key) or not _HEX24.fullmatch(board_id):
            raise ValueError("TRELLO_KEY et TRELLO_BOARD_ID invalides")
        self.board_id = board_id.lower()
        # OAuth token+consumer key in request headers, never query string.
        self.session.headers["Authorization"] = (f'OAuth oauth_consumer_key="{key}", oauth_token="{token}"')

    @staticmethod
    def _card_id(iid: int) -> str:
        if type(iid) is not int or iid < 1 or iid >= 1 << 96:
            raise TaskTrackerError("Identifiant Trello invalide")
        return f"{iid:024x}"

    def _from_raw(self, raw: dict) -> dict:
        ident = str(raw.get("id") or "")
        if not _HEX24.fullmatch(ident) or str(raw.get("idBoard") or "").lower() != self.board_id:
            raise TaskTrackerError("Carte Trello hors tableau ou ID invalide")
        labels = [str(label.get("name") or "") for label in _list(raw.get("labels")) if label.get("name")]
        return _issue(int(ident, 16), raw.get("name"), raw.get("desc"), labels,
                      _author(raw.get("creator"), "username"), raw.get("url"), raw.get("dateLastActivity"),
                      closed=bool(raw.get("closed")))

    def _creator(self, raw: dict) -> dict:
        actions = _list(self._request("GET", f"/1/cards/{quote(str(raw['id']))}/actions",
                                      params={"filter": "createCard", "limit": 1}).json())
        if len(actions) != 1:
            raise TaskTrackerError("Créateur carte Trello inconnu")
        raw = dict(raw)
        raw["creator"] = _obj(actions[0].get("memberCreator"))
        return raw

    def _all_issues(self, label: str = statuses.TODO) -> list[dict]:
        raw = _list(self._request("GET", f"/1/boards/{self.board_id}/cards",
                                  params={"fields": "all", "labels": "all"}).json())
        if len(raw) > _MAX_TASKS:
            raise TaskTrackerError("Trop de cartes Trello")
        # Fetch creator only for cards that could become tasks.
        return [self._from_raw(self._creator(item)) for item in raw if any(
            isinstance(tag, dict) and tag.get("name") == label for tag in (item.get("labels") or []))]

    def _get_issue(self, iid: int) -> dict:
        raw = _obj(self._request("GET", f"/1/cards/{self._card_id(iid)}").json())
        return self._from_raw(self._creator(raw))

    def _board_labels(self) -> dict[str, str]:
        labels = _list(self._request("GET", f"/1/boards/{self.board_id}/labels",
                                     params={"limit": 1000}).json())
        if len(labels) >= 1000:
            raise TaskTrackerError("Trop de labels Trello pour une résolution complète")
        mapped = {str(label.get("name")): str(label.get("id")) for label in labels}
        if len(mapped) != len(labels):
            raise TaskTrackerError("Labels Trello dupliqués")
        return mapped

    def _replace_labels(self, iid: int, old: dict, labels: list[str]) -> None:
        available = self._board_labels()
        if any(name not in available for name in labels):
            raise TaskTrackerError("Créer les labels Trello avant le run")
        self._request("PUT", f"/1/cards/{self._card_id(iid)}",
                      json={"idLabels": ",".join(available[name] for name in labels)})

    def _post_note(self, iid: int, body: str) -> None:
        self._request("POST", f"/1/cards/{self._card_id(iid)}/actions/comments", json={"text": body})

    def current_username(self) -> str:
        return str(_obj(self._request("GET", "/1/members/me").json()).get("username") or "")


class AsanaTracker(TaskTracker):
    label = "Asana"
    base_url = "https://app.asana.com"

    def __init__(self, token: str, project_gid: str, status_tags: dict[str, str], **kwargs: Any) -> None:
        super().__init__(token, **kwargs)
        if not _DIGITS.fullmatch(project_gid) or any(not _DIGITS.fullmatch(v) for v in status_tags.values()):
            raise ValueError("ASANA_PROJECT_GID / ASANA_*_TAG_GID invalides")
        if set(status_tags) != set(statuses.LABELS.all) or len(set(status_tags.values())) != 4:
            raise ValueError("Les quatre identifiants de tags de statut Asana sont requis")
        self.project_gid = project_gid
        self.status_tags = status_tags
        self.session.headers["Authorization"] = f"Bearer {token}"
        self._fields = "gid,name,notes,tags.gid,tags.name,projects.gid,created_by.name,completed,modified_at,permalink_url"

    def _from_raw(self, raw: dict) -> dict:
        if self.project_gid not in {str(p.get("gid")) for p in _list(raw.get("projects"))}:
            raise TaskTrackerError("Tâche Asana hors projet configuré")
        tags = [str(tag.get("name") or "") for tag in _list(raw.get("tags"))]
        return _issue(int(raw.get("gid") or 0), raw.get("name"), raw.get("notes"), tags,
                      _author(raw.get("created_by"), "name"), raw.get("permalink_url"),
                      raw.get("modified_at"), closed=bool(raw.get("completed")))

    def _all_issues(self, label: str = statuses.TODO) -> list[dict]:
        result: list[dict] = []
        offset: str | None = None
        for _ in range(5):
            # completed_since=now : seules les tâches non terminées (sinon l'historique dépasse la limite de 500).
            params = {"opt_fields": self._fields, "limit": 100, "completed_since": "now"}
            if offset:
                params["offset"] = offset
            payload = _obj(self._request("GET", f"/api/1.0/projects/{self.project_gid}/tasks", params=params).json())
            result.extend(self._from_raw(raw) for raw in _list(payload.get("data")))
            nxt = _obj(payload.get("next_page"))
            offset = nxt.get("offset")
            if not offset:
                return result
        raise TaskTrackerError("Pagination Asana trop longue")

    def _get_issue(self, iid: int) -> dict:
        raw = _obj(self._request("GET", f"/api/1.0/tasks/{self._number(iid)}",
                                 params={"opt_fields": self._fields}).json())
        return self._from_raw(_obj(raw.get("data")))

    @staticmethod
    def _number(iid: int) -> int:
        if type(iid) is not int or iid <= 0:
            raise TaskTrackerError("Asana GID invalide")
        return iid

    def _replace_labels(self, iid: int, old: dict, labels: list[str]) -> None:
        payload = _obj(self._request("GET", f"/api/1.0/tasks/{iid}", params={"opt_fields": self._fields}).json())
        task = payload.get("data")
        if not isinstance(task, dict):
            raise TaskTrackerError("Réponse Asana invalide : tâche absente")
        present = {str(t.get("name")): str(t.get("gid")) for t in _list(task.get("tags"))}
        for name in labels:
            if name not in old["labels"]:
                ident = self.status_tags.get(name)
                if not ident:
                    raise TaskTrackerError("Les labels Asana non statut doivent déjà exister")
                self._request("POST", f"/api/1.0/tasks/{iid}/addTag", json={"data": {"tag": ident}})
        for name in old["labels"]:
            if name not in labels and name in present:
                self._request("POST", f"/api/1.0/tasks/{iid}/removeTag", json={"data": {"tag": present[name]}})

    def _post_note(self, iid: int, body: str) -> None:
        self._request("POST", f"/api/1.0/tasks/{self._number(iid)}/stories",
                      json={"data": {"text": body}})

    def current_username(self) -> str:
        raw = _obj(self._request("GET", "/api/1.0/users/me").json())
        return str(_obj(raw.get("data")).get("name") or "")


class ClickUpTracker(TaskTracker):
    label = "ClickUp"
    base_url = "https://api.clickup.com"

    def __init__(self, token: str, list_id: str, **kwargs: Any) -> None:
        super().__init__(token, **kwargs)
        if not _DIGITS.fullmatch(list_id):
            raise ValueError("CLICKUP_LIST_ID invalide")
        self.list_id = list_id
        self.session.headers["Authorization"] = token

    @staticmethod
    def _number(iid: int) -> str:
        if type(iid) is not int or iid <= 0:
            raise TaskTrackerError("ClickUp ID invalide")
        chars = "0123456789abcdefghijklmnopqrstuvwxyz"
        result = ""
        while iid:
            iid, rem = divmod(iid, 36)
            result = chars[rem] + result
        return result

    def _from_raw(self, raw: dict) -> dict:
        code = str(raw.get("id") or "").lower()
        if not re.fullmatch(r"[a-z0-9]+", code):
            raise TaskTrackerError("Identifiant ClickUp non représentable")
        tags = [str(tag.get("name") or "") for tag in _list(raw.get("tags"))]
        return _issue(int(code, 36), raw.get("name"), raw.get("description"), tags,
                      _author(raw.get("creator"), "username", "email"), raw.get("url"),
                      _iso(raw.get("date_updated")), closed=bool(raw.get("archived")))

    def _all_issues(self, label: str = statuses.TODO) -> list[dict]:
        out: list[dict] = []
        for page in range(5):
            payload = _obj(self._request("GET", f"/api/v2/list/{self.list_id}/task",
                                         params={"page": page, "archived": "false"}).json())
            batch = _list(payload.get("tasks"))
            out.extend(self._from_raw(raw) for raw in batch)
            if payload.get("last_page") is True or len(batch) < 100:
                return out
        raise TaskTrackerError("Pagination ClickUp trop longue")

    def _get_issue(self, iid: int) -> dict:
        data = _obj(self._request("GET", f"/api/v2/task/{self._number(iid)}").json())
        if str(_obj(data.get("list")).get("id") or "") != self.list_id:
            raise TaskTrackerError("Tâche ClickUp hors liste configurée")
        return self._from_raw(data)

    def _replace_labels(self, iid: int, old: dict, labels: list[str]) -> None:
        code = self._number(iid)
        for name in labels:
            if name not in old["labels"]:
                self._request("POST", f"/api/v2/task/{code}/tag/{quote(name, safe='')}")
        for name in old["labels"]:
            if name not in labels:
                self._request("DELETE", f"/api/v2/task/{code}/tag/{quote(name, safe='')}")

    def _post_note(self, iid: int, body: str) -> None:
        self._request("POST", f"/api/v2/task/{self._number(iid)}/comment",
                      json={"comment_text": body, "notify_all": False})

    def current_username(self) -> str:
        return str(_obj(_obj(self._request("GET", "/api/v2/user").json()).get("user")).get("username") or "")


def make_tracker(config: Any) -> TaskTracker:
    kind = config.issue_tracker
    if kind == "linear":
        return LinearTracker(config.linear_api_key, config.linear_team_key, config.linear_team_id,
                             dry_run=config.dry_run)
    if kind == "azure_boards":
        return AzureBoardsTracker(config.azure_boards_token or config.azure_token,
                                  config.azure_organization, config.azure_project, dry_run=config.dry_run)
    if kind == "trello":
        return TrelloTracker(config.trello_token, config.trello_key, config.trello_board_id,
                             dry_run=config.dry_run)
    if kind == "asana":
        return AsanaTracker(config.asana_token, config.asana_project_gid,
                            dict(zip(statuses.LABELS.all, config.asana_status_tags, strict=True)),
                            dry_run=config.dry_run)
    if kind == "clickup":
        return ClickUpTracker(config.clickup_token, config.clickup_list_id, dry_run=config.dry_run)
    raise ValueError(f"ISSUE_TRACKER non pris en charge : {kind}")

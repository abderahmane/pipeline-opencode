"""Client Jira (Cloud ou Data Center) pour les ISSUES du pipeline : même contrat que les méthodes « issues » de GitLabClient.

Les statuts restent des LABELS Jira (`status::todo`, etc. — mêmes libellés, paramétrables) : le pipeline n'a donc rien à
changer. Les issues sont renvoyées au format GitLab (iid, title, description, labels, state, author) ; l'historique Jira
(changelog) est traduit en « événements de labels » et « notes système » pour le contrôle de provenance.

- clé d'issue = `<JIRA_PROJECT>-<iid>` : un seul projet Jira, l'iid est le numéro de la clé ;
- Cloud (JIRA_EMAIL renseigné, auth Basic e-mail + token API) : recherche `/rest/api/2/search/jql` (pagination par jeton) ;
  Data Center (sans JIRA_EMAIL, jeton personnel en Bearer) : `/rest/api/2/search` ;
- comptes identifiés par `accountId` (Cloud) ou `name` (Data Center) : c'est cette valeur qu'on met dans ALLOWED_AUTHORS.
"""
from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote

import requests

from opencode_pipeline.operational_limits import setting

from . import statuses
from .git_ops import redact_text
from .gitlab_client import (
    IssueTextChangedError,
    is_transient_http_error,
    issue_text_fingerprint,
)
from .gitlab_url import normalize_gitlab_url
from .output_redaction import redact_known
from .retry import retry

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{1,19}")
_FIELDS = "summary,description,labels,status,reporter,created,updated"
_MAX_PAGES = setting('jira_client.max_pages', 20)
_MAX_COMMENT = setting('jira_client.max_comment', 32000)
_PNG_NAME_RE = re.compile(r"e2e-issue-([1-9][0-9]*)-[1-3]\.png")


class JiraError(RuntimeError):
    pass


def normalize_jira_url(value: str) -> str:
    try:
        return normalize_gitlab_url(value)
    except ValueError as exc:
        raise ValueError("JIRA_URL invalide : HTTPS sans identifiants, query ni fragment.") from exc


# --- conversions texte -------------------------------------------------------------------------------------------
_WIKI_HEADING = re.compile(r"^h([1-6])\.\s+(.*)$", re.M)
_WIKI_CODE = re.compile(r"\{(?:code|noformat)(?::([A-Za-z0-9+#_-]+))?[^}]*\}\n?(.*?)\n?\{(?:code|noformat)\}", re.S)
_WIKI_INLINE_CODE = re.compile(r"\{\{(.+?)\}\}")


def wiki_to_markdown(text: str) -> str:
    """Description Jira (wiki) -> texte que comprend le découpage « ## Description / ## Prompt » du pipeline."""
    text = _WIKI_CODE.sub(lambda m: f"```{m.group(1) or ''}\n{m.group(2)}\n```", text.replace("\r\n", "\n"))
    text = _WIKI_HEADING.sub(lambda m: "#" * int(m.group(1)) + " " + m.group(2), text)
    return _WIKI_INLINE_CODE.sub(lambda m: f"`{m.group(1)}`", text)


_FENCE = re.compile(r"```([A-Za-z0-9+#_-]*)\n(.*?)\n?```", re.S)


def _inline(line: str) -> str:
    line = line.replace("{", "\\{")   # une accolade ouvrirait une macro wiki
    line = re.sub(r"!\[[^\]]*\]\(/([A-Za-z0-9._-]+\.png)\)", r"!\1!", line)
    line = re.sub(r"`([^`]+)`", lambda m: "{{" + m.group(1).replace("{", "").replace("}", "") + "}}", line)
    line = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"[\1|\2]", line)
    return re.sub(r"\*\*(.+?)\*\*", r"*\1*", line)


def markdown_to_wiki(text: str) -> str:
    """Notes du pipeline (markdown) -> syntaxe wiki de Jira : titres, listes, gras, code, liens, captures."""
    out: list[str] = []
    pos = 0
    pieces: list[tuple[bool, str]] = []
    for m in _FENCE.finditer(text):
        pieces.append((False, text[pos:m.start()]))
        code = m.group(2).replace("{code}", "{ code }")
        pieces.append((True, "{code" + (f":{m.group(1)}" if m.group(1) else "") + "}\n" + code + "\n{code}"))
        pos = m.end()
    pieces.append((False, text[pos:]))
    for is_code, chunk in pieces:
        if is_code:
            out.append(chunk)
            continue
        lines = []
        for line in chunk.split("\n"):
            heading = re.match(r"^(#{1,6})\s+(.*)$", line)
            bullet = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
            number = re.match(r"^(\s*)\d+[.)]\s+(.*)$", line)
            if heading:
                lines.append(f"h{len(heading.group(1))}. " + _inline(heading.group(2)))
            elif bullet:
                lines.append("*" * (len(bullet.group(1).replace("\t", "  ")) // 2 + 1) + " " + _inline(bullet.group(2)))
            elif number:
                lines.append("#" * (len(number.group(1).replace("\t", "  ")) // 2 + 1) + " " + _inline(number.group(2)))
            else:
                lines.append(_inline(line))
        out.append("\n".join(lines))
    return "".join(out)


def _utc(value: object) -> str:
    """« 2026-11-06T10:00:00.000+0100 » -> « 2026-11-06T09:00:00Z » (ordre chronologique par simple tri de texte)."""
    text = str(value or "")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return text


def _account(user: object) -> str:
    u = user if isinstance(user, dict) else {}
    return str(u.get("accountId") or u.get("name") or u.get("key") or "")


def _obj(value: Any) -> dict:
    """Le dict reçu, ou {} (champ absent ou de mauvais type)."""
    return value if isinstance(value, dict) else {}


class JiraClient:
    def __init__(self, base_url: str, project_key: str, token: str, email: str = "", timeout: int = 30,
                 dry_run: bool = False) -> None:
        if not _KEY_RE.fullmatch(project_key or ""):
            raise ValueError("JIRA_PROJECT invalide : clé de projet Jira attendue (ex. VID).")
        self.base_url = normalize_jira_url(base_url)
        self.project_key = project_key
        self.token = token
        self.email = email
        self.cloud = bool(email)
        self.timeout = timeout
        self.dry_run = dry_run
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        if self.cloud:
            self.session.auth = (email, token)
        else:
            self.session.headers["Authorization"] = f"Bearer {token}"
        self._me: str | None = None

    # --- bas niveau ---------------------------------------------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs["allow_redirects"] = False
        kwargs.setdefault("timeout", self.timeout)
        response: requests.Response = getattr(self.session, method)(self.base_url + path, **kwargs)
        if 300 <= response.status_code < 400:
            raise JiraError("Redirection Jira refusée : corriger JIRA_URL ; aucun identifiant transmis à la destination.")
        return response

    def _key(self, iid: int) -> str:
        if isinstance(iid, bool) or not isinstance(iid, int) or iid < 1:
            raise JiraError("Numéro d'issue invalide.")
        return f"{self.project_key}-{iid}"

    def _search(self, jql: str) -> list[dict]:
        issues: list[dict] = []
        token: str | None = None
        start = 0
        for _ in range(_MAX_PAGES):
            if self.cloud:
                params: dict[str, Any] = {"jql": jql, "fields": _FIELDS, "maxResults": 100}
                if token:
                    params["nextPageToken"] = token
                resp = self._request("get", "/rest/api/2/search/jql", params=params)
            else:
                resp = self._request("get", "/rest/api/2/search",
                                     params={"jql": jql, "fields": _FIELDS, "maxResults": 100, "startAt": start})
            resp.raise_for_status()
            data = resp.json()
            batch = data.get("issues") if isinstance(data, dict) else None
            if not isinstance(batch, list):
                raise JiraError("Réponse Jira inattendue (liste d'issues attendue).")
            issues.extend(i for i in batch if isinstance(i, dict))
            if self.cloud:
                token = data.get("nextPageToken")
                if not token or data.get("isLast"):
                    return issues
            else:
                start += len(batch)
                if not batch or start >= int(data.get("total") or 0):
                    return issues
        raise JiraError("Trop de pages de résultats Jira : lecture refusée (échec fermé).")

    @staticmethod
    def _q(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _as_issue(self, raw: dict) -> dict:
        f: dict = _obj(raw.get("fields"))
        key = str(raw.get("key") or "")
        number = key.rsplit("-", 1)[-1]
        reporter: dict = _obj(f.get("reporter"))
        category = _obj(_obj(f.get("status")).get("statusCategory")).get("key")
        raw_labels = f.get("labels")
        labels: list = raw_labels if isinstance(raw_labels, list) else []
        description = f.get("description")
        return {
            "iid": int(number) if number.isdigit() else 0,
            "title": f.get("summary") or "",
            "description": wiki_to_markdown(description) if isinstance(description, str) else "",
            "labels": [str(label) for label in labels],
            "state": "closed" if category == "done" else "opened",
            "author": {"username": _account(reporter), "state": "active" if reporter.get("active", True) else "blocked"},
            "web_url": f"{self.base_url}/browse/{key}",
            "updated_at": f.get("updated"),
            "milestone": None,
        }

    # --- lecture ------------------------------------------------------------------------------------------------
    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_issues_by_label(self, project: str, label: str, updated_before: str | None = None) -> list[dict]:
        jql = f"project = {self.project_key} AND labels = {self._q(label)} AND statusCategory != Done"
        if updated_before:
            cutoff = datetime.strptime(updated_before, "%Y-%m-%dT%H:%M:%SZ")
            jql += f' AND updated < "{cutoff.strftime("%Y-%m-%d %H:%M")}"'
        issues = [self._as_issue(i) for i in self._search(jql + " ORDER BY created ASC")]
        logger.info("[Jira] %d issue(s) %s trouvée(s) sur %s", len(issues), label, self.project_key)
        return issues

    def list_todo_issues(self, project: str) -> list[dict]:
        logger.info("[Jira] Lecture des issues %s sur %s", statuses.TODO, self.project_key)
        return self.list_issues_by_label(project, statuses.TODO)

    def get_issue(self, project: str, iid: int) -> dict | None:
        try:
            resp = self._request("get", f"/rest/api/2/issue/{quote(self._key(iid), safe='')}", params={"fields": _FIELDS})
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return self._as_issue(cast("dict", resp.json()))
        except (requests.RequestException, JiraError) as exc:
            logger.warning("[Jira] Impossible de vérifier l'issue #%s : %s", iid, redact_text(str(exc)))
            return None

    def current_username(self) -> str:
        if self._me is None:
            resp = self._request("get", "/rest/api/2/myself")
            resp.raise_for_status()
            self._me = _account(resp.json())
        return self._me

    def _histories(self, iid: int) -> list[dict]:
        key = quote(self._key(iid), safe="")
        resp = self._request("get", f"/rest/api/2/issue/{key}", params={"fields": "summary", "expand": "changelog"})
        resp.raise_for_status()
        log = resp.json().get("changelog") or {}
        histories = [h for h in (log.get("histories") or []) if isinstance(h, dict)]
        total = int(log.get("total") or len(histories))
        while len(histories) < total:   # historique long : suite paginée ; échec = exception = issue ignorée (échec fermé)
            page = self._request("get", f"/rest/api/2/issue/{key}/changelog", params={"startAt": len(histories), "maxResults": 100})
            page.raise_for_status()
            values = [h for h in (page.json().get("values") or []) if isinstance(h, dict)]
            if not values:
                raise JiraError("Historique Jira incomplet : provenance non vérifiable.")
            histories.extend(values)
        return histories

    @staticmethod
    def _meta(history: dict) -> dict:
        ident = str(history.get("id") or "")
        return {"id": int(ident) if ident.isdigit() else 0, "created_at": _utc(history.get("created")),
                "user": {"username": _account(history.get("author")) or "inconnu"}}

    def list_label_events(self, project: str, iid: int) -> list[dict]:
        events: list[dict] = []
        for history in self._histories(iid):
            for item in history.get("items") or []:
                if isinstance(item, dict) and item.get("field") == "labels":
                    before = set(str(item.get("fromString") or "").split())
                    after = set(str(item.get("toString") or "").split())
                    for name in sorted(after - before):
                        events.append({**self._meta(history), "action": "add", "label": {"name": name}})
                    for name in sorted(before - after):
                        events.append({**self._meta(history), "action": "remove", "label": {"name": name}})
        return events

    def list_system_notes(self, project: str, iid: int) -> list[dict]:
        notes: list[dict] = []
        for history in self._histories(iid):
            for item in history.get("items") or []:
                if not isinstance(item, dict):
                    continue
                body = {"description": "changed the description", "summary": "changed title"}.get(str(item.get("field")))
                if body:
                    meta = self._meta(history)
                    notes.append({"id": meta["id"], "created_at": meta["created_at"], "system": True, "body": body,
                                  "author": meta["user"]})
        return notes

    # --- écriture -----------------------------------------------------------------------------------------------
    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def set_status(self, project: str, iid: int, add_label: str, remove_labels: list[str]) -> None:
        if self.dry_run:
            logger.info("[DRY RUN] set_status(issue=%s, +%s, -%s)", iid, add_label, remove_labels)
            return
        logger.info("[Jira] Statut issue #%s → +%s -%s", iid, add_label, remove_labels)
        ops: list[dict] = [{"remove": r} for r in remove_labels if r != add_label] + [{"add": add_label}]
        resp = self._request("put", f"/rest/api/2/issue/{quote(self._key(iid), safe='')}", json={"update": {"labels": ops}})
        resp.raise_for_status()

    def set_status_confirmed(self, project: str, iid: int, add_label: str, remove_labels: list[str],
                             expected_text_fingerprint: str | None = None) -> None:
        self.set_status(project, iid, add_label, remove_labels)
        if self.dry_run:
            return
        issue = self.get_issue(project, iid)
        if issue is None:
            raise JiraError(f"Confirmation de statut : issue #{iid} illisible")
        if expected_text_fingerprint is not None and issue_text_fingerprint(issue) != expected_text_fingerprint:
            raise IssueTextChangedError(
                f"Texte de l'issue #{iid} modifié depuis le chargement approuvé (empreinte "
                "différente) : l'approbation de provenance ne couvre pas ce texte. IA non lancée.")
        labels = issue["labels"]
        if (issue["state"] != "opened" or add_label not in labels
                or any(label in labels for label in remove_labels if label != add_label)):
            raise JiraError(f"Statut {add_label} non confirmé sur l'issue #{iid}")

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def post_note(self, project: str, iid: int, body: str) -> None:
        body = redact_text(redact_known(statuses.localize(body), {"JIRA_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] post_note(issue=%s): %s", iid, body[:200].replace("\n", " "))
            return
        logger.info("[Jira] Commentaire posté sur l'issue #%s (%d car.)", iid, len(body))
        text = markdown_to_wiki(body)
        if len(text) > _MAX_COMMENT:
            text = text[:_MAX_COMMENT - 40] + "\n\n_(commentaire tronqué)_"
        resp = self._request("post", f"/rest/api/2/issue/{quote(self._key(iid), safe='')}/comment", json={"body": text})
        resp.raise_for_status()

    def upload_png(self, project: str, filename: str, data: bytes) -> str:
        """Pièce jointe PNG de l'issue visée par le nom `e2e-issue-<iid>-<n>.png` ; renvoie « /<nom> », que les notes
        (markdown -> wiki) transforment en image jointe."""
        if self.dry_run:
            return ""
        match = _PNG_NAME_RE.fullmatch(filename) if isinstance(filename, str) else None
        if (not match or not isinstance(data, bytes) or not 0 < len(data) <= 2 * 1024 * 1024
                or not data.startswith(b"\x89PNG\r\n\x1a\n")):
            raise JiraError("capture PNG invalide")
        resp = self._request("post", f"/rest/api/2/issue/{quote(self._key(int(match.group(1))), safe='')}/attachments",
                             files={"file": (filename, data, "image/png")}, headers={"X-Atlassian-Token": "no-check"})
        resp.raise_for_status()
        return "/" + filename


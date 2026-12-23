"""Gitea / Forgejo (API v1) : dépôt de code, PR et commentaires.

Les issues restent sur le tracker configuré. Les réponses externes ne sont jamais
utilisées comme liens ou preuves de publication sans validation.
"""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from opencode_pipeline.operational_limits import setting

from .bitbucket_client import valid_project
from .git_ops import redact_text
from .gitlab_url import normalize_gitlab_url
from .output_redaction import redact_known

logger = logging.getLogger(__name__)
_MAX_PAGES = setting('gitea_client.max_pages', 10)


class GiteaError(RuntimeError):
    pass


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _ref(pr: dict, side: str) -> str | None:
    value = _dict(pr.get(side)).get("ref")
    return value if isinstance(value, str) else None


class GiteaClient:
    def __init__(self, token: str, base_url: str, timeout: int = 30, dry_run: bool = False) -> None:
        self.base_url = normalize_gitlab_url(base_url)
        self.api_url = self.base_url + "/api/v1"
        self.timeout, self.dry_run, self.token = timeout, dry_run, token
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"token {token}",
                                     "Accept": "application/json", "User-Agent": "opencode-pipeline"})

    @staticmethod
    def _repo(project: str) -> str:
        if not valid_project(project):
            raise GiteaError("Dépôt Gitea/Forgejo invalide (owner/repo attendu)")
        return "/repos/" + "/".join(quote(p, safe="") for p in project.split("/"))

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        if not path.startswith("/") or path.startswith("//") or ".." in path.split("/") or "?" in path:
            raise GiteaError("Chemin API Gitea invalide")
        response = self.session.request(method, self.api_url + path, timeout=self.timeout,
                                        allow_redirects=False, **kwargs)
        if 300 <= response.status_code < 400:
            raise GiteaError("Redirection API refusée")
        return response

    def _list_open(self, project: str) -> list[dict]:
        path = self._repo(project) + "/pulls"
        result: list[dict] = []
        for page in range(1, _MAX_PAGES + 1):
            resp = self._request("GET", path, params={"state": "open", "limit": 50, "page": page})
            resp.raise_for_status()
            items = resp.json()
            if not isinstance(items, list) or any(not isinstance(v, dict) for v in items):
                raise GiteaError("Liste de PR invalide")
            seen = {pr.get("number") for pr in result}
            fresh = [pr for pr in items if pr.get("number") not in seen]
            result.extend(fresh)
            # Gitea plafonne `limit` (50 par défaut, `MAX_RESPONSE_ITEMS`) : on demande 50, et une page
            # plus courte, vide ou sans rien de nouveau marque la fin.
            if not fresh or len(items) < 50:
                return result
        raise GiteaError("Pagination Gitea trop longue : lecture refusée")

    def _checked(self, pr: dict, project: str) -> dict:
        number, url = pr.get("number"), pr.get("html_url")
        source = _dict(_dict(pr.get("head")).get("repo")).get("full_name")
        target = _dict(_dict(pr.get("base")).get("repo")).get("full_name")
        if (not isinstance(number, int) or isinstance(number, bool) or number <= 0
                or not isinstance(url, str) or not isinstance(source, str)
                or not isinstance(target, str) or source.lower() != project.lower()
                or target.lower() != project.lower()):
            raise GiteaError("PR Gitea sans dépôt ni identifiant vérifiables")
        actual = urlsplit(url)
        expected = urlsplit(self.base_url)
        if (actual.scheme != "https" or actual.hostname != expected.hostname
                or (actual.port or 443) != (expected.port or 443)
                or actual.username is not None or actual.password is not None
                or actual.query or actual.fragment or "%" in actual.path
                or actual.path != f"{expected.path}/{project}/pulls/{number}"):
            raise GiteaError("Lien PR Gitea hors instance configurée")
        title = str(pr.get("title") or "")
        draft = bool(pr.get("draft")) or bool(re.match(r"^\s*(?:WIP:|\[WIP\])", title, re.I))
        return {"iid": number, "web_url": url, "state": "opened", "source_branch": _ref(pr, "head"),
                "target_branch": _ref(pr, "base"), "draft": draft}

    def current_username(self) -> str:
        response = self._request("GET", "/user")
        response.raise_for_status()
        name = _dict(response.json()).get("login")
        return name if isinstance(name, str) else ""

    def list_open_merge_requests(self, project: str, target_branch: str,
                                 author_username: str | None = None) -> list[dict] | None:
        try:
            result = []
            for pr in self._list_open(project):
                checked = self._checked(pr, project)
                if checked["target_branch"] != target_branch:
                    continue
                if author_username and _dict(pr.get("user")).get("login", "").lower() != author_username.lower():
                    continue
                result.append(checked)
            return result
        except (requests.RequestException, ValueError, GiteaError) as exc:
            logger.warning("[Gitea] PR indisponibles : %s", type(exc).__name__)
            return None

    def branch_head(self, project: str, branch: str) -> tuple[str, str | None]:
        try:
            resp = self._request("GET", self._repo(project) + "/branches/" + quote(branch, safe=""))
            if resp.status_code == 404:
                return ("absent", None)
            if resp.status_code == 200:
                commit = _dict(_dict(resp.json()).get("commit"))
                sha = commit.get("id")
                if isinstance(sha, str) and re.fullmatch(r"[a-fA-F0-9]{40}", sha):
                    return ("present", sha)
        except (requests.RequestException, ValueError, GiteaError):
            pass
        return ("unknown", None)

    def branch_exists(self, project: str, branch: str) -> bool | None:
        return {"present": True, "absent": False}.get(self.branch_head(project, branch)[0])

    def _search(self, project: str, source: str, target: str) -> tuple[dict | None, dict | None]:
        exact, incompatible = None, None
        for pr in self._list_open(project):
            checked = self._checked(pr, project)
            if checked["source_branch"] == source:
                if checked["target_branch"] == target:
                    exact = exact or checked
                else:
                    incompatible = incompatible or checked
        return exact, incompatible

    def create_merge_request(self, project: str, source_branch: str, target_branch: str,
                             title: str, description: str, draft: bool) -> dict:
        title = redact_text(redact_known(title, {"GITEA_TOKEN": self.token}))
        description = redact_text(redact_known(description, {"GITEA_TOKEN": self.token}))
        if self.dry_run:
            return {"web_url": "(dry-run, aucune PR créée)", "iid": -1}
        exact, incompatible = self._search(project, source_branch, target_branch)
        if exact:
            if draft and not exact["draft"]:
                raise GiteaError("PR existante non brouillon : publication refusée")
            return exact
        if incompatible:
            raise GiteaError("PR existante vers une autre branche cible")
        if draft and not re.match(r"^\s*(?:WIP:|\[WIP\])", title, re.I):
            title = "WIP: " + title  # Gitea/Forgejo : le statut WIP est déterminé par le titre.
        response = None
        try:
            response = self._request("POST", self._repo(project) + "/pulls", json={
                "head": source_branch, "base": target_branch, "title": title, "body": description[:60000]})
            if response.status_code in (200, 201):
                checked = self._checked(_dict(response.json()), project)
                if (checked["source_branch"] != source_branch or checked["target_branch"] != target_branch
                        or (draft and not checked["draft"])):
                    raise GiteaError("PR créée non conforme au brouillon demandé")
                return checked
        except (requests.RequestException, ValueError, GiteaError):
            pass
        if response is not None and response.status_code in (400, 401, 403, 404):
            response.raise_for_status()
        exact, incompatible = self._search(project, source_branch, target_branch)
        if exact and (not draft or exact["draft"]):
            return exact
        raise GiteaError("Création PR Gitea incertaine : vérification manuelle requise")

    def post_merge_request_note(self, project: str, mr_iid: int, body: str) -> None:
        if self.dry_run:
            return
        if not isinstance(mr_iid, int) or isinstance(mr_iid, bool) or mr_iid < 1:
            raise GiteaError("Identifiant PR invalide")
        message = redact_text(redact_known(body, {"GITEA_TOKEN": self.token}))
        response = self._request("POST", self._repo(project) + f"/issues/{mr_iid}/comments",
                                 json={"body": message[:60000]})
        response.raise_for_status()

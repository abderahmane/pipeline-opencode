"""Azure DevOps Services Repos : branches, PR brouillon et commentaires REST 7.1.

Le tracker des issues reste séparé. Limité aux dépôts d'un projet Azure DevOps.
"""
from __future__ import annotations

import base64
import logging
import re
from typing import Any
from urllib.parse import quote

import requests

from opencode_pipeline.operational_limits import setting

from .git_ops import redact_text
from .output_redaction import redact_known

logger = logging.getLogger(__name__)
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_MAX_PAGES = setting('azure_repos_client.max_pages', 10)


class AzureReposError(RuntimeError):
    pass


def valid_segment(value: str) -> bool:
    return bool(_SEGMENT.fullmatch(value)) and value not in (".", "..")


def valid_project_name(value: str) -> bool:
    # Les projets Azure DevOps peuvent contenir des espaces ; toujours encoder le chemin HTTP.
    return (isinstance(value, str) and 1 <= len(value) <= 100
            and value == value.strip() and value not in (".", "..")
            and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]*", value)))


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


class AzureReposClient:
    def __init__(self, token: str, organization: str, project: str, timeout: int = 30,
                 dry_run: bool = False) -> None:
        if not valid_segment(organization) or not valid_project_name(project):
            raise AzureReposError("Organisation/projet Azure DevOps invalide")
        self.token, self.organization, self.project = token, organization, project
        self.timeout, self.dry_run = timeout, dry_run
        self.base_url = f"https://dev.azure.com/{quote(organization)}/{quote(project)}"
        self.session = requests.Session()
        basic = base64.b64encode(f":{token}".encode()).decode("ascii")
        self.session.headers.update({"Authorization": f"Basic {basic}",
                                     "Accept": "application/json", "User-Agent": "opencode-pipeline"})

    def _path(self, repo: str, suffix: str) -> str:
        if not valid_segment(repo):
            raise AzureReposError("Dépôt Azure Repos invalide")
        return f"/_apis/git/repositories/{quote(repo, safe='')}/{suffix}"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        if not path.startswith("/_apis/") or ".." in path.split("/") or "?" in path:
            raise AzureReposError("Chemin API Azure invalide")
        params = dict(kwargs.pop("params", {}))
        params["api-version"] = "7.1"
        response = self.session.request(method, self.base_url + path, params=params,
                                        allow_redirects=False, timeout=self.timeout, **kwargs)
        if 300 <= response.status_code < 400:
            raise AzureReposError("Redirection API Azure refusée")
        return response

    @staticmethod
    def _refs(branch: str) -> str:
        if not branch or branch.startswith("-") or any(c in branch for c in ("\n", "\r", "\x00")):
            raise AzureReposError("Branche Azure invalide")
        return "refs/heads/" + branch

    def _list_open(self, repo: str) -> list[dict]:
        items: list[dict] = []
        for page in range(_MAX_PAGES):
            resp = self._request("GET", self._path(repo, "pullrequests"), params={
                "searchCriteria.status": "active", "$top": 100, "$skip": page * 100})
            resp.raise_for_status()
            raw = _obj(resp.json()).get("value")
            if not isinstance(raw, list) or any(not isinstance(p, dict) for p in raw):
                raise AzureReposError("Liste Azure PR invalide")
            items.extend(raw)
            if len(raw) < 100:
                return items
        raise AzureReposError("Pagination Azure trop longue")

    def _checked(self, item: dict, repo: str) -> dict:
        iid = item.get("pullRequestId")
        actual_repo = _obj(item.get("repository")).get("name")
        if (not isinstance(iid, int) or isinstance(iid, bool) or iid <= 0
                or not isinstance(actual_repo, str) or actual_repo.lower() != repo.lower() or item.get("status", "active") != "active"):
            raise AzureReposError("Réponse Azure PR non vérifiable")
        # Lien construit exclusivement à partir de la configuration validée, jamais d'une URL externe.
        url = f"{self.base_url}/_git/{quote(repo, safe='')}/pullrequest/{iid}"
        source, target = item.get("sourceRefName"), item.get("targetRefName")
        if not isinstance(source, str) or not source.startswith("refs/heads/") or not isinstance(target, str) or not target.startswith("refs/heads/"):
            raise AzureReposError("Réponse Azure PR sans branches")
        return {"iid": iid, "web_url": url, "state": "opened", "source_branch": source[11:],
                "target_branch": target[11:], "draft": bool(item.get("isDraft"))}

    def current_username(self) -> str:
        # Pas de correspondance fiable entre le nom du tracker et l'identité Azure.
        # Ne pas filtrer par auteur => la recherche de doublons est plus stricte.
        return ""

    def list_open_merge_requests(self, repo: str, target_branch: str,
                                 author_username: str | None = None) -> list[dict] | None:
        try:
            result = []
            for item in self._list_open(repo):
                validated = self._checked(item, repo)
                if validated["target_branch"] == target_branch:
                    result.append(validated)
            return result
        except (requests.RequestException, ValueError, AzureReposError) as exc:
            logger.warning("[Azure Repos] PR indisponibles : %s", type(exc).__name__)
            return None

    def branch_head(self, repo: str, branch: str) -> tuple[str, str | None]:
        try:
            resp = self._request("GET", self._path(repo, "refs"), params={"filter": "heads/" + branch})
            if resp.status_code == 200:
                items = _obj(resp.json()).get("value")
                if not isinstance(items, list):
                    return ("unknown", None)
                exact = [i for i in items if isinstance(i, dict) and i.get("name") == self._refs(branch)]
                if not exact:
                    return ("absent", None)
                sha = exact[0].get("objectId")
                if isinstance(sha, str) and re.fullmatch(r"[a-fA-F0-9]{40}", sha):
                    return ("present", sha)
        except (requests.RequestException, ValueError, AzureReposError):
            pass
        return ("unknown", None)

    def branch_exists(self, repo: str, branch: str) -> bool | None:
        return {"present": True, "absent": False}.get(self.branch_head(repo, branch)[0])

    def _search(self, repo: str, source: str, target: str) -> tuple[dict | None, dict | None]:
        exact, incompatible = None, None
        for pr in self._list_open(repo):
            validated = self._checked(pr, repo)
            if validated["source_branch"] == source:
                if validated["target_branch"] == target:
                    exact = exact or validated
                else:
                    incompatible = incompatible or validated
        return exact, incompatible

    def create_merge_request(self, repo: str, source_branch: str, target_branch: str,
                             title: str, description: str, draft: bool) -> dict:
        title = redact_text(redact_known(title, {"AZURE_TOKEN": self.token}))
        description = redact_text(redact_known(description, {"AZURE_TOKEN": self.token}))
        if self.dry_run:
            return {"web_url": "(dry-run, aucune PR créée)", "iid": -1}
        exact, incompatible = self._search(repo, source_branch, target_branch)
        if exact:
            if draft and not exact["draft"]:
                raise AzureReposError("PR existante non brouillon")
            return exact
        if incompatible:
            raise AzureReposError("PR existante vers une autre branche")
        payload = {"sourceRefName": self._refs(source_branch), "targetRefName": self._refs(target_branch),
                   "title": title, "description": description[:4000], "isDraft": bool(draft)}
        response = None
        try:
            response = self._request("POST", self._path(repo, "pullrequests"), json=payload)
            if response.status_code in (200, 201):
                validated = self._checked(_obj(response.json()), repo)
                if (validated["source_branch"] != source_branch or validated["target_branch"] != target_branch
                        or (draft and not validated["draft"])):
                    raise AzureReposError("PR Azure créée non conforme")
                return validated
        except (requests.RequestException, ValueError, AzureReposError):
            pass
        if response is not None and response.status_code in (400, 401, 403, 404):
            response.raise_for_status()
        exact, incompatible = self._search(repo, source_branch, target_branch)
        if exact and (not draft or exact["draft"]):
            return exact
        raise AzureReposError("Création Azure incertaine : vérifier les PR manuellement")

    def post_merge_request_note(self, repo: str, mr_iid: int, body: str) -> None:
        if self.dry_run:
            return
        if not isinstance(mr_iid, int) or isinstance(mr_iid, bool) or mr_iid < 1:
            raise AzureReposError("Identifiant PR invalide")
        message = redact_text(redact_known(body, {"AZURE_TOKEN": self.token}))
        response = self._request("POST", self._path(repo, f"pullrequests/{mr_iid}/threads"), json={
            "comments": [{"parentCommentId": 0, "content": message[:4000], "commentType": 1}],
            "status": 1})
        response.raise_for_status()

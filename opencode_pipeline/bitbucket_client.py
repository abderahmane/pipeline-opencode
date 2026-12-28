"""Forge Bitbucket Cloud 2.0 (CODE uniquement) : branches, pull requests, commentaires.

Même contrat que GitLabClient/GitHubClient pour les cinq opérations de code.
Les tickets restent chez le tracker choisi (GitLab, GitHub, Jira ou --task-file) :
Bitbucket Cloud a supprimé ses issues natives en août 2026.
"""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from opencode_pipeline.operational_limits import setting

from .git_ops import redact_text
from .output_redaction import redact_known

logger = logging.getLogger(__name__)
API_URL = "https://api.bitbucket.org/2.0"
WEB_URL = "https://bitbucket.org"
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_MAX_PAGES = setting('bitbucket_client.max_pages', 10)


class BitbucketError(RuntimeError):
    pass


def valid_project(project: str) -> bool:
    parts = project.split("/")
    return len(parts) == 2 and all(_SEGMENT.fullmatch(p) and p not in (".", "..") for p in parts)


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _branch(obj: Any) -> str | None:
    value = _obj(_obj(obj).get("branch")).get("name")
    return value if isinstance(value, str) else None


def _same_repo(pr: dict, project: str) -> bool:
    """Ne jamais confondre une PR de fork ou d'origine inconnue avec celle du dépôt."""
    source = _obj(_obj(pr.get("source")).get("repository")).get("full_name")
    destination = _obj(_obj(pr.get("destination")).get("repository")).get("full_name")
    if not isinstance(source, str) or not isinstance(destination, str):
        raise BitbucketError("PR sans dépôt source ou destination vérifiable")
    return source.lower() == destination.lower() == project.lower()


class BitbucketClient:
    def __init__(self, token: str, timeout: int = 30, dry_run: bool = False) -> None:
        self.token, self.timeout, self.dry_run = token, timeout, dry_run
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}", "Accept": "application/json",
            "User-Agent": "opencode-pipeline",
        })
        self._me: str | None = None

    @staticmethod
    def _repo(project: str) -> str:
        if not valid_project(project):
            raise BitbucketError("Dépôt Bitbucket invalide (workspace/repo attendu)")
        workspace, repo = project.split("/")
        return f"/repositories/{quote(workspace, safe='')}/{quote(repo, safe='')}"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs["allow_redirects"] = False
        kwargs.setdefault("timeout", self.timeout)
        if path.startswith("https://"):
            parts = urlsplit(path)
            if (parts.scheme != "https" or parts.hostname != "api.bitbucket.org"
                    or parts.port not in (None, 443) or parts.username or parts.password
                    or not parts.path.startswith("/2.0/repositories/") or parts.fragment):
                raise BitbucketError("Pagination Bitbucket hors API autorisée")
            url = path
        elif path.startswith("/") and not path.startswith("//"):
            url = API_URL + path
        else:
            raise BitbucketError("Chemin API Bitbucket invalide")
        response: requests.Response = getattr(self.session, method)(url, **kwargs)
        if 300 <= response.status_code < 400:
            raise BitbucketError("Redirection Bitbucket refusée : jeton non transmis")
        return response

    def _get_all(self, path: str, params: dict[str, Any]) -> list[dict]:
        result: list[dict] = []
        current = path
        for index in range(_MAX_PAGES):
            response = self._request("get", current, **({"params": {**params, "pagelen": 100}} if index == 0 else {}))
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("values"), list):
                raise BitbucketError("Pagination Bitbucket invalide")
            if any(not isinstance(item, dict) for item in payload["values"]):
                raise BitbucketError("Entrée de pagination Bitbucket invalide")
            result.extend(payload["values"])
            following = payload.get("next")
            if not following:
                return result
            if not isinstance(following, str) or not following.startswith("https://"):
                raise BitbucketError("Lien de pagination Bitbucket invalide")
            # Pagination limitée à l'endpoint d'origine, pas à un dépôt arbitraire.
            if urlsplit(following).path != urlsplit(API_URL + path).path:
                raise BitbucketError("Pagination Bitbucket hors dépôt ou endpoint")
            current = following
        raise BitbucketError("Pagination Bitbucket trop longue : lecture refusée")

    @staticmethod
    def _as_mr(pr: dict) -> dict:
        return {
            "iid": pr.get("id"), "web_url": _obj(_obj(pr.get("links")).get("html")).get("href"),
            "state": "opened" if pr.get("state") == "OPEN" else str(pr.get("state", "")).lower(),
            "source_branch": _branch(pr.get("source")),
            "target_branch": _branch(pr.get("destination")),
            "draft": bool(pr.get("draft")),
        }

    @staticmethod
    def _checked(pr: dict, project: str) -> dict:
        mr = BitbucketClient._as_mr(pr)
        url = mr["web_url"]
        try:
            parsed = urlsplit(url)
            valid = (isinstance(url, str) and parsed.scheme == "https" and parsed.hostname == "bitbucket.org"
                     and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                     and parsed.query == "" and parsed.fragment == "" and "%" not in parsed.path
                     and parsed.path.startswith(f"/{project}/pull-requests/")
                     and re.fullmatch(rf"/{re.escape(project)}/pull-requests/[0-9]+/?", parsed.path)
                     and isinstance(mr["iid"], int) and not isinstance(mr["iid"], bool) and mr["iid"] > 0
                     and int(parsed.path.strip("/").split("/")[-1]) == mr["iid"])
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise BitbucketError("Lien de pull request Bitbucket invalide")
        return mr

    @staticmethod
    def _require_draft(mr: dict, draft: bool) -> dict:
        if draft and not mr.get("draft"):
            raise BitbucketError("PR Bitbucket non brouillon : publication refusée")
        return mr

    def current_username(self) -> str:
        if self._me is None:
            response = self._request("get", "/user")
            response.raise_for_status()
            user = _obj(response.json())
            name = user.get("username") or user.get("nickname")
            self._me = name if isinstance(name, str) else ""
        return self._me

    def list_open_merge_requests(self, project: str, target_branch: str,
                                 author_username: str | None = None) -> list[dict] | None:
        try:
            prs = self._get_all(f"{self._repo(project)}/pullrequests", {"state": "OPEN"})
            result = []
            for pr in prs:
                if not _same_repo(pr, project) or _branch(pr.get("destination")) != target_branch:
                    continue
                if author_username:
                    author = _obj(pr.get("author"))
                    login = author.get("username") or author.get("nickname")
                    if not isinstance(login, str) or login.lower() != author_username.lower():
                        continue
                result.append(self._checked(pr, project))
            return result
        except (requests.RequestException, ValueError, BitbucketError) as exc:
            logger.warning("[Bitbucket] Liste des PR indisponible : %s", type(exc).__name__)
            return None  # échec fermé : ne pas conclure qu'il n'existe pas de PR

    def branch_head(self, project: str, branch: str) -> tuple[str, str | None]:
        try:
            response = self._request("get", f"{self._repo(project)}/refs/branches/{quote(branch, safe='')}")
            if response.status_code == 404:
                return ("absent", None)
            if response.status_code == 200:
                sha = _obj(response.json().get("target")).get("hash")
                return ("present", sha if isinstance(sha, str) else None)
        except (requests.RequestException, ValueError, BitbucketError, AttributeError):
            pass
        return ("unknown", None)

    def branch_exists(self, project: str, branch: str) -> bool | None:
        state, _sha = self.branch_head(project, branch)
        return {"present": True, "absent": False}.get(state)

    def _search_open(self, project: str, source: str, target: str) -> tuple[dict | None, dict | None]:
        prs = self._get_all(f"{self._repo(project)}/pullrequests", {"state": "OPEN"})
        exact, incompatible = None, None
        for pr in prs:
            if not _same_repo(pr, project):
                continue
            if _branch(pr.get("source")) != source:
                continue
            validated = self._checked(pr, project)
            if _branch(pr.get("destination")) == target:
                exact = exact or validated
            else:
                incompatible = incompatible or validated
        return exact, incompatible

    def create_merge_request(self, project: str, source_branch: str, target_branch: str,
                             title: str, description: str, draft: bool) -> dict:
        title = redact_text(redact_known(title, {"BITBUCKET_TOKEN": self.token}))
        description = redact_text(redact_known(description, {"BITBUCKET_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] Bitbucket PR %s : %s -> %s", project, source_branch, target_branch)
            return {"web_url": "(dry-run, aucune PR créée)", "iid": -1}
        path = f"{self._repo(project)}/pullrequests"
        # Prélecture obligatoire : sans visibilité complète, aucune écriture.
        exact, incompatible = self._search_open(project, source_branch, target_branch)
        if exact:
            return self._require_draft(exact, draft)
        if incompatible:
            raise BitbucketError("PR existante avec une autre branche cible : intervention manuelle requise")
        body = {
            "title": title, "description": description[:60000], "draft": bool(draft),
            "source": {"branch": {"name": source_branch}},
            "destination": {"branch": {"name": target_branch}},
        }
        response: requests.Response | None = None
        try:
            response = self._request("post", path, json=body)
            if response.status_code in (200, 201):
                raw = response.json()
                if not _same_repo(raw, project):
                    raise BitbucketError("Dépôt de PR créée non vérifiable")
                if _branch(raw.get("source")) != source_branch or _branch(raw.get("destination")) != target_branch:
                    raise BitbucketError("Branches de la PR créée incompatibles")
                return self._checked(raw, project)
        except (requests.RequestException, ValueError, BitbucketError):
            # Résultat ambigu : la création a pu réussir. Réconcilier avant toute nouvelle tentative.
            pass
        if response is not None and response.status_code in (400, 401, 403, 404):
            response.raise_for_status()  # erreur permanente, pas une création ambiguë
        exact, incompatible = self._search_open(project, source_branch, target_branch)
        if exact:
            return self._require_draft(exact, draft)
        if incompatible:
            raise BitbucketError("PR existante incompatible après création")
        # Ne jamais répéter aveuglément un POST après timeout/5xx/409/429.
        raise BitbucketError("Création Bitbucket incertaine : vérifier les PR manuellement avant de relancer")

    def post_merge_request_note(self, project: str, mr_iid: int, body: str) -> None:
        message = redact_text(redact_known(body, {"BITBUCKET_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] commentaire Bitbucket PR %s#%s", project, mr_iid)
            return
        if not isinstance(mr_iid, int) or isinstance(mr_iid, bool) or mr_iid < 1:
            raise BitbucketError("Identifiant de PR invalide")
        response = self._request("post", f"{self._repo(project)}/pullrequests/{mr_iid}/comments",
                                 json={"content": {"raw": message[:60000]}})
        response.raise_for_status()

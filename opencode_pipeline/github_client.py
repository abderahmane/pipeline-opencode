"""Client GitHub minimal pour les repos de CODE hébergés sur GitHub (issues et statuts restent sur GitLab).

Même contrat que les cinq méthodes « code » de GitLabClient (branche, Pull Requests, note de revue) : les valeurs
renvoyées gardent les clés `web_url` et `iid` (= numéro de la PR) pour que le pipeline n'ait rien à changer.
Écritures idempotentes sur le modèle des MR : recherche avant création, réconciliation après un résultat ambigu,
jamais de réécriture à l'aveugle. GitHub.com uniquement (pas de GitHub Enterprise).
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from opencode_pipeline.operational_limits import setting

from .git_ops import redact_text
from .output_redaction import redact_known

logger = logging.getLogger(__name__)

GITHUB_WEB_URL = "https://github.com"
GITHUB_API_URL = "https://api.github.com"
_MAX_PAGES = setting('github_client.max_pages', 10)
_MAX_ATTEMPTS = setting('github_client.max_attempts', 3)
_MAX_WAIT_SEC = setting('github_client.max_wait_sec', 60.0)
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")


class GitHubError(RuntimeError):
    pass


def valid_project(project: str) -> bool:
    """« propriétaire/repo » : deux segments simples, sans « . » ni « .. » seuls."""
    parts = project.split("/")
    return len(parts) == 2 and all(_SEGMENT_RE.fullmatch(p) and p not in (".", "..") for p in parts)


def _valid_web_url(value: object) -> bool:
    if not isinstance(value, str) or any(ord(c) < 33 for c in value) or "\\" in value:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname == "github.com" and parts.port in (None, 443)
            and parts.username is None and parts.password is None and "%" not in parts.path)


def _wait(response: requests.Response | None, attempt: int, op: str) -> None:
    delay = min(2.0 * (2 ** (attempt - 1)), _MAX_WAIT_SEC)
    if response is not None:
        try:
            asked = float(response.headers.get("Retry-After", ""))
            delay = min(max(asked, 0.0), _MAX_WAIT_SEC)
        except ValueError:
            pass
    logger.warning("[GitHub] %s : nouvel essai dans %.1fs (tentative %d)", op, delay, attempt)
    time.sleep(delay)


def _obj(value: Any) -> dict:
    """Le dict reçu, ou {} (champ absent ou de mauvais type)."""
    return value if isinstance(value, dict) else {}


class GitHubClient:
    def __init__(self, token: str, timeout: int = 30, dry_run: bool = False, *, api_url: str = GITHUB_API_URL) -> None:
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self.dry_run = dry_run
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "opencode-pipeline",
        })
        self._me: str | None = None

    # --- bas niveau ---------------------------------------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs["allow_redirects"] = False
        kwargs.setdefault("timeout", self.timeout)
        response: requests.Response = getattr(self.session, method)(self.api_url + path, **kwargs)
        if 300 <= response.status_code < 400:
            raise GitHubError("Redirection GitHub refusée : aucun token transmis à la destination.")
        return response

    @staticmethod
    def _repo(project: str) -> str:
        if not valid_project(project):
            raise GitHubError("Chemin de dépôt GitHub invalide (attendu propriétaire/repo).")
        owner, name = project.split("/")
        return f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"

    def _get_all(self, path: str, params: dict[str, str | int]) -> list[dict]:
        out: list[dict] = []
        for page in range(1, _MAX_PAGES + 1):
            resp = self._request("get", path, params={**params, "per_page": 100, "page": page})
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                raise GitHubError("Réponse GitHub inattendue (liste attendue).")
            out.extend(item for item in data if isinstance(item, dict))
            if len(data) < 100:
                return out
        raise GitHubError("Trop de pages de résultats GitHub : lecture refusée (échec fermé).")

    @staticmethod
    def _as_mr(pr: dict) -> dict:
        """Forme « MR » attendue par le pipeline (web_url, iid) + champs de contrôle."""
        base: dict = _obj(pr.get("base"))
        head: dict = _obj(pr.get("head"))
        return {
            "web_url": pr.get("html_url"), "iid": pr.get("number"), "state": "opened" if pr.get("state") == "open" else pr.get("state"),
            "source_branch": head.get("ref"), "target_branch": base.get("ref"),
            "draft": bool(pr.get("draft")),
        }

    @staticmethod
    def _is_fork(pr: dict) -> bool:
        head: dict = _obj(pr.get("head"))
        base: dict = _obj(pr.get("base"))
        h = _obj(head.get("repo")).get("full_name")
        b = _obj(base.get("repo")).get("full_name")
        return bool(h and b and h.lower() != b.lower())

    # --- lecture ------------------------------------------------------------------------------------------
    def current_username(self) -> str:
        if self._me is None:
            resp = self._request("get", "/user")
            resp.raise_for_status()
            login = resp.json().get("login")
            self._me = login if isinstance(login, str) else ""
        return self._me

    def list_open_merge_requests(self, project: str, target_branch: str, author_username: str | None = None) -> list[dict] | None:
        """PR ouvertes vers `target_branch` (lecture seule), celles d'un auteur si précisé ; PR de forks ignorées.
        None : l'API n'a pas répondu — l'appelant ne doit pas conclure « aucune PR » (échec fermé)."""
        try:
            found = self._get_all(f"{self._repo(project)}/pulls", {"state": "open", "base": target_branch})
        except (requests.RequestException, ValueError, GitHubError) as exc:
            logger.warning("[GitHub] Lecture des PR ouvertes impossible sur %s : %s", project, redact_text(str(exc)))
            return None
        result = []
        for pr in found:
            if self._is_fork(pr):
                continue
            if author_username and str((pr.get("user") or {}).get("login", "")).lower() != author_username.lower():
                continue
            result.append(self._as_mr(pr))
        return result

    def branch_head(self, project: str, branch: str) -> tuple[str, str | None]:
        """("present", sha) | ("absent", None) sur 404 | ("unknown", None) si la vérification est impossible."""
        try:
            resp = self._request("get", f"{self._repo(project)}/branches/{quote(branch, safe='')}")
        except (requests.RequestException, GitHubError):
            return ("unknown", None)
        if resp.status_code == 404:
            return ("absent", None)
        if 200 <= resp.status_code < 300:
            try:
                sha = (resp.json().get("commit") or {}).get("sha")
            except (ValueError, AttributeError):
                sha = None
            return ("present", sha if isinstance(sha, str) else None)
        return ("unknown", None)

    def branch_exists(self, project: str, branch: str) -> bool | None:
        state, _sha = self.branch_head(project, branch)
        return {"present": True, "absent": False}.get(state)

    # --- écriture -----------------------------------------------------------------------------------------
    def post_merge_request_note(self, project: str, mr_iid: int, body: str) -> None:
        """Commentaire sur la PR (les PR partagent l'API des commentaires d'issues)."""
        body = redact_text(redact_known(body, {"GITHUB_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] post_merge_request_note(pr=%s#%s): %s", project, mr_iid, body[:200].replace("\n", " "))
            return
        logger.info("[GitHub] Commentaire posté sur la PR %s#%s (%d car.)", project, mr_iid, len(body))
        resp = self._request("post", f"{self._repo(project)}/issues/{int(mr_iid)}/comments", json={"body": body[:65000]})
        resp.raise_for_status()

    def _search_open(self, project: str, source: str, target: str) -> tuple[dict | None, dict | None, bool]:
        """(PR exacte, PR incompatible, recherche_possible) pour la branche source ; PR de forks ignorées."""
        owner = project.split("/")[0]
        try:
            found = self._get_all(f"{self._repo(project)}/pulls", {"state": "open", "head": f"{owner}:{source}"})
        except (requests.RequestException, ValueError, GitHubError) as exc:
            logger.warning("[GitHub] Recherche de la PR existante impossible : %s", redact_text(str(exc)))
            return None, None, False
        exact: dict | None = None
        incompatible: dict | None = None
        for pr in found:
            if self._is_fork(pr):
                continue
            mr = self._as_mr(pr)
            if mr["source_branch"] not in (None, source):
                continue
            if mr["target_branch"] not in (None, target):
                incompatible = incompatible or mr
                continue
            exact = exact or mr
        return exact, incompatible, True

    def _incompatible(self, mr: dict, project: str, source: str, target: str) -> GitHubError:
        detail = redact_text(str(mr.get("web_url") or mr.get("iid") or "?"))
        return GitHubError(
            f"PR existante incompatible sur {project} : {mr.get('source_branch') or '?'} → "
            f"{mr.get('target_branch') or '?'} (attendu : {source} → {target}). "
            f"Aucune nouvelle PR créée ; vérifier la PR existante ({detail}) avant de relancer.")

    def _checked(self, mr: dict) -> dict:
        if not _valid_web_url(mr.get("web_url")):
            raise GitHubError("Lien de PR invalide ou hors de github.com.")
        return mr

    def create_merge_request(self, project: str, source_branch: str, target_branch: str, title: str,
                             description: str, draft: bool) -> dict:
        """Création de PR IDEMPOTENTE : recherche, création, puis réconciliation de tout résultat ambigu
        (422 « existe déjà », 5xx, réponse perdue) avant la moindre nouvelle écriture."""
        secrets = {"GITHUB_TOKEN": self.token}
        title = redact_text(redact_known(title, secrets))
        description = redact_text(redact_known(description, secrets))
        if self.dry_run:
            logger.info("[DRY RUN] create_pull_request(%s: %s → %s) title=%r", project, source_branch, target_branch, title)
            return {"web_url": "(dry-run, aucune PR créée)", "iid": -1}
        op = f"pr:{project}:{source_branch}->{target_branch}"
        logger.info("[GitHub] Création PR sur %s : %s → %s (draft=%s) [op=%s]", project, source_branch, target_branch, draft, op)
        exact, incompatible, _ok = self._search_open(project, source_branch, target_branch)
        if exact is None and incompatible is not None:
            raise self._incompatible(incompatible, project, source_branch, target_branch)
        if exact is not None:
            logger.warning("[GitHub] %s : PR existante réutilisée : %s", op, exact.get("web_url"))
            return self._checked(exact)
        body = {"title": title, "head": source_branch, "base": target_branch, "body": description[:65000], "draft": bool(draft)}
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            response: requests.Response | None = None
            try:
                response = self._request("post", f"{self._repo(project)}/pulls", json=body)
            except requests.RequestException:
                response = None   # résultat ambigu : la PR a pu être créée
            if response is not None and response.status_code in (200, 201):
                try:
                    return self._checked(self._as_mr(response.json()))
                except ValueError:
                    response = None   # 2xx illisible : réconcilier
            elif response is not None and 400 <= response.status_code < 500 and response.status_code not in (409, 422, 429) \
                    and not (response.status_code == 403 and response.headers.get("Retry-After")):
                response.raise_for_status()   # 401/403/404 : permanent, aucun nouvel envoi
            # 409/422 (déjà existante ?), 429/403 limite, 5xx, ambigu : réconcilier AVANT d'écrire à nouveau.
            found, incompatible, search_ok = self._search_open(project, source_branch, target_branch)
            if found is not None:
                logger.warning("[GitHub] %s : PR trouvée par réconciliation : %s", op, found.get("web_url"))
                return self._checked(found)
            if incompatible is not None:
                raise self._incompatible(incompatible, project, source_branch, target_branch)
            if response is not None and response.status_code == 422:
                response.raise_for_status()   # 422 sans PR trouvable : refus explicite (branche identique, aucun commit…)
            if not search_ok or attempt >= _MAX_ATTEMPTS:
                if response is not None:
                    response.raise_for_status()
                raise GitHubError("Création de PR ambiguë et réconciliation impossible : vérifier la PR sur GitHub avant de relancer.")
            _wait(response, attempt, op)
        raise GitHubError("Création de PR en échec.")   # inatteignable, satisfait le typage

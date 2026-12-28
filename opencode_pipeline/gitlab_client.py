"""
Client GitLab minimal pour le pipeline : lecture des issues 'todo', changement de
statut (labels), notes, et création de merge requests.

Équivalent des nodes n8n "Lire les tâches (GitLab)", "Convertir issues → tâches",
"Statut → *", "Poster note *", "Créer la MR".
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import quote

import requests

from opencode_pipeline.operational_limits import setting

from . import statuses
from .git_ops import redact_text
from .gitlab_url import DEFAULT_GITLAB_URL, api_url, normalize_gitlab_url, valid_web_url
from .output_redaction import redact_known
from .retry import backoff_delay, retry, retry_after_seconds

logger = logging.getLogger(__name__)

# Lot 42 : temporisation des reprises après erreur transitoire — progressive
# (backoff exponentiel) avec un peu d'aléa (jitter) pour désynchroniser deux
# workers qui subiraient la même panne, et plafond commun (Retry-After inclus) :
# le pipeline ne doit jamais rester bloqué des minutes sur un appel distant.
_RETRY_BASE_SEC = setting('gitlab_client.retry_base_sec', 2.0)
_RETRY_BACKOFF_FACTOR = setting('gitlab_client.retry_backoff_factor', 2.0)
_RETRY_JITTER = setting('gitlab_client.retry_jitter', 0.25)
_RETRY_AFTER_MAX_SEC = setting('gitlab_client.retry_after_max_sec', 60.0)


class GitLabError(RuntimeError):
    pass


class IssueTextChangedError(GitLabError):
    """Lot 73 : le texte de l'issue (titre/corps) a changé depuis le chargement approuvé.
    L'IA n'est pas lancée : l'approbation de provenance (lot 17) porte sur un texte qui
    n'est plus celui qui serait exécuté."""


def issue_text_fingerprint(issue: Mapping[str, Any]) -> str:
    """Empreinte SHA-256 du texte approuvé d'une issue (titre + corps).

    Lot 73 : le contrôle de provenance (lot 17) juge l'issue lue à l'instant du
    chargement. Cette empreinte lie l'approbation au texte RÉELLEMENT exécuté :
    calculée à la conversion en tâche, revérifiée juste avant le lancement de l'IA
    (set_status_confirmed relit déjà l'issue) — toute édition entre les deux (correction
    d'un utilisateur autorisé, injection) est détectée et refuse l'exécution.
    N'importe quelle partie du corps compte : l'approbation couvre l'issue entière."""
    digest = hashlib.sha256()
    digest.update(str(issue.get("title") or "").encode("utf-8"))
    digest.update(b"\x00")
    digest.update(str(issue.get("description") or "").encode("utf-8"))
    return digest.hexdigest()


def is_transient_http_error(exc: Exception) -> bool:
    """Vaut la peine d'être retentée : réseau, timeout, 429 ou 5xx. Jamais une autre 4xx
    (401, 403, 404, 422... échoueront pareil à chaque tentative)."""
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        return status is not None and (status == 429 or status >= 500)
    return isinstance(exc, (requests.Timeout, requests.ConnectionError))


def is_safe_to_resend(exc: Exception) -> bool:
    """Pour un POST non idempotent (note) : on ne renvoie que si GitLab n'a certainement
    pas traité la requête — connexion jamais établie, ou 429. Un timeout de lecture ou une
    5xx peuvent survenir APRÈS la création : renvoyer ferait un doublon."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code == 429
    return False


def error_kind(exc: Exception) -> str:
    """Lot 42 (point 4) : classe une erreur d'appel GitLab entre quatre familles —

    - ``auth`` : 401/403 — une simple répétition ne corrigera jamais un jeton
      expiré ou des droits insuffisants : ne JAMAIS retenter,
    - ``rate_limited`` : 429 — retenter après la temporisation demandée par le
      serveur (Retry-After),
    - ``transient`` : réseau, timeout, 5xx — retenter avec temporisation
      progressive, en réconciliant d'abord si l'opération n'est pas idempotente,
    - ``conflict`` : 409 — un objet équivalent existe déjà côté GitLab : le
      rechercher et le réutiliser plutôt que de réécrire,
    - ``permanent`` : autre 4xx (404, 422...) — échouera pareil à chaque
      tentative : échec immédiat."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        if status in (401, 403):
            return "auth"
        if status == 429:
            return "rate_limited"
        if status == 409:
            return "conflict"
        if status >= 500:
            return "transient"
        return "permanent"
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return "transient"
    return "permanent"


def _wait_before_retry(exc: Exception, attempt: int, op: str) -> float:
    """Attente avant un nouvel essai : Retry-After du serveur s'il en demande un
    (429), sinon temporisation progressive + jitter. Retourne la durée attendue."""
    asked = retry_after_seconds(exc)
    if asked is not None:
        delay = min(asked, _RETRY_AFTER_MAX_SEC)
        logger.warning(
            "[GitLab] %s : HTTP 429 — temporisation demandée par le serveur "
            "(Retry-After %.1fs, plafond %.0fs)", op, asked, _RETRY_AFTER_MAX_SEC,
        )
    else:
        delay = backoff_delay(attempt, _RETRY_BASE_SEC, _RETRY_BACKOFF_FACTOR, _RETRY_JITTER,
                              cap=_RETRY_AFTER_MAX_SEC)
        logger.warning("[GitLab] %s : erreur transitoire (tentative %d) — nouvel essai dans %.1fs",
                       op, attempt, delay)
    time.sleep(delay)
    return delay


def _wait_before_retry_from_status(response: requests.Response, attempt: int, op: str) -> float:
    """Variante pour une réponse 429/5xx reçue SANS exception : même temporisation
    que _wait_before_retry, lue sur la réponse elle-même."""
    holder = _ResponseHolder(response)
    return _wait_before_retry(holder, attempt, op)  # type: ignore[arg-type]


class _ResponseHolder:
    """Adapte une réponse HTTP au contrat de retry_after_seconds (attribut .response)."""

    def __init__(self, response: requests.Response) -> None:
        self.response = response


# Lot 42 : borne d'envois d'un POST non idempotent (création de MR). Chaque
# nouvel envoi n'a lieu qu'après une preuve (requête non traitée, recherche
# d'absence) — la borne évite toute boucle infinie si le serveur déraille.
_MR_MAX_ATTEMPTS = setting('gitlab_client.mr_max_attempts', 3)


class GitLabClient:
    def __init__(self, token: str, timeout: int = 30, dry_run: bool = False, *, base_url: str = DEFAULT_GITLAB_URL) -> None:
        self.token = token
        self.base_url = normalize_gitlab_url(base_url)
        self.api_url = api_url(self.base_url)
        self.timeout = timeout
        self.dry_run = dry_run
        self.session = requests.Session()
        self.session.headers.update({"PRIVATE-TOKEN": token})
        self._me: str | None = None

    def _request(self, method: str, url: str, **kwargs: object) -> requests.Response:
        kwargs["allow_redirects"] = False
        response: requests.Response = getattr(self.session, method)(url, **kwargs)
        if 300 <= response.status_code < 400:
            raise GitLabError("Redirection GitLab refusée : corriger GITLAB_URL ; aucun token transmis à la destination.")
        return response

    def _get(self, url: str, **kwargs: object) -> requests.Response:
        return self._request("get", url, **kwargs)

    def _put(self, url: str, **kwargs: object) -> requests.Response:
        return self._request("put", url, **kwargs)

    def _post(self, url: str, **kwargs: object) -> requests.Response:
        return self._request("post", url, **kwargs)

    def _checked_mr(self, mr: dict) -> dict:
        if not valid_web_url(mr.get("web_url"), self.base_url):
            raise GitLabError("Lien MR invalide ou hors de l'instance GitLab configurée.")
        return mr

    def _project_url(self, project: str, suffix: str = "") -> str:
        return f"{self.api_url}/projects/{quote(project, safe='')}{suffix}"

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_todo_issues(self, project: str) -> list[dict]:
        logger.info("[GitLab] Lecture des issues %s sur %s", statuses.TODO, project)
        url = self._project_url(project, "/issues")
        params: dict[str, str | int] = {"state": "opened", "labels": statuses.TODO, "per_page": 100}
        issues = self._get_all(url, params)
        logger.info(
            "[GitLab] %d issue(s) %s trouvée(s) : %s",
            len(issues), statuses.TODO, [i.get("iid") for i in issues],
        )
        return issues

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_issues_by_label(self, project: str, label: str, updated_before: str | None = None) -> list[dict]:
        """Issues ouvertes portant `label`. `updated_before` (ISO 8601, ex.
        "2026-10-04T10:00:00Z") ne garde que celles non modifiées depuis : sert à
        repérer les issues restées bloquées en status::in_progress."""
        url = self._project_url(project, "/issues")
        params: dict[str, str | int] = {"state": "opened", "labels": label, "per_page": 100}
        if updated_before:
            params["updated_before"] = updated_before
        issues = self._get_all(url, params)
        logger.info("[GitLab] %d issue(s) %s trouvée(s) sur %s", len(issues), label, project)
        return issues

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def search_pa_issues(self, project: str, stable_id: str) -> list[dict]:
        """V2-L12: bounded search including closed issues; caller verifies identity."""
        if not re.fullmatch(r"ISS-[0-9]{3,6}", stable_id):
            raise ValueError("Identifiant de dépendance PA invalide")
        return self._get_all(self._project_url(project, "/issues"),
                             {"search": stable_id, "state": "all", "scope": "all"}, max_pages=4)

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_issue_notes(self, project: str, iid: int) -> list[dict]:
        """Read all notes, including admission notifications, without mutation."""
        return self._get_all(self._project_url(project, f"/issues/{iid}/notes"))

    def list_open_merge_requests(
        self, project: str, target_branch: str, author_username: str | None = None,
    ) -> list[dict] | None:
        """Lot 122 : MR ouvertes vers `target_branch` (lecture seule), éventuellement celles d'un auteur. Les MR
        venues d'un fork sont ignorées (même règle que la recherche de MR existante). None : l'API n'a pas
        répondu — l'appelant ne doit pas conclure « aucune MR » (échec fermé)."""
        params: dict[str, str | int] = {"state": "opened", "target_branch": target_branch, "per_page": 100}
        if author_username:
            params["author_username"] = author_username
        try:
            found = self._get_all(self._project_url(project, "/merge_requests"), params=params)
        except (requests.RequestException, ValueError, GitLabError) as exc:
            logger.warning("[GitLab] Lecture des MR ouvertes impossible sur %s : %s", project, redact_text(str(exc)))
            return None
        if not isinstance(found, list):
            return None
        result: list[dict] = []
        for mr in found:
            if not isinstance(mr, dict):
                continue
            src_pid, tgt_pid = mr.get("source_project_id"), mr.get("target_project_id")
            if isinstance(src_pid, int) and isinstance(tgt_pid, int) and src_pid != tgt_pid:
                continue
            result.append(mr)
        return result

    def get_issue(self, project: str, iid: int) -> dict | None:
        """Récupère une issue précise quel que soit son statut, pour diagnostiquer
        pourquoi elle n'est pas dans list_todo_issues (n'existe pas / mauvais
        statut / état fermé). Ne fait PAS partie du flux normal du pipeline,
        seulement du mode ciblé (--issue N) pour un message d'erreur clair.
        Retourne None si l'issue n'existe pas (404)."""
        url = self._project_url(project, f"/issues/{iid}")
        try:
            resp = self._get(url, timeout=self.timeout)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return cast("dict", resp.json())
        except requests.RequestException as exc:
            logger.warning("[GitLab] Impossible de vérifier l'issue #%s : %s", iid, exc)
            return None

    def _get_all(self, url: str, params: dict[str, str | int] | None = None, max_pages: int = setting("gitlab_client.max_pages", 20)) -> list[dict]:
        out: list[dict] = []
        page = 1
        while page:
            if page > max_pages:
                raise GitLabError(f"pagination trop longue (plus de {max_pages} pages) : {url}")
            resp = self._get(url, params={**(params or {}), "per_page": 100, "page": page},
                                    timeout=self.timeout)
            resp.raise_for_status()
            out.extend(cast("list[dict]", resp.json()))
            nxt = str(resp.headers.get("X-Next-Page") or "").strip()
            if nxt and (not nxt.isdigit() or int(nxt) <= page):
                raise GitLabError(f"pagination invalide : X-Next-Page={nxt!r}")
            page = int(nxt) if nxt else 0
        return out

    def branch_head(self, project: str, branch: str) -> tuple[str, str | None]:
        """Lot 42 : état de la branche sur le remote, avec le SHA de son commit —

        - ("present", sha) : la branche existe ; ``sha`` est l'identifiant du
          commit de tête (None si la réponse n'a pas pu être lue),
        - ("absent", None) : GitLab répond 404 — la branche n'existe pas,
        - ("unknown", None) : la vérification est impossible (réseau, erreur
          API, redirection) — toute décision de reprise reste indécise.

        Lecture seule : utilisable en dry-run comme pendant la réconciliation
        d'un push dont la réponse locale a été perdue."""
        url = self._project_url(project, f"/repository/branches/{quote(branch, safe='')}")
        try:
            resp = self._get(url, timeout=self.timeout)
        except (requests.RequestException, GitLabError):
            return ("unknown", None)
        if resp.status_code == 404:
            return ("absent", None)
        if 200 <= resp.status_code < 300:
            sha: str | None = None
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                commit = payload.get("commit")
                if isinstance(commit, dict) and isinstance(commit.get("id"), str):
                    sha = commit["id"]
            return ("present", sha)
        return ("unknown", None)

    def branch_exists(self, project: str, branch: str) -> bool | None:
        """Lot 41 : True si la branche existe sur le remote, False si GitLab répond
        404, None si la vérification est impossible (réseau, erreur API, redirection).
        Lecture seule : utilisable en dry-run comme pendant la récupération d'un run
        interrompu (réconciliation d'un push dont la réponse locale a été perdue)."""
        state, _sha = self.branch_head(project, branch)
        return {"present": True, "absent": False}.get(state)

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_label_events(self, project: str, iid: int) -> list[dict]:
        """Lot 17 : historique des labels de l'issue (qui a posé status::todo)."""
        return self._get_all(self._project_url(project, f"/issues/{iid}/resource_label_events"))

    @retry(max_tries=3, wait_seconds=2, retry_on=is_transient_http_error)
    def list_system_notes(self, project: str, iid: int) -> list[dict]:
        """Lot 17 : notes système (« changed the description », « changed title »...)."""
        notes = self._get_all(self._project_url(project, f"/issues/{iid}/notes"),
                              {"sort": "asc", "order_by": "created_at"})
        return [n for n in notes if n.get("system")]

    def current_username(self) -> str:
        """Compte du token (ses propres changements de labels sont de confiance). Mis en cache."""
        if self._me is None:
            resp = self._get(f"{self.api_url}/user", timeout=self.timeout)
            resp.raise_for_status()
            self._me = str(cast("dict", resp.json()).get("username") or "")
        return self._me

    @retry(max_tries=3, wait_seconds=_RETRY_BASE_SEC, retry_on=is_transient_http_error,
           backoff_factor=_RETRY_BACKOFF_FACTOR, jitter=_RETRY_JITTER, retry_after=True,
           retry_after_max=_RETRY_AFTER_MAX_SEC)
    def set_status(self, project: str, iid: int, add_label: str, remove_labels: list[str]) -> None:
        if self.dry_run:
            logger.info("[DRY RUN] set_status(issue=%s, +%s, -%s)", iid, add_label, remove_labels)
            return
        logger.info("[GitLab] Statut issue #%s → +%s -%s", iid, add_label, remove_labels)
        url = self._project_url(project, f"/issues/{iid}")
        body = {"add_labels": add_label, "remove_labels": ",".join(remove_labels)}
        resp = self._put(url, json=body, timeout=self.timeout)
        resp.raise_for_status()
        logger.debug("[GitLab] Statut issue #%s mis à jour (HTTP %s)", iid, resp.status_code)

    def set_status_confirmed(
        self, project: str, iid: int, add_label: str, remove_labels: list[str],
        expected_text_fingerprint: str | None = None,
    ) -> None:
        """Transition critique : confirmer les labels ET l'état ouvert par une lecture.

        Ce PUT/GET n'est PAS une réservation atomique entre plusieurs installations.
        Le verrou partagé du déploiement reste obligatoire.

        Lot 73 : `expected_text_fingerprint` (empreinte issue_to_task) — si le texte
        relu diffère de l'empreinte approuvée, lève IssueTextChangedError APRÈS la
        transition de labels (l'appelant remet la tâche en status::todo : la version
        corrigée sera exécutée au prochain run)."""
        self.set_status(project, iid, add_label, remove_labels)
        if self.dry_run:
            return  # aucun statut distant n'est modifié en dry-run
        response = self._get(self._project_url(project, f"/issues/{iid}"), timeout=self.timeout)
        response.raise_for_status()
        issue = response.json()
        if not isinstance(issue, dict):
            raise GitLabError("Confirmation de statut : réponse GitLab invalide")
        if expected_text_fingerprint is not None and issue_text_fingerprint(issue) != expected_text_fingerprint:
            raise IssueTextChangedError(
                f"Texte de l'issue #{iid} modifié depuis le chargement approuvé (empreinte "
                "différente) : l'approbation de provenance ne couvre pas ce texte. IA non lancée."
            )
        labels = issue.get("labels")
        if (issue.get("state") != "opened" or not isinstance(labels, list)
                or add_label not in labels or any(label in labels for label in remove_labels if label != add_label)):
            raise GitLabError(f"Statut {add_label} non confirmé sur l'issue #{iid}")

    @retry(max_tries=3, wait_seconds=_RETRY_BASE_SEC, retry_on=is_safe_to_resend,
           backoff_factor=_RETRY_BACKOFF_FACTOR, jitter=_RETRY_JITTER, retry_after=True,
           retry_after_max=_RETRY_AFTER_MAX_SEC)
    def post_note(self, project: str, iid: int, body: str) -> None:
        body = statuses.localize(body)
        body = redact_text(redact_known(body, {"GITLAB_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] post_note(issue=%s): %s", iid, body[:200].replace("\n", " "))
            return
        logger.info("[GitLab] Note postée sur issue #%s (%d car.)", iid, len(body))
        url = self._project_url(project, f"/issues/{iid}/notes")
        resp = self._post(url, json={"body": redact_text(body)}, timeout=self.timeout)
        resp.raise_for_status()

    @retry(max_tries=3, wait_seconds=_RETRY_BASE_SEC, retry_on=is_safe_to_resend,
           backoff_factor=_RETRY_BACKOFF_FACTOR, jitter=_RETRY_JITTER, retry_after=True,
           retry_after_max=_RETRY_AFTER_MAX_SEC)
    def post_merge_request_note(self, project: str, mr_iid: int, body: str) -> None:
        """Note de DISCUSSION sur une merge request (et non sur une issue) — lot 33.

        Les conclusions de relecture et de revue de sécurité portent sur le diff :
        elles doivent être visibles du relecteur, au moment où il décide du merge.
        Même discipline que post_note : redaction, dry-run, retries limités aux cas
        où GitLab n'a certainement pas traité la requête (pas de doublon)."""
        body = redact_text(redact_known(statuses.localize(body), {"GITLAB_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] post_merge_request_note(mr=%s!%s): %s", project, mr_iid, body[:200].replace("\n", " "))
            return
        logger.info("[GitLab] Note postée sur MR %s!%s (%d car.)", project, mr_iid, len(body))
        url = self._project_url(project, f"/merge_requests/{mr_iid}/notes")
        resp = self._post(url, json={"body": redact_text(body)}, timeout=self.timeout)
        resp.raise_for_status()


    @retry(max_tries=3, wait_seconds=_RETRY_BASE_SEC, retry_on=is_safe_to_resend,
           backoff_factor=_RETRY_BACKOFF_FACTOR, jitter=_RETRY_JITTER, retry_after=True,
           retry_after_max=_RETRY_AFTER_MAX_SEC)
    def upload_png(self, project: str, filename: str, data: bytes) -> str:
        """Téléversement borné ; aucune redirection et aucun chemin de fichier local."""
        if self.dry_run:
            return ""
        if (not re.fullmatch(r"e2e-issue-[1-9][0-9]*-[1-3]\.png", filename)
                or not isinstance(data, bytes) or not 0 < len(data) <= 2 * 1024 * 1024
                or not data.startswith(b"\x89PNG\r\n\x1a\n")):
            raise GitLabError("capture PNG invalide")
        resp = self._post(
            self._project_url(project, "/uploads"),
            files={"file": (filename, data, "image/png")},
            timeout=self.timeout, allow_redirects=False,
        )
        if not 200 <= resp.status_code < 300:
            resp.raise_for_status()
            raise GitLabError("redirection de téléversement refusée")
        payload = resp.json()
        url = payload.get("url") if isinstance(payload, dict) else None
        if (not isinstance(url, str)
                or not re.fullmatch(r"/uploads/[a-fA-F0-9]{32}/" + re.escape(filename), url)):
            raise GitLabError("URL de téléversement GitLab inattendue")
        # Ignorer markdown/full_path issus de la réponse ; seul ce chemin relatif est autorisé.
        return url

    def create_merge_request(
        self,
        project: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        draft: bool,
    ) -> dict:
        """Lot 42 : création de MR IDEMPOTENTE — une reprise ne crée jamais une
        deuxième MR pour une création qui a déjà réussi.

        Stratégie (chaque écriture est précédée d'une lecture, chaque résultat
        ambigu est réconcilié AVANT toute nouvelle écriture) :
        1. recherche en lecture seule d'une MR ouverte de cette branche source :
           réutilisée si compatible, refusée avec un message explicite si elle
           pointe vers une autre branche cible ;
        2. POST de création ;
        3. 409 : une MR équivalente existe — elle est recherchée, vérifiée puis
           réutilisée ;
        4. 429 : temporisation demandée par le serveur (Retry-After), puis un
           seul nouvel envoi — la requête n'a pas été traitée ;
        5. résultat ambigu (timeout de lecture, connexion coupée, 5xx, réponse
           2xx illisible) : réconcilier d'abord. MR trouvée → réutilisée ;
           recherche possible mais MR prouvée absente → nouvel envoi ; recherche
           impossible → échec, JAMAIS de réécriture à l'aveugle ;
        6. 401/403 et autres 4xx : erreur authentifiée/permanente — échec
           immédiat, aucune répétition.
        """
        title = redact_text(redact_known(title, {"GITLAB_TOKEN": self.token}))
        description = redact_text(redact_known(description, {"GITLAB_TOKEN": self.token}))
        if self.dry_run:
            logger.info("[DRY RUN] create_merge_request(%s: %s → %s) title=%r", project, source_branch, target_branch, title)
            return {"web_url": "(dry-run, aucune MR créée)", "iid": -1}
        op = f"mr:{project}:{source_branch}->{target_branch}"
        logger.info("[GitLab] Création MR sur %s : %s → %s (draft=%s) [op=%s]",
                    project, source_branch, target_branch, draft, op)
        # Point 2 : rechercher l'objet distant AVANT toute écriture.
        exact, incompatible, _ok = self._search_open_merge_request(project, source_branch, target_branch)
        if exact is None and incompatible is not None:
            raise self._incompatible_mr_error(incompatible, project, source_branch, target_branch)
        if exact is not None:
            return self._reuse_existing_mr(exact, op, reason="déjà ouverte avant la création")
        url = self._project_url(project, "/merge_requests")
        body = {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "title": title,
            "description": description,
            "remove_source_branch": True,
            "draft": draft,
        }
        attempts = 0
        while True:
            attempts += 1
            try:
                resp = self._post(url, json=body, timeout=self.timeout)
            except requests.RequestException as exc:
                kind = error_kind(exc)
                if kind not in ("transient", "rate_limited"):
                    # 401/403 et autres erreurs non récupérables : pas de boucle infinie.
                    logger.error("[GitLab] %s : erreur %s non récupérable — aucune répétition", op, kind)
                    raise
                if is_safe_to_resend(exc):
                    # Connexion jamais établie (ou 429) : GitLab n'a rien traité,
                    # un nouvel envoi ne peut pas créer de doublon.
                    if attempts >= _MR_MAX_ATTEMPTS:
                        raise
                    _wait_before_retry(exc, attempts, op)
                    continue
                # Résultat AMBIGU (timeout de lecture, connexion coupée en cours) :
                # la création a pu aboutir côté GitLab → réconcilier avant d'écrire.
                found, incompatible_amb, search_ok = self._search_open_merge_request(
                    project, source_branch, target_branch)
                if found is None and incompatible_amb is not None:
                    # Lot 83 (B904) : chaînage explicite — la cause réseau d'origine
                    # reste lisible dans la pile (le verdict « incompatible » est
                    # posé PENDANT la gestion d'une RequestException réelle).
                    raise self._incompatible_mr_error(incompatible_amb, project, source_branch, target_branch) from exc
                if found is not None:
                    return self._reuse_existing_mr(
                        found, op, reason="créée par une tentative dont la réponse a été perdue")
                if not search_ok:
                    logger.error(
                        "[GitLab] %s : résultat ambigu (réponse perdue) et réconciliation impossible "
                        "— aucune nouvelle écriture, décision laissée à l'opérateur", op)
                    raise
                logger.warning(
                    "[GitLab] %s : résultat ambigu mais recherche prouvant l'absence de MR — "
                    "nouvel envoi (%d/%d)", op, attempts, _MR_MAX_ATTEMPTS)
                if attempts >= _MR_MAX_ATTEMPTS:
                    raise
                _wait_before_retry(exc, attempts, op)
                continue
            if resp.status_code == 409:
                # Une MR est déjà ouverte pour cette branche : run rejoué sur une branche
                # réutilisée, ou 2e tentative après un timeout alors que la 1re avait abouti.
                found, incompatible_409, _ok = self._search_open_merge_request(
                    project, source_branch, target_branch)
                if found is not None:
                    return self._reuse_existing_mr(found, op, reason="MR déjà ouverte (409)")
                if incompatible_409 is not None:
                    raise self._incompatible_mr_error(incompatible_409, project, source_branch, target_branch)
                resp.raise_for_status()  # 409 sans MR trouvable : échec explicite
            if resp.status_code == 429:
                # Le serveur demande d'attendre : la requête n'a PAS été traitée.
                if attempts >= _MR_MAX_ATTEMPTS:
                    resp.raise_for_status()
                _wait_before_retry_from_status(resp, attempts, op)
                continue
            if resp.status_code >= 500:
                # Ambigu : la création a pu aboutir avant l'erreur → réconcilier d'abord.
                found, incompatible_5xx, search_ok = self._search_open_merge_request(
                    project, source_branch, target_branch)
                if found is not None:
                    return self._reuse_existing_mr(found, op, reason="MR créée avant une erreur 5xx")
                if incompatible_5xx is not None:
                    raise self._incompatible_mr_error(incompatible_5xx, project, source_branch, target_branch)
                if not search_ok or attempts >= _MR_MAX_ATTEMPTS:
                    resp.raise_for_status()
                _wait_before_retry_from_status(resp, attempts, op)
                continue
            resp.raise_for_status()  # autres 4xx : permanents (401/403/404/422), échec immédiat
            try:
                payload = resp.json()
            except ValueError as exc:
                # Réponse 2xx incomplète/illisible : la création a probablement eu
                # lieu → réconcilier au lieu de déclarer un échec trompeur.
                found, incompatible_bad, _ok = self._search_open_merge_request(
                    project, source_branch, target_branch)
                if found is not None:
                    return self._reuse_existing_mr(
                        found, op, reason="réponse illisible, MR trouvée par réconciliation")
                # Lot 83 (B904) : la ValueError d'origine (JSON illisible) reste
                # chaînée aux deux échecs posés pendant sa gestion.
                if incompatible_bad is not None:
                    raise self._incompatible_mr_error(incompatible_bad, project, source_branch, target_branch) from exc
                raise GitLabError(
                    "Réponse GitLab illisible après création de MR et réconciliation sans résultat : "
                    "vérifier la MR sur GitLab avant de relancer") from exc
            mr = self._checked_mr(cast("dict", payload))
            logger.info("[GitLab] MR créée : %s [op=%s]", mr.get("web_url"), op)
            return mr

    def _reuse_existing_mr(self, mr: dict, op: str, *, reason: str) -> dict:
        mr = self._checked_mr(mr)
        logger.warning("[GitLab] %s : MR existante réutilisée (%s) : %s", op, reason, mr.get("web_url"))
        return mr

    def _incompatible_mr_error(self, mr: dict, project: str, source_branch: str, target_branch: str) -> GitLabError:
        """Lot 42 (point 8) : une MR trouvée pour cette branche source ne cible PAS
        la branche attendue — ne pas la réutiliser, ne pas en créer une autre en
        silence : échec explicite pour un humain."""
        detail = redact_text(str(mr.get("web_url") or mr.get("iid") or "?"))
        return GitLabError(
            f"MR existante incompatible sur {project} : {mr.get('source_branch') or '?'} → "
            f"{mr.get('target_branch') or '?'} (attendu : {source_branch} → {target_branch}). "
            f"Aucune nouvelle MR créée ; vérifier la MR existante ({detail}) avant de relancer."
        )

    def _search_open_merge_request(
        self, project: str, source_branch: str, target_branch: str,
    ) -> tuple[dict | None, dict | None, bool]:
        """Recherche EN LECTURE SEULE des MR ouvertes de cette branche source.

        Retourne (mr_exacte, mr_incompatible, recherche_possible) :
        - mr_exacte : MR ouverte de cette source vers cette cible (ou dont les
          champs ne permettent pas de conclure — doubles de test anciens) :
          réutilisable après vérification ;
        - mr_incompatible : première MR ouverte de cette source vers UNE AUTRE
          cible — incompatible avec la tâche, réutilisation refusée ;
        - recherche_possible False : l'API n'a pas répondu — la réconciliation
          est indécise, aucune écriture ne doit suivre.

        Lot 75 : (a) la recherche lit TOUTES les pages de résultats (helper
        `_get_all`, borné, comme la lecture des issues) — la première page
        seule pouvait masquer la MR du pipeline sous un lot de MR plus
        récentes et provoquer une recréation ; un échec de pagination reste
        un échec fermé (recherche_possible=False). (b) une MR venue d'un
        FORK (`source_project_id` différent de `target_project_id`) n'est
        NI réutilisée NI bloquante : ses branches s'appellent comme les
        nôtres mais ses commits ne le sont pas — elle est ignorée ; champs
        absents (doubles de test anciens) : comportement antérieur."""
        try:
            found = self._get_all(
                self._project_url(project, "/merge_requests"),
                params={"state": "opened", "source_branch": source_branch},
            )
        except (requests.RequestException, ValueError, GitLabError) as exc:
            logger.warning("[GitLab] Recherche de la MR existante impossible : %s", redact_text(str(exc)))
            return None, None, False
        if not isinstance(found, list):
            return None, None, False
        exact: dict | None = None
        incompatible: dict | None = None
        for candidate in found:
            if not isinstance(candidate, dict):
                continue
            src_pid = candidate.get("source_project_id")
            tgt_pid = candidate.get("target_project_id")
            if (isinstance(src_pid, int) and isinstance(tgt_pid, int) and src_pid != tgt_pid):
                # Lot 75 : MR d'un fork (mêmes noms de branches possibles) — ses
                # commits ne sont pas ceux du pipeline : ni réutilisation, ni
                # refus d'incompatibilité, on cherche NOTRE MR.
                logger.info(
                    "[GitLab] MR #%s ignorée : elle vient d'un fork (projet source %s, cible %s) "
                    "— pas une MR du pipeline",
                    candidate.get("iid"), src_pid, tgt_pid,
                )
                continue
            src = candidate.get("source_branch")
            tgt = candidate.get("target_branch")
            if src is not None and src != source_branch:
                continue  # réponse hors filtre : ignorée (vérification du contenu de la réponse)
            if tgt is not None and tgt != target_branch:
                if incompatible is None:
                    incompatible = candidate
                continue
            if exact is None and candidate.get("state") in (None, "opened"):
                exact = candidate
        return exact, incompatible, True


# Une section s'arrête uniquement au prochain titre CONNU (Description/Prompt),
# pas à n'importe quel "## ..." : un prompt qui contient lui-même des titres
# markdown ("## Contraintes", "## Tests"...) ne doit pas être tronqué en silence.
# Section des critères d'acceptation : « ## Critères d'acceptation » (ou « Acceptance criteria »), à côté de
# Description et Prompt. Motif (pas un nom fixe) : apostrophe droite ou typographique, accent facultatif.
ACCEPTANCE_SECTION = r"Crit[èe]res\s+d['\u2019]acceptation|Acceptance\s+criteria"
_KNOWN_SECTIONS = ("Description", "Prompt", "(?:" + ACCEPTANCE_SECTION + ")")
_SECTION_RE = (
    "##\\s*{name}\\s*\\n([\\s\\S]*?)"
    "(?=\\n##\\s+(?:" + "|".join(_KNOWN_SECTIONS) + ")\\s*(?:\\n|$)|$)"
)


def _extract_section_pattern(body: str, name_pattern: str) -> str:
    match = re.search(_SECTION_RE.format(name=f"(?:{name_pattern})"), body, re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _extract_section(body: str, name: str) -> str:
    return _extract_section_pattern(body, re.escape(name))


_CRITERION_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)]|#)\s+(?:\[[ xX]?\]\s*)?(.*\S)\s*$")
_MAX_CRITERIA = setting('gitlab_client.max_criteria', 20)
_MAX_CRITERION_CHARS = setting('gitlab_client.max_criterion_chars', 500)


def extract_acceptance_criteria(body: str) -> list[str]:
    """Critères d'acceptation d'une issue : une puce, un numéro ou une case à cocher par critère (« - [ ] … »).
    Sans puces, chaque ligne non vide en est un. Au plus 20 critères de 500 caractères (le reste est coupé)."""
    section = _extract_section_pattern(body or "", ACCEPTANCE_SECTION)
    criteria: list[str] = []
    for line in section.splitlines():
        if not line.strip():
            continue
        match = _CRITERION_LINE_RE.match(line)
        text = match.group(1) if match else line.strip()
        if match is None and criteria and line[:1] in " \t":
            criteria[-1] = (criteria[-1] + " " + text)[:_MAX_CRITERION_CHARS]   # ligne de continuation indentée
            continue
        criteria.append(text[:_MAX_CRITERION_CHARS])
    return criteria[:_MAX_CRITERIA]


# Branche de départ (optionnelle) : une ligne « Branche de départ : feat_xxx » (ou « start_branch: feat_xxx »)
# placée HORS des sections Description/Prompt. Le travail repart de cette branche du remote (déjà poussée par un
# run précédent) au lieu de la branche principale. Valeur validée plus loin (pipeline._start_branch_problem).
_START_BRANCH_RE = re.compile(r"^[ \t]*(?:branche de d[ée]part|start_branch)[ \t]*:[ \t]*(\S+)[ \t]*$",
                              re.IGNORECASE | re.MULTILINE)


def extract_start_branch(body: str) -> str:
    """Valeur de la ligne « Branche de départ : … » du corps d'une issue, ou ''."""
    match = _START_BRANCH_RE.search(body or "")
    return match.group(1) if match else ""


def issue_to_task(issue: dict) -> dict | None:
    """Convertit une issue GitLab brute en tâche exploitable par le pipeline.

    Retourne None si l'issue n'a pas (ou plus) le label « todo » (STATUS_LABEL_TODO).
    """
    labels = issue.get("labels") or []
    if statuses.TODO not in labels:
        logger.debug("[GitLab] Issue #%s ignorée (pas %s, labels=%s)", issue.get("iid"), statuses.TODO, labels)
        return None

    repos = [label[len("repo::"):] for label in labels if label.startswith("repo::")]
    body = issue.get("description") or ""

    # Description et Prompt sont deux sections indépendantes du corps de l'issue
    # ("## Description" / "## Prompt"). Repli sur titre + corps entier si l'issue
    # n'utilise pas ce format structuré (compatibilité avec les anciennes tâches).
    description = _extract_section(body, "Description") or issue.get("title", "")
    prompt = _extract_section(body, "Prompt") or body

    milestone = issue.get("milestone")
    groupe = milestone["title"] if milestone else ""
    author_obj = issue.get("author") or {}
    author = (issue.get("author") or {}).get("username") or ""

    logger.debug(
        "[GitLab] Issue #%s convertie : repos=%s, groupe=%r, description=%r",
        issue.get("iid"), repos, groupe, description[:100],
    )

    return {
        "row_number": issue["iid"],
        "Repo": ",".join(repos),
        "Groupe": groupe,
        "Description": description,
        "Prompt": prompt,
        "Author": author,
        # Lot 73 : empreinte du texte approuvé — revérifiée juste avant l'IA
        # (set_status_confirmed) pour que l'approbation porte sur le texte réellement
        # exécuté, pas sur celui chargé quelques minutes plus tôt.
        "TextFingerprint": issue_text_fingerprint(issue),
        **({"StartBranch": extract_start_branch(body)} if extract_start_branch(body) else {}),
        **({"Criteres": extract_acceptance_criteria(body)} if extract_acceptance_criteria(body) else {}),
        **({"Design": True} if os.environ.get("DESIGN_REVIEW_LABEL", "design::required").strip() in labels else {}),
        **({"AuthorId": author_obj["id"]} if author_obj.get("id") is not None else {}),
        **({"AuthorState": author_obj["state"]} if author_obj.get("state") else {}),
    }

"""Lot 42 — opérations GitLab idempotentes et réconciliation distante.

Chaque opération distante possède une stratégie de réconciliation documentée et
testée ; une reprise ne crée jamais une deuxième MR pour une opération déjà
réussie ; les erreurs non récupérables ne déclenchent aucune boucle.

TOUS les tests utilisent des doubles déterministes (sessions monkeypatchées,
registres en mémoire, dépôts git locaux + remote bare) : AUCUN test ne contacte
un projet GitLab réel — la configuration d'un GitLab de test explicite n'existe
pas et n'est pas nécessaire.

Scénarios obligatoires de la consigne (numérotés) et leurs tests :
 1. push réussi avec réponse perdue ............ test_push_lost_response_confirmed_by_reconciliation
 2. MR créée avec réponse perdue ............... test_mr_created_with_lost_response_is_reused
 3. MR existante sur la bonne branche .......... test_existing_mr_on_the_right_branch_is_reused_before_creating
 4. MR existante incompatible avec la tâche .... test_existing_mr_incompatible_with_the_task_is_refused
 5. 429 + temporisation demandée ............... test_mr_429_respects_retry_after_then_reposts
                                                 test_retry_after_header_is_respected (labels)
 6. 500 transitoire ............................ test_transient_500_reconciles_then_reposts_when_absent
 7. 401/403 non récupérable .................... test_auth_errors_fail_immediately_without_retry
 8. conflit de branche ......................... test_push_conflict_is_not_retried
 9. deux workers sur la même issue ............. test_two_workers_on_the_same_issue_reuse_one_mr
10. notification à réponse perdue .............. test_telegram_lost_response_is_not_resent
                                                 test_telegram_connect_timeout_is_resent_once_safely
                                                 test_telegram_429_respects_retry_after
11. réconciliation API momentanément indispo .. test_reconciliation_impossible_means_no_new_write
                                                 test_mr_ambiguous_with_api_down_no_blind_post
"""
from __future__ import annotations

import subprocess
from contextlib import ExitStack
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from opencode_pipeline import git_ops
from opencode_pipeline.git_ops import CmdResult, classify_push_failure, commit_and_push
from opencode_pipeline.gitlab_client import GitLabClient, GitLabError, error_kind
from opencode_pipeline.opencode_runner import resume_branch_name
from opencode_pipeline.pipeline import AutocorrectOutcome, _test_commit_push
from opencode_pipeline.retry import backoff_delay, retry_after_seconds
from opencode_pipeline.telegram_client import TelegramClient, telegram_retry_after

# ---------------------------------------------------------------------------
# Outils : doubles déterministes + neutralisation des attentes
# ---------------------------------------------------------------------------

def _no_sleep(monkeypatch):
    """Aucune attente réelle, mais les DURÉES restent calculées : les tests qui
    vérifient la temporisation utilisent _capture_sleep."""
    monkeypatch.setattr("time.sleep", lambda s: None)


def _capture_sleep(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", slept.append)
    return slept


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None, bad_json=False):
        self.status_code = status_code
        self.headers = headers or {}
        self.ok = 200 <= status_code < 300
        self._json = json_data if json_data is not None else {}
        self._bad_json = bad_json
        self.text = text or str(self._json)

    def json(self):
        if self._bad_json:
            raise ValueError("réponse tronquée")
        return self._json

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def _answers(monkeypatch, client, method, *answers):
    calls = []
    it = iter(answers)

    def fake(*a, **k):
        calls.append((a, k))
        x = next(it)
        if isinstance(x, BaseException):
            raise x
        return x

    monkeypatch.setattr(client.session, method, fake)
    return calls


def _mr(iid, source="feat_resume_issue9", target="main"):
    return {
        "iid": iid,
        "web_url": f"https://gitlab.com/ns/repo/-/merge_requests/{iid}",
        "source_branch": source,
        "target_branch": target,
        "state": "opened",
    }


# ---------------------------------------------------------------------------
# Classification des erreurs (consigne point 4)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status,expected", [
    (401, "auth"), (403, "auth"), (429, "rate_limited"), (409, "conflict"),
    (500, "transient"), (503, "transient"), (404, "permanent"), (422, "permanent"),
])
def test_error_kind_classes_http_statuses(status, expected):
    exc = requests.HTTPError(f"HTTP {status}", response=FakeResponse(status))
    assert error_kind(exc) == expected


def test_error_kind_classes_network_errors():
    assert error_kind(requests.ReadTimeout("lent")) == "transient"
    assert error_kind(requests.ConnectTimeout("injoignable")) == "transient"
    assert error_kind(requests.ConnectionError("coupé")) == "transient"
    assert error_kind(ValueError("inattendu")) == "permanent"


# ---------------------------------------------------------------------------
# Temporisation : Retry-After, backoff progressif, jitter (consigne points 5-6)
# ---------------------------------------------------------------------------

def test_retry_after_header_is_respected(monkeypatch):
    """Scénario 5 (labels) : un 429 avec Retry-After impose l'attente demandée
    par le serveur, à la place de l'attente calculée."""
    slept = _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "put",
             FakeResponse(429, headers={"Retry-After": "9"}),
             FakeResponse(200))
    client.set_status("proj", 1, "status::to_test", ["status::todo"])
    assert slept == [9.0]


def test_retry_after_is_capped(monkeypatch):
    """Une temporisation déraisonnable est plafonnée : le pipeline ne reste
    jamais bloqué des minutes sur un appel distant."""
    slept = _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "put",
             FakeResponse(429, headers={"Retry-After": "9999"}),
             FakeResponse(200))
    client.set_status("proj", 1, "status::to_test", ["status::todo"])
    assert slept == [60.0]


def test_retry_after_invalid_value_falls_back_to_backoff(monkeypatch):
    slept = _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "put",
             FakeResponse(429, headers={"Retry-After": "dans un moment"}),
             FakeResponse(200))
    client.set_status("proj", 1, "status::to_test", ["status::todo"])
    assert len(slept) == 1 and 2.0 <= slept[0] <= 60.0  # repli : backoff progressif


def test_backoff_is_progressive(monkeypatch):
    """Consigne point 5 : les erreurs transitoires sont reprises avec une
    temporisation progressive (2 s puis 4 s avec le facteur 2)."""
    slept = _capture_sleep(monkeypatch)
    assert backoff_delay(1, 2.0, 2.0, 0.0) == pytest.approx(2.0)
    assert backoff_delay(2, 2.0, 2.0, 0.0) == pytest.approx(4.0)
    assert backoff_delay(3, 2.0, 2.0, 0.0) == pytest.approx(8.0)
    assert backoff_delay(10, 2.0, 2.0, 0.0) == 60.0  # plafond
    assert slept == []


def test_jitter_stays_in_bounds(monkeypatch):
    monkeypatch.setattr("opencode_pipeline.retry.random.uniform", lambda a, b: b)
    assert backoff_delay(1, 2.0, 2.0, 0.25) == pytest.approx(2.5)
    monkeypatch.setattr("opencode_pipeline.retry.random.uniform", lambda a, b: a)
    assert backoff_delay(2, 2.0, 2.0, 0.25) == pytest.approx(4.0)


def test_retry_after_seconds_reads_only_429():
    assert retry_after_seconds(requests.HTTPError("x", response=FakeResponse(429, headers={"Retry-After": "12"}))) == 12.0
    assert retry_after_seconds(requests.HTTPError("x", response=FakeResponse(503, headers={"Retry-After": "12"}))) is None
    assert retry_after_seconds(requests.ReadTimeout("x")) is None


# ---------------------------------------------------------------------------
# branch_head : état distant tri-état avec SHA (réconciliation push)
# ---------------------------------------------------------------------------

def test_branch_head_present_with_sha(monkeypatch):
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "get",
             FakeResponse(200, {"name": "feat_x", "commit": {"id": "abc123def456"}}))
    assert client.branch_head("ns/repo", "feat_x") == ("present", "abc123def456")


def test_branch_head_absent_on_404(monkeypatch):
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "get", FakeResponse(404))
    assert client.branch_head("ns/repo", "feat_x") == ("absent", None)


def test_branch_head_unknown_on_api_error(monkeypatch):
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "get", requests.ConnectionError("coupé"))
    assert client.branch_head("ns/repo", "feat_x") == ("unknown", None)
    client2 = GitLabClient("tok")
    _answers(monkeypatch, client2, "get", FakeResponse(500))
    assert client2.branch_head("ns/repo", "feat_x") == ("unknown", None)


def test_branch_head_present_even_without_readable_sha(monkeypatch):
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "get", FakeResponse(200, {"name": "feat_x"}, bad_json=True))
    assert client.branch_head("ns/repo", "feat_x") == ("present", None)


def test_branch_exists_still_works_on_top_of_branch_head(monkeypatch):
    client = GitLabClient("tok")
    _answers(monkeypatch, client, "get", FakeResponse(404))
    assert client.branch_exists("ns/repo", "feat_x") is False


# ---------------------------------------------------------------------------
# MR idempotente (consigne points 1-3, 7-8)
# ---------------------------------------------------------------------------

def test_existing_mr_on_the_right_branch_is_reused_before_creating(monkeypatch):
    """Scénario 3 : une MR ouverte pour la même source ET la même cible est
    trouvée AVANT toute écriture et réutilisée — aucun POST n'est envoyé."""
    _no_sleep(monkeypatch)
    client = GitLabClient("tok")
    existing = _mr(7)
    posts = _answers(monkeypatch, client, "post", FakeResponse(201, _mr(99)))
    gets = _answers(monkeypatch, client, "get", FakeResponse(200, [existing]))
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["web_url"] == existing["web_url"]
    assert posts == []  # l'objet distant existe : pas de nouvelle écriture
    assert len(gets) == 1


def test_existing_mr_incompatible_with_the_task_is_refused(monkeypatch):
    """Scénario 4 : une MR ouverte depuis cette branche mais vers UNE AUTRE
    cible n'est ni réutilisée ni doublée — échec explicite pour un humain."""
    _no_sleep(monkeypatch)
    client = GitLabClient("tok")
    wrong = _mr(5, target="develop")
    posts = _answers(monkeypatch, client, "post", FakeResponse(201, _mr(99)))
    _answers(monkeypatch, client, "get", FakeResponse(200, [wrong]))
    with pytest.raises(GitLabError) as excinfo:
        client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    message = str(excinfo.value)
    assert "incompatible" in message
    assert "develop" in message and "main" in message
    assert posts == []  # ni réutilisation, ni création en silence


def test_mr_created_with_lost_response_is_reused(monkeypatch):
    """Scénario 2 : le POST de création part, la réponse est perdue (timeout de
    lecture) — la réconciliation en lecture seule retrouve la MR créée et la
    réutilise ; aucun second POST (pas de doublon possible)."""
    _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    created = _mr(11)
    posts = _answers(monkeypatch, client, "post", requests.ReadTimeout("réponse perdue"), FakeResponse(201, created))
    gets = _answers(monkeypatch, client, "get",
                    FakeResponse(200, []),          # pré-vérification : rien
                    FakeResponse(200, [created]))   # réconciliation : la 1re tentative a abouti
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["web_url"] == created["web_url"]
    assert len(posts) == 1
    assert len(gets) == 2


def test_transient_500_reconciles_then_reposts_when_absent(monkeypatch):
    """Scénario 6 : un 500 est ambigu (la création a pu aboutir) — réconcilier
    d'abord ; la recherche prouve l'absence (200, liste vide) : le nouvel envoi
    est alors sûr, et borné."""
    _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    created = _mr(12)
    posts = _answers(monkeypatch, client, "post", FakeResponse(500), FakeResponse(201, created))
    gets = _answers(monkeypatch, client, "get",
                    FakeResponse(200, []),  # pré-vérification
                    FakeResponse(200, []),  # réconciliation après 500 : prouvé absent
                    )
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["web_url"] == created["web_url"]
    assert len(posts) == 2
    assert len(gets) == 2


def test_mr_ambiguous_with_api_down_no_blind_post(monkeypatch):
    """Scénario 11 (API) : résultat ambigu ET API indisponible pour la
    réconciliation — l'erreur d'origine remonte, AUCUN nouvel envoi (pas
    d'écriture à l'aveugle, pas de boucle)."""
    _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    posts = _answers(monkeypatch, client, "post", requests.ReadTimeout("réponse perdue"), FakeResponse(201, _mr(13)))
    gets = _answers(monkeypatch, client, "get",
                    FakeResponse(200, []),               # pré-vérification
                    requests.ConnectionError("API down"))  # réconciliation impossible
    with pytest.raises(requests.ReadTimeout):
        client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert len(posts) == 1  # jamais de réécriture sans preuve
    assert len(gets) == 2


def test_mr_2xx_with_incomplete_response_reconciles(monkeypatch):
    """Réponse 2xx illisible (consigne : réponses incomplètes) : la création a
    probablement eu lieu — réconcilier au lieu de déclarer un échec trompeur."""
    _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    created = _mr(14)
    _answers(monkeypatch, client, "post", FakeResponse(201, bad_json=True))
    _answers(monkeypatch, client, "get", FakeResponse(200, []), FakeResponse(200, [created]))
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["web_url"] == created["web_url"]


def test_mr_429_respects_retry_after_then_reposts(monkeypatch):
    """Scénario 5 : un 429 signifie « pas traité » — la temporisation demandée
    par le serveur est respectée puis l'envoi unique est refait."""
    slept = _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    created = _mr(15)
    _answers(monkeypatch, client, "post",
             FakeResponse(429, headers={"Retry-After": "7"}),
             FakeResponse(201, created))
    _answers(monkeypatch, client, "get", FakeResponse(200, []))
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["web_url"] == created["web_url"]
    assert slept == [7.0]  # Retry-After du serveur, ni plus ni moins


def test_auth_errors_fail_immediately_without_retry(monkeypatch):
    """Scénario 7 : 401/403 ne se corrigent pas en répétant — un seul POST,
    aucun nouvel envoi, aucune boucle."""
    _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    posts = _answers(monkeypatch, client, "post", FakeResponse(401), FakeResponse(201, _mr(16)))
    _answers(monkeypatch, client, "get", FakeResponse(200, []))
    with pytest.raises(requests.HTTPError):
        client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert len(posts) == 1

    client2 = GitLabClient("tok")
    posts2 = _answers(monkeypatch, client2, "post", FakeResponse(403), FakeResponse(201, _mr(16)))
    _answers(monkeypatch, client2, "get", FakeResponse(200, []))
    with pytest.raises(requests.HTTPError):
        client2.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert len(posts2) == 1


def test_connect_timeout_is_resent_safely(monkeypatch):
    """Connexion jamais établie : GitLab n'a rien traité — le nouvel envoi est
    sûr et sans risque de doublon (complément du scénario 2)."""
    _capture_sleep(monkeypatch)
    client = GitLabClient("tok")
    created = _mr(17)
    posts = _answers(monkeypatch, client, "post", requests.ConnectTimeout("injoignable"), FakeResponse(201, created))
    _answers(monkeypatch, client, "get", FakeResponse(200, []))
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["web_url"] == created["web_url"]
    assert len(posts) == 2


def test_two_workers_on_the_same_issue_reuse_one_mr(monkeypatch):
    """Scénario 9 : deux workers traitent la même issue — la MR n'est créée
    qu'UNE fois ; le second worker trouve celle du premier (pré-vérification,
    puis 409 en garde-fou) et réutilise le même objet."""
    _no_sleep(monkeypatch)
    registry: dict = {"mrs": [], "created": 0}

    def post(url, json=None, **kwargs):
        for mr in registry["mrs"]:
            if (mr["source_branch"] == json["source_branch"]
                    and mr["target_branch"] == json["target_branch"]):
                return FakeResponse(409, {"message": "Another open merge request already exists"})
        registry["created"] += 1
        mr = {"iid": registry["created"],
              "web_url": f"https://gitlab.com/ns/repo/-/merge_requests/{registry['created']}",
              "source_branch": json["source_branch"], "target_branch": json["target_branch"],
              "state": "opened"}
        registry["mrs"].append(mr)
        return FakeResponse(201, mr)

    def get(url, params=None, **kwargs):
        src = (parse_qs(urlparse(url).query).get("source_branch") or [None])[0]
        if src is None and params:
            src = params.get("source_branch")
        return FakeResponse(200, [m for m in registry["mrs"] if m["source_branch"] == src])

    worker_a, worker_b = GitLabClient("tok-a"), GitLabClient("tok-b")
    for worker in (worker_a, worker_b):
        monkeypatch.setattr(worker.session, "get", get)
        monkeypatch.setattr(worker.session, "post", post)

    branch = resume_branch_name(9)  # identité stable de la tâche (consigne point 1)
    assert branch == resume_branch_name(9)
    mr_a = worker_a.create_merge_request("ns/repo", branch, "main", "t", "d", True)
    mr_b = worker_b.create_merge_request("ns/repo", branch, "main", "t", "d", True)
    assert mr_a["web_url"] == mr_b["web_url"]
    assert registry["created"] == 1  # une seule MR pour l'issue, quel que soit le worker


# ---------------------------------------------------------------------------
# Push : classification + reprise transitoire seule (consigne points 4, 7)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stderr,expected", [
    ("! [rejected] feat_x -> feat_x (non-fast-forward)\nerror: failed to push some refs", "conflict"),
    ("remote: pre-receive hook declined\nerror: failed to push some refs", "conflict"),
    ("fatal: Authentication failed for 'https://oauth2:***@gitlab.example/ns/repo.git/'", "auth"),
    ("remote: HTTP Basic: Access denied\nerror: failed to push some refs", "auth"),
    ("fatal: unable to access 'https://gitlab.example/': Could not resolve host: gitlab.example", "transient"),
    ("fatal: the remote end hung up unexpectedly\nerror: RPC failed; curl 92", "transient"),
    ("fatal: 'https://gitlab.example/ns/repo.git/' does not appear to be a git repository", "permanent"),
])
def test_classify_push_failure(stderr, expected):
    assert classify_push_failure(stderr) == expected


def test_push_conflict_is_not_retried(tmp_path, monkeypatch):
    """Scénario 8 : un push rejeté (non fast-forward) échoue immédiatement —
    UNE seule tentative, aucune boucle, aucune réécriture du commit."""
    _no_sleep(monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.c"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=work, check=True)
    (work / "README.md").write_text("initial")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=work, check=True)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    # Le remote avance divergemment : le prochain push sera rejeté (non fast-forward).
    subprocess.run(["git", "clone", "-q", str(bare), str(tmp_path / "other")], check=True)
    other = tmp_path / "other"
    (other / "divergent.txt").write_text("côté serveur")
    subprocess.run(["git", "add", "-A"], cwd=other, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "divergent"], cwd=other, check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=other, check=True)

    pushes = {"n": 0}
    real_run = git_ops.run

    def counting_run(cmd, **kwargs):
        if cmd[:2] == ["git", "push"]:
            pushes["n"] += 1
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(git_ops, "run", counting_run)
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(bare))

    (work / "feature.txt").write_text("contenu")
    result = commit_and_push(work, "master", "msg", "ns", "repo", "token")

    assert not result.ok
    assert pushes["n"] == 1  # rejet = pas de nouvel essai
    assert "non-fast-forward" in (result.stderr or "") or "rejected" in (result.stderr or "")


def test_push_transient_is_retried_with_progressive_wait(tmp_path, monkeypatch):
    """Seules les erreurs transitoires sont rejouées, avec temporisation
    progressive (consigne point 5) — le commit n'est jamais refait."""
    _no_sleep(monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.c"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=work, check=True)
    (work / "README.md").write_text("initial")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=work, check=True)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(bare))

    real_run = git_ops.run
    attempts = {"n": 0}

    def flaky_run(cmd, **kwargs):
        if cmd[:2] == ["git", "push"]:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return CmdResult(128, "", "fatal: unable to access : Could not resolve host: gitlab.example")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(git_ops, "run", flaky_run)
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(bare))
    (work / "feature.txt").write_text("contenu")
    result = commit_and_push(work, "master", "msg", "ns", "repo", "token")
    assert result.ok
    assert attempts["n"] == 2  # 1re tentative transitoire, 2e réussie


def test_push_auth_error_is_not_retried(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.c"], cwd=work, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=work, check=True)
    (work / "README.md").write_text("initial")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=work, check=True)
    real_run = git_ops.run
    attempts = {"n": 0}

    def auth_fail_run(cmd, **kwargs):
        if cmd[:2] == ["git", "push"]:
            attempts["n"] += 1
            return CmdResult(128, "", "fatal: Authentication failed for 'https://gitlab.example/ns/repo.git/'")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(git_ops, "run", auth_fail_run)
    (work / "feature.txt").write_text("contenu")
    result = commit_and_push(work, "master", "msg", "ns", "repo", "token", dry_run=False)
    assert not result.ok
    assert attempts["n"] == 1  # l'auth ne se corrige pas en répétant


# ---------------------------------------------------------------------------
# Réconciliation du push côté pipeline (scénarios 1, 8, 11)
# ---------------------------------------------------------------------------

class FakeTelegram42:
    def __init__(self):
        self.messages: list[str] = []
        self.suppressed_count = 0

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True

    def sent(self, fragment: str) -> bool:
        return any(fragment in m for m in self.messages)


class FakeGitLab42:
    """Doute déterministe : enregistre les écritures, décide ce que répond la
    lecture de la branche distante."""

    def __init__(self, branch_head_result=None, branch_head_error=None):
        self.branch_head_result = branch_head_result
        self.branch_head_error = branch_head_error
        self.branch_head_calls: list[tuple[str, str]] = []
        self.statuses: list[tuple] = []
        self.notes: list[tuple] = []
        self.mrs: list[dict] = []

    def branch_head(self, project, branch):
        self.branch_head_calls.append((project, branch))
        if self.branch_head_error is not None:
            raise self.branch_head_error
        return self.branch_head_result

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        self.set_status(project, iid, add_label, remove_labels)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def create_merge_request(self, project, source_branch, target_branch, title, description, draft):
        mr = {"project": project, "source": source_branch, "target": target_branch,
              "web_url": f"https://gitlab.example/{project}/-/merge_requests/{len(self.mrs) + 1}",
              "iid": len(self.mrs) + 1}
        self.mrs.append(mr)
        return mr

    def statuses_of(self, iid):
        return [s[1] for s in self.statuses if s[0] == iid]


TRANSIENT_PUSH_ERROR = CmdResult(
    128, "",
    "fatal: unable to access 'https://gitlab.example/ns/repo.git/': Could not resolve host: gitlab.example",
)


def _run_commit_push42(config, gitlab, *, push, local_sha=None):
    """_test_commit_push avec tests/has_changes/commit_and_push simulés et, pour
    la réconciliation, un SHA local connu (git_position simulé)."""
    stack = ExitStack()
    stack.enter_context(patch("opencode_pipeline.pipeline._test_with_autocorrect",
                              side_effect=lambda *a, **k: AutocorrectOutcome(CmdResult(0, "tests ok", ""), 0)))
    stack.enter_context(patch("opencode_pipeline.pipeline.has_changes", return_value=True))
    stack.enter_context(patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]))
    stack.enter_context(patch("opencode_pipeline.pipeline.commit_and_push", return_value=push))
    if local_sha is not None:
        stack.enter_context(patch("opencode_pipeline.pipeline.git_position",
                                  return_value=("refs/heads/feat_x", local_sha)))
    descriptions = [{"row_number": 9, "repos": ["todo-backend"], "description": "Ajouter un truc"}]
    try:
        results = _test_commit_push(config, gitlab, FakeTelegram42(), ["todo-backend"], "feat_x", descriptions)
    finally:
        stack.close()
    return results


def test_push_lost_response_confirmed_by_reconciliation(config):
    """Scénario 1 : le push a réussi côté GitLab mais la réponse locale est
    perdue — la réconciliation (SHA distant == SHA local) CONFIRME le push et
    le flux continue normalement vers la MR ; aucune note d'échec, aucune
    réécriture."""
    gitlab = FakeGitLab42(branch_head_result=("present", "abc123def4567890"))
    results = _run_commit_push42(config, gitlab, push=TRANSIENT_PUSH_ERROR, local_sha="abc123def4567890")
    assert results[0]["status"] == "mr_created"
    assert len(gitlab.mrs) == 1  # la MR suit normalement
    assert gitlab.branch_head_calls == [("abdasidi/todo-backend", "feat_x")]
    assert not any("Push" in body for _, body in gitlab.notes)  # pas de fausse note d'échec


def test_push_lost_response_branch_absent_marks_push_failed(config):
    """Même erreur transitoire, mais la branche est absente : le push n'a pas
    eu lieu — échec déclaré avec la preuve de réconciliation dans la note."""
    gitlab = FakeGitLab42(branch_head_result=("absent", None))
    results = _run_commit_push42(config, gitlab, push=TRANSIENT_PUSH_ERROR, local_sha="abc123def4567890")
    assert results[0]["status"] == "push_failed"
    assert gitlab.mrs == []  # pas de MR sans push
    assert any("branche distante absente" in body for _, body in gitlab.notes)


def test_push_lost_response_branch_diverged(config):
    """Branche distante présente à un AUTRE SHA : le push courant n'est pas
    arrivé — la note l'explique au lieu de prétendre que rien n'a été poussé."""
    gitlab = FakeGitLab42(branch_head_result=("present", "deadbeefdeadbeef"))
    results = _run_commit_push42(config, gitlab, push=TRANSIENT_PUSH_ERROR, local_sha="abc123def4567890")
    assert results[0]["status"] == "push_failed"
    assert gitlab.mrs == []
    note = next(body for _, body in gitlab.notes if "Push" in body)
    assert "autre SHA" in note and "deadbeefdead" in note  # SHA tronqué à 12 car. dans la note


def test_reconciliation_impossible_means_no_new_write(config):
    """Scénario 11 (pipeline) : l'API GitLab est momentanément indisponible
    pendant la réconciliation — verdict INDECIS explicite, aucune écriture
    distante (pas de MR, pas de statut inventé), décision laissée à l'opérateur."""
    gitlab = FakeGitLab42(branch_head_error=requests.ConnectionError("API down"))
    results = _run_commit_push42(config, gitlab, push=TRANSIENT_PUSH_ERROR, local_sha="abc123def4567890")
    assert results[0]["status"] == "push_failed"
    assert gitlab.mrs == []
    note = next(body for _, body in gitlab.notes if "Push" in body)
    assert "indécis" in note
    assert "Ne relance pas sans vérifier" in note


def test_push_conflict_skips_reconciliation(config):
    """Un rejet git certain (conflit) n'appelle PAS la réconciliation : le
    verdict est déjà connu, aucune lecture distante superflue."""
    gitlab = FakeGitLab42(branch_head_result=("present", "abc123def4567890"))
    results = _run_commit_push42(
        config, gitlab,
        push=CmdResult(1, "", "! [rejected] feat_x -> feat_x (non-fast-forward)"),
        local_sha="abc123def4567890",
    )
    assert results[0]["status"] == "push_failed"
    assert gitlab.branch_head_calls == []  # pas de réconciliation pour un échec certain
    assert any("Push rejeté" in body for _, body in gitlab.notes)


# ---------------------------------------------------------------------------
# Notifications : politique « au plus une fois » (scénario 10, consigne point 9)
# ---------------------------------------------------------------------------

def _telegram(monkeypatch, responses):
    """TelegramClient avec _post remplacé par un scénario déterministe."""
    calls = []
    it = iter(responses)

    def post(url, chat_id, text, parse_mode):
        calls.append((chat_id, text, parse_mode))
        x = next(it)
        if isinstance(x, BaseException):
            raise x
        return x

    client = TelegramClient("123:ABC")
    monkeypatch.setattr(client, "_post", post)
    return client, calls


def test_telegram_lost_response_is_not_resent(monkeypatch):
    """Scénario 10 : la réponse est perdue alors que le message a PU partir —
    JAMAIS de renvoi (pas de doublon) ; la perte est assumée et loguée."""
    client, calls = _telegram(monkeypatch, [requests.ReadTimeout("réponse perdue")])
    assert client.send_message("chat", "bonjour") is False
    assert len(calls) == 1


def test_telegram_connect_timeout_is_resent_once_safely(monkeypatch):
    """Connexion jamais établie : Telegram n'a rien reçu — un renvoi unique est
    sûr ; il n'y aura jamais plus d'un renvoi (pas de boucle)."""
    ok = Mock(status_code=200, ok=True)
    ok.json.return_value = {"ok": True}
    client, calls = _telegram(monkeypatch, [requests.ConnectTimeout("injoignable"), ok])
    assert client.send_message("chat", "bonjour") is True
    assert len(calls) == 2


def test_telegram_429_respects_retry_after(monkeypatch):
    """La temporisation demandée par Telegram (parameters.retry_after) est
    respectée puis l'envoi est refait une seule fois (message non livré)."""
    slept = _capture_sleep(monkeypatch)
    refused = Mock(status_code=429, ok=False, text="Too Many Requests")
    refused.json.return_value = {"ok": False, "parameters": {"retry_after": 11}}
    ok = Mock(status_code=200, ok=True)
    ok.json.return_value = {"ok": True}
    client, calls = _telegram(monkeypatch, [refused, ok])
    assert client.send_message("chat", "bonjour") is True
    assert slept == [11.0]
    assert len(calls) == 2


def test_telegram_429_falls_back_and_is_capped(monkeypatch):
    """429 sans temporisation lisible → repli 5 s ; temporisation excessive →
    plafond 30 s ; 429 au second envoi → pas de troisième envoi."""
    slept = _capture_sleep(monkeypatch)
    refused = Mock(status_code=429, ok=False, text="")
    refused.json.return_value = {"ok": False, "parameters": {"retry_after": 9999}}
    refused2 = Mock(status_code=429, ok=False, text="")
    refused2.json.return_value = {}
    client, calls = _telegram(monkeypatch, [refused, refused2])
    assert client.send_message("chat", "bonjour") is False
    assert slept == [30.0]
    assert len(calls) == 2


def test_telegram_retry_after_helper():
    resp = Mock(status_code=429)
    resp.json.return_value = {"parameters": {"retry_after": 7}}
    assert telegram_retry_after(resp) == 7.0
    resp.json.return_value = {"parameters": {"retry_after": "beaucoup"}}
    assert telegram_retry_after(resp) == 5.0
    resp.json.side_effect = ValueError("pas du JSON")
    assert telegram_retry_after(resp) == 5.0


# ---------------------------------------------------------------------------
# Journalisation sans jetons (consigne point 10)
# ---------------------------------------------------------------------------

def test_reconciliation_logs_operation_id_and_never_the_token(monkeypatch, caplog):
    """Les décisions de réconciliation portent l'identifiant d'opération
    (mr:projet:source->cible) et le jeton n'apparaît JAMAIS, même quand
    l'exception réseau l'entoure."""
    import logging

    token = "glpat-LOT42-secret-token-42"
    client = GitLabClient(token)
    posts = _answers(monkeypatch, client, "post", requests.ReadTimeout("réponse perdue près de " + token))
    _answers(monkeypatch, client, "get",
             FakeResponse(200, []),
             requests.ConnectionError("API down"))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(requests.ReadTimeout):
            client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert len(posts) == 1
    assert token not in caplog.text
    assert "mr:ns/repo:feat_resume_issue9->main" in caplog.text
    assert "aucune nouvelle écriture" in caplog.text


def test_mr_reuse_logs_the_reconciliation_verdict(monkeypatch, caplog):
    import logging

    _no_sleep(monkeypatch)
    client = GitLabClient("tok")
    created = _mr(21)
    _answers(monkeypatch, client, "post", requests.ReadTimeout("perdu"))
    _answers(monkeypatch, client, "get", FakeResponse(200, []), FakeResponse(200, [created]))
    with caplog.at_level(logging.INFO):
        client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert "réutilisée" in caplog.text
    assert "réponse a été perdue" in caplog.text


# ---------------------------------------------------------------------------
# Identités stables (consigne point 1)
# ---------------------------------------------------------------------------

def test_task_and_mr_identity_is_stable_across_attempts():
    """L'identité de la tâche reprise est l'IID : la branche est déterministe
    (pas d'horodatage ni d'aléa), l'identité de la MR attendue est
    (projet, branche source, branche cible) — deux reprises tombent sur la
    même MR au lieu d'en créer une deuxième."""
    branch = resume_branch_name(43)
    assert branch == resume_branch_name(43)
    assert "43" in branch

"""Tests de opencode_pipeline.gitlab_client."""
from __future__ import annotations

import pytest
import requests

from opencode_pipeline.gitlab_client import GitLabClient, issue_to_task

# ---------------------------------------------------------------------------
# issue_to_task
# ---------------------------------------------------------------------------

def test_issue_to_task_structured_format(sample_issue):
    task = issue_to_task(sample_issue)
    assert task is not None
    assert task["row_number"] == 9
    assert task["Repo"] == "todo-backend"
    assert task["Description"] == "Ajouter un endpoint ping"
    assert task["Prompt"] == "Ajoute GET /ping qui retourne pong."
    assert task["Groupe"] == ""


def test_issue_to_task_returns_none_if_not_todo(sample_issue):
    sample_issue["labels"] = ["status::in_progress", "repo::todo-backend"]
    assert issue_to_task(sample_issue) is None


def test_issue_to_task_multiple_repos():
    issue = {
        "iid": 1, "labels": ["status::todo", "repo::todo-backend", "repo::todo-frontend"],
        "description": "## Prompt\nfaire un truc", "title": "T", "milestone": None,
    }
    task = issue_to_task(issue)
    assert task["Repo"] == "todo-backend,todo-frontend"


def test_issue_to_task_groupe_from_milestone():
    issue = {
        "iid": 1, "labels": ["status::todo", "repo::todo-backend"],
        "description": "## Prompt\nx", "title": "T", "milestone": {"title": "sprint-1"},
    }
    task = issue_to_task(issue)
    assert task["Groupe"] == "sprint-1"


def test_issue_to_task_fallback_no_structured_sections():
    """Sans sections ## Description / ## Prompt, repli sur titre + corps entier."""
    issue = {
        "iid": 1, "labels": ["status::todo", "repo::todo-backend"],
        "description": "juste du texte libre sans structure",
        "title": "Titre de secours", "milestone": None,
    }
    task = issue_to_task(issue)
    assert task["Description"] == "Titre de secours"
    assert task["Prompt"] == "juste du texte libre sans structure"


def test_issue_to_task_prompt_keeps_inner_markdown_headings():
    """Régression : la section Prompt s'arrêtait au premier "## ..." rencontré,
    donc un prompt contenant ses propres titres était tronqué en silence."""
    issue = {
        "iid": 1, "labels": ["status::todo", "repo::todo-backend"], "title": "T", "milestone": None,
        "description": (
            "## Description\nCourte\n\n"
            "## Prompt\nCree une page.\n\n"
            "## Contraintes\nUtilise Angular 17.\n\n"
            "## Tests\nAjoute des tests."
        ),
    }
    task = issue_to_task(issue)
    assert task["Description"].startswith("Courte")
    assert "Cree une page." in task["Prompt"]
    assert "## Contraintes" in task["Prompt"]
    assert "Utilise Angular 17." in task["Prompt"]
    assert "Ajoute des tests." in task["Prompt"]


def test_issue_to_task_sections_in_reverse_order():
    issue = {
        "iid": 1, "labels": ["status::todo", "repo::todo-backend"], "title": "T", "milestone": None,
        "description": "## Prompt\nFais X.\n## Details\nAvec Y.\n\n## Description\nResume court",
    }
    task = issue_to_task(issue)
    assert task["Description"] == "Resume court"
    assert task["Prompt"] == "Fais X.\n## Details\nAvec Y."


def test_issue_to_task_extracts_the_author_username(sample_issue):
    sample_issue["author"] = {"username": "alice", "name": "Alice"}
    assert issue_to_task(sample_issue)["Author"] == "alice"


def test_issue_to_task_author_is_empty_when_unknown(sample_issue):
    """Un auteur supprimé/anonyme peut être absent ou null dans l'API GitLab."""
    assert issue_to_task(sample_issue)["Author"] == ""
    sample_issue["author"] = None
    assert issue_to_task(sample_issue)["Author"] == ""


def test_issue_to_task_no_repo_label():
    issue = {
        "iid": 1, "labels": ["status::todo"],
        "description": "## Prompt\nx", "title": "T", "milestone": None,
    }
    task = issue_to_task(issue)
    assert task["Repo"] == ""


# ---------------------------------------------------------------------------
# GitLabClient (requests mocké)
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.headers = {}
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._json = json_data if json_data is not None else {}
        self.text = text or str(self._json)

    def json(self):
        return self._json

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def test_list_todo_issues(monkeypatch):
    client = GitLabClient("fake-token")
    fake_issues = [{"iid": 1}, {"iid": 2}]
    monkeypatch.setattr(client.session, "get", lambda *a, **k: FakeResponse(200, fake_issues))
    result = client.list_todo_issues("abdasidi/taches-demo")
    assert result == fake_issues


def test_list_issues_by_label_sends_label_and_updated_before(monkeypatch):
    client = GitLabClient("fake-token")
    captured = {}

    def fake_get(url, params=None, **kwargs):
        captured["params"] = params
        return FakeResponse(200, [{"iid": 4}])

    monkeypatch.setattr(client.session, "get", fake_get)
    result = client.list_issues_by_label("ns/taches", "status::in_progress", updated_before="2026-10-04T10:00:00Z")

    assert result == [{"iid": 4}]
    assert captured["params"]["labels"] == "status::in_progress"
    assert captured["params"]["updated_before"] == "2026-10-04T10:00:00Z"
    assert captured["params"]["state"] == "opened"


def test_list_issues_by_label_omits_updated_before_when_not_given(monkeypatch):
    client = GitLabClient("fake-token")
    captured = {}

    def fake_get(url, params=None, **kwargs):
        captured["params"] = params
        return FakeResponse(200, [])

    monkeypatch.setattr(client.session, "get", fake_get)
    client.list_issues_by_label("ns/taches", "status::in_progress")
    assert "updated_before" not in captured["params"]


def test_set_status_dry_run_does_not_call_api(monkeypatch):
    client = GitLabClient("fake-token", dry_run=True)
    called = {"n": 0}
    monkeypatch.setattr(client.session, "put", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    client.set_status("proj", 1, "status::in_progress", ["status::todo"])
    assert called["n"] == 0


def test_set_status_calls_api_when_not_dry_run(monkeypatch):
    client = GitLabClient("fake-token", dry_run=False)
    calls = []
    monkeypatch.setattr(client.session, "put", lambda url, json, timeout, **kwargs: calls.append((url, json)) or FakeResponse(200))
    client.set_status("abdasidi/taches-demo", 9, "status::to_test", ["status::todo", "status::in_progress"])
    assert len(calls) == 1
    assert calls[0][1]["add_labels"] == "status::to_test"


def test_post_note_dry_run(monkeypatch):
    client = GitLabClient("fake-token", dry_run=True)
    called = {"n": 0}
    monkeypatch.setattr(client.session, "post", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    client.post_note("proj", 1, "un message")
    assert called["n"] == 0


def test_create_merge_request_dry_run_returns_placeholder(monkeypatch):
    client = GitLabClient("fake-token", dry_run=True)
    mr = client.create_merge_request("proj", "feat_x", "main", "titre", "desc", True)
    assert mr["iid"] == -1
    assert "dry-run" in mr["web_url"]


def test_create_merge_request_real_call(monkeypatch):
    client = GitLabClient("fake-token", dry_run=False)
    fake_mr = {"iid": 42, "web_url": "https://gitlab.com/proj/-/merge_requests/42"}
    # Lot 42 : pré-vérification en lecture seule avant le POST de création.
    _answers(monkeypatch, client, "get", FakeResponse(200, []))
    monkeypatch.setattr(client.session, "post", lambda *a, **k: FakeResponse(200, fake_mr))
    mr = client.create_merge_request("abdasidi/todo-backend", "feat_x", "main", "titre", "desc", True)
    assert mr["web_url"] == fake_mr["web_url"]


def test_get_issue_returns_none_on_404(monkeypatch):
    client = GitLabClient("fake-token")
    monkeypatch.setattr(client.session, "get", lambda *a, **k: FakeResponse(404))
    assert client.get_issue("proj", 999) is None


def test_get_issue_returns_data_when_found(monkeypatch):
    client = GitLabClient("fake-token")
    fake_issue = {"iid": 9, "state": "opened", "labels": ["status::in_progress"]}
    monkeypatch.setattr(client.session, "get", lambda *a, **k: FakeResponse(200, fake_issue))
    result = client.get_issue("proj", 9)
    assert result == fake_issue


def test_get_issue_returns_none_on_network_error(monkeypatch):
    client = GitLabClient("fake-token")

    def raise_error(*a, **k):
        raise requests.ConnectionError("réseau coupé")

    monkeypatch.setattr(client.session, "get", raise_error)
    assert client.get_issue("proj", 9) is None


# ---------------------------------------------------------------------------
# Lot 6 : retry seulement sur erreur transitoire, POST non rejoués, MR 409
# ---------------------------------------------------------------------------

def _no_sleep(monkeypatch):
    from opencode_pipeline import retry as retry_mod
    monkeypatch.setattr(retry_mod.time, "sleep", lambda s: None)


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


def test_set_status_does_not_retry_a_4xx(monkeypatch):
    _no_sleep(monkeypatch)
    client = GitLabClient("fake-token")
    calls = _answers(monkeypatch, client, "put", FakeResponse(404), FakeResponse(200))
    with pytest.raises(requests.HTTPError):
        client.set_status("proj", 1, "status::to_test", ["status::todo"])
    assert len(calls) == 1


def test_set_status_retries_5xx_and_timeouts(monkeypatch):
    _no_sleep(monkeypatch)
    client = GitLabClient("fake-token")
    calls = _answers(monkeypatch, client, "put", FakeResponse(503), requests.Timeout("lent"), FakeResponse(200))
    client.set_status("proj", 1, "status::to_test", ["status::todo"])
    assert len(calls) == 3


def test_post_note_is_not_resent_after_a_read_timeout(monkeypatch):
    _no_sleep(monkeypatch)
    client = GitLabClient("fake-token")
    calls = _answers(monkeypatch, client, "post", requests.ReadTimeout("lent"), FakeResponse(201))
    with pytest.raises(requests.ReadTimeout):
        client.post_note("proj", 1, "note")
    assert len(calls) == 1  # la 1re a peut-être été créée : pas de doublon


def test_post_note_is_resent_when_the_connection_never_opened(monkeypatch):
    _no_sleep(monkeypatch)
    client = GitLabClient("fake-token")
    calls = _answers(monkeypatch, client, "post", requests.ConnectTimeout("injoignable"), FakeResponse(201))
    client.post_note("proj", 1, "note")
    assert len(calls) == 2


def test_create_merge_request_409_returns_the_already_open_mr(monkeypatch):
    client = GitLabClient("fake-token")
    existing = {"iid": 7, "web_url": "https://gitlab.com/proj/-/merge_requests/7"}
    _answers(monkeypatch, client, "post", FakeResponse(409, {"message": ["Another open merge request already exists"]}))
    gets = _answers(monkeypatch, client, "get",
                    FakeResponse(200, []),          # pré-vérification lot 42 : rien avant le POST
                    FakeResponse(200, [existing]))  # recherche après le 409
    mr = client.create_merge_request("abdasidi/todo-backend", "feat_x", "main", "t", "d", True)
    assert mr == existing
    # Lot 42 : la recherche filtre par branche SOURCE puis vérifie la cible côté
    # client — pour pouvoir distinguer une MR compatible d'une MR incompatible.
    # Lot 75 : la recherche suit TOUTES les pages (_get_all) — la requête porte
    # désormais le numéro de page (le per_page est posé par le helper).
    assert gets[0][1]["params"] == {"state": "opened", "source_branch": "feat_x",
                                    "per_page": 100, "page": 1}


def test_create_merge_request_after_timeout_reuses_the_mr_of_the_first_attempt(monkeypatch):
    """Lot 42 : après un timeout de lecture (résultat AMBIGU — la création a pu aboutir
    côté GitLab), le client RÉCONCILIE en lecture seule AVANT toute réécriture : la MR
    de la première tentative est trouvée et réutilisée, aucun second POST n'est envoyé
    (pas de doublon, pas d'écriture à l'aveugle)."""
    _no_sleep(monkeypatch)
    client = GitLabClient("fake-token")
    existing = {"iid": 8, "web_url": "https://gitlab.com/proj/-/merge_requests/8"}
    posts = _answers(monkeypatch, client, "post", requests.ReadTimeout("lent"), FakeResponse(409))
    gets = _answers(monkeypatch, client, "get",
                    FakeResponse(200, []),         # pré-vérification : rien avant le POST
                    FakeResponse(200, [existing]))  # réconciliation après le timeout
    assert client.create_merge_request("p", "feat_x", "main", "t", "d", True) == existing
    assert len(posts) == 1  # la 1re a peut-être créé la MR : réconcilié, jamais réécrit
    assert len(gets) == 2


def test_create_merge_request_409_without_open_mr_still_fails(monkeypatch):
    _no_sleep(monkeypatch)
    client = GitLabClient("fake-token")
    posts = _answers(monkeypatch, client, "post", FakeResponse(409), FakeResponse(409))
    _answers(monkeypatch, client, "get",
             FakeResponse(200, []),  # pré-vérification lot 42
             FakeResponse(200, []))  # recherche après le 409 : aucune MR
    with pytest.raises(requests.HTTPError):
        client.create_merge_request("p", "feat_x", "main", "t", "d", True)
    assert len(posts) == 1


# --- « Branche de départ » : repartir d'une branche déjà poussée ----------------------------------------------

def _issue_avec_corps(corps):
    return {"iid": 9, "title": "Correction", "labels": ["status::todo", "repo::videos-short"],
            "description": corps, "author": {"username": "bob"}}


def test_issue_sans_branche_de_depart_n_a_pas_de_cle():
    from opencode_pipeline.gitlab_client import issue_to_task
    task = issue_to_task(_issue_avec_corps("## Description\n\nTexte\n\n## Prompt\n\nFais X"))
    assert "StartBranch" not in task


@pytest.mark.parametrize("ligne", ["Branche de départ : feat_ancien", "branche de depart: feat_ancien",
                                   "start_branch: feat_ancien", "  Start_Branch :   feat_ancien  "])
def test_issue_branche_de_depart_lue_hors_des_sections(ligne):
    from opencode_pipeline.gitlab_client import issue_to_task
    task = issue_to_task(_issue_avec_corps(f"{ligne}\n\n## Description\n\nTexte\n\n## Prompt\n\nFais X"))
    assert task["StartBranch"] == "feat_ancien"
    assert "feat_ancien" not in task["Description"] and "feat_ancien" not in task["Prompt"]


def test_branche_de_depart_ne_prend_que_le_premier_mot():
    from opencode_pipeline.gitlab_client import extract_start_branch
    assert extract_start_branch("Branche de départ : feat_a && rm -rf /") == ""   # ligne non conforme : ignorée

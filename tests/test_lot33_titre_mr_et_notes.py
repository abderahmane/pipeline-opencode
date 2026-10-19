"""Lot 33 — titre de MR généré comme le commit, et revues (code, sécurité,
secrets) visibles dans la merge request.

Deux changements, tous deux sans effet tant qu'ECC ne tourne pas :

1. Le titre de la MR reprend le message de commit Conventional Commits généré
   par l'IA (au lieu de « Auto: {repo} - {branche} ») — repli sur l'ancien
   titre quand ECC n'a rien produit, pour un comportement strictement inchangé
   sans ECC.
2. Les rapports ECC (relecture, revue de sécurité) et la note de scan de
   secrets, jusque-là postés seulement sur l'issue, sont recopiés dans la MR :
   un résumé lisible dans la description, les rapports complets en notes de
   discussion — là où le relecteur décide du merge.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
import requests

from opencode_pipeline.ecc import EccOutcome, _GuardedRun, run_ecc_checks
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.gitlab_client import GitLabClient
from opencode_pipeline.pipeline import (
    AutocorrectOutcome,
    _mr_review_notes,
    _test_commit_push,
    merge_request_title,
    mr_review_summary_section,
)
from opencode_pipeline.secret_scan import SecretScanOutcome

OK = CmdResult(0, "", "")


def _desc(row, repos=("todo-backend",), description="Ajouter un truc"):
    return {"row_number": row, "repos": list(repos), "description": description}


# ---------------------------------------------------------------------------
# Titre de MR
# ---------------------------------------------------------------------------

def test_mr_title_reuses_the_generated_conventional_commit():
    assert merge_request_title("feat(api): ajoute /ping", True, "todo-backend", "feat_x", "") == "feat(api): ajoute /ping"


@pytest.mark.parametrize("message,conventional", [
    ("Ajouter un truc", False),          # description de tâche brute : jamais un titre
    ("feat(api): ajoute /ping", False),  # message non conventionnel (pipeline historique)
    ("", True),                          # ECC activé mais message vide
    ("   ", True),                       # ou blanc
])
def test_mr_title_falls_back_to_the_historical_auto_title(message, conventional):
    assert merge_request_title(message, conventional, "todo-backend", "feat_x", "") == "Auto: todo-backend - feat_x"


def test_mr_title_keeps_the_draft_prefix_for_both_shapes():
    assert merge_request_title("feat(api): ajoute /ping", True, "todo-backend", "feat_x", "Draft: ") == "Draft: feat(api): ajoute /ping"
    assert merge_request_title("", False, "todo-backend", "feat_x", "Draft: ") == "Draft: Auto: todo-backend - feat_x"


def test_mr_title_stays_under_the_gitlab_limit():
    message = "feat: " + "x" * 300
    title = merge_request_title(message, True, "todo-backend", "feat_x", "Draft: ")
    assert len(title) <= 255
    assert title.endswith("…")
    assert title.startswith("Draft: feat: ")


# ---------------------------------------------------------------------------
# Section résumé dans la description de la MR
# ---------------------------------------------------------------------------

def test_summary_section_is_absent_when_nothing_ran(config):
    assert mr_review_summary_section(None, None, [_desc(1)], config) is None
    assert mr_review_summary_section(EccOutcome(), None, [_desc(1)], config) is None
    assert mr_review_summary_section(None, None, [], config) is None


def test_summary_section_lists_the_security_verdict_and_the_review(config):
    ecc = EccOutcome(security_done=True, security_verdict="PASS", review_done=True)
    section = mr_review_summary_section(ecc, None, [_desc(1)], config)
    assert section is not None
    assert section.startswith("### 🛡️ Revues automatiques")
    assert "**PASS** ✅" in section
    assert "Relecture de code (ECC) : effectuée" in section


def test_summary_section_mentions_an_informative_fail(config):
    """Un FAIL bloquant n'arrive jamais ici (aucun push, donc aucune MR) : la ligne
    FAIL de la description ne peut concerner qu'une revue non bloquante."""
    ecc = EccOutcome(security_done=True, security_verdict="FAIL")
    section = mr_review_summary_section(ecc, None, [_desc(1)], config)
    assert "**FAIL** ⚠️" in section and "informative" in section


def test_summary_section_reports_a_missing_verdict(config):
    ecc = EccOutcome(security_done=True, security_verdict=None)
    section = mr_review_summary_section(ecc, None, [], config)
    assert "sans verdict exploitable" in section


def test_summary_section_covers_the_secret_scan_alone(config):
    section = mr_review_summary_section(None, "🔑 secrets trouvés", [], config)
    assert "Scan de secrets (gitleaks)" in section and "note de discussion" in section


def test_summary_section_links_the_source_issues(config):
    """La MR vit dans le dépôt, l'issue dans tasks_project : la référence doit être
    une URL complète (un « #7 » pointerait vers l'issue 7 du dépôt)."""
    ecc = EccOutcome(review_done=True)
    section = mr_review_summary_section(ecc, None, [_desc(7), _desc(9)], config)
    assert f"[#7]({config.gitlab_base_url}/{config.tasks_project}/-/issues/7)" in section
    assert f"[#9]({config.gitlab_base_url}/{config.tasks_project}/-/issues/9)" in section


def test_mr_review_notes_collect_ecc_reports_and_the_secret_note():
    ecc = EccOutcome(notes=["NOTE-RELECTURE", "NOTE-SECURITE"])
    assert _mr_review_notes(ecc, "NOTE-SECRETS") == ["NOTE-RELECTURE", "NOTE-SECURITE", "NOTE-SECRETS"]
    assert _mr_review_notes(None, "NOTE-SECRETS") == ["NOTE-SECRETS"]
    assert _mr_review_notes(ecc, None) == ["NOTE-RELECTURE", "NOTE-SECURITE"]
    assert _mr_review_notes(None, None) == []


# ---------------------------------------------------------------------------
# post_merge_request_note (client GitLab, requests mocké)
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.headers = {}
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._json = json_data if json_data is not None else {}
        self.text = str(self._json)

    def json(self):
        return self._json

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def test_post_merge_request_note_targets_the_mr_notes_endpoint(monkeypatch):
    client = GitLabClient("fake-token")
    calls = []
    monkeypatch.setattr(client.session, "post", lambda url, json, timeout, **k: calls.append((url, json)) or FakeResponse(201))
    client.post_merge_request_note("abdasidi/todo-backend", 42, "rapport de relecture")
    [call] = calls
    assert call[0].endswith("/projects/abdasidi%2Ftodo-backend/merge_requests/42/notes")
    assert call[1] == {"body": "rapport de relecture"}


def test_post_merge_request_note_dry_run_does_not_call_the_api(monkeypatch):
    client = GitLabClient("fake-token", dry_run=True)
    called = {"n": 0}
    monkeypatch.setattr(client.session, "post", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    client.post_merge_request_note("proj", 42, "un rapport")
    assert called["n"] == 0


def test_post_merge_request_note_redacts_the_token(monkeypatch):
    client = GitLabClient("fake-token")
    calls = []
    monkeypatch.setattr(client.session, "post", lambda url, json, timeout, **k: calls.append(json) or FakeResponse(201))
    client.post_merge_request_note("proj", 42, "le token est fake-token, ne le publie pas")
    assert "fake-token" not in calls[0]["body"]


# ---------------------------------------------------------------------------
# run_ecc_checks remplit les champs synthétiques du lot 33
# ---------------------------------------------------------------------------

def _checks(config, tmp_path, monkeypatch, run):
    monkeypatch.setattr("opencode_pipeline.ecc._guarded_ai_call", lambda *a, **k: run)
    config.ecc_enabled = True
    return run_ecc_checks(tmp_path, config, tmp_path / "logs", "fallback")


def test_security_fields_filled_on_a_passing_review(config, tmp_path, monkeypatch):
    config.ecc_security_review_enabled = True
    outcome = _checks(config, tmp_path, monkeypatch, _GuardedRun(0, "RAS\nVERDICT: PASS", False, True))
    assert outcome.security_done and outcome.security_verdict == "PASS"
    assert outcome.review_done is False


def test_security_fields_filled_on_a_failing_review(config, tmp_path, monkeypatch):
    config.ecc_security_review_enabled = True
    outcome = _checks(config, tmp_path, monkeypatch, _GuardedRun(0, "injection SQL\nVERDICT: FAIL", False, True))
    assert outcome.security_done and outcome.security_verdict == "FAIL"


def test_security_done_without_verdict_when_the_call_fails(config, tmp_path, monkeypatch):
    config.ecc_security_review_enabled = True
    outcome = _checks(config, tmp_path, monkeypatch, _GuardedRun(124, "timeout", False, True))
    assert outcome.security_done and outcome.security_verdict is None


def test_review_done_is_set_by_the_code_review(config, tmp_path, monkeypatch):
    config.ecc_code_review_enabled = True
    outcome = _checks(config, tmp_path, monkeypatch, _GuardedRun(0, "un oubli", False, True))
    assert outcome.review_done and outcome.security_done is False and outcome.security_verdict is None


# ---------------------------------------------------------------------------
# Flux complet : le titre et les notes arrivent dans la MR
# ---------------------------------------------------------------------------

class FakeGitLabMR:
    """GitLabClient minimal qui enregistre les notes de MR (avec iid, comme la
    vraie API) en plus des notes d'issue."""

    def __init__(self, mr_iid=42):
        self.mr_iid = mr_iid
        self.notes: list[tuple[int, str]] = []          # issues
        self.mr_notes: list[tuple[int, str]] = []       # (iid MR, corps)
        self.mrs: list[dict] = []
        self.statuses: list[tuple[int, str]] = []

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label))

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def post_merge_request_note(self, project, mr_iid, body):
        self.mr_notes.append((mr_iid, body))

    def create_merge_request(self, project, source_branch, target_branch, title, description, draft):
        mr = {
            "project": project, "source": source_branch, "target": target_branch,
            "title": title, "description": description, "draft": draft,
            "iid": self.mr_iid,
            "web_url": f"https://gitlab.com/{project}/-/merge_requests/{self.mr_iid}",
        }
        self.mrs.append(mr)
        return mr


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True

    def sent(self, fragment: str) -> bool:
        return any(fragment in m for m in self.messages)


def _run_commit_push(config, gitlab, telegram, repos, descriptions, *, ecc=None, secrets=None):
    """_test_commit_push avec tests/has_changes/commit/scan simulés. `ecc` est la
    valeur de run_ecc_checks (None : ECC désactivé, comme en config par défaut)."""
    import contextlib

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch(
            "opencode_pipeline.pipeline._test_with_autocorrect",
            side_effect=lambda *a, **k: AutocorrectOutcome(OK, 0, [], False),
        ))
        stack.enter_context(patch("opencode_pipeline.pipeline.has_changes", return_value=True))
        stack.enter_context(patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]))
        stack.enter_context(patch("opencode_pipeline.pipeline.scan_staged_secrets", return_value=secrets))
        stack.enter_context(patch("opencode_pipeline.pipeline.run_ecc_checks", return_value=ecc))
        stack.enter_context(patch("opencode_pipeline.pipeline.commit_and_push", return_value=OK))
        results = _test_commit_push(config, gitlab, telegram, repos, "feat_x", descriptions)
    return results


def test_commit_push_uses_the_ecc_commit_message_as_mr_title(config):
    gitlab = FakeGitLabMR()
    ecc = EccOutcome(notes=["NOTE-RELECTURE"], commit_message="feat(api): ajoute /ping",
                     security_done=True, security_verdict="PASS", review_done=True)
    results = _run_commit_push(config, gitlab, FakeTelegram(), ["todo-backend"], [_desc(1)], ecc=ecc)

    assert results[0]["status"] == "mr_created"
    assert gitlab.mrs[0]["title"] == f"{config.mr_draft_prefix}feat(api): ajoute /ping"
    assert "Tâche(s) liée(s)" in gitlab.mrs[0]["description"]
    assert "**PASS** ✅" in gitlab.mrs[0]["description"]
    assert "Relecture de code (ECC)" in gitlab.mrs[0]["description"]


def test_commit_push_keeps_the_auto_title_without_ecc(config):
    gitlab = FakeGitLabMR()
    results = _run_commit_push(config, gitlab, FakeTelegram(), ["todo-backend"], [_desc(1)])

    assert results[0]["status"] == "mr_created"
    assert gitlab.mrs[0]["title"] == f"{config.mr_draft_prefix}Auto: todo-backend - feat_x"
    assert "Revues automatiques" not in gitlab.mrs[0]["description"]
    assert gitlab.mr_notes == []


def test_commit_push_copies_the_ecc_reports_into_the_mr_notes(config):
    gitlab = FakeGitLabMR()
    ecc = EccOutcome(notes=["NOTE-RELECTURE", "NOTE-SECURITE"], commit_message="fix(auth): échappe l'entrée")
    _run_commit_push(config, gitlab, FakeTelegram(), ["todo-backend"], [_desc(1)], ecc=ecc)

    # La MR reçoit les rapports en notes de discussion, sur son iid, dans le projet du repo
    assert gitlab.mr_notes == [(42, "NOTE-RELECTURE"), (42, "NOTE-SECURITE")]
    # ... et l'issue les reçoit toujours (traçabilité côté demandeur)
    assert [(iid, body) for iid, body in gitlab.notes if body == "NOTE-RELECTURE"] == [(1, "NOTE-RELECTURE")]
    assert [(iid, body) for iid, body in gitlab.notes if body == "NOTE-SECURITE"] == [(1, "NOTE-SECURITE")]


def test_commit_push_posts_the_secret_note_in_the_mr_too(config):
    gitlab = FakeGitLabMR()
    secrets = SecretScanOutcome(blocked=None, note="🔑 **Secrets détectés** : 2 constats", findings=2, scanned=True)
    _run_commit_push(config, gitlab, FakeTelegram(), ["todo-backend"], [_desc(1)], secrets=secrets)

    assert gitlab.mr_notes == [(42, "🔑 **Secrets détectés** : 2 constats")]
    assert "Scan de secrets (gitleaks)" in gitlab.mrs[0]["description"]
    # La note part aussi sur l'issue, comme avant
    assert any(iid == 1 and "Secrets détectés" in body for iid, body in gitlab.notes)


def test_commit_push_posts_notes_on_the_reused_mr_of_a_resumed_issue(config):
    """Reprise (lot 32) : create_merge_request réutilise la MR ouverte existante
    (409) — ses notes de revue doivent arriver sur CETTE MR, pas ailleurs."""
    gitlab = FakeGitLabMR(mr_iid=77)   # iid d'une MR déjà ouverte
    ecc = EccOutcome(notes=["NOTE-NOUVELLE-REVUE"])
    _run_commit_push(config, gitlab, FakeTelegram(), ["todo-backend"], [_desc(1)], ecc=ecc)
    assert gitlab.mr_notes == [(77, "NOTE-NOUVELLE-REVUE")]


def test_commit_push_survives_an_mr_dict_without_iid(config):
    """Doubles de test anciens (et clients alternatifs) sans `iid` : aucun crash,
    aucune note de MR — le comportement historique est préservé."""
    gitlab = FakeGitLabMR()
    with patch.object(FakeGitLabMR, "create_merge_request", autospec=True) as fake_create:
        def create(self, project, source_branch, target_branch, title, description, draft):
            mr = {"web_url": "https://gitlab.com/p/-/merge_requests/1"}   # sans iid
            self.mrs.append(mr)
            return mr
        fake_create.side_effect = create
        ecc = EccOutcome(notes=["NOTE"])
        results = _run_commit_push(config, gitlab, FakeTelegram(), ["todo-backend"], [_desc(1)], ecc=ecc)
    assert results[0]["status"] == "mr_created"
    assert gitlab.mr_notes == []


def test_commit_push_never_posts_mr_notes_when_the_push_is_blocked(config):
    """Sécurité FAIL bloquante : rien n'est poussé, aucune MR n'existe, les
    conclusions restent sur l'issue (seul canal possible)."""
    gitlab = FakeGitLabMR()
    telegram = FakeTelegram()
    ecc = EccOutcome(notes=["NOTE-FAIL"], blocked="la revue de sécurité ECC a rendu VERDICT: FAIL")
    results = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], ecc=ecc)

    assert results[0]["status"] == "review_blocked"
    assert gitlab.mrs == [] and gitlab.mr_notes == []
    assert any(iid == 1 and "NOTE-FAIL" in body for iid, body in gitlab.notes)
    assert telegram.sent("Push bloqué")

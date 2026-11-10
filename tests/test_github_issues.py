"""Issues sur GitHub (ISSUE_TRACKER=github) : client, traduction vers le format GitLab, provenance, config."""
from __future__ import annotations

import pytest
import requests

from opencode_pipeline import config as cfg
from opencode_pipeline import issue_trust
from opencode_pipeline.forge import ForgeRouter
from opencode_pipeline.github_client import GitHubError
from opencode_pipeline.github_issues import GitHubIssues
from opencode_pipeline.gitlab_client import (
    IssueTextChangedError,
    issue_text_fingerprint,
    issue_to_task,
)

API = "https://api.github.com"
REPO = "/repos/acme/tasks"


class Resp:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code, self._p, self.headers = status, payload, headers or {}

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err


class Session:
    def __init__(self, script):
        self.script, self.calls, self.headers = script, [], {}

    def _go(self, method, url, **kw):
        path = url.replace(API, "")
        self.calls.append((method, path, kw))
        queue = self.script.get((method, path))
        if not queue:
            raise AssertionError(f"appel inattendu {method} {path}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kw): return self._go("get", url, **kw)
    def post(self, url, **kw): return self._go("post", url, **kw)
    def delete(self, url, **kw): return self._go("delete", url, **kw)


def gh(script, dry_run=False):
    c = GitHubIssues("ghp_" + "a" * 36, "acme/tasks", dry_run=dry_run)
    c._gh.session = Session(script)
    return c


def raw(n=12, labels=("status::todo", "repo::web"), body="## Description\nFaire X\n## Prompt\nAjoute Y", login="alice",
        uid=101, state="open", pr=False, title="Titre"):
    r = {"number": n, "title": title, "body": body, "labels": [{"name": x} for x in labels], "state": state,
         "user": {"login": login, "id": uid}, "html_url": f"https://github.com/acme/tasks/issues/{n}",
         "updated_at": "2026-11-06T10:00:00Z"}
    if pr:
        r["pull_request"] = {"url": "x"}
    return r


def graphql(nodes=(), last=None, total=None, errors=None):
    if errors:
        return Resp(200, {"errors": errors})
    return Resp(200, {"data": {"repository": {"issue": {
        "lastEditedAt": last, "editor": None,
        "userContentEdits": {"totalCount": len(nodes) if total is None else total, "nodes": list(nodes)}}}}})


# --- lecture -----------------------------------------------------------------------------------------------------
def test_issue_feeds_the_existing_task_parser():
    task = issue_to_task(GitHubIssues._as_issue(raw()))
    assert task["row_number"] == 12 and task["Repo"] == "web" and task["Author"] == "alice"
    assert task["Description"] == "Faire X" and task["Prompt"] == "Ajoute Y" and task["AuthorId"] == 101


def test_list_todo_skips_pull_requests_and_filters_by_label():
    c = gh({("get", f"{REPO}/issues"): [Resp(200, [raw(1), raw(2, pr=True), raw(3)])]})
    got = c.list_todo_issues("ignored")
    assert [i["iid"] for i in got] == [1, 3]
    _m, _p, kw = c._gh.session.calls[0]
    assert kw["params"]["labels"] == "status::todo" and kw["params"]["state"] == "open"


def test_updated_before_filters_client_side():
    old, new = raw(1), raw(2)
    new["updated_at"] = "2026-11-08T10:00:00Z"
    c = gh({("get", f"{REPO}/issues"): [Resp(200, [old, new])]})
    assert [i["iid"] for i in c.list_issues_by_label("p", "status::in_progress", "2026-11-07T00:00:00Z")] == [1]


def test_closed_and_deleted_author_are_mapped():
    assert GitHubIssues._as_issue(raw(state="closed"))["state"] == "closed"
    gone = raw()
    gone["user"] = None
    assert GitHubIssues._as_issue(gone)["author"]["state"] == "blocked"


def test_get_issue_404_and_pull_request_are_none():
    c = gh({("get", f"{REPO}/issues/5"): [Resp(404)], ("get", f"{REPO}/issues/6"): [Resp(200, raw(6, pr=True))],
            ("get", f"{REPO}/issues/7"): [Resp(200, raw(7))]})
    assert c.get_issue("p", 5) is None and c.get_issue("p", 6) is None and c.get_issue("p", 7)["iid"] == 7


def test_list_fails_closed_on_network_error():
    c = gh({("get", f"{REPO}/issues"): [requests.ConnectionError("boom")]})
    with pytest.raises(requests.ConnectionError):
        c.list_todo_issues("p")


# --- provenance --------------------------------------------------------------------------------------------------
def _events():
    return [
        {"id": 1, "event": "labeled", "label": {"name": "status::todo"}, "actor": {"login": "alice", "id": 101},
         "created_at": "2026-11-06T09:00:00Z"},
        {"id": 2, "event": "unlabeled", "label": {"name": "status::error"}, "actor": {"login": "bot", "id": 9},
         "created_at": "2026-11-06T09:01:00Z"},
        {"id": 3, "event": "renamed", "actor": {"login": "alice", "id": 101}, "created_at": "2026-11-06T09:02:00Z"},
        {"id": 4, "event": "assigned", "actor": {"login": "alice"}, "created_at": "2026-11-06T09:03:00Z"},
    ]


def test_label_events_and_system_notes_feed_issue_trust():
    edits = [{"createdAt": "2026-11-06T09:05:00Z", "editor": {"login": "alice", "databaseId": 101}}]
    c = gh({("get", f"{REPO}/issues/12/events"): [Resp(200, _events())], ("post", "/graphql"): [graphql(edits, "x")]})
    events, notes = c.list_label_events("p", 12), c.list_system_notes("p", 12)
    assert [(e["action"], e["label"]["name"]) for e in events] == [("add", "status::todo"), ("remove", "status::error")]
    assert [n["body"] for n in notes] == ["changed title", "changed the description"]
    names, ids = issue_trust.parse_allowlist(["alice"])
    assert issue_trust.provenance_problem(events, notes, names, ids) is None
    names, ids = issue_trust.parse_allowlist(["id:101"])
    assert issue_trust.provenance_problem(events, notes, names, ids) is None


def test_description_edited_by_someone_else_is_rejected():
    edits = [{"createdAt": "2026-11-06T09:05:00Z", "editor": {"login": "mallory", "databaseId": 666}}]
    c = gh({("get", f"{REPO}/issues/12/events"): [Resp(200, [])], ("post", "/graphql"): [graphql(edits, "x")]})
    names, ids = issue_trust.parse_allowlist(["alice"])
    reason = issue_trust.provenance_problem(c.list_label_events("p", 12), c.list_system_notes("p", 12), names, ids)
    assert reason and "mallory" in reason


def test_todo_added_by_someone_else_is_rejected():
    ev = [{"id": 1, "event": "labeled", "label": {"name": "status::todo"}, "actor": {"login": "mallory", "id": 6},
           "created_at": "2026-11-06T09:00:00Z"}]
    c = gh({("get", f"{REPO}/issues/12/events"): [Resp(200, ev)]})
    names, ids = issue_trust.parse_allowlist(["alice"])
    assert "mallory" in issue_trust.provenance_problem(c.list_label_events("p", 12), [], names, ids)


def test_incomplete_or_unreadable_history_fails_closed():
    for gql in (graphql(errors=[{"message": "x"}]), graphql([], "2026-11-06T09:00:00Z"),
                graphql([{"createdAt": "t", "editor": None}], "x", total=150)):
        c = gh({("get", f"{REPO}/issues/12/events"): [Resp(200, [])], ("post", "/graphql"): [gql]})
        with pytest.raises(GitHubError):
            c.list_system_notes("p", 12)


def test_deleted_editor_is_never_trusted():
    edits = [{"createdAt": "2026-11-06T09:05:00Z", "editor": None}]
    c = gh({("get", f"{REPO}/issues/12/events"): [Resp(200, [])], ("post", "/graphql"): [graphql(edits, "x")]})
    names, ids = issue_trust.parse_allowlist(["alice"])
    assert issue_trust.provenance_problem([], c.list_system_notes("p", 12), names, ids)


# --- écriture ----------------------------------------------------------------------------------------------------
def test_set_status_adds_then_removes_and_tolerates_404():
    c = gh({("post", f"{REPO}/issues/12/labels"): [Resp(200, [])],
            ("delete", f"{REPO}/issues/12/labels/status%3A%3Atodo"): [Resp(200, [])],
            ("delete", f"{REPO}/issues/12/labels/status%3A%3Aerror"): [Resp(404)]})
    c.set_status("p", 12, "status::in_progress", ["status::todo", "status::error", "status::in_progress"])
    calls = c._gh.session.calls
    assert calls[0][0] == "post" and calls[0][2]["json"] == {"labels": ["status::in_progress"]}
    assert [m for m, _p, _k in calls] == ["post", "delete", "delete"]


def test_set_status_confirmed_checks_labels_state_and_text():
    issue = raw(12, labels=("status::in_progress",))
    fp = issue_text_fingerprint(GitHubIssues._as_issue(issue))
    script = {("post", f"{REPO}/issues/12/labels"): [Resp(200, [])],
              ("delete", f"{REPO}/issues/12/labels/status%3A%3Atodo"): [Resp(200, [])],
              ("get", f"{REPO}/issues/12"): [Resp(200, issue)]}
    gh(script).set_status_confirmed("p", 12, "status::in_progress", ["status::todo"], fp)
    with pytest.raises(IssueTextChangedError):
        gh(script).set_status_confirmed("p", 12, "status::in_progress", ["status::todo"], "autre-empreinte")
    stale = {**script, ("get", f"{REPO}/issues/12"): [Resp(200, raw(12, labels=("status::todo",)))]}
    with pytest.raises(GitHubError):
        gh(stale).set_status_confirmed("p", 12, "status::in_progress", ["status::todo"])


def test_post_note_redacts_and_truncates():
    c = gh({("post", f"{REPO}/issues/12/comments"): [Resp(201, {})]})
    c.post_note("p", 12, "token ghp_" + "b" * 36 + " status::todo " + "x" * 70000)
    body = c._gh.session.calls[0][2]["json"]["body"]
    assert "ghp_" not in body and len(body) <= 60001 and body.endswith("_(commentaire tronqué)_")


def test_dry_run_writes_nothing():
    c = gh({}, dry_run=True)
    c.set_status("p", 12, "status::in_progress", ["status::todo"])
    c.post_note("p", 12, "x")
    assert c.upload_png("p", "e2e-issue-12-1.png", b"x") == "" and c._gh.session.calls == []


def test_upload_png_is_not_supported():
    with pytest.raises(GitHubError):
        gh({}).upload_png("p", "e2e-issue-12-1.png", b"\x89PNG\r\n\x1a\n")


def test_invalid_issue_numbers_and_repo_never_reach_the_network():
    c = gh({})
    for bad in (0, -1, True, "3"):
        with pytest.raises(GitHubError):
            c.set_status("p", bad, "a", [])
    for repo in ("", "acme", "a/b/c", "../x"):
        with pytest.raises(ValueError):
            GitHubIssues("t", repo)
    assert c._gh.session.calls == []


# --- aiguillage et configuration ---------------------------------------------------------------------------------
class _Code:
    def __init__(self):
        self.calls = []

    def create_merge_request(self, *a):
        self.calls.append(a)
        return {"web_url": "https://github.com/acme/web/pull/3", "iid": 3}


def test_router_sends_issue_calls_to_github_issues_and_code_calls_to_the_forge():
    issues, code = gh({("post", f"{REPO}/issues/12/comments"): [Resp(201, {})]}), _Code()
    router = ForgeRouter(None, code, {"ns/web": "acme/web"}, issues=issues)
    router.post_note("ignored", 12, "ok")
    assert router.create_merge_request("ns/web", "b", "main", "t", "d", False)["iid"] == 3
    assert issues._gh.session.calls[0][1] == f"{REPO}/issues/12/comments"


def _config(monkeypatch, **env):
    for k in ("ISSUE_TRACKER", "GITHUB_ISSUES_REPO", "GITHUB_REPOS", "GITHUB_TOKEN", "GITLAB_REPOS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return cfg.Config()


def test_config_links_and_needs_gitlab(monkeypatch):
    c = _config(monkeypatch)
    assert c.issue_tracker == "gitlab" and c.needs_gitlab
    c = _config(monkeypatch, ISSUE_TRACKER="github", GITHUB_ISSUES_REPO="acme/tasks", GITLAB_REPOS="web:node,api:node",
                GITHUB_REPOS="web")
    assert c.issue_url(7) == "https://github.com/acme/tasks/issues/7" and c.needs_gitlab   # api reste sur GitLab
    c = _config(monkeypatch, ISSUE_TRACKER="github", GITHUB_ISSUES_REPO="acme/tasks", GITLAB_REPOS="web:node",
                GITHUB_REPOS="web")
    assert not c.needs_gitlab
    c = _config(monkeypatch, GITLAB_REPOS="web:node", GITHUB_REPOS="web")
    assert c.needs_gitlab   # issues sur GitLab : le jeton reste requis


def test_check_github_issues(monkeypatch):
    from opencode_pipeline import config_check
    assert config_check.check_github_issues(_config(monkeypatch)) == []
    assert "GITHUB_ISSUES_REPO" in config_check.check_github_issues(_config(monkeypatch, ISSUE_TRACKER="github"))[0].detail
    base = dict(ISSUE_TRACKER="github", GITHUB_ISSUES_REPO="acme/tasks")
    assert "GITHUB_TOKEN" in config_check.check_github_issues(_config(monkeypatch, **base))[0].detail

    def fake(self, method, path, **kw):
        if path == "/user":
            return Resp(200, {"login": "bot"})
        return Resp(200, {"has_issues": True, "permissions": {"push": True}})
    monkeypatch.setattr(GitHubIssues, "_request", fake)
    res = config_check.check_github_issues(_config(monkeypatch, GITHUB_TOKEN="t", **base))
    assert all(r.ok for r in res) and any("bot" in r.detail for r in res)
    monkeypatch.setattr(GitHubIssues, "_request", lambda self, m, p, **k: Resp(401))
    assert any(not r.ok and "401" in r.detail for r in config_check.check_github_issues(_config(monkeypatch, GITHUB_TOKEN="t", **base)))


def test_gitlab_checks_are_skipped_when_gitlab_is_not_used(monkeypatch):
    from opencode_pipeline import config_check, startup_check
    c = _config(monkeypatch, ISSUE_TRACKER="github", GITHUB_ISSUES_REPO="acme/tasks", GITLAB_REPOS="web:node",
                GITHUB_REPOS="web")
    assert config_check.check_gitlab_token(c).ok and "non utilisé" in config_check.check_gitlab_token(c).detail
    assert "GitHub" in config_check.check_gitlab_project(c, token_ok=False).detail
    assert startup_check.check_gitlab_readonly(c) == []

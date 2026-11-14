"""Issues sur Jira : client, traduction vers le format GitLab, provenance, aiguillage, config."""
from __future__ import annotations

import pytest
import requests

from opencode_pipeline import config as cfg
from opencode_pipeline import issue_trust
from opencode_pipeline.forge import ForgeRouter
from opencode_pipeline.gitlab_client import IssueTextChangedError, issue_to_task
from opencode_pipeline.hardening import SECRET_ENV_VARS
from opencode_pipeline.jira_client import (
    JiraClient,
    JiraError,
    markdown_to_wiki,
    normalize_jira_url,
    wiki_to_markdown,
)

BASE = "https://acme.atlassian.net"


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
        self.script, self.calls, self.headers, self.auth = script, [], {}, None

    def _go(self, method, url, **kw):
        path = url.replace(BASE, "")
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
    def put(self, url, **kw): return self._go("put", url, **kw)


def jira(script, email="me@acme.io", dry_run=False):
    c = JiraClient(BASE, "VID", "tok-secret-123", email, dry_run=dry_run)
    c.session = Session(script)
    return c


def raw(n=12, labels=("status::todo", "repo::web"), desc="h2. Description\nFaire X\nh2. Prompt\nAjoute {{foo}}", reporter="acc-1",
        status_cat="indeterminate", active=True, summary="Titre"):
    return {"key": f"VID-{n}", "fields": {"summary": summary, "description": desc, "labels": list(labels),
            "status": {"statusCategory": {"key": status_cat}}, "reporter": {"accountId": reporter, "active": active},
            "updated": "2026-11-06T10:00:00.000+0000"}}


# --- texte -------------------------------------------------------------------------------------------------------
def test_wiki_description_feeds_the_existing_section_parser():
    issue = JiraClient(BASE, "VID", "t", "e")._as_issue(raw())
    task = issue_to_task(issue)
    assert task["Description"] == "Faire X" and "Ajoute `foo`" in task["Prompt"]
    assert task["row_number"] == 12 and task["Repo"] == "web" and task["Author"] == "acc-1"


def test_wiki_code_blocks_become_fences():
    assert wiki_to_markdown("{code:js}\nlet a = 1;\n{code}") == "```js\nlet a = 1;\n```"


def test_markdown_to_wiki():
    md = "## Titre\n- a\n  - b\n1. un\n**gras** `code` [lien](https://x.io/a)\n```py\nprint({code})\n```\n{macro}"
    out = markdown_to_wiki(md)
    assert "h2. Titre" in out and "* a" in out and "** b" in out and "# un" in out
    assert "*gras* {{code}} [lien|https://x.io/a]" in out
    assert "{code:py}\nprint({ code })\n{code}" in out
    assert "\\{macro}" in out   # accolade échappée hors code


def test_markdown_image_becomes_attachment_reference():
    assert markdown_to_wiki("![Capture E2E — 1](/e2e-issue-5-1.png)") == "!e2e-issue-5-1.png!"


def test_url_and_key_validation():
    assert normalize_jira_url("https://acme.atlassian.net/") == BASE
    for bad in ("http://acme.atlassian.net", "https://u:p@acme.atlassian.net", "acme", "https://acme.net/?x=1"):
        with pytest.raises(ValueError):
            normalize_jira_url(bad)
    with pytest.raises(ValueError):
        JiraClient(BASE, "vid;x", "t")


# --- recherche ----------------------------------------------------------------------------------------------------
def test_cloud_search_uses_token_pagination_and_requests_fields():
    c = jira({("get", "/rest/api/2/search/jql"): [Resp(200, {"issues": [raw(1)], "nextPageToken": "T2"}),
                                                  Resp(200, {"issues": [raw(2)], "isLast": True})]})
    issues = c.list_todo_issues("ignored")
    assert [i["iid"] for i in issues] == [1, 2]
    first, second = c.session.calls[0][2]["params"], c.session.calls[1][2]["params"]
    assert 'labels = "status::todo"' in first["jql"] and "statusCategory != Done" in first["jql"] and "project = VID" in first["jql"]
    assert "summary" in first["fields"] and "nextPageToken" not in first and second["nextPageToken"] == "T2"


def test_data_center_search_uses_offset_and_bearer():
    c = jira({("get", "/rest/api/2/search"): [Resp(200, {"issues": [raw(1)], "total": 1})]}, email="")
    assert not c.cloud
    real = JiraClient(BASE, "VID", "tok-secret-123", "")
    assert real.session.auth is None and real.session.headers["Authorization"] == "Bearer tok-secret-123"
    assert JiraClient(BASE, "VID", "tok", "me@x.io").session.auth == ("me@x.io", "tok")
    assert [i["iid"] for i in c.list_todo_issues("x")] == [1]


def test_updated_before_and_jql_quoting():
    c = jira({("get", "/rest/api/2/search/jql"): [Resp(200, {"issues": [], "isLast": True})]})
    c.list_issues_by_label("x", 'a"b', updated_before="2026-10-04T10:00:00Z")
    jql = c.session.calls[0][2]["params"]["jql"]
    assert '"a\\"b"' in jql and 'updated < "2026-10-04 10:00"' in jql


def test_search_fails_closed():
    assert_raises(JiraError, lambda: jira({("get", "/rest/api/2/search/jql"): [Resp(200, {"issues": "x"})]}).list_todo_issues("x"))
    assert_raises(requests.HTTPError, lambda: jira({("get", "/rest/api/2/search/jql"): [Resp(401)]}).list_todo_issues("x"))
    assert_raises(JiraError, lambda: jira({("get", "/rest/api/2/search/jql"): [Resp(302)]}).list_todo_issues("x"))


def assert_raises(exc, fn):
    try:
        fn()
    except exc:
        return
    raise AssertionError("exception attendue")


def test_closed_and_blocked_are_mapped():
    c = jira({})
    assert c._as_issue(raw(status_cat="done"))["state"] == "closed"
    assert c._as_issue(raw(active=False))["author"]["state"] == "blocked"


def test_get_issue_404_is_none():
    assert jira({("get", "/rest/api/2/issue/VID-9"): [Resp(404)]}).get_issue("x", 9) is None
    assert jira({("get", "/rest/api/2/issue/VID-9"): [Resp(200, raw(9))]}).get_issue("x", 9)["iid"] == 9


# --- provenance ---------------------------------------------------------------------------------------------------
def history(i, who, created, items):
    return {"id": str(i), "author": {"accountId": who}, "created": created, "items": items}


def changelog(histories, total=None):
    return {"key": "VID-12", "changelog": {"histories": histories, "total": total if total is not None else len(histories)}}


def test_label_events_and_system_notes_feed_issue_trust():
    hs = [history(1, "acc-1", "2026-11-06T10:00:00.000+0000", [{"field": "labels", "fromString": "repo::web", "toString": "repo::web status::todo"}]),
          history(2, "evil", "2026-11-06T11:00:00.000+0000", [{"field": "description"}]),
          history(3, "acc-1", "2026-11-06T12:00:00.000+0000", [{"field": "summary"}])]
    c = jira({("get", "/rest/api/2/issue/VID-12"): [Resp(200, changelog(hs))]})
    events, notes = c.list_label_events("x", 12), c.list_system_notes("x", 12)
    assert [(e["action"], e["label"]["name"], e["user"]["username"]) for e in events] == [("add", "status::todo", "acc-1")]
    assert [n["body"] for n in notes] == ["changed the description", "changed title"] and all(n["system"] for n in notes)
    names, ids = issue_trust.parse_allowlist(["acc-1"])
    assert "evil" in issue_trust.provenance_problem(events, notes, names, ids)
    assert issue_trust.provenance_problem(events, notes[1:], names, ids) is None


def test_todo_added_by_someone_else_is_rejected():
    hs = [history(1, "intruder", "2026-11-06T10:00:00.000+0000", [{"field": "labels", "fromString": "", "toString": "status::todo"}])]
    c = jira({("get", "/rest/api/2/issue/VID-12"): [Resp(200, changelog(hs))]})
    names, ids = issue_trust.parse_allowlist(["acc-1"])
    assert "intruder" in issue_trust.provenance_problem(c.list_label_events("x", 12), [], names, ids)


def test_long_history_is_paginated_and_incomplete_history_fails_closed():
    first = [history(1, "a", "2026-11-06T10:00:00.000+0000", [])]
    more = {"values": [history(2, "a", "2026-11-06T10:00:01.000+0000", [])]}
    c = jira({("get", "/rest/api/2/issue/VID-12"): [Resp(200, changelog(first, total=2))],
              ("get", "/rest/api/2/issue/VID-12/changelog"): [Resp(200, more)]})
    assert len(c._histories(12)) == 2
    c = jira({("get", "/rest/api/2/issue/VID-12"): [Resp(200, changelog(first, total=2))],
              ("get", "/rest/api/2/issue/VID-12/changelog"): [Resp(200, {"values": []})]})
    assert_raises(JiraError, lambda: c._histories(12))


def test_timestamps_are_normalised_to_utc():
    hs = [history(1, "a", "2026-11-06T10:00:00.000+0100", [{"field": "description"}])]
    c = jira({("get", "/rest/api/2/issue/VID-12"): [Resp(200, changelog(hs))]})
    assert c.list_system_notes("x", 12)[0]["created_at"] == "2026-11-06T09:00:00Z"


# --- écriture -----------------------------------------------------------------------------------------------------
def test_set_status_uses_label_operations_in_one_request():
    c = jira({("put", "/rest/api/2/issue/VID-12"): [Resp(204)]})
    c.set_status("x", 12, "status::in_progress", ["status::todo", "status::in_progress"])
    assert c.session.calls[0][2]["json"] == {"update": {"labels": [{"remove": "status::todo"}, {"add": "status::in_progress"}]}}


def test_set_status_confirmed_checks_labels_state_and_text():
    issue = raw(labels=("status::in_progress",), desc="h2. Prompt\nX")
    fp = issue_to_task(JiraClient(BASE, "VID", "t", "e")._as_issue(raw(labels=("status::todo",), desc="h2. Prompt\nX")))["TextFingerprint"]
    ok = jira({("put", "/rest/api/2/issue/VID-12"): [Resp(204)], ("get", "/rest/api/2/issue/VID-12"): [Resp(200, issue)]})
    ok.set_status_confirmed("x", 12, "status::in_progress", ["status::todo"], expected_text_fingerprint=fp)
    changed = jira({("put", "/rest/api/2/issue/VID-12"): [Resp(204)],
                    ("get", "/rest/api/2/issue/VID-12"): [Resp(200, raw(labels=("status::in_progress",), desc="h2. Prompt\nAUTRE"))]})
    assert_raises(IssueTextChangedError, lambda: changed.set_status_confirmed("x", 12, "status::in_progress", ["status::todo"], expected_text_fingerprint=fp))
    wrong = jira({("put", "/rest/api/2/issue/VID-12"): [Resp(204)],
                  ("get", "/rest/api/2/issue/VID-12"): [Resp(200, raw(labels=("status::todo",)))]})
    assert_raises(JiraError, lambda: wrong.set_status_confirmed("x", 12, "status::in_progress", ["status::todo"]))
    closed = jira({("put", "/rest/api/2/issue/VID-12"): [Resp(204)],
                   ("get", "/rest/api/2/issue/VID-12"): [Resp(200, raw(labels=("status::in_progress",), status_cat="done"))]})
    assert_raises(JiraError, lambda: closed.set_status_confirmed("x", 12, "status::in_progress", ["status::todo"]))


def test_post_note_converts_redacts_and_truncates():
    c = jira({("post", "/rest/api/2/issue/VID-12/comment"): [Resp(201, {})]})
    c.post_merge_request_note = None   # le client Jira n'a pas de méthode « code »
    c.post_note("x", 12, "## Rapport\n**ok** tok-secret-123 " + "x" * 40000)
    body = c.session.calls[0][2]["json"]["body"]
    assert body.startswith("h2. Rapport\n*ok*") and "tok-secret-123" not in body and len(body) <= 32000


def test_dry_run_writes_nothing():
    c = jira({}, dry_run=True)
    c.set_status("x", 1, "a", [])
    c.post_note("x", 1, "n")
    assert c.upload_png("x", "e2e-issue-1-1.png", b"") == ""
    assert c.session.calls == []


def test_upload_png_targets_the_issue_in_the_file_name():
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    c = jira({("post", "/rest/api/2/issue/VID-5/attachments"): [Resp(200, [])]})
    assert c.upload_png("x", "e2e-issue-5-2.png", png) == "/e2e-issue-5-2.png"
    assert c.session.calls[0][2]["headers"] == {"X-Atlassian-Token": "no-check"}
    for name, data in (("evil.png", png), ("e2e-issue-5-9.png", png), ("e2e-issue-5-1.png", b"nope")):
        assert_raises(
            JiraError,
            lambda name=name, data=data: c.upload_png("x", name, data),
        )


def test_invalid_issue_numbers_never_reach_the_network():
    c = jira({})
    for bad in (0, -1, True, "12"):
        assert_raises(JiraError, lambda bad=bad: c.set_status("x", bad, "a", []))


# --- aiguillage et config -------------------------------------------------------------------------------------------
class Spy:
    def __init__(self): self.calls = []
    def __getattr__(self, attr):
        def f(*a, **k):
            self.calls.append((attr, a))
            return [] if attr.startswith("list") else None
        return f
    def current_username(self): return "me"


def test_router_sends_issue_calls_to_jira_and_code_calls_to_the_forge():
    gl, gh, jr = Spy(), Spy(), Spy()
    r = ForgeRouter(gl, gh, {"ns/web": "acme/web"}, issues=jr)
    r.list_todo_issues("t")
    r.set_status("t", 1, "a", [])
    r.post_note("t", 1, "n")
    r.current_username()

    r.create_merge_request("ns/api", "b", "main", "t", "d", False)
    r.create_merge_request("ns/web", "b", "main", "t", "d", False)
    assert [c[0] for c in jr.calls] == ["list_todo_issues", "set_status", "post_note"]
    assert [c[0] for c in gl.calls] == ["create_merge_request"] and [c[0] for c in gh.calls] == ["create_merge_request"]


def test_router_uses_the_code_forge_account_for_the_mr_author_filter():
    gl, jr = Spy(), Spy()
    gl.current_username = lambda: "gitlab-bot"
    r = ForgeRouter(gl, None, {}, issues=jr)
    r.list_open_merge_requests("ns/api", "main", "jira-account-id")
    assert gl.calls[0][1] == ("ns/api", "main", "gitlab-bot")


def test_config_defaults_and_links(monkeypatch):
    for k in ("ISSUE_TRACKER", "JIRA_URL", "JIRA_PROJECT", "JIRA_EMAIL", "JIRA_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    c = cfg.Config()
    assert c.issue_tracker == "gitlab" and "/-/issues/7" in c.issue_url(7)
    monkeypatch.setenv("ISSUE_TRACKER", " Jira ")
    monkeypatch.setenv("JIRA_URL", BASE + "/")
    monkeypatch.setenv("JIRA_PROJECT", "VID")
    c = cfg.Config()
    assert c.issue_tracker == "jira" and c.issue_url(7) == f"{BASE}/browse/VID-7"


def test_jira_token_is_a_secret():
    assert "JIRA_TOKEN" in SECRET_ENV_VARS
    from opencode_pipeline.git_ops import redact_text
    assert "ATATT3xFfGF0" not in redact_text("x ATATT3xFfGF0" + "A" * 40 + " y")


def _config(monkeypatch, **env):
    for k in ("ISSUE_TRACKER", "JIRA_URL", "JIRA_PROJECT", "JIRA_EMAIL", "JIRA_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return cfg.Config()


def test_check_jira(monkeypatch):
    from opencode_pipeline import config_check
    assert config_check.check_jira(_config(monkeypatch)) == []
    assert not config_check.check_jira(_config(monkeypatch, ISSUE_TRACKER="unknown_tracker"))[0].ok
    assert "JIRA_TOKEN" in config_check.check_jira(_config(monkeypatch, ISSUE_TRACKER="jira", JIRA_URL=BASE, JIRA_PROJECT="VID"))[0].detail

    def fake(self, method, path, **kw):
        return Resp(200, {"displayName": "Bot"} if path.endswith("myself") else {"key": "VID"})
    monkeypatch.setattr(JiraClient, "_request", fake)
    res = config_check.check_jira(_config(monkeypatch, ISSUE_TRACKER="jira", JIRA_URL=BASE, JIRA_PROJECT="VID", JIRA_TOKEN="t", JIRA_EMAIL="e@x.io"))
    assert all(r.ok for r in res) and any("Cloud" in r.detail for r in res)
    monkeypatch.setattr(JiraClient, "_request", lambda self, m, p, **k: Resp(401))
    res = config_check.check_jira(_config(monkeypatch, ISSUE_TRACKER="jira", JIRA_URL=BASE, JIRA_PROJECT="VID", JIRA_TOKEN="t"))
    assert any(not r.ok and "401" in r.detail for r in res)


def test_gitlab_project_check_is_skipped_for_jira(monkeypatch):
    from opencode_pipeline import config_check
    res = config_check.check_gitlab_project(_config(monkeypatch, ISSUE_TRACKER="jira"), token_ok=False)
    assert res.ok and "Jira" in res.detail

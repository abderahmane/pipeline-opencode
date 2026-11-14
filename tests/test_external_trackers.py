"""No external credentials or network: contract tests for the five new task sources."""
from __future__ import annotations

from dataclasses import replace

import pytest
import requests

from opencode_pipeline import statuses
from opencode_pipeline.config import Config
from opencode_pipeline.config_check import check_external_tracker
from opencode_pipeline.gitlab_client import IssueTextChangedError, issue_to_task
from opencode_pipeline.task_trackers import (
    AsanaTracker,
    AzureBoardsTracker,
    ClickUpTracker,
    LinearTracker,
    TaskTrackerError,
    TrelloTracker,
    make_tracker,
)


class Response:
    def __init__(self, data, status=200):
        self.data = data
        self.status_code = status

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            exc = requests.HTTPError("API call failed")
            exc.response = self
            raise exc


def fake(client, mapping):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        for needle, response in mapping.items():
            if needle in url:
                return Response(response) if not callable(response) else response(method, url, kwargs)
        raise AssertionError((method, url, kwargs))

    client.session.request = request
    return calls


@pytest.fixture
def item():
    return {"iid": 42, "title": "Correction API", "description": "## Prompt\nCorriger la route", "labels": [
        statuses.TODO, "repo::backend"], "state": "opened", "author": {"username": "alice", "state": "active"},
        "web_url": "", "updated_at": "2026-11-12T01:00:00Z", "milestone": None}


def test_linear_graphql_conversion_and_dry_run():
    c = LinearTracker("fake-key", "ENG", "team-uuid", dry_run=True)
    entries = [{"identifier": "ENG-42", "title": "Correction API", "description": "## Prompt\nCorriger",
                "labels": {"nodes": [{"name": statuses.TODO}, {"name": "repo::backend"}]},
                "creator": {"name": "Alice"}, "team": {"id": "team-uuid"}, "state": {"type": "started"}, "url": "https://linear.app/issue/ENG-42"}]
    calls = fake(c, {"/graphql": {"data": {"issues": {"nodes": entries,
                               "pageInfo": {"hasNextPage": False}}}}})
    tasks = c.list_todo_issues("unused")
    assert len(tasks) == 1 and tasks[0]["iid"] == 42
    assert issue_to_task(tasks[0])["Repo"] == "backend"
    c.set_status("", 42, statuses.IN_PROGRESS, [statuses.TODO])
    c.post_note("", 42, "message")
    assert len(calls) == 1
    assert calls[0][2]["allow_redirects"] is False
    assert calls[0][2]["json"]["variables"]["team"] == "team-uuid"


def test_linear_graphql_errors_fail_closed():
    c = LinearTracker("fake-key", "ENG", "uuid")
    fake(c, {"/graphql": {"data": {"issues": {}}, "errors": [{"message": "nope"}]}})
    with pytest.raises(TaskTrackerError):
        c.list_todo_issues("unused")


def test_linear_graphql_malformed_data_fails_closed():
    c = LinearTracker("fake-key", "ENG", "uuid")
    fake(c, {"/graphql": {"data": None}})
    with pytest.raises(TaskTrackerError, match="GraphQL Linear invalide"):
        c.list_todo_issues("unused")


def test_azure_boards_wiql_and_revision_checked():
    c = AzureBoardsTracker("fake-pat", "my-org", "my-project")
    raw = {"id": 42, "rev": 7, "fields": {"System.Title": "Work item", "System.Description": "## Prompt\nFix",
                 "System.Tags": statuses.TODO + "; repo::backend", "System.CreatedBy": {"uniqueName": "alice"},
                 "System.State": "Active"}}
    calls = fake(c, {"/_apis/wit/wiql": {"workItems": [{"id": 42}]},
                     "/_apis/wit/workitems?": {"value": [raw]},
                     "/_apis/wit/workitems/42": raw,
                     "/_apis/wit/workitems": {"value": [raw]}})
    tasks = c.list_todo_issues("")
    assert tasks[0]["iid"] == 42 and tasks[0]["labels"] == [statuses.TODO, "repo::backend"]
    c.set_status("", 42, statuses.IN_PROGRESS, [statuses.TODO])
    ops = [v[2]["json"] for v in calls if v[0] == "PATCH"]
    assert ops[0][0] == {"op": "test", "path": "/rev", "value": 7}
    assert ops[0][1]["value"] == f"repo::backend; {statuses.IN_PROGRESS}"
    c.post_note("", 42, "Vérification")
    assert any(v[0] == "POST" and v[1].endswith("/comments")
               and v[2]["params"]["api-version"] == "7.1-preview.4" for v in calls)
    assert "authorization" not in str(calls).lower()


def test_trello_card_labels_and_auth_header():
    board = "0123456789abcdef01234567"
    card_id = "ab1234567890abcdef123456"
    c = TrelloTracker("fake-token", "key", board)
    raw = {"id": card_id, "idBoard": board, "name": "Card", "desc": "## Prompt\nCode",
           "labels": [{"id": "l1", "name": statuses.TODO}, {"id": "l2", "name": "repo::backend"}],
           "creator": {"username": "alice"}}
    calls = fake(c, {f"/boards/{board}/cards": [raw], "/actions": [{"memberCreator": {"username": "alice"}}],
                     f"/boards/{board}/labels": [{"id": "l1", "name": statuses.TODO},
                                                 {"id": "l2", "name": "repo::backend"},
                                                 {"id": "l3", "name": statuses.IN_PROGRESS}],
                     f"/cards/{card_id}": raw})
    issue = c.list_todo_issues("")[0]
    assert issue["iid"] == int(card_id, 16) and issue["author"]["username"] == "alice"
    c.set_status("", issue["iid"], statuses.IN_PROGRESS, [statuses.TODO])
    assert any(method == "PUT" and details["json"] == {"idLabels": "l2,l3"}
               for method, _, details in calls)
    assert c.session.headers["Authorization"].startswith("OAuth ")
    assert all("fake-token" not in url for _, url, _ in calls)


def test_asana_tags_and_comment():
    tags = {s: str(i) for i, s in enumerate(statuses.LABELS.all, start=100)}
    c = AsanaTracker("fake-token", "123", tags)
    task = {"gid": "765", "name": "Patch", "notes": "## Prompt\nCode", "completed": False,
            "tags": [{"gid": "100", "name": statuses.TODO}, {"gid": "999", "name": "repo::backend"}],
            "projects": [{"gid": "123"}],
            "created_by": {"name": "Alice"}}
    calls = fake(c, {"/projects/123/tasks": {"data": [task]},
                     "/tasks/765/addTag": {"data": {}},
                     "/tasks/765/removeTag": {"data": {}},
                     "/tasks/765/stories": {"data": {}},
                     "/tasks/765": {"data": task}})
    issue = c.list_todo_issues("")[0]
    assert issue["iid"] == 765 and issue["labels"][1] == "repo::backend"
    c.set_status("", 765, statuses.IN_PROGRESS, [statuses.TODO])
    c.post_note("", 765, "Salut")
    assert [method for method, url, _ in calls if url.endswith("/addTag") or url.endswith("/removeTag")] == ["POST", "POST"]
    assert any(url.endswith("/stories") for _, url, _ in calls)


def test_asana_missing_task_data_fails_closed_before_writing():
    tags = {s: str(i) for i, s in enumerate(statuses.LABELS.all, start=100)}
    c = AsanaTracker("fake-token", "123", tags)
    calls = fake(c, {"/tasks/765": {"data": None}})
    with pytest.raises(TaskTrackerError, match="Réponse Asana invalide"):
        c._replace_labels(765, {"labels": [statuses.TODO]}, [statuses.IN_PROGRESS])
    assert [method for method, _, _ in calls] == ["GET"]


def test_clickup_roundtrip_tags_and_comment():
    c = ClickUpTracker("fake-token", "123")
    raw = {"id": "86abc", "name": "Patch", "description": "## Prompt\nCode", "tags": [
        {"name": statuses.TODO}, {"name": "repo::backend"}], "creator": {"username": "alice"},
        "list": {"id": "123"}}
    calls = fake(c, {"/list/123/task": {"tasks": [raw], "last_page": True},
                     "/task/86abc/tag": {}, "/task/86abc/comment": {}, "/task/86abc": raw})
    issue = c.list_todo_issues("")[0]
    assert ClickUpTracker._number(issue["iid"]) == "86abc"
    c.set_status("", issue["iid"], statuses.IN_PROGRESS, [statuses.TODO])
    c.post_note("", issue["iid"], "OK")
    assert any(v[0] == "POST" and v[1].endswith("/comment") and not v[2]["json"]["notify_all"] for v in calls)


def test_fail_closed_history_and_unexpected_redirect(item):
    c = ClickUpTracker("fake-token", "123")
    with pytest.raises(TaskTrackerError, match="non vérifiable"):
        c.list_label_events("", 42)
    fake(c, {"/user": lambda *_: Response({}, 302)})
    with pytest.raises(TaskTrackerError, match="Redirection"):
        c.current_username()
    assert issue_to_task(item)["Repo"] == "backend"


def test_confirmation_fingerprint_checks_before_write(item, monkeypatch):
    c = ClickUpTracker("fake-token", "123")
    from opencode_pipeline.gitlab_client import issue_text_fingerprint
    monkeypatch.setattr(c, "get_issue", lambda *args: {**item, "title": "Changed"})
    monkeypatch.setattr(c, "set_status", lambda *args: pytest.fail("Aucune mutation attendue"))
    with pytest.raises(IssueTextChangedError):
        c.set_status_confirmed("", 42, statuses.IN_PROGRESS, [statuses.TODO],
                               expected_text_fingerprint=issue_text_fingerprint(item))


@pytest.mark.parametrize("kind,fields", [
    ("linear", {"linear_api_key": "x", "linear_team_key": "ENG", "linear_team_id": "123"}),
    ("azure_boards", {"azure_boards_token": "x", "azure_organization": "org", "azure_project": "proj"}),
    ("trello", {"trello_token": "x", "trello_key": "key", "trello_board_id": "0" * 24}),
    ("asana", {"asana_token": "x", "asana_project_gid": "123", "asana_status_tags": ("1", "2", "3", "4")}),
    ("clickup", {"clickup_token": "x", "clickup_list_id": "123"}),
])
def test_config_denies_production_and_provenance(kind, fields):
    base = dict(issue_tracker=kind, allowed_authors=["alice"], issue_provenance_check=True,
                security_profile="dev", **fields)
    c = Config(**base)
    assert make_tracker(c)
    denied = check_external_tracker(c)
    assert len(denied) == 1 and not denied[0].ok
    c = replace(c, issue_provenance_check=False)
    assert check_external_tracker(c)[0].ok
    assert not check_external_tracker(replace(c, security_profile="production"))[0].ok
    assert not check_external_tracker(replace(c, allowed_authors=[]))[0].ok


def test_new_secrets_excluded_from_untrusted_env():
    from opencode_pipeline.hardening import SECRET_ENV_VARS
    assert {"LINEAR_API_KEY", "AZURE_BOARDS_TOKEN", "TRELLO_TOKEN", "TRELLO_KEY", "ASANA_TOKEN",
            "CLICKUP_TOKEN"} <= set(SECRET_ENV_VARS)


def test_clickup_epoch_milliseconds_become_iso_for_stale_comparison():
    from opencode_pipeline.task_trackers import _iso

    assert _iso("1700000000000") == "2023-11-14T22:13:20Z"
    assert _iso("2026-01-01T00:00:00Z") == "2026-01-01T00:00:00Z"
    assert _iso(None) == ""
    assert _iso("1700000000000") < "2026-01-01T00:00:00Z"

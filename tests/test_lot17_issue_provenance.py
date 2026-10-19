"""Lot 17 : provenance des issues (ALLOWED_AUTHORS appliqué à l'historique GitLab)."""
from opencode_pipeline import config_check, gitlab_client, issue_trust
from opencode_pipeline.pipeline import filter_allowed_tasks

ALLOWED_NAMES, ALLOWED_IDS = issue_trust.parse_allowlist(["alice", "@Bob", "id:42", "ID: 7", "", "id:x"])


def test_parse_allowlist_names_and_ids():
    assert ALLOWED_NAMES == {"alice", "bob", "id:x"} and ALLOWED_IDS == {42, 7}


def test_id_entry_survives_a_rename_and_blocked_account_is_rejected():
    assert issue_trust.author_rejection({"Author": "nouveau-nom", "AuthorId": 42}, ALLOWED_NAMES, ALLOWED_IDS) is None
    reason = issue_trust.author_rejection({"Author": "alice", "AuthorId": 1, "AuthorState": "blocked"}, ALLOWED_NAMES, ALLOWED_IDS)
    assert reason and "blocked" in reason
    assert issue_trust.author_rejection({"Author": ""}, ALLOWED_NAMES, ALLOWED_IDS)


def test_filter_allowed_tasks_records_the_reason():
    kept, rejected = filter_allowed_tasks([{"row_number": 1, "Author": "alice"}, {"row_number": 2, "Author": "eve"}],
                                          ["alice"])
    assert [t["row_number"] for t in kept] == [1]
    assert "eve" in rejected[0]["RejectReason"]


def test_last_todo_adder_uses_chronological_order():
    events = [
        {"action": "add", "label": {"name": "status::todo"}, "user": {"username": "mallory"}, "created_at": "2026-10-02"},
        {"action": "add", "label": {"name": "status::todo"}, "user": {"username": "alice"}, "created_at": "2026-10-01"},
        {"action": "remove", "label": {"name": "status::todo"}, "user": {"username": "bob"}, "created_at": "2026-10-03"},
        {"action": "add", "label": {"name": "repo::x"}, "user": {"username": "eve"}, "created_at": "2026-10-04"},
    ]
    assert issue_trust.last_todo_adder(events)["username"] == "mallory"
    assert issue_trust.last_todo_adder([]) is None


def test_provenance_problem_on_edits():
    notes = [
        {"system": True, "body": "changed the description", "author": {"username": "mallory"}, "created_at": "1"},
        {"system": True, "body": "changed the description", "author": {"username": "alice"}, "created_at": "2"},
        {"system": True, "body": "changed title from **a** to **b**", "author": {"username": "eve"}, "created_at": "3"},
        {"system": False, "body": "changed the description", "author": {"username": "eve"}, "created_at": "4"},
    ]
    reason = issue_trust.provenance_problem([], notes, ALLOWED_NAMES, ALLOWED_IDS)
    assert reason and "titre" in reason and "eve" in reason
    assert issue_trust.provenance_problem([], notes[:2], ALLOWED_NAMES, ALLOWED_IDS) is None


class _Hist:
    def __init__(self, fail=False):
        self.fail = fail

    def list_label_events(self, project, iid):
        if self.fail:
            raise RuntimeError("403")
        return [{"action": "add", "label": {"name": "status::todo"}, "user": {"username": "bot"}, "created_at": "1"}]

    def list_system_notes(self, project, iid):
        return []

    def current_username(self):
        return "Bot"


def test_filter_issue_provenance_trusts_pipeline_account_and_fails_closed():
    tasks = [{"row_number": 3, "Author": "alice"}]
    kept, rejected = issue_trust.filter_issue_provenance(_Hist(), "p", tasks, ["alice"])
    assert kept == tasks and rejected == []
    kept, rejected = issue_trust.filter_issue_provenance(_Hist(fail=True), "p", tasks, ["alice"])
    assert kept == [] and "illisible" in rejected[0]["RejectReason"]


class _Resp:
    def __init__(self, data, nxt):
        self.status_code = 200
        self._data, self.headers = data, {"X-Next-Page": nxt}

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _Session:
    def __init__(self):
        self.pages = []

    def get(self, url, params=None, timeout=None, **kwargs):
        self.pages.append(params["page"])
        return _Resp([{"id": params["page"], "system": params["page"] == 2}], "2" if params["page"] == 1 else "")


def test_gitlab_history_is_paginated_and_filtered_to_system_notes():
    client = gitlab_client.GitLabClient("tok")
    client.session = _Session()
    notes = client.list_system_notes("ns/p", 4)
    assert client.session.pages == [1, 2] and [n["id"] for n in notes] == [2]


def test_issue_to_task_keeps_author_id_and_state():
    task = gitlab_client.issue_to_task({"iid": 1, "labels": ["status::todo"], "title": "t", "description": "",
                                        "author": {"username": "a", "id": 42, "state": "active"}})
    assert task["AuthorId"] == 42 and task["AuthorState"] == "active"


def test_check_config_flags_disabled_provenance(config):
    config.allowed_authors = ["alice"]
    config.issue_provenance_check = False
    result = config_check.check_allowed_authors(config)
    assert not result.ok and "ISSUE_PROVENANCE_CHECK" in result.detail

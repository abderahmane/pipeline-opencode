from __future__ import annotations

import copy
import hashlib
from dataclasses import replace

import pytest

from opencode_pipeline import admission, pipeline, repository_contract
from opencode_pipeline.config import Config
from opencode_pipeline.gitlab_client import issue_to_task

BODY = "## Description\nExample\n\n## Prompt\nDo it\n\n## Critères d'acceptation\n- Verified"
HASH = hashlib.sha256(BODY.encode()).hexdigest()
REPO = "videos-short"
BACKEND = "videos-short-backend"
RELEASE_TIME = "2026-12-04T10:00:00Z"


def pa_issue(iid=2, stable="ISS-002", repo=REPO, project="PRJ-DEMO", depends="", state="opened", legacy=False):
    extension = "" if legacy else "contract=2 " + (f"depends={depends} " if depends else "")
    return {"iid": iid, "title": f"[{stable}][{repo}] Example", "state": state,
            "description": f"<!-- project-architect: project={project} issue={stable} revision=REV-1 {extension}hash=sha256:{HASH} -->\n\n{BODY}",
            "labels": ["pa::released", "pa::demo", "status::todo", f"repo::{repo}"],
            "author": {"username": "pa-bot", "id": 42, "state": "active"}}


def release_event(username="pa-bot", action="add", ident=1, date=RELEASE_TIME):
    return {"id": ident, "action": action, "label": {"name": "pa::released"},
            "user": {"username": username, "id": 42 if username == "pa-bot" else 99}, "created_at": date}


class Reader:
    def __init__(self, issue):
        self.issues = {issue["iid"]: issue}
        self.events = {issue["iid"]: [release_event()]}
        self.notes = {}
        self.dependencies = []
        self.active = []
        self.posted = []
        self.reads = 0

    def current_username(self):
        return "pipeline-bot"

    def get_issue(self, project, iid):
        self.reads += 1
        return self.issues.get(iid)

    def list_todo_issues(self, project):
        return list(self.issues.values())

    def list_label_events(self, project, iid):
        return self.events.get(iid, [])

    def list_system_notes(self, project, iid):
        return self.notes.get(iid, [])

    def search_pa_issues(self, project, stable_id):
        return self.dependencies

    def list_issues_by_label(self, project, label, updated_before=None):
        return [row for row in self.active if label in row.get("labels", [])]

    def list_issue_notes(self, project, iid):
        return [{"author": {"username": "pipeline-bot"}, "body": body}
                for number, body in self.posted if number == iid]

    def post_note(self, project, iid, body):
        self.posted.append((iid, body))


def context(issue):
    reader = Reader(issue)
    return reader, admission.AdmissionContext(reader, "central", ("pa-bot", "editor"), ("id:42",))


@pytest.mark.parametrize("change", [
    {"labels": ["pa::draft", "status::todo", f"repo::{REPO}"]},
    {"labels": ["pa::draft", "pa::released", "status::todo", f"repo::{REPO}"]},
    {"labels": ["status::todo", f"repo::{REPO}"]},
    {"state": "closed"}, {"milestone": {"title": "group"}},
    {"author": {"username": "unknown"}}, {"author": {"username": "pa-bot", "state": "blocked"}},
    {"labels": ["pa::released", "status::error", "status::todo", f"repo::{REPO}"]},
    {"labels": ["pa::released", "status::in_progress", "status::todo", f"repo::{REPO}"]},
    {"labels": ["pa::released", "status::to_test", "status::todo", f"repo::{REPO}"]},
    {"labels": ["pa::released", f"repo::{REPO}"]}, {"title": "wrong"},
    {"description": "missing marker"}, {"labels": ["pa::released", "status::todo", "repo::wrong"]},
    {"labels": ["pa::released", "status::todo", f"repo::{REPO}", f"repo::{BACKEND}"]},
    {"labels": None}, {"iid": True},
])
def test_rejected_pa_cases(change):
    issue = pa_issue()
    issue.update(change)
    _reader, ctx = context(issue)
    assert admission.admission_decision(issue, ctx).outcome == "rejected"


@pytest.mark.parametrize("depends", ["ISS-002", "ISS-001,ISS-001", "ISS-004,ISS-001", "ISS-abc", "ISS-001 -->", "ISS-001\n"])
def test_invalid_dependency_syntax(depends):
    issue = pa_issue(depends=depends)
    _reader, ctx = context(issue)
    assert admission.admission_decision(issue, ctx).outcome == "rejected"


@pytest.mark.parametrize("mutation", ["contract=3", "contract=2 contract=2", "contract=2 depends=", "contract=2 -->"])
def test_bad_annotation(mutation):
    issue = pa_issue()
    issue["description"] = issue["description"].replace("contract=2", mutation)
    _reader, ctx = context(issue)
    assert admission.admission_decision(issue, ctx).outcome == "rejected"


def test_legacy_and_corrections_unchanged():
    issue = {"iid": 1, "labels": ["status::todo", "repo::x"], "title": "Correction 1/2 : retours code review — example",
             "description": "Branche de départ : feat_x\n\nIssue d’origine : #9."}
    _reader, ctx = context(issue)
    assert admission.admission_decision(issue, ctx).outcome == "unrelated"
    assert admission.admission_decision(issue, replace(ctx, legacy_policy="deny")).outcome == "rejected"


@pytest.mark.parametrize("legacy", [True, False])
def test_released_pa_is_admitted(legacy):
    issue = pa_issue(legacy=legacy)
    _reader, ctx = context(issue)
    assert admission.admission_decision(issue, ctx).outcome == "admitted"
    issue["description"] += "\nforgery"
    assert admission.admission_decision(issue, ctx).outcome == "rejected"


@pytest.mark.parametrize("events", [[], [release_event("editor")], [release_event("outsider")],
                                     [release_event(), release_event(action="remove", ident=2)],
                                     [release_event(), release_event()], [release_event(date="invalid")]])
def test_release_history_fails_closed(events):
    issue = pa_issue()
    reader, ctx = context(issue)
    reader.events[2] = events
    assert admission.admission_decision(issue, ctx).outcome == "rejected"


@pytest.mark.parametrize("username,date,expected", [
    ("editor", "2026-12-04T09:00:00Z", "admitted"),
    ("editor", "2026-12-04T11:00:00Z", "rejected"),
    ("outsider", "2026-12-04T09:00:00Z", "rejected"),
])
def test_edit_provenance(username, date, expected):
    issue = pa_issue()
    reader, ctx = context(issue)
    reader.notes[2] = [{"system": True, "body": "changed the description", "author": {"username": username}, "created_at": date}]
    assert admission.admission_decision(issue, ctx).outcome == expected


@pytest.mark.parametrize("case,expected", [("closed", "admitted"), ("open", "rejected"),
    ("missing", "rejected"), ("duplicate", "rejected"), ("different_project", "rejected"),
    ("other_project_plus_correct", "admitted"), ("unreadable", "rejected"), ("untrusted", "rejected")])
def test_cross_repo_dependency(case, expected, caplog):
    issue = pa_issue(depends="ISS-001")
    reader, ctx = context(issue)
    dep = pa_issue(1, "ISS-001", BACKEND, state="closed")
    other = pa_issue(3, "ISS-001", BACKEND, project="PRJ-OTHER", state="closed")
    choices = {"closed": [dep], "open": [{**dep, "state": "opened"}], "missing": [],
               "duplicate": [dep, {**dep, "iid": 8}], "different_project": [other],
               "other_project_plus_correct": [other, dep], "unreadable": [{**dep, "description": "invalid"}],
               "untrusted": [{**dep, "author": {"username": "outsider"}}]}
    reader.dependencies = choices[case]
    assert admission.admission_decision(issue, ctx).outcome == "admitted"
    assert ("non confirmée" in caplog.text) == (expected == "rejected")


def test_wip_and_repository_scope():
    issue = pa_issue()
    reader, ctx = context(issue)
    reader.active = [{"iid": 3, "state": "opened", "labels": ["status::in_progress", f"repo::{REPO}"]}]
    assert admission.admission_decision(issue, ctx).outcome == "rejected"
    assert admission.admission_decision(issue, replace(ctx, one_active_per_repo=False)).outcome == "admitted"
    reader.active[0]["labels"][-1] = f"repo::{BACKEND}"
    assert admission.admission_decision(issue, ctx).outcome == "admitted"
    assert admission.admission_decision(issue, replace(ctx, supported_repos=frozenset())).outcome == "rejected"


def test_modes_and_once_only_notification(caplog):
    issue = pa_issue()
    reader, ctx = context(issue)
    task = issue_to_task(issue)
    tasks = [task]
    assert admission.filter_tasks(tasks, ctx, "off") == (tasks, []) and reader.reads == 0
    reader.events[2] = []
    assert admission.filter_tasks(tasks, ctx, "log") == (tasks, [])
    assert reader.posted == []
    for _ in range(2):
        kept, rejected = admission.filter_tasks(tasks, ctx, "enforce")
        assert not kept and rejected[0]["row_number"] == 2
    assert len(reader.posted) == 1


def test_fresh_read_and_api_failure(monkeypatch):
    issue = pa_issue()
    reader, ctx = context(issue)
    task = issue_to_task(copy.deepcopy(issue))
    assert admission.decision_for_task(task, ctx).outcome == "admitted"
    issue["labels"].remove("pa::released")
    assert admission.decision_for_task(task, ctx).outcome == "rejected"
    issue["labels"].append("pa::released")
    issue["description"] += "edited"
    assert admission.decision_for_task(task, ctx).outcome == "rejected"
    def unavailable(*args):
        raise RuntimeError("private details must not leak")
    monkeypatch.setattr(reader, "get_issue", unavailable)
    assert admission.decision_for_task(task, ctx) == admission.Decision("rejected", "lecture GitLab impossible")


def test_config_off_by_default_and_enforce_requires_identity(monkeypatch):
    monkeypatch.delenv("ADMISSION_GUARD", raising=False)
    assert Config().admission_guard == "off"
    with pytest.raises(ValueError, match="identité PA"):
        Config(admission_guard="enforce", allowed_authors=["pa-bot"], admission_release_authors=[])
    with pytest.raises(ValueError, match="GitLab"):
        Config(admission_guard="log", issue_tracker="jira")
    assert Config(admission_guard="enforce", allowed_authors=["pa-bot"], admission_release_authors=["id:42"]).admission_guard == "enforce"


def test_manifest_and_real_config_reader(monkeypatch):
    assert repository_contract.supported_repositories() == {REPO, BACKEND}
    monkeypatch.setenv("REPOS", f"{REPO}:flutter,{BACKEND}:node")
    assert set(Config().repo_names()) == repository_contract.supported_repositories()


def test_enforce_blocks_before_branch_creation(config, monkeypatch):
    issue = pa_issue(repo=REPO)
    issue["labels"].remove("pa::released")
    reader, _ctx = context(issue)
    config.admission_guard = "enforce"
    config.allowed_authors = ["pa-bot"]
    config.admission_release_authors = ["id:42"]
    monkeypatch.setattr(pipeline, "check_repos_present", lambda *a: [])
    monkeypatch.setattr(pipeline, "_recover_orphaned_tasks", lambda *a: 0)
    monkeypatch.setattr(pipeline, "purge_old_logs", lambda *a: None)
    def forbidden(*args, **kwargs):
        raise AssertionError("rejected PA issue reached Git operation")
    monkeypatch.setattr(pipeline, "_create_branches", forbidden)
    result = pipeline._run_pipeline_locked(config, reader, object())
    assert result["outcome"] == "no_tasks"
    assert len(reader.posted) == 1


def test_admission_rechecked_immediately_before_agent(config, monkeypatch):
    from opencode_pipeline.config import RepoConfig

    issue = pa_issue()
    reader, ctx = context(issue)
    task = issue_to_task(copy.deepcopy(issue))
    assert admission.decision_for_task(task, ctx).outcome == "admitted"
    issue["labels"].remove("pa::released")
    config.admission_guard = "enforce"
    config.allowed_authors = ["pa-bot"]
    config.admission_release_authors = ["id:42"]
    config.repos = [RepoConfig(REPO, "flutter")]
    monkeypatch.setattr(pipeline, "_scan_before_ai", lambda *args: None)

    def forbidden(*args, **kwargs):
        raise AssertionError("agent launched after revocation")

    monkeypatch.setattr(pipeline, "run_task", forbidden)
    repos, results = pipeline._run_tasks(config, reader, object(), [task], [REPO], "feat_test",
                                         admission_remote=True)
    assert repos == [] and not results[0]["success"]
    assert len(reader.posted) == 1


def test_dependency_lookup_is_all_states_and_bounded(monkeypatch):
    from opencode_pipeline.gitlab_client import GitLabClient

    client = GitLabClient("synthetic-token")
    calls = []

    def fake_read(url, params, max_pages):
        calls.append((url, params, max_pages))
        return [{"iid": 9, "state": "closed"}]

    monkeypatch.setattr(client, "_get_all", fake_read)
    assert client.search_pa_issues("central", "ISS-001") == [{"iid": 9, "state": "closed"}]
    assert calls[0][1] == {"search": "ISS-001", "state": "all", "scope": "all"}
    assert calls[0][2] == 4
    with pytest.raises(ValueError):
        client.search_pa_issues("central", "ISS-001\n")
    assert len(calls) == 1


def test_review_is_wip_and_wait_not_notified():
    issue = pa_issue()
    reader, ctx = context(issue)
    reader.active = [{"iid": 3, "state": "opened", "labels": ["status::to_test", f"repo::{REPO}"]}]
    decision = admission.admission_decision(issue, ctx)
    assert decision.outcome == "rejected"
    admission.notify_rejected(ctx, 2, decision)
    assert not reader.posted


def test_dependency_off_skips_remote_read(monkeypatch):
    issue = pa_issue(depends="ISS-001")
    reader, ctx = context(issue)
    monkeypatch.setattr(reader, "search_pa_issues", lambda *_: pytest.fail("unexpected dependency query"))
    assert admission.admission_decision(issue, replace(ctx, dependency_check="off")).outcome == "admitted"
    with pytest.raises(ValueError, match="ADMISSION_DEPENDENCY_CHECK"):
        Config(admission_dependency_check="enforce")

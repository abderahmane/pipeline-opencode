"""Azure Repos : URL Git, API 7.1, brouillons, idempotence et confidentialité."""
from __future__ import annotations

import pytest
import requests

from opencode_pipeline.azure_repos_client import AzureReposClient, AzureReposError
from opencode_pipeline.config import Config
from opencode_pipeline.git_ops import _git_auth_env, _remote_url
from opencode_pipeline.hardening import SECRET_ENV_VARS, untrusted_env

BASE = "https://dev.azure.com/acme/tools"
API = BASE + "/_apis/git/repositories/service/"


class Resp:
    def __init__(self, code=200, body=None):
        self.status_code, self.body = code, body

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, script):
        self.headers, self.script, self.calls = {}, script, []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        values = self.script[(method, url)]
        value = values.pop(0) if len(values) > 1 else values[0]
        if isinstance(value, Exception):
            raise value
        return value


def client(script, **kwargs):
    c = AzureReposClient("azure-test-token", "acme", "tools", **kwargs)
    c.session = FakeSession(script)
    return c


def pr(i=15, source="fix", target="main", repo="service", draft=True):
    return {"pullRequestId": i, "status": "active", "isDraft": draft,
            "repository": {"name": repo}, "sourceRefName": f"refs/heads/{source}",
            "targetRefName": f"refs/heads/{target}"}


P = API + "pullrequests"


def test_azure_create_pr_draft_and_comment():
    c = client({("GET", P): [Resp(body={"value": []})], ("POST", P): [Resp(201, pr())],
                ("POST", API + "pullrequests/15/threads"): [Resp(201)]})
    got = c.create_merge_request("service", "fix", "main", "Title", "Description", True)
    assert got == {"iid": 15, "web_url": BASE + "/_git/service/pullrequest/15", "state": "opened",
                   "source_branch": "fix", "target_branch": "main", "draft": True}
    posted = [call for call in c.session.calls if call[0] == "POST"][0]
    assert posted[2]["json"]["isDraft"] is True
    assert posted[2]["json"]["sourceRefName"] == "refs/heads/fix"
    assert posted[2]["params"]["api-version"] == "7.1"
    assert posted[2]["allow_redirects"] is False
    c.post_merge_request_note("service", 15, "Review ok")
    assert c.session.calls[-1][2]["json"]["comments"][0]["content"] == "Review ok"


def test_azure_duplicate_and_target_conflict():
    c = client({("GET", P): [Resp(body={"value": [pr()]})]})
    assert c.create_merge_request("service", "fix", "main", "X", "Y", True)["iid"] == 15
    assert len(c.session.calls) == 1
    with pytest.raises(AzureReposError, match="autre branche"):
        client({("GET", P): [Resp(body={"value": [pr(target="dev")]})]}).create_merge_request(
            "service", "fix", "main", "X", "Y", True)
    with pytest.raises(AzureReposError, match="non brouillon"):
        client({("GET", P): [Resp(body={"value": [pr(draft=False)]})]}).create_merge_request(
            "service", "fix", "main", "X", "Y", True)


def test_azure_unknown_or_forged_repo_closes():
    c = client({("GET", P): [Resp(body={"value": [pr(repo="evil")]})]})
    assert c.list_open_merge_requests("service", "main") is None
    with pytest.raises(AzureReposError):
        c.create_merge_request("service", "fix", "main", "X", "Y", True)
    assert client({("GET", P): [Resp(302)]}).list_open_merge_requests("service", "main") is None
    assert client({("GET", P): [Resp(401)]}).list_open_merge_requests("service", "main") is None


def test_azure_timeout_reconciliation():
    c = client({("GET", P): [Resp(body={"value": []}), Resp(body={"value": [pr()]})],
                ("POST", P): [requests.Timeout()]})
    assert c.create_merge_request("service", "fix", "main", "X", "Y", True)["iid"] == 15
    assert [call[0] for call in c.session.calls].count("POST") == 1
    c = client({("GET", P): [Resp(body={"value": []})], ("POST", P): [requests.Timeout()]})
    with pytest.raises(AzureReposError, match="incertaine"):
        c.create_merge_request("service", "fix", "main", "X", "Y", True)


def test_azure_branch_ref_exact_and_missing():
    path = API + "refs"
    c = client({("GET", path): [Resp(body={"value": [
        {"name": "refs/heads/feat/extra", "objectId": "b" * 40},
        {"name": "refs/heads/feat", "objectId": "a" * 40}]})]})
    assert c.branch_head("service", "feat") == ("present", "a" * 40)
    assert client({("GET", path): [Resp(body={"value": []})]}).branch_exists("service", "feat") is False
    assert client({("GET", path): [Resp(403)]}).branch_exists("service", "feat") is None


def test_azure_config_and_git_url_and_secret(monkeypatch):
    for key in ("GITHUB_REPOS", "BITBUCKET_REPOS", "GITEA_REPOS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in {"REPOS": "service:gradle", "AZURE_REPOS": "service",
                       "AZURE_ORGANIZATION": "acme", "AZURE_PROJECT": "tools",
                       "AZURE_TOKEN": "azure-test-token", "ISSUE_TRACKER": "github"}.items():
        monkeypatch.setenv(key, value)
    cfg = Config()
    assert not cfg.needs_gitlab
    assert cfg.azure_project_map() == {f"{cfg.namespace}/service": "service"}
    assert cfg.code_remote("service") == ("acme/tools/_git", "azure-test-token", "https://dev.azure.com")
    assert _remote_url("acme/tools/_git", "service", "https://dev.azure.com") == BASE + "/_git/service"
    with pytest.raises(ValueError):
        _remote_url("../tools/_git", "service", "https://dev.azure.com")
    env = _git_auth_env("azure-test-token", "https://dev.azure.com")
    assert "azure-test-token" not in str(env.get("GIT_CONFIG_VALUE_1"))
    assert "AZURE_TOKEN" in SECRET_ENV_VARS
    assert "AZURE_TOKEN" not in untrusted_env({"AZURE_TOKEN": "azure-test-token", "PATH": "/bin"})
    assert _remote_url("acme/My Project/_git", "service", "https://dev.azure.com") == (
        "https://dev.azure.com/acme/My%20Project/_git/service")
    assert client({}, dry_run=True).create_merge_request("service", "fix", "main", "X", "Y", True)["iid"] == -1


def test_azure_repo_name_comparison_ignores_case():
    c = AzureReposClient("secret-token", "acme", "tools")
    item = {"pullRequestId": 5, "repository": {"name": "Service"}, "status": "active",
            "sourceRefName": "refs/heads/fix", "targetRefName": "refs/heads/main"}
    assert c._checked(item, "service")["iid"] == 5

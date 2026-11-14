"""Gitea/Forgejo : URL contrôlée, WIP, doublons et absence de jetons côté agent."""
from __future__ import annotations

import pytest
import requests

from opencode_pipeline.config import Config
from opencode_pipeline.forge import ForgeRouter
from opencode_pipeline.git_ops import _git_auth_env, _remote_url
from opencode_pipeline.gitea_client import GiteaClient, GiteaError
from opencode_pipeline.hardening import SECRET_ENV_VARS, untrusted_env

BASE = "https://forge.example.com"
API = BASE + "/api/v1"


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self.body = status, body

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
    c = GiteaClient("secret-token", BASE, **kwargs)
    c.session = FakeSession(script)
    return c


def pr(n=8, *, source="fix", target="main", title="WIP: Fix", fork=False, url=None):
    return {"number": n, "title": title, "draft": False,
            "html_url": url or f"{BASE}/acme/service/pulls/{n}",
            "user": {"login": "bot"},
            "head": {"ref": source, "repo": {"full_name": "evil/service" if fork else "acme/service"}},
            "base": {"ref": target, "repo": {"full_name": "acme/service"}}}


P = API + "/repos/acme/service/pulls"


def test_gitea_pr_draft_and_comment():
    path = API + "/repos/acme/service/issues/8/comments"
    c = client({("GET", P): [Resp(body=[])], ("POST", P): [Resp(201, pr())],
                ("POST", path): [Resp(201)]})
    got = c.create_merge_request("acme/service", "fix", "main", "Fix", "description", True)
    assert got["iid"] == 8 and got["draft"] is True
    post = [t for t in c.session.calls if t[0] == "POST"][0]
    assert post[2]["json"] == {"head": "fix", "base": "main", "title": "WIP: Fix", "body": "description"}
    assert post[2]["allow_redirects"] is False
    c.post_merge_request_note("acme/service", 8, "Test validé")
    assert c.session.calls[-1][2]["json"] == {"body": "Test validé"}


def test_gitea_no_duplicate_and_conflict():
    c = client({("GET", P): [Resp(body=[pr()])]})
    assert c.create_merge_request("acme/service", "fix", "main", "Fix", "text", True)["iid"] == 8
    assert [call[0] for call in c.session.calls] == ["GET"]
    c = client({("GET", P): [Resp(body=[pr(target="dev")])]})
    with pytest.raises(GiteaError, match="autre branche"):
        c.create_merge_request("acme/service", "fix", "main", "Fix", "text", True)
    c = client({("GET", P): [Resp(body=[pr(title="Fix")])]})
    with pytest.raises(GiteaError, match="non brouillon"):
        c.create_merge_request("acme/service", "fix", "main", "Fix", "text", True)


def test_gitea_insecure_pr_or_fork_refused():
    for bad in (pr(fork=True), pr(url="https://attacker.example.com/acme/service/pulls/8")):
        c = client({("GET", P): [Resp(body=[bad])]})
        assert c.list_open_merge_requests("acme/service", "main") is None
        with pytest.raises(GiteaError):
            c.create_merge_request("acme/service", "fix", "main", "Fix", "text", True)


def test_gitea_timeout_reconcile_and_closed_fail():
    c = client({("GET", P): [Resp(body=[]), Resp(body=[pr()])], ("POST", P): [requests.Timeout()]})
    assert c.create_merge_request("acme/service", "fix", "main", "Fix", "text", True)["iid"] == 8
    assert [t[0] for t in c.session.calls].count("POST") == 1
    c = client({("GET", P): [Resp(body=[])], ("POST", P): [requests.Timeout()]})
    with pytest.raises(GiteaError, match="incertaine"):
        c.create_merge_request("acme/service", "fix", "main", "Fix", "text", True)


def test_gitea_branch_redirect_and_auth():
    branch = API + "/repos/acme/service/branches/feat%2Fx"
    c = client({("GET", branch): [Resp(body={"commit": {"id": "a" * 40}})]})
    assert c.branch_head("acme/service", "feat/x") == ("present", "a" * 40)
    assert client({("GET", branch): [Resp(404)]}).branch_exists("acme/service", "feat/x") is False
    assert client({("GET", branch): [Resp(302)]}).branch_exists("acme/service", "feat/x") is None
    assert client({("GET", P): [Resp(403)]}).list_open_merge_requests("acme/service", "main") is None
    assert client({}, dry_run=True).create_merge_request("acme/service", "fix", "main", "T", "x", True)["iid"] == -1


def test_gitea_config_and_secret_isolation(monkeypatch):
    for key in ("GITHUB_REPOS", "BITBUCKET_REPOS", "AZURE_REPOS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in {"REPOS": "service:gradle", "GITEA_REPOS": "service", "GITEA_URL": BASE,
                       "GITEA_OWNER": "acme", "GITEA_USERNAME": "bot", "GITEA_TOKEN": "gitea-test-secret",
                       "ISSUE_TRACKER": "github"}.items():
        monkeypatch.setenv(key, value)
    cfg = Config()
    assert cfg.gitea_project_map() == {f"{cfg.namespace}/service": "acme/service"}
    assert not cfg.needs_gitlab
    assert cfg.code_remote("service") == ("acme", "gitea-test-secret", BASE)
    assert _remote_url("acme", "service", BASE) == BASE + "/acme/service.git"
    env = _git_auth_env("gitea-test-secret", BASE)
    assert env["PIPELINE_GIT_USERNAME"] == "bot" and env["PIPELINE_GIT_TOKEN"] == "gitea-test-secret"
    assert env["GIT_CONFIG_VALUE_1"].find("gitea-test-secret") < 0
    assert "GITEA_TOKEN" in SECRET_ENV_VARS
    assert "GITEA_TOKEN" not in untrusted_env({"GITEA_TOKEN": "gitea-test-secret", "PATH": "/bin"})
    monkeypatch.setenv("GITEA_USERNAME", "bot\npassword=evil")
    with pytest.raises(ValueError, match="GITEA_USERNAME"):
        _git_auth_env("gitea-test-secret", BASE)


def test_gitea_no_cross_forge_double_assignment(monkeypatch):
    monkeypatch.setenv("REPOS", "service:gradle")
    monkeypatch.setenv("GITEA_REPOS", "service")
    monkeypatch.setenv("AZURE_REPOS", "service")
    with pytest.raises(ValueError, match="simultanément"):
        Config()
    with pytest.raises(ValueError, match="plusieurs forges"):
        ForgeRouter(None, None, {}, gitea=object(), gitea_projects={"ns/r": "a/r"},
                    azure=object(), azure_projects={"ns/r": "r"})


def test_gitea_pagination_follows_server_cap_of_50():
    first = [pr(n) for n in range(1, 51)]
    second = [pr(51, source="late")]
    c = client({("GET", P): [Resp(body=first), Resp(body=second)]})
    got = c.list_open_merge_requests("acme/service", "main")
    assert got is not None and len(got) == 51
    assert [call[2]["params"]["limit"] for call in c.session.calls] == [50, 50]

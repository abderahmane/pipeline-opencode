"""Bitbucket Cloud : API mockée, routage, protection des credentials et régressions GitLab/GitHub."""
from __future__ import annotations

import pytest
import requests

from opencode_pipeline import config_check
from opencode_pipeline.bitbucket_client import (
    API_URL,
    BitbucketClient,
    BitbucketError,
    valid_project,
)
from opencode_pipeline.config import Config
from opencode_pipeline.forge import ForgeRouter
from opencode_pipeline.git_ops import _git_auth_env, _remote_url
from opencode_pipeline.hardening import SECRET_ENV_VARS, untrusted_env


class Response:
    def __init__(self, code=200, data=None):
        self.status_code, self.data = code, data
        self.headers = {}

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class Session:
    def __init__(self, script):
        self.headers = {}
        self.script, self.calls = script, []

    def _request(self, method, url, **kwargs):
        path = url.removeprefix(API_URL)
        self.calls.append((method, path, kwargs))
        responses = self.script[(method, path)]
        value = responses.pop(0) if len(responses) > 1 else responses[0]
        if isinstance(value, Exception):
            raise value
        return value

    def get(self, url, **kwargs):
        return self._request("get", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("post", url, **kwargs)


def client(script, dry_run=False):
    c = BitbucketClient("dummy-token", dry_run=dry_run)
    c.session = Session(script)
    return c


def pr(i=7, source="feature", target="main", *, fork=False, author="bot", draft=True):
    return {"id": i, "state": "OPEN", "draft": draft,
            "links": {"html": {"href": f"https://bitbucket.org/acme/web/pull-requests/{i}"}},
            "author": {"username": author},
            "source": {"branch": {"name": source}, "repository": {"full_name": "other/web" if fork else "acme/web"}},
            "destination": {"branch": {"name": target}, "repository": {"full_name": "acme/web"}}}


P = "/repositories/acme/web/pullrequests"


def test_project_validation():
    assert valid_project("my-space/my_repo")
    for bad in ("", "x", "x/y/z", "../a", "x/..", "x/y?z", "x/y ", "x/@a"):
        assert not valid_project(bad)


def test_branches_present_missing_unknown_and_encoded():
    path = "/repositories/acme/web/refs/branches/feature%2Fa"
    c = client({("get", path): [Response(200, {"target": {"hash": "f" * 40}})]})
    assert c.branch_head("acme/web", "feature/a") == ("present", "f" * 40)
    assert c.branch_exists("acme/web", "feature/a") is True
    assert client({("get", path): [Response(404)]}).branch_exists("acme/web", "feature/a") is False
    assert client({("get", path): [Response(403)]}).branch_exists("acme/web", "feature/a") is None
    assert client({("get", path): [requests.ConnectionError()]}).branch_exists("acme/web", "feature/a") is None
    assert client({}).branch_head("invalid", "a") == ("unknown", None)


def test_list_pr_filters_target_forks_author():
    c = client({("get", P): [Response(200, {"values": [pr(1), pr(2, target="other"), pr(3, fork=True), pr(4, author="someone")], "next": None})]})
    got = c.list_open_merge_requests("acme/web", "main", "bot")
    assert [r["iid"] for r in got] == [1]
    assert c.session.calls[0][2]["params"] == {"state": "OPEN", "pagelen": 100}


def test_list_pr_fails_closed_unknown_repo_and_403():
    c = client({("get", P): [Response(200, {"values": [{"id": 1}], "next": None})]})
    assert c.list_open_merge_requests("acme/web", "main") is None
    assert client({("get", P): [Response(403)]}).list_open_merge_requests("acme/web", "main") is None


def test_pagination_api_only_and_redirect_refused():
    next_url = API_URL + P + "?page=2"
    c = client({("get", P): [Response(200, {"values": [pr(1)], "next": next_url})],
                ("get", P + "?page=2"): [Response(200, {"values": [pr(2)], "next": None})]})
    assert [x["iid"] for x in c.list_open_merge_requests("acme/web", "main")] == [1, 2]
    c = client({("get", P): [Response(200, {"values": [], "next": "https://evil.test/steal"})]})
    assert c.list_open_merge_requests("acme/web", "main") is None
    assert client({("get", P): [Response(302)]}).list_open_merge_requests("acme/web", "main") is None


def test_create_pr_draft_and_normalization():
    c = client({("get", P): [Response(200, {"values": []})],
                ("post", P): [Response(201, pr())]})
    got = c.create_merge_request("acme/web", "feature", "main", "Titre", "Texte", True)
    assert got == {"iid": 7, "web_url": "https://bitbucket.org/acme/web/pull-requests/7", "state": "opened",
                   "source_branch": "feature", "target_branch": "main", "draft": True}
    assert c.session.calls[-1][2]["json"]["draft"] is True
    assert c.session.calls[-1][2]["json"]["source"]["branch"]["name"] == "feature"


def test_create_pr_idempotent_and_conflict():
    c = client({("get", P): [Response(200, {"values": [pr()]})]})
    assert c.create_merge_request("acme/web", "feature", "main", "title", "body", True)["iid"] == 7
    assert [t[0] for t in c.session.calls] == ["get"]
    c = client({("get", P): [Response(200, {"values": [pr(target="dev")]})]})
    with pytest.raises(BitbucketError, match="autre branche cible"):
        c.create_merge_request("acme/web", "feature", "main", "title", "body", True)
    assert [t[0] for t in c.session.calls] == ["get"]


def test_create_pr_timeout_reconciles_not_reposted():
    c = client({("get", P): [Response(200, {"values": []}), Response(200, {"values": [pr()]})],
                ("post", P): [requests.Timeout()]})
    assert c.create_merge_request("acme/web", "feature", "main", "x", "y", True)["iid"] == 7
    assert [t[0] for t in c.session.calls].count("post") == 1
    c = client({("get", P): [Response(200, {"values": []})], ("post", P): [requests.Timeout()]})
    with pytest.raises(BitbucketError, match="incertaine"):
        c.create_merge_request("acme/web", "feature", "main", "x", "y", True)
    assert [t[0] for t in c.session.calls].count("post") == 1


def test_create_pr_failure_no_writes_and_offsite_link():
    assert client({("get", P): [Response(403)]}).list_open_merge_requests("acme/web", "main") is None
    with pytest.raises(requests.HTTPError):
        client({("get", P): [Response(403)]}).create_merge_request("acme/web", "feature", "main", "x", "y", True)
    evil = pr()
    evil["links"]["html"]["href"] = "https://evil.test/steal"
    c = client({("get", P): [Response(200, {"values": [evil]})]})
    with pytest.raises(BitbucketError, match="invalide"):
        c.create_merge_request("acme/web", "feature", "main", "x", "y", True)


def test_comment_and_dry_run():
    path = P + "/9/comments"
    c = client({("post", path): [Response(201)]})
    c.post_merge_request_note("acme/web", 9, "review ok")
    assert c.session.calls[0][2]["json"] == {"content": {"raw": "review ok"}}
    c = client({}, dry_run=True)
    assert c.create_merge_request("acme/web", "feature", "main", "x", "y", True)["iid"] == -1
    c.post_merge_request_note("acme/web", 9, "test")
    assert c.session.calls == []
    with pytest.raises(BitbucketError):
        c.post_merge_request_note("acme/web", -1, "x") if not c.dry_run else client({}).post_merge_request_note("acme/web", -1, "x")


def test_config_and_auth_and_hardening(monkeypatch):
    for key in ("BITBUCKET_REPOS", "BITBUCKET_WORKSPACE", "BITBUCKET_TOKEN", "GITHUB_REPOS", "GITHUB_OWNER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("REPOS", "api:python,web:node")
    monkeypatch.setenv("BITBUCKET_REPOS", "api")
    monkeypatch.setenv("BITBUCKET_WORKSPACE", "acme")
    monkeypatch.setenv("BITBUCKET_TOKEN", "token-for-test")
    monkeypatch.setenv("GITHUB_REPOS", "web")
    monkeypatch.setenv("GITHUB_OWNER", "acme")
    monkeypatch.setenv("ISSUE_TRACKER", "github")
    config = Config()
    assert not config.needs_gitlab
    assert config.bitbucket_project_map() == {f"{config.namespace}/api": "acme/api"}
    assert config.code_remote("api") == ("acme", "token-for-test", "https://bitbucket.org")
    assert config.code_remote("web")[2] == "https://github.com"
    assert _remote_url(*("acme", "api", "https://bitbucket.org")) == "https://bitbucket.org/acme/api.git"
    assert "x-token-auth" in _git_auth_env("token-for-test", "https://bitbucket.org")["GIT_CONFIG_VALUE_1"]
    assert "oauth2" in _git_auth_env("foo", "https://gitlab.com")["GIT_CONFIG_VALUE_1"]
    assert "BITBUCKET_TOKEN" in SECRET_ENV_VARS
    assert "BITBUCKET_TOKEN" not in untrusted_env({"BITBUCKET_TOKEN": "token-for-test", "PATH": "/bin"})
    monkeypatch.setenv("BITBUCKET_REPOS", "web")
    with pytest.raises(ValueError, match="simultanément"):
        Config()


def test_config_check_bitbucket(monkeypatch):
    for key in ("GITHUB_REPOS", "BITBUCKET_REPOS", "BITBUCKET_WORKSPACE", "BITBUCKET_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("REPOS", "api:python")
    assert config_check.check_bitbucket(Config()) == []
    monkeypatch.setenv("BITBUCKET_REPOS", "api")
    assert any(not r.ok and "WORKSPACE" in r.label for r in config_check.check_bitbucket(Config()))
    monkeypatch.setenv("BITBUCKET_WORKSPACE", "acme")
    assert any(not r.ok and "Token" in r.label for r in config_check.check_bitbucket(Config()))
    monkeypatch.setenv("BITBUCKET_TOKEN", "dummy")
    def fake_get(url, **kwargs):
        assert kwargs["allow_redirects"] is False and "Bearer" in kwargs["headers"]["Authorization"]
        return Response(200, {})
    monkeypatch.setattr(config_check.requests, "get", fake_get)
    assert all(r.ok for r in config_check.check_bitbucket(Config()))


class Spy:
    def __init__(self, name):
        self.calls, self.name = [], name

    def current_username(self):
        return self.name

    def __getattr__(self, key):
        def wrapped(*args):
            self.calls.append((key, args))
            if key == "list_open_merge_requests":
                return []
            if key == "branch_head":
                return ("present", "a")
            if key == "branch_exists":
                return True
            if key == "create_merge_request":
                return {"web_url": "test", "iid": 1}
            return None
        return wrapped


def test_router_bitbucket_vs_github_vs_gitlab():
    gl, gh, bb = Spy("gitlab"), Spy("github"), Spy("bitbucket")
    router = ForgeRouter(gl, gh, {"ns/web": "gh/web"}, bitbucket=bb,
                         bitbucket_projects={"ns/api": "bb/api"})
    router.list_open_merge_requests("ns/api", "main", "gitlab-user")
    router.branch_exists("ns/web", "feature")
    router.create_merge_request("ns/other", "a", "main", "t", "b", True)
    router.post_merge_request_note("ns/api", 2, "comment")
    assert bb.calls[0] == ("list_open_merge_requests", ("bb/api", "main", "bitbucket"))
    assert gh.calls[0] == ("branch_exists", ("gh/web", "feature"))
    assert gl.calls[0][1][0] == "ns/other"
    assert bb.calls[-1] == ("post_merge_request_note", ("bb/api", 2, "comment"))
    with pytest.raises(ValueError):
        ForgeRouter(gl, gh, {"ns/web": "gh/web"}, bitbucket=bb, bitbucket_projects={"ns/web": "bb/web"})


def test_username_and_no_redirect_token_leak():
    c = client({("get", "/user"): [Response(200, {"username": "bot"})]})
    assert c.current_username() == "bot"
    assert c.current_username() == "bot"  # cache, pas de deuxième appel
    assert len(c.session.calls) == 1
    c = client({("get", "/user"): [Response(302)]})
    with pytest.raises(BitbucketError, match="Redirection"):
        c.current_username()
    assert c.session.calls[0][2]["allow_redirects"] is False


def test_pagination_cannot_switch_repository_or_endpoint():
    bad = API_URL + "/repositories/other/web/pullrequests?page=2"
    c = client({("get", P): [Response(200, {"values": [], "next": bad})]})
    assert c.list_open_merge_requests("acme/web", "main") is None
    assert len(c.session.calls) == 1


def test_create_error_unauthorized_is_not_retried():
    c = client({("get", P): [Response(200, {"values": []})],
                ("post", P): [Response(401)]})
    with pytest.raises(requests.HTTPError, match="401"):
        c.create_merge_request("acme/web", "feature", "main", "x", "y", True)
    assert [call[0] for call in c.session.calls] == ["get", "post"]


def test_create_pr_checks_returned_branches_and_prevents_duplicate():
    other = pr(target="develop")
    c = client({("get", P): [Response(200, {"values": []})],
                ("post", P): [Response(201, other)]})
    with pytest.raises(BitbucketError, match="incertaine"):
        c.create_merge_request("acme/web", "feature", "main", "x", "y", True)
    assert [call[0] for call in c.session.calls].count("post") == 1


def test_create_draft_refuses_non_draft_reuse():
    c = client({("get", P): [Response(200, {"values": [pr(draft=False)]})]})
    with pytest.raises(BitbucketError, match="non brouillon"):
        c.create_merge_request("acme/web", "feature", "main", "title", "body", True)
    assert [call[0] for call in c.session.calls] == ["get"]

"""Repos de code sur GitHub : client PR, aiguillage par repo, config, secrets."""
from __future__ import annotations

import time

import pytest
import requests

from opencode_pipeline import config as cfg
from opencode_pipeline import github_client
from opencode_pipeline.forge import ForgeRouter
from opencode_pipeline.git_ops import redact_text
from opencode_pipeline.github_client import GitHubClient, GitHubError, valid_project
from opencode_pipeline.hardening import SECRET_ENV_VARS


class Resp:
    def __init__(self, status=200, payload=None, headers=None, bad_json=False):
        self.status_code, self._p, self.headers, self._bad = status, payload, headers or {}, bad_json

    def json(self):
        if self._bad:
            raise ValueError("json")
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err


class Session:
    """Réponses scriptées par (méthode, chemin) ; chaque entrée est une liste consommée dans l'ordre."""
    def __init__(self, script):
        self.script, self.calls, self.headers = script, [], {}

    def _go(self, method, url, **kw):
        path = url.replace(github_client.GITHUB_API_URL, "")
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


def client(script, dry_run=False):
    c = GitHubClient("ghp_" + "a" * 30, dry_run=dry_run)
    c.session = Session(script)
    return c


def pr(number=7, head="feat_x", base="main", user="bot", fork=False, state="open"):
    return {"number": number, "html_url": f"https://github.com/o/r/pull/{number}", "state": state, "draft": False,
            "head": {"ref": head, "repo": {"full_name": "fork/r" if fork else "o/r"}},
            "base": {"ref": base, "repo": {"full_name": "o/r"}}, "user": {"login": user}}


P = "/repos/o/r/pulls"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)


# --- projets / config -----------------------------------------------------------------------------------
def test_valid_project():
    assert valid_project("o/r") and valid_project("a-b/c.d_e")
    for bad in ("", "o", "o/r/x", "../r", "o/..", "o /r", "o/r;rm", "/r", "o/"):
        assert not valid_project(bad), bad


def test_config_code_remote_and_map(monkeypatch):
    for k in ("GITHUB_REPOS", "GITHUB_OWNER", "GITHUB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GITLAB_REPOS", "api:node,web:react")
    monkeypatch.setenv("GITHUB_REPOS", " web ")
    monkeypatch.setenv("GITHUB_OWNER", "acme")
    monkeypatch.setenv("GITHUB_TOKEN", "t-github")
    monkeypatch.setenv("GITLAB_TOKEN", "t-gitlab")
    c = cfg.Config()
    assert c.github_repos == ["web"] and c.is_github("web") and not c.is_github("api")
    assert c.github_project_map() == {f"{c.namespace}/web": "acme/web"}
    assert c.code_remote("web") == ("acme", "t-github", "https://github.com")
    assert c.code_remote("api") == (c.namespace, "t-gitlab", c.gitlab_base_url)


def test_owner_defaults_to_namespace(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOS", "web")
    monkeypatch.delenv("GITHUB_OWNER", raising=False)
    c = cfg.Config()
    assert c.github_project("web") == f"{c.namespace}/web"


# --- secrets ----------------------------------------------------------------------------------------------
def test_github_token_is_a_secret_and_redacted():
    assert "GITHUB_TOKEN" in SECRET_ENV_VARS
    for tok in ("ghp_" + "A" * 36, "github_pat_" + "B" * 40, "gho_" + "c" * 30):
        assert tok not in redact_text(f"fatal: bad credentials {tok} end")


# --- lecture ----------------------------------------------------------------------------------------------
def test_branch_head_states():
    c = client({("get", "/repos/o/r/branches/feat_x"): [Resp(200, {"commit": {"sha": "abc123"}})]})
    assert c.branch_head("o/r", "feat_x") == ("present", "abc123") and c.branch_exists("o/r", "feat_x") is True
    assert client({("get", "/repos/o/r/branches/n"): [Resp(404)]}).branch_head("o/r", "n") == ("absent", None)
    assert client({("get", "/repos/o/r/branches/n"): [Resp(500)]}).branch_head("o/r", "n") == ("unknown", None)
    assert client({("get", "/repos/o/r/branches/n"): [requests.ConnectionError()]}).branch_exists("o/r", "n") is None
    assert client({}).branch_head("bad", "n") == ("unknown", None)


def test_branch_names_are_quoted():
    c = client({("get", "/repos/o/r/branches/feat%2Fa%20b"): [Resp(200, {})]})
    assert c.branch_head("o/r", "feat/a b")[0] == "present"


def test_list_open_prs_filters_forks_and_author():
    c = client({("get", P): [Resp(200, [pr(1, user="bot"), pr(2, user="human"), pr(3, user="bot", fork=True)])]})
    assert [m["iid"] for m in c.list_open_merge_requests("o/r", "main")] == [1, 2]
    c = client({("get", P): [Resp(200, [pr(1, user="Bot"), pr(2, user="human")])]})
    assert [m["iid"] for m in c.list_open_merge_requests("o/r", "main", "bot")] == [1]
    assert c.session.calls[0][2]["params"]["base"] == "main"


def test_list_open_prs_fails_closed():
    assert client({("get", P): [Resp(500)]}).list_open_merge_requests("o/r", "main") is None
    assert client({("get", P): [Resp(200, {"x": 1})]}).list_open_merge_requests("o/r", "main") is None


def test_redirects_are_refused():
    c = client({("get", P): [Resp(302)]})
    assert c.list_open_merge_requests("o/r", "main") is None


# --- création de PR ---------------------------------------------------------------------------------------
def test_create_pr_ok():
    c = client({("get", P): [Resp(200, [])], ("post", P): [Resp(201, pr(9))]})
    mr = c.create_merge_request("o/r", "feat_x", "main", "T", "D", True)
    assert mr["iid"] == 9 and mr["web_url"].endswith("/pull/9")
    body = c.session.calls[-1][2]["json"]
    assert body == {"title": "T", "head": "feat_x", "base": "main", "body": "D", "draft": True}


def test_create_pr_reuses_existing_without_posting():
    c = client({("get", P): [Resp(200, [pr(4)])]})
    assert c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)["iid"] == 4
    assert all(call[0] == "get" for call in c.session.calls)


def test_create_pr_refuses_incompatible_target():
    c = client({("get", P): [Resp(200, [pr(4, base="develop")])]})
    with pytest.raises(GitHubError, match="incompatible"):
        c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)


def test_create_pr_422_exists_is_reconciled():
    c = client({("get", P): [Resp(200, []), Resp(200, [pr(5)])], ("post", P): [Resp(422, {"message": "A pull request already exists"})]})
    assert c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)["iid"] == 5


def test_create_pr_422_without_pr_is_an_error():
    c = client({("get", P): [Resp(200, [])], ("post", P): [Resp(422, {"message": "No commits between"})]})
    with pytest.raises(requests.HTTPError):
        c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)
    assert sum(1 for call in c.session.calls if call[0] == "post") == 1


def test_create_pr_ambiguous_timeout_is_reconciled_never_blind_resent():
    c = client({("get", P): [Resp(200, []), Resp(200, [pr(6)])], ("post", P): [requests.ReadTimeout()]})
    assert c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)["iid"] == 6
    assert sum(1 for call in c.session.calls if call[0] == "post") == 1


def test_create_pr_5xx_then_search_impossible_fails_without_rewrite():
    c = client({("get", P): [Resp(200, []), Resp(500)], ("post", P): [Resp(502)]})
    with pytest.raises(requests.HTTPError):
        c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)
    assert sum(1 for call in c.session.calls if call[0] == "post") == 1


def test_create_pr_5xx_then_absence_proved_resends_and_succeeds():
    c = client({("get", P): [Resp(200, [])], ("post", P): [Resp(502), Resp(201, pr(8))]})
    assert c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)["iid"] == 8
    assert sum(1 for call in c.session.calls if call[0] == "post") == 2


def test_create_pr_auth_errors_are_not_retried():
    for status in (401, 403, 404):
        c = client({("get", P): [Resp(200, [])], ("post", P): [Resp(status)]})
        with pytest.raises(requests.HTTPError):
            c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)
        assert sum(1 for call in c.session.calls if call[0] == "post") == 1


def test_create_pr_rejects_foreign_links():
    bad = pr(9)
    bad["html_url"] = "https://evil.example/o/r/pull/9"
    c = client({("get", P): [Resp(200, [])], ("post", P): [Resp(201, bad)]})
    with pytest.raises(GitHubError):
        c.create_merge_request("o/r", "feat_x", "main", "T", "D", False)


def test_create_pr_redacts_token_and_dry_run_writes_nothing():
    tok = "ghp_" + "a" * 30
    c = client({("get", P): [Resp(200, [])], ("post", P): [Resp(201, pr(9))]})
    c.create_merge_request("o/r", "feat_x", "main", f"t {tok}", f"d {tok}", False)
    sent = c.session.calls[-1][2]["json"]
    assert tok not in sent["title"] and tok not in sent["body"]
    d = client({}, dry_run=True)
    assert d.create_merge_request("o/r", "a", "main", "T", "D", False) == {"web_url": "(dry-run, aucune PR créée)", "iid": -1}
    d.post_merge_request_note("o/r", 1, "x")
    assert d.session.calls == []


def test_post_note_uses_issue_comments_api():
    c = client({("post", "/repos/o/r/issues/12/comments"): [Resp(201, {})]})
    c.post_merge_request_note("o/r", 12, "revue")
    assert c.session.calls[0][2]["json"] == {"body": "revue"}


def test_invalid_project_never_reaches_the_network():
    c = client({})
    with pytest.raises(GitHubError):
        c.create_merge_request("../x", "a", "main", "T", "D", False)


# --- aiguillage ---------------------------------------------------------------------------------------------
class Spy:
    def __init__(self, name): self.name, self.calls = name, []
    def __getattr__(self, attr):
        def f(*a, **k):
            self.calls.append((attr, a))
            return {"branch_head": ("present", "s"), "branch_exists": True}.get(attr, [{"iid": 1}] if attr == "list_open_merge_requests" else {"iid": 1})
        return f
    def current_username(self): return "gh-user"


def test_router_sends_only_code_calls_of_github_repos():
    gl, gh = Spy("gl"), Spy("gh")
    r = ForgeRouter(gl, gh, {"ns/web": "acme/web"})
    r.create_merge_request("ns/web", "b", "main", "t", "d", False)
    r.create_merge_request("ns/api", "b", "main", "t", "d", False)
    r.branch_head("ns/web", "b")
    r.branch_exists("ns/api", "b")
    r.post_merge_request_note("ns/web", 3, "n")
    r.post_merge_request_note("ns/api", 4, "n")
    assert [c[0] for c in gh.calls] == ["create_merge_request", "branch_head", "post_merge_request_note"]
    assert all(c[1][0] == "acme/web" for c in gh.calls)
    assert [c[1][0] for c in gl.calls] == ["ns/api", "ns/api", "ns/api"]
    r.set_status("ns/tasks", 1, "x", [])   # tout le reste passe par GitLab
    assert gl.calls[-1][0] == "set_status"


def test_router_uses_github_account_for_author_filter():
    gl, gh = Spy("gl"), Spy("gh")
    r = ForgeRouter(gl, gh, {"ns/web": "acme/web"})
    r.list_open_merge_requests("ns/web", "main", "gitlab-user")
    r.list_open_merge_requests("ns/api", "main", "gitlab-user")
    assert gh.calls[0][1] == ("acme/web", "main", "gh-user")
    assert gl.calls[0][1] == ("ns/api", "main", "gitlab-user")


# --- --check-config -----------------------------------------------------------------------------------------
def _config(monkeypatch, **env):
    for k in ("GITHUB_REPOS", "GITHUB_OWNER", "GITHUB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GITLAB_REPOS", "api:node,web:react")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return cfg.Config()


def test_check_github_is_silent_without_github_repos(monkeypatch):
    from opencode_pipeline import config_check
    assert config_check.check_github(_config(monkeypatch)) == []


def test_check_github_flags_missing_token_and_unknown_repo(monkeypatch):
    from opencode_pipeline import config_check
    res = config_check.check_github(_config(monkeypatch, GITHUB_REPOS="web,ghost"))
    assert any("GITHUB_REPOS" in r.label and "ghost" in r.detail and not r.ok for r in res)
    assert any(r.label == "Token GitHub" and not r.ok and "absent" in r.detail for r in res)


def test_check_github_requires_write_access(monkeypatch):
    from opencode_pipeline import config_check

    def fake_get(url, **kw):
        if url.endswith("/user"):
            return Resp(200, {"login": "bot"})
        return Resp(200, {"permissions": {"push": url.endswith("/acme/web")}})
    monkeypatch.setattr(config_check.requests, "get", fake_get)
    res = config_check.check_github(_config(monkeypatch, GITHUB_REPOS="web", GITHUB_OWNER="acme", GITHUB_TOKEN="tok"))
    assert all(r.ok for r in res) and any("bot" in r.detail for r in res)
    monkeypatch.setattr(config_check.requests, "get",
                        lambda url, **kw: Resp(200, {"login": "bot"}) if url.endswith("/user") else Resp(200, {"permissions": {"push": False}}))
    res = config_check.check_github(_config(monkeypatch, GITHUB_REPOS="web", GITHUB_OWNER="acme", GITHUB_TOKEN="tok"))
    assert any(not r.ok and "lecture seule" in r.detail for r in res)


def test_check_github_reports_rejected_token_without_leaking_it(monkeypatch):
    from opencode_pipeline import config_check
    monkeypatch.setattr(config_check.requests, "get", lambda url, **kw: Resp(401))
    res = config_check.check_github(_config(monkeypatch, GITHUB_REPOS="web", GITHUB_TOKEN="ghp_" + "z" * 30))
    assert any(r.label == "Token GitHub" and not r.ok and "401" in r.detail for r in res)
    assert all("ghp_" not in r.detail for r in res)

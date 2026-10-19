"""Point 6 : instances GitLab, sans appel à un GitLab réel."""
from __future__ import annotations

import json
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import pytest
import requests

from opencode_pipeline import config_check, egress, git_ops, pipeline
from opencode_pipeline.config import Config
from opencode_pipeline.gitlab_client import GitLabClient, GitLabError
from opencode_pipeline.gitlab_url import normalize_gitlab_url, repo_url, valid_web_url

BASE = "https://gitlab.example:8443/gitlab"


class Response:
    def __init__(self, data=None, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.data = {} if data is None else data
        self.text = json.dumps(self.data)

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


@pytest.mark.parametrize("url,expected", [
    ("https://gitlab.com", "https://gitlab.com"),
    ("https://gitlab.com/", "https://gitlab.com"),
    ("https://GITLAB.example:443/gitlab/", "https://gitlab.example/gitlab"),
    (BASE, BASE),
    ("https://127.0.0.1:8443/git-lab", "https://127.0.0.1:8443/git-lab"),
    ("https://[::1]:8443/gitlab", "https://[::1]:8443/gitlab"),
    ("https://internal/nested/gitlab", "https://internal/nested/gitlab"),
])
def test_normalization(url, expected):
    assert normalize_gitlab_url(url) == expected


@pytest.mark.parametrize("url", [
    "", "gitlab.com", "http://gitlab.example", "ftp://gitlab.example",
    "https://user:SUPERSECRETVALUE@gitlab.example",
    "https://SUPERSECRETVALUE@gitlab.example", "https://gitlab.example?token=SUPERSECRETVALUE",
    "https://gitlab.example#", "https://gitlab.example?", "https://gitlab.example/api/v4",
    "https://gitlab.example/gitlab/api/v4", "https://gitlab.example:0", "https://gitlab.example:65536",
    "https://gitlab.example:", "https://gitlab.example:abc", "https://",
    " https://gitlab.example", "https://gitlab.example\n", "https://gitlab.example/a b",
    "https://gitlab.example/a\\b", "https://gitlab.example/../other", "https://gitlab.example/a/./b",
    "https://gitlab.example/a//b", "https://gitlab.example/%2e%2e", "https://gitlab.example/%2F",
    "https://gitlab.example/é", "https://bad_host.example", "https://.example",
    "https://-host.example", "https://host..example", "https://[bogus]",
])
def test_invalid_url_rejected_without_disclosing_value(url):
    with pytest.raises(ValueError) as error:
        Config(gitlab_url=url)
    assert url not in str(error.value) or url == ""
    assert "SUPERSECRETVALUE" not in str(error.value)


def test_environment_central_config_and_default(monkeypatch):
    monkeypatch.delenv("GITLAB_URL", raising=False)
    assert Config().gitlab_base_url == "https://gitlab.com"
    monkeypatch.setenv("GITLAB_URL", BASE + "/")
    config = Config()
    assert config.gitlab_base_url == BASE
    assert config.gitlab_api_url == BASE + "/api/v4"
    assert config.gitlab_host == "gitlab.example"
    assert config.gitlab_port == 8443
    config.gitlab_url = "http://evil.example"
    with pytest.raises(ValueError):
        _ = config.gitlab_base_url


def test_repo_url_quotes_nested_namespace_without_token():
    url = repo_url(BASE, "division/sous groupe", "répo")
    assert url == BASE + "/division/sous%20groupe/r%C3%A9po.git"
    assert git_ops._remote_url("ns", "repo", BASE) == BASE + "/ns/repo.git"


@pytest.mark.parametrize("namespace,repo", [
    ("../other", "r"), ("ns/..", "r"), ("ns//x", "r"), ("ns", "../r"),
    ("", "r"), ("ns", ""), ("ns", "a/b"), ("ns", "\n"), ("ns", "a\\b"),
])
def test_remote_traversal_rejected(namespace, repo):
    with pytest.raises(ValueError):
        repo_url(BASE, namespace, repo)


def test_every_api_uses_configured_instance(monkeypatch):
    client = GitLabClient("fake-token", base_url=BASE)
    calls = []
    mr = {"iid": 1, "web_url": BASE + "/ns/p/-/merge_requests/1"}

    def get(url, **kwargs):
        calls.append(("GET", url, kwargs))
        if url.endswith("/user"):
            return Response({"username": "worker"})
        if "/resource_label_events" in url or url.endswith("/notes"):
            return Response([])
        if url.endswith("/merge_requests"):
            return Response([])  # pré-vérification lot 42 : aucune MR existante
        if url.endswith("/issues/4"):
            return Response({"state": "opened", "labels": ["status::in_progress"]})
        return Response([{"iid": 4}])

    def mutate(method):
        def call(url, **kwargs):
            calls.append((method, url, kwargs))
            if url.endswith("/uploads"):
                return Response({"url": "/uploads/" + "a" * 32 + "/e2e-issue-4-1.png"})
            return Response(mr)
        return call

    monkeypatch.setattr(client.session, "get", get)
    monkeypatch.setattr(client.session, "put", mutate("PUT"))
    monkeypatch.setattr(client.session, "post", mutate("POST"))
    assert client.current_username() == "worker"
    client.list_todo_issues("division/tasks")
    client.list_issues_by_label("division/tasks", "status::in_progress")
    client.get_issue("division/tasks", 4)
    client.list_label_events("division/tasks", 4)
    client.list_system_notes("division/tasks", 4)
    client.set_status_confirmed("division/tasks", 4, "status::in_progress", ["status::todo"])
    client.post_note("division/tasks", 4, "note")
    client.upload_png("division/tasks", "e2e-issue-4-1.png", b"\x89PNG\r\n\x1a\nfake")
    assert client.create_merge_request("division/p", "feature", "main", "t", "d", True) == mr
    assert all(url.startswith(BASE + "/api/v4/") for _, url, _ in calls)
    assert any("/projects/division%2Ftasks/" in url for _, url, _ in calls)
    assert all(k["allow_redirects"] is False for _, _, k in calls)
    assert client.session.headers["PRIVATE-TOKEN"] == "fake-token"


@pytest.mark.parametrize("method", ["GET", "PUT", "POST"])
@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_authenticated_redirects_fail_closed(monkeypatch, method, code):
    client = GitLabClient("fake", base_url=BASE)
    responder = Mock(return_value=Response({}, code, {"Location": "https://evil.example"}))
    monkeypatch.setattr(client.session, method.lower(), responder)
    with pytest.raises(GitLabError, match="Redirection"):
        if method == "GET":
            client.current_username()
        elif method == "PUT":
            client.set_status("ns/p", 1, "status::in_progress", [])
        else:
            client.post_note("ns/p", 1, "note")
    assert responder.call_count == 1
    assert responder.call_args.kwargs["allow_redirects"] is False


def test_real_requests_do_not_follow_redirect_even_to_same_host(monkeypatch):
    # HTTP local uniquement pour le test transport ; GITLAB_URL lui-même reste HTTPS.
    received = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = GitLabClient("FAKE_TOKEN_ONLY")
    client.session.trust_env = False
    try:
        with pytest.raises(GitLabError):
            client._get(f"http://127.0.0.1:{server.server_port}/start", timeout=3)
        assert received == ["/start"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize("url,expected", [
    (BASE + "/ns/r/-/merge_requests/2", True),
    ("https://gitlab.com/ns/r/-/merge_requests/2", False),
    ("https://gitlab.example:8443/gitlab2/ns/r", False),
    ("https://gitlab.example/gitlab/ns/r", False),
    ("https://x:y@gitlab.example:8443/gitlab/ns/r", False),
    (BASE + "/../r", False),
    ("javascript:alert(1)", False),
    (BASE + "/ns/r?tab=changes", True),
])
def test_mr_links_bound_to_instance(url, expected):
    assert valid_web_url(url, BASE) is expected


def test_mr_external_url_refused_before_logged(monkeypatch, caplog):
    client = GitLabClient("fake", base_url=BASE)
    external = "https://evil.example/SECRET-IN-URL"
    monkeypatch.setattr(client.session, "get", lambda *a, **k: Response([]))  # pré-vérification lot 42
    monkeypatch.setattr(client.session, "post", lambda *a, **k: Response({"web_url": external}))
    with pytest.raises(GitLabError):
        client.create_merge_request("ns/r", "feature", "main", "t", "d", True)
    assert external not in caplog.text


def test_existing_mr_custom_instance(monkeypatch):
    client = GitLabClient("fake", base_url=BASE)
    expected = {"web_url": BASE + "/ns/r/-/merge_requests/2"}
    monkeypatch.setattr(client.session, "post", lambda *a, **k: Response({}, 409))
    monkeypatch.setattr(client.session, "get", lambda *a, **k: Response([expected]))
    assert client.create_merge_request("ns/r", "f", "main", "t", "d", True) == expected


@pytest.mark.parametrize("host,path,expected", [
    ("gitlab.example:8443", "gitlab/ns/r.git", True),
    ("gitlab.example:8443", "gitlab2/ns/r.git", False),
    ("gitlab.example:8443", "other/ns/r.git", False),
    ("gitlab.example", "gitlab/ns/r.git", False),
    ("evil.example:8443", "gitlab/ns/r.git", False),
])
def test_real_git_credentials_scoped_to_host_port_and_prefix(tmp_path, host, path, expected):
    env = git_ops._git_auth_env("FAKE_TOKEN_ONLY", BASE)
    env.update(HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path), GIT_ASKPASS="/bin/false")
    result = subprocess.run(["git", "credential", "fill"],
                            input=f"protocol=https\nhost={host}\npath={path}\n\n",
                            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert ("FAKE_TOKEN_ONLY" in result.stdout) is expected
    settings = {env[f"GIT_CONFIG_KEY_{n}"]: env[f"GIT_CONFIG_VALUE_{n}"]
                for n in range(int(env["GIT_CONFIG_COUNT"]))}
    assert settings["http.followRedirects"] == "false"
    assert settings["credential.useHttpPath"] == "true"


def test_fetch_and_push_custom_url_with_token_only_in_env(tmp_path, monkeypatch):
    cmds = []
    monkeypatch.setattr(git_ops, "_ensure_safe_directory", lambda *a: git_ops.CmdResult(0, "", ""))
    monkeypatch.setattr(git_ops, "unsafe_git_config_keys", lambda *a: [])
    monkeypatch.setattr(git_ops, "stage_changes", lambda *a: None)

    def run(cmd, *args, **kwargs):
        cmds.append((cmd, kwargs))
        # Lot 71 : le commit est construit sur l'arbre vérifié — répondre aux
        # commandes de plomberie ; write-tree == arbre de la branche → pas de
        # commit (saut) → le push part directement.
        if "symbolic-ref" in cmd:
            return git_ops.CmdResult(0, "refs/heads/feature\n", "")
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1].endswith("^{tree}"):
            return git_ops.CmdResult(0, "2" * 40 + "\n", "")
        if cmd[:2] == ["git", "rev-parse"]:
            return git_ops.CmdResult(0, "1" * 40 + "\n", "")
        if cmd[:2] == ["git", "write-tree"]:
            return git_ops.CmdResult(0, "2" * 40 + "\n", "")
        return git_ops.CmdResult(0, "", "")

    monkeypatch.setattr(git_ops, "run", run)
    assert git_ops.create_or_checkout_branch(tmp_path, "feature", "division/ns", "r", "FAKE_TOKEN_ONLY",
                                            gitlab_url=BASE).ok
    assert git_ops.commit_and_push(tmp_path, "feature", "msg", "division/ns", "r", "FAKE_TOKEN_ONLY",
                                  gitlab_url=BASE).ok
    for verb in ("fetch", "push"):
        cmd, kw = next(item for item in cmds if item[0][1] == verb)
        assert cmd[2] == BASE + "/division/ns/r.git"
        assert "FAKE_TOKEN_ONLY" not in " ".join(cmd)
        assert kw["env"]["PIPELINE_GIT_TOKEN"] == "FAKE_TOKEN_ONLY"


def test_config_check_api_and_branch_use_same_instance(config, monkeypatch):
    config.gitlab_url = BASE
    config.gitlab_token = "FAKE_TOKEN_ONLY"
    http = []
    def get(url, **kwargs):
        http.append((url, kwargs))
        return Response({"username": "worker"})
    monkeypatch.setattr(requests, "get", get)
    assert config_check.check_gitlab_token(config).ok
    assert config_check.check_gitlab_project(config, True).ok
    assert [url for url, _ in http] == [BASE + "/api/v4/user",
                                       BASE + "/api/v4/projects/abdasidi%2Ftaches-demo"]
    assert all(k["allow_redirects"] is False for _, k in http)
    commands = []
    def run(cmd, cwd, **kw):
        commands.append(cmd)
        return git_ops.CmdResult(0, str(cwd.resolve()) if "rev-parse" in cmd else "", "")
    monkeypatch.setattr(config_check, "run", run)
    assert all(r.ok for r in config_check.check_repos_are_git(config))
    remotes = [cmd for cmd in commands if "ls-remote" in cmd]
    assert len(remotes) == 2 and all(BASE in cmd[-2] for cmd in remotes)


def test_config_check_redirect_is_failure(config, monkeypatch):
    config.gitlab_url = BASE
    config.gitlab_token = "FAKE_TOKEN_ONLY"
    monkeypatch.setattr(requests, "get", lambda *a, **k: Response({}, 302))
    assert not config_check.check_gitlab_token(config).ok
    assert not config_check.check_gitlab_project(config, True).ok


def test_pipeline_wires_instance_before_network(config):
    config.gitlab_url = BASE
    with patch.object(pipeline, "GitLabClient") as client, \
         patch.object(pipeline, "acquire_lock", return_value=(False, "locked")):
        pipeline.run_pipeline(config)
    assert client.call_args.kwargs["base_url"] == BASE


def test_pipeline_branch_and_push_wiring(config):
    config.gitlab_url = BASE
    with patch.object(pipeline, "create_or_checkout_branch", return_value=git_ops.CmdResult(0, "", "")) as branch:
        assert pipeline._create_branches(config, Mock(), ["todo-backend"], "f") == ["todo-backend"]
    assert branch.call_args.kwargs["gitlab_url"] == BASE
    from test_pipeline_flow import FakeGitLab, FakeTelegram, _desc
    mr_url = BASE + "/abdasidi/todo-backend/-/merge_requests/1"
    gitlab = FakeGitLab()
    gitlab.create_merge_request = Mock(return_value={"web_url": mr_url})
    with patch.object(pipeline, "_test_with_autocorrect",
                      return_value=pipeline.AutocorrectOutcome(git_ops.CmdResult(0, "ok", ""), 0)), \
         patch.object(pipeline, "has_changes", return_value=True), \
         patch.object(pipeline, "excluded_untracked_files", return_value=[]), \
         patch.object(pipeline, "commit_and_push", return_value=git_ops.CmdResult(0, "", "")) as push:
        result = pipeline._test_commit_push(config, gitlab, FakeTelegram(), "f",
                                            ["todo-backend"], [_desc(1)])
    assert push.call_args.kwargs["gitlab_url"] == BASE
    assert result[0]["mr_url"] == mr_url


@pytest.mark.parametrize("custom_probe", ["", "registry.npmjs.org"])
def test_egress_checks_actual_instance_host_and_port(config, custom_probe):
    config.gitlab_url = BASE
    config.egress_probe_allowed = custom_probe
    seen = []
    def proxy(url, host, port=443):
        seen.append((host, port))
        return host != config.egress_probe_denied
    checks = config_check.check_egress(config, {"HTTPS_PROXY": "http://proxy:3128"},
                                      direct=lambda h: False, via_proxy=proxy)
    assert all(check.ok for check in checks)
    assert ("gitlab.example", 8443) in seen
    assert ("gitlab.com", 443) not in seen
    if custom_probe:
        assert (custom_probe, 443) in seen


def test_proxy_connect_ipv6_is_bracketed(monkeypatch):
    sock = Mock()
    sock.recv.return_value = b"HTTP/1.1 200 Connection established\r\n"
    sock.__enter__ = Mock(return_value=sock)
    sock.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(socket, "create_connection", Mock(return_value=sock))
    assert egress.proxy_allows("http://proxy:3128", "::1", 8443)
    assert b"CONNECT [::1]:8443 HTTP/1.1" in sock.sendall.call_args.args[0]


def test_invalid_instance_main_exits_before_run(monkeypatch, caplog):
    import main
    monkeypatch.setenv("GITLAB_URL", "https://SUPERSECRETVALUE@gitlab.example")
    monkeypatch.setattr(main, "parse_args", Mock())
    with patch.object(main, "run_pipeline") as run:
        assert main.main() == 1
    run.assert_not_called()
    assert "SUPERSECRETVALUE" not in caplog.text


def test_invalid_client_url_before_session_creation():
    with patch("opencode_pipeline.gitlab_client.requests.Session") as session:
        with pytest.raises(ValueError):
            GitLabClient("FAKE_TOKEN_ONLY", base_url="http://bad.example")
    session.assert_not_called()


def test_private_ca_settings_retained_for_requests_and_git(monkeypatch, tmp_path):
    bundle = str(tmp_path / "trusted-ca.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", bundle)
    monkeypatch.setenv("GIT_SSL_CAINFO", bundle)
    client = GitLabClient("fake", base_url=BASE)
    settings = client.session.merge_environment_settings(BASE + "/api/v4/user", {}, None, None, None)
    assert settings["verify"] == bundle
    assert git_ops._git_auth_env("fake", BASE)["GIT_SSL_CAINFO"] == bundle
    assert client.session.verify is True


def test_debug_command_uses_configured_instance(monkeypatch, tmp_path):
    import debug_task
    monkeypatch.setenv("GITLAB_URL", BASE)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    fake = Mock()
    fake.list_todo_issues.return_value = []
    with patch.object(debug_task, "GitLabClient", return_value=fake) as client:
        assert debug_task.main(["9", "--no-run"]) == 1
    assert client.call_args.kwargs["base_url"] == BASE

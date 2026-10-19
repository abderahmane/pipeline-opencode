"""Régressions lot 2 : réseau externe simulé, Git/HTTP/processus locaux réels."""
from __future__ import annotations

import copy
import http.client
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

import pytest
from test_pipeline_flow import FakeGitLab, FakeTelegram, _desc, _run, _run_commit_push

import main
from opencode_pipeline import agent_server as server
from opencode_pipeline import git_ops, history, pipeline
from opencode_pipeline.config import Config
from opencode_pipeline.gitlab_client import GitLabClient, GitLabError
from opencode_pipeline.lock import acquire_lock, release_lock


@pytest.mark.parametrize("timeout", [0, -1, True, "12", float("inf"), float("-inf"), float("nan"), 86401, 10**500])
def test_server_refuses_invalid_timeouts(tmp_path, timeout):
    with pytest.raises(server.BadRequest):
        server.validate_request({"cmd": ["npm"], "cwd": str(tmp_path), "timeout": timeout}, tmp_path)


@pytest.mark.parametrize("timeout,expected", [(None, 86400), (0.1, 0.1), (86400, 86400)])
def test_server_timeout_is_finite_and_bounded(tmp_path, timeout, expected):
    result = server.validate_request({"cmd": ["npm"], "cwd": str(tmp_path), "timeout": timeout}, tmp_path)
    assert result[2] == expected


@pytest.fixture
def local_server(tmp_path):
    class Handler(server._Handler):
        token = "test-" + "x" * 40
        root = tmp_path

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address, Handler.token
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("header", [
    "Content-Length: abc",
    "Content-Length: -1",
    "Content-Length: 1.2",
    "Content-Length: 1\r\nContent-Length: 2",
    "Content-Length: 1\r\nTransfer-Encoding: chunked",
    "",
])
def test_server_malformed_length_returns_400_and_stays_alive(local_server, header):
    address, token = local_server
    with socket.create_connection(address, timeout=3) as conn:
        req = f"POST /run HTTP/1.0\r\nAuthorization: Bearer {token}\r\n{header}\r\n\r\n"
        conn.sendall(req.encode("ascii"))
        response = http.client.HTTPResponse(conn)
        response.begin()
        assert response.status == 400
        response.read()
    conn2 = http.client.HTTPConnection(*address, timeout=3)
    try:
        conn2.request("GET", "/health", headers={"Authorization": f"Bearer {token}"})
        resp = conn2.getresponse()
        assert resp.status == 200
        resp.read()
    finally:
        conn2.close()


@pytest.mark.parametrize("merge", [False, True])
def test_server_capture_is_bounded_without_disk_spool(tmp_path, monkeypatch, merge):
    monkeypatch.setattr(server, "MAX_OUTPUT", 4096)
    code = "import os; os.write(1,b'A'*200000+b'ENDOUT'); os.write(2,b'B'*200000+b'ENDERR')"
    result = server.execute([sys.executable, "-c", code], tmp_path, 5, {}, merge)
    assert result["returncode"] == 0
    assert len(result["stdout"]) <= 4096
    assert len(result["stderr"]) <= 4096
    assert result["stdout_truncated"]
    if merge:
        assert result["stdout"].endswith("ENDERR")
        assert result["stderr"] == ""
        assert not result["stderr_truncated"]
    else:
        assert result["stdout"].endswith("ENDOUT")
        assert result["stderr"].endswith("ENDERR")
        assert result["stderr_truncated"]
    assert not list(tmp_path.iterdir())


def test_server_timeout_keeps_partial_output(tmp_path):
    code = "import os,time; os.write(1,b'before timeout'); time.sleep(10)"
    result = server.execute([sys.executable, "-c", code], tmp_path, 0.15, {}, False)
    assert result["returncode"] == 124
    assert result["timed_out"]
    assert "before timeout" in result["stdout"]


def test_server_not_found_closes_capture_threads(tmp_path):
    before = {t.ident for t in threading.enumerate()}
    result = server.execute(["/nonexistent/lot2-command"], tmp_path, 1, {}, False)
    assert result["returncode"] == 127 and result["not_found"]
    assert {t.ident for t in threading.enumerate()} == before


def test_server_capture_handles_split_utf8(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "MAX_OUTPUT", 8)
    result = server.execute([sys.executable, "-c", "import os; os.write(1,('é'*100+'FIN').encode())"],
                            tmp_path, 3, {}, False)
    assert result["stdout"].endswith("FIN")
    assert result["stdout_truncated"]


def test_server_child_never_gets_internal_token(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a-secret")
    result = server.execute([sys.executable, "-c", "import os; print(os.getenv('AGENT_RUNNER_TOKEN','removed'))"],
                            tmp_path, 3, {}, False)
    assert result["stdout"].strip() == "removed"


def test_server_tail_does_not_wait_for_unclosed_writer(monkeypatch):
    monkeypatch.setattr(server, "MAX_OUTPUT", 1024)
    tail = server._OutputTail()
    duplicate = os.dup(tail.write_fd)
    stop = threading.Event()

    def write_forever():
        while not stop.is_set():
            try:
                os.write(duplicate, b"x" * 1024)
            except BrokenPipeError:
                break

    writer = threading.Thread(target=write_forever, daemon=True)
    writer.start()
    try:
        start = time.monotonic()
        tail.finish()
        assert time.monotonic() - start < 2
        assert len(tail.tail) <= 1024
    finally:
        stop.set()
        os.close(duplicate)
        writer.join(timeout=2)


class Response:
    def __init__(self, rows, next_page=""):
        self.status_code = 200
        self.rows = rows
        self.headers = {"X-Next-Page": next_page}

    def json(self):
        return self.rows

    def raise_for_status(self):
        pass


@pytest.mark.parametrize("method", ["todo", "by_label"])
def test_issue_lists_fetch_more_than_100(monkeypatch, method):
    client = GitLabClient("fake")
    calls = []

    def get(url, params, timeout, **kwargs):
        calls.append(params)
        assert timeout == 30
        if params["page"] == 1:
            return Response([{"iid": n} for n in range(1, 101)], "2")
        return Response([{"iid": 101}], "")

    monkeypatch.setattr(client.session, "get", get)
    result = (client.list_todo_issues("ns/project") if method == "todo"
              else client.list_issues_by_label("ns/project", "status::in_progress", "2026-01-01T00:00:00Z"))
    assert len(result) == 101
    assert [p["page"] for p in calls] == [1, 2]
    assert all(p["per_page"] == 100 for p in calls)
    if method == "by_label":
        assert all(p["updated_before"] == "2026-01-01T00:00:00Z" for p in calls)


@pytest.mark.parametrize("header", ["1", "0", "-1", "abc"])
def test_pagination_inconsistent_header_is_an_error(monkeypatch, header):
    client = GitLabClient("fake")
    monkeypatch.setattr(client.session, "get", lambda *a, **k: Response([], header))
    with pytest.raises(GitLabError):
        client._get_all("https://fake.invalid")


def test_pagination_limit_raises_instead_of_returning_partial(monkeypatch):
    client = GitLabClient("fake")
    calls = []

    def get(url, params, timeout, **kwargs):
        calls.append(params["page"])
        return Response([{"iid": params["page"]}], str(params["page"] + 1))

    monkeypatch.setattr(client.session, "get", get)
    with pytest.raises(GitLabError, match="pagination"):
        client._get_all("https://fake.invalid", max_pages=2)
    assert calls == [1, 2]


@pytest.mark.parametrize("outcome,expected", [
    (None, 0),
    ({"outcome": "locked"}, 0),
    ({"outcome": "no_tasks"}, 0),
    ({"outcome": "completed", "tasks_ko": 0, "repo_results": [{"status": "mr_created"}, {"status": "no_changes"}]}, 0),
    *[({"outcome": x}, 3) for x in ("missing_repos", "target_not_found", "invalid_repos",
                                   "no_valid_branches", "no_repos_to_test", "error")],
    ({"outcome": "completed", "tasks_ko": 1, "repo_results": [{"status": "mr_created"}]}, 3),
    ({"outcome": "completed", "error": "failed"}, 3),
    *[({"outcome": "completed", "repo_results": [{"status": x}]}, 3) for x in (
        "tests_failed", "tests_env_failed", "tests_oom", "task_e2e_failed", "task_e2e_unavailable",
        "git_error", "mr_failed", "push_failed",
        "review_blocked", "review_dirty", "secret_detected", "branch_failed", "unknown")],
])
def test_main_reports_outcome_in_exit_code(monkeypatch, config, outcome, expected):
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(main, "Config", lambda: config)
    monkeypatch.setattr(main, "run_startup_checks", lambda config, **kwargs: True)
    monkeypatch.setattr(main, "configure_logging", lambda **kwargs: "INFO")
    monkeypatch.setattr(main, "_install_sigterm_handler", lambda: None)
    monkeypatch.setattr(main, "deny_proc_inspection", lambda: True)
    monkeypatch.setattr(main, "run_pipeline", lambda *args, **kwargs: outcome)
    assert main.main() == expected


def test_locked_run_does_not_refresh_old_heartbeat(config, sample_issue):
    config.heartbeat_file.write_text("2000-01-01T00:00:00+00:00")
    assert acquire_lock(config.lock_file)[0]
    try:
        _run(config, FakeGitLab([sample_issue]), FakeTelegram())
        assert config.heartbeat_file.read_text() == "2000-01-01T00:00:00+00:00"
        assert history.read_records(config)[-1]["outcome"] == "locked"
    finally:
        release_lock(config.lock_file)


def test_run_returns_outcome_and_writes_heartbeat_after_lock(config):
    events = []
    with patch.object(pipeline, "GitLabClient", return_value=FakeGitLab()), \
         patch.object(pipeline, "TelegramClient", return_value=FakeTelegram()), \
         patch.object(pipeline, "acquire_lock", side_effect=lambda *a, **k: events.append("lock") or (True, "")), \
         patch.object(pipeline, "release_lock", side_effect=lambda *a: events.append("release")), \
         patch.object(pipeline, "_write_heartbeat", side_effect=lambda *a: events.append("heartbeat")), \
         patch.object(pipeline, "_run_pipeline_locked", return_value={"outcome": "no_tasks"}):
        result = pipeline.run_pipeline(config)
    assert result["outcome"] == "no_tasks"
    assert events == ["lock", "heartbeat", "release"]


def test_mixed_invalid_tasks_remain_failures_in_summary(config, sample_issue):
    valid = copy.deepcopy(sample_issue)
    valid["milestone"] = {"title": "group"}
    invalid = copy.deepcopy(valid)
    invalid.update(iid=10, labels=["status::todo", "repo::../escape"])
    _run(config, FakeGitLab([valid, invalid]), FakeTelegram())
    result = history.read_records(config)[-1]
    assert result["outcome"] == "completed"
    assert result["tasks_total"] == 2
    assert result["tasks_ko"] == 1
    assert result["tasks_ok"] == 1


def test_partial_branch_failure_is_not_lost(config, sample_issue):
    issue = copy.deepcopy(sample_issue)
    issue["labels"].append("repo::todo-frontend")
    # Avant-tests : no IA on a partial task, while preserving the branch failure.
    with patch.object(pipeline, "_create_branches", return_value=["todo-backend"]):
        _, ai = _run(config, FakeGitLab([issue]), FakeTelegram())
    ai.assert_not_called()
    result = history.read_records(config)[-1]
    assert result["outcome"] == "no_repos_to_test"
    assert result["tasks_ko"] == 1
    assert any(r["repo_name"] == "todo-frontend" and r["status"] == "branch_failed"
               for r in result["repo_results"])


def test_expired_logs_and_evidence_are_purged(config):
    config.log_dir.mkdir()
    old = config.log_dir / "old.log"
    old.write_text("log")
    new = config.log_dir / "new.log"
    new.write_text("new")
    evidence = config.log_dir / "task-e2e-repo-123"
    evidence.mkdir()
    (evidence / "capture.png").write_bytes(b"fake")
    unrelated = config.log_dir / "keep"
    unrelated.mkdir()
    cutoff = time.time() - 8 * 86400
    for path in (old, evidence, unrelated):
        os.utime(path, (cutoff, cutoff))
    pipeline.purge_old_logs(config)
    assert not old.exists()
    assert not evidence.exists()
    assert new.exists() and unrelated.exists()


def test_purge_does_not_follow_symlinks(config, tmp_path):
    config.log_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.log").write_text("untouched")
    evidence = config.log_dir / "task-e2e-old"
    evidence.mkdir()
    (evidence / "link").symlink_to(outside, target_is_directory=True)
    (config.log_dir / "task-e2e-link").symlink_to(outside, target_is_directory=True)
    (config.log_dir / "link.log").symlink_to(outside / "keep.log")
    expired = time.time() - 8 * 86400
    for path in (evidence, config.log_dir / "task-e2e-link", config.log_dir / "link.log"):
        os.utime(path, (expired, expired), follow_symlinks=False)
    pipeline.purge_old_logs(config)
    assert (outside / "keep.log").read_text() == "untouched"
    assert not evidence.exists()
    assert (config.log_dir / "task-e2e-link").is_symlink()
    assert (config.log_dir / "link.log").is_symlink()


def test_purge_refuses_symlink_root(config, tmp_path):
    outside = tmp_path / "external"
    outside.mkdir()
    old = outside / "old.log"
    old.write_text("external")
    os.utime(old, (0, 0))
    config.log_dir.symlink_to(outside, target_is_directory=True)
    pipeline.purge_old_logs(config)
    assert old.read_text() == "external"


def test_purge_tolerates_stat_error_and_continues(config, monkeypatch):
    config.log_dir.mkdir()
    for name in ("bad.log", "good.log"):
        (config.log_dir / name).write_text("old")
        os.utime(config.log_dir / name, (0, 0))
    real_stat = os.stat

    def failing_stat(path, *args, **kwargs):
        if path == "bad.log":
            raise PermissionError("simulated")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", failing_stat)
    pipeline.purge_old_logs(config)
    assert (config.log_dir / "bad.log").exists()
    assert not (config.log_dir / "good.log").exists()


def test_purge_remains_confined_when_root_is_replaced(config, tmp_path, monkeypatch):
    config.log_dir.mkdir()
    (config.log_dir / "old.log").write_text("old")
    os.utime(config.log_dir / "old.log", (0, 0))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "old.log").write_text("outside")
    os.utime(outside / "old.log", (0, 0))
    real_listdir = os.listdir

    def replace_root(fd):
        config.log_dir.rename(config.data_dir / ".old-logs")
        config.log_dir.symlink_to(outside, target_is_directory=True)
        return real_listdir(fd)

    monkeypatch.setattr(os, "listdir", replace_root)
    pipeline.purge_old_logs(config)
    assert (outside / "old.log").read_text() == "outside"
    assert not (config.data_dir / ".old-logs" / "old.log").exists()


def test_git_commands_have_a_default_timeout(tmp_path, monkeypatch):
    captured = {}

    def run(cmd, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setenv("GIT_TIMEOUT_SEC", "9")
    monkeypatch.setattr(git_ops, "run_in_process_group", run)
    assert git_ops.run(["git", "status"], tmp_path).ok
    assert captured["timeout"] == 9


def test_git_preparation_has_explicit_timeout_and_stops_on_timeout(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(git_ops, "_ensure_safe_directory", lambda *a: git_ops.CmdResult(0, "", ""))
    monkeypatch.setattr(git_ops, "unsafe_git_config_keys", lambda *a: [])

    def run(cmd, **kwargs):
        commands.append((cmd, kwargs))
        if cmd == ["git", "checkout", "--no-overwrite-ignore", "feature"]:
            return git_ops.CmdResult(124, "", "timeout")
        return git_ops.CmdResult(0, "", "")

    monkeypatch.setattr(git_ops, "run", run)
    result = git_ops.create_or_checkout_branch(tmp_path, "feature", "ns", "repo", "fake", timeout=7)
    assert result.exit_code == 124
    assert commands
    assert all(kwargs["timeout"] == 7 for _, kwargs in commands)
    assert not any("-b" in cmd for cmd, _ in commands)
    # fetch + merge FETCH_HEAD remplace désormais pull ; pas de merge final après timeout.
    assert not any("merge" in cmd and "FETCH_HEAD" not in cmd for cmd, _ in commands)


def test_git_merge_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(git_ops, "_ensure_safe_directory", lambda *a: git_ops.CmdResult(0, "", ""))
    monkeypatch.setattr(git_ops, "unsafe_git_config_keys", lambda *a: [])
    mocked = Mock(return_value=git_ops.CmdResult(0, "", ""))
    monkeypatch.setattr(git_ops, "run", mocked)
    assert git_ops.create_or_checkout_branch(tmp_path, "feature", "ns", "repo", "fake", timeout=8).ok
    assert mocked.call_args.args[0][1] == "merge"
    assert mocked.call_args.kwargs["timeout"] == 8


def test_git_push_retries_are_bounded(tmp_path, monkeypatch):
    """Lot 42 : _push est un essai UNIQUE (timeout transmis tel quel) ; la reprise
    bornée (3 essais maximum) vit dans commit_and_push et ne vaut QUE pour les
    erreurs transitoires — un rejet ou une erreur d'authentification échoue du
    premier coup."""
    monkeypatch.setattr("time.sleep", lambda *args: None)

    # _push seul : exactement un essai, timeout transmis — et le refspec est le SHA
    # explicite (lot 84), jamais le nom de branche.
    sha_verifie = "0123456789abcdef0123456789abcdef01234567"
    mocked = Mock(return_value=git_ops.CmdResult(124, "", "timeout"))
    monkeypatch.setattr(git_ops, "run", mocked)
    assert git_ops._push(tmp_path, "remote", "feature", sha_verifie, timeout=2).exit_code == 124
    assert mocked.call_count == 1
    assert all(call.kwargs["timeout"] == 2 for call in mocked.call_args_list)
    assert mocked.call_args.args[0] == ["git", "push", "remote", f"{sha_verifie}:refs/heads/feature"]

    # commit_and_push : échec transitoire → 3 essais de push, pas un de plus
    push_fail = Mock(return_value=git_ops.CmdResult(124, "", "fatal: the remote end hung up"))
    other_ok = Mock(return_value=git_ops.CmdResult(0, "", ""))

    def run_side_effect(cmd, **kwargs):
        if cmd[:2] == ["git", "push"]:
            return push_fail(cmd, **kwargs)
        # Lot 71 : plomberie du commit verrouillé — réponses plausibles pour que
        # le flux atteigne bien la boucle de push.
        if "symbolic-ref" in cmd:
            return git_ops.CmdResult(0, "refs/heads/feature\n", "")
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1].endswith("^{tree}"):
            return git_ops.CmdResult(0, "2" * 40 + "\n", "")
        if cmd[:2] == ["git", "rev-parse"]:
            return git_ops.CmdResult(0, "1" * 40 + "\n", "")
        if cmd[:2] == ["git", "write-tree"]:
            return git_ops.CmdResult(0, "3" * 40 + "\n", "")   # != arbre de la branche → commit
        if cmd[:2] == ["git", "commit-tree"]:
            return git_ops.CmdResult(0, "4" * 40 + "\n", "")
        return other_ok(cmd, **kwargs)

    monkeypatch.setattr(git_ops, "run", Mock(side_effect=run_side_effect))
    assert not git_ops.commit_and_push(tmp_path, "feature", "msg", "ns", "repo", "tok").ok
    assert push_fail.call_count == 3
    # Lot 84 : chaque essai pousse le MÊME SHA vérifié (le commit-tree "4"), pas le
    # nom de branche — un processus qui avancerait la branche entre-temps ne change
    # rien aux octets envoyés.
    for call in push_fail.call_args_list:
        assert call.args[0][3] == f"{'4' * 40}:refs/heads/feature"


def test_git_http_low_speed_and_no_prompt():
    env = git_ops._git_auth_env("fake")
    assert env["GIT_HTTP_LOW_SPEED_LIMIT"] == "1000"
    assert env["GIT_HTTP_LOW_SPEED_TIME"] == "30"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_config_refuses_disabled_git_timeout(monkeypatch, value):
    monkeypatch.setenv("GIT_TIMEOUT_SEC", value)
    with pytest.raises(ValueError):
        Config()


def test_pipeline_passes_git_timeout(config, sample_issue):
    config.git_timeout_sec = 13
    checkout, _ = _run(config, FakeGitLab([sample_issue]), FakeTelegram())
    assert checkout.call_args.kwargs["timeout"] == 13
    _, push = _run_commit_push(config, FakeGitLab(), FakeTelegram(), ["todo-backend"], [_desc(1)])
    assert push.call_args.kwargs["timeout"] == 13


@pytest.mark.parametrize("value", ["NaN", "Infinity", "86401", "true"])
def test_invalid_timeout_over_http_returns_json_400(local_server, tmp_path, value):
    address, token = local_server
    conn = http.client.HTTPConnection(*address, timeout=3)
    try:
        body = '{"cmd":["npm"],"cwd":"' + str(tmp_path) + '","timeout":' + value + '}'
        conn.request("POST", "/run", body=body.encode(),
                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()
    finally:
        conn.close()


def test_real_git_process_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_KILL_ESCAPED", "false")
    start = time.monotonic()
    result = git_ops.run(["git", "-c", "alias.lot2slow=!sleep 20", "lot2slow"], tmp_path, timeout=0.15)
    assert result.exit_code == 124
    assert "timeout" in result.stderr
    assert time.monotonic() - start < 3


def test_server_default_four_mib_retains_final_tail(tmp_path):
    size = server.MAX_OUTPUT
    result = server.execute([sys.executable, "-c",
                             f"import os; os.write(1,b'X'*({size}+100000)+b'FINAL')"],
                            tmp_path, 5, {}, False)
    assert result["returncode"] == 0
    assert len(result["stdout"].encode()) == size
    assert result["stdout"].endswith("FINAL")
    assert result["stdout_truncated"]

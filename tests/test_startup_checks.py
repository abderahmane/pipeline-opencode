"""Vrais précontrôles locaux ; appels GitLab remplacés par GETs fixtures."""
from __future__ import annotations

import os
import subprocess
import sys
from unittest.mock import Mock

import pytest
import requests

import main
from opencode_pipeline import startup_check as checks
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.config_check import CheckResult


@pytest.fixture
def ready(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_RUNNER_URL", raising=False)
    monkeypatch.delenv("AGENT_RUNNER_TOKEN", raising=False)
    for key in ("OPENCODE_LOG_MAX_BYTES", "OPENCODE_RETURN_MAX_BYTES", "CHROME_BIN"):
        monkeypatch.delenv(key, raising=False)
    data = tmp_path / "data"
    repo = data / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    config = Config(data_dir=data, state_dir=tmp_path / "state", repos=[RepoConfig("repo", "docs")],
                    gitlab_token="fixture-token", tasks_project="fixture/tasks", secret_scan_enabled=False,
                    ecc_enabled=False, task_e2e_enabled=False, egress_proxy_required=False)
    original_which = checks.shutil.which
    monkeypatch.setattr(checks.shutil, "which", lambda name: "/fixture/opencode" if name == "opencode" else original_which(name))
    response = Mock()
    response.status_code = 200
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    get = Mock(return_value=response)
    monkeypatch.setattr(checks.requests, "get", get)
    return config, get


def valid_health(config):
    return {"protocol": 3, "ok": True, "single_execution": True, "secrets": [],
            "workspace_root": str(config.data_dir.resolve()), "max_connections": 8,
            "read_timeout_sec": 5, "request_deadline_sec": 15, "write_timeout_sec": 10,
            "tools": {"opencode": True, "mvn": True, "java": True, "npm": True,
                      "chromium": True, "node": True, "npx": True}, "busy": False,
            # Lot 94 : l'état du confinement cgroup fait partie du contrat v3.
            "cgroup": {"ready": True, "required": True,
                       "detail": "sous-groupe créé puis supprimé : filet opérationnel (fixture)"}}


def setup_main(monkeypatch, config):
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(main, "Config", lambda: config)
    monkeypatch.setattr(main, "configure_logging", lambda: "INFO")
    monkeypatch.setattr(main, "_install_sigterm_handler", lambda: None)
    monkeypatch.setattr(main, "deny_proc_inspection", lambda: True)
    run = Mock(return_value={"outcome": "no_tasks"})
    monkeypatch.setattr(main, "run_pipeline", run)
    return run


def test_success_real_local_checks_only_readonly_git_and_get(ready):
    config, get = ready
    assert checks.run_startup_checks(config)
    assert get.call_count == 2
    for call in get.call_args_list:
        assert call.kwargs["allow_redirects"] is False and call.kwargs["stream"] is True
        assert call.kwargs["timeout"] == (3, 10)
    assert not list(config.data_dir.rglob(".startup-*"))
    assert not list(config.state_root.rglob(".startup-*"))


def test_actual_main_checks_before_run(ready, monkeypatch):
    config, get = ready
    run = setup_main(monkeypatch, config)
    events = []
    original = checks.startup_checks
    monkeypatch.setattr(checks, "startup_checks", lambda c, **kwargs: events.append("checks") or original(c, **kwargs))
    run.side_effect = lambda *a, **k: events.append("run") or {"outcome": "no_tasks"}
    assert main.main() == 0
    assert events == ["checks", "run"] and get.call_count == 2


@pytest.mark.parametrize("mode", ["missing_repo", "bad_log_limit", "bad_tools", "gitlab_denied",
                                  "repo_symlink", "state_in_repo", "state_symlink", "history_symlink",
                                  "missing_model", "unknown_type", "not_git", "bad_proxy"])
def test_refused_main_never_enters_pipeline(ready, monkeypatch, tmp_path, mode):
    config, get = ready
    run = setup_main(monkeypatch, config)
    (config.data_dir / "repo" / "dirty.txt").write_text("keep dirty work")
    before = (config.data_dir / "repo" / "dirty.txt").read_bytes()
    if mode == "missing_repo":
        config.repos = [RepoConfig("absent", "docs")]
    elif mode == "bad_log_limit":
        monkeypatch.setenv("OPENCODE_LOG_MAX_BYTES", "2")
    elif mode == "bad_tools":
        monkeypatch.setattr(checks.shutil, "which", lambda name: None)
    elif mode == "gitlab_denied":
        get.return_value.status_code = 403
    elif mode == "repo_symlink":
        link = config.data_dir / "linked"
        link.symlink_to(config.data_dir / "repo", target_is_directory=True)
        config.repos = [RepoConfig("linked", "docs")]
    elif mode == "state_in_repo":
        config.state_dir = config.data_dir / "repo" / "state"
    elif mode == "state_symlink":
        other = tmp_path / "target"
        other.mkdir()
        config.state_dir.symlink_to(other, target_is_directory=True)
    elif mode == "history_symlink":
        config.state_root.mkdir()
        config.history_file.symlink_to(config.data_dir / "repo" / "dirty.txt")
    elif mode == "missing_model":
        config.model_dev = ""
    elif mode == "unknown_type":
        config.repos = [RepoConfig("repo", "imaginary")]
    elif mode == "not_git":
        (config.data_dir / "plain").mkdir()
        config.repos = [RepoConfig("plain", "docs")]
    else:
        config.egress_proxy_required = True
        monkeypatch.setattr("opencode_pipeline.egress.proxy_url", lambda: "")
    assert main.main() == 4
    run.assert_not_called()
    assert (config.data_dir / "repo" / "dirty.txt").read_bytes() == before
    assert not config.lock_file.exists() and not config.heartbeat_file.exists()
    assert not list(tmp_path.rglob(".startup-*"))


@pytest.mark.parametrize("name", ["../outside", "/tmp/x", ".", "..", "a/b"])
def test_invalid_names_refused_before_probe(ready, name, monkeypatch):
    config, get = ready
    config.repos = [RepoConfig(name, "docs")]
    probe = Mock()
    monkeypatch.setattr(checks, "_probe", probe)
    assert not checks.run_startup_checks(config)
    probe.assert_not_called()
    get.assert_not_called()


def test_fixed_legacy_probe_and_dirty_tree_untouched(ready):
    config, _ = ready
    sentinel = config.data_dir / ".config_check_write_test"
    sentinel.write_text("not the probe")
    dirty = config.data_dir / "repo" / "untracked"
    dirty.write_text("dirty permitted until per-task validation")
    assert checks.run_startup_checks(config)
    assert sentinel.read_text() == "not the probe" and dirty.read_text().startswith("dirty")
    assert not list(config.data_dir.rglob(".startup-*"))


@pytest.mark.parametrize("key,value", [
    ("protocol", 1), ("protocol", 2), ("single_execution", False), ("secrets", ["GITLAB_TOKEN"]),
    ("ok", False), ("workspace_root", "/wrong"), ("tools", {"opencode": False}),
    ("max_connections", 1000), ("max_connections", True), ("read_timeout_sec", float("nan")),
    ("request_deadline_sec", None), ("write_timeout_sec", True), ("busy", True),
    # Lot 94 : champ cgroup mal formé (contrat v3) ou filet manant exigé.
    ("cgroup", None), ("cgroup", {"ready": True}), ("cgroup", {"ready": "oui", "required": True, "detail": "x"}),
])
def test_remote_contract_strict(ready, monkeypatch, key, value):
    config, get = ready
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a" * 40)
    info = valid_health(config)
    info[key] = value
    monkeypatch.setattr(checks.agent_runner, "health", lambda: info)
    assert not checks.run_startup_checks(config)
    get.assert_not_called()


def test_remote_checks_tools_on_remote_not_local(ready, monkeypatch):
    config, _ = ready
    config.repos = [RepoConfig("repo", "spring")]
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a" * 40)
    monkeypatch.setattr(checks.agent_runner, "health", lambda: valid_health(config))
    original = checks.shutil.which
    monkeypatch.setattr(checks.shutil, "which", lambda tool: original(tool) if tool == "git" else None)
    assert checks.run_startup_checks(config)


@pytest.mark.parametrize("location", ["data", "subdata", "parent"])
def test_remote_state_must_be_disjoint(ready, monkeypatch, location):
    config, get = ready
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    config.state_dir = {"data": config.data_dir, "subdata": config.data_dir / "state",
                        "parent": config.data_dir.parent}[location]
    assert not checks.run_startup_checks(config)
    get.assert_not_called()


def test_remote_unavailable_no_secret_leak(ready, monkeypatch, caplog):
    config, get = ready
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "x" * 40)
    secret = "do-not-print-this-secret"
    monkeypatch.setattr(checks.agent_runner, "health", Mock(side_effect=OSError(secret)))
    assert not checks.run_startup_checks(config) and secret not in caplog.text
    get.assert_not_called()


def test_uncaught_check_exception_is_refusal(ready, monkeypatch, caplog):
    config, _ = ready
    monkeypatch.setattr(checks, "startup_checks", Mock(side_effect=RuntimeError("secret-value")))
    assert not checks.run_startup_checks(config)
    assert "secret-value" not in caplog.text


def test_optional_failure_does_not_block(ready, monkeypatch):
    config, _ = ready
    monkeypatch.setattr(checks, "check_secret_scan", lambda c: [CheckResult("optional", False, critical=False)])
    assert checks.run_startup_checks(config)


def test_critical_security_tool_absent_blocks(ready, monkeypatch):
    config, get = ready
    monkeypatch.setattr(checks, "check_agentshield", lambda c: [CheckResult("scan", False)])
    assert not checks.run_startup_checks(config)
    get.assert_not_called()


def test_gitlab_redirect_rejected_and_no_body_read(ready):
    config, get = ready
    get.return_value.status_code = 302
    assert not checks.run_startup_checks(config)
    get.return_value.json.assert_not_called()
    get.return_value.iter_content.assert_not_called()


def test_gitlab_transport_failure_sanitized(ready, caplog):
    config, get = ready
    get.side_effect = requests.RequestException("SECRET-ERROR")
    assert not checks.run_startup_checks(config)
    assert "SECRET-ERROR" not in caplog.text


def test_failed_fsync_probe_deleted(ready, monkeypatch):
    config, _ = ready
    monkeypatch.setattr(checks.os, "fsync", Mock(side_effect=OSError("disk full")))
    assert not checks.run_startup_checks(config)
    assert not list(config.data_dir.rglob(".startup-*"))
    assert not list(config.state_root.rglob(".startup-*"))


def test_maintenance_commands_do_not_need_preflight(ready, monkeypatch):
    config, _ = ready
    run = setup_main(monkeypatch, config)
    guard = Mock(side_effect=AssertionError("not used"))
    monkeypatch.setattr(main, "run_startup_checks", guard)
    monkeypatch.setattr(main, "run_history", lambda *a: 0)
    monkeypatch.setattr(main, "run_stats", lambda *a: 0)
    monkeypatch.setattr(main, "run_check_config", lambda *a: 0)
    for command in ("--history", "--stats", "--check-config"):
        monkeypatch.setattr(sys, "argv", ["main.py", command])
        assert main.main() == 0
    guard.assert_not_called()
    run.assert_not_called()


def test_dry_run_and_target_still_preflight(ready, monkeypatch):
    config, _ = ready
    config.dry_run = True
    run = setup_main(monkeypatch, config)
    monkeypatch.setattr(sys, "argv", ["main.py", "--issue", "12"])
    monkeypatch.setattr(main, "run_startup_checks", lambda c, **kwargs: False)
    assert main.main() == 4
    run.assert_not_called()


def test_unsafe_git_config_blocks_before_gitlab(ready):
    config, get = ready
    subprocess.run(["git", "-C", str(config.data_dir / "repo"), "config", "include.path", "/tmp/fixture"], check=True)
    assert not checks.run_startup_checks(config)
    get.assert_not_called()


def test_fifo_and_hardlink_state_refused(ready, tmp_path):
    config, _ = ready
    config.state_root.mkdir()
    os.mkfifo(config.heartbeat_file)
    assert not checks.run_startup_checks(config)
    config.heartbeat_file.unlink()
    target = tmp_path / "real"
    target.write_text("keep")
    os.link(target, config.history_file)
    assert not checks.run_startup_checks(config)
    assert target.read_text() == "keep"


def test_history_lock_symlink_refused(ready, tmp_path):
    config, _ = ready
    config.state_root.mkdir()
    target = tmp_path / "unrelated"
    target.write_text("keep")
    from pathlib import Path
    Path(str(config.history_file) + ".lock").symlink_to(target)
    assert not checks.run_startup_checks(config)
    assert target.read_text() == "keep"


def test_real_agent_health_contract_consumed_without_run(ready, monkeypatch):
    import threading

    from opencode_pipeline import agent_server as server
    config, _ = ready
    class Handler(server._Handler):
        root = config.data_dir.resolve()
        token = "b" * 40
    monkeypatch.setattr(server, "present_secrets", lambda: [])
    monkeypatch.setattr(checks.shutil, "which", lambda tool: "/fixture/" + tool)
    httpd = server.LimitedHTTPServer(("127.0.0.1", 0), Handler, (8, 5., 15., 10.))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    thread.start()
    run = Mock(side_effect=AssertionError("health cannot run commands"))
    monkeypatch.setattr(server, "execute", run)
    monkeypatch.setenv("AGENT_RUNNER_URL", f"http://127.0.0.1:{httpd.server_port}")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", Handler.token)
    try:
        results = checks.check_execution(config)
        assert all(r.ok for r in results)
        run.assert_not_called()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(1)


# --- Sonde « Version d'opencode » (run réel #19 : en mode agent, le binaire qui
# --- exécute les modèles est celui du service agent, pas celui du conteneur pipeline).

def _with_opencode_model(config):
    import dataclasses
    return dataclasses.replace(config, model_dev="opencode/deepseek-v4.1-flash-free")


def test_opencode_version_probed_through_agent_service(ready, monkeypatch):
    config, _ = ready
    config = _with_opencode_model(config)
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://agent:8765")
    calls = {}

    def fake_run_remote(cmd, *, cwd, timeout, capture_output, text, **kwargs):
        calls.update(cmd=cmd, cwd=cwd)
        return subprocess.CompletedProcess(cmd, 0, stdout="1.18.34\n", stderr="")

    monkeypatch.setattr(checks.agent_runner, "run_remote", fake_run_remote)
    result = checks.check_opencode_version(config)
    assert result.ok is True
    assert "1.18.34 (service agent)" in result.detail
    assert calls["cmd"] == ["opencode", "--version"]
    assert calls["cwd"] == config.data_dir


def test_opencode_version_agent_service_failure_is_non_critical(ready, monkeypatch):
    config, _ = ready
    config = _with_opencode_model(config)
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://agent:8765")
    monkeypatch.setattr(checks.agent_runner, "run_remote", Mock(side_effect=OSError("HTTP 503")))
    result = checks.check_opencode_version(config)
    assert result.ok is False and result.critical is False
    assert "sonde via le service agent impossible" in result.detail


def test_opencode_version_local_failure_detail_has_code_and_output(ready, monkeypatch):
    """Mono-conteneur : l'échec du run #19 était indiagnosable (« en échec » sans cause).
    Le détail porte désormais le code de sortie et un extrait de la sortie."""
    from opencode_pipeline.git_ops import CmdResult
    config, _ = ready
    config = _with_opencode_model(config)
    monkeypatch.setattr(checks, "run", Mock(return_value=CmdResult(1, "", "unknown flag: --version")))
    result = checks.check_opencode_version(config)
    assert result.ok is False and result.critical is False
    assert "code 1" in result.detail and "unknown flag" in result.detail

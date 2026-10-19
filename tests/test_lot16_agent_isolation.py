"""Lot 16 : conteneur IA séparé, hooks/config git, lockfile npm et Renovate."""
import json
import subprocess
from pathlib import Path

import pytest

from opencode_pipeline import (
    agent_runner,
    agent_server,
    config_check,
    git_ops,
    opencode_runner,
    tests_runner,
)

ROOT = Path(__file__).resolve().parent.parent


def test_unsafe_git_keys_detected():
    listing = "\0".join([
        "core.bare\nfalse", "filter.x.clean\nsh evil.sh", "url.https://evil/.insteadof\nhttps://gitlab.com/",
        "remote.origin.pushurl\nhttps://evil", "include.path\n../x", "user.name\nbot",
        "core.hookspath\n.husky", "diff.pdf.textconv\nsh", "",
    ])
    keys = git_ops.find_unsafe_git_keys(listing)
    assert "filter.x.clean" in keys and "include.path" in keys and "remote.origin.pushurl" in keys
    assert "diff.pdf.textconv" in keys and any(k.startswith("url.") for k in keys)
    assert "user.name" not in keys and "core.bare" not in keys and "core.hookspath" not in keys


def test_unsafe_git_keys_allowlist():
    assert git_ops.find_unsafe_git_keys("filter.lfs.clean\ngit-lfs clean", frozenset({"filter.lfs.clean"})) == []
    assert git_ops.allowed_git_keys({"PIPELINE_GIT_ALLOWED_KEYS": "Filter.LFS.clean, x.y"}) == {"filter.lfs.clean", "x.y"}


def test_safe_git_settings_and_opt_out():
    assert ("core.hooksPath", "/dev/null") in git_ops.safe_git_settings({})
    assert git_ops.safe_git_settings({"PIPELINE_GIT_HOOKS": "true"}) == []


def test_with_safe_git_config_appends_after_token_helpers():
    env = git_ops._git_auth_env("tok")
    out = git_ops.with_safe_git_config(env, [("core.hooksPath", "/dev/null")])
    assert out["GIT_CONFIG_COUNT"] == "5"
    assert out["GIT_CONFIG_KEY_1"] == "credential.https://gitlab.com.helper"
    assert (out["GIT_CONFIG_KEY_4"], out["GIT_CONFIG_VALUE_4"]) == ("core.hooksPath", "/dev/null")


def test_git_child_env_only_for_git(monkeypatch):
    monkeypatch.delenv("PIPELINE_GIT_HOOKS", raising=False)
    env = git_ops._git_child_env(["git", "status"], None)
    assert env is not None and "core.hooksPath" in env.values()
    assert git_ops._git_child_env(["npm", "test"], None) is None
    assert git_ops._git_child_env(["npm", "test"], {"A": "1"}) == {"A": "1"}


def test_stage_changes_refuses_unsafe_config(monkeypatch, tmp_path):
    monkeypatch.setattr(git_ops, "unsafe_git_config_keys", lambda d: ["filter.x.clean"])
    calls = []
    monkeypatch.setattr(git_ops, "run", lambda *a, **k: calls.append(a) or git_ops.CmdResult(0, "", ""))
    with pytest.raises(git_ops.UnsafeGitConfig):
        git_ops.stage_changes(tmp_path)
    assert calls == []


def test_env_overrides_filters_secrets():
    base = {"PATH": "/bin", "HTTPS_PROXY": "p"}
    child = {"PATH": "/evil", "HTTPS_PROXY": "p", "OPENCODE_CONFIG_CONTENT": "{}", "GITLAB_TOKEN": "x",
             "GIT_CONFIG_COUNT": "1", "LD_PRELOAD": "x.so"}
    kept, dropped = agent_runner.env_overrides(child, base)
    assert kept == {"OPENCODE_CONFIG_CONTENT": "{}"}
    assert dropped == ["GITLAB_TOKEN", "GIT_CONFIG_COUNT", "LD_PRELOAD", "PATH"]


def test_run_remote_contract(monkeypatch, tmp_path):
    sent = {}

    def fake_request(path, payload, environ, timeout):
        sent.update(payload)
        return {"returncode": 3, "stdout": "out", "stderr": "", "timed_out": False, "not_found": False}

    monkeypatch.setattr(agent_runner, "_request", fake_request)
    log = tmp_path / "log.txt"
    with open(log, "w") as f:
        proc = agent_runner.run_remote(["opencode", "run"], cwd=tmp_path, timeout=5, env={},
                                       stdout=f, stderr=subprocess.STDOUT)
    assert proc.returncode == 3 and log.read_text() == "out" and sent["merge_stderr"] is True
    p = agent_runner.run_remote(["npm", "test"], cwd=tmp_path, capture_output=True, text=True)
    assert p.stdout == "out"


def test_run_remote_timeout_and_not_found(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "_request", lambda *a: {"timed_out": True, "stdout": "x"})
    with pytest.raises(subprocess.TimeoutExpired):
        agent_runner.run_remote(["npm", "test"], cwd=tmp_path, timeout=1)
    monkeypatch.setattr(agent_runner, "_request", lambda *a: {"not_found": True, "stderr": "npm"})
    with pytest.raises(FileNotFoundError):
        agent_runner.run_remote(["npm", "test"], cwd=tmp_path)


def test_validate_request(tmp_path):
    root = tmp_path.resolve()
    (root / "repo").mkdir()
    cmd, cwd, timeout, env, merge = agent_server.validate_request(
        {"cmd": ["npm", "test"], "cwd": str(root / "repo"), "timeout": 10, "env": {"A": "1"}}, root)
    assert cmd == ["npm", "test"] and cwd == root / "repo" and timeout == 10.0 and not merge
    bad = [
        {"cmd": ["git", "push"], "cwd": str(root)},
        {"cmd": ["sh", "-c", "x"], "cwd": str(root)},
        {"cmd": ["npm", "test"], "cwd": "/etc"},
        {"cmd": ["npm", "test"], "cwd": str(root / "repo" / ".." / "..")},
        {"cmd": ["npm", "test"], "cwd": str(root), "env": {"GITLAB_TOKEN": "x"}},
        {"cmd": ["npm", "test"], "cwd": str(root), "timeout": -1},
    ]
    for payload in bad:
        with pytest.raises(agent_server.BadRequest):
            agent_server.validate_request(payload, root)


def test_agent_server_refuses_secrets():
    assert agent_server.present_secrets({"GITLAB_TOKEN": "x", "A": "1"}) == ["GITLAB_TOKEN"]
    with pytest.raises(SystemExit):
        agent_server.main({"AGENT_RUNNER_TOKEN": "a" * 40, "GITLAB_TOKEN": "x"})
    with pytest.raises(SystemExit):
        agent_server.main({"AGENT_RUNNER_TOKEN": "court"})


def test_ai_and_tests_dispatch(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(agent_runner, "run_remote", lambda cmd, **k: seen.append(cmd[0]) or
                        subprocess.CompletedProcess(cmd, 0, "ok", ""))
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://agent:8765")
    opencode_runner._run_ai(["opencode", "run"], cwd=tmp_path)
    assert tests_runner.run(["npm", "test"], cwd=tmp_path).ok
    assert seen == ["opencode", "npm"]
    monkeypatch.delenv("AGENT_RUNNER_URL")
    monkeypatch.setattr(opencode_runner, "run_in_process_group", lambda cmd, **k: seen.append("local") or
                        subprocess.CompletedProcess(cmd, 0, "", ""))
    opencode_runner._run_ai(["opencode", "run"], cwd=tmp_path)
    assert seen[-1] == "local"


def test_check_agent_isolation(config):
    env = {"AGENT_RUNNER_URL": "http://agent:8765", "AGENT_RUNNER_TOKEN": "t"}
    assert not config_check.check_agent_isolation(config, {})[0].ok
    assert not config_check.check_agent_isolation(config, {})[0].critical
    # Lot 94 : le contrat v3 porte l'état du confinement cgroup — OK si le filet
    # est prêt, refus critique s'il manque (toute commande serait refusée), refus
    # clair si le service ne le signale pas (contrat antérieur).
    pret = {"secrets": [], "protocol": 3,
            "cgroup": {"ready": True, "required": True, "detail": "filet opérationnel"}}
    assert config_check.check_agent_isolation(config, env, health=lambda: pret)[0].ok
    manquant = config_check.check_agent_isolation(
        config, env, health=lambda: {"secrets": [], "protocol": 3,
                                     "cgroup": {"ready": False, "required": True,
                                                "detail": "racine introuvable : CGROUP_DELEGUE"}})[0]
    assert not manquant.ok and manquant.critical and "CGROUP_DELEGUE" in manquant.detail
    ancien = config_check.check_agent_isolation(config, env, health=lambda: {"secrets": []})[0]
    assert not ancien.ok and "contrat v3" in ancien.detail
    bad = config_check.check_agent_isolation(config, env, health=lambda: {"secrets": ["GITLAB_TOKEN"]})[0]
    assert not bad.ok and bad.critical


def test_compose_agent_has_no_pipeline_env():
    text = (ROOT / "docker-compose.agent.yml").read_text()
    agent = text.split("  pipeline:")[0]
    assert "env_file: .env\n" not in agent and ".env.agent" in agent
    assert "GITLAB_TOKEN:" not in agent and "AGENT_RUNNER_URL: http://agent:8765" in text


def test_npm_lock_ci_and_renovate():
    ci = (ROOT / ".gitlab-ci.yml").read_text()
    assert "npm-lock:" in ci and "npm install --package-lock-only" in ci and "sync-args.js --check" in ci
    block = ci.split("npm-lock:")[1].split("\nrenovate:")[0]
    assert "allow_failure" not in block
    cfg = json.loads((ROOT / "renovate.json").read_text())
    assert cfg["minimumReleaseAge"] and any("sync-args.js" in " ".join(r.get("postUpgradeTasks", {}).get("commands", []))
                                            for r in cfg["packageRules"])
    for f in ("sync-args.js", "compare-lock.js"):
        assert (ROOT / "docker/npm-tools" / f).is_file()

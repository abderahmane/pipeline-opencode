"""Tests du lot 20 : règles du pipeline pour l'IA, commit et push refusés à l'IA."""
from __future__ import annotations

import json
from types import SimpleNamespace

from opencode_pipeline import agent_permissions as ap
from opencode_pipeline import config_check, git_ops, pipeline
from opencode_pipeline.agent_permissions import (
    OPENCODE_INLINE_CONFIG,
    agent_permission_env,
    decide,
)


def _inline(env):
    return json.loads(agent_permission_env(env)[OPENCODE_INLINE_CONFIG])


def test_commit_push_and_history_writes_denied_by_default():
    rules = _inline({})["permission"]["bash"]
    for cmd in ("git commit -m fix", "git commit -am x", "git -C . commit -m x", "git push origin feat",
                "git push", "git -c x=y push origin feat", "git merge main", "git rebase main",
                "git tag v1", "git switch main", "git checkout -b other"):
        assert decide(rules, cmd) == "deny", cmd
    for cmd in ("git status", "git diff", "git log --oneline -5", "git add -A",
                "git checkout -- src/a.ts", "npm test"):
        assert decide(rules, cmd) == "allow", cmd


def test_allow_git_write_restores_push_but_not_force():
    rules = _inline({"AGENT_ALLOW_GIT_WRITE": "true"})["permission"]["bash"]
    assert decide(rules, "git push origin feat") == "allow"
    assert decide(rules, "git commit -m x") == "allow"
    assert decide(rules, "git push --force origin feat") == "deny"


def test_rules_file_added_to_instructions_and_existing_kept():
    path = str(ap.AGENT_RULES_FILE)
    assert ap.AGENT_RULES_FILE.name == "agent_rules.md"
    assert _inline({})["instructions"] == [path]
    existing = json.dumps({"instructions": ["docs/team.md"]})
    assert _inline({OPENCODE_INLINE_CONFIG: existing})["instructions"] == ["docs/team.md", path]
    assert "instructions" not in _inline({"PIPELINE_AGENT_RULES": "false"})


def test_rules_still_sent_when_permissions_disabled():
    inline = _inline({"AGENT_PERMISSIONS_ENABLED": "false"})
    assert "permission" not in inline and inline["instructions"] == [str(ap.AGENT_RULES_FILE)]
    assert agent_permission_env({"AGENT_PERMISSIONS_ENABLED": "false", "PIPELINE_AGENT_RULES": "false"}) == {}


def test_probe_expects_git_writes_denied():
    expected = dict(ap.probe_commands({}))
    assert expected["git push origin main"] == "deny" and expected["git commit -m x"] == "deny"
    assert dict(ap.probe_commands({"AGENT_ALLOW_GIT_WRITE": "true"}))["git push origin main"] == "allow"
    assert ap.check_rules(_inline({})["permission"]["bash"]) == []


def _fake_run(calls):
    def run(cmd, cwd=None, **kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(ok=True, stdout="", stderr="", returncode=0)
    return run


def test_undo_agent_commit_restores_branch_and_keeps_files(monkeypatch, tmp_path):
    before = ("refs/heads/feat", "aaa")
    positions = iter([("refs/heads/other", "bbb"), before])
    calls = []
    monkeypatch.setattr(git_ops, "git_position", lambda repo: next(positions))
    monkeypatch.setattr(git_ops, "run", _fake_run(calls))
    msg = git_ops.undo_agent_git_writes(tmp_path, before)
    assert msg and not msg.startswith("ÉCHEC")
    assert ["git", "symbolic-ref", "HEAD", "refs/heads/feat"] in calls
    assert ["git", "reset", "-q", "--soft", "aaa"] in calls
    assert not any("--hard" in c for c in calls)


def test_undo_nothing_when_unchanged_or_unknown(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(git_ops, "run", _fake_run(calls))
    monkeypatch.setattr(git_ops, "git_position", lambda repo: ("refs/heads/feat", "aaa"))
    assert git_ops.undo_agent_git_writes(tmp_path, ("refs/heads/feat", "aaa")) is None
    assert git_ops.undo_agent_git_writes(tmp_path, None) is None
    assert calls == []


def test_undo_failure_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(git_ops, "run", _fake_run([]))
    monkeypatch.setattr(git_ops, "git_position", lambda repo: ("refs/heads/feat", "bbb"))
    assert git_ops.undo_agent_git_writes(tmp_path, ("refs/heads/feat", "aaa")).startswith("ÉCHEC")


def test_guarded_run_task_flags_agent_commits(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "run_task", lambda repo_dir, *a, **k: (0, "ok"))
    monkeypatch.setattr(pipeline, "git_position", lambda repo: ("refs/heads/feat", "aaa"))
    monkeypatch.setattr(pipeline, "undo_agent_git_writes", lambda repo, before: "commit de l'IA annulé")
    code, out = pipeline._run_task_guarded(tmp_path, "p", "m")
    assert code == 0 and "commit de l'IA annulé" in out
    monkeypatch.setattr(pipeline, "undo_agent_git_writes", lambda repo, before: "ÉCHEC : x")
    code, out = pipeline._run_task_guarded(tmp_path, "p", "m")
    assert code != 0 and "ÉCHEC" in out
    monkeypatch.setattr(pipeline, "undo_agent_git_writes", lambda repo, before: None)
    assert pipeline._run_task_guarded(tmp_path, "p", "m") == (0, "ok")


def test_check_config_reports_git_writes_and_rules(config, monkeypatch):
    for name in ("OPENCODE_CONFIG_CONTENT", "AGENT_BASH_DENY", "AGENT_PERMISSIONS_ENABLED",
                 "AGENT_ALLOW_GIT_WRITE", "PIPELINE_AGENT_RULES"):
        monkeypatch.delenv(name, raising=False)
    [result] = config_check.check_agent_permissions(config)
    assert result.ok and "git commit" in result.detail
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "true")
    [result] = config_check.check_agent_permissions(config)
    assert not result.ok and not result.critical
    monkeypatch.setenv("PIPELINE_AGENT_RULES", "false")
    [result] = config_check.check_agent_rules(config)
    assert not result.ok and not result.critical

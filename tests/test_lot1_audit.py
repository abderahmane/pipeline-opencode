"""Lot 1 de l'audit v28 : budget d'auto-correction (E), erreurs git (F), état hors du
volume de l'agent, secrets internes et masquage des tokens en clair."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import config_check, git_ops
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import (
    UNREADABLE_GIT_CONFIG,
    CmdResult,
    GitCommandError,
    UnsafeGitConfig,
    commit_and_push,
    has_changes,
    redact_text,
    stage_changes,
    unsafe_git_config_keys,
)
from opencode_pipeline.hardening import SECRET_ENV_VARS, untrusted_env
from opencode_pipeline.pipeline import (
    AutocorrectOutcome,
    _test_commit_push,
    _test_with_autocorrect,
)

ROOT = Path(__file__).resolve().parent.parent


# --- E : budget cumulé ---------------------------------------------------------------------

def _clocked_autocorrect(tmp_path, *, budget, fix_cost, attempts=1):
    cfg = Config(data_dir=tmp_path, repos=[RepoConfig("known", "node")], test_fix_max_attempts=attempts,
                 test_fix_max_total_sec=budget, timeout_dev_sec=1800, timeout_test_sec=900)
    clock = [0.0]
    test_timeouts: list[float] = []
    fix_timeouts: list[float] = []

    def fake_tests(repo, kind, timeout):
        test_timeouts.append(timeout)
        if len(test_timeouts) == 1:
            return CmdResult(1, "", "assertion failed")   # tests initiaux : hors budget
        clock[0] += timeout
        return CmdResult(1, "", "toujours rouge")

    def fake_fix(repo_dir, prompt, model, timeout, *a, **k):
        fix_timeouts.append(timeout)
        clock[0] += fix_cost
        return 0, "fix"

    with patch("opencode_pipeline.pipeline.time.monotonic", side_effect=lambda: clock[0]), \
         patch("opencode_pipeline.pipeline.run_tests", side_effect=fake_tests), \
         patch("opencode_pipeline.pipeline._run_task_guarded", side_effect=fake_fix), \
         patch("opencode_pipeline.pipeline.snapshot_tree", return_value=None):
        outcome = _test_with_autocorrect(cfg, "known", tmp_path, "node")
    return outcome, clock[0], test_timeouts, fix_timeouts


def test_retest_is_bounded_by_the_remaining_budget(tmp_path):
    outcome, elapsed, test_timeouts, _ = _clocked_autocorrect(tmp_path, budget=1, fix_cost=1.0)
    assert test_timeouts == [900, 1]          # avant : [900, 900]
    assert elapsed <= 1 + 1                   # au plus 1 s de dépassement
    assert outcome.attempts == 1


def test_cumulative_budget_covers_fixes_and_retests(tmp_path):
    # budget 1000 s, chaque correction 300 s, chaque revérification bornée par ce qui reste
    outcome, elapsed, test_timeouts, fix_timeouts = _clocked_autocorrect(
        tmp_path, budget=1000, fix_cost=300, attempts=5)
    assert elapsed <= 1000 + 1
    assert all(t <= 1000 for t in fix_timeouts)
    assert test_timeouts[1] == 700            # 1000 - 300 : pas timeout_test_sec (900)
    assert not outcome.result.ok


# --- F : erreurs git -------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("a")
    _git(r, "add", "a.txt")
    _git(r, "commit", "-q", "-m", "init")
    return r


def test_git_diff_error_is_an_error_not_changes(tmp_path):
    with patch("opencode_pipeline.git_ops.stage_changes"), \
         patch("opencode_pipeline.git_ops.run", return_value=CmdResult(128, "", "fatal: index corrompu")):
        with pytest.raises(GitCommandError, match="128"):
            has_changes(tmp_path)


def test_has_changes_still_reports_1_and_0(repo):
    assert has_changes(repo) is False
    (repo / "a.txt").write_text("b")
    assert has_changes(repo) is True


def test_stage_changes_fails_when_git_add_fails(tmp_path):
    with patch("opencode_pipeline.git_ops.assert_safe_git_config"), \
         patch("opencode_pipeline.git_ops.run", return_value=CmdResult(128, "", "fatal: add")):
        with pytest.raises(GitCommandError, match="git add"):
            stage_changes(tmp_path)


def test_stage_changes_fails_when_the_new_files_list_is_unreadable(tmp_path):
    calls = iter([CmdResult(0, "", ""), CmdResult(128, "", "fatal: diff")])
    with patch("opencode_pipeline.git_ops.assert_safe_git_config"), \
         patch("opencode_pipeline.git_ops.run", side_effect=lambda *a, **k: next(calls)):
        with pytest.raises(GitCommandError, match="nouveaux fichiers"):
            stage_changes(tmp_path)


def test_stage_changes_fails_when_unwanted_files_cannot_be_unstaged(tmp_path):
    calls = iter([CmdResult(0, "", ""), CmdResult(0, ".env\0", ""), CmdResult(1, "", "fatal: rm")])
    with patch("opencode_pipeline.git_ops.assert_safe_git_config"), \
         patch("opencode_pipeline.git_ops.run", side_effect=lambda *a, **k: next(calls)):
        with pytest.raises(GitCommandError, match="indésirables"):
            stage_changes(tmp_path)


def test_unreadable_git_config_is_refused(repo):
    (repo / ".git" / "config").write_text("[[[pas une config\n")
    assert unsafe_git_config_keys(repo) == [UNREADABLE_GIT_CONFIG]
    with pytest.raises(UnsafeGitConfig, match="illisible"):
        has_changes(repo)


def test_commit_and_push_never_commits_on_an_uncertain_index(tmp_path):
    with patch("opencode_pipeline.git_ops.stage_changes", side_effect=GitCommandError("r : git add a échoué")), \
         patch("opencode_pipeline.git_ops.run") as run, patch("opencode_pipeline.git_ops._push") as push:
        result = commit_and_push(tmp_path, "b", "msg", "ns", "r", "tok")
    assert not result.ok and "git add" in result.stderr
    run.assert_not_called()
    push.assert_not_called()


def test_pipeline_marks_git_error_and_pushes_nothing(config):
    from tests.test_pipeline_flow import FakeGitLab, FakeTelegram, _desc
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline._test_with_autocorrect",
               return_value=AutocorrectOutcome(CmdResult(0, "ok", ""), 0)), \
         patch("opencode_pipeline.pipeline.has_changes",
               side_effect=GitCommandError("todo-backend : git add a échoué (exit 128) : glpat-abcdefghijkl")), \
         patch("opencode_pipeline.pipeline.commit_and_push") as commit:
        results = _test_commit_push(config, gitlab, telegram, ["todo-backend"], "feat_x", [_desc(1)])
    assert results[0]["status"] == "git_error"
    commit.assert_not_called()
    assert gitlab.mrs == []
    assert gitlab.statuses_of(1) == ["status::error"]
    everything = " ".join(telegram.messages) + " ".join(b for _, b in gitlab.notes)
    assert "Erreur git" in everything and "glpat-abcdefghijkl" not in everything


# --- secrets -----------------------------------------------------------------------------------

def test_untrusted_env_strips_internal_secrets():
    env = untrusted_env({"AGENT_RUNNER_TOKEN": "x" * 40, "PIPELINE_GIT_TOKEN": "y", "OPENAI_API_KEY": "k"})
    assert env == {"OPENAI_API_KEY": "k"}


def test_agent_server_can_still_hold_its_own_token():
    # Le service agent refuse de démarrer avec SECRET_ENV_VARS : son jeton n'y est pas.
    assert "AGENT_RUNNER_TOKEN" not in SECRET_ENV_VARS


@pytest.mark.parametrize("leaky", [
    "GITLAB_TOKEN=FAKE-GITLAB-TOKEN",
    "export GITLAB_TOKEN='FAKE-GITLAB-TOKEN'",
    "PRIVATE-TOKEN: FAKE-GITLAB-TOKEN",
    "Authorization: Bearer FAKE-GITLAB-TOKEN",
    "erreur avec glpat-FAKEGITLABTOKEN123",
    "https://oauth2:FAKE-GITLAB-TOKEN@gitlab.com/ns/r.git",
])
def test_redact_text_masks_plain_tokens(leaky):
    assert "FAKE" not in redact_text(leaky)


def test_redact_text_masks_the_known_secret_values(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "valeur-sans-motif-42")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a" * 40)
    out = redact_text("x valeur-sans-motif-42 y " + "a" * 40)
    assert "valeur-sans-motif-42" not in out and "a" * 40 not in out


def test_redact_text_leaves_ordinary_text_alone(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "court")   # trop court : jamais remplacé tel quel
    for text in ("rien à masquer", "tests courts OK", "git checkout -b feat_x", "max_tokens = 5 tokens"):
        assert redact_text(text) == text


# --- état hors du volume de l'agent --------------------------------------------------------

def test_state_dir_defaults_to_data_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("STATE_DIR", raising=False)
    cfg = Config(data_dir=tmp_path)
    assert cfg.state_root == tmp_path
    assert cfg.lock_file == tmp_path / ".pipeline-lock"
    assert cfg.history_file == tmp_path / ".pipeline-history.jsonl"


def test_state_dir_moves_the_control_files_but_not_the_logs(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    cfg = Config(data_dir=tmp_path / "data")
    for f in (cfg.lock_file, cfg.heartbeat_file, cfg.history_file, cfg.rejected_issues_file):
        assert f.parent == tmp_path / "state"
    assert cfg.log_dir == tmp_path / "data" / ".pipeline-logs"


def test_check_state_dir_warns_when_state_is_in_the_agent_volume(tmp_path, monkeypatch):
    monkeypatch.delenv("STATE_DIR", raising=False)
    cfg = Config(data_dir=tmp_path)
    res = config_check.check_state_dir(cfg, {"AGENT_RUNNER_URL": "http://agent:8765"})
    assert not res.ok and not res.critical
    assert config_check.check_state_dir(cfg, {}).ok


def test_check_state_dir_accepts_a_separate_writable_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    cfg = Config(data_dir=tmp_path / "data")
    assert config_check.check_state_dir(cfg, {"AGENT_RUNNER_URL": "http://agent:8765"}).ok


def _service_block(compose: str, name: str) -> str:
    lines, out, inside = compose.splitlines(), [], False
    for line in lines:
        if line.startswith("  ") and not line.startswith("   ") and line.strip().endswith(":"):
            inside = line.strip() == f"{name}:"
            continue
        if inside:
            out.append(line)
    return "\n".join(out)


def test_compose_mounts_state_only_in_the_pipeline_service():
    compose = (ROOT / "docker-compose.agent.yml").read_text(encoding="utf-8")
    pipeline, agent = _service_block(compose, "pipeline"), _service_block(compose, "agent")
    assert "STATE_DIR: /state" in pipeline and ":/state" in pipeline
    # « /state » = le répertoire d'état du pipeline. Le tmpfs /home/node/.local/state (état d'opencode,
    # correctif v32) n'est pas ce montage : on refuse « /state » seulement s'il n'est pas précédé d'un
    # caractère de chemin (lettre, point, tiret ou barre oblique).
    assert not re.search(r"(?<![\w./-])/state\b", agent) and "STATE_DIR" not in agent


def test_git_ops_module_exports():
    assert issubclass(git_ops.GitCommandError, RuntimeError)

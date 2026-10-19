"""Avant-tests 1–4 : Git réel local, GitLab/scanner/IA simulés, aucun réseau externe."""
from __future__ import annotations

import copy
import re
from unittest.mock import Mock, patch

import pytest
import requests
from test_agentshield import _on, _scan
from test_git_ops import _git, _setup_remote_and_clone
from test_gitlab_client import FakeResponse
from test_pipeline_flow import FakeGitLab, FakeTelegram, _run, _task

from opencode_pipeline import agentshield, git_ops, opencode_runner, pipeline
from opencode_pipeline.agentshield import ShieldOutcome
from opencode_pipeline.gitlab_client import GitLabClient, GitLabError


@pytest.mark.parametrize("summary", ["", "Écran connexion", "../main --force", "\x00a\nb", "x" * 5000])
def test_branch_is_local_safe_and_unique(summary, monkeypatch):
    ai = Mock(side_effect=AssertionError("aucun appel IA permis"))
    monkeypatch.setattr(opencode_runner, "_run_ai", ai)
    branch = opencode_runner.generate_local_branch_name(summary)
    other = opencode_runner.generate_local_branch_name(summary)
    assert re.fullmatch(r"feat_[a-z0-9_]+_\d{12}_[0-9a-f]{8}", branch)
    assert branch != other
    assert len(branch) <= 85
    ai.assert_not_called()


def test_main_flow_never_calls_legacy_branch_ai(config, sample_issue, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("ancien nommage IA interdit"))
    monkeypatch.setattr(opencode_runner, "_run_ai", forbidden)
    # _run patches local helper; verify direct orchestration actually uses local function.
    monkeypatch.setattr(pipeline, "_create_branches", lambda *a: [])
    outcome = pipeline._run_pipeline_locked(config, FakeGitLab([sample_issue]), FakeTelegram())
    assert outcome["outcome"] == "no_valid_branches"
    assert outcome["branch_name"].startswith("feat_")
    forbidden.assert_not_called()


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("problem", ["missing", "timeout", "bad_json", "exit_error", "os_error"])
def test_unavailable_scan_policy_is_explicit(config, tmp_path, strict, problem):
    _on(config, blocking=strict)
    if problem == "os_error":
        with patch.object(agentshield.shutil, "which", return_value="/bin/agentshield"), \
             patch.object(agentshield, "run_cmd", side_effect=OSError("local failure")):
            outcome = agentshield.scan_repo(tmp_path, config)
    else:
        results = {
            "missing": git_ops.CmdResult(0, "{}", ""),
            "timeout": git_ops.CmdResult(124, "", "[timeout dépassé]"),
            "bad_json": git_ops.CmdResult(0, "not json", ""),
            "exit_error": git_ops.CmdResult(1, "", "error"),
        }
        outcome, _ = _scan(config, tmp_path, results[problem],
                           which=None if problem == "missing" else "/bin/agentshield")
    assert bool(outcome.blocked) is strict
    assert not outcome.scanned
    assert "scan impossible" in outcome.note


@pytest.mark.parametrize("value", [None, ShieldOutcome(), RuntimeError("broken parser")])
def test_strict_scan_helper_fails_closed_even_for_unexpected_results(config, value):
    _on(config)
    kwargs = {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}
    with patch.object(pipeline, "scan_repo", **kwargs):
        outcome = pipeline._scan_before_ai(config.data_dir / "todo-backend", config)
    assert outcome.blocked


def test_all_scans_precede_first_ai_and_status_claim(config):
    events = []
    gl = FakeGitLab()

    def scan(path, *args):
        events.append(("scan", path.name))
        return ShieldOutcome(scanned=True)

    def claim(*args, **kwargs):   # lot 73 : accepte expected_text_fingerprint
        events.append(("claim", args[2]))
        gl.set_status(*args)

    def ai(path, *args, **kwargs):
        events.append(("ai", path.name))
        return 0, "OK"

    gl.set_status_confirmed = claim
    with patch.object(pipeline, "scan_repo", side_effect=scan), \
         patch.object(pipeline, "_run_task_guarded", side_effect=ai):
        repos, results = pipeline._run_tasks(config, gl, FakeTelegram(),
                                             [_task(1, "todo-backend,todo-frontend")],
                                             config.repo_names(), "feat_test")
    assert events[:3] == [("scan", "todo-backend"), ("scan", "todo-frontend"), ("claim", "status::in_progress")]
    assert events[3:5] == [("ai", "todo-backend"), ("ai", "todo-frontend")]
    assert results[0]["success"] and repos == config.repo_names()


def test_second_repo_scan_block_prevents_ai_in_first_repo(config):
    scans = [ShieldOutcome(scanned=True), ShieldOutcome(blocked="critical", scanned=True)]
    gl = FakeGitLab()
    with patch.object(pipeline, "scan_repo", side_effect=scans), \
         patch.object(pipeline, "_run_task_guarded", return_value=(0, "OK")) as ai:
        repos, results = pipeline._run_tasks(config, gl, FakeTelegram(),
                                             [_task(1, "todo-backend,todo-frontend")],
                                             config.repo_names(), "feat_test")
    ai.assert_not_called()
    assert repos == [] and not results[0]["success"]
    assert "status::in_progress" not in gl.statuses_of(1)


def test_config_changed_by_prior_task_is_rescanned(config):
    gl = FakeGitLab()
    config_file = config.data_dir / "todo-backend" / "AGENTS.md"

    def scan(path, *args):
        if config_file.exists():
            return ShieldOutcome(blocked="config changed", scanned=True)
        return ShieldOutcome(scanned=True)

    def ai(*args, **kwargs):
        config_file.write_text("unsafe")
        return 0, "OK"

    with patch.object(pipeline, "scan_repo", side_effect=scan) as scanner, \
         patch.object(pipeline, "_run_task_guarded", side_effect=ai) as runner:
        _, results = pipeline._run_tasks(config, gl, FakeTelegram(), [_task(1), _task(2)],
                                         ["todo-backend"], "feat_test")
    assert scanner.call_count == 2
    assert runner.call_count == 1
    assert [r["success"] for r in results] == [True, False]


def test_partial_task_skipped_without_blocking_independent_task_on_ready_repo(config):
    gl = FakeGitLab()
    with patch.object(pipeline, "_run_task_guarded", return_value=(0, "OK")) as ai:
        repos, results = pipeline._run_tasks(
            config, gl, FakeTelegram(),
            [_task(1, "todo-backend,todo-frontend"), _task(2, "todo-backend")],
            ["todo-backend"], "feat_test")
    assert ai.call_count == 1
    assert repos == ["todo-backend"]
    assert [r["success"] for r in results] == [False, True]
    assert gl.statuses_of(1) == ["status::error"]


def test_after_runtime_failure_no_partial_multi_repo_task_survives(config):
    with patch.object(pipeline, "_run_task_guarded", side_effect=[(0, "OK"), (0, "OK"), (1, "fail")]):
        repos, results = pipeline._run_tasks(
            config, FakeGitLab(), FakeTelegram(),
            [_task(1, "todo-backend,todo-frontend"), _task(2, "todo-frontend")],
            config.repo_names(), "feat_test")
    assert repos == []
    assert all(not r["success"] for r in results)


def test_transitive_partial_task_exclusion(config):
    from opencode_pipeline.config import RepoConfig
    config.repos.append(RepoConfig("third", "node"))
    (config.data_dir / "third").mkdir()
    gl = FakeGitLab()
    # A+B then B+C then A fails: cascade must remove B and C as well.
    batch = [_task(1, "todo-backend,todo-frontend"), _task(2, "todo-frontend,third"),
             _task(3, "todo-backend"), _task(4, "third")]
    with patch.object(pipeline, "_run_task_guarded",
                      side_effect=[(0, "OK"), (0, "OK"), (0, "OK"), (0, "OK"), (1, "fail")]) as ai:
        repos, results = pipeline._run_tasks(config, gl, FakeTelegram(), batch, config.repo_names(), "feat_test")
    assert repos == [] and all(not r["success"] for r in results)
    assert ai.call_count == 5
    assert gl.statuses_of(1)[-1] == gl.statuses_of(2)[-1] == "status::error"


@pytest.mark.parametrize("kind", ["tracked", "staged", "untracked", "deleted"])
def test_dirty_repo_refusal_preserves_all_work(tmp_path, monkeypatch, kind):
    _, _, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    if kind == "tracked":
        (work / "base.txt").write_text("manual")
    elif kind == "staged":
        (work / "base.txt").write_text("manual")
        _git(work, "add", "base.txt")
    elif kind == "untracked":
        (work / "draft.txt").write_text("manual")
    else:
        (work / "base.txt").unlink()
    before = _git(work, "status", "--porcelain=v1")
    result = git_ops.create_or_checkout_branch(work, "feat_x", "ns", "repo", "fake")
    assert not result.ok and "Dépôt sale" in result.stderr
    assert _git(work, "status", "--porcelain=v1") == before
    assert _git(work, "branch", "--show-current") == "main"
    assert not _git(work, "branch", "--list", "feat_x")
    if kind != "deleted":
        assert (work / ("draft.txt" if kind == "untracked" else "base.txt")).read_text() == "manual"


def test_dirty_check_failure_never_runs_destructive_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(git_ops, "_ensure_safe_directory", lambda *a: git_ops.CmdResult(0, "", ""))
    monkeypatch.setattr(git_ops, "unsafe_git_config_keys", lambda *a: [])
    runner = Mock(return_value=git_ops.CmdResult(124, "", "timeout"))
    monkeypatch.setattr(git_ops, "run", runner)
    result = git_ops.create_or_checkout_branch(tmp_path, "feat_x", "ns", "repo", "fake", timeout=7)
    assert result.exit_code == 124
    assert runner.call_count == 1
    assert runner.call_args.args[0][1] == "status"
    assert runner.call_args.kwargs["timeout"] == 7


def test_ignored_files_are_allowed_but_remote_merge_cannot_overwrite_them(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    (seed / ".gitignore").write_text("local.txt\n")
    _git(seed, "add", ".gitignore")
    _git(seed, "commit", "-q", "-m", "ignore")
    _git(seed, "push", "-q", str(bare), "main")
    assert git_ops.create_or_checkout_branch(work, "feat_first", "ns", "repo", "fake").ok
    (work / "local.txt").write_text("manual local")
    (seed / "local.txt").write_text("remote")
    _git(seed, "add", "-f", "local.txt")
    _git(seed, "commit", "-q", "-m", "now tracked")
    _git(seed, "push", "-q", str(bare), "main")
    result = git_ops.create_or_checkout_branch(work, "feat_second", "ns", "repo", "fake")
    assert not result.ok
    assert (work / "local.txt").read_text() == "manual local"


def test_preparation_contains_no_reset_or_clean(tmp_path, monkeypatch):
    _, _, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    seen = []
    real_run = git_ops.run

    def record(cmd, **kwargs):
        seen.append(cmd)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(git_ops, "run", record)
    assert git_ops.create_or_checkout_branch(work, "feat_x", "ns", "repo", "fake").ok
    assert not any(c[1] in ("reset", "clean") for c in seen)
    assert all("--no-overwrite-ignore" in c for c in seen if c[1] in ("checkout", "merge"))
    assert any(c[1] == "fetch" for c in seen)


@pytest.mark.parametrize("problem", ["put", "get", "labels", "closed", "malformed"])
def test_critical_status_confirmation_fails_closed(monkeypatch, problem):
    client = GitLabClient("fake")
    issue = {"state": "opened", "labels": ["status::in_progress"]}
    if problem == "labels":
        issue["labels"].append("status::todo")
    elif problem == "closed":
        issue["state"] = "closed"
    elif problem == "malformed":
        issue = []
    put = Mock(return_value=FakeResponse(200, {}))
    get = Mock(return_value=FakeResponse(200, issue))
    if problem == "put":
        put.side_effect = requests.HTTPError("403")
    if problem == "get":
        get.side_effect = requests.ConnectionError("offline")
    monkeypatch.setattr(client.session, "put", put)
    monkeypatch.setattr(client.session, "get", get)
    with pytest.raises((requests.RequestException, GitLabError)):
        client.set_status_confirmed("proj", 1, "status::in_progress", ["status::todo"])
    if problem == "put":
        get.assert_not_called()


def test_critical_status_uses_put_then_get_with_timeout(monkeypatch):
    client = GitLabClient("fake", timeout=11)
    events = []

    def put(*args, **kwargs):
        events.append(("put", kwargs))
        return FakeResponse(200, {})

    def get(*args, **kwargs):
        events.append(("get", kwargs))
        return FakeResponse(200, {"state": "opened", "labels": ["status::in_progress", "repo::back"]})

    monkeypatch.setattr(client.session, "put", put)
    monkeypatch.setattr(client.session, "get", get)
    client.set_status_confirmed("proj", 1, "status::in_progress", ["status::todo"])
    assert [e[0] for e in events] == ["put", "get"]
    assert all(e[1]["timeout"] == 11 for e in events)


def test_status_confirmation_dry_run_is_offline(monkeypatch):
    client = GitLabClient("fake", dry_run=True)
    network = Mock(side_effect=AssertionError("no remote mutations"))
    monkeypatch.setattr(client.session, "put", network)
    monkeypatch.setattr(client.session, "get", network)
    client.set_status_confirmed("proj", 1, "status::in_progress", ["status::todo"])
    network.assert_not_called()


def test_unconfirmed_claim_skips_ai_without_overwriting_remote_status(config):
    gl = FakeGitLab()
    gl.set_status_confirmed = Mock(side_effect=GitLabError("not confirmed"))
    with patch.object(pipeline, "_run_task_guarded", return_value=(0, "OK")) as ai:
        repos, results = pipeline._run_tasks(config, gl, FakeTelegram(), [_task(1)], ["todo-backend"], "feat_x")
    ai.assert_not_called()
    assert repos == [] and not results[0]["success"]
    assert gl.statuses == []  # do not guess/overwrite remote state


def test_claim_failure_does_not_discard_independent_work_on_same_repo(config):
    gl = FakeGitLab()
    actual = gl.set_status_confirmed

    def confirm(project, iid, *args, **kwargs):   # lot 73 : expected_text_fingerprint accepté
        if iid == 1:
            raise GitLabError("failed claim")
        actual(project, iid, *args, **kwargs)

    gl.set_status_confirmed = confirm
    with patch.object(pipeline, "_run_task_guarded", return_value=(0, "OK")) as ai:
        repos, results = pipeline._run_tasks(config, gl, FakeTelegram(), [_task(1), _task(2)],
                                             ["todo-backend"], "feat_x")
    assert ai.call_count == 1 and repos == ["todo-backend"]
    assert [r["success"] for r in results] == [False, True]


def test_unconfirmed_to_test_after_publish_no_longer_blocks_publish(config, sample_issue):
    """Lot 71 : le label to_test est posé APRÈS la publication ; son échec
    (GitLab indisponible) ne fait plus échouer la tâche ni sauter la publication —
    l'issue reste en in_progress (récupérable par les orphelines) et le travail
    est publié. Avant, un to_test non confirmé au retour de l'IA annulait la
    tâche : le repo était écarté, rien n'était testé ni poussé."""
    gl = FakeGitLab([sample_issue])
    real = gl.set_status_confirmed

    def confirm(project, iid, label, removals, expected_text_fingerprint=None):
        if label == "status::to_test":
            raise GitLabError("not confirmed")
        real(project, iid, label, removals)

    gl.set_status_confirmed = confirm
    with patch.object(pipeline, "_test_commit_push", return_value=[]) as downstream:
        _, ai = _run(config, gl, FakeTelegram())
    assert ai.call_count == 1
    downstream.assert_called_once()          # la publication a bien été tentée
    assert "status::to_test" not in gl.statuses_of(9)   # jamais posé (échec tracé)
    assert "status::error" not in gl.statuses_of(9)     # la tâche n'est PAS en échec


def test_informational_notes_and_notifications_never_block_task(config):
    gl = FakeGitLab()
    gl.post_note = Mock(side_effect=RuntimeError("note offline"))
    tg = FakeTelegram()
    tg.send_message = Mock(side_effect=RuntimeError("notify offline"))
    with patch.object(pipeline, "scan_repo", return_value=ShieldOutcome(scanned=True, note="warning")), \
         patch.object(pipeline, "_run_task_guarded", return_value=(0, "OK")) as ai:
        repos, results = pipeline._run_tasks(config, gl, tg, [_task(1)], ["todo-backend"], "feat_x")
    assert ai.call_count == 1 and results[0]["success"] and repos


def test_error_notification_exception_does_not_prevent_independent_task(config):
    tg = FakeTelegram()
    tg.send_message = Mock(side_effect=RuntimeError("notification failure"))
    with patch.object(pipeline, "_run_task_guarded", side_effect=[(1, "bad"), (0, "OK")]):
        repos, results = pipeline._run_tasks(
            config, FakeGitLab(), tg, [_task(1), _task(2, "todo-frontend")], config.repo_names(), "feat_x")
    assert repos == ["todo-frontend"]
    assert [r["success"] for r in results] == [False, True]


def test_unconfirmed_claim_exit_is_failure_not_success(config, sample_issue, monkeypatch):
    gl = FakeGitLab([copy.deepcopy(sample_issue)])
    gl.set_status_confirmed = Mock(side_effect=GitLabError("offline"))
    _, ai = _run(config, gl, FakeTelegram())
    ai.assert_not_called()
    from opencode_pipeline import history
    record = history.read_records(config)[-1]
    assert record["tasks_ko"] == 1
    assert record["outcome"] == "no_repos_to_test"


def test_skipped_task_is_not_in_test_specs_or_mr_descriptions(config, sample_issue):
    skipped = copy.deepcopy(sample_issue)
    skipped["labels"].append("repo::todo-frontend")
    skipped["milestone"] = {"title": "same-batch"}
    independent = copy.deepcopy(sample_issue)
    independent.update(iid=10, milestone={"title": "same-batch"})
    with patch.object(pipeline, "_create_branches", return_value=["todo-backend"]), \
         patch.object(pipeline, "_test_commit_push", return_value=[]) as downstream:
        _run(config, FakeGitLab([skipped, independent]), FakeTelegram())
    rows = [d["row_number"] for d in downstream.call_args.args[5]]
    assert rows == [10]


def test_full_run_notification_outage_does_not_change_success(config, sample_issue):
    tg = FakeTelegram()
    tg.send_message = Mock(side_effect=RuntimeError("Telegram unavailable"))
    _run(config, FakeGitLab([sample_issue]), tg)
    from opencode_pipeline import history
    record = history.read_records(config)[-1]
    assert record["outcome"] == "completed"
    assert record["tasks_ok"] == 1
    assert record["tasks_ko"] == 0

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from test_pipeline_flow import FakeGitLab, FakeTelegram, _task

from opencode_pipeline import history, pipeline, run_logs
from opencode_pipeline.config import Config, RepoConfig


@pytest.fixture
def run_context():
    token = run_logs.begin_run()
    try:
        yield run_logs.current_run()
    finally:
        run_logs.end_run(token)


@pytest.mark.parametrize("base,expected", [
    ("http://localhost:7000", "http://localhost:7000/"),
    ("https://logs.example/pipeline", "https://logs.example/pipeline/"),
    ("https://logs.example:8443/viz/", "https://logs.example:8443/viz/"),
    ("http://[::1]:7000", "http://[::1]:7000/"),
])
def test_url_normalized(base, expected):
    assert run_logs.normalize_log_base_url(base) == expected


@pytest.mark.parametrize("base", [
    "", "javascript:alert(1)", "file:///tmp/logs", "https://u:SECRET@logs.example",
    "https://logs.example?token=SECRET", "https://logs.example/#SECRET", "https://logs.example:0",
    "https://logs.example:99999", "https://logs.example:port", "https:///logs",
    "https://logs.example/a/../b", "https://logs.example/%2e%2e",
    "https://logs.example/<img>", "https://logs.example/a b", "https://logs.example\n",
    "https://logs.example\\secret", "https://logs.example/'", "https://logs.example/`",
])
def test_bad_url_rejected_without_echoing_value(base):
    with pytest.raises(ValueError) as exc:
        run_logs.normalize_log_base_url(base)
    assert "SECRET" not in str(exc.value)
    assert "LOG_BASE_URL" in str(exc.value)


def test_config_environment_and_validation(monkeypatch):
    monkeypatch.setenv("LOG_BASE_URL", "https://logs.example:8443/viewer")
    assert Config().log_base_url == "https://logs.example:8443/viewer/"
    monkeypatch.setenv("LOG_BASE_URL", "https://user:TOPSECRET@logs.example")
    with pytest.raises(ValueError, match="LOG_BASE_URL"):
        Config()


@pytest.mark.parametrize("stem", ["issue-9-backend", "../outside", "a/b", "'<&>", "é" * 350, "x" * 350])
def test_flat_unique_reserved_files(tmp_path, run_context, stem):
    first = run_logs.allocate_log(tmp_path, stem, issue=9, repo="backend")
    first.write_text("old")
    second = run_logs.allocate_log(tmp_path, stem, issue=9, repo="backend")
    assert first != second
    assert first.read_text() == "old"
    assert first.parent == second.parent == tmp_path
    assert run_logs.LOG_NAME.fullmatch(first.name)
    assert len(first.name) <= 200
    assert first.name.startswith("run-" + run_context.run_id + "-")
    assert first.stat().st_mode & 0o777 == 0o600
    assert [e["name"] for e in run_logs.log_manifest()] == [first.name, second.name]


def test_standalone_and_concurrent_allocations_never_overwrite(tmp_path):
    def allocate(_):
        return run_logs.allocate_log(tmp_path, "same")
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(allocate, range(30)))
    assert len(set(paths)) == 30
    assert all(p.is_file() for p in paths)
    assert run_logs.current_run() is None


def test_prefix_collisions_disambiguated(tmp_path, run_context):
    a = run_logs.allocate_log(tmp_path, "a/b")
    b = run_logs.allocate_log(tmp_path, "a_b")
    assert a.name.split("-")[-2] != b.name.split("-")[-2]


def test_exclusive_collision_does_not_destroy_old_file(tmp_path, run_context):
    with patch("opencode_pipeline.run_logs.uuid.uuid4") as fixed:
        fixed.return_value.hex = "a" * 32
        first = run_logs.allocate_log(tmp_path, "fixed")
        first.write_text("protected")
        with pytest.raises(OSError):
            run_logs.allocate_log(tmp_path, "fixed")
    assert first.read_text() == "protected"


def test_symlink_cannot_be_overwritten(tmp_path, run_context):
    with patch("opencode_pipeline.run_logs.uuid.uuid4") as fixed:
        fixed.return_value.hex = "b" * 32
        name = f"run-{run_context.run_id}-{run_logs._component('fixed')}-bbbbbbbb.log"
        outside = tmp_path / "outside"
        outside.write_text("secret")
        (tmp_path / name).symlink_to(outside)
        with pytest.raises(OSError):
            run_logs.allocate_log(tmp_path, "fixed")
    assert outside.read_text() == "secret"


def test_manifest_is_snapshot_and_re_register_deduplicated(tmp_path, run_context):
    path = run_logs.allocate_log(tmp_path, "x")
    run_logs.register_log(path)
    entries = run_logs.log_manifest()
    entries[0]["name"] = "malicious.log"
    assert len(run_logs.log_manifest()) == 1
    assert run_logs.log_manifest()[0]["name"] == path.name


def test_nested_context_restores_parent(tmp_path, run_context):
    run_logs.allocate_log(tmp_path, "parent")
    token = run_logs.begin_run()
    child = run_logs.current_run()
    run_logs.allocate_log(tmp_path, "child")
    run_logs.end_run(token)
    assert run_logs.current_run() is run_context
    assert child.run_id != run_context.run_id
    assert len(run_logs.log_manifest()) == 1


@pytest.mark.parametrize("name", ["../a.log", "<img>.log", "x.png", "", "/root.log"])
def test_bad_link_names_refused(name):
    with pytest.raises(ValueError):
        run_logs.viewer_url("https://logs.example", name=name)


def test_links_use_configured_prefix_and_safe_run(tmp_path, run_context):
    path = run_logs.allocate_log(tmp_path, "issue9", repo="backend", issue=9)
    links = run_logs.task_log_links("https://logs.example/viz", 9)
    assert f"https://logs.example/viz/?log={path.name}" in links
    assert run_logs.task_log_links("https://logs.example", 10).startswith("Aucun log")
    assert run_logs.viewer_url("https://logs.example/viz", run_id=run_context.run_id).endswith(
        "?run=" + run_context.run_id)
    with pytest.raises(ValueError):
        run_logs.viewer_url("https://logs.example", run_id="../evil")


def test_multi_repo_failure_links_only_executed_files(config, run_context):
    config.log_base_url = "https://logs.example/viewer/"
    config.repos.append(RepoConfig("todo-service", "spring"))
    (config.data_dir / "todo-service").mkdir()
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    def fake_ai(repo, prompt, model, timeout, path, **kwargs):
        path.write_text("specific " + repo.name)
        return (1, "boom") if repo.name == "todo-frontend" else (0, "ok")
    with patch.object(pipeline, "_run_task_guarded", side_effect=fake_ai):
        pipeline._run_tasks(config, gitlab, telegram,
                            [_task(9, "todo-backend,todo-frontend,todo-service")],
                            config.repo_names(), "branch")
    entries = run_logs.log_manifest()
    assert [e["repo"] for e in entries] == ["todo-backend", "todo-frontend"]
    body = gitlab.notes[-1][1]
    message = telegram.messages[-1]
    for entry in entries:
        assert "?log=" + entry["name"] in body
        assert "?log=" + entry["name"] in message
    assert "?log=9.log" not in body
    assert "Log todo-service" not in body


def test_pre_ai_failure_does_not_invent_links(config, run_context):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch.object(pipeline, "_run_task_guarded") as ai:
        pipeline._run_tasks(config, gitlab, telegram, [_task(9, "unknown")], [], "branch")
    ai.assert_not_called()
    assert run_logs.log_manifest() == []
    assert "Aucun log IA produit" in gitlab.notes[-1][1]
    assert "?log=" not in telegram.messages[-1]


def test_two_same_issue_runs_history_and_files_remain_distinct(config):
    records = []
    def work(config, gitlab, telegram, target, resume=False, **kwargs):
        def ai(repo, prompt, model, timeout, path, **kwargs):
            path.write_text("content " + str(len(records)))
            return 0, "ok"
        with patch.object(pipeline, "_run_task_guarded", side_effect=ai):
            pipeline._run_tasks(config, gitlab, telegram, [_task(9)], ["todo-backend"], "branch")
        return pipeline._blank_outcome("completed")
    with patch.object(pipeline, "GitLabClient", return_value=FakeGitLab()), \
         patch.object(pipeline, "TelegramClient", return_value=FakeTelegram()), \
         patch.object(pipeline, "_run_pipeline_locked", side_effect=work):
        for _ in range(2):
            result = pipeline.run_pipeline(config, target_issue=9)
            records.append(history.read_records(config)[-1])
            assert records[-1]["run_id"] == result["run_id"]
            assert records[-1]["logs"] == result["logs"]
            assert run_logs.current_run() is None
    assert records[0]["run_id"] != records[1]["run_id"]
    paths = [config.log_dir / r["logs"][0]["name"] for r in records]
    assert paths[0] != paths[1]
    assert [p.read_text() for p in paths] == ["content 0", "content 1"]


@pytest.mark.parametrize("kind", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_interrupted_run_preserves_manifest_and_resets_context(config, kind):
    def work(*args, **kwargs):
        run_logs.allocate_log(config.log_dir, "issue", issue=9).write_text("before interruption")
        raise kind("stop")
    with patch.object(pipeline, "GitLabClient", return_value=FakeGitLab()), \
         patch.object(pipeline, "TelegramClient", return_value=FakeTelegram()), \
         patch.object(pipeline, "_run_pipeline_locked", side_effect=work), \
         pytest.raises(kind):
        pipeline.run_pipeline(config)
    assert run_logs.current_run() is None
    record = history.read_records(config)[-1]
    assert record["outcome"] == "error"
    assert len(record["logs"]) == 1
    assert record["logs"][0]["name"].startswith("run-" + record["run_id"])
    assert not config.lock_file.exists() or not config.lock_file.read_text()


def test_locked_run_manifest_empty_and_context_reset(config):
    with patch.object(pipeline, "GitLabClient", return_value=FakeGitLab()), \
         patch.object(pipeline, "TelegramClient", return_value=FakeTelegram()), \
         patch.object(pipeline, "acquire_lock", return_value=(False, "busy")):
        outcome = pipeline.run_pipeline(config)
    record = history.read_records(config)[-1]
    assert outcome["run_id"] == record["run_id"]
    assert outcome["logs"] == record["logs"] == []
    assert run_logs.current_run() is None


def test_legacy_history_compatible(config):
    history.append_record(config, {"run_id": "old12", "outcome": "no_tasks"})
    assert history.read_records(config)[0]["run_id"] == "old12"


def test_recap_uses_run_filter_and_no_log_if_none(config, run_context):
    telegram = FakeTelegram()
    pipeline._send_run_summary(config, telegram, "branch", 0, 0, [])
    assert "?run=" not in telegram.messages[-1]
    run_logs.allocate_log(config.log_dir, "x")
    pipeline._send_run_summary(config, telegram, "branch", 1, 0, [])
    assert "?run=" + run_context.run_id in telegram.messages[-1]


def test_direct_history_record_still_unique(config):
    for _ in range(2):
        pipeline._record_history(config, datetime.now(UTC), 1.0, None,
                                 pipeline._blank_outcome("no_tasks"))
    records = history.read_records(config)
    assert records[0]["run_id"] != records[1]["run_id"]
    assert records[0]["logs"] == []

def test_autocorrect_ecc_and_task_share_run_but_separate_files(config, run_context):
    from opencode_pipeline import ecc
    from opencode_pipeline.git_ops import CmdResult
    paths = []
    def ai(repo, prompt, model, timeout, path, **kwargs):
        paths.append(path)
        path.write_text("specific log " + str(len(paths)))
        return 0, "ok"
    with patch.object(pipeline, "_run_task_guarded", side_effect=ai):
        pipeline._run_tasks(config, FakeGitLab(), FakeTelegram(), [_task(9)], ["todo-backend"], "branch")
        config.test_fix_max_attempts = 1
        with patch.object(pipeline, "run_tests", side_effect=[CmdResult(1, "", "failure"), CmdResult(0, "ok", "")]), \
             patch.object(pipeline, "snapshot_tree", return_value=None):
            pipeline._test_with_autocorrect(config, "todo-backend", config.data_dir / "todo-backend", "node")
    with patch.object(ecc, "_take_snapshot", return_value="same"), \
         patch.object(ecc, "run_task", side_effect=ai):
        ecc._guarded_ai_call(config.data_dir / "todo-backend", config, config.log_dir, "review", "review")
    assert len(paths) == len(set(paths)) == 3
    assert all(p.name.startswith("run-" + run_context.run_id) for p in paths)
    assert [e["phase"] for e in run_logs.log_manifest()] == ["task", "autocorrect", "ecc-review"]
    assert [p.read_text() for p in paths] == ["specific log 1", "specific log 2", "specific log 3"]


def test_allocate_failure_no_manifest_entry(tmp_path, run_context):
    with patch("opencode_pipeline.run_logs.os.open", side_effect=PermissionError("blocked")), \
         pytest.raises(PermissionError):
        run_logs.allocate_log(tmp_path, "x")
    assert run_logs.log_manifest() == []


def test_retention_applies_to_new_unique_logs(config, run_context):
    import os
    old = run_logs.allocate_log(config.log_dir, "old")
    fresh = run_logs.allocate_log(config.log_dir, "fresh")
    os.utime(old, (0, 0))
    pipeline.purge_old_logs(config)
    assert not old.exists()
    assert fresh.exists()

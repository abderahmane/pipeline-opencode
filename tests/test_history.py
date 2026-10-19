"""Tests de opencode_pipeline.history."""
from __future__ import annotations

from opencode_pipeline import history


def _record(run_id: str, outcome: str = "completed", duration_sec: float = 10.0, **overrides) -> dict:
    base = {
        "run_id": run_id,
        "started_at": "2026-09-21T10:00:00+00:00",
        "finished_at": "2026-09-21T10:00:10+00:00",
        "duration_sec": duration_sec,
        "dry_run": False,
        "target_issue": None,
        "outcome": outcome,
        "branch_name": None,
        "tasks_total": 1,
        "tasks_ok": 1,
        "tasks_ko": 0,
        "repo_results": [],
        "error": None,
    }
    base.update(overrides)
    return base


def test_append_and_read_records(config):
    for i in range(3):
        history.append_record(config, _record(f"r{i}"))
    records = history.read_records(config)
    assert len(records) == 3
    assert records[0]["run_id"] == "r0"


def test_read_records_empty_when_no_file(config):
    assert history.read_records(config) == []


def test_read_records_limit_returns_last_n(config):
    for i in range(5):
        history.append_record(config, _record(f"r{i}"))
    records = history.read_records(config, limit=2)
    assert [r["run_id"] for r in records] == ["r3", "r4"]


def test_read_records_ignores_corrupted_lines(config):
    history.append_record(config, _record("r0"))
    with open(config.history_file, "a", encoding="utf-8") as f:
        f.write("pas du json valide\n")
    history.append_record(config, _record("r1"))
    records = history.read_records(config)
    assert len(records) == 2
    assert [r["run_id"] for r in records] == ["r0", "r1"]


def test_prune_keeps_only_max_records(config):
    config.history_max_records = 3
    for i in range(10):
        history.append_record(config, _record(f"r{i}"))
    records = history.read_records(config)
    assert len(records) == 3
    assert [r["run_id"] for r in records] == ["r7", "r8", "r9"]


def test_prune_disabled_when_max_records_zero_or_negative(config):
    config.history_max_records = 0
    for i in range(10):
        history.append_record(config, _record(f"r{i}"))
    assert len(history.read_records(config)) == 10


def test_append_record_does_not_raise_on_bad_path(config):
    config.data_dir = config.data_dir / "chemin" / "profond"
    history.append_record(config, _record("r0"))  # ne doit jamais lever


# ---------------------------------------------------------------------------
# compute_stats
# ---------------------------------------------------------------------------

def test_compute_stats_empty_list():
    stats = history.compute_stats([])
    assert stats["total_runs"] == 0
    assert stats["success_rate"] is None
    assert stats["avg_duration_sec"] is None


def test_compute_stats_all_success():
    records = [
        _record("r1", outcome="completed", duration_sec=10.0, repo_results=[{"status": "mr_created"}]),
        _record("r2", outcome="completed", duration_sec=20.0, repo_results=[{"status": "no_changes"}]),
    ]
    stats = history.compute_stats(records)
    assert stats["total_runs"] == 2
    assert stats["completed_runs"] == 2
    assert stats["success_rate"] == 100.0
    assert stats["avg_duration_sec"] == 15.0
    assert stats["total_mr_created"] == 1


def test_compute_stats_partial_failure_lowers_success_rate():
    records = [
        _record("r1", outcome="completed", tasks_ko=0, repo_results=[{"status": "mr_created"}]),
        _record("r2", outcome="completed", tasks_ko=0, repo_results=[{"status": "tests_failed"}]),
    ]
    stats = history.compute_stats(records)
    assert stats["success_rate"] == 50.0


def test_compute_stats_task_failure_counts_as_not_fully_successful():
    records = [_record("r1", outcome="completed", tasks_ko=1, repo_results=[{"status": "mr_created"}])]
    stats = history.compute_stats(records)
    assert stats["success_rate"] == 0.0  # tasks_ko > 0 => pas un succès complet


def test_compute_stats_non_completed_runs_excluded_from_success_rate():
    """'locked'/'no_tasks'/'error' comptent dans total_runs mais pas dans le taux de succès."""
    records = [
        _record("r1", outcome="completed", repo_results=[{"status": "mr_created"}]),
        _record("r2", outcome="locked"),
        _record("r3", outcome="no_tasks"),
        _record("r4", outcome="error", error="boom"),
    ]
    stats = history.compute_stats(records)
    assert stats["total_runs"] == 4
    assert stats["completed_runs"] == 1
    assert stats["success_rate"] == 100.0  # le seul 'completed' a réussi


def test_compute_stats_sums_tasks_across_all_outcomes():
    records = [
        _record("r1", tasks_ok=2, tasks_ko=1),
        _record("r2", tasks_ok=3, tasks_ko=0),
    ]
    stats = history.compute_stats(records)
    assert stats["total_tasks_ok"] == 5
    assert stats["total_tasks_ko"] == 1


# Lot 8 : mémoire
def test_compute_stats_memory_peak_and_oom_count():
    records = [
        _record("r1", memory_peak_bytes=1000, repo_results=[{"status": "tests_oom"}]),
        _record("r2", memory_peak_bytes=3000),
        _record("r3"),  # run d'avant le lot 8 : pas de pic enregistré
    ]
    stats = history.compute_stats(records)
    assert stats["max_memory_peak_bytes"] == 3000
    assert stats["avg_memory_peak_bytes"] == 2000
    assert stats["total_tests_oom"] == 1


def test_compute_stats_empty_has_memory_keys():
    stats = history.compute_stats([])
    assert stats["max_memory_peak_bytes"] is None and stats["total_tests_oom"] == 0

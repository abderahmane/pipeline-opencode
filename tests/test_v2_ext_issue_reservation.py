"""Cross-batch issue admission tests; no network or real runner."""

import concurrent.futures
import sqlite3
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest

from opencode_pipeline.v2_real_git import git
from scripts import v2_ext_central_config as c
from scripts import v2_ext_orchestrator as o
from scripts import v2_ext_transaction_journal as j
from scripts.v2_ext_recovered_lots import Issue

P = "a" * 64
Q = "b" * 64
D = "c" * 64


def config(on=True, **kwargs):
    return j.Config(
        enabled=True, operations=("recovered",), deduplicate_issues=on, **kwargs
    )


def store(root, *, create=True, on=True, **kwargs):
    return j.Journal(root, config(on), create=create, **kwargs)


def claim(journal, op, issues, *, project=P, fn=lambda: "ok"):
    return journal.execute(
        fn,
        operation_id=op,
        operation="recovered",
        config_sha256=D,
        request_sha256=D,
        authorized=True,
        issue_group=j.IssueGroup(project, tuple(issues)),
    )


def unguarded(journal, op):
    return journal.execute(
        lambda: "ok",
        operation_id=op,
        operation="recovered",
        config_sha256=D,
        request_sha256=D,
        authorized=True,
    )


def private(tmp_path):
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    return root


@pytest.mark.parametrize(
    "kw",
    [
        {"deduplicate_issues": True},
        {"deduplicate_issues": 1},
        {"max_issue_reservations": 0},
        {"max_issue_reservations": True},
    ],
)
def test_invalid_config(kw):
    with pytest.raises(ValueError):
        j.Config(**kw)


def test_off_no_migration(tmp_path):
    root = private(tmp_path)
    journal = store(root, on=False)
    assert unguarded(journal, "old") == "ok"
    with sqlite3.connect(journal.path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    with pytest.raises(PermissionError):
        claim(journal, "blocked", ["1"])
    assert journal.status("blocked") is None


def test_group_atomic_restart_and_distinct_projects(tmp_path):
    root = private(tmp_path)
    journal = store(root)
    assert claim(journal, "a", ["1", "2"]) == "ok"
    restarted = store(root, create=False)
    with pytest.raises(j.DuplicateIssue):
        claim(restarted, "b", ["3", "2"])
    assert restarted.status("b") is None
    assert restarted.issue_status(P, "3") is None
    assert claim(restarted, "c", ["3"]) == "ok"
    assert claim(restarted, "d", ["1"], project=Q) == "ok"
    assert restarted.issue_status(P, "1") == {
        "operation_id": "a",
        "state": "completed",
        "retry_allowed": False,
    }


def test_concurrent_overlapping_groups(tmp_path):
    root = private(tmp_path)
    journal = store(root)
    other = store(root, create=False)
    barrier = Barrier(2)

    def submit(store, op, ids):
        barrier.wait(timeout=5)
        try:
            claim(store, op, ids)
            return "ok"
        except j.DuplicateIssue:
            return "duplicate"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(submit, journal, "a", ["1", "2"])
        b = pool.submit(submit, other, "b", ["2", "3"])
        assert sorted([a.result(timeout=10), b.result(timeout=10)]) == [
            "duplicate",
            "ok",
        ]
    assert sum(journal.issue_status(P, i) is not None for i in ("1", "2", "3")) == 2


def test_uncertain_and_reconciled_still_reserved(tmp_path):
    journal = store(private(tmp_path))

    def fail():
        raise RuntimeError("test failure")

    with pytest.raises(RuntimeError):
        claim(journal, "a", ["1"], fn=fail)
    assert journal.issue_status(P, "1")["state"] == "uncertain"
    journal.reconcile("a", outcome="not_executed", evidence_sha256=D, authorized=True)
    assert journal.issue_status(P, "1")["state"] == "reconciled_not_executed"
    with pytest.raises(j.DuplicateIssue):
        claim(journal, "b", ["1"])


def test_migration_and_history_seed(tmp_path):
    root = private(tmp_path)
    old = store(root, on=False)
    unguarded(old, "old")
    with pytest.raises(ValueError, match="prior recovered"):
        store(root, create=False)
    new = store(root, create=False, issue_history=((P, "123"),))
    assert new.status("old")["state"] == "completed"
    assert new.issue_status(P, "123")["state"] == "historical"
    with pytest.raises(j.DuplicateIssue):
        claim(new, "new", ["123"])
    with pytest.raises(ValueError):
        store(root, create=False, issue_history=())


def test_reactivation_requires_coverage_review(tmp_path):
    root = private(tmp_path)
    guarded = store(root)
    claim(guarded, "a", ["1"])
    off = store(root, create=False, on=False)
    unguarded(off, "b")
    with pytest.raises(PermissionError):
        claim(guarded, "c", ["3"])
    with pytest.raises(ValueError, match="unguarded"):
        store(root, create=False)
    restored = store(root, create=False, issue_history=((P, "2"), (P, "1")))
    assert restored.issue_status(P, "1")["operation_id"] == "a"
    assert restored.issue_status(P, "2")["state"] == "historical"
    assert claim(restored, "c", ["3"]) == "ok"


def test_capacity_all_or_nothing(tmp_path):
    journal = j.Journal(
        private(tmp_path), config(max_issue_reservations=2), create=True
    )
    claim(journal, "a", ["1"])
    with pytest.raises(j.CapacityExceeded):
        claim(journal, "b", ["2", "3"])
    assert journal.status("b") is None and journal.issue_status(P, "2") is None
    assert claim(journal, "c", ["2"]) == "ok"


def test_invalid_group_and_missing_table_fail_closed(tmp_path):
    root = private(tmp_path)
    journal = store(root)
    for ids in ([], ["1", "1"], ["../x"]):
        with pytest.raises(ValueError):
            claim(journal, "a", ids)
        assert journal.status("a") is None
    with sqlite3.connect(journal.path) as db:
        db.execute("DROP TABLE issue_reservations")
    with pytest.raises(sqlite3.OperationalError):
        store(root, create=False)
    with pytest.raises(sqlite3.OperationalError):
        claim(journal, "a", ["1"])


def facade():
    config = c.parse(
        b'{"enabled":true,"modules":{"recovered":{"enabled":true,"parallel":true}}}'
    )
    return o.Orchestrator(config, o.Config(enabled=True, operations=("recovered",)))


def test_adapter_real_git_different_batch_and_restart(tmp_path):
    root = private(tmp_path)
    src, out = tmp_path / "src", tmp_path / "out"
    src.mkdir()
    out.mkdir(mode=0o700)
    git(src, "init")
    for name in ("a.py", "b.py"):
        (src / name).write_text("a=1\n")
        git(src, "add", name)
    git(src, "commit", "-m", "base")
    commit = git(src, "rev-parse", "HEAD").decode().strip()

    def run(wrapper, op, batch, issues, project=P):
        return wrapper.execute(
            "recovered_prepare_batch",
            src,
            out,
            commit,
            batch,
            issues,
            operation_id=op,
            request_sha256=D,
            authorized=True,
            project_sha256=project,
        )

    wrapper = j.TransactionalOrchestrator(facade(), store(root))
    assert (
        run(wrapper, "op1", "batch1", [Issue("10", ("a.py",))])["status"] == "prepared"
    )
    wrapper = j.TransactionalOrchestrator(facade(), store(root, create=False))
    r = wrapper.journal
    with pytest.raises(j.DuplicateIssue):
        run(wrapper, "op2", "batch2", [Issue("99", ("b.py",)), Issue("10", ("a.py",))])
    assert not (out / "batch2").exists() and r.status("op2") is None
    assert (
        run(wrapper, "op3", "batch3", [Issue("99", ("b.py",))])["status"] == "prepared"
    )
    assert (src / "a.py").read_text() == "a=1\n"


def test_adapter_required_project_and_authorization(tmp_path):
    f = facade()
    wrapper = j.TransactionalOrchestrator(f, store(private(tmp_path)))
    args = (
        Path("/missing"),
        Path("/missing"),
        "f" * 40,
        "batch",
        [Issue("1", ("a.py",))],
    )
    with patch.object(f, "recovered_prepare_batch") as fn:
        with pytest.raises(TypeError):
            wrapper.execute(
                "recovered_prepare_batch",
                *args,
                operation_id="a",
                request_sha256=D,
                authorized=True,
            )
        with pytest.raises(PermissionError):
            wrapper.execute(
                "recovered_prepare_batch",
                *args,
                operation_id="a",
                request_sha256=D,
                authorized=False,
                project_sha256=P,
            )
        fn.assert_not_called()
    assert wrapper.journal.status("a") is None


def test_migration_refuses_unreconciled_operations(tmp_path):
    root = private(tmp_path)
    old = store(root, on=False)

    def fail():
        raise RuntimeError("test")

    with pytest.raises(RuntimeError):
        old.execute(
            fail,
            operation_id="old",
            operation="recovered",
            config_sha256=D,
            request_sha256=D,
            authorized=True,
        )
    with pytest.raises(ValueError, match="pending"):
        store(root, create=False, issue_history=((P, "1"),))
    old.reconcile("old", outcome="completed", evidence_sha256=D, authorized=True)
    assert (
        store(root, create=False, issue_history=((P, "1"),)).issue_status(P, "1")[
            "state"
        ]
        == "historical"
    )

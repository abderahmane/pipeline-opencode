"""V2-L13.0 characterization, NOT approval of parallel production runs."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from opencode_pipeline import pipeline
from opencode_pipeline.admission import AdmissionContext, admission_decision
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.lock import acquire_lock, release_lock
from tests.test_pipeline_flow import FakeGitLab, FakeTelegram

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import sys
from pathlib import Path
from opencode_pipeline.lock import acquire_lock, release_lock
p = Path(sys.argv[1])
ok, _ = acquire_lock(p)
if ok:
    release_lock(p)
sys.exit(0 if ok else 3)
"""
HOLD = """
import sys
from pathlib import Path
from opencode_pipeline.lock import acquire_lock
p = Path(sys.argv[1])
assert acquire_lock(p)[0]
print('locked', flush=True)
sys.stdin.read()
"""


def _worker(root: Path, repo: str, state: Path | None = None) -> Config:
    return Config(repos=[RepoConfig(repo, 'node')], data_dir=root / repo,
                  state_dir=state if state is not None else root / f'{repo}-state',
                  repo_scope_skip=True)


def _probe(path: Path) -> int:
    result = subprocess.run([sys.executable, '-c', PROBE, str(path)], cwd=ROOT,
                            capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode in (0, 3), result.stderr
    return result.returncode


def test_distinct_data_and_state_roots_allow_distinct_real_locks(tmp_path):
    a, b = _worker(tmp_path, 'backend'), _worker(tmp_path, 'flutter')
    assert acquire_lock(a.lock_file)[0]
    try:
        assert _probe(a.lock_file) == 3
        assert _probe(b.lock_file) == 0
    finally:
        release_lock(a.lock_file)


def test_distinct_data_dirs_still_serialize_with_shared_state(tmp_path):
    state = tmp_path / 'shared-state'
    a, b = _worker(tmp_path, 'backend', state), _worker(tmp_path, 'flutter', state)
    assert a.data_dir != b.data_dir
    assert a.lock_file == b.lock_file
    assert acquire_lock(a.lock_file)[0]
    try:
        assert _probe(b.lock_file) == 3
    finally:
        release_lock(a.lock_file)


def test_crash_releases_only_its_own_lock(tmp_path):
    a, b = _worker(tmp_path, 'backend'), _worker(tmp_path, 'flutter')
    assert acquire_lock(b.lock_file)[0]
    child = subprocess.Popen([sys.executable, '-c', HOLD, str(a.lock_file)], cwd=ROOT,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        # Poll via a separate process rather than blocking indefinitely on readline.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if a.lock_file.exists() and _probe(a.lock_file) == 3:
                break
            assert child.poll() is None
            time.sleep(0.05)
        else:
            raise AssertionError('child did not acquire its lock')
        child.kill()
        output, errors = child.communicate(timeout=10)
        assert child.returncode == -9, (output, errors)
        assert _probe(a.lock_file) == 0
        assert _probe(b.lock_file) == 3
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=10)
        release_lock(b.lock_file)


def test_control_paths_disjoint_but_data_paths_depend_on_data_dir(tmp_path):
    a, b = _worker(tmp_path, 'backend'), _worker(tmp_path, 'flutter')
    fields = ('lock_file', 'heartbeat_file', 'rejected_issues_file', 'rate_limit_file',
              'history_file', 'run_state_file', 'secret_allowlist_file', 'scan_exceptions_file')
    for field in fields:
        assert getattr(a, field).parent == a.state_root
        assert getattr(b, field).parent == b.state_root
        assert getattr(a, field) != getattr(b, field)
    assert a.log_dir.parent == a.data_dir
    assert b.log_dir.parent == b.data_dir
    b.data_dir = a.data_dir
    assert a.log_dir == b.log_dir
    assert a.lock_file != b.lock_file


def test_scope_does_not_claim_mixed_repo_issue(tmp_path):
    a, b = _worker(tmp_path, 'backend'), _worker(tmp_path, 'flutter')
    mixed = {'row_number': 7, 'Repo': 'backend,flutter'}
    assert pipeline._split_by_repo_scope(a, [mixed]) == ([], [mixed])
    assert pipeline._split_by_repo_scope(b, [mixed]) == ([], [mixed])


def test_current_orphan_recovery_can_mark_other_worker_issue(tmp_path):
    """Known blocker: characterize actual recovery, do not endorse it.

    A future scoped recovery must replace this expectation with refusal to
    mutate a foreign issue. No live GitLab is used here.
    """
    a = _worker(tmp_path, 'backend')
    other = {'iid': 17, 'labels': ['repo::flutter', 'status::in_progress']}
    gitlab = FakeGitLab(orphans=[other])
    telegram = FakeTelegram()
    assert pipeline._recover_orphaned_tasks(a, gitlab, telegram) == 1
    assert gitlab.statuses_of(17) == ['status::error']
    assert gitlab.orphan_calls[0][0] == 'status::in_progress'


def test_legacy_admission_does_not_supply_global_wip_lock():
    """Legacy allowance returns before PA's per-repo active-issue query."""
    reader = FakeGitLab()
    context = AdmissionContext(reader, 'synthetic/project', ('bot',), ('bot',))
    issue = {'iid': 7, 'state': 'opened', 'labels': ['repo::backend', 'status::todo']}
    assert admission_decision(issue, context).outcome == 'unrelated'
    assert reader.orphan_calls == []

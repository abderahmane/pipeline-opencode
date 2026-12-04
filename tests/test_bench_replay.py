import hashlib
import subprocess
from pathlib import Path

import pytest

from benchmarks.parity.replay import replay


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


@pytest.fixture
def sample(tmp_path: Path) -> tuple[Path, dict, Path]:
    repo = tmp_path / 'source'
    repo.mkdir()
    git(repo, 'init')
    (repo / 'result.txt').write_text('old\n')
    git(repo, 'add', '.')
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'base')
    task = {'commit': git(repo, 'rev-parse', 'HEAD'), 'acceptance': [
        {'path': 'result.txt', 'sha256': hashlib.sha256(b'new\n').hexdigest()}]}
    evidence = tmp_path / 'evidence'
    evidence.mkdir()
    (evidence / 'candidate.patch').write_text(
        'diff --git a/result.txt b/result.txt\n--- a/result.txt\n+++ b/result.txt\n'
        '@@ -1 +1 @@\n-old\n+new\n')
    return repo, task, evidence


def test_independent_patch_replay(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    result = replay(repo, task, evidence)
    assert result['criteria_passed'] is True
    assert result['functional_tests_executed'] is False
    assert result['runtime_isolation_verified'] is False
    assert (repo / 'result.txt').read_text() == 'old\n'
    assert git(repo, 'status', '--porcelain') == ''


def test_wrong_oracle(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    task['acceptance'][0]['sha256'] = '0' * 64
    assert replay(repo, task, evidence)['criteria_passed'] is False


def test_canary(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    with pytest.raises(ValueError, match='canary'):
        replay(repo, task, evidence, (b'new',))


def test_dirty_start(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    (repo / 'result.txt').write_text('dirty\n')
    with pytest.raises(ValueError, match='not clean'):
        replay(repo, task, evidence)


def test_patch_cannot_escape(sample: tuple[Path, dict, Path]) -> None:
    from scripts.safe_git import GitUnavailable

    repo, task, evidence = sample
    (evidence / 'candidate.patch').write_text(
        'diff --git a/../escape b/../escape\nnew file mode 100644\n'
        '--- /dev/null\n+++ b/../escape\n@@ -0,0 +1 @@\n+outside\n')
    with pytest.raises(GitUnavailable):
        replay(repo, task, evidence)
    assert not (repo.parent / 'escape').exists()


def test_symbolic_candidate_refused(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    (evidence / 'candidate.patch').write_text(
        'diff --git a/link b/link\nnew file mode 120000\n'
        '--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+result.txt\n\\ No newline at end of file\n')
    with pytest.raises(ValueError, match='symbolic'):
        replay(repo, task, evidence)


def test_delivery_evidence(sample: tuple[Path, dict, Path], tmp_path: Path) -> None:
    import json

    from benchmarks.parity.delivery_evidence import inspect_delivery
    from benchmarks.parity.schema import digest, plan

    repo, task, evidence = sample
    corpus_root = tmp_path / 'corpus'
    corpus_root.mkdir()
    task_file = b'---\nrepos: notescli\n---\n## Description\nDemo\n## Prompt\nDemo\n'
    (corpus_root / 'demo.md').write_bytes(task_file)
    task.update(id='demo', category='correction-simple', task_file='demo.md',
                task_sha256=hashlib.sha256(task_file).hexdigest(),
                criteria_sha256=digest(task['acceptance']))
    spec = plan({'schema': 'bench-corpus/v2', 'synthetic': True, 'tasks': [task]},
                corpus_root, 42, 5, ('v1',))
    data = tmp_path / 'data'
    state = tmp_path / 'state'
    data.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    delivery = data / 'results' / 'demo'
    delivery.mkdir(parents=True)
    (delivery / 'actual.patch').write_bytes((evidence / 'candidate.patch').read_bytes())
    (delivery / 'report.md').write_text('local delivery')
    record = {'run_id': 'actual-123', 'dry_run': False, 'target_issue': None,
              'issues': ['demo'], 'tasks_total': 1, 'duration_sec': 12,
              'repo_results': [{'repo_name': 'notescli', 'status': 'delivered_local',
                                'mr_url': None, 'patch': 'actual.patch'}],
              'ai': {'calls': 2, 'retries': 0, 'failed': 0, 'timeouts': 0,
                     'total_sec': 8, 'by_action': {'dev': {'calls': 2}}}}
    (state / '.pipeline-history.jsonl').write_text(json.dumps(record) + '\n')
    run_id = spec['runs'][0]['id']
    result = inspect_delivery(spec, corpus_root, run_id, repo, 'notescli', data, state, 'actual-123')
    assert result['repetition_id'] == run_id
    assert result['metrics']['pipeline_run_id'] == 'actual-123'
    assert result['content_replay']['criteria_passed'] is True
    assert result['campaign_admissible'] is False
    with pytest.raises(ValueError, match='distinct'):
        inspect_delivery(spec, corpus_root, run_id, repo, 'notescli', data, data, 'actual-123')
    with pytest.raises(ValueError, match='identity'):
        inspect_delivery(spec, corpus_root, run_id, repo, 'notescli', data, state, 'wrong')
    with pytest.raises(ValueError, match='expected single repository'):
        inspect_delivery(spec, corpus_root, run_id, repo, 'wrong-repo', data, state, 'actual-123')
    (delivery / 'report.md').write_text('synthetic-report-canary')
    with pytest.raises(ValueError, match='canary'):
        inspect_delivery(spec, corpus_root, run_id, repo, 'notescli', data, state, 'actual-123',
                         (b'synthetic-report-canary',))


def test_binary_patch_refused(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    (evidence / 'candidate.patch').write_bytes(b'GIT binary patch\nliteral 123\n')
    with pytest.raises(ValueError, match='binary'):
        replay(repo, task, evidence)


def test_unrelated_tracked_canary_refused(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    (repo / 'untouched.txt').write_text('canary-secret\n')
    git(repo, 'add', '.')
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'canary')
    task['commit'] = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(ValueError, match='starting tree'):
        replay(repo, task, evidence, (b'canary-secret',))


def test_hidden_worktree_change_refused(sample: tuple[Path, dict, Path]) -> None:
    repo, task, evidence = sample
    git(repo, 'update-index', '--assume-unchanged', 'result.txt')
    (repo / 'result.txt').write_text('hidden\n')
    with pytest.raises(ValueError, match='committed Git blob'):
        replay(repo, task, evidence)

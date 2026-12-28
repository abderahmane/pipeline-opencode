"""Candidate option A: real SQLite/process tests; GitLab is a double."""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from opencode_pipeline import admission, pipeline, statuses
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.multi_repo import (
    Coordinator,
    Worker,
    admissible,
    validate_layout,
)
from opencode_pipeline.parallel_slots import (
    Attempt,
    Lease,
    SlotError,
    SlotPolicy,
    Slots,
)
from tests.test_pipeline_flow import FakeGitLab, FakeTelegram
from tests.test_v2_l12_admission import BACKEND, REPO, Reader, pa_issue

ROOT = Path(__file__).resolve().parents[1]
A, B = Lease('run-a', BACKEND, 1), Lease('run-b', REPO, 2)
POLICY = SlotPolicy('central', (BACKEND, REPO), 2, 1)


def old_issue(iid=1, repo=BACKEND):
    return {'iid': iid, 'state': 'opened', 'labels': [f'repo::{repo}', statuses.IN_PROGRESS],
            'updated_at': (datetime.now(UTC) - timedelta(days=2)).isoformat()}


class Orphans(FakeGitLab):
    def __init__(self, rows, fresh):
        super().__init__(orphans=rows)
        self.fresh = fresh
        self.reads = []

    def get_issue(self, project, iid):
        self.reads.append(iid)
        return self.fresh.get(iid)


def scoped_config(tmp_path):
    return Config(repos=[RepoConfig(BACKEND, 'node')], data_dir=tmp_path,
                  repo_scope_skip=True, scoped_issue_recovery=True)


def test_orphan_recovery_only_local_and_fresh(tmp_path):
    own, foreign = old_issue(), old_issue(2, REPO)
    client = Orphans([own, foreign, own], {1: own, 2: foreign})
    telegram = FakeTelegram()
    assert pipeline._recover_orphaned_tasks(scoped_config(tmp_path), client, telegram) == 1
    assert client.reads == [1]
    assert client.statuses_of(1) == [statuses.ERROR]
    assert client.statuses_of(2) == []
    assert len(client.notes) == 1
    assert len(telegram.messages) == 1


@pytest.mark.parametrize('change', [
    {'labels': [f'repo::{REPO}', statuses.IN_PROGRESS]},
    {'labels': [f'repo::{BACKEND}', f'repo::{REPO}', statuses.IN_PROGRESS]},
    {'labels': [f'repo::{BACKEND}', statuses.TODO]},
    {'labels': [f'repo::{BACKEND}', statuses.IN_PROGRESS, statuses.TO_TEST]},
    {'labels': [statuses.IN_PROGRESS]},
    {'labels': [f'repo::{BACKEND}', statuses.IN_PROGRESS, statuses.TO_TEST.upper()]},
    {'updated_at': 'invalid'}, {'updated_at': '2000-01-01T00:00:00'},
    {'state': 'closed'}, {'iid': 3},
])
def test_orphan_recovery_rechecks(tmp_path, change):
    own = old_issue()
    client = Orphans([own], {1: {**own, **change}})
    telegram = FakeTelegram()
    assert pipeline._recover_orphaned_tasks(scoped_config(tmp_path), client, telegram) == 0
    assert not client.statuses and not client.notes and not telegram.messages


def test_recent_or_missing_issue_is_not_recovered(tmp_path):
    own = old_issue()
    for fresh in ({**own, 'updated_at': datetime.now(UTC).isoformat()}, None):
        client = Orphans([own], {1: fresh})
        assert pipeline._recover_orphaned_tasks(scoped_config(tmp_path), client, FakeTelegram()) == 0
        assert not client.statuses


def test_scope_filters_foreign_before_author_notifications(tmp_path, monkeypatch):
    config = scoped_config(tmp_path)
    config.allowed_authors = ['trusted']
    foreign = {'iid': 2, 'state': 'opened', 'labels': [f'repo::{REPO}', statuses.TODO], 'author': {'username': 'other'}}
    client = FakeGitLab(issues=[foreign])
    telegram = FakeTelegram()
    monkeypatch.setattr(pipeline, 'purge_old_logs', lambda _: None)
    monkeypatch.setattr(pipeline, 'check_repos_present', lambda *_: [])
    captured = []
    monkeypatch.setattr(pipeline, '_notify_rejected_issues', lambda _c, _t, rows: captured.extend(rows))
    result = pipeline._run_pipeline_locked(config, client, telegram, target_issue=2)
    assert result['outcome'] == 'target_not_found'
    assert not captured and not client.statuses and not client.notes and not telegram.messages


def test_config_refuses_parallel_and_invalid_scope(tmp_path, monkeypatch):
    monkeypatch.setenv('MAX_PARALLEL_REPOS', '2')
    with pytest.raises(ValueError, match='MAX_PARALLEL_REPOS'):
        Config()
    monkeypatch.delenv('MAX_PARALLEL_REPOS')
    with pytest.raises(ValueError, match='SCOPED_ISSUE_RECOVERY'):
        Config(scoped_issue_recovery=True, repo_scope_skip=False)
    assert not Config().scoped_issue_recovery
    assert scoped_config(tmp_path).scoped_issue_recovery


@pytest.fixture
def slots(tmp_path):
    root = tmp_path / 'registry'
    root.mkdir(mode=0o700)
    store = Slots(root, POLICY)
    store.initialize()
    return store


def test_duplicate_repo_issue_and_global_capacity(slots):
    assert slots.claim(A) == 'granted'
    assert slots.claim(A) == 'duplicate'
    assert slots.claim(Lease('other', A.repo, 3)) == 'busy'
    assert slots.claim(Lease('other', B.repo, A.iid)) == 'busy'
    assert slots.claim(B) == 'granted'
    assert slots.counts() == (2, 0, 0)
    with pytest.raises(SlotError):
        slots.claim(Lease(A.run_id, B.repo, 3))


def test_fifo_and_no_replay(slots):
    assert slots.claim(A) == slots.claim(B) == 'granted'
    a, b, c = Attempt(A.run_id, 'a1'), Attempt(B.run_id, 'b1'), Attempt(A.run_id, 'a2')
    assert slots.request(a) == 'granted'
    assert slots.request(a) == 'duplicate'
    assert slots.request(b) == slots.request(c) == 'queued'
    with pytest.raises(SlotError):
        slots.finish_attempt(a, lambda _: False)
    with pytest.raises(SlotError):
        slots.finish_run(A, lambda _: True)
    slots.finish_attempt(a, lambda _: True)
    assert slots.request(c) == 'queued'
    assert slots.request(b) == 'granted'
    slots.finish_attempt(b, lambda _: True)
    assert slots.request(c) == 'granted'
    slots.finish_attempt(c, lambda _: True)
    assert slots.request(a) == 'duplicate'
    slots.finish_run(A, lambda _: True)
    assert slots.claim(A) == 'duplicate'
    assert slots.counts() == (1, 0, 0)


def test_cancel_only_queued_and_policy_immutable(slots):
    slots.claim(A)
    a, b = Attempt(A.run_id, 'a1'), Attempt(A.run_id, 'a2')
    slots.request(a)
    slots.request(b)
    with pytest.raises(SlotError):
        slots.cancel_queued(a)
    slots.cancel_queued(b)
    assert slots.request(b) == 'duplicate'
    with pytest.raises(SlotError, match='politique'):
        Slots(slots.directory, replace(POLICY, max_attempts=2)).counts()


def test_store_no_implicit_creation_or_symlink(tmp_path, slots):
    other = tmp_path / 'other'
    other.mkdir(mode=0o700)
    empty = Slots(other, POLICY)
    with pytest.raises(OSError):
        empty.counts()
    assert not empty.path.exists()
    empty.path.symlink_to(slots.path)
    with pytest.raises(SlotError):
        empty.counts()
    with pytest.raises(FileExistsError):
        slots.initialize()


CLAIM = '''
import sys
from pathlib import Path
from opencode_pipeline.parallel_slots import Slots, SlotPolicy, Lease, Attempt
p=SlotPolicy('central', ('videos-short-backend','videos-short'), 2, 1)
s=Slots(Path(sys.argv[1]), p)
l=Lease(sys.argv[2], 'videos-short-backend', int(sys.argv[3]))
print(s.claim(l), flush=True)
'''
ATTEMPT = '''
import sys
from pathlib import Path
from opencode_pipeline.parallel_slots import Slots, SlotPolicy, Attempt
p=SlotPolicy('central', ('videos-short-backend','videos-short'), 2, 1)
s=Slots(Path(sys.argv[1]), p)
print(s.request(Attempt(sys.argv[2],sys.argv[3])), flush=True)
'''


def test_race_across_independent_processes(slots):
    children = [subprocess.Popen([sys.executable, '-c', CLAIM, str(slots.directory), f'run-{i}', str(i+1)],
                                 cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(8)]
    try:
        outputs = []
        for p in children:
            out, err = p.communicate(timeout=15)
            assert p.returncode == 0, err
            outputs.append(out.strip())
        assert outputs.count('granted') == 1 and outputs.count('busy') == 7
        assert slots.counts() == (1, 0, 0)
    finally:
        for p in children:
            if p.poll() is None:
                p.kill()
                p.communicate(timeout=5)


def test_dead_process_does_not_refund_attempt(slots):
    slots.claim(A)
    slots.claim(B)
    code = ATTEMPT + '\nimport time\ntime.sleep(120)\n'
    child = subprocess.Popen([sys.executable, '-c', code, str(slots.directory), A.run_id, 'a1'],
                             cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        # Independent process commits the grant then is killed; no auto refund.
        import select
        assert select.select([child.stdout], [], [], 10)[0]
        assert child.stdout.readline().strip() == 'granted'
        child.kill()
        child.communicate(timeout=5)
        assert slots.request(Attempt(B.run_id, 'b1')) == 'queued'
        assert slots.counts() == (2, 1, 1)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=5)


def layout(tmp_path, slots):
    workers = []
    for i, repo in enumerate(POLICY.repos):
        paths = [tmp_path / f'{i}-{kind}' for kind in ('data', 'state', 'cache')]
        for path in paths:
            path.mkdir()
        workers.append(Worker(repo, *paths, f'agent-{i}', f'net-{i}', f'/cg-{i}'))
    return workers


@pytest.mark.parametrize('field', ['data', 'state', 'cache', 'agent_endpoint', 'network', 'cgroup'])
def test_layout_rejects_shared_resource(tmp_path, slots, field):
    a, b = layout(tmp_path, slots)
    with pytest.raises(SlotError):
        validate_layout([a, replace(b, **{field: getattr(a, field)})], slots.directory)


def test_layout_rejects_nested_or_symlink(tmp_path, slots):
    a, b = layout(tmp_path, slots)
    nested = a.data / 'nested'
    nested.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(b.data, target_is_directory=True)
    for path in (nested, link):
        with pytest.raises(SlotError):
            validate_layout([a, replace(b, state=path)], slots.directory)


def make_context(issue):
    reader = Reader(issue)
    return reader, admission.AdmissionContext(reader, 'central', ('pa-bot',), ('id:42',),
                                               supported_repos=frozenset(POLICY.repos))


def test_coordinator_admits_only_one_issue_per_repo(tmp_path, slots):
    issue = pa_issue(iid=A.iid, repo=A.repo)
    reader, context = make_context(issue)
    coordinator = Coordinator(slots, layout(tmp_path, slots), context)
    assert coordinator.claim(A) == 'granted'
    assert coordinator.claim(A) == 'duplicate'
    other = pa_issue(iid=3, repo=A.repo)
    reader.issues[3] = other
    reader.events[3] = reader.events[A.iid]
    assert coordinator.claim(Lease('run-c', A.repo, 3)) == 'busy'
    assert not reader.posted


def test_legacy_wip_review_and_unreleased_pa_fail_closed():
    issue = pa_issue(iid=A.iid, repo=A.repo)
    issue['labels'].remove('pa::released')
    _, context = make_context(issue)
    assert not admissible(A, context)
    legacy = {'iid': A.iid, 'state': 'opened', 'labels': [f'repo::{A.repo}', statuses.TODO],
              'author': {'username': 'pa-bot', 'state': 'active'}}
    reader, context = make_context(legacy)
    assert admissible(A, context)
    reader.list_issues_by_label = lambda project, label: ([{**old_issue(9), 'labels': [f'repo::{A.repo}', statuses.TO_TEST]}]
                                                          if label == statuses.TO_TEST else [])
    assert not admissible(A, context)


def test_cli_no_go(tmp_path, slots):
    workers = layout(tmp_path, slots)
    manifest = tmp_path / 'layout.json'
    manifest.write_text(json.dumps({'registry': str(slots.directory), 'workers': [vars(w) for w in workers]}, default=str))
    command = [sys.executable, '-m', 'scripts.multi_repo_launch', str(manifest)]
    planned = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=10)
    assert planned.returncode == 0, planned.stderr
    assert json.loads(planned.stdout)['decision'] == 'no-go'
    refused = subprocess.run([*command, '--execute'], cwd=ROOT, capture_output=True, text=True, timeout=10)
    assert refused.returncode != 0 and 'verrouillée' in refused.stderr


def test_attempt_race_across_processes(slots):
    slots.claim(A)
    slots.claim(B)
    children = [subprocess.Popen([sys.executable, '-c', ATTEMPT, str(slots.directory),
                                  (A if i % 2 else B).run_id, f'att-{i}'],
                                 cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(8)]
    try:
        results = []
        for child in children:
            out, err = child.communicate(timeout=15)
            assert child.returncode == 0, err
            results.append(out.strip())
        assert results.count('granted') == 1 and results.count('queued') == 7
        assert slots.counts() == (2, 1, 7)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)


def test_default_capacity_is_one(tmp_path):
    root = tmp_path / 'serial'
    root.mkdir(mode=0o700)
    store = Slots(root, SlotPolicy('central', (A.repo, B.repo)))
    store.initialize()
    assert store.claim(A) == 'granted'
    assert store.claim(B) == 'deferred'
    assert store.counts() == (1, 0, 0)


def test_cgroups_must_not_overlap(tmp_path, slots):
    a, b = layout(tmp_path, slots)
    for group in (a.cgroup + '/child', '/', '/cg-1/../cg-0'):
        with pytest.raises(SlotError):
            validate_layout([a, replace(b, cgroup=group)], slots.directory)


def test_admission_changed_after_claim_releases_unlaunched_slot(tmp_path, slots, monkeypatch):
    issue = pa_issue(iid=A.iid, repo=A.repo)
    reader, context = make_context(issue)
    coordinator = Coordinator(slots, layout(tmp_path, slots), context)
    original = slots.claim

    def claim(lease):
        result = original(lease)
        reader.issues[A.iid]['labels'].remove('pa::released')
        return result

    monkeypatch.setattr(slots, 'claim', claim)
    assert coordinator.claim(A) == 'rejected'
    assert slots.counts() == (0, 0, 0)
    assert not reader.posted


def test_operator_reconciliation_never_refunds_without_proof(slots):
    assert slots.claim(A) == 'granted'
    first, second = Attempt(A.run_id, 'first'), Attempt(A.run_id, 'second')
    assert slots.request(first) == 'granted'
    assert slots.request(second) == 'queued'
    assert slots.active_inventory() == [{'run_id': A.run_id, 'repo': A.repo, 'iid': A.iid,
                                        'attempts': [{'attempt_id': 'first', 'state': 'active'},
                                                     {'attempt_id': 'second', 'state': 'queued'}]}]
    with pytest.raises(SlotError):
        slots.reconcile_run(A, actor='operator', reason='crash', revoke_and_verify=lambda *_: False)
    assert slots.counts() == (1, 1, 1) and not slots.reconciliation_log()

    def verify(lease, attempts):
        assert lease == A and attempts == (first,)
        return True

    slots.reconcile_run(A, actor='operator', reason='verified fixture shutdown', revoke_and_verify=verify)
    assert slots.counts() == (0, 0, 0)
    assert slots.claim(A) == 'duplicate'
    assert len(slots.reconciliation_log()) == 1
    with pytest.raises(SlotError):
        slots.reconcile_run(A, actor='operator', reason='replay', revoke_and_verify=verify)


def test_operator_reconciliation_exception_rolls_back(slots):
    assert slots.claim(A) == 'granted'
    assert slots.request(Attempt(A.run_id, 'one')) == 'granted'

    def failed(*args):
        raise RuntimeError('fixture proof unavailable')

    with pytest.raises(RuntimeError):
        slots.reconcile_run(A, actor='operator', reason='incident', revoke_and_verify=failed)
    assert slots.counts() == (1, 1, 0)
    assert not slots.reconciliation_log()


@pytest.mark.parametrize('suffix', ['-journal', '-wal', '-shm'])
def test_optional_sqlite_file_disappears_during_inspection(slots, monkeypatch, suffix):
    sidecar = slots.path.with_name(slots.path.name + suffix)
    sidecar.touch(mode=0o600)
    original_lstat = Path.lstat

    def disappearing_lstat(path, *args, **kwargs):
        if path == sidecar and sidecar.exists():
            sidecar.unlink()
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'lstat', disappearing_lstat)
    assert slots.counts() == (0, 0, 0)
    assert not sidecar.exists()


@pytest.mark.parametrize('suffix', ['-journal', '-wal', '-shm'])
@pytest.mark.parametrize('invalid', ['symlink', 'hardlink', 'permissions'])
def test_optional_sqlite_file_still_rejects_unsafe_entries(slots, suffix, invalid):
    sidecar = slots.path.with_name(slots.path.name + suffix)
    if invalid == 'symlink':
        sidecar.symlink_to(slots.directory / 'missing')
    elif invalid == 'hardlink':
        sidecar.hardlink_to(slots.path)
    else:
        sidecar.touch(mode=0o600)
        sidecar.chmod(0o644)
    with pytest.raises(SlotError, match='registre ou journal non fiable'):
        slots.counts()
